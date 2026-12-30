"""Marcación propia, límites del horario y permisos sin usar una base real."""
import asyncio
import inspect
import json
from datetime import datetime

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.orm import Session
from starlette.requests import Request

from tests.test_permisos import api  # noqa: F401
from app.core import access_policy
from app.core.authorization import CurrentUser
from app.core.exceptions import BusinessValidationError, ConflictError
from app.modules.personal import marcacion
from app.modules.personal.marcacion import MarcacionService, ZONA_TALLER
from app.modules.personal.models import AsistenciaPersonal, HorarioTrabajo
from app.modules.personal.router import obtener_mi_asistencia, marcar_mi_asistencia
from app.modules.personal.schemas import MarcacionAsistenciaCreate, AsistenciaUpdate
from app.modules.personal.service import PersonalService
from app.modules.usuarios.models import Usuario


def reloj(monkeypatch, hora='08:00', fecha='2026-12-28'):
    ahora = datetime.fromisoformat(f'{fecha}T{hora}').replace(tzinfo=ZONA_TALLER)
    monkeypatch.setattr(marcacion, 'ahora_taller', lambda: ahora)
    return ahora


def horario(db, *, laborable=True, entrada='08:00', salida='17:00', descanso=60):
    db.add(HorarioTrabajo(id_usuario=2, dia_semana=0, es_laborable=laborable,
                         hora_entrada=entrada, hora_salida=salida, minutos_descanso=descanso, turno='DIURNO'))
    db.commit()


@pytest.mark.parametrize('hora,permitido', [
    ('07:59:59', False), ('08:00:00', True), ('08:00:59', True),
    ('16:59:59', True), ('17:00:00', False), ('17:01:00', False),
])
def test_entrada_solo_dentro_del_horario(api, monkeypatch, hora, permitido):
    _, _, engine = api
    reloj(monkeypatch, hora)
    with Session(engine) as db:
        horario(db)
        assert MarcacionService.estado(db, 2)['permitido'] is permitido
        if permitido:
            result = MarcacionService.marcar(db, 2, 'ENTRADA')
            assert result['asistencia']['hora_entrada'] == hora[:5]
            assert result['asistencia']['hora_salida'] is None
            assert result['asistencia']['horas_trabajadas'] == 0
        else:
            with pytest.raises(BusinessValidationError):
                MarcacionService.marcar(db, 2, 'ENTRADA')
            assert db.query(AsistenciaPersonal).count() == 0


@pytest.mark.parametrize('caso', ['sin_horario', 'descanso', 'otro_dia', 'inactivo'])
def test_no_marca_sin_jornada_laboral_o_con_cuenta_inactiva(api, monkeypatch, caso):
    _, _, engine = api
    reloj(monkeypatch, fecha='2026-12-29' if caso == 'otro_dia' else '2026-12-28')
    with Session(engine) as db:
        if caso != 'sin_horario':
            horario(db, laborable=caso != 'descanso')
        if caso == 'inactivo':
            db.get(Usuario, 2).activo = False
            db.commit()
        with pytest.raises((BusinessValidationError, ConflictError)):
            MarcacionService.marcar(db, 2, 'ENTRADA')
        assert db.query(AsistenciaPersonal).count() == 0


@pytest.mark.parametrize('hora,estado', [('08:00:59', 'PRESENTE'), ('08:01', 'TARDANZA')])
def test_estado_fecha_y_empleado_provienen_del_servidor(api, monkeypatch, hora, estado):
    _, _, engine = api
    reloj(monkeypatch, hora)
    with Session(engine) as db:
        horario(db)
        result = MarcacionService.marcar(db, 2, 'ENTRADA')
        a = result['asistencia']
        assert a['id_usuario'] == a['registrado_por'] == 2
        assert a['fecha'] == '2026-12-28'
        assert a['estado'] == estado
        assert a['turno'] == 'DIURNO'
        assert result['ahora'].endswith('-05:00')
        assert result['zona_horaria'] == 'America/Guayaquil'


@pytest.mark.parametrize('salida,permitido', [('16:59:59', True), ('17:00:59', True), ('17:01:00', False)])
def test_salida_limite_y_calculo_sin_horas_futuras(api, monkeypatch, salida, permitido):
    _, _, engine = api
    with Session(engine) as db:
        horario(db)
        reloj(monkeypatch)
        MarcacionService.marcar(db, 2, 'ENTRADA')
        reloj(monkeypatch, salida)
        assert MarcacionService.estado(db, 2)['permitido'] is permitido
        if permitido:
            result = MarcacionService.marcar(db, 2, 'SALIDA')
            assert result['accion'] is None
            assert result['asistencia']['hora_salida'] == salida[:5]
            assert result['asistencia']['minutos_descanso'] == 60
            expected = round(((16 * 60 + 59 if salida.startswith('16:') else 17 * 60) - 8 * 60 - 60) / 60, 2)
            assert result['asistencia']['horas_trabajadas'] == expected
        else:
            with pytest.raises(BusinessValidationError):
                MarcacionService.marcar(db, 2, 'SALIDA')
            assert db.query(AsistenciaPersonal).one().hora_salida is None


def test_doble_clic_y_reintento_no_crean_duplicados_ni_registran_salida(api, monkeypatch):
    _, _, engine = api
    with Session(engine) as db:
        horario(db)
        reloj(monkeypatch)
        MarcacionService.marcar(db, 2, 'ENTRADA')
        with pytest.raises(ConflictError):
            MarcacionService.marcar(db, 2, 'ENTRADA')
        with pytest.raises(BusinessValidationError):
            MarcacionService.marcar(db, 2, 'SALIDA')
        assert db.query(AsistenciaPersonal).count() == 1
        assert db.query(AsistenciaPersonal).one().hora_salida is None
        reloj(monkeypatch, '17:00')
        MarcacionService.marcar(db, 2, 'SALIDA')
        with pytest.raises(ConflictError):
            MarcacionService.marcar(db, 2, 'SALIDA')
        with pytest.raises(ConflictError):
            MarcacionService.marcar(db, 2, 'ENTRADA')
        resumen = PersonalService.listar_asistencia(db, id_usuario=2)['resumen']
        assert resumen['total_registros'] == 1
        assert resumen['total_horas_trabajadas'] == 8
        assert PersonalService.listar_asistencia(db, id_usuario=3)['items'] == []


def test_salida_temprana_no_produce_horas_negativas(api, monkeypatch):
    _, _, engine = api
    with Session(engine) as db:
        horario(db)
        reloj(monkeypatch)
        MarcacionService.marcar(db, 2, 'ENTRADA')
        reloj(monkeypatch, '08:30')
        a = MarcacionService.marcar(db, 2, 'SALIDA')['asistencia']
        assert a['horas_trabajadas'] == 0
        assert a['minutos_descanso'] == 30


@pytest.mark.parametrize('estado', ['PRESENTE', 'FALTA', 'PERMISO', 'DESCANSO'])
def test_respeta_asistencia_ya_registrada_por_administrador(api, monkeypatch, estado):
    _, _, engine = api
    reloj(monkeypatch)
    with Session(engine) as db:
        horario(db)
        db.add(AsistenciaPersonal(id_usuario=2, fecha=datetime(2026, 12, 28).date(), turno='UNICO',
                                 estado=estado, hora_entrada='08:00' if estado == 'PRESENTE' else None,
                                 hora_salida='17:00' if estado == 'PRESENTE' else None,
                                 registrado_por=1))
        db.commit()
        assert MarcacionService.estado(db, 2)['accion'] is None
        with pytest.raises(ConflictError):
            MarcacionService.marcar(db, 2, 'ENTRADA')
        assert db.query(AsistenciaPersonal).count() == 1


def test_correccion_administrativa_limpia_horas_y_no_permite_volver_a_marcar(api, monkeypatch):
    _, _, engine = api
    reloj(monkeypatch)
    with Session(engine) as db:
        horario(db)
        a = MarcacionService.marcar(db, 2, 'ENTRADA')['asistencia']
        PersonalService.actualizar_asistencia(db, a['id_asistencia'], AsistenciaUpdate(estado='PERMISO'), 1)
        corregida = db.get(AsistenciaPersonal, a['id_asistencia'])
        assert corregida.hora_entrada is None and corregida.hora_salida is None
        assert corregida.horas_trabajadas == corregida.minutos_descanso == 0
        assert MarcacionService.estado(db, 2)['accion'] is None


@pytest.mark.parametrize('extra', [{'id_usuario': 3}, {'fecha': '2020-01-01'}, {'hora_entrada': '08:00'}, {'horas_trabajadas': 24}])
def test_payload_no_acepta_otro_empleado_horario_o_fecha(extra):
    with pytest.raises(ValidationError):
        MarcacionAsistenciaCreate.model_validate({'accion': 'ENTRADA', **extra})


@pytest.mark.parametrize('endpoint', [obtener_mi_asistencia, marcar_mi_asistencia])
@pytest.mark.parametrize('rol', ['MECANICO', 'CLIENTE', 'ADMIN'])
def test_las_rutas_exigen_rol_mecanico(endpoint, rol):
    dependencia = inspect.signature(endpoint).parameters['actor'].default.dependency
    actor = CurrentUser(2, frozenset({rol}))
    if rol == 'MECANICO':
        assert dependencia(actor) == actor
    else:
        with pytest.raises(HTTPException) as exc:
            dependencia(actor)
        assert exc.value.status_code == 403


@pytest.mark.parametrize('endpoint', [obtener_mi_asistencia, marcar_mi_asistencia])
@pytest.mark.parametrize('rol', ['MECANICO', 'CLIENTE'])
def test_politica_global_permita_marcacion_solo_al_mecanico(api, monkeypatch, endpoint, rol):
    _, _, engine = api
    actor = CurrentUser(2 if rol == 'MECANICO' else 4, frozenset({rol}))
    monkeypatch.setattr(access_policy, 'current_user', lambda *_: actor)
    async def recibir():
        return {'type': 'http.request', 'body': json.dumps({'accion': 'ENTRADA'}).encode()}
    request = Request({'type': 'http', 'method': 'POST', 'path': '/api/personal/mi-asistencia',
                       'headers': [(b'content-type', b'application/json')], 'endpoint': endpoint, 'path_params': {}}, recibir)
    with Session(engine) as db:
        if rol == 'MECANICO':
            asyncio.run(access_policy.authorize_request(request, db))
        else:
            with pytest.raises(HTTPException) as exc:
                asyncio.run(access_policy.authorize_request(request, db))
            assert exc.value.status_code == 403


@pytest.mark.parametrize('cerrada', [False, True])
def test_administrador_no_duplica_marcacion_propia_con_otro_turno(api, monkeypatch, cerrada):
    from app.modules.personal.schemas import AsistenciaCreate
    _, _, engine = api
    reloj(monkeypatch)
    with Session(engine) as db:
        horario(db)
        MarcacionService.marcar(db, 2, 'ENTRADA')
        if cerrada:
            reloj(monkeypatch, '17:00')
            MarcacionService.marcar(db, 2, 'SALIDA')
        with pytest.raises(ConflictError):
            PersonalService.registrar_asistencia(db, AsistenciaCreate(
                id_usuario=2, fecha='2026-12-28', turno='UNICO', estado='PRESENTE',
                hora_entrada='08:00', hora_salida='17:00', minutos_descanso=60,
            ), 1)
        assert db.query(AsistenciaPersonal).count() == 1


def test_rutas_usan_la_identidad_autenticada_y_estado_sin_cache(api, monkeypatch):
    from fastapi import Response
    _, _, engine = api
    reloj(monkeypatch)
    actor = CurrentUser(2, frozenset({'MECANICO'}))
    with Session(engine) as db:
        horario(db)
        resultado = marcar_mi_asistencia(MarcacionAsistenciaCreate(accion='ENTRADA'), db=db, actor=actor)
        assert resultado['asistencia']['id_usuario'] == 2
        respuesta = Response()
        estado = obtener_mi_asistencia(response=respuesta, db=db, actor=actor)
        assert estado['asistencia']['registrado_por'] == 2
        assert respuesta.headers['Cache-Control'] == 'no-store'
        assert db.query(AsistenciaPersonal).filter_by(id_usuario=3).count() == 0


def test_revalida_el_horario_al_marcar_aunque_el_boton_estuviera_habilitado(api, monkeypatch):
    _, _, engine = api
    reloj(monkeypatch)
    with Session(engine) as db:
        horario(db)
        assert MarcacionService.estado(db, 2)['permitido'] is True
        db.query(HorarioTrabajo).filter_by(id_usuario=2).one().es_laborable = False
        db.commit()
        with pytest.raises(BusinessValidationError):
            MarcacionService.marcar(db, 2, 'ENTRADA')
        assert db.query(AsistenciaPersonal).count() == 0
