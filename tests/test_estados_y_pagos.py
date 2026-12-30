"""Contrato de trabajo/pagos con transacciones reales en bases aisladas."""
from decimal import Decimal
import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text, select, func, event
from sqlalchemy.orm import Session
from app.core.transactions import TransactionSession, register_request_session
from app.main import app
from app.core.database import Base, get_db
from app.core.security import create_access_token
from app.core.migrations import migrate_order_states
from app.modules.usuarios.models import Usuario
from app.modules.roles.models import Rol, UsuarioRol
from app.modules.vehiculos.models import Vehiculo
from app.modules.taller.models import Registro
from app.modules.taller.pagos import PagoOrden

@pytest.fixture
def orden(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'pagos.sqlite'}", connect_args={"check_same_thread": False, "timeout": 10})
    @event.listens_for(engine, 'connect')
    def configure(conn, _):
        conn.isolation_level = None
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA foreign_keys=ON')
    @event.listens_for(engine, 'begin')
    def begin(conn):
        conn.exec_driver_sql('BEGIN IMMEDIATE' if conn.get_execution_options().get('sqlite_tx_mode') == 'IMMEDIATE' else 'BEGIN')
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        for i, name in [(1, "ADMIN"), (2, "CLIENTE")]:
            db.add(Rol(id_rol=i, nombre=name))
            db.add(Usuario(id_usuario=i, nombre_completo=name, nombre_usuario=name, correo=f"{name}@test.local", contrasena="unused"))
        db.flush()
        db.add_all([UsuarioRol(id_usuario=1, id_rol=1, estado=1), UsuarioRol(id_usuario=2, id_rol=2, estado=1)])
        db.add(Vehiculo(id_vehiculo=1, placa="ABC-1234", marca="Kia", modelo="Rio", anio=2025, id_usuario=2))
        db.flush()
        db.add(Registro(id_registro=1, id_vehiculo=1, costo_total=100, estado=0))
        db.commit()
    def session(request: Request):
        with TransactionSession(engine, autoflush=False) as db:
            register_request_session(db)
            if request.method not in ('GET', 'HEAD', 'OPTIONS'):
                db.connection(execution_options={'sqlite_tx_mode': 'IMMEDIATE'})
            yield db
    previous = app.dependency_overrides.copy()
    app.dependency_overrides[get_db] = session
    headers = {"Authorization": "Bearer " + create_access_token(1, "ADMIN", "ADMIN@test.local")}
    client = TestClient(app, raise_server_exceptions=True)
    try:
        yield client, headers, engine
    finally:
        client.close()
    app.dependency_overrides.clear()
    app.dependency_overrides.update(previous)
    engine.dispose()

def test_transiciones_fechas_y_pago_independiente(orden):
    client, headers, _ = orden
    def cambiar(n):
        return client.patch("/api/registros/1/estado", json={"estado": n}, headers=headers)
    assert cambiar(2).status_code == 400  # No saltar pendiente -> finalizada.
    assert cambiar(7).status_code == 400
    assert cambiar(1).json()["fecha_completado"] is None
    finalizada = cambiar(2).json()
    assert finalizada["fecha_completado"] is not None
    assert finalizada["estado_pago"] == "PENDIENTE"
    assert cambiar(3).status_code == 400  # No entregar sin pagar.
    assert cambiar(1).json()["fecha_completado"] is None  # Reproceso.
    assert cambiar(2).status_code == 200
    pago = client.post("/api/registros/1/pagos", json={"monto": 100, "metodo_pago": "EFECTIVO", "id_operacion": "total"}, headers=headers)
    assert pago.status_code == 201
    assert pago.json()["estado"] == 2
    assert pago.json()["estado_pago"] == "PAGADO"
    assert cambiar(3).json()["fecha_entregado"] is not None
    assert cambiar(1).status_code == 400
    assert cambiar(3).status_code == 200  # Repetir estado no crea otra entrega.

def test_abonos_auditoria_y_reintento(orden):
    client, headers, engine = orden
    payload = {"monto": 30, "metodo_pago": "TRANSFERENCIA", "id_operacion": "abono-1"}
    for _ in range(2):
        res = client.post("/api/registros/1/pagos", json=payload, headers=headers)
        assert res.status_code == 201
        assert res.json()["monto_pagado"] == 30
        assert res.json()["estado_pago"] == "PARCIAL"
        assert res.json()["saldo_pendiente"] == 70
        assert res.json()["estado"] == 0
    collision = client.post("/api/registros/1/pagos", json={**payload, "monto": 40}, headers=headers)
    assert collision.status_code == 400
    res = client.post("/api/registros/1/pagos", json={"monto": 70, "metodo_pago": "EFECTIVO", "id_operacion": "abono-2"}, headers=headers)
    assert res.json()["estado_pago"] == "PAGADO"
    assert res.json()["saldo_pendiente"] == 0
    assert len(res.json()["pagos"]) == 2
    with Session(engine) as db:
        pagos = db.scalars(select(PagoOrden)).all()
        assert sum(p.monto for p in pagos) == Decimal("100.00")
        assert all(p.id_usuario == 1 for p in pagos)

@pytest.mark.parametrize("payload", [{"monto": -1}, {"monto": 0}, {"monto": 101}, {"monto": 0.001}, {"monto": 10, "metodo_pago": "OTRO"}])
def test_rechaza_pagos_invalidos_sin_alterar_saldo(orden, payload):
    client, headers, engine = orden
    assert client.post("/api/registros/1/pagos", json=payload, headers=headers).status_code == 400
    reg = client.get("/api/registros/1", headers=headers).json()
    assert reg["monto_pagado"] == 0
    assert reg["saldo_pendiente"] == 100
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(PagoOrden)) == 0

def test_cliente_no_puede_registrar_cobros(orden):
    client, _, _ = orden
    headers = {"Authorization": "Bearer " + create_access_token(2, "CLIENTE", "CLIENTE@test.local")}
    assert client.post("/api/registros/1/pagos", json={"monto": 100}, headers=headers).status_code == 403


def test_mitad_deuda_y_liquidacion_con_metodos_mixtos(orden):
    client, headers, engine = orden
    for key, metodo, monto, saldo in [("mitad", "EFECTIVO", 50, 50), ("resto", "TARJETA", 50, 0)]:
        payload = {"monto": monto, "metodo_pago": metodo, "id_operacion": key}
        for _ in range(2):
            res = client.post("/api/registros/1/pagos", json=payload, headers=headers)
            assert res.status_code == 201, res.text
            assert res.json()["saldo_pendiente"] == saldo
        deuda = client.get("/api/finanzas/deudas", headers=headers).json()
        assert deuda["total_cartera_pendiente"] == saldo
        resumen = client.get("/api/finanzas/resumen-periodo", headers=headers).json()
        assert resumen["total_ingresos"] == 100 - saldo
    assert resumen["desglose_metodos"]["EFECTIVO"] == 50
    assert resumen["desglose_metodos"]["TARJETA"] == 50
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(PagoOrden)) == 2


def test_abono_historico_se_conserva_al_cobrar_el_resto(orden):
    from datetime import date
    client, headers, engine = orden
    with Session(engine) as db:
        reg = db.get(Registro, 1)
        reg.fecha = date(2020, 1, 10)
        reg.monto_pagado = 50
        reg.estado_pago = "PARCIAL"
        db.commit()
    res = client.post("/api/registros/1/pagos", json={"monto": 50, "metodo_pago": "TRANSFERENCIA", "id_operacion": "resto"}, headers=headers)
    assert res.status_code == 201
    assert res.json()["monto_pagado"] == 100
    resumen = client.get("/api/finanzas/resumen-periodo", headers=headers).json()
    assert resumen["total_ingresos"] == 100
    assert resumen["desglose_metodos"]["SIN_CLASIFICAR"] == 50
    historico = client.get("/api/finanzas/resumen-periodo?fecha_inicio=2020-01-01&fecha_fin=2020-01-31", headers=headers).json()
    assert historico["total_ingresos"] == 50


def test_preparar_cobro_conserva_descuento_y_no_esconde_perdidas(orden):
    from app.modules.inventario.models import Categoria, Producto
    from app.modules.taller.models import ItemPresupuesto, Presupuesto
    client, headers, engine = orden
    with Session(engine) as db:
        cat = Categoria(nombre="Repuestos")
        db.add(cat)
        db.flush()
        prod = Producto(codigo_personal="REP-PERD-1", nombre="Repuesto costoso", costo=120.0, pvp=100.0, stock=5, id_categoria=cat.id_categoria)
        db.add(prod)
        db.flush()
        pres = Presupuesto(numero_presupuesto="PRE-PERD-1", id_registro=1, id_vehiculo=1, id_usuario=1, estado="APROBADO_TOTAL", total_presupuestado=100.0, total_aprobado=100.0)
        db.add(pres)
        db.flush()
        db.add(ItemPresupuesto(id_presupuesto=pres.id_presupuesto, tipo_item="REPUESTO", id_producto=prod.id_producto, descripcion="Repuesto costoso", cantidad=1, precio_unitario=100.0, subtotal=100.0, estado_aprobacion="APROBADO"))
        db.commit()
    preparar = lambda **extra: client.post("/api/notas-venta/preparar", json={"id_registro": 1, **extra}, headers=headers)
    primera = preparar(descuento=10).json()
    assert primera["total"] == 90
    assert primera["ganancia_neta_taller"] == -30
    repetida = preparar().json()
    assert repetida["id_nota_venta"] == primera["id_nota_venta"]
    assert repetida["descuento"] == 10
    assert repetida["total"] == 90
    sin_descuento = preparar(descuento=0).json()
    assert sin_descuento["total"] == 100


def test_nota_venta_abonos_reintentos_y_sobrepago(orden):
    client, headers, _ = orden
    nota = client.post("/api/notas-venta/preparar", json={"id_registro": 1}, headers=headers).json()
    url = f'/api/notas-venta/{nota["id_nota_venta"]}/confirmar-pago'
    for key, monto, estado in [("primero", 50, "PARCIAL"), ("segundo", 50, "PAGADO")]:
        payload = {"monto": monto, "metodo_pago": "EFECTIVO", "id_operacion": key}
        for _ in range(2):
            res = client.post(url, json=payload, headers=headers)
            assert res.status_code == 200, res.text
            assert res.json()["estado_pago"] == estado
    res = client.post(url, json={"monto": 1, "metodo_pago": "EFECTIVO", "id_operacion": "exceso"}, headers=headers)
    assert res.status_code == 400
    reg = client.get("/api/registros/1", headers=headers).json()
    assert reg["monto_pagado"] == 100
    assert len(reg["pagos"]) == 2


@pytest.mark.parametrize("monto,misma_clave,total,cantidad", [(50, True, 50, 1), (50, False, 100, 2), (80, False, 80, 1)])
def test_cobros_simultaneos_no_duplican_ni_pierden_dinero(orden, monto, misma_clave, total, cantidad):
    from concurrent.futures import ThreadPoolExecutor
    client, headers, engine = orden
    def pagar(i):
        return client.post('/api/registros/1/pagos', json={
            'monto': monto, 'metodo_pago': 'TRANSFERENCIA',
            'id_operacion': 'misma' if misma_clave else f'pago-{i}',
        }, headers=headers)
    with ThreadPoolExecutor(max_workers=2) as pool:
        respuestas = list(pool.map(pagar, range(2)))
    assert sorted(r.status_code for r in respuestas) == ([201, 400] if monto == 80 else [201, 201])
    with Session(engine) as db:
        assert db.get(Registro, 1).monto_pagado == total
        assert db.scalar(select(func.sum(PagoOrden.monto))) == Decimal(total)
        assert db.scalar(select(func.count()).select_from(PagoOrden)) == cantidad


def test_fallo_despues_de_caja_revierte_pago_y_saldo(orden, monkeypatch):
    from app.core.exceptions import BusinessValidationError
    from app.modules.finanzas.service import CajaService
    from app.modules.finanzas.models import MovimientoCaja
    client, headers, engine = orden
    with Session(engine) as db:
        CajaService.abrir_caja(db, 0, 'Prueba', 1)
    original = CajaService.registrar_cobro_efectivo_si_abierta
    def fallar(*args, **kwargs):
        original(*args, **kwargs)
        raise BusinessValidationError('Fallo simulado después del movimiento')
    monkeypatch.setattr(CajaService, 'registrar_cobro_efectivo_si_abierta', fallar)
    res = client.post('/api/registros/1/pagos', json={'monto': 50, 'metodo_pago': 'EFECTIVO', 'id_operacion': 'fallo'}, headers=headers)
    assert res.status_code == 400
    with Session(engine) as db:
        assert db.get(Registro, 1).monto_pagado == 0
        assert db.scalar(select(func.count()).select_from(PagoOrden)) == 0
        assert db.scalar(select(func.count()).select_from(MovimientoCaja).where(MovimientoCaja.id_registro == 1)) == 0
        assert CajaService.saldo_actual(db) == 0

def test_migracion_conserva_estado_y_no_infiere_pago_de_factura():
    engine = create_engine("sqlite://")
    with engine.begin() as c:
        c.execute(text("CREATE TABLE registros (id_registro INTEGER PRIMARY KEY, estado INTEGER, costo_total FLOAT, fecha_completado TEXT, fecha_entregado TEXT)"))
        for i, state in enumerate([0, 1, 2, 3, 4, 7, 8, 99], 1):
            c.execute(text("INSERT INTO registros VALUES (:id, :estado, 100, NULL, NULL)"), {"id": i, "estado": state})
    migrate_order_states(engine)
    migrate_order_states(engine)
    with engine.connect() as c:
        rows = c.execute(text("SELECT * FROM registros ORDER BY id_registro")).mappings().all()
        assert [r["estado_legacy"] for r in rows] == [0, 1, 2, 3, 4, 7, 8, 99]
        assert all(r["estado"] in (0, 1, 2, 3) for r in rows)
        assert rows[4]["estado_pago"] == "PENDIENTE"  # Facturado no demuestra pago.
        assert rows[4]["revision_estado"]
        assert rows[5]["estado"] == 2
        assert rows[5]["estado_pago"] == "PAGADO"
        assert rows[7]["revision_estado"]
    engine.dispose()


def test_migracion_reanuda_un_esquema_incompleto():
    engine = create_engine("sqlite://")
    with engine.begin() as c:
        c.execute(text("CREATE TABLE registros (id_registro INTEGER PRIMARY KEY, estado INTEGER, costo_total FLOAT, estado_pago VARCHAR(20) DEFAULT 'PENDIENTE')"))
        c.execute(text("INSERT INTO registros (id_registro, estado, costo_total) VALUES (1, 7, 30)"))
    migrate_order_states(engine)
    migrate_order_states(engine)
    with engine.connect() as c:
        row = c.execute(text("SELECT * FROM registros")).mappings().one()
        assert row["estado_version"] == 1
        assert row["estado_legacy"] == 7
        assert row["monto_pagado"] == 30
        assert row["estado_pago"] == "PAGADO"
    engine.dispose()


def test_cobro_efectivo_sin_caja_abierta_desde_registro_y_nota_venta_y_rollback(orden, monkeypatch):
    from app.core.exceptions import BusinessValidationError
    from app.modules.finanzas.service import CajaService
    from app.modules.finanzas.models import CierreCaja, MovimientoCaja
    client, headers, engine = orden

    res_init = client.get("/api/caja/resumen", headers=headers).json()
    assert res_init["caja_abierta"] is False
    assert res_init["saldo_actual"] == 0.0

    # 1. Rollback completo si falla después de registrar caja automáticamente (sin apertura previa)
    original = CajaService.registrar_cobro_efectivo_si_abierta

    def fallar(*args, **kwargs):
        original(*args, **kwargs)
        raise BusinessValidationError("Fallo simulado sin apertura previa")

    monkeypatch.setattr(CajaService, "registrar_cobro_efectivo_si_abierta", fallar)
    r_fail = client.post(
        "/api/registros/1/pagos",
        json={"monto": 40, "metodo_pago": "EFECTIVO", "id_operacion": "fail-auto"},
        headers=headers,
    )
    assert r_fail.status_code == 400
    with Session(engine) as db:
        assert db.get(Registro, 1).monto_pagado == 0
        assert db.scalar(select(func.count()).select_from(PagoOrden)) == 0
        assert db.scalar(select(func.count()).select_from(CierreCaja)) == 0
        assert db.scalar(select(func.count()).select_from(MovimientoCaja)) == 0

    monkeypatch.undo()

    # 2. Pago EFECTIVO desde POST /api/registros/1/pagos sin NotaDeVenta ni apertura previa
    r_p1 = client.post(
        "/api/registros/1/pagos",
        json={"monto": 40, "metodo_pago": "EFECTIVO", "id_operacion": "auto-reg-1"},
        headers=headers,
    )
    assert r_p1.status_code == 201, r_p1.text
    res1 = client.get("/api/caja/resumen", headers=headers).json()
    assert res1["caja_abierta"] is True
    assert res1["saldo_actual"] == 40.0
    assert res1["ingresos_hoy"] == 40.0

    # 3. Pago EFECTIVO restante desde POST /api/notas-venta/{id}/confirmar-pago
    nota = client.post("/api/notas-venta/preparar", json={"id_registro": 1}, headers=headers).json()
    r_p2 = client.post(
        f"/api/notas-venta/{nota['id_nota_venta']}/confirmar-pago",
        json={"monto": 60, "metodo_pago": "EFECTIVO", "id_operacion": "auto-nv-2"},
        headers=headers,
    )
    assert r_p2.status_code == 200, r_p2.text
    assert r_p2.json()["estado_pago"] == "PAGADO"

    res2 = client.get("/api/caja/resumen", headers=headers).json()
    assert res2["caja_abierta"] is True
    assert res2["saldo_actual"] == 100.0
    assert res2["ingresos_hoy"] == 100.0

    movs = client.get("/api/caja/movimientos", headers=headers).json()
    ingresos = [m for m in movs if m["tipo"] == "INGRESO" and m["id_registro"] == 1]
    assert len(ingresos) == 2
    assert sum(m["monto"] for m in ingresos) == 100.0

    fin = client.get("/api/finanzas/resumen-periodo", headers=headers).json()
    assert fin["desglose_metodos"]["EFECTIVO"] == 100.0
    assert fin["total_ingresos"] == 100.0

    rep_nv = client.get("/api/notas-venta/reportes/financiero", headers=headers).json()
    assert rep_nv["desglose_metodos"]["EFECTIVO"] == 100.0
    assert rep_nv["total_ingresos"] == 100.0
