"""Pruebas del consumo automático de repuestos al aprobar o editar órdenes de trabajo."""
import pytest

from sqlalchemy.orm import Session

from tests.test_permisos import api  # noqa: F401
from tests.test_flujo_inventario_herramientas import request_ok
from app.modules.inventario.models import Producto, ReservaRepuesto
from app.modules.inventario.movimientos import consumo_neto
from app.modules.taller.models import Presupuesto


def _preparar_orden_integrada(client, h):
    reg = request_ok(client, "POST", "/api/registros", h[1], {"id_vehiculo": 1, "id_encargado": 2, "flujo_integrado": True})
    rid = reg["id_registro"]
    request_ok(
        client,
        "POST",
        "/api/recepciones",
        h[1],
        {
            "id_registro": rid,
            "id_vehiculo": 1,
            "kilometraje": 15000,
            "foto_frente": "/static/f.png",
            "foto_posterior": "/static/p.png",
            "foto_lateral_izq": "/static/i.png",
            "foto_lateral_der": "/static/d.png",
            "firma_cliente": "/static/firma.png",
            "crear_orden_automatica": False,
        },
    )
    request_ok(
        client,
        "POST",
        "/api/diagnosticos",
        h[2],
        {
            "id_registro": rid,
            "id_vehiculo": 1,
            "id_mecanico": 2,
            "origen_diagnostico": "CRITERIO_TECNICO",
            "observaciones_generales": "Mantenimiento",
            "detalles": [{"sistema": "FRENOS", "parte": "Pastillas", "estado": "MALO"}],
        },
    )
    return rid


def test_aprobar_presupuesto_consume_y_ajusta_stock_automaticamente(api):
    client, h, engine = api
    rid = _preparar_orden_integrada(client, h)

    # 1) Crear y aprobar presupuesto con 2 unidades de producto #1 (stock inicial 10 -> 8)
    p = request_ok(
        client,
        "POST",
        "/api/presupuestos",
        h[1],
        {
            "id_registro": rid,
            "id_vehiculo": 1,
            "id_usuario": 4,
            "aprobar_inmediatamente": True,
            "consumir_repuestos": True,
            "items": [
                {"tipo_item": "MANO_OBRA", "descripcion": "Purgar frenos", "cantidad": 1, "precio_unitario": 100.0},
                {"tipo_item": "REPUESTO", "id_producto": 1, "descripcion": "Filtro", "cantidad": 2, "precio_unitario": 10.0},
            ],
        },
    )
    with Session(engine) as db:
        prod = db.get(Producto, 1)
        assert prod.stock == 8
        assert prod.stock_reservado == 0
        assert consumo_neto(db, rid, 1) == 2

    # 2) Aumentar cantidad de 2 a 3 en el presupuesto -> descuenta solo 1 unidad (stock 8 -> 7)
    request_ok(
        client,
        "PUT",
        f"/api/presupuestos/{p['id_presupuesto']}",
        h[1],
        {
            "aprobar_inmediatamente": True,
            "consumir_repuestos": True,
            "items": [
                {"tipo_item": "MANO_OBRA", "descripcion": "Purgar frenos", "cantidad": 1, "precio_unitario": 100.0},
                {"tipo_item": "REPUESTO", "id_producto": 1, "descripcion": "Filtro", "cantidad": 3, "precio_unitario": 10.0},
            ],
        },
    )
    with Session(engine) as db:
        assert db.get(Producto, 1).stock == 7
        assert consumo_neto(db, rid, 1) == 3

    # 3) Reducir cantidad de 3 a 1 -> devuelve automáticamente 2 unidades al inventario (stock 7 -> 9)
    request_ok(
        client,
        "PUT",
        f"/api/presupuestos/{p['id_presupuesto']}",
        h[1],
        {
            "aprobar_inmediatamente": True,
            "consumir_repuestos": True,
            "items": [
                {"tipo_item": "MANO_OBRA", "descripcion": "Purgar frenos", "cantidad": 1, "precio_unitario": 100.0},
                {"tipo_item": "REPUESTO", "id_producto": 1, "descripcion": "Filtro", "cantidad": 1, "precio_unitario": 10.0},
            ],
        },
    )
    with Session(engine) as db:
        assert db.get(Producto, 1).stock == 9
        assert consumo_neto(db, rid, 1) == 1

    # 4) Bitácora, control de calidad, nota de venta y pago pasan sin volver a descontar stock
    request_ok(client, "POST", "/api/reparaciones/bitacora", h[2], {"id_registro": rid, "descripcion_trabajo": "Instalado", "horas_trabajadas": 1})
    request_ok(
        client,
        "POST",
        "/api/reparaciones/control-calidad",
        h[2],
        {"id_registro": rid, "paso_inspeccion": True, "observaciones": "Sin fugas", "consumir_repuestos": True},
    )
    nota = request_ok(client, "POST", "/api/notas-venta/preparar", h[1], {"id_registro": rid})
    assert nota["total"] == 110.0
    request_ok(client, "POST", f"/api/registros/{rid}/pagos", h[1], {"monto": 110.0, "metodo_pago": "EFECTIVO", "id_operacion": "pago-auto-1"})
    with Session(engine) as db:
        assert db.get(Producto, 1).stock == 9
        assert consumo_neto(db, rid, 1) == 1


def test_control_calidad_sincroniza_repuestos_aprobados_pendientes(api):
    """Orden previa con presupuesto aprobado pero sin retiro manual (caso Orden #10) se destraba en calidad."""
    client, h, engine = api
    rid = _preparar_orden_integrada(client, h)

    # Presupuesto aprobado sin consumo previo (simulando orden ya creada antes del fix)
    request_ok(
        client,
        "POST",
        "/api/presupuestos",
        h[1],
        {
            "id_registro": rid,
            "id_vehiculo": 1,
            "id_usuario": 4,
            "aprobar_inmediatamente": True,
            "items": [
                {"tipo_item": "MANO_OBRA", "descripcion": "Servicio", "cantidad": 1, "precio_unitario": 100.0},
                {"tipo_item": "REPUESTO", "id_producto": 1, "descripcion": "Filtro", "cantidad": 2, "precio_unitario": 7.5},
            ],
        },
    )
    request_ok(client, "POST", "/api/reparaciones/bitacora", h[2], {"id_registro": rid, "descripcion_trabajo": "Listo", "horas_trabajadas": 1})

    with Session(engine) as db:
        assert db.get(Producto, 1).stock == 10
        assert consumo_neto(db, rid, 1) == 0

    # Al guardar control de calidad con consumir_repuestos=True descuenta las 2 unidades y permite cobrar de inmediato
    cc = request_ok(
        client,
        "POST",
        "/api/reparaciones/control-calidad",
        h[1],
        {"id_registro": rid, "paso_inspeccion": True, "observaciones": "OK", "consumir_repuestos": True},
    )
    assert cc["estado_orden"] == 2
    with Session(engine) as db:
        assert db.get(Producto, 1).stock == 8
        assert consumo_neto(db, rid, 1) == 2

    # Cobro inmediatamente después NO debe exigir repetir control de calidad
    nota = request_ok(client, "POST", "/api/notas-venta/preparar", h[1], {"id_registro": rid})
    assert nota["total"] == 115.0


def test_decision_cliente_y_reserva_previa_consumen_sin_duplicar(api):
    client, h, engine = api
    rid = _preparar_orden_integrada(client, h)

    # Reserva previa de 1 unidad antes de aprobar el presupuesto
    request_ok(client, "POST", "/api/reservas", h[1], {"id_registro": rid, "id_producto": 1, "cantidad": 1})
    p = request_ok(
        client,
        "POST",
        "/api/presupuestos",
        h[1],
        {
            "id_registro": rid,
            "id_vehiculo": 1,
            "id_usuario": 4,
            "items": [
                {"tipo_item": "REPUESTO", "id_producto": 1, "descripcion": "Filtro", "cantidad": 2, "precio_unitario": 10.0},
            ],
        },
    )
    request_ok(client, "POST", f"/api/presupuestos/{p['id_presupuesto']}/enviar", h[1])
    request_ok(
        client,
        "POST",
        f"/api/presupuestos/{p['id_presupuesto']}/decision",
        h[4],
        {"decision": "APROBADO_TOTAL", "consumir_repuestos": True},
    )
    with Session(engine) as db:
        prod = db.get(Producto, 1)
        assert prod.stock == 8
        assert prod.stock_reservado == 0
        assert consumo_neto(db, rid, 1) == 2
        res = db.query(ReservaRepuesto).filter_by(id_registro=rid, id_producto=1).first()
        assert res is not None and res.estado == "RETIRADO"


def test_stock_insuficiente_revierte_aprobacion_atomicamente(api):
    client, h, engine = api
    rid = _preparar_orden_integrada(client, h)

    resp = client.post(
        "/api/presupuestos",
        headers=h[1],
        json={
            "id_registro": rid,
            "id_vehiculo": 1,
            "id_usuario": 4,
            "aprobar_inmediatamente": True,
            "consumir_repuestos": True,
            "items": [
                {"tipo_item": "REPUESTO", "id_producto": 1, "descripcion": "Filtro", "cantidad": 25, "precio_unitario": 10.0},
            ],
        },
    )
    assert resp.status_code == 400
    assert "stock insuficiente" in resp.text.lower()
    with Session(engine) as db:
        assert db.get(Producto, 1).stock == 10
        assert db.query(Presupuesto).filter_by(id_registro=rid).count() == 0


@pytest.mark.parametrize("integrada", [False, True])
@pytest.mark.parametrize("estado_tarea", ["PENDIENTE", "EN_PROCESO"])
def test_calidad_y_finalizacion_no_dependen_de_tareas_historicas(api, integrada, estado_tarea):
    client, h, engine = api
    from app.modules.taller.models import Registro, TrabajoSolicitado

    rid = _preparar_orden_integrada(client, h) if integrada else 1
    if integrada:
        request_ok(client, "POST", "/api/presupuestos", h[1], {
            "id_registro": rid, "id_vehiculo": 1, "id_usuario": 4,
            "aprobar_inmediatamente": True,
            "items": [{"tipo_item": "MANO_OBRA", "descripcion": "Revisión frenos", "cantidad": 1, "precio_unitario": 50}],
        })
    with Session(engine) as db:
        reg = db.get(Registro, rid)
        reg.estado = 1
        db.add(TrabajoSolicitado(id_registro=rid, titulo="Tarea histórica", estado=estado_tarea))
        db.commit()
    request_ok(client, "POST", "/api/reparaciones/bitacora", h[1], {
        "id_registro": rid, "descripcion_trabajo": "Frenos revisados", "horas_trabajadas": 1,
    })
    ok = client.post("/api/reparaciones/control-calidad", headers=h[1], json={
        "id_registro": rid, "paso_inspeccion": True, "observaciones": "Inspección completa",
    })
    assert ok.status_code == 201, ok.text
    with Session(engine) as db:
        assert db.get(Registro, rid).estado == 2
        # Se conserva el historial, sin obligar a completar ni cancelar datos retirados de la UI.
        assert db.query(TrabajoSolicitado).filter_by(id_registro=rid, estado=estado_tarea).count() == 1
    if not integrada:
        assert client.patch(f"/api/registros/{rid}/estado", headers=h[1], json={"estado": 2}).status_code == 200
