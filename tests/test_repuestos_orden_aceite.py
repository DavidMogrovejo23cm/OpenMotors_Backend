import pytest
from sqlalchemy.orm import Session
from tests.test_permisos import api
from tests.test_flujo_inventario_herramientas import request_ok
from app.modules.taller.models import Registro, Presupuesto, ItemPresupuesto, TrabajoSolicitado, RecepcionVehiculo
from app.modules.inventario.models import Producto
from app.modules.inventario.movimientos import consumo_neto
from app.modules.taller.aceite_orden import es_cambio_aceite_motor


def utilizar(client, h, cantidad=2, op='utilizar'):
    return client.post('/api/registros/1/repuestos/utilizar', headers=h[1], json={
        'id_producto': 1, 'cantidad': cantidad, 'id_operacion': op})


def test_utilizar_devolver_sincroniza_precios_totales_e_idempotencia(api):
    client, h, engine = api
    with Session(engine) as db:
        p = db.get(Presupuesto, 1)
        p.estado = 'APROBADO_PARCIAL'
        p.descuento = 3
        p.items.append(ItemPresupuesto(tipo_item='MANO_OBRA', descripcion='Revisión pendiente', cantidad=1,
                                      precio_unitario=20, subtotal=20, estado_aprobacion='RECHAZADO'))
        db.commit()
    for _ in range(2):
        r = utilizar(client, h)
        assert r.status_code == 200, r.text
    assert utilizar(client, h, cantidad=3).status_code == 409
    with Session(engine) as db:
        assert db.get(Producto, 1).stock == 8
        p = db.get(Presupuesto, 1)
        assert p.total_presupuestado == 37
        assert p.total_aprobado == 17
        assert p.estado == 'APROBADO_PARCIAL'
        assert p.items[0].estado_aprobacion == 'RECHAZADO'
        assert db.get(Registro, 1).costo_total == 17
    data = {'codigo_barras': '123456789', 'cantidad': 1, 'id_registro': 1,
            'origen': 'DEVOLUCION_TALLER', 'motivo': 'Unidad sobrante', 'id_operacion': 'devolver'}
    for _ in range(2):
        request_ok(client, 'POST', '/api/kardex/entrada', h[1], data)
    with Session(engine) as db:
        p = db.get(Presupuesto, 1)
        assert p.total_aprobado == 7
        assert p.subtotal_repuestos == 10
        assert db.get(Producto, 1).stock == 9
        assert consumo_neto(db, 1, 1) == 1
        assert db.get(Registro, 1).costo_total == 7


def test_sin_stock_revierte_tambien_el_presupuesto(api):
    client, h, engine = api
    r = utilizar(client, h, cantidad=11)
    assert r.status_code == 400, r.text
    with Session(engine) as db:
        assert db.get(Presupuesto, 1).items == []
        assert db.get(Producto, 1).stock == 10
        assert db.get(Registro, 1).costo_total == 50


def test_devolucion_total_permite_presupuesto_sin_repuestos(api):
    client, h, engine = api
    assert utilizar(client, h).status_code == 200
    request_ok(client, 'POST', '/api/kardex/entrada', h[1], {
        'codigo_barras': '123456789', 'cantidad': 2, 'id_registro': 1,
        'origen': 'DEVOLUCION_TALLER', 'motivo': 'Devolución completa', 'id_operacion': 'total'})
    with Session(engine) as db:
        assert db.get(Presupuesto, 1).items == []
        assert db.get(Presupuesto, 1).total_aprobado == 0
        assert db.get(Registro, 1).costo_total == 0
        assert db.get(Producto, 1).stock == 10


@pytest.mark.parametrize('campo,valor', [('estado', 2), ('estado', 3), ('monto_pagado', 1)])
def test_bloquea_utilizar_en_orden_cerrada_o_con_pagos(api, campo, valor):
    client, h, engine = api
    with Session(engine) as db:
        setattr(db.get(Registro, 1), campo, valor)
        db.commit()
    assert utilizar(client, h).status_code == 400


def test_utilizar_requiere_admin_y_recepcion_diagnostico(api):
    client, h, engine = api
    payload = {'id_producto': 1, 'cantidad': 1, 'id_operacion': 'no-autorizado'}
    for user in (2, 4):
        assert client.post('/api/registros/1/repuestos/utilizar', headers=h[user], json=payload).status_code == 403
    with Session(engine) as db:
        db.get(Registro, 1).flujo_integrado = True
        db.commit()
    assert utilizar(client, h).status_code == 400
    with Session(engine) as db:
        db.add(RecepcionVehiculo(id_registro=1, id_vehiculo=1, kilometraje=1000,
                                foto_frente='a', foto_posterior='b', foto_lateral_izq='c', foto_lateral_der='d', firma_cliente='f'))
        db.commit()
    assert utilizar(client, h).status_code == 200


@pytest.mark.parametrize('texto,esperado', [
    ('Cambio de aceite', True), ('Cambio de aceite y revisión de frenos', True), ('CAMBIO ACEITE DE MOTOR', True),
    ('Cambio de aceite de transmisión', False), ('Filtro de aceite', False),
    ('Revisar nivel de aceite', False), ('Aceite 5W30', False),
])
def test_detecta_solo_cambio_aceite_motor(texto, esperado):
    assert es_cambio_aceite_motor(texto) is esperado


def test_servicio_seleccionado_aparece_sin_reiniciar_prediccion_y_respeta_cancelacion(api):
    client, h, engine = api
    with Session(engine) as db:
        db.get(Registro, 1).descripcion = 'Cambio de aceite'
        db.commit()
    flow = request_ok(client, 'GET', '/api/registros/1/flujo', h[1])
    assert flow['cambio_aceite_solicitado'] is True
    assert flow['cambio_aceite_registrado'] is False
    with Session(engine) as db:
        db.add(TrabajoSolicitado(id_registro=1, titulo='Cambio de aceite', estado='CANCELADO'))
        db.commit()
    assert request_ok(client, 'GET', '/api/registros/1/flujo', h[1])['cambio_aceite_solicitado'] is False


@pytest.mark.parametrize('manual', [False, True])
def test_entrega_actualiza_prediccion_y_respeta_intervalo_manual(api, manual):
    client, h, engine = api
    with Session(engine) as db:
        reg = db.get(Registro, 1)
        reg.descripcion = 'Cambio de aceite'
        reg.estado = 2
        reg.estado_pago = 'PAGADO'
        db.commit()
    if manual:
        request_ok(client, 'POST', '/api/mantenimientos', h[1], {
            'id_vehiculo': 1, 'tipo': 'CAMBIO_ACEITE', 'km_servicio': 50000,
            'intervalo_km': 7500, 'aceite_utilizado': 'Mobil 5W30', 'id_registro': 1})
    request_ok(client, 'POST', '/api/entregas', h[1], {
        'id_registro': 1, 'persona_recibe': 'Cliente Prueba', 'kilometraje_salida': 50010})
    estado = request_ok(client, 'GET', '/api/alertas/vehiculo/1', h[1])[0]
    assert estado['registrado'] is True
    assert estado['ultimoCambioKm'] == (50000 if manual else 50010)
    if manual:
        assert estado['proximoCambioKm'] == 57500
        assert estado['aceiteUtilizado'] == 'Mobil 5W30'
    else:
        assert estado['proximoCambioKm'] == 50010 + estado['intervaloKm']


def test_devolucion_con_abono_no_modifica_stock_ni_presupuesto(api):
    client, h, engine = api
    assert utilizar(client, h).status_code == 200
    with Session(engine) as db:
        reg = db.get(Registro, 1)
        reg.monto_pagado = 1
        reg.estado_pago = 'PARCIAL'
        db.commit()
    result = client.post('/api/kardex/entrada', headers=h[1], json={
        'codigo_barras': '123456789', 'cantidad': 1, 'id_registro': 1,
        'origen': 'DEVOLUCION_TALLER', 'motivo': 'Devolución con abono'})
    assert result.status_code == 400
    with Session(engine) as db:
        assert db.get(Producto, 1).stock == 8
        assert db.get(Presupuesto, 1).total_aprobado == 20


def test_crea_presupuesto_si_orden_no_tiene_uno_y_arranca_trabajo(api):
    client, h, engine = api
    with Session(engine) as db:
        db.delete(db.get(Presupuesto, 1))
        db.get(Registro, 1).estado = 0
        db.commit()
    result = utilizar(client, h)
    assert result.status_code == 200, result.text
    presupuesto = result.json()['presupuesto']
    assert presupuesto['total_aprobado'] == 20
    with Session(engine) as db:
        assert db.get(Registro, 1).estado == 1
        assert db.get(Producto, 1).stock == 8


def test_operacion_con_sesion_sin_autoflush_como_produccion(api):
    _, _, engine = api
    from app.modules.taller.schemas import RepuestoOrdenCreate
    from app.modules.taller.repuestos_orden import agregar_y_utilizar
    with Session(engine, autoflush=False) as db:
        result = agregar_y_utilizar(db, 1, RepuestoOrdenCreate(id_producto=1, cantidad=1, id_operacion='autoflush'), 1)
        assert result['presupuesto']['total_aprobado'] == 10
        assert consumo_neto(db, 1, 1) == 1


@pytest.mark.parametrize('descripcion', ['Cambio de aceite de caja', 'Revisión de filtro de aceite'])
def test_entrega_de_otro_servicio_no_reinicia_aceite_motor(api, descripcion):
    client, h, engine = api
    with Session(engine) as db:
        reg = db.get(Registro, 1)
        reg.descripcion = descripcion
        reg.estado = 2
        reg.estado_pago = 'PAGADO'
        db.commit()
    request_ok(client, 'POST', '/api/entregas', h[1], {
        'id_registro': 1, 'persona_recibe': 'Cliente Prueba', 'kilometraje_salida': 50000})
    estado = request_ok(client, 'GET', '/api/alertas/vehiculo/1', h[1])[0]
    assert estado['registrado'] is False
