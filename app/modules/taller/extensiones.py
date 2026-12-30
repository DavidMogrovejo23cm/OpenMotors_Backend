"""Extensiones funcionales del módulo Taller (HU-15, HU-16, HU-17, HU-22, HU-58, HU-61, HU-63)."""
import secrets
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional
from sqlalchemy.orm import Session

from app.core.access_scope import scoped_query
from app.core.exceptions import BusinessValidationError, ConflictError, EntityNotFoundError
from app.modules.inventario.models import MovimientoKardex, Producto
from app.modules.sistema.auditoria import registrar_auditoria
from app.modules.taller.estados import EstadoOrden
from app.modules.taller.models import (
    BitacoraReparacion,
    ControlCalidad,
    DiagnosticoVehiculo,
    EnlaceSeguimiento,
    EntregaVehiculo,
    NotificacionCliente,
    OrdenMecanico,
    Presupuesto,
    RecepcionVehiculo,
    RecomendacionOrden,
    Registro,
    TrabajoSolicitado,
)
from app.modules.usuarios.models import Usuario
from app.modules.vehiculos.models import Vehiculo
from app.shared.storage_service import storage_service

ESTADO_ETIQUETAS = {
    0: "Pendiente",
    1: "En proceso",
    2: "Finalizada",
    3: "Entregada",
}


def notificar_cambio_estado_cliente(
    db: Session,
    reg: Registro,
    estado_anterior: Optional[int],
    estado_nuevo: int,
    titulo: Optional[str] = None,
    mensaje: Optional[str] = None,
) -> Optional[NotificacionCliente]:
    """HU-63: Persiste una notificación para el propietario del vehículo SOLO ante cambio real de estado."""
    if estado_anterior == estado_nuevo:
        return None
    veh = reg.vehiculo or db.query(Vehiculo).filter(Vehiculo.id_vehiculo == reg.id_vehiculo).first()
    if not veh or not veh.id_usuario:
        return None
    etq_prev = ESTADO_ETIQUETAS.get(estado_anterior, str(estado_anterior)) if estado_anterior is not None else "Inicial"
    etq_new = ESTADO_ETIQUETAS.get(estado_nuevo, str(estado_nuevo))
    notif = NotificacionCliente(
        id_usuario=veh.id_usuario,
        id_registro=reg.id_registro,
        estado_anterior=estado_anterior,
        estado_nuevo=estado_nuevo,
        titulo=titulo or f"Orden #{reg.id_registro} ({veh.placa}): {etq_new}",
        mensaje=mensaje or f"Tu vehículo {veh.marca} {veh.modelo} ({veh.placa}) cambió de '{etq_prev}' a '{etq_new}'.",
        leida=False,
        fecha=datetime.now(),
    )
    db.add(notif)
    return notif


def notificar_mecanicos_orden(
    db: Session,
    reg: Registro,
    *,
    id_mecanico_especifico: Optional[int] = None,
    motivo: str = "nueva_orden",
) -> List[NotificacionCliente]:
    """Notifica al mecánico asignado (si hay uno específico) o a todos los mecánicos activos (si no hay asignado)."""
    from app.modules.roles.models import Rol, UsuarioRol

    veh = reg.vehiculo or db.query(Vehiculo).filter(Vehiculo.id_vehiculo == reg.id_vehiculo).first()
    placa = veh.placa if veh else f"Orden #{reg.id_registro}"
    veh_desc = f"{veh.marca} {veh.modelo} ({placa})".strip() if veh else f"Orden #{reg.id_registro}"
    tipo_txt = (reg.tipo.nombre if getattr(reg, "tipo", None) else None) or (reg.descripcion or "Servicio de taller")

    destinatarios: List[int] = []
    if id_mecanico_especifico is not None:
        destinatarios = [int(id_mecanico_especifico)]
        if motivo == "asignacion":
            titulo = f"Orden #{reg.id_registro} asignada ({placa})"
            mensaje = f"Se te asignó el vehículo {veh_desc} — {tipo_txt}."
        else:
            titulo = f"Nueva orden asignada #{reg.id_registro} ({placa})"
            mensaje = f"Tienes una nueva orden asignada: {veh_desc} — {tipo_txt}."
    else:
        rows = (
            db.query(Usuario.id_usuario)
            .join(UsuarioRol, UsuarioRol.id_usuario == Usuario.id_usuario)
            .join(Rol, Rol.id_rol == UsuarioRol.id_rol)
            .filter(
                Rol.nombre == "MECANICO",
                UsuarioRol.estado == 1,
                Usuario.activo == True,  # noqa: E712
            )
            .distinct()
            .all()
        )
        destinatarios = [int(r[0]) for r in rows]
        if motivo == "liberada":
            titulo = f"Orden #{reg.id_registro} sin asignar ({placa})"
            mensaje = f"La orden de {veh_desc} ({tipo_txt}) quedó disponible para todos los mecánicos."
        else:
            titulo = f"Nueva orden disponible #{reg.id_registro} ({placa})"
            mensaje = f"Orden sin mecánico específico: {veh_desc} — {tipo_txt}. Disponible para atención."

    creadas: List[NotificacionCliente] = []
    ahora = datetime.now()
    for uid in destinatarios:
        notif = NotificacionCliente(
            id_usuario=uid,
            id_registro=reg.id_registro,
            estado_anterior=None,
            estado_nuevo=reg.estado if reg.estado is not None else 0,
            titulo=titulo,
            mensaje=mensaje,
            leida=False,
            fecha=ahora,
        )
        db.add(notif)
        creadas.append(notif)
    return creadas


def obtener_repuestos_consumidos_orden(db: Session, id_registro: int, ocultar_costos: bool = True) -> List[Dict[str, Any]]:
    """HU-61: Retorna los repuestos realmente consumidos (netos) de una orden sin filtrar costos internos al cliente."""
    movs = (
        db.query(MovimientoKardex)
        .filter(MovimientoKardex.id_registro == id_registro)
        .order_by(MovimientoKardex.fecha.asc(), MovimientoKardex.id_movimiento.asc())
        .all()
    )
    resumen: Dict[int, Dict[str, Any]] = {}
    for m in movs:
        pid = m.id_producto
        if pid not in resumen:
            prod = m.producto or db.query(Producto).filter(Producto.id_producto == pid).first()
            resumen[pid] = {
                "id_producto": pid,
                "nombre": prod.nombre if prod else f"Repuesto #{pid}",
                "codigo_personal": prod.codigo_personal if prod else None,
                "unidad_medida": getattr(prod, "unidad_medida", "UNIDAD") if prod else "UNIDAD",
                "cantidad_consumida": 0,
                "pvp_unitario": round(float(prod.pvp or 0.0), 2) if prod else 0.0,
                "ultima_fecha": None,
            }
            if not ocultar_costos and prod:
                resumen[pid]["costo_unitario"] = round(float(prod.costo or 0.0), 2)
        if m.tipo_movimiento == "SALIDA":
            resumen[pid]["cantidad_consumida"] += int(m.cantidad or 0)
        elif m.tipo_movimiento == "ENTRADA":
            resumen[pid]["cantidad_consumida"] -= int(m.cantidad or 0)
        if m.fecha:
            resumen[pid]["ultima_fecha"] = m.fecha.isoformat()

    resultado = []
    for item in resumen.values():
        if item["cantidad_consumida"] > 0:
            item["cantidad"] = item["cantidad_consumida"]
            item["subtotal_estimado"] = round(item["cantidad_consumida"] * item["pvp_unitario"], 2)
            resultado.append(item)
    return resultado


class TrabajoSolicitadoService:
    @staticmethod
    def _recalcular_horas_orden(db: Session, reg: Registro) -> None:
        trabajos = (
            db.query(TrabajoSolicitado)
            .filter(
                TrabajoSolicitado.id_registro == reg.id_registro,
                TrabajoSolicitado.estado != "CANCELADO",
                TrabajoSolicitado.horas_estimadas.isnot(None),
            )
            .all()
        )
        if trabajos:
            reg.horas_estimadas = round(sum(float(t.horas_estimadas or 0.0) for t in trabajos), 2)

    @staticmethod
    def listar(db: Session, id_registro: int) -> List[Dict[str, Any]]:
        reg = scoped_query(db, Registro).filter(Registro.id_registro == id_registro).first()
        if not reg:
            raise EntityNotFoundError("Registro", id_registro)
        rows = (
            db.query(TrabajoSolicitado)
            .filter(TrabajoSolicitado.id_registro == id_registro)
            .order_by(TrabajoSolicitado.orden_lista.asc(), TrabajoSolicitado.id_trabajo.asc())
            .all()
        )
        return [r.to_dict() for r in rows]

    @staticmethod
    def crear(db: Session, id_registro: int, payload: Any, actor_id: int) -> Dict[str, Any]:
        reg = scoped_query(db, Registro).filter(Registro.id_registro == id_registro).first()
        if not reg:
            raise EntityNotFoundError("Registro", id_registro)
        if reg.estado == EstadoOrden.ENTREGADA:
            raise BusinessValidationError("No se pueden agregar trabajos a una orden ya entregada")
        titulo = (payload.titulo or "").strip()
        if not titulo:
            raise BusinessValidationError("El título del trabajo es obligatorio")
        max_orden = (
            db.query(TrabajoSolicitado)
            .filter(TrabajoSolicitado.id_registro == id_registro)
            .count()
        )
        nuevo = TrabajoSolicitado(
            id_registro=id_registro,
            titulo=titulo,
            descripcion=(payload.descripcion or "").strip() or None,
            tipo=payload.tipo,
            orden_lista=payload.orden_lista or (max_orden + 1),
            estado="PENDIENTE",
            es_adicional=bool(payload.es_adicional or payload.tipo == "ADICIONAL"),
            horas_estimadas=round(float(payload.horas_estimadas), 2) if payload.horas_estimadas is not None else None,
            creado_por=actor_id,
        )
        db.add(nuevo)
        db.flush()
        TrabajoSolicitadoService._recalcular_horas_orden(db, reg)
        from app.modules.taller.flujo import registrar_cambio_relevante_trabajo
        registrar_cambio_relevante_trabajo(db, reg, actor_id, f"Trabajo solicitado creado: '{nuevo.titulo}'")
        registrar_auditoria(
            db, actor_id, "TRABAJO_CREADO", "TrabajoSolicitado", nuevo.id_trabajo,
            f"Orden #{id_registro}: {nuevo.titulo} ({nuevo.tipo})",
        )
        db.commit()
        db.refresh(nuevo)
        return nuevo.to_dict()

    @staticmethod
    def actualizar(db: Session, id_registro: int, id_trabajo: int, payload: Any, actor_id: int) -> Dict[str, Any]:
        reg = scoped_query(db, Registro).filter(Registro.id_registro == id_registro).first()
        if not reg:
            raise EntityNotFoundError("Registro", id_registro)
        if reg.estado == EstadoOrden.ENTREGADA:
            raise BusinessValidationError("No se pueden modificar trabajos de una orden entregada")
        trabajo = (
            db.query(TrabajoSolicitado)
            .filter(TrabajoSolicitado.id_trabajo == id_trabajo, TrabajoSolicitado.id_registro == id_registro)
            .first()
        )
        if not trabajo:
            raise EntityNotFoundError("TrabajoSolicitado", id_trabajo)
        cambio_relevante = False
        if payload.titulo is not None:
            if not payload.titulo.strip():
                raise BusinessValidationError("El título del trabajo no puede estar vacío")
            if payload.titulo.strip() != trabajo.titulo:
                cambio_relevante = True
            trabajo.titulo = payload.titulo.strip()
        if payload.descripcion is not None:
            nueva_desc = payload.descripcion.strip() or None
            if nueva_desc != trabajo.descripcion:
                cambio_relevante = True
            trabajo.descripcion = nueva_desc
        if payload.tipo is not None:
            if payload.tipo != trabajo.tipo:
                cambio_relevante = True
            trabajo.tipo = payload.tipo
        if payload.orden_lista is not None:
            trabajo.orden_lista = payload.orden_lista
        if payload.estado is not None:
            if payload.estado != trabajo.estado:
                cambio_relevante = True
            trabajo.estado = payload.estado
        if payload.es_adicional is not None:
            if payload.es_adicional != trabajo.es_adicional:
                cambio_relevante = True
            trabajo.es_adicional = payload.es_adicional
        if payload.horas_estimadas is not None:
            if trabajo.horas_estimadas is not None and float(payload.horas_estimadas) != float(trabajo.horas_estimadas):
                cambio_relevante = True
                if payload.motivo_ajuste_estimacion:
                    trabajo.motivo_ajuste_estimacion = payload.motivo_ajuste_estimacion.strip()
            elif trabajo.horas_estimadas is None:
                cambio_relevante = True
            trabajo.horas_estimadas = round(float(payload.horas_estimadas), 2)
        elif payload.motivo_ajuste_estimacion is not None:
            trabajo.motivo_ajuste_estimacion = payload.motivo_ajuste_estimacion.strip() or None

        db.flush()
        TrabajoSolicitadoService._recalcular_horas_orden(db, reg)
        if cambio_relevante:
            from app.modules.taller.flujo import registrar_cambio_relevante_trabajo
            registrar_cambio_relevante_trabajo(
                db, reg, actor_id, f"Trabajo #{trabajo.id_trabajo} actualizado ('{trabajo.titulo}', estado={trabajo.estado})"
            )
        registrar_auditoria(
            db, actor_id, "TRABAJO_ACTUALIZADO", "TrabajoSolicitado", trabajo.id_trabajo,
            f"Orden #{id_registro}: {trabajo.titulo} estado={trabajo.estado} horas={trabajo.horas_estimadas}",
        )
        db.commit()
        db.refresh(trabajo)
        return trabajo.to_dict()

    @staticmethod
    def eliminar(db: Session, id_registro: int, id_trabajo: int, actor_id: int) -> None:
        reg = scoped_query(db, Registro).filter(Registro.id_registro == id_registro).first()
        if not reg:
            raise EntityNotFoundError("Registro", id_registro)
        if reg.estado == EstadoOrden.ENTREGADA:
            raise BusinessValidationError("No se pueden eliminar trabajos de una orden entregada")
        trabajo = (
            db.query(TrabajoSolicitado)
            .filter(TrabajoSolicitado.id_trabajo == id_trabajo, TrabajoSolicitado.id_registro == id_registro)
            .first()
        )
        if not trabajo:
            raise EntityNotFoundError("TrabajoSolicitado", id_trabajo)
        era_activo = trabajo.estado != "CANCELADO"
        titulo_elim = trabajo.titulo
        registrar_auditoria(
            db, actor_id, "TRABAJO_ELIMINADO", "TrabajoSolicitado", trabajo.id_trabajo,
            f"Orden #{id_registro}: eliminado '{titulo_elim}'",
        )
        db.delete(trabajo)
        db.flush()
        TrabajoSolicitadoService._recalcular_horas_orden(db, reg)
        if era_activo:
            from app.modules.taller.flujo import registrar_cambio_relevante_trabajo
            registrar_cambio_relevante_trabajo(db, reg, actor_id, f"Trabajo '{titulo_elim}' eliminado")
        db.commit()


class OrdenMecanicoService:
    @staticmethod
    def listar(db: Session, id_registro: int, incluir_inactivos: bool = False) -> List[Dict[str, Any]]:
        reg = scoped_query(db, Registro).filter(Registro.id_registro == id_registro).first()
        if not reg:
            raise EntityNotFoundError("Registro", id_registro)
        q = db.query(OrdenMecanico).filter(OrdenMecanico.id_registro == id_registro)
        if not incluir_inactivos:
            q = q.filter(OrdenMecanico.activo == True)  # noqa: E712
        rows = q.order_by(OrdenMecanico.fecha_asignacion.asc()).all()
        return [r.to_dict() for r in rows]

    @staticmethod
    def aplicar_asignacion_en_sesion(
        db: Session,
        reg: Registro,
        *,
        id_mecanico: int,
        rol_orden: str,
        actor_id: Optional[int],
        permitir_idempotente: bool = False,
        solo_rol_mecanico: bool = False,
    ) -> tuple[OrdenMecanico, Usuario]:
        """Regla única de asignación de mecánicos: garantiza un solo PRINCIPAL activo alineado con Registro.id_encargado."""
        if reg.estado == EstadoOrden.ENTREGADA:
            raise BusinessValidationError("No se pueden asignar mecánicos a una orden entregada")
        mec = db.query(Usuario).filter(Usuario.id_usuario == id_mecanico).first()
        if not mec:
            raise EntityNotFoundError("Mecánico", id_mecanico)
        if mec.activo is False:
            raise BusinessValidationError("Seleccione una cuenta con rol de mecánico activo")
        roles_permitidos = ("MECANICO",) if solo_rol_mecanico else ("MECANICO", "ADMIN")
        if not any(link.estado == 1 and link.rol and link.rol.nombre in roles_permitidos for link in (mec.roles or [])):
            raise BusinessValidationError(
                "Seleccione una cuenta con rol de mecánico activo"
                if solo_rol_mecanico
                else "El usuario seleccionado no es un mecánico o administrador activo"
            )

        rol_norm = (rol_orden or "APOYO").strip().upper()
        if rol_norm not in ("PRINCIPAL", "APOYO"):
            rol_norm = "APOYO"

        # Si la orden no tiene encargado aún, este mecánico asume PRINCIPAL para mantener coherencia con id_encargado
        if not reg.id_encargado:
            rol_norm = "PRINCIPAL"

        if rol_norm == "PRINCIPAL":
            for prev in (
                db.query(OrdenMecanico)
                .filter(
                    OrdenMecanico.id_registro == reg.id_registro,
                    OrdenMecanico.activo == True,  # noqa: E712
                    OrdenMecanico.rol_orden == "PRINCIPAL",
                )
                .all()
            ):
                if prev.id_mecanico != id_mecanico:
                    prev.rol_orden = "APOYO"
            reg.id_encargado = id_mecanico

        existente = (
            db.query(OrdenMecanico)
            .filter(
                OrdenMecanico.id_registro == reg.id_registro,
                OrdenMecanico.id_mecanico == id_mecanico,
                OrdenMecanico.activo == True,  # noqa: E712
            )
            .first()
        )
        if existente:
            if existente.rol_orden == rol_norm:
                if not permitir_idempotente:
                    raise ConflictError("El mecánico ya está asignado a esta orden")
                asignacion = existente
            else:
                era_principal = existente.rol_orden == "PRINCIPAL"
                existente.rol_orden = rol_norm
                asignacion = existente
                if era_principal and rol_norm != "PRINCIPAL" and reg.id_encargado == id_mecanico:
                    reemplazo = (
                        db.query(OrdenMecanico)
                        .filter(
                            OrdenMecanico.id_registro == reg.id_registro,
                            OrdenMecanico.activo == True,  # noqa: E712
                            OrdenMecanico.id_mecanico != id_mecanico,
                        )
                        .order_by(OrdenMecanico.fecha_asignacion.asc())
                        .first()
                    )
                    if reemplazo:
                        reemplazo.rol_orden = "PRINCIPAL"
                        reg.id_encargado = reemplazo.id_mecanico
                    else:
                        reg.id_encargado = None
        else:
            asignacion = OrdenMecanico(
                id_registro=reg.id_registro,
                id_mecanico=id_mecanico,
                rol_orden=rol_norm,
                activo=True,
                asignado_por=actor_id,
                fecha_asignacion=datetime.now(),
            )
            db.add(asignacion)
            db.flush()

        if not existente or (existente.rol_orden == "PRINCIPAL" and rol_norm == "PRINCIPAL"):
            notificar_mecanicos_orden(
                db,
                reg,
                id_mecanico_especifico=id_mecanico,
                motivo="asignacion",
            )

        registrar_auditoria(
            db,
            actor_id,
            "ORDEN_MECANICO_ASIGNADO",
            "OrdenMecanico",
            asignacion.id_asignacion,
            f"Orden #{reg.id_registro}: asignado mecánico #{id_mecanico} ({mec.nombre_completo}) como {asignacion.rol_orden}",
        )
        return asignacion, mec

    @staticmethod
    def asignar(db: Session, id_registro: int, id_mecanico: int, rol_orden: str, actor_id: int) -> Dict[str, Any]:
        reg = scoped_query(db, Registro).filter(Registro.id_registro == id_registro).first()
        if not reg:
            raise EntityNotFoundError("Registro", id_registro)
        asignacion, _ = OrdenMecanicoService.aplicar_asignacion_en_sesion(
            db,
            reg,
            id_mecanico=id_mecanico,
            rol_orden=rol_orden,
            actor_id=actor_id,
            permitir_idempotente=False,
            solo_rol_mecanico=False,
        )
        db.commit()
        db.refresh(asignacion)
        return asignacion.to_dict()

    @staticmethod
    def retirar(db: Session, id_registro: int, id_mecanico: int, actor_id: int) -> Dict[str, Any]:
        reg = scoped_query(db, Registro).filter(Registro.id_registro == id_registro).first()
        if not reg:
            raise EntityNotFoundError("Registro", id_registro)
        asignacion = (
            db.query(OrdenMecanico)
            .filter(
                OrdenMecanico.id_registro == id_registro,
                OrdenMecanico.id_mecanico == id_mecanico,
                OrdenMecanico.activo == True,  # noqa: E712
            )
            .first()
        )
        if not asignacion:
            raise EntityNotFoundError("Asignación de mecánico", id_mecanico)
        asignacion.activo = False
        asignacion.fecha_retiro = datetime.now()
        if reg.id_encargado == id_mecanico:
            reemplazo = (
                db.query(OrdenMecanico)
                .filter(
                    OrdenMecanico.id_registro == id_registro,
                    OrdenMecanico.activo == True,  # noqa: E712
                    OrdenMecanico.id_mecanico != id_mecanico,
                )
                .order_by(OrdenMecanico.fecha_asignacion.asc())
                .first()
            )
            if reemplazo:
                reemplazo.rol_orden = "PRINCIPAL"
                reg.id_encargado = reemplazo.id_mecanico
            else:
                reg.id_encargado = None
                notificar_mecanicos_orden(
                    db,
                    reg,
                    id_mecanico_especifico=None,
                    motivo="liberada",
                )

        registrar_auditoria(
            db, actor_id, "ORDEN_MECANICO_RETIRADO", "OrdenMecanico", asignacion.id_asignacion,
            f"Orden #{id_registro}: retirado mecánico #{id_mecanico}",
        )
        db.commit()
        db.refresh(asignacion)
        return asignacion.to_dict()


class RecomendacionOrdenService:
    @staticmethod
    def listar_por_registro(db: Session, id_registro: int) -> List[Dict[str, Any]]:
        reg = scoped_query(db, Registro).filter(Registro.id_registro == id_registro).first()
        if not reg:
            raise EntityNotFoundError("Registro", id_registro)
        rows = (
            db.query(RecomendacionOrden)
            .filter(RecomendacionOrden.id_registro == id_registro)
            .order_by(RecomendacionOrden.fecha.desc())
            .all()
        )
        return [r.to_dict() for r in rows]

    @staticmethod
    def listar_por_vehiculo(db: Session, id_vehiculo: int) -> List[Dict[str, Any]]:
        veh = scoped_query(db, Vehiculo).filter(Vehiculo.id_vehiculo == id_vehiculo).first()
        if not veh:
            raise EntityNotFoundError("Vehículo", id_vehiculo)
        rows = (
            db.query(RecomendacionOrden)
            .filter(RecomendacionOrden.id_vehiculo == id_vehiculo)
            .order_by(RecomendacionOrden.fecha.desc())
            .all()
        )
        return [r.to_dict() for r in rows]

    @staticmethod
    def crear(db: Session, id_registro: int, payload: Any, actor_id: int) -> Dict[str, Any]:
        reg = scoped_query(db, Registro).filter(Registro.id_registro == id_registro).first()
        if not reg:
            raise EntityNotFoundError("Registro", id_registro)
        if reg.estado == EstadoOrden.ENTREGADA:
            raise BusinessValidationError("No se pueden agregar recomendaciones a una orden ya entregada")
        desc = (payload.descripcion or "").strip()
        if len(desc) < 3:
            raise BusinessValidationError("La descripción de la recomendación es obligatoria")
        rec = RecomendacionOrden(
            id_registro=reg.id_registro,
            id_vehiculo=reg.id_vehiculo,
            id_mecanico=actor_id,
            prioridad=payload.prioridad,
            descripcion=desc,
            fecha=datetime.now(),
        )
        db.add(rec)
        db.flush()
        registrar_auditoria(
            db, actor_id, "RECOMENDACION_CREADA", "RecomendacionOrden", rec.id_recomendacion,
            f"Orden #{reg.id_registro} [{rec.prioridad}]: {desc[:120]}",
        )
        db.commit()
        db.refresh(rec)
        return rec.to_dict()

    @staticmethod
    def actualizar(db: Session, id_registro: int, id_recomendacion: int, payload: Any, actor: Any) -> Dict[str, Any]:
        actor_id = actor.id_usuario if hasattr(actor, "id_usuario") else actor
        reg = scoped_query(db, Registro).filter(Registro.id_registro == id_registro).first()
        if not reg:
            raise EntityNotFoundError("Registro", id_registro)
        if reg.estado == EstadoOrden.ENTREGADA:
            raise BusinessValidationError("No se pueden modificar recomendaciones de una orden ya entregada")
        rec = (
            scoped_query(db, RecomendacionOrden)
            .filter(
                RecomendacionOrden.id_recomendacion == id_recomendacion,
                RecomendacionOrden.id_registro == id_registro,
            )
            .first()
        )
        if not rec:
            raise EntityNotFoundError("Recomendación", id_recomendacion)

        prioridad = getattr(payload, "prioridad", None)
        descripcion = getattr(payload, "descripcion", None)
        if prioridad is not None:
            rec.prioridad = prioridad
        if descripcion is not None:
            desc = descripcion.strip()
            if len(desc) < 3:
                raise BusinessValidationError("La descripción de la recomendación es obligatoria")
            rec.descripcion = desc

        db.flush()
        registrar_auditoria(
            db, actor_id, "RECOMENDACION_ACTUALIZADA", "RecomendacionOrden", rec.id_recomendacion,
            f"Orden #{reg.id_registro} [{rec.prioridad}]: {rec.descripcion[:120]}",
        )
        db.commit()
        db.refresh(rec)
        return rec.to_dict()

    @staticmethod
    def eliminar(db: Session, id_registro: int, id_recomendacion: int, actor: Any) -> None:
        actor_id = actor.id_usuario if hasattr(actor, "id_usuario") else actor
        reg = scoped_query(db, Registro).filter(Registro.id_registro == id_registro).first()
        if not reg:
            raise EntityNotFoundError("Registro", id_registro)
        if reg.estado == EstadoOrden.ENTREGADA:
            raise BusinessValidationError("No se pueden eliminar recomendaciones de una orden ya entregada")
        rec = (
            scoped_query(db, RecomendacionOrden)
            .filter(
                RecomendacionOrden.id_recomendacion == id_recomendacion,
                RecomendacionOrden.id_registro == id_registro,
            )
            .first()
        )
        if not rec:
            raise EntityNotFoundError("Recomendación", id_recomendacion)

        registrar_auditoria(
            db, actor_id, "RECOMENDACION_ELIMINADA", "RecomendacionOrden", rec.id_recomendacion,
            f"Orden #{reg.id_registro} [{rec.prioridad}]: eliminada '{rec.descripcion[:120]}'",
        )
        db.delete(rec)
        db.commit()


class EnlaceSeguimientoService:
    @staticmethod
    def generar(db: Session, id_registro: int, horas_vigencia: int, actor_id: int) -> Dict[str, Any]:
        reg = scoped_query(db, Registro).filter(Registro.id_registro == id_registro).first()
        if not reg:
            raise EntityNotFoundError("Registro", id_registro)
        token = secrets.token_urlsafe(32)
        ahora = datetime.now()
        enlace = EnlaceSeguimiento(
            token=token,
            id_registro=reg.id_registro,
            creado_por=actor_id,
            fecha_creacion=ahora,
            fecha_expiracion=ahora + timedelta(hours=max(1, int(horas_vigencia or 72))),
            revocado=False,
        )
        db.add(enlace)
        db.flush()
        registrar_auditoria(
            db, actor_id, "ENLACE_SEGUIMIENTO_CREADO", "EnlaceSeguimiento", enlace.id_enlace,
            f"Enlace privado generado para orden #{reg.id_registro} (expira {enlace.fecha_expiracion.isoformat()})",
        )
        db.commit()
        db.refresh(enlace)
        return enlace.to_dict()

    @staticmethod
    def listar(db: Session, id_registro: int) -> List[Dict[str, Any]]:
        reg = scoped_query(db, Registro).filter(Registro.id_registro == id_registro).first()
        if not reg:
            raise EntityNotFoundError("Registro", id_registro)
        rows = (
            db.query(EnlaceSeguimiento)
            .filter(EnlaceSeguimiento.id_registro == id_registro)
            .order_by(EnlaceSeguimiento.fecha_creacion.desc())
            .all()
        )
        return [r.to_dict() for r in rows]

    @staticmethod
    def revocar(db: Session, id_enlace: int, actor_id: int) -> Dict[str, Any]:
        enlace = db.query(EnlaceSeguimiento).filter(EnlaceSeguimiento.id_enlace == id_enlace).first()
        if not enlace:
            raise EntityNotFoundError("Enlace de seguimiento", id_enlace)
        enlace.revocado = True
        enlace.fecha_revocacion = datetime.now()
        registrar_auditoria(
            db, actor_id, "ENLACE_SEGUIMIENTO_REVOCADO", "EnlaceSeguimiento", enlace.id_enlace,
            f"Enlace #{enlace.id_enlace} de orden #{enlace.id_registro} revocado",
        )
        db.commit()
        db.refresh(enlace)
        return enlace.to_dict()

    @staticmethod
    def _firmar_url_si_privada(url: Optional[str]) -> Optional[str]:
        if not url:
            return None
        limpia = url.strip()
        if limpia.startswith(("/api/archivos/", "/static/uploads/")):
            return storage_service.firmar_ruta(limpia, ttl_seconds=600)
        return limpia

    @staticmethod
    def consultar_publico(db: Session, token: str) -> Dict[str, Any]:
        """HU-58: Devuelve vista de solo lectura para el cliente con evidencias firmadas y sin costos internos."""
        enlace = db.query(EnlaceSeguimiento).filter(EnlaceSeguimiento.token == (token or "").strip()).first()
        if not enlace:
            raise EntityNotFoundError("Enlace de seguimiento", token)
        if enlace.revocado:
            raise BusinessValidationError("Este enlace de seguimiento fue revocado")
        if enlace.fecha_expiracion and enlace.fecha_expiracion < datetime.now():
            raise BusinessValidationError("Este enlace de seguimiento ha expirado")

        reg = db.query(Registro).filter(Registro.id_registro == enlace.id_registro).first()
        if not reg:
            raise EntityNotFoundError("Orden", enlace.id_registro)
        veh = reg.vehiculo or db.query(Vehiculo).filter(Vehiculo.id_vehiculo == reg.id_vehiculo).first()

        rec = db.query(RecepcionVehiculo).filter(RecepcionVehiculo.id_registro == reg.id_registro).first()
        rec_pub = None
        if rec:
            rec_pub = {
                "fecha_ingreso": rec.fecha_ingreso.isoformat() if rec.fecha_ingreso else None,
                "kilometraje": rec.kilometraje,
                "nivel_combustible": rec.nivel_combustible,
                "danos_previos": rec.danos_previos,
                "observaciones": rec.observaciones,
                "foto_frente": EnlaceSeguimientoService._firmar_url_si_privada(rec.foto_frente),
                "foto_posterior": EnlaceSeguimientoService._firmar_url_si_privada(rec.foto_posterior),
                "foto_lateral_izq": EnlaceSeguimientoService._firmar_url_si_privada(rec.foto_lateral_izq),
                "foto_lateral_der": EnlaceSeguimientoService._firmar_url_si_privada(rec.foto_lateral_der),
            }

        diags = (
            db.query(DiagnosticoVehiculo)
            .filter(DiagnosticoVehiculo.id_registro == reg.id_registro)
            .order_by(DiagnosticoVehiculo.fecha.desc())
            .all()
        )
        diags_pub = [
            {
                "id_diagnostico": d.id_diagnostico,
                "fecha": d.fecha.isoformat() if d.fecha else None,
                "origen_diagnostico": d.origen_diagnostico,
                "observaciones_generales": d.observaciones_generales,
                "problemas_adicionales": d.problemas_adicionales,
                "lista_fotos_problemas": [
                    EnlaceSeguimientoService._firmar_url_si_privada(f)
                    for f in (d.to_dict().get("lista_fotos_problemas") or [])
                ],
                "detalles": [
                    {
                        "sistema": det.sistema,
                        "parte": det.parte,
                        "estado": det.estado,
                        "observacion": det.observacion,
                        "foto_evidencia": EnlaceSeguimientoService._firmar_url_si_privada(det.foto_evidencia),
                    }
                    for det in (d.detalles or [])
                ],
            }
            for d in diags
        ]

        presupuestos = (
            db.query(Presupuesto)
            .filter(Presupuesto.id_registro == reg.id_registro)
            .order_by(Presupuesto.id_presupuesto.desc())
            .all()
        )
        pres_pub = [
            {
                "numero_presupuesto": p.numero_presupuesto,
                "estado": p.estado,
                "fecha_emision": p.fecha_emision.isoformat() if p.fecha_emision else None,
                "total_presupuestado": round(float(p.total_presupuestado or 0.0), 2),
                "total_aprobado": round(float(p.total_aprobado or 0.0), 2),
                "items": [
                    {
                        "tipo_item": it.tipo_item,
                        "descripcion": it.descripcion,
                        "cantidad": round(float(it.cantidad or 0.0), 2),
                        "precio_unitario": round(float(it.precio_unitario or 0.0), 2),
                        "subtotal": round(float(it.subtotal or 0.0), 2),
                        "estado_aprobacion": it.estado_aprobacion,
                    }
                    for it in (p.items or [])
                ],
            }
            for p in presupuestos
        ]

        bits = (
            db.query(BitacoraReparacion)
            .filter(BitacoraReparacion.id_registro == reg.id_registro)
            .order_by(BitacoraReparacion.fecha.desc())
            .all()
        )
        bits_pub = [
            {
                "fecha": b.fecha.isoformat() if b.fecha else None,
                "descripcion_trabajo": b.descripcion_trabajo,
                "repuestos_instalados": b.repuestos_instalados,
                "lista_fotos": [
                    EnlaceSeguimientoService._firmar_url_si_privada(f)
                    for f in (b.to_dict().get("lista_fotos") or [])
                ],
            }
            for b in bits
        ]

        trabajos = (
            db.query(TrabajoSolicitado)
            .filter(TrabajoSolicitado.id_registro == reg.id_registro)
            .order_by(TrabajoSolicitado.orden_lista.asc())
            .all()
        )
        recomendaciones = (
            db.query(RecomendacionOrden)
            .filter(RecomendacionOrden.id_registro == reg.id_registro)
            .order_by(RecomendacionOrden.fecha.desc())
            .all()
        )
        controles = (
            db.query(ControlCalidad)
            .filter(ControlCalidad.id_registro == reg.id_registro)
            .order_by(ControlCalidad.fecha.desc())
            .all()
        )
        entrega = db.query(EntregaVehiculo).filter(EntregaVehiculo.id_registro == reg.id_registro).first()

        evidencias_pub = []
        if rec_pub:
            for k, etq in (
                ("foto_frente", "Recepción - Frente"),
                ("foto_posterior", "Recepción - Posterior"),
                ("foto_lateral_izq", "Recepción - Lateral izquierdo"),
                ("foto_lateral_der", "Recepción - Lateral derecho"),
            ):
                if rec_pub.get(k):
                    evidencias_pub.append({"etapa": "RECEPCION", "etiqueta": etq, "url": rec_pub[k]})
        for d_item in diags_pub:
            for u in d_item.get("lista_fotos_problemas") or []:
                if u:
                    evidencias_pub.append({"etapa": "DIAGNOSTICO", "etiqueta": "Diagnóstico / Escáner", "url": u})
            for det_item in d_item.get("detalles") or []:
                if det_item.get("foto_evidencia"):
                    evidencias_pub.append({"etapa": "DIAGNOSTICO", "etiqueta": f"Diagnóstico - {det_item.get('parte') or det_item.get('sistema')}", "url": det_item["foto_evidencia"]})
        for b_item in bits_pub:
            for u in b_item.get("lista_fotos") or []:
                if u:
                    evidencias_pub.append({"etapa": "REPARACION", "etiqueta": "Avance de reparación", "url": u})

        return {
            "solo_lectura": True,
            "expira_en": enlace.fecha_expiracion.isoformat() if enlace.fecha_expiracion else None,
            "evidencias": evidencias_pub,
            "orden": {
                "id_registro": reg.id_registro,
                "fecha": reg.fecha.isoformat() if reg.fecha else None,
                "fecha_entrega_estimada": reg.fecha_entrega_estimada.isoformat() if reg.fecha_entrega_estimada else None,
                "horas_estimadas": round(float(reg.horas_estimadas), 2) if reg.horas_estimadas is not None else None,
                "estado": reg.estado,
                "estado_etiqueta": ESTADO_ETIQUETAS.get(reg.estado, "Pendiente"),
                "estado_pago": reg.estado_pago,
                "costo_total": round(float(reg.costo_total or 0.0), 2),
                "monto_pagado": round(float(reg.monto_pagado or 0.0), 2),
                "saldo_pendiente": round(max(0.0, float(reg.costo_total or 0.0) - float(reg.monto_pagado or 0.0)), 2),
                "descripcion": reg.descripcion,
            },
            "vehiculo": {
                "placa": veh.placa if veh else None,
                "marca": veh.marca if veh else None,
                "modelo": veh.modelo if veh else None,
                "anio": veh.anio if veh else None,
                "color": veh.color if veh else None,
            } if veh else None,
            "trabajos": [
                {
                    "titulo": t.titulo,
                    "descripcion": t.descripcion,
                    "tipo": t.tipo,
                    "estado": t.estado,
                    "horas_estimadas": t.horas_estimadas,
                }
                for t in trabajos
            ],
            "recepcion": rec_pub,
            "diagnosticos": diags_pub,
            "presupuestos": pres_pub,
            "bitacoras": bits_pub,
            "repuestos_consumidos": obtener_repuestos_consumidos_orden(db, reg.id_registro, ocultar_costos=True),
            "recomendaciones": [
                {"prioridad": r.prioridad, "descripcion": r.descripcion, "fecha": r.fecha.isoformat() if r.fecha else None}
                for r in recomendaciones
            ],
            "controles_calidad": [
                {"fecha": c.fecha.isoformat() if c.fecha else None, "paso_inspeccion": c.paso_inspeccion, "accion_tomada": c.accion_tomada}
                for c in controles
            ],
            "entrega": {
                "fecha_entrega": entrega.fecha_entrega.isoformat() if entrega.fecha_entrega else None,
                "persona_recibe": entrega.persona_recibe,
                "kilometraje_salida": entrega.kilometraje_salida,
            } if entrega else None,
        }


class NotificacionClienteService:
    @staticmethod
    def listar_para_usuario(db: Session, id_usuario: int, solo_no_leidas: bool = False) -> List[Dict[str, Any]]:
        q = db.query(NotificacionCliente).filter(NotificacionCliente.id_usuario == id_usuario)
        if solo_no_leidas:
            q = q.filter(NotificacionCliente.leida == False)  # noqa: E712
        rows = q.order_by(NotificacionCliente.fecha.desc(), NotificacionCliente.id_notificacion.desc()).limit(100).all()
        return [r.to_dict() for r in rows]

    @staticmethod
    def marcar_leida(db: Session, id_notificacion: int, id_usuario: int, es_admin: bool = False) -> Dict[str, Any]:
        q = db.query(NotificacionCliente).filter(NotificacionCliente.id_notificacion == id_notificacion)
        if not es_admin:
            q = q.filter(NotificacionCliente.id_usuario == id_usuario)
        notif = q.first()
        if not notif:
            raise EntityNotFoundError("Notificación", id_notificacion)
        notif.leida = True
        db.commit()
        db.refresh(notif)
        return notif.to_dict()
