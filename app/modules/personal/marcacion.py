"""Marcación propia con el horario asignado y el reloj del taller en Ecuador."""
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.core.exceptions import BusinessValidationError, ConflictError
from app.modules.personal.models import AsistenciaPersonal, HorarioTrabajo
from app.modules.personal.service import _asegurar_empleado_taller, _parse_hhmm_minutes
from app.modules.sistema.auditoria import registrar_auditoria

# Ecuador continental usa UTC-5; no depende de la zona del host o del teléfono.
ZONA_TALLER = timezone(timedelta(hours=-5), 'America/Guayaquil')


def ahora_taller():
    return datetime.now(ZONA_TALLER)


class MarcacionService:
    @staticmethod
    def _contexto(db: Session, id_usuario: int, ahora: datetime, *, bloquear=False):
        horario_query = db.query(HorarioTrabajo).filter_by(
            id_usuario=id_usuario, dia_semana=ahora.weekday(),
        )
        if bloquear:
            horario_query = horario_query.with_for_update(of=HorarioTrabajo)
        horario = horario_query.first()
        query = db.query(AsistenciaPersonal).filter_by(id_usuario=id_usuario, fecha=ahora.date())
        if bloquear:
            query = query.with_for_update(of=AsistenciaPersonal)
        registros = query.order_by(AsistenciaPersonal.id_asistencia.desc()).all()
        registro = registros[0] if registros else None
        estado = {
            'ahora': ahora.isoformat(), 'fecha': ahora.date().isoformat(),
            'zona_horaria': 'America/Guayaquil',
            'horario': horario.to_dict() if horario else None,
            'asistencia': registro.to_dict() if registro else None,
            'accion': None, 'permitido': False,
            'habilitada_desde': None, 'habilitada_hasta': None,
            'mensaje': '',
        }
        if len(registros) > 1:
            estado['mensaje'] = 'Ya existen registros para hoy. Solicita al administrador que revise tu asistencia.'
        elif registro and (registro.hora_salida or registro.estado not in ('PRESENTE', 'TARDANZA') or not registro.hora_entrada):
            estado['mensaje'] = 'Tu asistencia de hoy ya está registrada. Cualquier corrección debe hacerla el administrador.'
        elif not horario:
            estado['mensaje'] = 'No tienes un horario asignado para hoy. Solicita al administrador que lo configure.'
        elif not horario.es_laborable:
            estado['mensaje'] = 'Hoy es tu día de descanso; no puedes marcar asistencia.'
        else:
            inicio_min = _parse_hhmm_minutes(horario.hora_entrada, 'hora de entrada del horario')
            fin_min = _parse_hhmm_minutes(horario.hora_salida, 'hora de salida del horario')
            if fin_min <= inicio_min:
                raise BusinessValidationError('El horario asignado no es válido. Solicita su corrección al administrador.')
            medianoche = ahora.replace(hour=0, minute=0, second=0, microsecond=0)
            inicio = medianoche + timedelta(minutes=inicio_min)
            fin = medianoche + timedelta(minutes=fin_min)
            accion = 'SALIDA' if registro else 'ENTRADA'
            if registro:
                entrada_min = _parse_hhmm_minutes(registro.hora_entrada, 'hora de entrada registrada')
                # Evita salida instantánea y exige al menos un minuto de jornada.
                inicio = max(inicio, medianoche + timedelta(minutes=entrada_min + 1))
                # La hora HH:MM de salida incluye ese minuto completo.
                fin += timedelta(minutes=1)
            estado.update(
                accion=accion, habilitada_desde=inicio.isoformat(), habilitada_hasta=fin.isoformat(),
                permitido=inicio <= ahora < fin,
            )
            if ahora < inicio:
                estado['mensaje'] = f'Podrás registrar la {accion.lower()} desde las {inicio:%H:%M} (hora de Ecuador).'
            elif ahora >= fin:
                estado['mensaje'] = 'Estás fuera de tu horario de trabajo. Si necesitas una corrección, comunícate con el administrador.'
            else:
                estado['mensaje'] = f'Puedes registrar tu {accion.lower()} dentro del horario asignado.'
        return estado, horario, registro

    @staticmethod
    def estado(db: Session, id_usuario: int):
        usuario = _asegurar_empleado_taller(db, id_usuario)
        if usuario.activo is False:
            raise BusinessValidationError('La cuenta del empleado está desactivada')
        return MarcacionService._contexto(db, id_usuario, ahora_taller())[0]

    @staticmethod
    def marcar(db: Session, id_usuario: int, accion: str):
        # Serializa entradas con el registro manual y los cambios de horario.
        usuario = _asegurar_empleado_taller(db, id_usuario, bloquear=True)
        if usuario.activo is False:
            raise BusinessValidationError('La cuenta del empleado está desactivada')
        ahora = ahora_taller()
        estado, horario, registro = MarcacionService._contexto(db, id_usuario, ahora, bloquear=True)
        if not registro and estado['accion'] is None:
            raise BusinessValidationError(estado['mensaje'])
        if registro and accion == 'ENTRADA':
            raise ConflictError('Tu asistencia de hoy ya tiene un registro. No se puede volver a marcar la entrada.')
        if estado['accion'] != accion:
            raise ConflictError(estado['mensaje'] or 'La asistencia ya cambió. Actualiza antes de volver a marcar.')
        if not estado['permitido']:
            raise BusinessValidationError(estado['mensaje'])
        if accion == 'ENTRADA':
            registro = AsistenciaPersonal(
                id_usuario=id_usuario, fecha=ahora.date(), turno=horario.turno.strip().upper(),
                estado='TARDANZA' if ahora.strftime('%H:%M') > horario.hora_entrada else 'PRESENTE',
                hora_entrada=ahora.strftime('%H:%M'), hora_salida=None,
                minutos_descanso=0, horas_trabajadas=0, registrado_por=id_usuario,
                actualizado_en=ahora.replace(tzinfo=None),
            )
            db.add(registro)
        else:
            registro.hora_salida = ahora.strftime('%H:%M')
            duracion = _parse_hhmm_minutes(registro.hora_salida, 'hora de salida') - _parse_hhmm_minutes(registro.hora_entrada, 'hora de entrada')
            registro.minutos_descanso = min(max(0, horario.minutos_descanso), duracion)
            registro.horas_trabajadas = round((duracion - registro.minutos_descanso) / 60, 2)
            registro.actualizado_en = ahora.replace(tzinfo=None)
        db.flush()
        registrar_auditoria(
            db, id_usuario, f'PERSONAL_MARCACION_{accion}', 'AsistenciaPersonal', registro.id_asistencia,
            f'Marcación propia de {accion.lower()} a las {ahora:%H:%M} (America/Guayaquil)',
        )
        db.commit()
        return MarcacionService._contexto(db, id_usuario, ahora)[0]
