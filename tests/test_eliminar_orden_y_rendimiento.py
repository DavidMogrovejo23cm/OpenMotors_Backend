"""Pruebas de eliminación controlada de órdenes (Pendiente / En proceso) y anti-regresión de rendimiento SQL/payload."""
from decimal import Decimal
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.main import app
from app.core.database import Base, get_db
from app.core.security import create_access_token
from app.modules.usuarios.models import Usuario
from app.modules.roles.models import Rol, UsuarioRol
from app.modules.vehiculos.models import Vehiculo
from app.modules.inventario.models import Categoria, Producto, ReservaRepuesto, MovimientoKardex
from app.modules.facturacion.models import Factura, DetalleFactura
from app.modules.finanzas.models import MovimientoCaja
from app.modules.taller.models import (
    Registro,
    RecepcionVehiculo,
    DiagnosticoVehiculo,
    DetalleDiagnostico,
    Presupuesto,
)
from app.modules.taller.pagos import PagoOrden


BASE64_DEMO = "data:image/jpeg;base64," + ("A" * 600)


@pytest.fixture
def entorno():
    """Base SQLite aislada en memoria con roles ADMIN, MECANICO y CLIENTE."""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        for i, name in [(1, "ADMIN"), (2, "MECANICO"), (3, "CLIENTE")]:
            db.add(Rol(id_rol=i, nombre=name))
            db.add(
                Usuario(
                    id_usuario=i,
                    nombre_completo=name,
                    nombre_usuario=name.lower(),
                    correo=f"{name.lower()}@test.local",
                    contrasena="unused",
                )
            )
        db.flush()
        db.add_all(
            [
                UsuarioRol(id_usuario=1, id_rol=1, estado=1),
                UsuarioRol(id_usuario=2, id_rol=2, estado=1),
                UsuarioRol(id_usuario=3, id_rol=3, estado=1),
            ]
        )
        db.add(Categoria(id_categoria=1, nombre="Filtros"))
        db.flush()
        db.add(
            Producto(
                id_producto=1,
                codigo_personal="FILT-001",
                nombre="Filtro de aceite",
                costo=5.0,
                pvp=10.0,
                stock=10,
                stock_reservado=2,
                id_categoria=1,
            )
        )
        db.add(
            Vehiculo(
                id_vehiculo=1,
                placa="PBC-4321",
                marca="Toyota",
                modelo="Yaris",
                anio=2022,
                id_usuario=3,
                ruta_imagen_vehiculo=BASE64_DEMO,
            )
        )
        db.commit()

    def session():
        with Session(engine) as db:
            yield db

    previous = app.dependency_overrides.copy()
    app.dependency_overrides[get_db] = session
    headers_admin = {"Authorization": "Bearer " + create_access_token(1, "admin", "admin@test.local")}
    headers_mec = {"Authorization": "Bearer " + create_access_token(2, "mecanico", "mecanico@test.local")}
    headers_cli = {"Authorization": "Bearer " + create_access_token(3, "cliente", "cliente@test.local")}
    client = TestClient(app, raise_server_exceptions=True)
    try:
        yield client, {"admin": headers_admin, "mecanico": headers_mec, "cliente": headers_cli}, engine
    finally:
        client.close()
    app.dependency_overrides.clear()
    app.dependency_overrides.update(previous)
    engine.dispose()


def test_eliminar_orden_pendiente_libera_reservas_y_limpia_hijos(entorno):
    client, headers, engine = entorno
    with Session(engine) as db:
        fac = Factura(id_factura=10, id_usuario=3, costo_total=25.0)
        db.add(fac)
        db.flush()
        db.add(DetalleFactura(id_factura=10, descripcion="Revisión", cantidad=1, precio_unitario=25.0, subtotal=25.0))
        reg = Registro(id_registro=10, id_vehiculo=1, id_factura=10, estado=0, costo_total=25.0)
        db.add(reg)
        db.flush()
        db.add(RecepcionVehiculo(id_vehiculo=1, id_registro=10, kilometraje=10000))
        diag = DiagnosticoVehiculo(id_vehiculo=1, id_mecanico=2, id_registro=10, kilometraje_ingreso=10000)
        db.add(diag)
        db.flush()
        db.add(DetalleDiagnostico(id_diagnostico=diag.id_diagnostico, sistema="MOTOR", parte="Bujías", estado="REGULAR"))
        db.add(ReservaRepuesto(id_registro=10, id_producto=1, cantidad=2, estado="RESERVADO", id_usuario=1))
        db.commit()

    resp = client.delete("/api/registros/10", headers=headers["admin"])
    assert resp.status_code == 204

    with Session(engine) as db:
        assert db.get(Registro, 10) is None
        assert db.get(Factura, 10) is None
        assert db.query(RecepcionVehiculo).filter_by(id_registro=10).count() == 0
        assert db.query(DiagnosticoVehiculo).filter_by(id_registro=10).count() == 0
        assert db.query(DetalleDiagnostico).count() == 0
        prod = db.get(Producto, 1)
        assert prod is not None and prod.stock_reservado == 0


def test_eliminar_orden_en_proceso_sin_pagos_ni_kardex(entorno):
    client, headers, engine = entorno
    with Session(engine) as db:
        db.add(Registro(id_registro=11, id_vehiculo=1, estado=1, costo_total=50.0))
        db.commit()

    resp = client.delete("/api/registros/11", headers=headers["admin"])
    assert resp.status_code == 204

    with Session(engine) as db:
        assert db.get(Registro, 11) is None


@pytest.mark.parametrize("estado_bloqueado", [2, 3])
def test_rechaza_eliminar_orden_finalizada_o_entregada(entorno, estado_bloqueado):
    client, headers, engine = entorno
    with Session(engine) as db:
        db.add(Registro(id_registro=12, id_vehiculo=1, estado=estado_bloqueado, costo_total=80.0))
        db.commit()

    resp = client.delete("/api/registros/12", headers=headers["admin"])
    assert resp.status_code == 400
    assert "Pendiente o En proceso" in resp.json()["error"]

    with Session(engine) as db:
        assert db.get(Registro, 12) is not None


def test_rechaza_eliminar_orden_con_pago_caja_o_kardex(entorno):
    client, headers, engine = entorno
    with Session(engine) as db:
        db.add_all(
            [
                Registro(id_registro=20, id_vehiculo=1, estado=0, costo_total=100.0, monto_pagado=0.0),
                Registro(id_registro=21, id_vehiculo=1, estado=1, costo_total=100.0, monto_pagado=0.0),
                Registro(id_registro=22, id_vehiculo=1, estado=1, costo_total=100.0, monto_pagado=0.0),
            ]
        )
        db.flush()
        db.add(PagoOrden(id_registro=20, monto=Decimal("20.00"), metodo="EFECTIVO", id_usuario=1, id_operacion="p-20"))
        db.add(MovimientoCaja(tipo="INGRESO", monto=20.0, motivo="Abono", id_registro=21, id_usuario=1))
        db.add(
            MovimientoKardex(
                id_producto=1,
                tipo_movimiento="SALIDA",
                cantidad=1,
                stock_anterior=10,
                stock_nuevo=9,
                id_registro=22,
                id_usuario=1,
            )
        )
        db.commit()

    for reg_id in (20, 21, 22):
        resp = client.delete(f"/api/registros/{reg_id}", headers=headers["admin"])
        assert resp.status_code == 400
        with Session(engine) as db:
            assert db.get(Registro, reg_id) is not None


@pytest.mark.parametrize("rol_key", ["mecanico", "cliente"])
def test_solo_admin_puede_eliminar_orden(entorno, rol_key):
    client, headers, engine = entorno
    with Session(engine) as db:
        db.add(Registro(id_registro=30, id_vehiculo=1, estado=0, costo_total=10.0))
        db.commit()

    resp = client.delete("/api/registros/30", headers=headers[rol_key])
    assert resp.status_code == 403

    with Session(engine) as db:
        assert db.get(Registro, 30) is not None


def test_anti_regresion_sin_joins_cascada_y_payloads_ligeros(entorno):
    client, headers, engine = entorno
    with Session(engine) as db:
        db.add(Registro(id_registro=40, id_vehiculo=1, estado=0, costo_total=45.0))
        db.commit()

        # Verificar que consultar Presupuesto o DiagnosticoVehiculo no genere JOINs en cascada
        sql_presupuesto = str(db.query(Presupuesto).statement).upper()
        sql_diagnostico = str(db.query(DiagnosticoVehiculo).statement).upper()
        assert "JOIN" not in sql_presupuesto
        assert "JOIN" not in sql_diagnostico

        # Verificar que Vehiculo.to_dict no cuadruplica cadenas Base64 extensas en alias heredados
        veh = db.get(Vehiculo, 1)
        assert veh is not None
        d_full = veh.to_dict()
        assert d_full["ruta_imagen_vehiculo"] == BASE64_DEMO
        assert d_full["ruta_imagen_carros"] is None
        assert d_full["rutaImagenCarros"] is None
        assert d_full["rutaImagenVehiculo"] is None
        d_light = veh.to_dict(include_image=False)
        assert d_light["ruta_imagen_vehiculo"] is None

    # /api/registros/resumen omite ruta_imagen_vehiculo; /api/registros la incluye
    resumen = client.get("/api/registros/resumen", headers=headers["admin"])
    assert resumen.status_code == 200
    assert len(resumen.json()) == 1
    assert "ruta_imagen_vehiculo" not in resumen.json()[0]

    completo = client.get("/api/registros", headers=headers["admin"])
    assert completo.status_code == 200
    assert completo.json()[0]["ruta_imagen_vehiculo"] == BASE64_DEMO
