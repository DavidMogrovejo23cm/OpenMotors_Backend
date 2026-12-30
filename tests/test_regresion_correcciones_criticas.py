"""Pruebas de regresión para las 8 correcciones críticas de taller, inventario, facturación, finanzas y seguridad."""
from __future__ import annotations

from io import BytesIO
from PIL import Image
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.seeder import _seed_bootstrap_admin
from app.modules.facturacion.models import DetalleFactura, Factura, NotaDeVenta
from app.modules.finanzas.models import CierreCaja, MovimientoCaja, PagoEmpleado
from app.modules.finanzas.service import CajaService
from app.modules.inventario.models import Producto, ReservaRepuesto
from app.modules.taller.models import DanoAdicional, ItemPresupuesto, Presupuesto, Registro
from app.modules.roles.models import Rol, UsuarioRol
from app.modules.usuarios.models import Usuario
from tests.test_permisos import api  # noqa: F401


def _crear_orden_integrada_lista_para_cobro(client, headers, engine, pid_producto=1):
    """Crea recepción, diagnóstico, presupuesto ($50), reserva+retiro, bitácora y control de calidad."""
    r_ord = client.post(
        "/api/registros",
        json={"id_vehiculo": 1, "id_encargado": 2, "flujo_integrado": True, "kilometraje": 1000},
        headers=headers[1],
    )
    assert r_ord.status_code == 201, r_ord.text
    oid = r_ord.json()["id_registro"]

    r_rec = client.post(
        "/api/recepciones",
        json={
            "id_registro": oid,
            "id_vehiculo": 1,
            "kilometraje": 1000,
            "sin_danos_previos": True,
            "foto_frente": "/static/f.png",
            "foto_posterior": "/static/p.png",
            "foto_lateral_izq": "/static/i.png",
            "foto_lateral_der": "/static/d.png",
            "firma_cliente": "/static/firma.png",
            "crear_orden_automatica": False,
        },
        headers=headers[1],
    )
    assert r_rec.status_code == 201, r_rec.text

    r_diag = client.post(
        "/api/diagnosticos",
        json={
            "id_vehiculo": 1,
            "id_mecanico": 2,
            "id_registro": oid,
            "origen_diagnostico": "CRITERIO_TECNICO",
            "observaciones_generales": "Diagnóstico base",
            "detalles": [],
        },
        headers=headers[1],
    )
    assert r_diag.status_code == 201, r_diag.text

    r_pres = client.post(
        "/api/presupuestos",
        json={
            "id_registro": oid,
            "id_vehiculo": 1,
            "id_usuario": 4,
            "aprobar_inmediatamente": True,
            "consumir_repuestos": True,
            "items": [
                {"tipo_item": "MANO_OBRA", "descripcion": "Mano de obra", "cantidad": 1, "precio_unitario": 40.0},
                {"tipo_item": "REPUESTO", "id_producto": pid_producto, "descripcion": "Filtro", "cantidad": 1, "precio_unitario": 10.0},
            ],
        },
        headers=headers[1],
    )
    assert r_pres.status_code == 201, r_pres.text

    r_bit = client.post(
        "/api/reparaciones/bitacora",
        json={"id_registro": oid, "id_mecanico": 2, "horas_trabajadas": 1.0, "descripcion_trabajo": "Instalación completa"},
        headers=headers[1],
    )
    assert r_bit.status_code == 201, r_bit.text

    r_cc = client.post(
        "/api/reparaciones/control-calidad",
        json={"id_registro": oid, "paso_inspeccion": True, "observaciones": "Aprobado"},
        headers=headers[1],
    )
    assert r_cc.status_code == 201, r_cc.text
    return oid


# =====================================================================
# 1. Daños adicionales: orden entregada, doble respuesta y sincronización de pago/nota
# =====================================================================

def test_1_danos_adicionales_rechaza_entregada_y_doble_respuesta(api):  # noqa: F811
    client, headers, engine = api

    # Orden 3 (flujo_integrado=False) marcada como ENTREGADA
    with Session(engine) as db:
        reg3 = db.get(Registro, 3)
        reg3.estado = 3
        db.commit()

    r_rep_ent = client.post(
        "/api/reparaciones/danos-adicionales",
        json={"id_registro": 3, "descripcion": "Fuga tardía", "costo_estimado": 25.0},
        headers=headers[1],
    )
    assert r_rep_ent.status_code == 400
    assert "entregada" in r_rep_ent.text.lower()

    # Orden 1 abierta: reportar daño, aprobarlo y rechazar segunda respuesta (sin duplicar costo)
    r_rep = client.post(
        "/api/reparaciones/danos-adicionales",
        json={"id_registro": 1, "id_mecanico": 2, "descripcion": "Manguera rota", "costo_estimado": 20.0},
        headers=headers[1],
    )
    assert r_rep.status_code == 201, r_rep.text
    id_dano = r_rep.json()["id_dano"]

    r_ok = client.post(
        f"/api/reparaciones/danos-adicionales/{id_dano}/decision",
        json={"aprobado": True},
        headers=headers[1],
    )
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.json()["costo_total_actualizado"] == 70.0  # 50 + 20

    r_dup = client.post(
        f"/api/reparaciones/danos-adicionales/{id_dano}/decision",
        json={"aprobado": True},
        headers=headers[1],
    )
    assert r_dup.status_code == 400
    assert "respondido" in r_dup.text.lower()

    with Session(engine) as db:
        assert db.get(Registro, 1).costo_total == 70.0

    # Reportar daño mientras orden está abierta y luego entregar -> responder debe rechazarse
    r_rep2 = client.post(
        "/api/reparaciones/danos-adicionales",
        json={"id_registro": 1, "id_mecanico": 2, "descripcion": "Abrazadera", "costo_estimado": 10.0},
        headers=headers[1],
    )
    assert r_rep2.status_code == 201
    id_dano2 = r_rep2.json()["id_dano"]
    with Session(engine) as db:
        db.get(Registro, 1).estado = 3
        db.commit()
    r_resp_ent = client.post(
        f"/api/reparaciones/danos-adicionales/{id_dano2}/decision",
        json={"aprobado": True},
        headers=headers[1],
    )
    assert r_resp_ent.status_code == 400
    assert "entregada" in r_resp_ent.text.lower()


def test_1_dano_adicional_tras_nota_pagada_reabre_saldo_y_bloquea_entrega(api):  # noqa: F811
    client, headers, engine = api
    oid = _crear_orden_integrada_lista_para_cobro(client, headers, engine)

    # Preparar y cobrar totalmente ($50)
    nota = client.post("/api/notas-venta/preparar", json={"id_registro": oid}, headers=headers[1]).json()
    assert nota["total"] == 50.0
    id_nv = nota["id_nota_venta"]

    pago1 = client.post(
        f"/api/notas-venta/{id_nv}/confirmar-pago",
        json={"monto": 50.0, "metodo_pago": "EFECTIVO", "id_operacion": "pago-inicial-50"},
        headers=headers[1],
    )
    assert pago1.status_code == 200, pago1.text
    assert pago1.json()["estado_pago"] == "PAGADO"

    # Antes de entregar, aparece daño adicional de $30 y el cliente lo aprueba
    dano = client.post(
        "/api/reparaciones/danos-adicionales",
        json={"id_registro": oid, "id_mecanico": 2, "descripcion": "Bomba auxiliar", "costo_estimado": 30.0},
        headers=headers[1],
    ).json()
    dec = client.post(
        f"/api/reparaciones/danos-adicionales/{dano['id_dano']}/decision",
        json={"aprobado": True},
        headers=headers[1],
    )
    assert dec.status_code == 200, dec.text
    assert dec.json()["costo_total_actualizado"] == 80.0
    assert dec.json()["estado_pago"] == "PARCIAL"
    assert dec.json()["saldo_pendiente"] == 30.0

    # Verificar orden y NotaDeVenta sincronizadas
    reg_dto = client.get(f"/api/registros/{oid}", headers=headers[1]).json()
    assert reg_dto["costo_total"] == 80.0
    assert reg_dto["monto_pagado"] == 50.0
    assert reg_dto["saldo_pendiente"] == 30.0
    assert reg_dto["estado_pago"] == "PARCIAL"

    nv_actual = client.get(f"/api/notas-venta/{id_nv}", headers=headers[1]).json()
    assert nv_actual["total"] == 80.0
    assert nv_actual["estado_pago"] == "PARCIAL"
    assert nv_actual["fecha_pago"] is None

    # Entrega bloqueada mientras no se repita calidad ni se pague el nuevo saldo
    assert client.post(
        "/api/entregas",
        json={"id_registro": oid, "persona_recibe": "Cliente", "firma_cliente_entrega": "firma"},
        headers=headers[1],
    ).status_code == 400

    # Repetir control de calidad (la orden aún tiene saldo pendiente -> entrega sigue bloqueada)
    assert client.post(
        "/api/reparaciones/control-calidad",
        json={"id_registro": oid, "paso_inspeccion": True, "observaciones": "Recontrol ok"},
        headers=headers[1],
    ).status_code == 201

    # Preparar cobro nuevamente mantiene la misma nota sincronizada en $80 PARCIAL
    nota_reprep = client.post("/api/notas-venta/preparar", json={"id_registro": oid}, headers=headers[1])
    assert nota_reprep.status_code in (200, 201), nota_reprep.text
    assert nota_reprep.json()["id_nota_venta"] == id_nv
    assert nota_reprep.json()["total"] == 80.0
    assert nota_reprep.json()["estado_pago"] == "PARCIAL"

    ent_sin_pago = client.post(
        "/api/entregas",
        json={"id_registro": oid, "persona_recibe": "Cliente", "firma_cliente_entrega": "firma"},
        headers=headers[1],
    )
    assert ent_sin_pago.status_code == 400
    assert "no ha sido pagada" in ent_sin_pago.text.lower()

    # Cobrar los $30 restantes y entregar exitosamente
    pago2 = client.post(
        f"/api/notas-venta/{id_nv}/confirmar-pago",
        json={"monto": 30.0, "metodo_pago": "TRANSFERENCIA", "id_operacion": "pago-adicional-30"},
        headers=headers[1],
    )
    assert pago2.status_code == 200, pago2.text
    assert pago2.json()["estado_pago"] == "PAGADO"

    ent_ok = client.post(
        "/api/entregas",
        json={"id_registro": oid, "persona_recibe": "Cliente", "firma_cliente_entrega": "firma"},
        headers=headers[1],
    )
    assert ent_ok.status_code == 201, ent_ok.text
    assert ent_ok.json()["estado_orden"] == 3


# =====================================================================
# 2. RegistroService.cambiar_estado con estado=3 en flujo_integrado=False
# =====================================================================

def test_2_cambiar_estado_3_en_orden_legacy_con_deuda_bloqueado(api):  # noqa: F811
    client, headers, engine = api

    # Orden 1: flujo_integrado=False, estado=2 (FINALIZADA), costo_total=50, estado_pago=PENDIENTE
    assert client.patch("/api/registros/1/estado", json={"estado": 2}, headers=headers[1]).status_code == 200
    r_bloq = client.patch("/api/registros/1/estado", json={"estado": 3}, headers=headers[1])
    assert r_bloq.status_code == 400
    assert "saldo pendiente" in r_bloq.text.lower()

    # Orden 3: costo_total=0 en Registro pero Factura asociada con monto > 0 -> también bloquea estado=3
    with Session(engine) as db:
        fac3 = Factura(id_usuario=4, costo_total=45.0, origen_venta="TALLER")
        db.add(fac3)
        db.flush()
        reg3 = db.get(Registro, 3)
        reg3.id_factura = fac3.id_factura
        reg3.estado = 2
        db.commit()

    r_bloq_fac = client.patch("/api/registros/3/estado", json={"estado": 3}, headers=headers[1])
    assert r_bloq_fac.status_code == 400

    # Pagar orden 1 -> ahora sí permite estado=3
    assert client.post(
        "/api/registros/1/pagos",
        json={"monto": 50.0, "metodo_pago": "EFECTIVO", "id_operacion": "leg-pay-1"},
        headers=headers[1],
    ).status_code == 201
    r_ok = client.patch("/api/registros/1/estado", json={"estado": 3}, headers=headers[1])
    assert r_ok.status_code == 200
    assert r_ok.json()["estado"] == 3


# =====================================================================
# 3. PresupuestoService.crear y registrar_decision_cliente suman daños aprobados
# =====================================================================

def test_3_presupuesto_crear_y_decision_conservan_danos_aprobados_y_estado_pago(api):  # noqa: F811
    client, headers, engine = api

    # Caso A: PresupuestoService.crear(..., aprobar_inmediatamente=True) con daño previo aprobado ($25)
    with Session(engine) as db:
        reg3 = db.get(Registro, 3)
        reg3.costo_total = 25.0
        reg3.monto_pagado = 25.0
        reg3.estado_pago = "PAGADO"
        db.add(DanoAdicional(id_registro=3, id_mecanico=3, descripcion="Daño previo", costo_estimado=25.0, estado="APROBADO"))
        db.commit()

    r_cre = client.post(
        "/api/presupuestos",
        json={
            "id_registro": 3,
            "id_vehiculo": 1,
            "id_usuario": 4,
            "aprobar_inmediatamente": True,
            "items": [{"tipo_item": "MANO_OBRA", "descripcion": "Afinación", "cantidad": 1, "precio_unitario": 40.0}],
        },
        headers=headers[1],
    )
    assert r_cre.status_code == 201, r_cre.text
    with Session(engine) as db:
        reg3 = db.get(Registro, 3)
        assert reg3.costo_total == 65.0  # 40 + 25
        assert reg3.estado_pago == "PARCIAL"

    # Caso B: registrar_decision_cliente (APROBADO_TOTAL y APROBADO_PARCIAL) conserva daños aprobados
    with Session(engine) as db:
        db.add(DanoAdicional(id_registro=2, id_mecanico=3, descripcion="Daño orden 2", costo_estimado=15.0, estado="APROBADO"))
        p2 = db.get(Presupuesto, 2)
        p2.items.append(
            ItemPresupuesto(tipo_item="MANO_OBRA", descripcion="Trabajo A", cantidad=1, precio_unitario=30.0, subtotal=30.0, estado_aprobacion="PENDIENTE")
        )
        p2.items.append(
            ItemPresupuesto(tipo_item="MANO_OBRA", descripcion="Trabajo B", cantidad=1, precio_unitario=20.0, subtotal=20.0, estado_aprobacion="PENDIENTE")
        )
        p2.total_presupuestado = 50.0
        db.commit()
        id_item_a = p2.items[0].id_item

    r_dec = client.post(
        "/api/presupuestos/2/decision",
        json={"decision": "APROBADO_PARCIAL", "items_aprobados_ids": [id_item_a]},
        headers=headers[1],
    )
    assert r_dec.status_code == 200, r_dec.text
    with Session(engine) as db:
        reg2 = db.get(Registro, 2)
        assert reg2.costo_total == 45.0  # 30 aprobado parcial + 15 daño aprobado


# =====================================================================
# 4. Liberación de reservas en PresupuestoService.actualizar
# =====================================================================

def test_4_actualizar_presupuesto_libera_reservas_con_locks_y_metadatos(api, monkeypatch):  # noqa: F811
    client, headers, engine = api
    from app.modules.inventario import movimientos as mov_mod

    llamadas_lock = []
    orig_lock = mov_mod.bloquear_productos_ordenados

    def spy_lock(db, ids):
        llamadas_lock.append(sorted(set(int(x) for x in ids)))
        return orig_lock(db, ids)

    monkeypatch.setattr(mov_mod, "bloquear_productos_ordenados", spy_lock)

    with Session(engine) as db:
        p1 = db.get(Presupuesto, 1)
        p1.estado = "APROBADO_TOTAL"
        it = ItemPresupuesto(
            id_presupuesto=1,
            tipo_item="REPUESTO",
            id_producto=1,
            descripcion="Filtro",
            cantidad=3,
            precio_unitario=10.0,
            subtotal=30.0,
            estado_aprobacion="APROBADO",
        )
        db.add(it)
        db.flush()
        res = ReservaRepuesto(
            id_registro=1,
            id_presupuesto=1,
            id_item_presupuesto=it.id_item,
            id_producto=1,
            cantidad=3,
            estado="RESERVADO",
        )
        db.add(res)
        db.get(Producto, 1).stock_reservado = 3
        db.commit()
        id_res = res.id_reserva

    r_upd = client.put(
        "/api/presupuestos/1",
        json={"items": [{"tipo_item": "MANO_OBRA", "descripcion": "Solo mano de obra", "cantidad": 1, "precio_unitario": 20.0}]},
        headers=headers[1],
    )
    assert r_upd.status_code == 200, r_upd.text
    assert [1] in llamadas_lock

    with Session(engine) as db:
        assert db.get(Producto, 1).stock_reservado == 0
        res_db = db.get(ReservaRepuesto, id_res)
        assert res_db.estado == "LIBERADO"
        assert res_db.fecha_liberacion is not None
        assert "Ajuste de presupuesto" in (res_db.motivo_liberacion or "")


# =====================================================================
# 5. Orden de locks anti-deadlock en ProductoService.venta_directa
# =====================================================================

def test_5_venta_directa_bloquea_caja_antes_de_productos_en_efectivo(api, monkeypatch):  # noqa: F811
    client, headers, _ = api
    from app.modules.inventario import movimientos as mov_mod

    orden_locks = []
    orig_caja = CajaService.bloquear_operacion
    orig_prods = mov_mod.bloquear_productos_ordenados

    def trace_caja(db):
        orden_locks.append("caja")
        return orig_caja(db)

    def trace_prods(db, ids):
        orden_locks.append("productos")
        return orig_prods(db, ids)

    monkeypatch.setattr(CajaService, "bloquear_operacion", staticmethod(trace_caja))
    monkeypatch.setattr(mov_mod, "bloquear_productos_ordenados", trace_prods)

    r_ef = client.post(
        "/api/productos/venta-directa",
        json={"id_producto": 1, "cantidad": 1, "metodo_pago": "EFECTIVO", "id_operacion": "lock-ef-1"},
        headers=headers[1],
    )
    assert r_ef.status_code == 200, r_ef.text
    assert orden_locks[:2] == ["caja", "productos"]

    orden_locks.clear()
    r_trf = client.post(
        "/api/productos/venta-directa",
        json={"id_producto": 1, "cantidad": 1, "metodo_pago": "TRANSFERENCIA", "id_operacion": "lock-trf-1"},
        headers=headers[1],
    )
    assert r_trf.status_code == 200, r_trf.text
    assert orden_locks == ["productos"]


# =====================================================================
# 6. DetalleFacturaService.eliminar en venta directa EFECTIVO revierte caja
# =====================================================================

def test_6_eliminar_detalle_venta_directa_efectivo_revierte_caja_parcial_y_total(api):  # noqa: F811
    client, headers, engine = api

    with Session(engine) as db:
        db.add(Producto(id_producto=2, id_categoria=1, nombre="Bujía", codigo_personal="B-2", codigo_barras="987654321", stock=10, stock_minimo=2, costo=4, pvp=15))
        db.commit()

    assert client.post("/api/caja/apertura", json={"monto_inicial": 100.0}, headers=headers[1]).status_code == 201

    # Venta directa con 2 ítems: 1x10 + 2x15 = 40
    venta = client.post(
        "/api/productos/venta-directa",
        json={
            "metodo_pago": "EFECTIVO",
            "id_operacion": "vd-multi-1",
            "items": [
                {"id_producto": 1, "cantidad": 1},
                {"id_producto": 2, "cantidad": 2},
            ],
        },
        headers=headers[1],
    )
    assert venta.status_code == 200, venta.text
    vdata = venta.json()
    id_fac = vdata["id_factura"]
    det1, det2 = vdata["items"][0]["id_detalle"], vdata["items"][1]["id_detalle"]
    assert client.get("/api/caja/resumen", headers=headers[1]).json()["saldo_actual"] == 140.0

    # Eliminar primer detalle ($10) -> caja baja a $130, stock prod 1 vuelve a 10
    assert client.delete(f"/api/detalles-factura/{det1}", headers=headers[1]).status_code == 204
    assert client.get("/api/caja/resumen", headers=headers[1]).json()["saldo_actual"] == 130.0
    assert client.get(f"/api/facturas/{id_fac}", headers=headers[1]).json()["costo_total"] == 30.0
    with Session(engine) as db:
        assert db.get(Producto, 1).stock == 10

    # Eliminar segundo detalle ($30) -> caja baja a $100, stock prod 2 vuelve a 10, factura queda en $0
    assert client.delete(f"/api/detalles-factura/{det2}", headers=headers[1]).status_code == 204
    assert client.get("/api/caja/resumen", headers=headers[1]).json()["saldo_actual"] == 100.0
    assert client.get(f"/api/facturas/{id_fac}", headers=headers[1]).json()["costo_total"] == 0.0
    with Session(engine) as db:
        assert db.get(Producto, 2).stock == 10

    # Eliminar factura ya en $0 -> 204 sin duplicar retiro en caja
    assert client.delete(f"/api/facturas/{id_fac}", headers=headers[1]).status_code == 204
    assert client.get("/api/caja/resumen", headers=headers[1]).json()["saldo_actual"] == 100.0

    # Si caja no tiene saldo suficiente para revertir detalle, rechaza y hace rollback
    venta2_res = client.post(
        "/api/productos/venta-directa",
        json={"id_producto": 1, "cantidad": 2, "metodo_pago": "EFECTIVO", "id_operacion": "vd-insuf-1"},
        headers=headers[1],
    )
    assert venta2_res.status_code == 200, venta2_res.text
    venta2 = venta2_res.json()
    det_v2 = venta2["items"][0]["id_detalle"]
    assert client.post(
        "/api/caja/movimientos",
        json={"tipo": "RETIRO", "monto": 115.0, "motivo": "Depósito bancario"},
        headers=headers[1],
    ).status_code == 201
    r_fail = client.delete(f"/api/detalles-factura/{det_v2}", headers=headers[1])
    assert r_fail.status_code == 400
    with Session(engine) as db:
        assert db.get(DetalleFactura, det_v2) is not None
        assert db.get(Producto, 1).stock == 8


# =====================================================================
# 7. Anulación de egreso en efectivo con caja cerrada rechazada
# =====================================================================

def test_7_rechaza_anulacion_egreso_efectivo_de_sesion_cerrada(api):  # noqa: F811
    client, headers, engine = api

    # Egreso registrado con caja cerrada ("fuera de caja chica") sí puede anularse
    eg_fuera = client.post(
        "/api/pagos-empleado",
        json={"id_empleado": 0, "concepto": "Gasto menor fuera", "categoria": "Otro", "monto": 10.0, "metodo_pago": "EFECTIVO"},
        headers=headers[1],
    )
    assert eg_fuera.status_code == 201
    assert client.delete(f"/api/pagos-empleado/{eg_fuera.json()['id_pago']}", headers=headers[1]).status_code == 204

    # Abrir caja con $100 y registrar egreso EFECTIVO ($30 -> saldo $70)
    assert client.post("/api/caja/apertura", json={"monto_inicial": 100.0}, headers=headers[1]).status_code == 201
    eg = client.post(
        "/api/pagos-empleado",
        json={"id_empleado": 0, "concepto": "Compra repuesto caja", "categoria": "Otro", "monto": 30.0, "metodo_pago": "EFECTIVO"},
        headers=headers[1],
    )
    assert eg.status_code == 201
    id_pago = eg.json()["id_pago"]

    # Cerrar la caja con $70
    assert client.post("/api/caja/cierre", json={"monto_fisico_contado": 70.0}, headers=headers[1]).status_code == 200

    # Intentar anular con caja cerrada -> 400 y sin mutar PagoEmpleado
    r_cerr = client.delete(f"/api/pagos-empleado/{id_pago}", headers=headers[1])
    assert r_cerr.status_code == 400
    assert "cerrada" in r_cerr.text.lower()
    with Session(engine) as db:
        assert db.get(PagoEmpleado, id_pago).anulado is False

    # Reabrir nueva sesión de caja con $70 -> sigue bloqueado anular el egreso de la sesión anterior cerrada
    assert client.post("/api/caja/apertura", json={"monto_inicial": 70.0}, headers=headers[1]).status_code == 201
    r_nueva = client.delete(f"/api/pagos-empleado/{id_pago}", headers=headers[1])
    assert r_nueva.status_code == 400
    assert "cerrada" in r_nueva.text.lower()
    assert client.get("/api/caja/resumen", headers=headers[1]).json()["saldo_actual"] == 70.0
    with Session(engine) as db:
        assert db.get(PagoEmpleado, id_pago).anulado is False


# =====================================================================
# 8. access_policy (proponer_placa_por_ocr) y seeder (BOOTSTRAP_ADMIN_PASSWORD)
# =====================================================================

def test_8_mecanico_puede_usar_proponer_placa_por_ocr_en_su_alcance_y_seeder_valida_password(api, monkeypatch):  # noqa: F811
    client, headers, engine = api
    from app.modules.vehiculos import router as veh_router

    async def _async_ocr_ok():
        return {"success": True, "placa": "ABC1001", "confianza": 0.99}

    monkeypatch.setattr(
        veh_router,
        "reconocer_subida",
        lambda archivo: _async_ocr_ok(),
    )

    buf = BytesIO()
    Image.new("RGB", (60, 20), "white").save(buf, "PNG")
    img_bytes = buf.getvalue()

    # Mecánico 2 asignado a orden 1 (vehículo 1) -> permitido (200)
    r_ok = client.post(
        "/api/vehiculos/1/ocr-placa",
        files={"archivo": ("placa.png", img_bytes, "image/png")},
        headers={"Authorization": headers[2]["Authorization"]},
    )
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.json()["placa"] == "ABC1001"

    # Mecánico 2 NO asignado a vehículo 2 -> bloqueado por alcance (404)
    r_ajeno = client.post(
        "/api/vehiculos/2/ocr-placa",
        files={"archivo": ("placa.png", img_bytes, "image/png")},
        headers={"Authorization": headers[2]["Authorization"]},
    )
    assert r_ajeno.status_code == 404

    # Seeder: BOOTSTRAP_ADMIN_PASSWORD corta (< 12 chars) lanza ValueError
    monkeypatch.setattr(settings, "BOOTSTRAP_ADMIN_USERNAME", "boot_admin")
    monkeypatch.setattr(settings, "BOOTSTRAP_ADMIN_EMAIL", "boot@test.local")
    monkeypatch.setattr(settings, "BOOTSTRAP_ADMIN_PASSWORD", "corta123")
    with Session(engine) as db:
        with pytest.raises(ValueError, match="12 caracteres"):
            _seed_bootstrap_admin(db)

    # Con >= 12 caracteres y sin admin previo, crea el admin inicial
    monkeypatch.setattr(settings, "BOOTSTRAP_ADMIN_PASSWORD", "SuperAdminSeguro123!")
    with Session(engine) as db:
        db.query(UsuarioRol).filter(UsuarioRol.id_rol == 1).delete()
        db.commit()
        _seed_bootstrap_admin(db)
        boot_user = db.query(Usuario).filter_by(nombre_usuario="boot_admin").first()
        assert boot_user is not None
        assert db.query(UsuarioRol).filter_by(id_usuario=boot_user.id_usuario, id_rol=1, estado=1).first() is not None


# =====================================================================
# 9. NotaDeVentaService.preparar_cobro con presupuesto RECHAZADO
# =====================================================================

def test_9_preparar_cobro_presupuesto_rechazado_diagnostico_danos_y_sin_doble_descuento(api):  # noqa: F811
    client, headers, engine = api

    def _crear_orden_con_presupuesto_rechazado(descuento: float, costo_diagnostico: float):
        r_ord = client.post(
            "/api/registros",
            json={"id_vehiculo": 1, "id_encargado": 2, "flujo_integrado": True, "kilometraje": 1200},
            headers=headers[1],
        )
        assert r_ord.status_code == 201, r_ord.text
        oid = r_ord.json()["id_registro"]
        assert client.post(
            "/api/recepciones",
            json={
                "id_registro": oid,
                "id_vehiculo": 1,
                "kilometraje": 1200,
                "sin_danos_previos": True,
                "foto_frente": "/static/f.png",
                "foto_posterior": "/static/p.png",
                "foto_lateral_izq": "/static/i.png",
                "foto_lateral_der": "/static/d.png",
                "firma_cliente": "/static/firma.png",
                "crear_orden_automatica": False,
            },
            headers=headers[1],
        ).status_code == 201
        assert client.post(
            "/api/diagnosticos",
            json={
                "id_vehiculo": 1,
                "id_mecanico": 2,
                "id_registro": oid,
                "origen_diagnostico": "CRITERIO_TECNICO",
                "observaciones_generales": "Inspección inicial",
                "detalles": [],
            },
            headers=headers[1],
        ).status_code == 201
        pres = client.post(
            "/api/presupuestos",
            json={
                "id_registro": oid,
                "id_vehiculo": 1,
                "id_usuario": 4,
                "descuento": descuento,
                "costo_diagnostico": costo_diagnostico,
                "items": [{"tipo_item": "MANO_OBRA", "descripcion": "Reparación mayor", "cantidad": 1, "precio_unitario": 100.0}],
            },
            headers=headers[1],
        ).json()
        pid = pres["id_presupuesto"]
        assert client.post(f"/api/presupuestos/{pid}/enviar", headers=headers[1]).status_code == 200
        dec = client.post(
            f"/api/presupuestos/{pid}/decision",
            json={"decision": "RECHAZADO", "cobrar_solo_diagnostico": True},
            headers=headers[1],
        )
        assert dec.status_code == 200, dec.text
        return oid

    # Caso A: Presupuesto RECHAZADO (descuento=15, costo_diagnostico=25) + DanoAdicional aprobado ($30)
    oid_a = _crear_orden_con_presupuesto_rechazado(descuento=15.0, costo_diagnostico=25.0)
    with Session(engine) as db:
        db.add(DanoAdicional(id_registro=oid_a, id_mecanico=2, descripcion="Foco roto en inspección", costo_estimado=30.0, estado="APROBADO"))
        reg_a = db.get(Registro, oid_a)
        reg_a.costo_total = 55.0
        db.commit()

    nv_a = client.post("/api/notas-venta/preparar", json={"id_registro": oid_a}, headers=headers[1])
    assert nv_a.status_code == 201, nv_a.text
    data_a = nv_a.json()
    assert data_a["total"] == 55.0
    assert data_a["descuento"] == 0.0
    descs_a = [it["descripcion"] for it in data_a["items"]]
    assert any("Diagnóstico técnico" in d for d in descs_a)
    assert any("Foco roto en inspección" in d for d in descs_a)

    # Caso B: Presupuesto RECHAZADO (descuento=10, costo_diagnostico=25) sin daños adicionales -> cobra 25.0 exactos
    oid_b = _crear_orden_con_presupuesto_rechazado(descuento=10.0, costo_diagnostico=25.0)
    nv_b = client.post("/api/notas-venta/preparar", json={"id_registro": oid_b}, headers=headers[1])
    assert nv_b.status_code == 201, nv_b.text
    data_b = nv_b.json()
    assert data_b["total"] == 25.0
    assert data_b["descuento"] == 0.0
    assert len(data_b["items"]) == 1
    assert "Diagnóstico técnico" in data_b["items"][0]["descripcion"]


# =====================================================================
# 10. Orden legacy con Factura sin NotaDeVenta incluye daños aprobados en DTOs
# =====================================================================

def test_10_orden_legacy_con_factura_sin_nota_incluye_danos_aprobados_en_dtos(api):  # noqa: F811
    client, headers, engine = api

    with Session(engine) as db:
        fac = Factura(id_usuario=4, costo_total=50.0, origen_venta="TALLER")
        db.add(fac)
        db.flush()
        db.add(DetalleFactura(id_factura=fac.id_factura, descripcion="Servicio base", cantidad=1, precio_unitario=50.0, subtotal=50.0))
        reg3 = db.get(Registro, 3)
        reg3.flujo_integrado = False
        reg3.id_factura = fac.id_factura
        reg3.costo_total = 50.0
        reg3.estado = 2
        db.commit()

    # Pagar los $50 iniciales de la factura -> PAGADO
    assert client.post(
        "/api/registros/3/pagos",
        json={"monto": 50.0, "metodo_pago": "EFECTIVO", "id_operacion": "leg-fac-50"},
        headers=headers[1],
    ).status_code == 201

    # Aprobar daño adicional de $25 (sin NotaDeVenta)
    dano = client.post(
        "/api/reparaciones/danos-adicionales",
        json={"id_registro": 3, "id_mecanico": 3, "descripcion": "Correa adicional", "costo_estimado": 25.0},
        headers=headers[1],
    ).json()
    assert client.post(
        f"/api/reparaciones/danos-adicionales/{dano['id_dano']}/decision",
        json={"aprobado": True},
        headers=headers[1],
    ).status_code == 200

    # Tanto construir_listado_dto como construir_listados_batch deben sumar factura (50) + daño (25) = 75
    uno = client.get("/api/registros/3", headers=headers[1]).json()
    assert uno["costo_total"] == 75.0
    assert uno["monto_pagado"] == 50.0
    assert uno["saldo_pendiente"] == 25.0
    assert uno["estado_pago"] == "PARCIAL"

    lista = client.get("/api/registros", headers=headers[1]).json()
    item3 = next(r for r in lista if r["id_registro"] == 3)
    assert item3["costo_total"] == 75.0
    assert item3["saldo_pendiente"] == 25.0
    assert item3["estado_pago"] == "PARCIAL"


# =====================================================================
# 11. Mensajes propios en bitácora y control de calidad para orden entregada
# =====================================================================

def test_11_mensajes_propios_bitacora_y_control_calidad_en_orden_entregada(api):  # noqa: F811
    client, headers, engine = api

    with Session(engine) as db:
        db.get(Registro, 3).estado = 3
        db.commit()

    r_bit = client.post(
        "/api/reparaciones/bitacora",
        json={"id_registro": 3, "id_mecanico": 3, "horas_trabajadas": 1.0, "descripcion_trabajo": "Avance tardío"},
        headers=headers[1],
    )
    assert r_bit.status_code == 400
    assert "bitácora" in r_bit.text.lower()
    assert "daños adicionales" not in r_bit.text.lower()

    r_cc = client.post(
        "/api/reparaciones/control-calidad",
        json={"id_registro": 3, "paso_inspeccion": True, "observaciones": "Control tardío"},
        headers=headers[1],
    )
    assert r_cc.status_code == 400
    assert "control de calidad" in r_cc.text.lower()
    assert "daños adicionales" not in r_cc.text.lower()
