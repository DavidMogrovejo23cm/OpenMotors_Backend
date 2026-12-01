"""Reglas centralizadas del recorrido integrado, consumo, trabajos y calidad de una orden."""
from datetime import datetime, timedelta
from typing import Optional
from app.core.access_scope import scoped_query
from app.core.exceptions import BusinessValidationError
from app.modules.sistema.auditoria import registrar_auditoria
from app.modules.taller.estados import EstadoOrden, aplicar_estado
from app.modules.taller.models import (
    RecepcionVehiculo,
    DiagnosticoVehiculo,
    Presupuesto,
    BitacoraReparacion,
    ControlCalidad,
    DanoAdicional,
    TrabajoSolicitado,
)


def registrar_cambio_relevante_trabajo(
    db,
    reg,
    actor_id: Optional[int],
    motivo: str,
) -> bool:
    """Marca un cambio relevante en trabajos/bitácoras; reabre a EN_PROCESO si ya estaba FINALIZADA."""
    if not reg:
        return False
    ahora = datetime.now()
    last_cc = (
        db.query(ControlCalidad)
        .filter_by(id_registro=reg.id_registro)
        .order_by(ControlCalidad.id_control.desc())
        .first()
    )
    if last_cc and last_cc.fecha and ahora <= last_cc.fecha:
        ahora = last_cc.fecha + timedelta(microseconds=1)
    reg.ultimo_cambio_trabajo = ahora
    reabierta = False
    if reg.estado == EstadoOrden.FINALIZADA:
        prev_estado = reg.estado
        aplicar_estado(reg, EstadoOrden.EN_PROCESO)
        reg.fecha_completado = None
        reabierta = True
        from app.modules.taller.extensiones import notificar_cambio_estado_cliente
        notificar_cambio_estado_cliente(
            db,
            reg,
            prev_estado,
            reg.estado,
            titulo=f"Orden #{reg.id_registro}: requiere nueva revisión de calidad",
            mensaje="Se realizaron cambios en los trabajos de la orden y volverá a revisión de calidad antes de la entrega.",
        )
        registrar_auditoria(
            db,
            actor_id,
            "CALIDAD_INVALIDADA_POR_CAMBIO",
            "Registro",
            reg.id_registro,
            f"Orden #{reg.id_registro} reabierta de Finalizada a En proceso por cambio relevante: {motivo}",
        )
    return reabierta


def obtener_cupo_repuestos_aprobados(db, id_registro: int) -> dict[int, int]:
    """Calcula la cantidad total aprobada por producto entre presupuesto aprobado y daños adicionales aprobados."""
    budget = (
        scoped_query(db, Presupuesto)
        .filter_by(id_registro=id_registro)
        .order_by(Presupuesto.id_presupuesto.desc())
        .first()
    )
    aprobados: dict[int, int] = {}
    if budget and budget.estado in ("APROBADO_TOTAL", "APROBADO_PARCIAL"):
        for item in budget.items or []:
            if str(item.estado_aprobacion or "").upper() == "APROBADO" and item.id_producto:
                aprobados[item.id_producto] = aprobados.get(item.id_producto, 0) + int(item.cantidad or 0)
    for damage in (
        scoped_query(db, DanoAdicional)
        .filter_by(id_registro=id_registro, estado="APROBADO")
        .all()
    ):
        if damage.id_producto:
            aprobados[damage.id_producto] = aprobados.get(damage.id_producto, 0) + 1
    return aprobados


def validar_reserva_orden(db, reg) -> None:
    """Valida si una orden puede apartar (reservar) stock físico en bodega.

    Mantiene diferenciada la reserva física de la autorización para consumir:
    solo exige orden abierta (Pendiente o En proceso).
    """
    if not reg:
        return
    if reg.estado == EstadoOrden.ENTREGADA:
        raise BusinessValidationError("No se pueden reservar repuestos en una orden ya entregada")
    if reg.estado == EstadoOrden.FINALIZADA:
        raise BusinessValidationError("No se pueden reservar repuestos en una orden ya finalizada")


def validar_consumo_orden(
    db,
    reg,
    *,
    id_producto: Optional[int] = None,
    cantidad_adicional: int = 0,
    permitir_en_cobro: bool = False,
) -> None:
    """Validación centralizada previa a consumir repuestos en una orden (salidas, retiros, detalles de factura)."""
    if not reg:
        return
    if reg.estado == EstadoOrden.ENTREGADA:
        raise BusinessValidationError("La orden ya fue entregada; no se pueden registrar consumos de repuestos")
    if reg.estado == EstadoOrden.FINALIZADA and not permitir_en_cobro:
        raise BusinessValidationError("La orden ya está finalizada; reábrela si necesitas registrar más repuestos")

    if not reg.flujo_integrado:
        return

    # Exige recepción completa, diagnóstico y presupuesto aprobado (total o parcial)
    validar_etapa(db, reg, "reparacion")

    if id_producto is not None and cantidad_adicional > 0:
        aprobados = obtener_cupo_repuestos_aprobados(db, reg.id_registro)
        autorizado = aprobados.get(id_producto, 0)
        if autorizado <= 0:
            raise BusinessValidationError(
                "Este repuesto no está aprobado en el presupuesto ni en un daño adicional autorizado de la orden"
            )
        from app.modules.inventario.movimientos import consumo_neto
        ya_consumido = consumo_neto(db, reg.id_registro, id_producto)
        if ya_consumido + int(cantidad_adicional) > autorizado:
            restante = max(0, autorizado - ya_consumido)
            raise BusinessValidationError(
                f"El consumo supera la cantidad aprobada para este repuesto en la orden "
                f"(aprobado: {autorizado}, consumido: {ya_consumido}, disponible por consumir: {restante})"
            )


def validar_etapa(db, reg, etapa):
    if not reg or not reg.flujo_integrado:
        return
    if reg.estado == 3:
        raise BusinessValidationError("La orden ya fue entregada y su trabajo está cerrado")
    rec = scoped_query(db, RecepcionVehiculo).filter_by(id_registro=reg.id_registro).order_by(RecepcionVehiculo.id_recepcion.desc()).first()
    if not rec or not rec.esta_completa:
        raise BusinessValidationError("Complete la recepción con las cuatro fotos y la firma del cliente")
    if etapa == "diagnostico":
        return
    diagnostic = scoped_query(db, DiagnosticoVehiculo).filter_by(id_registro=reg.id_registro).first()
    if not diagnostic:
        raise BusinessValidationError("Registre un diagnóstico vinculado a esta orden")
    if etapa == "presupuesto":
        return
    budget = scoped_query(db, Presupuesto).filter_by(id_registro=reg.id_registro).order_by(Presupuesto.id_presupuesto.desc()).first()
    if etapa in ("cobro", "entrega") and budget and budget.estado == "RECHAZADO":
        return
    if not budget or budget.estado not in ("APROBADO_TOTAL", "APROBADO_PARCIAL"):
        raise BusinessValidationError("El cliente debe aprobar el presupuesto antes de realizar el trabajo")
    if etapa == "reparacion":
        return
    if not scoped_query(db, BitacoraReparacion).filter_by(id_registro=reg.id_registro).first():
        raise BusinessValidationError("Registre los trabajos realizados antes del control de calidad")
    if scoped_query(db, DanoAdicional).filter_by(id_registro=reg.id_registro, estado="PENDIENTE").first():
        raise BusinessValidationError("Hay daños adicionales pendientes de respuesta del cliente")

    # Verificar trabajos solicitados activos (los CANCELADO no bloquean)
    trabajos_pendientes = (
        db.query(TrabajoSolicitado)
        .filter(
            TrabajoSolicitado.id_registro == reg.id_registro,
            TrabajoSolicitado.estado.in_(["PENDIENTE", "EN_PROCESO"]),
        )
        .first()
    )
    if trabajos_pendientes:
        raise BusinessValidationError(
            f"Hay trabajos pendientes o en proceso ('{trabajos_pendientes.titulo}'); complételos o cancélelos antes de finalizar"
        )

    if etapa in ("calidad", "cobro", "entrega"):
        from app.modules.inventario.movimientos import consumo_neto
        required = obtener_cupo_repuestos_aprobados(db, reg.id_registro)
        for product, qty in required.items():
            if consumo_neto(db, reg.id_registro, product) < qty:
                raise BusinessValidationError("Registre el consumo de los repuestos aprobados antes de finalizar calidad")
        if etapa == "calidad":
            return

    last = scoped_query(db, ControlCalidad).filter_by(id_registro=reg.id_registro).order_by(ControlCalidad.id_control.desc()).first()
    if not last or not last.paso_inspeccion:
        raise BusinessValidationError("Se requiere un control de calidad aprobado")

    # Verificar que no existan modificaciones relevantes posteriores a la última inspección aprobada
    if getattr(reg, "ultimo_cambio_trabajo", None) and last.fecha and reg.ultimo_cambio_trabajo > last.fecha:
        raise BusinessValidationError(
            "Se modificaron trabajos o bitácoras después de la inspección; repita el control de calidad antes de continuar"
        )
    if (
        db.query(BitacoraReparacion)
        .filter(BitacoraReparacion.id_registro == reg.id_registro, BitacoraReparacion.fecha > last.fecha)
        .first()
    ):
        raise BusinessValidationError(
            "Se registraron nuevos avances de reparación; repita el control de calidad antes de continuar"
        )
    if (
        db.query(DanoAdicional)
        .filter(
            DanoAdicional.id_registro == reg.id_registro,
            DanoAdicional.estado == "APROBADO",
            DanoAdicional.fecha_respuesta > last.fecha,
        )
        .first()
    ):
        raise BusinessValidationError(
            "Se aprobó un daño adicional después de la inspección; repita el control de calidad antes de continuar"
        )
    from app.modules.inventario.models import MovimientoKardex
    if (
        db.query(MovimientoKardex)
        .filter(
            MovimientoKardex.id_registro == reg.id_registro,
            MovimientoKardex.fecha > last.fecha,
            MovimientoKardex.origen != "LEGADO_CONCILIACION",
        )
        .first()
    ):
        raise BusinessValidationError("Repita el control de calidad después de modificar el consumo de repuestos")
