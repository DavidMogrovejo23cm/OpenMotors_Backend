"""Suite de regresión integral de inventario, órdenes, calidad, finanzas, idempotencia y respaldos.

Autocontenida dentro del repositorio (sin rutas absolutas ni dependencias externas).
Cubre:
  1. Devoluciones, reservas RETIRADO y consumo_neto + 5 invariantes de inventario.
  2. Estados y aprobaciones de órdenes en backend (flujo integrado, parciales y daños adicionales).
  3. Invalidación de control de calidad tras cambios relevantes en trabajos/bitácoras/daños.
  4. Ventas de mostrador con método de pago, conciliación financiera y coherencia con caja.
  5. Idempotencia post-guardado, 409 en conflicto de payload y nuevas claves en cambios deliberados.
  6. Restauración y respaldos: validación previa, rollback, secuencias PG sin silenciar y staging.
  8. Unificación de asignación de mecánicos (un solo PRINCIPAL coherente con Registro.id_encargado).
"""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
import uuid
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from app.core.database import Base, SessionLocal, engine
from app.core.exceptions import BusinessValidationError
from app.core.seeder import init_db_and_seed
from app.main import app
from app.modules.facturacion.models import Factura
from app.modules.finanzas.models import MovimientoCaja, PagoEmpleado
from app.modules.inventario.models import Categoria, MovimientoKardex, Producto, ReservaRepuesto
from app.modules.inventario.movimientos import consumo_neto, devoluciones_orden
from app.modules.sistema.auditoria import AuditoriaOperacion
from app.modules.sistema.backup import BackupService
from app.modules.taller.models import ControlCalidad, OrdenMecanico, Registro


@pytest.fixture()
def ctx():
    """Base de datos limpia + cliente HTTP + usuarios/vehículo/producto semilla."""
    Base.metadata.drop_all(bind=engine)
    init_db_and_seed()
    with TestClient(app) as client:
        r_admin = client.post("/api/usuarios/login", json={"nombre_usuario": "admin", "contrasena": "123456"})
        assert r_admin.status_code == 200
        admin_tok = r_admin.json()["token"]
        admin_id = r_admin.json()["id_usuario"]
        h_admin = {"Authorization": f"Bearer {admin_tok}"}

        # Crear cliente, 2 mecánicos, vehículo, categoría y 2 productos
        def _crear_usuario(username: str, correo: str, rol_nombre: str, cedula: str):
            nombre_limpio = username.replace("_", " ").title()
            r = client.post(
                "/api/usuarios",
                json={
                    "nombre_completo": f"Usuario {nombre_limpio}",
                    "nombre_usuario": username,
                    "correo": correo,
                    "contrasena": "Password123!",
                    "telefono": "0990001111",
                    "cedula": cedula,
                },
                headers=h_admin,
            )
            assert r.status_code == 201, r.text
            uid = r.json()["id_usuario"]
            if rol_nombre != "CLIENTE":
                roles = client.get("/api/rol", headers=h_admin).json()
                rol_id = next(x["id_rol"] for x in roles if x["nombre"] == rol_nombre)
                ra = client.post(
                    "/api/usuario_rol/asignar",
                    json={"id_usuario": uid, "id_rol": rol_id},
                    headers=h_admin,
                )
                assert ra.status_code in (200, 201), ra.text
            rl = client.post("/api/usuarios/login", json={"nombre_usuario": username, "contrasena": "Password123!"})
            assert rl.status_code == 200, rl.text
            return {"id": uid, "headers": {"Authorization": f"Bearer {rl.json()['token']}"}}

        cliente = _crear_usuario("cli_reg", "cli_reg@test.local", "CLIENTE", "1712345600")
        mec1 = _crear_usuario("mec_uno", "mec_uno@test.local", "MECANICO", "1712345618")
        mec2 = _crear_usuario("mec_dos", "mec_dos@test.local", "MECANICO", "1712345626")

        # Otorgar permiso de consumo al mecánico 1
        client.put(f"/api/usuarios/{mec1['id']}/permisos", json={"permisos": ["inventario_consumos"]}, headers=h_admin)

        rv = client.post(
            "/api/vehiculos",
            json={"marca": "Toyota", "modelo": "Corolla", "anio": 2021, "placa": "REG-001", "id_usuario": cliente["id"]},
            headers=h_admin,
        )
        assert rv.status_code == 201, rv.text
        veh_id = rv.json()["id_vehiculo"]

        rc = client.post("/api/categorias", json={"nombre": "Repuestos Integridad"}, headers=h_admin)
        assert rc.status_code == 201, rc.text
        cat_id = rc.json()["id_categoria"]

        def _crear_producto(sku: str, barcode: str, nombre: str, stock: int, costo: float = 10.0, pvp: float = 20.0):
            rp = client.post(
                "/api/productos",
                json={
                    "codigo_personal": sku,
                    "codigo_barras": barcode,
                    "nombre": nombre,
                    "id_categoria": cat_id,
                    "costo": costo,
                    "pvp": pvp,
                    "stock": stock,
                    "stock_minimo": 2,
                },
                headers=h_admin,
            )
            assert rp.status_code == 201, rp.text
            return rp.json()

        prod_a = _crear_producto("INT-A", "779000000101", "Pastillas Freno A", stock=10, costo=15.0, pvp=30.0)
        prod_b = _crear_producto("INT-B", "779000000102", "Filtro Aceite B", stock=10, costo=5.0, pvp=12.0)

        yield {
            "client": client,
            "admin_id": admin_id,
            "h_admin": h_admin,
            "cliente": cliente,
            "mec1": mec1,
            "mec2": mec2,
            "veh_id": veh_id,
            "cat_id": cat_id,
            "prod_a": prod_a,
            "prod_b": prod_b,
        }


def _verificar_invariantes_inventario(id_producto: int) -> Producto:
    """Comprueba las 5 invariantes de integridad en base de datos para un producto."""
    with SessionLocal() as db:
        prod = db.query(Producto).filter_by(id_producto=id_producto).first()
        assert prod is not None
        assert prod.stock >= 0, f"stock negativo: {prod.stock}"
        assert prod.stock_reservado >= 0, f"stock_reservado negativo: {prod.stock_reservado}"
        assert prod.stock_disponible == prod.stock - prod.stock_reservado
        assert prod.stock_disponible >= 0, f"disponible negativo: {prod.stock_disponible}"

        suma_reservas_activas = sum(
            int(r.cantidad or 0)
            for r in db.query(ReservaRepuesto)
            .filter_by(id_producto=id_producto, estado="RESERVADO")
            .all()
        )
        assert suma_reservas_activas == prod.stock_reservado, (
            f"Desfase reservas: BD={suma_reservas_activas} vs prod.stock_reservado={prod.stock_reservado}"
        )

        # Reconstrucción exacta desde Kardex
        movs = (
            db.query(MovimientoKardex)
            .filter_by(id_producto=id_producto)
            .order_by(MovimientoKardex.id_movimiento.asc())
            .all()
        )
        stock_kardex = 0
        for m in movs:
            assert m.stock_anterior == stock_kardex, (
                f"Cadena Kardex rota en mov #{m.id_movimiento}: anterior={m.stock_anterior} != {stock_kardex}"
            )
            if m.tipo_movimiento == "ENTRADA":
                stock_kardex += int(m.cantidad)
            elif m.tipo_movimiento == "SALIDA":
                stock_kardex -= int(m.cantidad)
            elif m.tipo_movimiento == "AJUSTE":
                stock_kardex = int(m.stock_nuevo)
            assert m.stock_nuevo == stock_kardex
        assert stock_kardex == prod.stock, f"Kardex={stock_kardex} != stock={prod.stock}"
        return prod


def _crear_orden_integrada_con_presupuesto(
    ctx: dict,
    *,
    items_presupuesto: list[dict],
    decision: str = "APROBADO_TOTAL",
    items_aprobados_idx: list[int] | None = None,
) -> tuple[int, int]:
    """Crea una orden con recepción completa, diagnóstico y presupuesto (aprobado total o parcial)."""
    c = ctx["client"]
    h = ctx["h_admin"]

    r_rec = c.post(
        "/api/recepciones",
        json={
            "id_vehiculo": ctx["veh_id"],
            "id_encargado": ctx["mec1"]["id"],
            "kilometraje": 50000,
            "nivel_combustible": "1/2",
            "sin_danos_previos": True,
            "foto_frente": "https://img.test/f.jpg",
            "foto_posterior": "https://img.test/p.jpg",
            "foto_lateral_izq": "https://img.test/li.jpg",
            "foto_lateral_der": "https://img.test/ld.jpg",
            "firma_cliente": "data:image/png;base64,iVBORw0KGgo=",
            "crear_orden_automatica": True,
        },
        headers=h,
    )
    assert r_rec.status_code == 201, r_rec.text
    id_reg = r_rec.json()["id_registro"]
    id_rec = r_rec.json()["id_recepcion"]

    r_diag = c.post(
        "/api/diagnosticos",
        json={
            "id_vehiculo": ctx["veh_id"],
            "id_mecanico": ctx["mec1"]["id"],
            "id_registro": id_reg,
            "id_recepcion": id_rec,
            "kilometraje_ingreso": 50000,
            "origen_diagnostico": "CRITERIO_TECNICO",
            "observaciones_generales": "Desgaste detectado",
            "detalles": [{"sistema": "FRENOS", "parte": "Pastillas", "estado": "CRITICO", "observacion": "Cambiar"}],
        },
        headers=h,
    )
    assert r_diag.status_code == 201, r_diag.text

    r_pres = c.post(
        "/api/presupuestos",
        json={
            "id_registro": id_reg,
            "id_vehiculo": ctx["veh_id"],
            "items": items_presupuesto,
        },
        headers=h,
    )
    assert r_pres.status_code == 201, r_pres.text
    pres = r_pres.json()
    id_pres = pres["id_presupuesto"]

    r_env = c.post(f"/api/presupuestos/{id_pres}/enviar", headers=h)
    assert r_env.status_code == 200, r_env.text

    dec_body: dict = {"decision": decision}
    if decision == "APROBADO_PARCIAL":
        assert items_aprobados_idx is not None
        dec_body["items_aprobados_ids"] = [pres["items"][i]["id_item"] for i in items_aprobados_idx]

    r_dec = c.post(f"/api/presupuestos/{id_pres}/decision", json=dec_body, headers=ctx["cliente"]["headers"])
    assert r_dec.status_code == 200, r_dec.text
    return id_reg, id_pres


# ============================================================================
# PUNTO 1: DEVOLUCIONES, RESERVAS Y CONSUMO
# ============================================================================

def test_punto1_retirar_devolver_y_volver_a_retirar_no_descuenta_de_mas(ctx):
    """Caso central: reservar 2 -> retirar 2 -> devolver 1 -> reservar 1 -> retirar 1 => consumo neto exacto = 2."""
    c = ctx["client"]
    h = ctx["h_admin"]
    pa = ctx["prod_a"]

    id_reg, id_pres = _crear_orden_integrada_con_presupuesto(
        ctx,
        items_presupuesto=[
            {"tipo_item": "REPUESTO", "id_producto": pa["id_producto"], "descripcion": pa["nombre"], "cantidad": 2, "precio_unitario": 30.0},
        ],
    )

    # 1. Reservar 2 (stock=10, reservado=2, disponible=8)
    r1 = c.post("/api/reservas", json={"id_registro": id_reg, "id_producto": pa["id_producto"], "cantidad": 2}, headers=h)
    assert r1.status_code == 201, r1.text
    res1_id = r1.json()["id_reserva"]
    p = _verificar_invariantes_inventario(pa["id_producto"])
    assert (p.stock, p.stock_reservado, p.stock_disponible) == (10, 2, 8)

    # 2. Retirar reserva de 2 (stock=8, reservado=0, disponible=8, consumo_neto=2)
    op_ret1 = f"ret1-{uuid.uuid4().hex}"
    rr1 = c.post(f"/api/reservas/{res1_id}/retirar", params={"id_operacion": op_ret1}, headers=h)
    assert rr1.status_code == 200, rr1.text
    p = _verificar_invariantes_inventario(pa["id_producto"])
    assert (p.stock, p.stock_reservado, p.stock_disponible) == (8, 0, 8)

    # Reintentar retiro con el mismo id_operacion NO duplica descuento ni falla
    rr1_dup = c.post(f"/api/reservas/{res1_id}/retirar", params={"id_operacion": op_ret1}, headers=h)
    assert rr1_dup.status_code == 200, rr1_dup.text
    p = _verificar_invariantes_inventario(pa["id_producto"])
    assert (p.stock, p.stock_reservado, p.stock_disponible) == (8, 0, 8)

    # 3. Devolver 1 unidad de la orden (stock=9, consumo_neto=1)
    op_dev1 = f"dev1-{uuid.uuid4().hex}"
    rdev = c.post(
        "/api/kardex/entrada",
        json={
            "codigo_barras": pa["codigo_barras"],
            "cantidad": 1,
            "id_registro": id_reg,
            "origen": "DEVOLUCION_TALLER",
            "motivo": "Una unidad vino defectuosa",
            "id_operacion": op_dev1,
        },
        headers=h,
    )
    assert rdev.status_code == 201, rdev.text
    # Reintento idempotente de devolución
    rdev_dup = c.post(
        "/api/kardex/entrada",
        json={
            "codigo_barras": pa["codigo_barras"],
            "cantidad": 1,
            "id_registro": id_reg,
            "origen": "DEVOLUCION_TALLER",
            "motivo": "Una unidad vino defectuosa",
            "id_operacion": op_dev1,
        },
        headers=h,
    )
    assert rdev_dup.status_code == 201
    p = _verificar_invariantes_inventario(pa["id_producto"])
    assert (p.stock, p.stock_reservado, p.stock_disponible) == (9, 0, 9)
    with SessionLocal() as db:
        assert consumo_neto(db, id_reg, pa["id_producto"]) == 1
        assert devoluciones_orden(db, id_reg, pa["id_producto"]) == 1

    # La devolución también descontó el presupuesto. Para volver a utilizar una
    # unidad debe aprobarse de nuevo; el historial de reservas sigue intacto.
    presupuesto = c.get(f"/api/presupuestos/{id_pres}", headers=h).json()
    assert presupuesto["items"][0]["cantidad"] == 1
    assert presupuesto["total_aprobado"] == 30
    ajuste = c.put(f"/api/presupuestos/{id_pres}", headers=h, json={
        "items": [{"tipo_item": "REPUESTO", "id_producto": pa["id_producto"],
                   "descripcion": pa["nombre"], "cantidad": 2, "precio_unitario": 30.0}],
        "aprobar_inmediatamente": True,
    })
    assert ajuste.status_code == 200, ajuste.text

    # 4. Volver a reservar 1 y retirar 1 => DEBE descontar exactamente 1 (stock 9 -> 8, consumo_neto 1 -> 2)
    r2 = c.post("/api/reservas", json={"id_registro": id_reg, "id_producto": pa["id_producto"], "cantidad": 1}, headers=h)
    assert r2.status_code == 201, r2.text
    res2_id = r2.json()["id_reserva"]
    rr2 = c.post(f"/api/reservas/{res2_id}/retirar", headers=h)
    assert rr2.status_code == 200, rr2.text
    p = _verificar_invariantes_inventario(pa["id_producto"])
    assert (p.stock, p.stock_reservado, p.stock_disponible) == (8, 0, 8)
    with SessionLocal() as db:
        assert consumo_neto(db, id_reg, pa["id_producto"]) == 2
        # Historial conservado (ambas reservas en RETIRADO, sin sobrescribir historial)
        retiradas = db.query(ReservaRepuesto).filter_by(id_registro=id_reg, estado="RETIRADO").all()
        assert len(retiradas) == 2

    # 5. Completar bitácora, calidad y cobro de Nota de Venta => NO vuelve a descontar stock!
    assert c.post("/api/reparaciones/bitacora", json={"id_registro": id_reg, "horas_trabajadas": 1.0, "descripcion_trabajo": "Instalación completa"}, headers=h).status_code == 201
    assert c.post("/api/reparaciones/control-calidad", json={"id_registro": id_reg, "paso_inspeccion": True, "observaciones": "OK"}, headers=h).status_code == 201
    r_nv = c.post("/api/notas-venta/preparar", json={"id_registro": id_reg}, headers=h)
    assert r_nv.status_code == 201, r_nv.text
    id_nv = r_nv.json()["id_nota_venta"]
    r_pag = c.post(f"/api/notas-venta/{id_nv}/confirmar-pago", json={"monto_recibido": 60.0, "metodo_pago": "EFECTIVO"}, headers=h)
    assert r_pag.status_code == 200, r_pag.text

    p = _verificar_invariantes_inventario(pa["id_producto"])
    assert (p.stock, p.stock_reservado, p.stock_disponible) == (8, 0, 8)


def test_punto1_devolucion_total_multiples_reservas_y_consumo_directo(ctx):
    """Devolución total + consumo directo previo + varias reservas sobre el mismo producto."""
    c = ctx["client"]
    h = ctx["h_admin"]
    pa = ctx["prod_a"]

    id_reg, _ = _crear_orden_integrada_con_presupuesto(
        ctx,
        items_presupuesto=[
            {"tipo_item": "REPUESTO", "id_producto": pa["id_producto"], "descripcion": pa["nombre"], "cantidad": 4, "precio_unitario": 30.0},
        ],
    )

    # Reservar 2 (res A) y reservar 1 (res B) sobre el mismo producto
    ra = c.post("/api/reservas", json={"id_registro": id_reg, "id_producto": pa["id_producto"], "cantidad": 2}, headers=h)
    rb = c.post("/api/reservas", json={"id_registro": id_reg, "id_producto": pa["id_producto"], "cantidad": 1}, headers=h)
    assert ra.status_code == 201 and rb.status_code == 201
    p = _verificar_invariantes_inventario(pa["id_producto"])
    assert (p.stock, p.stock_reservado, p.stock_disponible) == (10, 3, 7)

    # Retirar res A (2 u.) => stock=8, reservado=1
    assert c.post(f"/api/reservas/{ra.json()['id_reserva']}/retirar", headers=h).status_code == 200
    p = _verificar_invariantes_inventario(pa["id_producto"])
    assert (p.stock, p.stock_reservado, p.stock_disponible) == (8, 1, 7)

    # Devolver totalmente las 2 u. => stock=10, reservado=1, consumo_neto=0
    assert c.post(
        "/api/kardex/entrada",
        json={"codigo_barras": pa["codigo_barras"], "cantidad": 2, "id_registro": id_reg, "origen": "DEVOLUCION_TALLER", "motivo": "Devolución total"},
        headers=h,
    ).status_code == 201
    with SessionLocal() as db:
        assert consumo_neto(db, id_reg, pa["id_producto"]) == 0

    # Consumo directo de 1 u. + retirar res B (1 u.): el consumo directo cubre res B sin doble descuento
    assert c.post(
        "/api/kardex/salida",
        json={"codigo_barras": pa["codigo_barras"], "cantidad": 1, "id_registro": id_reg, "origen": "TALLER_ORDEN", "motivo": "Consumo directo"},
        headers=h,
    ).status_code == 200
    assert c.post(f"/api/reservas/{rb.json()['id_reserva']}/retirar", headers=h).status_code == 200

    p = _verificar_invariantes_inventario(pa["id_producto"])
    assert (p.stock, p.stock_reservado, p.stock_disponible) == (9, 0, 9)
    with SessionLocal() as db:
        assert consumo_neto(db, id_reg, pa["id_producto"]) == 1


def test_punto1_rollback_stock_insuficiente_venta_multitem(ctx):
    """Si falla el segundo producto en venta multi-ítem, el primero NO descuenta stock ni crea factura."""
    c = ctx["client"]
    h = ctx["h_admin"]
    pa, pb = ctx["prod_a"], ctx["prod_b"]

    r = c.post(
        "/api/productos/venta-directa",
        json={
            "items": [
                {"id_producto": pa["id_producto"], "cantidad": 2},
                {"id_producto": pb["id_producto"], "cantidad": 999},
            ],
            "metodo_pago": "EFECTIVO",
        },
        headers=h,
    )
    assert r.status_code in (400, 422)
    assert _verificar_invariantes_inventario(pa["id_producto"]).stock == 10
    assert _verificar_invariantes_inventario(pb["id_producto"]).stock == 10
    with SessionLocal() as db:
        assert db.query(Factura).filter_by(origen_venta="INVENTARIO").count() == 0


# ============================================================================
# PUNTO 2: ESTADOS Y APROBACIONES DE ÓRDENES EN BACKEND
# ============================================================================

def test_punto2_validaciones_centralizadas_flujo_integrado_parcial_y_estados(ctx):
    """Bloquea consumo sin recepción/diagnóstico/aprobación, respeta aprobación parcial y bloquea FINALIZADA/ENTREGADA."""
    c = ctx["client"]
    h = ctx["h_admin"]
    pa, pb = ctx["prod_a"], ctx["prod_b"]

    # Crear recepción incompleta (sin firma ni 4 fotos) -> orden con flujo_integrado=True
    r_rec = c.post(
        "/api/recepciones",
        json={
            "id_vehiculo": ctx["veh_id"],
            "id_encargado": ctx["mec1"]["id"],
            "kilometraje": 10000,
            "nivel_combustible": "1/2",
            "sin_danos_previos": True,
            "crear_orden_automatica": True,
        },
        headers=h,
    )
    assert r_rec.status_code == 201
    id_reg = r_rec.json()["id_registro"]
    id_rec = r_rec.json()["id_recepcion"]

    # Reserva física sí permitida en orden abierta (se diferencia de autorización para consumir)
    r_res = c.post("/api/reservas", json={"id_registro": id_reg, "id_producto": pa["id_producto"], "cantidad": 1}, headers=h)
    assert r_res.status_code == 201, r_res.text
    id_res = r_res.json()["id_reserva"]

    # Retiro de reserva y salida directa BLOQUEADOS sin recepción completa
    assert c.post(f"/api/reservas/{id_res}/retirar", headers=h).status_code == 400
    assert c.post(
        "/api/kardex/salida",
        json={"codigo_barras": pa["codigo_barras"], "cantidad": 1, "id_registro": id_reg, "motivo": "Intento sin recepción"},
        headers=h,
    ).status_code == 400

    # Completar recepción -> sigue bloqueado sin diagnóstico ni presupuesto aprobado
    assert c.put(
        f"/api/recepciones/{id_rec}",
        json={
            "foto_frente": "https://img.test/f.jpg",
            "foto_posterior": "https://img.test/p.jpg",
            "foto_lateral_izq": "https://img.test/li.jpg",
            "foto_lateral_der": "https://img.test/ld.jpg",
            "firma_cliente": "data:image/png;base64,iVBORw0KGgo=",
        },
        headers=h,
    ).status_code == 200
    assert c.post(f"/api/reservas/{id_res}/retirar", headers=h).status_code == 400

    # Registrar diagnóstico -> sigue bloqueado sin presupuesto aprobado
    assert c.post(
        "/api/diagnosticos",
        json={
            "id_vehiculo": ctx["veh_id"],
            "id_mecanico": ctx["mec1"]["id"],
            "id_registro": id_reg,
            "id_recepcion": id_rec,
            "kilometraje_ingreso": 10000,
            "origen_diagnostico": "CRITERIO_TECNICO",
            "observaciones_generales": "Hallazgo",
            "detalles": [],
        },
        headers=h,
    ).status_code == 201
    assert c.post(f"/api/reservas/{id_res}/retirar", headers=h).status_code == 400

    # Crear presupuesto con 2 repuestos (A y B) y APROBAR PARCIALMENTE solo A (cantidad 1)
    r_pres = c.post(
        "/api/presupuestos",
        json={
            "id_registro": id_reg,
            "id_vehiculo": ctx["veh_id"],
            "items": [
                {"tipo_item": "REPUESTO", "id_producto": pa["id_producto"], "descripcion": pa["nombre"], "cantidad": 1, "precio_unitario": 30.0},
                {"tipo_item": "REPUESTO", "id_producto": pb["id_producto"], "descripcion": pb["nombre"], "cantidad": 1, "precio_unitario": 12.0},
            ],
        },
        headers=h,
    )
    pres = r_pres.json()
    assert c.post(f"/api/presupuestos/{pres['id_presupuesto']}/enviar", headers=h).status_code == 200
    assert c.post(
        f"/api/presupuestos/{pres['id_presupuesto']}/decision",
        json={"decision": "APROBADO_PARCIAL", "items_aprobados_ids": [pres["items"][0]["id_item"]]},
        headers=ctx["cliente"]["headers"],
    ).status_code == 200

    # Producto B (POSTERGADO) sigue BLOQUEADO tanto por kardex como por detalle de factura
    assert c.post(
        "/api/kardex/salida",
        json={"codigo_barras": pb["codigo_barras"], "cantidad": 1, "id_registro": id_reg, "motivo": "No aprobado"},
        headers=h,
    ).status_code == 400

    # Producto A (APROBADO x1): ahora retirar la reserva SÍ funciona
    assert c.post(f"/api/reservas/{id_res}/retirar", headers=h).status_code == 200
    # Exceder el cupo aprobado de A (pedir 1 más -> total 2 > 1 aprobado) BLOQUEADO
    assert c.post(
        "/api/kardex/salida",
        json={"codigo_barras": pa["codigo_barras"], "cantidad": 1, "id_registro": id_reg, "motivo": "Exceso"},
        headers=h,
    ).status_code == 400

    # Reportar daño adicional con producto B y aprobarlo => ahora SÍ autoriza consumir B
    r_dano = c.post(
        "/api/reparaciones/danos-adicionales",
        json={"id_registro": id_reg, "descripcion": "Fuga en filtro", "id_producto": pb["id_producto"], "costo_estimado": 12.0},
        headers=h,
    )
    assert r_dano.status_code == 201
    assert c.post(
        f"/api/reparaciones/danos-adicionales/{r_dano.json()['id_dano']}/decision",
        json={"aprobado": True},
        headers=ctx["cliente"]["headers"],
    ).status_code == 200
    assert c.post(
        "/api/kardex/salida",
        json={"codigo_barras": pb["codigo_barras"], "cantidad": 1, "id_registro": id_reg, "motivo": "Daño adicional aprobado"},
        headers=h,
    ).status_code == 200

    # Finalizar con calidad -> bloquear nuevas reservas y consumos en orden FINALIZADA (estado=2)
    assert c.post("/api/reparaciones/bitacora", json={"id_registro": id_reg, "horas_trabajadas": 1.5, "descripcion_trabajo": "Listo"}, headers=h).status_code == 201
    assert c.post("/api/reparaciones/control-calidad", json={"id_registro": id_reg, "paso_inspeccion": True, "observaciones": "OK"}, headers=h).status_code == 201
    assert c.post("/api/reservas", json={"id_registro": id_reg, "id_producto": pa["id_producto"], "cantidad": 1}, headers=h).status_code == 400
    assert c.post(
        "/api/kardex/salida",
        json={"codigo_barras": pa["codigo_barras"], "cantidad": 1, "id_registro": id_reg, "motivo": "En finalizada"},
        headers=h,
    ).status_code == 400

    # Cobrar y entregar -> bloquear también en ENTREGADA (estado=3)
    id_nv = c.post("/api/notas-venta/preparar", json={"id_registro": id_reg}, headers=h).json()["id_nota_venta"]
    assert c.post(f"/api/notas-venta/{id_nv}/confirmar-pago", json={"monto_recibido": 42.0, "metodo_pago": "EFECTIVO"}, headers=h).status_code == 200
    assert c.post(
        "/api/entregas",
        json={"id_registro": id_reg, "persona_recibe": "Cliente Test", "firma_cliente_entrega": "data:image/png;base64,iVBORw0KGgo="},
        headers=h,
    ).status_code == 201
    assert c.post("/api/reservas", json={"id_registro": id_reg, "id_producto": pa["id_producto"], "cantidad": 1}, headers=h).status_code == 400
    assert c.post(
        "/api/kardex/salida",
        json={"codigo_barras": pa["codigo_barras"], "cantidad": 1, "id_registro": id_reg, "motivo": "En entregada"},
        headers=h,
    ).status_code == 400

    _verificar_invariantes_inventario(pa["id_producto"])
    _verificar_invariantes_inventario(pb["id_producto"])


# ============================================================================
# PUNTO 3: TRABAJOS, CALIDAD Y ENTREGA
# ============================================================================

def test_punto3_cambios_en_trabajos_y_bitacora_invalidan_calidad_y_reabren_orden(ctx):
    """Cualquier cambio relevante en trabajos/bitácoras/daños reabre FINALIZADA -> EN_PROCESO y exige nueva calidad."""
    c = ctx["client"]
    h = ctx["h_admin"]

    id_reg, _ = _crear_orden_integrada_con_presupuesto(
        ctx,
        items_presupuesto=[{"tipo_item": "MANO_OBRA", "descripcion": "Afinamiento", "cantidad": 1, "precio_unitario": 50.0}],
    )

    # Crear 2 trabajos solicitados: 1 activo y 1 cancelado
    t1 = c.post(f"/api/registros/{id_reg}/trabajos", json={"titulo": "Ajuste válvulas", "tipo": "SOLICITADO"}, headers=h).json()
    t2 = c.post(f"/api/registros/{id_reg}/trabajos", json={"titulo": "Trabajo cancelado", "tipo": "ADICIONAL"}, headers=h).json()
    assert c.put(f"/api/registros/{id_reg}/trabajos/{t2['id_trabajo']}", json={"estado": "CANCELADO"}, headers=h).status_code == 200

    # Reportar daño adicional y rechazarlo (NO debe bloquear calidad)
    d_rej = c.post("/api/reparaciones/danos-adicionales", json={"id_registro": id_reg, "descripcion": "Rayón menor", "costo_estimado": 15.0}, headers=h).json()
    assert c.post(f"/api/reparaciones/danos-adicionales/{d_rej['id_dano']}/decision", json={"aprobado": False}, headers=ctx["cliente"]["headers"]).status_code == 200

    bit = c.post("/api/reparaciones/bitacora", json={"id_registro": id_reg, "horas_trabajadas": 2.0, "descripcion_trabajo": "Ajuste inicial"}, headers=h).json()

    # Trabajo t1 aún está PENDIENTE -> calidad debe BLOQUEARSE
    r_cc_block = c.post("/api/reparaciones/control-calidad", json={"id_registro": id_reg, "paso_inspeccion": True, "observaciones": "Intento"}, headers=h)
    assert r_cc_block.status_code == 400
    assert "pendientes" in r_cc_block.text.lower() or "trabajo" in r_cc_block.text.lower()

    # Completar t1 (t2 sigue CANCELADO y d_rej sigue RECHAZADO) -> calidad APROBADA (estado=2 FINALIZADA)
    assert c.put(f"/api/registros/{id_reg}/trabajos/{t1['id_trabajo']}", json={"estado": "COMPLETADO"}, headers=h).status_code == 200
    r_cc1 = c.post("/api/reparaciones/control-calidad", json={"id_registro": id_reg, "paso_inspeccion": True, "observaciones": "Inspección 1 OK"}, headers=h)
    assert r_cc1.status_code == 201
    assert r_cc1.json()["estado_orden"] == 2

    # 1) Editar la bitácora después de calidad aprobada -> reabre orden a EN_PROCESO (1) y bloquea cobro/entrega
    r_edit_bit = c.put(
        f"/api/reparaciones/bitacora/{bit['id_bitacora']}",
        json={"descripcion_trabajo": "Ajuste corregido tras ruido", "horas_trabajadas": 2.5},
        headers=h,
    )
    assert r_edit_bit.status_code == 200
    with SessionLocal() as db:
        reg = db.get(Registro, id_reg)
        assert reg.estado == 1
        assert reg.fecha_completado is None
        ev = db.query(AuditoriaOperacion).filter_by(accion="CALIDAD_INVALIDADA_POR_CAMBIO", id_referencia=id_reg).first()
        assert ev is not None and ev.id_usuario == ctx["admin_id"]

    # Cobro bloqueado hasta repetir control de calidad
    assert c.post("/api/notas-venta/preparar", json={"id_registro": id_reg}, headers=h).status_code == 400

    # Repetir calidad (Inspección 2) -> vuelve a FINALIZADA (2), conservando historial de 2 inspecciones
    r_cc2 = c.post("/api/reparaciones/control-calidad", json={"id_registro": id_reg, "paso_inspeccion": True, "observaciones": "Inspección 2 OK"}, headers=h)
    assert r_cc2.status_code == 201
    assert r_cc2.json()["estado_orden"] == 2

    # 2) Crear un nuevo TrabajoSolicitado en orden finalizada -> reabre a EN_PROCESO (1) y bloquea cobro
    t3 = c.post(f"/api/registros/{id_reg}/trabajos", json={"titulo": "Revisión extra", "tipo": "ADICIONAL"}, headers=h).json()
    with SessionLocal() as db:
        assert db.get(Registro, id_reg).estado == 1
    assert c.post("/api/notas-venta/preparar", json={"id_registro": id_reg}, headers=h).status_code == 400

    # Cancelar t3 y aprobar Inspección 3 -> permite cobrar y entregar
    assert c.put(f"/api/registros/{id_reg}/trabajos/{t3['id_trabajo']}", json={"estado": "CANCELADO"}, headers=h).status_code == 200
    assert c.post("/api/reparaciones/control-calidad", json={"id_registro": id_reg, "paso_inspeccion": True, "observaciones": "Inspección 3 OK"}, headers=h).status_code == 201
    with SessionLocal() as db:
        assert db.query(ControlCalidad).filter_by(id_registro=id_reg).count() == 3

    r_nv = c.post("/api/notas-venta/preparar", json={"id_registro": id_reg}, headers=h)
    assert r_nv.status_code == 201


# ============================================================================
# PUNTO 4: VENTAS DE MOSTRADOR Y FINANZAS
# ============================================================================

def test_punto4_conciliacion_financiera_metodos_mostrador_caja_y_anulacion(ctx):
    """Concilia ventas mostrador (efectivo/transferencia/tarjeta/histórico sin método), caja y anulaciones."""
    c = ctx["client"]
    h = ctx["h_admin"]
    pa, pb = ctx["prod_a"], ctx["prod_b"]

    # Abrir caja con $100.00
    r_open = c.post("/api/caja/apertura", json={"monto_inicial": 100.0, "observaciones": "Inicio turno"}, headers=h)
    assert r_open.status_code == 201, r_open.text

    # 1. Venta mostrador en EFECTIVO ($60.00 = 2 * $30) -> debe reflejarse en caja ($100 -> $160)
    r_v1 = c.post(
        "/api/productos/venta-directa",
        json={"items": [{"id_producto": pa["id_producto"], "cantidad": 2}], "metodo_pago": "EFECTIVO"},
        headers=h,
    )
    assert r_v1.status_code == 200, r_v1.text
    fac1_id = r_v1.json()["id_factura"]
    assert r_v1.json()["metodo_pago"] == "EFECTIVO"
    assert c.get("/api/caja/resumen", headers=h).json()["saldo_actual"] == 160.0

    # 2. Venta mostrador en TRANSFERENCIA ($24.00 = 2 * $12) -> NO toca caja (sigue $160)
    r_v2 = c.post(
        "/api/productos/venta-directa",
        json={
            "items": [{"id_producto": pb["id_producto"], "cantidad": 2}],
            "metodo_pago": "TRANSFERENCIA",
            "referencia_pago": "TRF-9988",
        },
        headers=h,
    )
    assert r_v2.status_code == 200, r_v2.text
    assert c.get("/api/caja/resumen", headers=h).json()["saldo_actual"] == 160.0

    # 3. Venta histórica SIN método de pago ($12.00) -> debe ir a SIN_CLASIFICAR, NUNCA a EFECTIVO
    r_v3 = c.post(
        "/api/productos/venta-directa",
        json={"items": [{"id_producto": pb["id_producto"], "cantidad": 1}]},
        headers=h,
    )
    assert r_v3.status_code == 200
    assert r_v3.json()["metodo_pago"] is None

    # 4. Reenviar comprobante NO duplica ingresos ni stock
    r_comp = c.post(
        "/api/productos/venta-comprobante",
        json={"correo": "cliente@test.local", "id_factura": fac1_id, "total": 60.0},
        headers=h,
    )
    assert r_comp.status_code == 200 and r_comp.json()["venta_guardada"] is True

    # 5. Conciliación financiera exacta: sum(desglose_metodos) == total_ingresos
    res_fin = c.get("/api/finanzas/resumen-periodo", headers=h).json()
    desg = res_fin["desglose_metodos"]
    assert res_fin["ingresos_mostrador"] == 96.0
    assert res_fin["total_ingresos"] == 96.0
    assert desg["EFECTIVO"] == 60.0
    assert desg["TRANSFERENCIA"] == 24.0
    assert desg["SIN_CLASIFICAR"] == 12.0
    assert round(sum(desg.values()), 2) == res_fin["total_ingresos"]
    assert res_fin["ingresos_sin_metodo_clasificado"] == 12.0

    # Reporte global de facturación concilia 1:1 con finanzas
    rep_nv = c.get("/api/notas-venta/reportes/financiero", headers=h).json()
    assert rep_nv["total_ingresos"] == res_fin["total_ingresos"]
    assert rep_nv["desglose_metodos"] == res_fin["desglose_metodos"]

    # 6. Anular venta en efectivo (#fac1_id) -> revierte stock (8 -> 10) y caja ($160 -> $100) y baja ingresos
    r_del = c.delete(f"/api/facturas/{fac1_id}", headers=h)
    assert r_del.status_code == 204
    assert _verificar_invariantes_inventario(pa["id_producto"]).stock == 10
    assert c.get("/api/caja/resumen", headers=h).json()["saldo_actual"] == 100.0
    res_fin2 = c.get("/api/finanzas/resumen-periodo", headers=h).json()
    assert res_fin2["total_ingresos"] == 36.0
    assert res_fin2["desglose_metodos"]["EFECTIVO"] == 0.0
    assert round(sum(res_fin2["desglose_metodos"].values()), 2) == res_fin2["total_ingresos"]


# ============================================================================
# PUNTO 5: IDEMPOTENCIA POST-GUARDADO Y CONFLICTO 409
# ============================================================================

def test_punto5_idempotencia_entrada_con_gasto_venta_y_409(ctx):
    """Reintento con mismo id_operacion no duplica stock, factura ni gasto; cambiar payload con misma clave da 409."""
    c = ctx["client"]
    h = ctx["h_admin"]
    pa = ctx["prod_a"]

    # Entrada con registrar_gasto=True + reintento idéntico
    op_in = f"in-{uuid.uuid4().hex}"
    body_in = {
        "codigo_barras": pa["codigo_barras"],
        "cantidad": 3,
        "costo_unitario": 15.0,
        "origen": "COMPRA_PROVEEDOR",
        "motivo": "Compra lote A",
        "registrar_gasto": True,
        "id_operacion": op_in,
    }
    r1 = c.post("/api/kardex/entrada", json=body_in, headers=h)
    r2 = c.post("/api/kardex/entrada", json=body_in, headers=h)
    assert r1.status_code == 201 and r2.status_code == 201
    assert _verificar_invariantes_inventario(pa["id_producto"]).stock == 13
    with SessionLocal() as db:
        assert db.query(PagoEmpleado).filter(PagoEmpleado.notas.contains("Compra lote A")).count() == 1

    # Reutilizar misma clave con distinta cantidad -> 409 Conflict
    r_conf = c.post("/api/kardex/entrada", json={**body_in, "cantidad": 4}, headers=h)
    assert r_conf.status_code == 409

    # Venta directa idempotente + 409 si cambia cantidad/método con misma clave
    op_sale = f"sale-{uuid.uuid4().hex}"
    body_sale = {
        "items": [{"id_producto": pa["id_producto"], "cantidad": 2}],
        "metodo_pago": "TARJETA",
        "id_operacion": op_sale,
    }
    sv1 = c.post("/api/productos/venta-directa", json=body_sale, headers=h)
    sv2 = c.post("/api/productos/venta-directa", json=body_sale, headers=h)
    assert sv1.status_code == 200 and sv2.status_code == 200
    assert sv1.json()["id_factura"] == sv2.json()["id_factura"]
    assert _verificar_invariantes_inventario(pa["id_producto"]).stock == 11

    sv_conf = c.post("/api/productos/venta-directa", json={**body_sale, "metodo_pago": "EFECTIVO"}, headers=h)
    assert sv_conf.status_code == 409


# ============================================================================
# PUNTO 6: RESTAURACIÓN Y RESPALDOS
# ============================================================================

def test_punto6_respaldo_validacion_previa_path_traversal_symlink_y_post_restore(ctx, tmp_path: Path):
    """Valida integridad/seguridad ANTES de mutar BD o archivos, y verifica post-restore sin colisión de ID."""
    bdir = tmp_path / "backups"
    uploads_dir = tmp_path / "uploads"
    uploads_dir.mkdir()
    (uploads_dir / "original.txt").write_text("evidencia-original", encoding="utf-8")

    with SessionLocal() as db:
        info = BackupService.crear_respaldo(
            db, backup_dir=bdir, uploads_dir=uploads_dir, responsable="TEST"
        )
        bid = info["backupId"]

        # Mutar estado actual para comprobar si un restore fallido lo protege
        cat_extra = Categoria(nombre="Cat-Post-Backup", descripcion="Debe sobrevivir si restore falla")
        db.add(cat_extra)
        db.commit()
        (uploads_dir / "nuevo_actual.txt").write_text("archivo-nuevo", encoding="utf-8")

        # Caso A: Paquete con symlink malicioso (con SHA-256 recalculado) -> falla ANTES de tocar BD ni uploads
        tar_path = bdir / info["archivoEvidencias"]
        tar_backup_bytes = tar_path.read_bytes()
        manifiesto_path = bdir / f"{bid}.manifest.json"
        manifiesto_orig = manifiesto_path.read_text(encoding="utf-8")

        with tarfile.open(tar_path, "w:gz") as tar:
            ti = tarfile.TarInfo(name="link_malo")
            ti.type = tarfile.SYMTYPE
            ti.linkname = "/etc/passwd"
            tar.addfile(ti)
        m_mod = json.loads(manifiesto_orig)
        m_mod["sha256Evidencias"] = hashlib.sha256(tar_path.read_bytes()).hexdigest()
        manifiesto_path.write_text(json.dumps(m_mod), encoding="utf-8")

        with pytest.raises(BusinessValidationError, match="no permitido|enlace"):
            BackupService.restaurar_respaldo(db, bid, backup_dir=bdir, uploads_destino=uploads_dir)
        # BD y archivos intactos!
        assert db.query(Categoria).filter_by(nombre="Cat-Post-Backup").first() is not None
        assert (uploads_dir / "nuevo_actual.txt").exists()

        # Caso B: Path traversal ../escape.txt -> falla ANTES de tocar BD ni uploads
        with tarfile.open(tar_path, "w:gz") as tar:
            data = b"pwn"
            ti = tarfile.TarInfo(name="../escape.txt")
            ti.size = len(data)
            tar.addfile(ti, io.BytesIO(data))
        m_mod["sha256Evidencias"] = hashlib.sha256(tar_path.read_bytes()).hexdigest()
        manifiesto_path.write_text(json.dumps(m_mod), encoding="utf-8")

        with pytest.raises(BusinessValidationError, match="Ruta insegura"):
            BackupService.restaurar_respaldo(db, bid, backup_dir=bdir, uploads_destino=uploads_dir)
        assert db.query(Categoria).filter_by(nombre="Cat-Post-Backup").first() is not None

        # Restaurar paquete legítimo original y ejecutar restauración válida
        tar_path.write_bytes(tar_backup_bytes)
        manifiesto_path.write_text(manifiesto_orig, encoding="utf-8")

        res = BackupService.restaurar_respaldo(db, bid, backup_dir=bdir, uploads_destino=uploads_dir)
        assert res["restaurado"] is True
        assert res["estado"] == "COMPLETO"
        assert res["respaldoPrevioId"] is not None
        assert "no existe atomicidad" in res["avisoConsistencia"].lower()
        # BD restaurada al punto del respaldo y uploads reemplazado sin mezclar archivos viejos
        assert db.query(Categoria).filter_by(nombre="Cat-Post-Backup").first() is None
        assert (uploads_dir / "original.txt").exists()
        assert not (uploads_dir / "nuevo_actual.txt").exists()

        # Insertar nuevo registro tras restaurar sin colisión de PK
        cat_after = Categoria(nombre="Cat-Tras-Restore", descripcion="OK")
        db.add(cat_after)
        db.commit()
        assert cat_after.id_categoria > 0

        # Verificar registro real en backup_ejecuciones.jsonl
        log_lines = [json.loads(x) for x in (bdir / "backup_ejecuciones.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
        acciones = [(e["accion"], e.get("estado")) for e in log_lines]
        assert ("RESTAURAR_ERROR", "FALLIDO_VALIDACION") in acciones
        assert ("RESTAURAR", "OK") in acciones


def test_punto6_error_secuencias_postgresql_no_se_silencia():
    """Comprueba que un fallo en setval de PostgreSQL lanza BusinessValidationError y no se silencia."""
    fake_db = MagicMock()
    # Simular que pg_get_serial_sequence devuelve un nombre y setval falla
    def _exec(stmt, params=None):
        sql = str(stmt)
        if "pg_get_serial_sequence" in sql:
            m = MagicMock()
            m.fetchone.return_value = ("categorias_id_categoria_seq",)
            return m
        if "SELECT MAX" in sql:
            m = MagicMock()
            m.fetchone.return_value = (42,)
            return m
        if "setval" in sql:
            raise RuntimeError("permission denied for sequence categorias_id_categoria_seq")
        return MagicMock()

    fake_db.execute.side_effect = _exec
    with pytest.raises(BusinessValidationError, match="secuencia PostgreSQL"):
        BackupService._sincronizar_secuencias_postgresql(fake_db)


def test_punto6_fallo_reemplazo_evidencias_conserva_previos_y_registra_estado_parcial(ctx, tmp_path: Path, monkeypatch):
    """Si el reemplazo del FS falla después del commit de BD, se conservan archivos previos y se registra estado real."""
    bdir = tmp_path / "backups_fail_fs"
    uploads_dir = tmp_path / "uploads_fail_fs"
    uploads_dir.mkdir()
    (uploads_dir / "v1.txt").write_text("v1", encoding="utf-8")

    with SessionLocal() as db:
        info = BackupService.crear_respaldo(db, backup_dir=bdir, uploads_dir=uploads_dir, responsable="TEST")
        (uploads_dir / "actual.txt").write_text("conservar-si-falla", encoding="utf-8")

        def _boom(staging_dir, destino_ev):
            raise OSError("Permiso denegado simulado al mover evidencias")

        monkeypatch.setattr(BackupService, "_reemplazar_directorio_evidencias", staticmethod(_boom))
        with pytest.raises(BusinessValidationError, match="falló el reemplazo de archivos"):
            BackupService.restaurar_respaldo(db, info["backupId"], backup_dir=bdir, uploads_destino=uploads_dir)

        assert (uploads_dir / "actual.txt").exists()
        log_lines = [json.loads(x) for x in (bdir / "backup_ejecuciones.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
        assert any(e["accion"] == "RESTAURAR_PARCIAL" and e["estado"] == "BD_RESTAURADA_ARCHIVOS_FALLIDOS" for e in log_lines)


# ============================================================================
# PUNTO 8: UNIFICACIÓN DE ASIGNACIÓN DE MECÁNICOS
# ============================================================================

def test_punto8_unificacion_asignacion_mecanico_unico_principal(ctx):
    """Ambas rutas de asignación garantizan exactamente 1 PRINCIPAL activo igual a Registro.id_encargado."""
    c = ctx["client"]
    h = ctx["h_admin"]

    id_reg, _ = _crear_orden_integrada_con_presupuesto(
        ctx,
        items_presupuesto=[{"tipo_item": "MANO_OBRA", "descripcion": "Servicio", "cantidad": 1, "precio_unitario": 20.0}],
    )

    # Inicialmente mec1 es PRINCIPAL; asignar mec2 como PRINCIPAL vía /api/reservas/asignar-mecanico/{id}
    r1 = c.post(
        f"/api/reservas/asignar-mecanico/{id_reg}",
        json={"id_mecanico": ctx["mec2"]["id"], "rol_orden": "PRINCIPAL"},
        headers=h,
    )
    assert r1.status_code == 200, r1.text
    assert r1.json()["id_encargado"] == ctx["mec2"]["id"]

    with SessionLocal() as db:
        reg = db.get(Registro, id_reg)
        principales = db.query(OrdenMecanico).filter_by(id_registro=id_reg, activo=True, rol_orden="PRINCIPAL").all()
        assert len(principales) == 1
        assert principales[0].id_mecanico == ctx["mec2"]["id"] == reg.id_encargado

    # Ahora devolver PRINCIPAL a mec1 vía /api/registros/{id}/mecanicos
    r2 = c.post(
        f"/api/registros/{id_reg}/mecanicos",
        json={"id_mecanico": ctx["mec1"]["id"], "rol_orden": "PRINCIPAL"},
        headers=h,
    )
    assert r2.status_code == 201, r2.text
    with SessionLocal() as db:
        reg = db.get(Registro, id_reg)
        principales = db.query(OrdenMecanico).filter_by(id_registro=id_reg, activo=True, rol_orden="PRINCIPAL").all()
        assert len(principales) == 1
        assert principales[0].id_mecanico == ctx["mec1"]["id"] == reg.id_encargado
