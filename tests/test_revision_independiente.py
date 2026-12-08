"""Regresiones de revisión independiente: credenciales, entradas y atomicidad."""
from decimal import Decimal
import pytest
from pydantic import ValidationError
from sqlalchemy.orm import Session

from tests.test_permisos import api  # noqa: F401
from app.core.security import hash_password, verify_password
from app.core.exceptions import BusinessValidationError
from app.modules.usuarios.schemas import UsuarioCreate, UsuarioUpdate
from app.modules.usuarios.models import Usuario
from app.modules.vehiculos.models import Vehiculo
from app.modules.vehiculos.service import VehiculoService
from app.modules.finanzas.service import _parse_money
from app.modules.inventario.schemas import EscaneoEntradaRequest, VentaDirectaRequest
from app.modules.usuarios.quick_router import QuickAccountCreate
from app.modules.taller.schemas import TrabajoSolicitadoCreate


def test_verificacion_no_acepta_texto_plano_ni_hash_corrupto():
    assert not verify_password('ClaveSegura123', 'ClaveSegura123')
    assert not verify_password('$2b$invalido', '$2b$invalido')
    stored = hash_password('ClaveSegura123')
    assert verify_password('ClaveSegura123', stored)
    assert not verify_password(stored, stored)
    assert not verify_password('OtraClave123', stored)


@pytest.mark.parametrize('password', ['Ab1' + 'x' * 70, 'Ab1' + 'ñ' * 35])
def test_contrasenas_no_se_truncan_a_72_bytes(password):
    with pytest.raises(ValueError, match='72 bytes'):
        hash_password(password)
    with pytest.raises(ValidationError, match='72 bytes'):
        UsuarioCreate(nombre_completo='Ana Torres', correo='ana@gmail.com', contrasena=password)
    with pytest.raises(ValidationError, match='72 bytes'):
        UsuarioUpdate(contrasena=password)


def test_hash_del_cliente_no_se_almacena_como_hash_de_servidor(api):
    client, headers, engine = api
    supplied = hash_password('ClaveSegura123')
    response = client.post('/api/usuarios/registro', json={
        'nombre_completo': 'Ana Torres', 'correo': 'ana.hash@gmail.com',
        'contrasena': supplied,
    })
    # Puede rechazarse por política de contraseña o tratarse como contraseña literal.
    if response.status_code == 201:
        with Session(engine) as db:
            u = db.query(Usuario).filter_by(correo='ana.hash@gmail.com').one()
            assert u.contrasena != supplied
            assert verify_password(supplied, u.contrasena)
        assert client.post('/api/usuarios/login', json={
            'correo': 'ana.hash@gmail.com', 'contrasena': 'ClaveSegura123',
        }).status_code == 401
    else:
        assert response.status_code in (400, 422)


@pytest.mark.parametrize('value', [1e308, Decimal('1e100'), 'NaN', 'Infinity', True, -1, '0.001'])
def test_montos_extremos_se_rechazan_sin_error_interno(value):
    with pytest.raises(BusinessValidationError):
        _parse_money(value)


@pytest.mark.parametrize('identifier', [True, {}, [], 1.5, '1.5', -1, 10**80])
@pytest.mark.parametrize('campo', ['id_registro', 'id_mecanico'])
def test_autorizacion_rechaza_identificadores_malformados(api, identifier, campo):
    client, headers, _ = api
    response = client.post('/api/diagnosticos', headers=headers[2], json={
        'id_registro': 1, 'id_vehiculo': 1, 'id_mecanico': 2, campo: identifier,
    })
    assert response.status_code in (400, 422), response.text


def test_autorizacion_rechaza_json_truncado(api):
    client, headers, _ = api
    r = client.post('/api/diagnosticos', headers=headers[2], content='{"id_registro":')
    assert r.status_code in (400, 422), r.text


def quick_data(**changes):
    return dict(nombre_completo="María O'Connor", correo='atomicidad@gmail.com',
                cedula='PA123456', telefono='0991234567', placa='PBA-1234',
                marca='Toyota', modelo='Corolla', anio=2022, kilometraje=100, **changes)


def test_cuenta_rapida_invalida_no_deja_usuario_huerfano(api):
    client, headers, engine = api
    data = quick_data()
    data['placa'] = '!!'
    r = client.post('/api/quick-accounts/create', headers=headers[1], json=data)
    assert r.status_code in (400, 422), r.text
    with Session(engine) as db:
        assert db.query(Usuario).filter_by(correo=data['correo']).count() == 0


def test_cuenta_rapida_revertida_si_falla_creacion_vehiculo(api, monkeypatch):
    client, headers, engine = api
    def fail(*args, **kwargs):
        raise BusinessValidationError('Fallo controlado al crear el vehículo')
    monkeypatch.setattr(VehiculoService, 'crear', fail)
    r = client.post('/api/quick-accounts/create', headers=headers[1], json=quick_data())
    assert r.status_code == 400, r.text
    with Session(engine) as db:
        assert db.query(Usuario).filter_by(correo='atomicidad@gmail.com').count() == 0
        assert db.query(Vehiculo).filter_by(placa='PBA-1234').count() == 0


def test_cuenta_rapida_guarda_cliente_rol_y_vehiculo(api):
    client, headers, engine = api
    r = client.post('/api/quick-accounts/create', headers=headers[1], json=quick_data())
    assert r.status_code == 201, r.text
    with Session(engine) as db:
        user = db.query(Usuario).filter_by(correo='atomicidad@gmail.com').one()
        assert any(link.rol.nombre == 'CLIENTE' for link in user.roles)
        vehicle = db.query(Vehiculo).filter_by(placa='PBA-1234').one()
        assert vehicle.id_usuario == user.id_usuario
        assert user.cedula == 'PA123456'


@pytest.mark.parametrize('model,data', [
    (QuickAccountCreate, dict(quick_data(), kilometraje=True)),
    (VentaDirectaRequest, dict(id_producto=1, id_usuario=True)),
    (EscaneoEntradaRequest, dict(codigo_barras='ABC-001', motivo='Ingreso', stock_minimo=True)),
    (TrabajoSolicitadoCreate, dict(titulo='Cambio de aceite', horas_estimadas=True)),
])
def test_campos_numericos_secundarios_rechazan_booleanos(model, data):
    with pytest.raises(ValidationError):
        model(**data)


def test_caja_serializa_ingresos_simultaneos_sin_perder_saldo(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    import time
    from sqlalchemy import create_engine
    from app.core.database import Base
    from app.modules.finanzas.models import CierreCaja, MovimientoCaja
    from app.modules.finanzas.service import CajaService

    engine = create_engine(f"sqlite:///{tmp_path / 'caja.sqlite'}", connect_args={'check_same_thread': False})
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add(Usuario(id_usuario=1, nombre_usuario='ana', nombre_completo='Ana Torres', correo='ana@test.local', contrasena='unused'))
        db.commit()
        CajaService.abrir_caja(db, 0, None, 1)
    original_saldo = CajaService.saldo_actual
    def saldo_lento(db):
        value = original_saldo(db)
        time.sleep(0.04)  # Expone la carrera entre lectura del saldo y escritura.
        return value
    monkeypatch.setattr(CajaService, 'saldo_actual', staticmethod(saldo_lento))
    barrier = Barrier(2)
    def ingresar(monto):
        with Session(engine) as db:
            barrier.wait(timeout=5)
            return CajaService.registrar_movimiento(db, 'INGRESO', monto, 'Ingreso de prueba', None, None, 1)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(ingresar, [10, 20]))
        assert len(results) == 2
        with Session(engine) as db:
            assert original_saldo(db) == 30
            caja = db.query(CierreCaja).filter_by(estado='ABIERTA').one()
            assert caja.total_ingresos == 30
            assert caja.saldo_esperado == 30
            movs = db.query(MovimientoCaja).order_by(MovimientoCaja.id_movimiento).all()
            for anterior, siguiente in zip(movs, movs[1:]):
                assert anterior.saldo_resultante == siguiente.saldo_anterior
    finally:
        engine.dispose()


@pytest.mark.parametrize('changes', [
    {'litros': -1}, {'litros': True}, {'costo_total': -1}, {'costo_total': float('inf')},
    {'km_actual': True}, {'km_anterior': 101}, {'fecha': '2026-02-30'},
])
def test_combustible_rechaza_datos_invalidos(changes):
    from app.modules.combustible.schemas import CargaCombustibleCreate
    data = dict(id_vehiculo=1, litros=10, costo_total=25, km_actual=100, km_anterior=90)
    with pytest.raises(ValidationError):
        CargaCombustibleCreate(**dict(data, **changes))


@pytest.mark.parametrize('changes', [
    {'origen_lat': 91}, {'destino_lng': -181}, {'distancia_km': -1},
    {'duracion_minutos': True}, {'origen_lat': float('nan')}, {'nombre_ruta': '   '},
])
def test_rutas_rechazan_coordenadas_y_valores_invalidos(changes):
    from app.modules.rutas.router import RutaCreate
    with pytest.raises(ValidationError):
        RutaCreate(**dict(dict(id_usuario=1, nombre_ruta='Ruta de prueba'), **changes))


def test_combustible_fecha_invalida_no_se_sustituye_por_hoy(api):
    client, headers, _ = api
    r = client.post('/api/combustible', headers=headers[1], json={
        'id_vehiculo': 1, 'litros': 10, 'costo_total': 25,
        'km_actual': 100, 'fecha': 'no-es-fecha',
    })
    assert r.status_code in (400, 422), r.text
    r = client.put('/api/combustible/precios/desconocido', headers=headers[1], json={'precio': 2})
    assert r.status_code == 400, r.text


def test_campana_desde_cliente_respeta_asunto_roles_y_no_confirma_entrega(api, monkeypatch):
    from app.shared.email_service import email_service
    client, headers, _ = api
    calls = []
    monkeypatch.setattr(email_service, 'enviar_correo_oferta', lambda **kw: calls.append(kw) or False)
    r = client.post('/api/ofertas/enviar', headers=headers[1], json={
        'asunto': 'Oferta de taller', 'mensaje': 'Promoción vigente', 'roles': [3],
    })
    assert r.status_code == 200, r.text
    assert r.json()['enviados'] == 0
    assert r.json()['programados'] == 2
    assert {c['destinatario'] for c in calls} == {'u2@test.local', 'u3@test.local'}
    assert all(c['titulo'] == 'Oferta de taller' for c in calls)
    assert client.post('/api/ofertas/enviar-emails', headers=headers[1], json={
        'asunto': 'Oferta', 'mensaje': 'Mensaje', 'correos': ['correo-invalido'],
    }).status_code in (400, 422)
