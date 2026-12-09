from app.core.access_scope import scoped_query
import logging
from datetime import datetime
from typing import List, Dict, Any, Optional
from sqlalchemy.orm import Session

from app.core.exceptions import EntityNotFoundError
from app.modules.mantenimiento.models import (
    ParametroMantenimiento,
    MantenimientoRealizado,
    AlertaEnviada,
    CitaMantenimiento,
)
from app.shared.email_service import email_service

logger = logging.getLogger("openauto.mantenimiento")

TIPOS_ACEITE = {"ACEITE", "CAMBIO_ACEITE", "ACEITE_MOTOR", "CAMBIO_DE_ACEITE"}
TIPO_ACEITE_CANONICO = "CAMBIO_ACEITE"
INTERVALO_ACEITE_DEFAULT_KM = 5000


def normalizar_tipo_mantenimiento(tipo: str) -> str:
    norm = (tipo or "").strip().upper().replace(" ", "_")
    if norm in TIPOS_ACEITE:
        return TIPO_ACEITE_CANONICO
    return norm or TIPO_ACEITE_CANONICO


def _fmt_km(valor: int) -> str:
    return f"{int(valor):,}".replace(",", ".")


class MantenimientoService:
    @staticmethod
    def listar_parametros(db: Session) -> List[ParametroMantenimiento]:
        return db.query(ParametroMantenimiento).order_by(ParametroMantenimiento.id_parametro.asc()).all()

    @staticmethod
    def actualizar_parametro(
        db: Session, id_parametro: int, intervalo_km: int, descripcion: str = None
    ) -> ParametroMantenimiento:
        param = (
            db.query(ParametroMantenimiento)
            .filter(ParametroMantenimiento.id_parametro == id_parametro)
            .first()
        )
        if not param:
            raise EntityNotFoundError("Parámetro de mantenimiento", id_parametro)
        param.intervalo_km = intervalo_km
        if descripcion is not None:
            param.descripcion = descripcion
        db.commit()
        db.refresh(param)
        return param

    @staticmethod
    def listar_por_vehiculo(db: Session, id_vehiculo: int) -> List[MantenimientoRealizado]:
        return (
            scoped_query(db, MantenimientoRealizado)
            .filter(MantenimientoRealizado.id_vehiculo == id_vehiculo)
            .order_by(MantenimientoRealizado.fecha.desc(), MantenimientoRealizado.id_mantenimiento.desc())
            .all()
        )

    @staticmethod
    def obtener_ultimo_cambio_aceite(db: Session, id_vehiculo: int) -> Optional[MantenimientoRealizado]:
        return (
            scoped_query(db, MantenimientoRealizado)
            .filter(
                MantenimientoRealizado.id_vehiculo == id_vehiculo,
                MantenimientoRealizado.tipo.in_(list(TIPOS_ACEITE)),
            )
            .order_by(MantenimientoRealizado.fecha.desc(), MantenimientoRealizado.id_mantenimiento.desc())
            .first()
        )

    @staticmethod
    def registrar_o_actualizar(
        db: Session,
        id_vehiculo: int,
        tipo: str,
        km_servicio: int,
        *,
        intervalo_km: Optional[int] = None,
        aceite_utilizado: Optional[str] = None,
        observaciones: Optional[str] = None,
        id_registro: Optional[int] = None,
        notificar_cliente: bool = True,
    ) -> MantenimientoRealizado:
        from app.modules.vehiculos.models import Vehiculo
        from app.modules.taller.models import NotificacionCliente

        vehiculo = scoped_query(db, Vehiculo).filter(Vehiculo.id_vehiculo == id_vehiculo).first()
        if not vehiculo:
            raise EntityNotFoundError("Vehículo", id_vehiculo)

        tipo_norm = normalizar_tipo_mantenimiento(tipo)
        es_aceite = tipo_norm == TIPO_ACEITE_CANONICO

        if es_aceite:
            existentes = (
                scoped_query(db, MantenimientoRealizado)
                .filter(
                    MantenimientoRealizado.id_vehiculo == id_vehiculo,
                    MantenimientoRealizado.tipo.in_(list(TIPOS_ACEITE)),
                )
                .order_by(MantenimientoRealizado.fecha.desc(), MantenimientoRealizado.id_mantenimiento.desc())
                .all()
            )
            existente = existentes[0] if existentes else None
            # Limpiar posibles duplicados legacy (ej. ACEITE + CAMBIO_ACEITE)
            for dup in existentes[1:]:
                db.delete(dup)
        else:
            existente = (
                scoped_query(db, MantenimientoRealizado)
                .filter(
                    MantenimientoRealizado.id_vehiculo == id_vehiculo,
                    MantenimientoRealizado.tipo == tipo_norm,
                )
                .first()
            )

        aceite_clean = aceite_utilizado.strip() if isinstance(aceite_utilizado, str) else None
        if aceite_clean == "":
            aceite_clean = None
        obs_clean = observaciones.strip() if isinstance(observaciones, str) else None
        if obs_clean == "":
            obs_clean = None

        intervalo_final = intervalo_km
        if es_aceite and not intervalo_final:
            intervalo_final = (
                (existente.intervalo_km if existente and existente.intervalo_km else None)
                or AlertaMantenimientoService.obtener_intervalo_aceite_default(db, vehiculo.cilindraje or 1600)
            )

        if existente:
            existente.tipo = tipo_norm
            existente.km_servicio = km_servicio
            if intervalo_final is not None:
                existente.intervalo_km = intervalo_final
            if aceite_utilizado is not None:
                existente.aceite_utilizado = aceite_clean
            if observaciones is not None:
                existente.observaciones = obs_clean
            if id_registro is not None:
                existente.id_registro = id_registro
            existente.fecha = datetime.now()
            registro_guardado = existente
        else:
            registro_guardado = MantenimientoRealizado(
                id_vehiculo=id_vehiculo,
                tipo=tipo_norm,
                km_servicio=km_servicio,
                intervalo_km=intervalo_final,
                aceite_utilizado=aceite_clean,
                observaciones=obs_clean,
                id_registro=id_registro,
                fecha=datetime.now(),
            )
            db.add(registro_guardado)

        # Si el cambio se registra con un kilometraje superior al del vehículo, actualizar el odómetro
        if km_servicio > (vehiculo.kilometraje or 0):
            vehiculo.kilometraje = km_servicio

        # Al registrar un nuevo cambio de aceite, limpiar alertas previas del nuevo ciclo y avisar al cliente
        if es_aceite:
            (
                db.query(AlertaEnviada)
                .filter(
                    AlertaEnviada.id_vehiculo == id_vehiculo,
                    AlertaEnviada.tipo_mantenimiento.in_(
                        [TIPO_ACEITE_CANONICO, "ACEITE", "CAMBIO_ACEITE_PROXIMO", "CAMBIO_ACEITE_VENCIDO"]
                    ),
                )
                .delete(synchronize_session=False)
            )

            if notificar_cliente and vehiculo.id_usuario:
                proximo_km = km_servicio + (intervalo_final or INTERVALO_ACEITE_DEFAULT_KM)
                detalle_aceite = f" con {registro_guardado.aceite_utilizado}" if registro_guardado.aceite_utilizado else ""
                notif = NotificacionCliente(
                    id_usuario=vehiculo.id_usuario,
                    id_registro=id_registro,
                    titulo=f"Cambio de aceite registrado — {vehiculo.placa}",
                    mensaje=(
                        f"Tu {vehiculo.marca} {vehiculo.modelo} ({vehiculo.placa}) registró cambio de aceite"
                        f"{detalle_aceite} a los {_fmt_km(km_servicio)} km. "
                        f"Tu próximo cambio será a los {_fmt_km(proximo_km)} km "
                        f"(cada {_fmt_km(intervalo_final or INTERVALO_ACEITE_DEFAULT_KM)} km)."
                    ),
                    leida=False,
                    fecha=datetime.now(),
                )
                db.add(notif)

        db.commit()
        db.refresh(registro_guardado)
        return registro_guardado

    @staticmethod
    def eliminar_por_vehiculo_y_tipo(db: Session, id_vehiculo: int, tipo: str) -> None:
        tipo_norm = normalizar_tipo_mantenimiento(tipo)
        tipos_borrar = list(TIPOS_ACEITE) if tipo_norm == TIPO_ACEITE_CANONICO else [tipo_norm]
        regs = (
            scoped_query(db, MantenimientoRealizado)
            .filter(
                MantenimientoRealizado.id_vehiculo == id_vehiculo,
                MantenimientoRealizado.tipo.in_(tipos_borrar),
            )
            .all()
        )
        for r in regs:
            db.delete(r)
        if tipo_norm == TIPO_ACEITE_CANONICO:
            (
                db.query(AlertaEnviada)
                .filter(
                    AlertaEnviada.id_vehiculo == id_vehiculo,
                    AlertaEnviada.tipo_mantenimiento.in_(
                        [TIPO_ACEITE_CANONICO, "ACEITE", "CAMBIO_ACEITE_PROXIMO", "CAMBIO_ACEITE_VENCIDO"]
                    ),
                )
                .delete(synchronize_session=False)
            )
        db.commit()


class AlertaMantenimientoService:
    @staticmethod
    def obtener_parametros_para_cc(db: Session, cc: int) -> List[ParametroMantenimiento]:
        cc_val = cc if cc and cc > 0 else 1600
        params = (
            db.query(ParametroMantenimiento)
            .filter(
                ParametroMantenimiento.cc_min <= cc_val,
                ParametroMantenimiento.cc_max >= cc_val,
            )
            .all()
        )
        if not params:
            params = (
                db.query(ParametroMantenimiento)
                .filter(
                    ParametroMantenimiento.cc_min <= 1600,
                    ParametroMantenimiento.cc_max >= 1600,
                )
                .all()
            )
        return params

    @staticmethod
    def obtener_intervalo_aceite_default(db: Session, cc: int) -> int:
        params = AlertaMantenimientoService.obtener_parametros_para_cc(db, cc)
        param_aceite = next(
            (p for p in params if normalizar_tipo_mantenimiento(p.tipo_mantenimiento) == TIPO_ACEITE_CANONICO),
            None,
        )
        if param_aceite and param_aceite.intervalo_km and param_aceite.intervalo_km > 0:
            return int(param_aceite.intervalo_km)
        return INTERVALO_ACEITE_DEFAULT_KM

    @staticmethod
    def inicializar_mantenimientos_vehiculo(
        db: Session, id_vehiculo: int, cc: int, km_actual: int, *, confirmar: bool = True
    ) -> None:
        """Inicializa únicamente el control de cambio de aceite con el kilometraje actual del vehículo."""
        existe = (
            scoped_query(db, MantenimientoRealizado)
            .filter(
                MantenimientoRealizado.id_vehiculo == id_vehiculo,
                MantenimientoRealizado.tipo.in_(list(TIPOS_ACEITE)),
            )
            .first()
        )
        if not existe:
            intervalo = AlertaMantenimientoService.obtener_intervalo_aceite_default(db, cc)
            db.add(
                MantenimientoRealizado(
                    id_vehiculo=id_vehiculo,
                    tipo=TIPO_ACEITE_CANONICO,
                    km_servicio=km_actual or 0,
                    intervalo_km=intervalo,
                    fecha=datetime.now(),
                )
            )
        if confirmar:
            db.commit()
        else:
            db.flush()

    @staticmethod
    def calcular_estado_aceite(db: Session, vehiculo: Any) -> Dict[str, Any]:
        """
        Calcula el estado real del cambio de aceite del vehículo a partir del último cambio
        registrado por el taller y el intervalo en km definido por el mecánico.
        """
        km_actual = int(vehiculo.kilometraje or 0)
        cc = int(vehiculo.cilindraje or 1600)
        intervalo_default = AlertaMantenimientoService.obtener_intervalo_aceite_default(db, cc)
        reg = MantenimientoService.obtener_ultimo_cambio_aceite(db, vehiculo.id_vehiculo)

        if not reg:
            return {
                "tipo": TIPO_ACEITE_CANONICO,
                "descripcion": "Aceite de motor",
                "registrado": False,
                "intervaloKm": intervalo_default,
                "kmActual": km_actual,
                "ultimoCambioKm": None,
                "fechaUltimoCambio": None,
                "aceiteUtilizado": None,
                "observaciones": None,
                "proximoCambioKm": km_actual + intervalo_default,
                "kmRecorridos": 0,
                "kmRestante": intervalo_default,
                "kmExcedido": 0,
                "porcentajeDesgaste": 0,
                "estado": "SIN_REGISTRO",
                "semaforo": "VERDE",
                "mensajeSemaforo": "Aún no se ha registrado un cambio de aceite para este vehículo.",
                "requiereAviso": False,
            }

        intervalo = int(reg.intervalo_km) if reg.intervalo_km and reg.intervalo_km > 0 else intervalo_default
        ultimo_cambio = int(reg.km_servicio or 0)
        proximo_cambio = ultimo_cambio + intervalo
        km_recorridos = max(0, km_actual - ultimo_cambio)
        km_restante = max(0, proximo_cambio - km_actual)
        km_excedido = max(0, km_actual - proximo_cambio)
        porcentaje = min(100, int(round((km_recorridos * 100.0) / intervalo))) if intervalo > 0 else 0

        detalle_aceite = f" ({reg.aceite_utilizado})" if reg.aceite_utilizado else ""

        if km_actual >= proximo_cambio:
            estado_str = "VENCIDO"
            semaforo = "ROJO"
            porcentaje = 100
            if km_excedido > 0:
                mensaje_semaforo = (
                    f"Cambio de aceite vencido por {_fmt_km(km_excedido)} km. "
                    f"Debía cambiarse a los {_fmt_km(proximo_cambio)} km{detalle_aceite}."
                )
            else:
                mensaje_semaforo = (
                    f"Llegó el kilometraje de cambio de aceite ({_fmt_km(proximo_cambio)} km){detalle_aceite}."
                )
        elif porcentaje >= 70 or km_restante <= 500:
            estado_str = "PROXIMO"
            semaforo = "ROJO" if porcentaje >= 90 else "AMARILLO"
            mensaje_semaforo = (
                f"Próximo cambio de aceite en {_fmt_km(km_restante)} km "
                f"(a los {_fmt_km(proximo_cambio)} km){detalle_aceite}."
            )
        else:
            estado_str = "OK"
            semaforo = "VERDE"
            mensaje_semaforo = (
                f"Aceite al día. Faltan {_fmt_km(km_restante)} km para el próximo cambio "
                f"(a los {_fmt_km(proximo_cambio)} km){detalle_aceite}."
            )

        return {
            "tipo": TIPO_ACEITE_CANONICO,
            "descripcion": "Aceite de motor",
            "registrado": True,
            "intervaloKm": intervalo,
            "kmActual": km_actual,
            "ultimoCambioKm": ultimo_cambio,
            "fechaUltimoCambio": reg.fecha.isoformat() if reg.fecha else None,
            "aceiteUtilizado": reg.aceite_utilizado,
            "observaciones": reg.observaciones,
            "proximoCambioKm": proximo_cambio,
            "kmRecorridos": km_recorridos,
            "kmRestante": km_restante,
            "kmExcedido": km_excedido,
            "porcentajeDesgaste": porcentaje,
            "estado": estado_str,
            "semaforo": semaforo,
            "mensajeSemaforo": mensaje_semaforo,
            "requiereAviso": estado_str in ("PROXIMO", "VENCIDO"),
        }

    @staticmethod
    def calcular_estado(db: Session, vehiculo: Any) -> List[Dict[str, Any]]:
        """Devuelve el estado de mantenimiento enfocado únicamente en Aceite de motor."""
        return [AlertaMantenimientoService.calcular_estado_aceite(db, vehiculo)]

    @staticmethod
    def listar_alertas_aceite(db: Session) -> List[Dict[str, Any]]:
        """Lista el estado de cambio de aceite de todos los vehículos visibles para el usuario."""
        from app.modules.vehiculos.models import Vehiculo
        from app.modules.usuarios.models import Usuario

        vehiculos = scoped_query(db, Vehiculo).order_by(Vehiculo.id_vehiculo.desc()).all()
        user_ids = {v.id_usuario for v in vehiculos if v.id_usuario}
        usuarios_map: Dict[int, Usuario] = {}
        if user_ids:
            for u in db.query(Usuario).filter(Usuario.id_usuario.in_(list(user_ids))).all():
                usuarios_map[u.id_usuario] = u

        orden = {"VENCIDO": 0, "PROXIMO": 1, "OK": 2, "SIN_REGISTRO": 3}
        resultados: List[Dict[str, Any]] = []
        for v in vehiculos:
            st = AlertaMantenimientoService.calcular_estado_aceite(db, v)
            dueno = usuarios_map.get(v.id_usuario) if v.id_usuario else None
            resultados.append(
                {
                    **st,
                    "idVehiculo": v.id_vehiculo,
                    "id_vehiculo": v.id_vehiculo,
                    "placa": v.placa,
                    "marca": v.marca,
                    "modelo": v.modelo,
                    "anio": v.anio,
                    "tipo_vehiculo": v.tipo_vehiculo,
                    "cilindraje": v.cilindraje,
                    "kilometraje": v.kilometraje or 0,
                    "id_usuario": v.id_usuario,
                    "propietario": dueno.nombre_completo if dueno else "Sin propietario",
                    "telefono_propietario": dueno.telefono if dueno else None,
                }
            )

        resultados.sort(key=lambda x: (orden.get(x["estado"], 9), -int(x["porcentajeDesgaste"] or 0)))
        return resultados

    @staticmethod
    def verificar_y_enviar_alertas(db: Session, vehiculo: Any) -> List[Dict[str, Any]]:
        """
        Evalúa el estado del aceite de motor y, si está próximo o vencido,
        registra una notificación persistente al cliente y envía correo sin duplicar por ciclo.
        """
        estados = AlertaMantenimientoService.calcular_estado(db, vehiculo)
        if not vehiculo.id_usuario:
            return estados

        from app.modules.usuarios.models import Usuario
        from app.modules.taller.models import NotificacionCliente

        dueno = scoped_query(db, Usuario).filter(Usuario.id_usuario == vehiculo.id_usuario).first()
        if not dueno:
            return estados

        alertas_activas = [e for e in estados if e.get("registrado") and e.get("requiereAviso")]
        if not alertas_activas:
            return estados

        item = alertas_activas[0]
        ciclo_km = int(item["proximoCambioKm"])
        clave_alerta = "CAMBIO_ACEITE_VENCIDO" if item["estado"] == "VENCIDO" else "CAMBIO_ACEITE_PROXIMO"

        ya_enviada = (
            db.query(AlertaEnviada)
            .filter(
                AlertaEnviada.id_vehiculo == vehiculo.id_vehiculo,
                AlertaEnviada.tipo_mantenimiento == clave_alerta,
                AlertaEnviada.km_enviado == ciclo_km,
            )
            .first()
        )
        if ya_enviada:
            return estados

        aceite_txt = f" ({item['aceiteUtilizado']})" if item.get("aceiteUtilizado") else ""
        if item["estado"] == "VENCIDO":
            titulo = f"Cambio de aceite vencido — {vehiculo.placa}"
            if item["kmExcedido"] > 0:
                mensaje = (
                    f"Tu {vehiculo.marca} {vehiculo.modelo} ({vehiculo.placa}) tiene {_fmt_km(item['kmActual'])} km "
                    f"y superó por {_fmt_km(item['kmExcedido'])} km el cambio programado a los {_fmt_km(ciclo_km)} km "
                    f"(cada {_fmt_km(item['intervaloKm'])} km{aceite_txt}). Agenda tu cita de cambio de aceite."
                )
            else:
                mensaje = (
                    f"Tu {vehiculo.marca} {vehiculo.modelo} ({vehiculo.placa}) llegó a {_fmt_km(item['kmActual'])} km "
                    f"y le toca cambio de aceite (cada {_fmt_km(item['intervaloKm'])} km{aceite_txt}). Agenda tu cita."
                )
        else:
            titulo = f"Próximo cambio de aceite — {vehiculo.placa}"
            mensaje = (
                f"A tu {vehiculo.marca} {vehiculo.modelo} ({vehiculo.placa}) le faltan {_fmt_km(item['kmRestante'])} km "
                f"para su cambio de aceite (toca a los {_fmt_km(ciclo_km)} km, cada {_fmt_km(item['intervaloKm'])} km{aceite_txt})."
            )

        db.add(
            NotificacionCliente(
                id_usuario=dueno.id_usuario,
                id_registro=None,
                titulo=titulo,
                mensaje=mensaje,
                leida=False,
                fecha=datetime.now(),
            )
        )
        db.add(
            AlertaEnviada(
                id_vehiculo=vehiculo.id_vehiculo,
                tipo_mantenimiento=clave_alerta,
                km_enviado=ciclo_km,
                fecha_envio=datetime.now(),
            )
        )
        db.commit()

        if dueno.correo:
            try:
                vehiculo_desc = f"{vehiculo.marca} {vehiculo.modelo}"
                email_service.enviar_resumen_mantenimiento(
                    destinatario=dueno.correo,
                    nombre_cliente=dueno.nombre_completo,
                    vehiculo_desc=vehiculo_desc,
                    placa=vehiculo.placa,
                    km_actual=vehiculo.kilometraje or 0,
                    alertas=alertas_activas,
                )
            except Exception as exc:
                logger.warning(f"Error enviando correo de alerta de aceite para vehiculo {vehiculo.placa}: {exc}")

        return estados


class CitaMantenimientoService:
    """
    Gestión de citas preventivas agendadas por los avisos de desgaste (Proceso 16).
    """

    @staticmethod
    def agendar_cita(db: Session, payload: Any) -> Dict[str, Any]:
        from app.modules.vehiculos.models import Vehiculo

        vehiculo = scoped_query(db, Vehiculo).filter(Vehiculo.id_vehiculo == payload.id_vehiculo).first()
        if not vehiculo:
            raise EntityNotFoundError("Vehículo", payload.id_vehiculo)

        id_cli = payload.id_usuario or vehiculo.id_usuario

        try:
            fecha_dt = datetime.fromisoformat(payload.fecha_agendada.replace("Z", "+00:00"))
        except Exception:
            fecha_dt = datetime.now()

        cita = CitaMantenimiento(
            id_vehiculo=payload.id_vehiculo,
            id_usuario=id_cli,
            fecha_agendada=fecha_dt,
            piezas_a_revisar=payload.piezas_a_revisar or "Cambio de aceite de motor",
            estado="AGENDADA",
            observaciones=payload.observaciones,
            fecha_registro=datetime.now(),
        )
        db.add(cita)
        db.commit()
        db.refresh(cita)

        return {
            "exito": True,
            "mensaje": f"Cita de mantenimiento preventivo agendada exitosamente para el vehículo placa {vehiculo.placa}.",
            "cita": cita.to_dict(),
        }

    @staticmethod
    def listar_citas(
        db: Session, id_vehiculo: Optional[int] = None, id_usuario: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        query = scoped_query(db, CitaMantenimiento)
        if id_vehiculo:
            query = query.filter(CitaMantenimiento.id_vehiculo == id_vehiculo)
        if id_usuario:
            query = query.filter(CitaMantenimiento.id_usuario == id_usuario)

        citas = query.order_by(CitaMantenimiento.fecha_agendada.asc()).all()
        return [c.to_dict() for c in citas]
