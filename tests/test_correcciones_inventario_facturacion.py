"""Pruebas unitarias e integración para RF-23, RF-24, RF-25, RF-26, RF-27 y Facturación."""
from __future__ import annotations

import uuid
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.database import Base, get_db
from app.core.security import create_access_token, hash_password
from app.main import app
from app.modules.facturacion.models import Factura
from app.modules.inventario.models import Categoria, MovimientoKardex, Producto
from app.modules.roles.models import Rol, UsuarioRol
from app.modules.sistema.auditoria import AuditoriaOperacion
from app.modules.taller.models import (
    DiagnosticoVehiculo,
    ItemPresupuesto,
    Presupuesto,
    RecepcionVehiculo,
    Registro,
    Tipo,
)
from app.modules.usuarios.models import PermisoUsuario, Usuario
from app.modules.vehiculos.models import Vehiculo


@pytest.fixture()
def env_corr():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)

    with Session(engine) as db:
        db.add_all([
            Rol(id_rol=1, nombre="ADMIN"),
            Rol(id_rol=2, nombre="CLIENTE"),
            Rol(id_rol=3, nombre="MECANICO"),
        ])
        db.add_all([
            Usuario(
                id_usuario=1,
                nombre_completo="Admin Principal",
                nombre_usuario="admin_c",
                correo="admin.c@test.local",
                contrasena=hash_password("Admin1234!"),
                activo=True,
            ),
            Usuario(
                id_usuario=2,
                nombre_completo="Mecanico Solo Consumos",
                nombre_usuario="mec_cons",
                correo="mec.cons@test.local",
                contrasena=hash_password("Mec1234!"),
                activo=True,
            ),
            Usuario(
                id_usuario=3,
                nombre_completo="Mecanico Entradas",
                nombre_usuario="mec_ent",
                correo="mec.ent@test.local",
                contrasena=hash_password("Mec1234!"),
                activo=True,
            ),
            Usuario(
                id_usuario=4,
                nombre_completo="Cliente Prueba",
                nombre_usuario="cli_c",
                correo="cli.c@test.local",
                contrasena=hash_password("Cli1234!"),
                cedula="1710034065",
                telefono="0991112233",
                activo=True,
            ),
        ])
        db.flush()
        db.add_all([
            UsuarioRol(id_usuario=1, id_rol=1, estado=1),
            UsuarioRol(id_usuario=2, id_rol=3, estado=1),
            UsuarioRol(id_usuario=3, id_rol=3, estado=1),
            UsuarioRol(id_usuario=4, id_rol=2, estado=1),
        ])
        db.add_all([
            PermisoUsuario(id_usuario=2, clave="inventario_consumos"),
            PermisoUsuario(id_usuario=3, clave="inventario_entradas"),
            PermisoUsuario(id_usuario=3, clave="inventario_consumos"),
        ])
        db.add(Categoria(id_categoria=1, nombre="Frenos", descripcion="Frenos"))
        db.add(Categoria(id_categoria=2, nombre="Filtros", descripcion="Filtros"))
        db.add(Tipo(id_tipo=1, nombre="Mantenimiento", descripcion="Mantenimiento"))
        db.add(
            Vehiculo(
                id_vehiculo=1,
                nombre_vehiculo="Chevrolet Sail",
                placa="PBC-1234",
                marca="Chevrolet",
                modelo="Sail",
                anio=2020,
                tipo_vehiculo="SEDAN",
                id_usuario=4,
            )
        )
        db.commit()

    def _override_db():
        with Session(engine) as db:
            yield db

    prev = app.dependency_overrides.copy()
    app.dependency_overrides[get_db] = _override_db

    client = TestClient(app)
    headers = {
        "admin": {"Authorization": f"Bearer {create_access_token(1, 'admin_c', 'admin.c@test.local')}"},
        "mec_cons": {"Authorization": f"Bearer {create_access_token(2, 'mec_cons', 'mec.cons@test.local')}"},
        "mec_ent": {"Authorization": f"Bearer {create_access_token(3, 'mec_ent', 'mec.ent@test.local')}"},
        "cliente": {"Authorization": f"Bearer {create_access_token(4, 'cli_c', 'cli.c@test.local')}"},
    }
    try:
        yield client, headers, engine
    finally:
        client.close()
        app.dependency_overrides.clear()
        app.dependency_overrides.update(prev)
        engine.dispose()


def _crear_producto(client: TestClient, headers: dict, **overrides) -> dict:
    payload = {
        "codigo_personal": f"SKU-{uuid.uuid4().hex[:6]}",
        "codigo_barras": f"786{uuid.uuid4().hex[:10]}",
        "nombre": "Pastillas Bosch",
        "marca": "Bosch",
        "proveedor": "Proveedor Secreto SA",
        "costo": 12.5,
        "pvp": 25.0,
        "stock": 10,
        "stock_minimo": 3,
        "id_categoria": 1,
        **overrides,
    }
    r = client.post("/api/productos", json=payload, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


# =====================================================================
# RF-23: Filtros, X-Total-Count, 404 JSON y ocultamiento de costos
# =====================================================================

def test_rf23_filtros_productos_paginacion_404_json_y_ocultamiento_costos(env_corr):
    c, h, _ = env_corr
    p1 = _crear_producto(c, h["admin"], codigo_personal="FRN-01", codigo_barras="786000000001", nombre="Pastilla Ceramica", marca="Bosch", id_categoria=1, stock=5, stock_minimo=2)
    p2 = _crear_producto(c, h["admin"], codigo_personal="FIL-02", codigo_barras="786000000002", nombre="Filtro Aceite", marca="Fram", id_categoria=2, stock=0, stock_minimo=2)
    p3 = _crear_producto(c, h["admin"], codigo_personal="FRN-03", codigo_barras="786000000003", nombre="Disco Ventilado", marca="Brembo", id_categoria=1, stock=4, stock_minimo=1, activo=False)

    # 1. GET /api/productos mantiene List[dict] y X-Total-Count + filtros
    r_all = c.get("/api/productos", headers=h["admin"])
    assert r_all.status_code == 200
    assert isinstance(r_all.json(), list)
    assert r_all.headers.get("X-Total-Count") == "3"

    r_q = c.get("/api/productos?q=Bosch", headers=h["admin"])
    assert r_q.status_code == 200
    assert r_q.headers.get("X-Total-Count") == "1"
    assert [x["id_producto"] for x in r_q.json()] == [p1["id_producto"]]

    r_cat = c.get("/api/productos?id_categoria=2", headers=h["admin"])
    assert r_cat.status_code == 200
    assert [x["id_producto"] for x in r_cat.json()] == [p2["id_producto"]]

    r_marca = c.get("/api/productos?marca=Brembo", headers=h["admin"])
    assert r_marca.status_code == 200
    assert [x["id_producto"] for x in r_marca.json()] == [p3["id_producto"]]

    r_disp = c.get("/api/productos?solo_disponibles=true", headers=h["admin"])
    assert r_disp.status_code == 200
    assert [x["id_producto"] for x in r_disp.json()] == [p1["id_producto"]]

    r_sin = c.get("/api/productos?sin_stock=true", headers=h["admin"])
    assert r_sin.status_code == 200
    assert [x["id_producto"] for x in r_sin.json()] == [p2["id_producto"]]

    r_pag = c.get("/api/productos?offset=1&limit=1", headers=h["admin"])
    assert r_pag.status_code == 200
    assert r_pag.headers.get("X-Total-Count") == "3"
    assert len(r_pag.json()) == 1
    assert r_pag.json()[0]["id_producto"] == p2["id_producto"]

    # 2. GET /api/productos/{id} inexistente -> 404 JSON consistente
    r_404 = c.get("/api/productos/999999", headers=h["admin"])
    assert r_404.status_code == 404
    body_404 = r_404.json()
    assert body_404["success"] is False
    assert "error" in body_404

    # 3. Mecánico SIN inventario_entradas NO ve costo ni proveedor en producto ni en Kardex
    r_mec_prod = c.get(f"/api/productos/{p1['id_producto']}", headers=h["mec_cons"])
    assert r_mec_prod.status_code == 200
    mec_prod = r_mec_prod.json()
    assert "costo" not in mec_prod
    assert "proveedor" not in mec_prod
    assert mec_prod["stock"] == 5

    # Crear entrada con proveedor y orden asignada al mecánico 2 para probar Kardex
    assert c.post(
        "/api/kardex/entrada",
        json={"codigo_barras": "786000000001", "cantidad": 2, "proveedor": "Proveedor Secreto SA", "motivo": "Compra con proveedor"},
        headers=h["admin"],
    ).status_code == 201
    r_reg = c.post("/api/registros", json={"id_vehiculo": 1, "id_encargado": 2, "flujo_integrado": False}, headers=h["admin"])
    id_reg = r_reg.json()["id_registro"]
    assert c.post(
        "/api/kardex/salida",
        json={"codigo_barras": "786000000001", "cantidad": 1, "id_registro": id_reg, "origen": "TALLER_ORDEN", "motivo": "Instalación"},
        headers=h["mec_cons"],
    ).status_code == 200

    r_mec_movs = c.get(f"/api/kardex/movimientos?id_producto={p1['id_producto']}", headers=h["mec_cons"])
    assert r_mec_movs.status_code == 200
    assert len(r_mec_movs.json()) == 1
    assert "costo_unitario" not in r_mec_movs.json()[0]
    assert "proveedor" not in r_mec_movs.json()[0]

    # Mecánico CON inventario_entradas y ADMIN SÍ ven costo, costo_unitario y proveedor
    r_ent_prod = c.get(f"/api/productos/{p1['id_producto']}", headers=h["mec_ent"]).json()
    assert r_ent_prod["costo"] == 12.5
    assert r_ent_prod["proveedor"] == "Proveedor Secreto SA"

    r_adm_movs = c.get(f"/api/kardex/movimientos?id_producto={p1['id_producto']}", headers=h["admin"]).json()
    mov_compra = next(m for m in r_adm_movs if m["origen"] == "COMPRA_PROVEEDOR")
    assert mov_compra["costo_unitario"] == 12.5
    assert mov_compra["proveedor"] == "Proveedor Secreto SA"


# =====================================================================
# RF-24: Escaneo entrada, orígenes, crear_si_no_existe, eliminar_varios
# =====================================================================

def test_rf24_escaneo_factura_parcial_crear_si_no_existe_y_origen_whitelist(env_corr):
    c, h, engine = env_corr

    # 1. Comprobante parcial sin numero_factura_proveedor (incluso con exigir_factura=False) -> 400
    r_parcial = c.post(
        "/api/kardex/entrada",
        json={
            "codigo_barras": "786555000111",
            "cantidad": 5,
            "crear_si_no_existe": True,
            "nombre": "Bujía Iridium",
            "comprobante_url": "/api/archivos/compras_proveedores/f.png",
            "exigir_factura": False,
            "motivo": "Ingreso con comprobante sin número",
        },
        headers=h["admin"],
    )
    assert r_parcial.status_code == 400
    assert "obligatorios" in r_parcial.text

    # 2. id_categoria inexistente en crear_si_no_existe=True -> 404 (no crea Repuestos Generales)
    r_cat_404 = c.post(
        "/api/kardex/entrada",
        json={
            "codigo_barras": "786555000111",
            "cantidad": 5,
            "crear_si_no_existe": True,
            "nombre": "Bujía Iridium",
            "id_categoria": 999,
            "motivo": "Ingreso con categoría inexistente",
        },
        headers=h["admin"],
    )
    assert r_cat_404.status_code == 404
    with Session(engine) as db:
        assert db.query(Categoria).filter_by(nombre="Repuestos Generales").first() is None

    # 3. Código de barras inválido en crear_si_no_existe=True -> 400
    r_bad_cb = c.post(
        "/api/kardex/entrada",
        json={
            "codigo_barras": "AB 12",
            "cantidad": 2,
            "crear_si_no_existe": True,
            "nombre": "Bujía Inválida",
            "motivo": "Prueba código inválido",
        },
        headers=h["admin"],
    )
    assert r_bad_cb.status_code == 400

    # 4. Origen inválido en entrada o salida -> 400
    r_bad_orig_in = c.post(
        "/api/kardex/entrada",
        json={
            "codigo_barras": "786555000111",
            "cantidad": 5,
            "crear_si_no_existe": True,
            "nombre": "Bujía Iridium",
            "origen": "ORIGEN_FANTASMA",
            "motivo": "Origen inválido",
        },
        headers=h["admin"],
    )
    assert r_bad_orig_in.status_code == 400

    # 5. Mecánico CON permiso inventario_entradas puede crear con crear_si_no_existe=True y audita PRODUCTO_CREADO
    r_mec_ok = c.post(
        "/api/kardex/entrada",
        json={
            "codigo_barras": "786555000111",
            "cantidad": 4,
            "crear_si_no_existe": True,
            "nombre": "Bujía Iridium",
            "origen": "REPOSICION",
            "motivo": "Alta y reposición autorizada",
        },
        headers=h["mec_ent"],
    )
    assert r_mec_ok.status_code == 201, r_mec_ok.text
    prod_id = r_mec_ok.json()["producto"]["id_producto"]

    with Session(engine) as db:
        aud = db.query(AuditoriaOperacion).filter_by(accion="PRODUCTO_CREADO", id_referencia=prod_id).first()
        assert aud is not None

    # Mecánico SIN permiso inventario_entradas recibe 403
    r_mec_403 = c.post(
        "/api/kardex/entrada",
        json={
            "codigo_barras": "786555000222",
            "cantidad": 2,
            "crear_si_no_existe": True,
            "nombre": "No Autorizado",
            "motivo": "Intento sin permiso",
        },
        headers=h["mec_cons"],
    )
    assert r_mec_403.status_code == 403

    # Origen inválido en salida -> 400
    r_bad_orig_out = c.post(
        "/api/kardex/salida",
        json={
            "codigo_barras": "786555000111",
            "cantidad": 1,
            "origen": "INVENTADO_SALIDA",
            "motivo": "Origen inválido salida",
        },
        headers=h["admin"],
    )
    assert r_bad_orig_out.status_code == 400


def test_rf24_crear_sin_categoria_crea_repuestos_generales_si_bd_vacia_y_eliminar_varios(env_corr):
    c, h, engine = env_corr
    # Vaciar categorías para probar creación automática de Repuestos Generales cuando id_categoria is None
    with Session(engine) as db:
        db.query(Categoria).delete()
        db.commit()

    r_gen = c.post(
        "/api/kardex/entrada",
        json={
            "codigo_barras": "786555000999",
            "cantidad": 3,
            "crear_si_no_existe": True,
            "nombre": "Tornillo M8",
            "motivo": "Ingreso sin id_categoria",
        },
        headers=h["admin"],
    )
    assert r_gen.status_code == 201, r_gen.text
    prod_con_hist = r_gen.json()["producto"]["id_producto"]

    with Session(engine) as db:
        cat_gen = db.query(Categoria).filter_by(nombre="Repuestos Generales").first()
        assert cat_gen is not None

    # Crear dos productos sin movimientos ni referencias
    p_libre1 = _crear_producto(c, h["admin"], stock=0, codigo_personal="LIB-1", codigo_barras="786111000001", id_categoria=cat_gen.id_categoria)
    p_libre2 = _crear_producto(c, h["admin"], stock=0, codigo_personal="LIB-2", codigo_barras="786111000002", id_categoria=cat_gen.id_categoria)

    # eliminar_varios bloquea si incluye producto con historial Kardex (409)
    r_bloq = c.post("/api/productos/eliminar", json=[p_libre1["id_producto"], prod_con_hist], headers=h["admin"])
    assert r_bloq.status_code == 409

    # eliminar_varios elimina los libres y audita PRODUCTO_ELIMINADO para cada uno
    r_del = c.post("/api/productos/eliminar", json=[p_libre1["id_producto"], p_libre2["id_producto"]], headers=h["admin"])
    assert r_del.status_code == 204
    with Session(engine) as db:
        assert db.get(Producto, p_libre1["id_producto"]) is None
        assert db.get(Producto, p_libre2["id_producto"]) is None
        auds = db.query(AuditoriaOperacion).filter_by(accion="PRODUCTO_ELIMINADO").all()
        ids_aud = {a.id_referencia for a in auds}
        assert {p_libre1["id_producto"], p_libre2["id_producto"]}.issubset(ids_aud)

    # cambiar_estado registra id_usuario del actor (no 0)
    r_est = c.patch(f"/api/productos/{prod_con_hist}/estado", json={"activo": False}, headers=h["admin"])
    assert r_est.status_code == 200
    with Session(engine) as db:
        aud_des = db.query(AuditoriaOperacion).filter_by(accion="PRODUCTO_DESACTIVADO", id_referencia=prod_con_hist).first()
        assert aud_des is not None and aud_des.id_usuario == 1


# =====================================================================
# RF-25 y Facturación
# =====================================================================

def test_rf25_factura_asociada_a_orden_bloqueada_y_consistencia_detalles(env_corr):
    c, h, engine = env_corr
    prod = _crear_producto(c, h["admin"], stock=10, pvp=20.0)

    # Crear factura, asociarla a la orden y agregar detalle
    fac = c.post("/api/facturas", json={"costo_total": 0.0, "cliente_nombre": "Cliente Orden"}, headers=h["admin"]).json()
    id_fac = fac["id_factura"]
    reg = c.post("/api/registros", json={"id_vehiculo": 1, "flujo_integrado": False}, headers=h["admin"]).json()
    assert c.put(f"/api/registros/{reg['id_registro']}/factura", json={"idFactura": id_fac}, headers=h["admin"]).status_code == 200

    r_det = c.post(
        "/api/detalles-factura",
        json={"id_factura": id_fac, "id_producto": prod["id_producto"], "cantidad": 2},
        headers=h["admin"],
    )
    assert r_det.status_code == 201, r_det.text

    # No permite sobrescribir costo_total inconsistente en PUT /api/facturas/{id} cuando ya tiene detalles
    r_put_bad = c.put(f"/api/facturas/{id_fac}", json={"costo_total": 999.0}, headers=h["admin"])
    assert r_put_bad.status_code == 400

    # Actualizar otro campo sin alterar costo_total mantiene consistente costo_total=40.0
    r_put_ok = c.put(f"/api/facturas/{id_fac}", json={"cliente_nombre": "Cliente Actualizado"}, headers=h["admin"])
    assert r_put_ok.status_code == 200
    assert r_put_ok.json()["costo_total"] == 40.0

    # Eliminar factura asociada a una orden directamente DEBE bloquearse (400)
    r_del_bloq = c.delete(f"/api/facturas/{id_fac}", headers=h["admin"])
    assert r_del_bloq.status_code == 400
    assert "asociada a una orden de trabajo" in r_del_bloq.text
    with Session(engine) as db:
        assert db.get(Factura, id_fac) is not None
        assert db.get(Producto, prod["id_producto"]).stock == 8
        assert db.get(Registro, reg["id_registro"]).id_factura == id_fac

    # Producto desactivado no se puede agregar en DetalleFacturaService.crear
    prod2 = _crear_producto(c, h["admin"], stock=5, activo=False)
    fac2 = c.post("/api/facturas", json={"costo_total": 0.0, "cliente_nombre": "Factura Independiente"}, headers=h["admin"]).json()
    r_det_inact = c.post(
        "/api/detalles-factura",
        json={"id_factura": fac2["id_factura"], "id_producto": prod2["id_producto"], "cantidad": 1},
        headers=h["admin"],
    )
    assert r_det_inact.status_code == 400


def test_rf25_venta_directa_validaciones_usuario_404_y_alerta_stock(env_corr):
    c, h, _ = env_corr
    prod = _crear_producto(c, h["admin"], stock=5, stock_minimo=3, pvp=15.0)

    # id_usuario inexistente -> 404 (no 409 FK)
    r_u404 = c.post(
        "/api/productos/venta-directa",
        json={"id_producto": prod["id_producto"], "cantidad": 1, "id_usuario": 9999},
        headers=h["admin"],
    )
    assert r_u404.status_code == 404

    # Validaciones en campos planos: correo malo, teléfono malo, cédula longitud mala, nombre con dígitos
    assert c.post(
        "/api/productos/venta-directa",
        json={"id_producto": prod["id_producto"], "cantidad": 1, "cliente_correo": "bad@gamil.com"},
        headers=h["admin"],
    ).status_code == 400

    assert c.post(
        "/api/productos/venta-directa",
        json={"id_producto": prod["id_producto"], "cantidad": 1, "cliente_telefono": "12345"},
        headers=h["admin"],
    ).status_code == 400

    assert c.post(
        "/api/productos/venta-directa",
        json={"id_producto": prod["id_producto"], "cantidad": 1, "cliente_cedula": "123456"},
        headers=h["admin"],
    ).status_code == 400

    assert c.post(
        "/api/productos/venta-directa",
        json={"id_producto": prod["id_producto"], "cantidad": 1, "cliente_nombre": "Juan 123"},
        headers=h["admin"],
    ).status_code == 400

    # Venta válida deja stock en 3 (== stock_minimo 3) -> incluye alertas_stock_minimo en raíz
    r_ok = c.post(
        "/api/productos/venta-directa",
        json={
            "id_producto": prod["id_producto"],
            "cantidad": 2,
            "id_usuario": 4,
            "cliente_nombre": "Cliente Prueba",
            "cliente_cedula": "1710034065",
            "cliente_telefono": "0991112233",
            "cliente_correo": "cliente@gmail.com",
            "metodo_pago": "EFECTIVO",
        },
        headers=h["admin"],
    )
    assert r_ok.status_code == 200, r_ok.text
    data = r_ok.json()
    assert len(data["alertas_stock_minimo"]) == 1
    assert data["alertas_stock_minimo"][0]["id_producto"] == prod["id_producto"]
    assert data["alertas_stock_minimo"][0]["stock_actual"] == 3


def test_rf25_reserva_item_valida_cupo_presupuesto_y_audita_reserva_creada(env_corr):
    c, h, engine = env_corr
    pa = _crear_producto(c, h["admin"], stock=10)
    pb = _crear_producto(c, h["admin"], stock=10)

    # Orden integrada con recepción, diagnóstico y presupuesto aprobado solo para pa (x2)
    r_rec = c.post(
        "/api/recepciones",
        json={
            "id_vehiculo": 1,
            "id_encargado": 2,
            "kilometraje": 10000,
            "foto_frente": "/static/f.png",
            "foto_posterior": "/static/p.png",
            "foto_lateral_izq": "/static/i.png",
            "foto_lateral_der": "/static/d.png",
            "firma_cliente": "/static/firma.png",
            "crear_orden_automatica": True,
        },
        headers=h["admin"],
    )
    assert r_rec.status_code == 201
    id_reg = r_rec.json()["id_registro"]

    assert c.post(
        "/api/diagnosticos",
        json={
            "id_vehiculo": 1,
            "id_mecanico": 2,
            "id_registro": id_reg,
            "origen_diagnostico": "CRITERIO_TECNICO",
            "observaciones_generales": "Desgaste de pastillas",
            "detalles": [],
        },
        headers=h["admin"],
    ).status_code == 201

    pres = c.post(
        "/api/presupuestos",
        json={
            "id_registro": id_reg,
            "id_vehiculo": 1,
            "aprobar_inmediatamente": True,
            "items": [{"tipo_item": "REPUESTO", "id_producto": pa["id_producto"], "descripcion": pa["nombre"], "cantidad": 2, "precio_unitario": 25.0}],
        },
        headers=h["admin"],
    ).json()

    # Repuesto pb NO aprobado -> 400
    r_no_aprob = c.post("/api/reservas", json={"id_registro": id_reg, "id_producto": pb["id_producto"], "cantidad": 1}, headers=h["admin"])
    assert r_no_aprob.status_code == 400

    # Superar cupo de pa (pedir 3 > 2) -> 400
    r_exc = c.post("/api/reservas", json={"id_registro": id_reg, "id_producto": pa["id_producto"], "cantidad": 3}, headers=h["admin"])
    assert r_exc.status_code == 400

    # Dentro del cupo (x2) -> 201 + auditoría RESERVA_CREADA
    r_ok = c.post("/api/reservas", json={"id_registro": id_reg, "id_producto": pa["id_producto"], "cantidad": 2, "id_presupuesto": pres["id_presupuesto"]}, headers=h["admin"])
    assert r_ok.status_code == 201, r_ok.text
    id_res = r_ok.json()["id_reserva"]
    with Session(engine) as db:
        aud = db.query(AuditoriaOperacion).filter_by(accion="RESERVA_CREADA", id_referencia=id_res).first()
        assert aud is not None


# =====================================================================
# RF-26 y RF-27: Alertas en ajuste/reservas y CSV paginado/filtrado por rol
# =====================================================================

def test_rf26_rf27_alertas_en_ajuste_reservas_y_exportacion_csv_lotes_y_roles(env_corr):
    c, h, _ = env_corr
    prod = _crear_producto(c, h["admin"], stock=10, stock_minimo=4, costo=11.0, pvp=22.0, proveedor="Prov Oculto")

    # 1. Ajuste que baja a stock mínimo (10 -> 3 <= 4) incluye alerta_stock_minimo, sin_stock, mensaje_alerta
    r_aj = c.post(
        "/api/kardex/ajuste",
        json={"id_producto": prod["id_producto"], "nuevo_stock": 3, "motivo": "Conteo físico semanal"},
        headers=h["admin"],
    )
    assert r_aj.status_code == 201, r_aj.text
    aj = r_aj.json()
    assert aj["alerta_stock_minimo"] is True
    assert aj["sin_stock"] is False
    assert "ALERTA DE STOCK" in aj["mensaje_alerta"]

    # 2. Reserva individual que deja disponible == 0 (3 -> disponible 0) incluye sin_stock=True y alerta_stock_minimo=True
    reg = c.post("/api/registros", json={"id_vehiculo": 1, "id_encargado": 2, "flujo_integrado": False}, headers=h["admin"]).json()
    r_res = c.post(
        "/api/reservas",
        json={"id_registro": reg["id_registro"], "id_producto": prod["id_producto"], "cantidad": 3},
        headers=h["admin"],
    )
    assert r_res.status_code == 201, r_res.text
    res_data = r_res.json()
    assert res_data["alerta_stock_minimo"] is True
    assert res_data["sin_stock"] is True
    assert "ALERTA DE STOCK" in res_data["mensaje_alerta"]

    # Liberar reserva y probar reserva de presupuesto con alertas
    assert c.post(f"/api/reservas/{res_data['id_reserva']}/liberar", headers=h["admin"]).status_code == 200
    pres = c.post(
        "/api/presupuestos",
        json={
            "id_registro": reg["id_registro"],
            "id_vehiculo": 1,
            "aprobar_inmediatamente": True,
            "items": [{"tipo_item": "REPUESTO", "id_producto": prod["id_producto"], "descripcion": prod["nombre"], "cantidad": 3, "precio_unitario": 22.0}],
        },
        headers=h["admin"],
    ).json()
    r_res_pres = c.post(f"/api/reservas/presupuesto/{pres['id_presupuesto']}", headers=h["admin"])
    assert r_res_pres.status_code == 201, r_res_pres.text
    rp = r_res_pres.json()
    assert rp["alerta_stock_minimo"] is True
    assert rp["sin_stock"] is True
    assert "ALERTA DE STOCK" in rp["mensaje_alerta"]

    # 3. Exportar CSV: ADMIN ve Precio_Unitario, Costo_Unitario, Proveedor y header X-Export-Truncated
    assert c.post(
        "/api/kardex/entrada",
        json={"codigo_barras": prod["codigo_barras"], "cantidad": 2, "id_registro": None, "motivo": "Reposición"},
        headers=h["admin"],
    ).status_code == 201
    assert c.post(
        "/api/kardex/salida",
        json={"codigo_barras": prod["codigo_barras"], "cantidad": 1, "id_registro": reg["id_registro"], "motivo": "Consumo orden"},
        headers=h["mec_cons"],
    ).status_code == 200

    csv_admin = c.get("/api/kardex/exportar", headers=h["admin"])
    assert csv_admin.status_code == 200
    assert csv_admin.headers.get("X-Export-Truncated") == "false"
    cab_admin = csv_admin.text.splitlines()[0]
    assert "Precio_Unitario" in cab_admin
    assert "Costo_Unitario" in cab_admin
    assert "Proveedor" in cab_admin
    assert "Prov Oculto" in csv_admin.text

    # Mecánico SIN inventario_entradas NO recibe Costo_Unitario ni Proveedor en CSV
    csv_mec = c.get("/api/kardex/exportar", headers=h["mec_cons"])
    assert csv_mec.status_code == 200
    cab_mec = csv_mec.text.splitlines()[0]
    cols_mec = cab_mec.split(",")
    assert "Precio_Unitario" in cols_mec
    assert "Costo_Unitario" not in cols_mec
    assert "Proveedor" not in cols_mec
    assert "Prov Oculto" not in csv_mec.text
