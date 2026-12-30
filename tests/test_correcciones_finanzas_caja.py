"""Pruebas de correcciones: Finanzas, Caja, Egresos<->Caja, RF-33, RF-36, RF-37 y Políticas de Acceso."""
from sqlalchemy.orm import Session

from app.core.access_policy import TECH_WRITE
from app.modules.finanzas.models import MovimientoCaja, PagoEmpleado
from app.modules.inventario.models import MovimientoKardex
from app.modules.taller.models import Registro
from app.modules.usuarios.models import Usuario
from tests.test_permisos import api


def test_rf37_movimiento_manual_requiere_caja_abierta(api):
    client, headers, _ = api

    res = client.post(
        "/api/caja/movimientos",
        json={"tipo": "INGRESO", "monto": 25, "motivo": "Intento sin apertura"},
        headers=headers[1],
    )
    assert res.status_code == 400
    assert "abrir la caja" in res.json()["error"].lower()


def test_rf37_reapertura_sin_duplicar_ajuste_turno_aporte_y_resumen(api):
    client, headers, engine = api

    # 1. Primera apertura con $100 -> saldo 100, ingresos_hoy=0, fondo_apertura_hoy=100
    ap1 = client.post("/api/caja/apertura", json={"monto_inicial": 100}, headers=headers[1])
    assert ap1.status_code == 201, ap1.text
    assert ap1.json()["saldo_esperado"] == 100.0

    resumen1 = client.get("/api/caja/resumen", headers=headers[1]).json()
    assert resumen1["saldo_actual"] == 100.0
    assert resumen1["fondo_apertura_hoy"] == 100.0
    assert resumen1["ingresos_hoy"] == 0.0

    # Ingreso manual $20 -> ingresos_hoy=20, saldo=120
    assert client.post(
        "/api/caja/movimientos",
        json={"tipo": "INGRESO", "monto": 20, "motivo": "Cambio extra"},
        headers=headers[1],
    ).status_code == 201
    resumen2 = client.get("/api/caja/resumen", headers=headers[1]).json()
    assert resumen2["ingresos_hoy"] == 20.0
    assert resumen2["saldo_actual"] == 120.0

    # Cierre con $120
    assert client.post("/api/caja/cierre", json={"monto_fisico_contado": 120}, headers=headers[1]).status_code == 200

    # 2. Reapertura con mismo efectivo físico ($120, es_aporte_adicional=False) -> NO duplica a $240
    ap2 = client.post("/api/caja/apertura", json={"monto_inicial": 120}, headers=headers[1])
    assert ap2.status_code == 201, ap2.text
    assert ap2.json()["saldo_esperado"] == 120.0
    assert client.get("/api/caja/resumen", headers=headers[1]).json()["ingresos_hoy"] == 20.0
    assert client.post("/api/caja/cierre", json={"monto_fisico_contado": 120}, headers=headers[1]).status_code == 200

    # 3. Reapertura declarando menos efectivo físico ($80) -> ajuste de retiro ($40) y saldo queda en $80
    ap3 = client.post("/api/caja/apertura", json={"monto_inicial": 80}, headers=headers[1])
    assert ap3.status_code == 201, ap3.text
    assert ap3.json()["saldo_esperado"] == 80.0
    resumen3 = client.get("/api/caja/resumen", headers=headers[1]).json()
    assert resumen3["saldo_actual"] == 80.0
    assert resumen3["retiros_hoy"] == 40.0
    assert client.post("/api/caja/cierre", json={"monto_fisico_contado": 80}, headers=headers[1]).status_code == 200

    # 4. Reapertura declarando más efectivo físico ($110) -> ajuste de ingreso ($30) y saldo queda en $110
    ap4 = client.post("/api/caja/apertura", json={"monto_inicial": 110}, headers=headers[1])
    assert ap4.status_code == 201, ap4.text
    assert ap4.json()["saldo_esperado"] == 110.0
    assert client.post("/api/caja/cierre", json={"monto_fisico_contado": 110}, headers=headers[1]).status_code == 200

    # 5. Reapertura con es_aporte_adicional=True ($40) -> suma 110 + 40 = 150
    ap5 = client.post(
        "/api/caja/apertura",
        json={"monto_inicial": 40, "es_aporte_adicional": True},
        headers=headers[1],
    )
    assert ap5.status_code == 201, ap5.text
    assert ap5.json()["saldo_esperado"] == 150.0

    # Cadena continua de saldos en MovimientoCaja
    with Session(engine) as db:
        movs = db.query(MovimientoCaja).order_by(MovimientoCaja.id_movimiento.asc()).all()
        assert len(movs) >= 6
        for anterior, siguiente in zip(movs, movs[1:]):
            assert anterior.saldo_resultante == siguiente.saldo_anterior


def test_rf32_egreso_efectivo_sincronizado_con_caja_y_reversion(api):
    client, headers, engine = api

    # Egreso en efectivo con caja cerrada -> permitido como gasto fuera de caja chica
    r_cerrada = client.post(
        "/api/pagos-empleado",
        json={"id_empleado": 0, "concepto": "Compra menor", "categoria": "Otro", "monto": 15, "metodo_pago": "EFECTIVO"},
        headers=headers[1],
    )
    assert r_cerrada.status_code == 201, r_cerrada.text
    assert "fuera de caja chica" in (r_cerrada.json()["notas"] or "").lower()

    # Abrir caja con $100
    assert client.post("/api/caja/apertura", json={"monto_inicial": 100}, headers=headers[1]).status_code == 201

    # Egreso en efectivo mayor al saldo de caja -> 400 y rollback completo (no persiste PagoEmpleado)
    r_sin_saldo = client.post(
        "/api/pagos-empleado",
        json={"id_empleado": 2, "concepto": "Sueldo", "monto": 150, "metodo_pago": "EFECTIVO"},
        headers=headers[1],
    )
    assert r_sin_saldo.status_code == 400
    with Session(engine) as db:
        assert db.query(PagoEmpleado).count() == 1

    # Egreso en efectivo dentro de saldo ($40) -> descuenta de caja (saldo 60) con referencia EGRESO-{id}
    r_ok = client.post(
        "/api/pagos-empleado",
        json={"id_empleado": 2, "concepto": "Sueldo", "monto": 40, "metodo_pago": "EFECTIVO"},
        headers=headers[1],
    )
    assert r_ok.status_code == 201, r_ok.text
    id_pago = r_ok.json()["id_pago"]
    assert client.get("/api/caja/resumen", headers=headers[1]).json()["saldo_actual"] == 60.0

    with Session(engine) as db:
        mov_ret = db.query(MovimientoCaja).filter_by(referencia=f"EGRESO-{id_pago}", tipo="RETIRO").one()
        assert mov_ret.monto == 40.0

    # Anular pago -> revierte en caja con INGRESO compensatorio (saldo vuelve a 100)
    r_del = client.delete(f"/api/pagos-empleado/{id_pago}?motivo=Error+de+registro", headers=headers[1])
    assert r_del.status_code == 204
    assert client.get("/api/caja/resumen", headers=headers[1]).json()["saldo_actual"] == 100.0

    # Re-anular el mismo pago -> 400
    assert client.delete(f"/api/pagos-empleado/{id_pago}", headers=headers[1]).status_code == 400

    # Anular pago inexistente -> 404
    assert client.delete("/api/pagos-empleado/999999", headers=headers[1]).status_code == 404


def test_rf32_rechaza_empleado_inactivo(api):
    client, headers, engine = api

    with Session(engine) as db:
        emp = db.get(Usuario, 2)
        emp.activo = False
        db.commit()

    res = client.post(
        "/api/pagos-empleado",
        json={"id_empleado": 2, "concepto": "Sueldo", "monto": 50, "metodo_pago": "TRANSFERENCIA"},
        headers=headers[1],
    )
    assert res.status_code == 400
    assert "inactivo" in res.json()["error"].lower()


def test_rf33_validacion_tipo_edicion_y_estado_categorias(api):
    client, headers, _ = api

    # Query param tipo inválido -> 400
    assert client.get("/api/finanzas/categorias?tipo=INVALIDO", headers=headers[1]).status_code == 400
    assert client.get("/api/finanzas/categorias?tipo=INGRESO", headers=headers[1]).status_code == 200

    # Crear categoría
    created = client.post(
        "/api/finanzas/categorias",
        json={"nombre": "Marketing Digital", "tipo": "EGRESO", "descripcion": "Redes sociales"},
        headers=headers[1],
    )
    assert created.status_code == 201
    cid = created.json()["id_categoria"]

    # Solo ADMIN puede editar o cambiar estado
    assert client.put(f"/api/finanzas/categorias/{cid}", json={"nombre": "No permitido"}, headers=headers[2]).status_code == 403
    assert client.patch(f"/api/finanzas/categorias/{cid}/estado", json={"activa": False}, headers=headers[2]).status_code == 403

    # Editar categoría
    upd = client.put(
        f"/api/finanzas/categorias/{cid}",
        json={"nombre": "Marketing y Pauta", "tipo": "AMBOS", "descripcion": "Campañas", "es_personal": False},
        headers=headers[1],
    )
    assert upd.status_code == 200
    assert upd.json()["nombre"] == "Marketing y Pauta"
    assert upd.json()["tipo"] == "AMBOS"

    # Unicidad al editar -> 409
    assert client.put(f"/api/finanzas/categorias/{cid}", json={"nombre": "alquiler"}, headers=headers[1]).status_code == 409

    # Inexistente -> 404
    assert client.put("/api/finanzas/categorias/999999", json={"nombre": "Categoria Inexistente"}, headers=headers[1]).status_code == 404
    assert client.patch("/api/finanzas/categorias/999999/estado", json={"activa": False}, headers=headers[1]).status_code == 404

    # Desactivar -> deja de listarse por defecto, aparece con incluir_inactivas=true
    deact = client.patch(f"/api/finanzas/categorias/{cid}/estado", json={"activa": False}, headers=headers[1])
    assert deact.status_code == 200
    assert deact.json()["activa"] is False

    activas = [c["id_categoria"] for c in client.get("/api/finanzas/categorias", headers=headers[1]).json()]
    assert cid not in activas
    todas = [c["id_categoria"] for c in client.get("/api/finanzas/categorias?incluir_inactivas=true", headers=headers[1]).json()]
    assert cid in todas

    # Reactivar
    react = client.patch(f"/api/finanzas/categorias/{cid}/estado", json={"activa": True}, headers=headers[1])
    assert react.status_code == 200
    assert react.json()["activa"] is True


def test_rf36_deudas_clientes_filtra_en_sql_y_respeta_id_cliente(api):
    client, headers, engine = api

    # Orden 3 tiene costo_total=0; orden 1 (cli 4) tiene 50; orden 2 (cli 5) tiene 50
    # Agregamos otra orden pagada por completo para cliente 4
    with Session(engine) as db:
        db.add(Registro(id_registro=4, id_vehiculo=1, id_encargado=2, estado=2, costo_total=80.0, monto_pagado=80.0, estado_pago="PAGADO"))
        db.commit()

    deudas_all = client.get("/api/finanzas/deudas", headers=headers[1])
    assert deudas_all.status_code == 200
    assert deudas_all.json()["total_clientes_con_deuda"] == 2
    assert deudas_all.json()["total_cartera_pendiente"] == 100.0

    deudas_c4 = client.get("/api/finanzas/deudas?id_cliente=4", headers=headers[1]).json()
    assert deudas_c4["total_clientes_con_deuda"] == 1
    assert deudas_c4["clientes"][0]["id_cliente"] == 4
    assert [o["id_registro"] for o in deudas_c4["clientes"][0]["ordenes"]] == [1]

    deudas_q = client.get("/api/finanzas/deudas?q=ABC-1002", headers=headers[1]).json()
    assert deudas_q["total_clientes_con_deuda"] == 1
    assert deudas_q["clientes"][0]["id_cliente"] == 5


def test_politicas_recomendaciones_y_alcance_kardex_mecanico_consumos(api):
    client, headers, engine = api

    # Verificar TECH_WRITE incluye rutas de actualización/eliminación de recomendaciones
    assert "actualizar_recomendacion_orden" in TECH_WRITE
    assert "eliminar_recomendacion_orden" in TECH_WRITE

    # Crear movimientos de kardex:
    # 1) Compra global (id_registro=None)
    # 2) Salida en orden 1 (asignada a mecánico 2)
    # 3) Salida en orden 2 (asignada a mecánico 3)
    # 4) Orden 4 sin asignar y movimiento vinculado a orden 4
    with Session(engine) as db:
        db.add(Registro(id_registro=4, id_vehiculo=1, id_encargado=None, estado=1, costo_total=20.0))
        db.flush()
        db.add_all([
            MovimientoKardex(
                id_producto=1,
                tipo_movimiento="ENTRADA",
                origen="COMPRA_PROVEEDOR",
                cantidad=5,
                stock_anterior=10,
                stock_nuevo=15,
                id_registro=None,
                id_usuario=1,
                motivo="Compra global empresa",
            ),
            MovimientoKardex(
                id_producto=1,
                tipo_movimiento="SALIDA",
                origen="ORDEN_TALLER",
                cantidad=1,
                stock_anterior=15,
                stock_nuevo=14,
                id_registro=1,
                id_usuario=2,
                motivo="Consumo orden 1",
            ),
            MovimientoKardex(
                id_producto=1,
                tipo_movimiento="SALIDA",
                origen="ORDEN_TALLER",
                cantidad=1,
                stock_anterior=14,
                stock_nuevo=13,
                id_registro=2,
                id_usuario=3,
                motivo="Consumo orden 2",
            ),
            MovimientoKardex(
                id_producto=1,
                tipo_movimiento="SALIDA",
                origen="ORDEN_TALLER",
                cantidad=1,
                stock_anterior=13,
                stock_nuevo=12,
                id_registro=4,
                id_usuario=1,
                motivo="Consumo orden sin asignar",
            ),
        ])
        db.commit()

    # Mecánico 2 con solo inventario_consumos -> solo ve orden 1 (suya) y orden 4 (sin asignar)
    assert client.put("/api/usuarios/2/permisos", json={"permisos": ["inventario_consumos"]}, headers=headers[1]).status_code == 200
    movs_mec = client.get("/api/kardex/movimientos", headers=headers[2])
    assert movs_mec.status_code == 200
    reg_ids = {m["id_registro"] for m in movs_mec.json()}
    assert reg_ids == {1, 4}
    assert all(m["motivo"] != "Compra global empresa" for m in movs_mec.json())

    # Mecánico 2 con inventario_entradas -> puede ver movimientos globales también
    assert client.put("/api/usuarios/2/permisos", json={"permisos": ["inventario_entradas"]}, headers=headers[1]).status_code == 200
    movs_mec_ent = client.get("/api/kardex/movimientos", headers=headers[2])
    assert movs_mec_ent.status_code == 200
    assert None in {m["id_registro"] for m in movs_mec_ent.json()}


def test_caja_no_revierte_venta_mostrador_que_no_entro_a_caja_y_anulacion_egreso_idempotente(api):
    client, headers, engine = api

    # 1. Crear venta directa con caja CERRADA (no entra a caja)
    r_venta = client.post(
        "/api/productos/venta-directa",
        json={"id_producto": 1, "cantidad": 1, "metodo_pago": "EFECTIVO", "id_operacion": "vd-cerrada-1"},
        headers=headers[1],
    )
    assert r_venta.status_code == 200, r_venta.text
    fac_id = r_venta.json()["id_factura"]

    # Abrir caja con $100 y luego anular esa factura -> NO debe descontar de la caja del turno actual
    assert client.post("/api/caja/apertura", json={"monto_inicial": 100.0}, headers=headers[1]).status_code == 201
    assert client.delete(f"/api/facturas/{fac_id}", headers=headers[1]).status_code == 204
    assert client.get("/api/caja/resumen", headers=headers[1]).json()["saldo_actual"] == 100.0

    # 2. Registrar egreso en efectivo (descuenta $20 -> 80) y verificar que segunda anulación retorna 400 sin duplicar ingreso
    r_eg = client.post(
        "/api/pagos-empleado",
        json={"id_empleado": 0, "concepto": "Insumos limpieza", "categoria": "Otro", "monto": 20.0, "metodo_pago": "EFECTIVO"},
        headers=headers[1],
    )
    assert r_eg.status_code == 201, r_eg.text
    eg_id = r_eg.json()["id_pago"]
    assert client.get("/api/caja/resumen", headers=headers[1]).json()["saldo_actual"] == 80.0
    assert client.delete(f"/api/pagos-empleado/{eg_id}", headers=headers[1]).status_code == 204
    assert client.get("/api/caja/resumen", headers=headers[1]).json()["saldo_actual"] == 100.0
    assert client.delete(f"/api/pagos-empleado/{eg_id}", headers=headers[1]).status_code == 400
    with Session(engine) as db:
        ingresos_rev = db.query(MovimientoCaja).filter(
            MovimientoCaja.referencia == f"EGRESO-{eg_id}",
            MovimientoCaja.tipo == "INGRESO",
        ).count()
        assert ingresos_rev == 1


def test_cobro_efectivo_orden_sin_apertura_manual_abre_caja_y_concilia_reportes(api):
    client, headers, engine = api

    res_inicial = client.get("/api/caja/resumen", headers=headers[1]).json()
    assert res_inicial["caja_abierta"] is False
    assert res_inicial["saldo_actual"] == 0.0
    assert res_inicial["ingresos_hoy"] == 0.0

    # 1. Abono parcial en EFECTIVO en orden 1 sin apertura manual previa -> abre caja automáticamente y registra ingreso
    p1 = client.post(
        "/api/registros/1/pagos",
        json={"monto_recibido": 20.0, "metodo_pago": "EFECTIVO", "id_operacion": "ef-auto-1"},
        headers=headers[1],
    )
    assert p1.status_code == 201, p1.text

    resumen1 = client.get("/api/caja/resumen", headers=headers[1]).json()
    assert resumen1["caja_abierta"] is True
    assert resumen1["saldo_actual"] == 20.0
    assert resumen1["ingresos_hoy"] == 20.0
    assert resumen1["sesion_actual"]["estado"] == "ABIERTA"
    assert resumen1["sesion_actual"]["total_ingresos"] == 20.0
    assert resumen1["sesion_actual"]["saldo_esperado"] == 20.0

    movs1 = client.get("/api/caja/movimientos", headers=headers[1]).json()
    ingresos_ord1 = [m for m in movs1 if m["tipo"] == "INGRESO" and m["id_registro"] == 1]
    assert len(ingresos_ord1) == 1
    assert ingresos_ord1[0]["monto"] == 20.0
    assert ingresos_ord1[0]["referencia"] == "ORD-000001"
    assert ingresos_ord1[0]["saldo_anterior"] == 0.0
    assert ingresos_ord1[0]["saldo_resultante"] == 20.0

    # Reintento idempotente con mismo id_operacion NO duplica movimiento en caja
    p1_rep = client.post(
        "/api/registros/1/pagos",
        json={"monto_recibido": 20.0, "metodo_pago": "EFECTIVO", "id_operacion": "ef-auto-1"},
        headers=headers[1],
    )
    assert p1_rep.status_code == 201
    assert client.get("/api/caja/resumen", headers=headers[1]).json()["saldo_actual"] == 20.0

    # 2. Liquidación en TRANSFERENCIA de orden 1 NO altera caja
    p2 = client.post(
        "/api/registros/1/pagos",
        json={"monto_recibido": 30.0, "metodo_pago": "TRANSFERENCIA", "id_operacion": "trf-1"},
        headers=headers[1],
    )
    assert p2.status_code == 201, p2.text
    assert client.get("/api/caja/resumen", headers=headers[1]).json()["saldo_actual"] == 20.0

    # 3. Cierre de la sesión auto-abierta y nuevo cobro vía /confirmar-pago sin reapertura manual
    cierre = client.post("/api/caja/cierre", json={"monto_fisico_contado": 20.0}, headers=headers[1])
    assert cierre.status_code == 200, cierre.text
    assert cierre.json()["estado"] == "CERRADA"
    assert cierre.json()["diferencia"] == 0.0
    assert client.get("/api/caja/resumen", headers=headers[1]).json()["caja_abierta"] is False

    nv2 = client.post(
        "/api/notas-venta/2/confirmar-pago",
        json={"monto_recibido": 50.0, "metodo_pago": "EFECTIVO", "id_operacion": "nv2-ef"},
        headers=headers[1],
    )
    assert nv2.status_code == 200, nv2.text

    resumen2 = client.get("/api/caja/resumen", headers=headers[1]).json()
    assert resumen2["caja_abierta"] is True
    assert resumen2["saldo_actual"] == 70.0
    assert resumen2["ingresos_hoy"] == 70.0
    assert resumen2["fondo_apertura_hoy"] == 20.0

    # Cadena continua de saldos en MovimientoCaja
    with Session(engine) as db:
        movs_db = db.query(MovimientoCaja).order_by(MovimientoCaja.id_movimiento.asc()).all()
        assert len(movs_db) >= 5
        for anterior, siguiente in zip(movs_db, movs_db[1:]):
            assert anterior.saldo_resultante == siguiente.saldo_anterior

    # Reportes financieros reflejan EFECTIVO y TRANSFERENCIA correctamente
    rep_fin = client.get("/api/finanzas/resumen-periodo", headers=headers[1]).json()
    assert rep_fin["ingresos_servicios"] == 100.0
    assert rep_fin["total_ingresos"] == 100.0
    assert rep_fin["desglose_metodos"]["EFECTIVO"] == 70.0
    assert rep_fin["desglose_metodos"]["TRANSFERENCIA"] == 30.0

    rep_nv = client.get("/api/notas-venta/reportes/financiero", headers=headers[1]).json()
    assert rep_nv["total_ingresos"] == 100.0
    assert rep_nv["desglose_metodos"]["EFECTIVO"] == 70.0
    assert rep_nv["desglose_metodos"]["TRANSFERENCIA"] == 30.0


def test_indice_unico_caja_abierta_migracion_y_orden_bloqueo_efectivo(api, monkeypatch):
    import pytest
    from sqlalchemy import create_engine, text
    from sqlalchemy.exc import IntegrityError
    from app.core.migrations import migrate_workshop_schema
    from app.modules.finanzas.models import CierreCaja
    from app.modules.finanzas.service import CajaService

    client, headers, engine = api

    # 1. Índice único parcial en modelo impide dos sesiones ABIERTA simultáneas y permite múltiples CERRADA
    with Session(engine) as db:
        db.add(CierreCaja(monto_inicial=10.0, saldo_esperado=10.0, estado="CERRADA"))
        db.add(CierreCaja(monto_inicial=20.0, saldo_esperado=20.0, estado="CERRADA"))
        db.add(CierreCaja(monto_inicial=30.0, saldo_esperado=30.0, estado="ABIERTA"))
        db.commit()
        db.add(CierreCaja(monto_inicial=40.0, saldo_esperado=40.0, estado="ABIERTA"))
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
        db.query(CierreCaja).delete()
        db.commit()

    # 2. migrate_workshop_schema crea el índice único parcial de forma idempotente en tablas legacy sin índice
    legacy_engine = create_engine("sqlite://")
    try:
        with legacy_engine.begin() as conn:
            conn.execute(text("CREATE TABLE cierres_caja (id_cierre INTEGER PRIMARY KEY, estado VARCHAR(20))"))
        migrate_workshop_schema(legacy_engine)
        migrate_workshop_schema(legacy_engine)
        with legacy_engine.begin() as conn:
            conn.execute(text("INSERT INTO cierres_caja (id_cierre, estado) VALUES (1, 'ABIERTA')"))
            with pytest.raises(IntegrityError):
                conn.execute(text("INSERT INTO cierres_caja (id_cierre, estado) VALUES (2, 'ABIERTA')"))
    finally:
        legacy_engine.dispose()

    # 3. En cobro EFECTIVO, bloquear_operacion se ejecuta ANTES de la primera consulta (nota/registro)
    eventos = []
    orig_bloquear = CajaService.bloquear_operacion

    def trace_bloquear(db):
        eventos.append(("bloquear", len(db.identity_map)))
        return orig_bloquear(db)

    monkeypatch.setattr(CajaService, "bloquear_operacion", staticmethod(trace_bloquear))

    r_trf = client.post(
        "/api/registros/1/pagos",
        json={"monto_recibido": 10.0, "metodo_pago": "TRANSFERENCIA", "id_operacion": "ord-trf-no-lock"},
        headers=headers[1],
    )
    assert r_trf.status_code == 201
    assert eventos == []

    r_ef = client.post(
        "/api/registros/1/pagos",
        json={"monto_recibido": 15.0, "metodo_pago": "EFECTIVO", "id_operacion": "ord-ef-lock"},
        headers=headers[1],
    )
    assert r_ef.status_code == 201
    assert eventos[0] == ("bloquear", 0)

    eventos.clear()
    r_nv = client.post(
        "/api/notas-venta/2/confirmar-pago",
        json={"monto_recibido": 50.0, "metodo_pago": "EFECTIVO", "id_operacion": "nv-ef-lock"},
        headers=headers[1],
    )
    assert r_nv.status_code == 200
    assert eventos[0] == ("bloquear", 0)
