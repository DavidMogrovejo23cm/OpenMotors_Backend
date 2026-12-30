"""Repuestos utilizados y presupuesto se modifican en la misma transacción."""
from datetime import datetime
from app.core.access_scope import scoped_query
from app.core.exceptions import BusinessValidationError
from app.modules.taller.models import Presupuesto, ItemPresupuesto, DanoAdicional
from app.modules.facturacion.models import NotaDeVenta
from app.modules.inventario.models import MovimientoKardex
from app.modules.inventario.movimientos import (
    bloquear_orden, bloquear_producto, bloquear_productos_ordenados, make_operation_key, cached,
    OperacionInventario, consumo_neto, asegurar_consumo, mover,
)
from app.modules.taller.flujo import (
    validar_etapa, registrar_cambio_relevante_trabajo, obtener_cupo_repuestos_aprobados,
)
from app.modules.sistema.auditoria import registrar_auditoria


def presupuesto_actual(db, reg):
    return scoped_query(db, Presupuesto).filter_by(id_registro=reg.id_registro).order_by(Presupuesto.id_presupuesto.desc()).first()


def total_danos_aprobados_orden(db, id_registro: int) -> float:
    """Devuelve el total de daños adicionales aprobados para la orden."""
    danos = (
        scoped_query(db, DanoAdicional)
        .filter(DanoAdicional.id_registro == id_registro, DanoAdicional.estado == 'APROBADO')
        .all()
    )
    return round(sum(float(d.costo_estimado or 0.0) for d in danos), 2)


def total_cargos_cobro_orden(db, id_registro: int) -> float:
    from app.modules.taller.models import CargoCobroOrden
    cargos = scoped_query(db, CargoCobroOrden).filter_by(id_registro=id_registro).all()
    return round(sum(float(c.monto) for c in cargos), 2)


def total_adicionales_cobro_orden(db, id_registro: int) -> float:
    return round(total_danos_aprobados_orden(db, id_registro) + total_cargos_cobro_orden(db, id_registro), 2)


def recalcular(db, reg, p, actor_id):
    for it in p.items:
        it.subtotal = round(float(it.cantidad) * float(it.precio_unitario), 2)
    p.subtotal_mano_obra = round(sum(it.subtotal for it in p.items if it.tipo_item == 'MANO_OBRA'), 2)
    p.subtotal_repuestos = round(sum(it.subtotal for it in p.items if it.tipo_item != 'MANO_OBRA'), 2)
    p.total_presupuestado = max(0, round(p.subtotal_mano_obra + p.subtotal_repuestos - float(p.descuento or 0), 2))
    total_danos_aprobados = total_adicionales_cobro_orden(db, reg.id_registro)
    aprobados = [it for it in p.items if it.estado_aprobacion == 'APROBADO']
    if not p.items:
        if p.estado in ('APROBADO_TOTAL', 'APROBADO_PARCIAL'):
            p.estado = 'PENDIENTE'
        p.total_aprobado = 0.0
        reg.costo_total = round(total_danos_aprobados, 2)
    elif p.estado in ('APROBADO_TOTAL', 'APROBADO_PARCIAL') or aprobados:
        if not aprobados:
            p.estado = 'PENDIENTE'
            p.total_aprobado = 0.0
        else:
            p.estado = 'APROBADO_TOTAL' if len(aprobados) == len(p.items) else 'APROBADO_PARCIAL'
            p.total_aprobado = max(0, round(sum(it.subtotal for it in aprobados) - float(p.descuento or 0), 2))
        p.fecha_respuesta = datetime.now()
        reg.costo_total = round(float(p.total_aprobado or 0.0) + total_danos_aprobados, 2)
    for nota in scoped_query(db, NotaDeVenta).filter_by(id_registro=reg.id_registro, estado_pago='PENDIENTE').all():
        db.delete(nota)
    registrar_cambio_relevante_trabajo(db, reg, actor_id, 'Repuestos del presupuesto actualizados')
    registrar_auditoria(db, actor_id, 'REPUESTOS_PRESUPUESTO', 'Presupuesto', p.id_presupuesto,
                        f'Orden #{reg.id_registro}: total {p.total_presupuestado:.2f}; aprobado {p.total_aprobado:.2f}')
    db.flush()


def agregar_y_utilizar(db, id_registro, payload, actor_id):
    key, fingerprint = make_operation_key(db, 'repuesto-orden', payload.id_operacion,
                                         {'id_registro': id_registro, **payload.model_dump(exclude={'id_operacion'})})
    previous = cached(db, key, fingerprint)
    if previous is not None:
        return previous
    reg = bloquear_orden(db, id_registro)
    if reg.estado >= 2 or float(reg.monto_pagado or 0) > 0:
        raise BusinessValidationError('Solo se pueden agregar repuestos a órdenes abiertas sin pagos')
    validar_etapa(db, reg, 'presupuesto')
    prod = bloquear_producto(db, payload.id_producto)
    if prod.activo is False:
        raise BusinessValidationError('El producto está desactivado')
    previous = cached(db, key, fingerprint)
    if previous is not None:
        return previous
    p = presupuesto_actual(db, reg)
    if not p or p.estado == 'RECHAZADO':
        from app.modules.taller.service import PresupuestoService
        p = Presupuesto(numero_presupuesto=PresupuestoService.generar_numero_presupuesto(db),
                        id_registro=id_registro, id_vehiculo=reg.id_vehiculo,
                        id_usuario=reg.vehiculo.id_usuario, estado='BORRADOR')
        db.add(p)
        db.flush()
    p.items.append(ItemPresupuesto(tipo_item='REPUESTO', id_producto=prod.id_producto,
                                   descripcion=prod.nombre, cantidad=payload.cantidad,
                                   precio_unitario=float(prod.pvp or 0), estado_aprobacion='APROBADO'))
    recalcular(db, reg, p, actor_id)
    if reg.estado == 0:
        from app.modules.taller.estados import aplicar_estado, EstadoOrden
        aplicar_estado(reg, EstadoOrden.EN_PROCESO)
    actual = consumo_neto(db, id_registro, prod.id_producto)
    cupo_prod = obtener_cupo_repuestos_aprobados(db, id_registro).get(prod.id_producto, 0)
    objetivo = max(actual + payload.cantidad, cupo_prod)
    asegurar_consumo(
        db,
        id_registro,
        prod.id_producto,
        objetivo,
        'TALLER_ORDEN',
        actor_id,
        cerrar_reservas=True,
    )
    result = {'exito': True, 'presupuesto': p.to_dict()}
    db.add(OperacionInventario(clave=key, huella=fingerprint, resultado=result))
    db.commit()
    return result


def sincronizar_consumo_repuestos_orden(
    db,
    reg,
    actor_id: int | None,
    *,
    origen: str = 'PRESUPUESTO_APROBADO',
    permitir_devolucion: bool = False,
    productos_candidatos: set[int] | None = None,
) -> dict[str, int]:
    """Sincroniza automáticamente el inventario con el cupo aprobado de repuestos de la orden.

    - Si el cupo aprobado supera lo ya consumido en Kardex, descuenta la diferencia de forma
      idempotente y cierra reservas activas equivalentes.
    - Si `permitir_devolucion=True` y se redujeron o quitaron repuestos aprobados antes del cobro,
      devuelve automáticamente el excedente al inventario mediante una ENTRADA en Kardex.
    """
    if not reg:
        return {'consumidos': 0, 'devueltos': 0}

    cupo_aprobado = obtener_cupo_repuestos_aprobados(db, reg.id_registro)
    candidatos: set[int] = set(cupo_aprobado.keys())
    if permitir_devolucion:
        if productos_candidatos:
            candidatos.update(int(pid) for pid in productos_candidatos if pid)
        movs_pids = (
            db.query(MovimientoKardex.id_producto)
            .filter(MovimientoKardex.id_registro == reg.id_registro)
            .distinct()
            .all()
        )
        candidatos.update(int(row[0]) for row in movs_pids if row[0] is not None)

    if not candidatos:
        return {'consumidos': 0, 'devueltos': 0}

    bloquear_orden(db, reg.id_registro)
    productos_map = bloquear_productos_ordenados(db, candidatos)

    total_consumidos = 0
    total_devueltos = 0
    for pid in sorted(candidatos):
        prod = productos_map[pid]
        requerido = int(cupo_aprobado.get(pid, 0))
        consumido = consumo_neto(db, reg.id_registro, pid)

        if requerido > consumido:
            if prod.activo is False:
                raise BusinessValidationError(
                    f"El producto '{prod.nombre}' está desactivado y no puede consumirse"
                )
            asegurar_consumo(
                db,
                reg.id_registro,
                pid,
                requerido,
                origen=origen,
                usuario=actor_id,
                cerrar_reservas=True,
            )
            total_consumidos += requerido - consumido
        elif permitir_devolucion and consumido > requerido:
            exceso = consumido - requerido
            mover(
                db,
                prod,
                exceso,
                'DEVOLUCION_PRESUPUESTO',
                usuario=actor_id,
                orden=reg.id_registro,
                motivo=f'Devolución automática por ajuste de presupuesto en orden #{reg.id_registro}',
            )
            total_devueltos += exceso

    db.flush()
    return {'consumidos': total_consumidos, 'devueltos': total_devueltos}


def descontar_devolucion(db, reg, producto, cantidad, actor_id):
    """Conserva precios, descuentos y decisiones de los demás conceptos."""
    p = presupuesto_actual(db, reg)
    restantes = float(cantidad or 0)
    modifico_presupuesto = False
    if p and p.estado in ('APROBADO_TOTAL', 'APROBADO_PARCIAL'):
        # Reducir unidades aprobadas en presupuesto; si excede, revisar daños adicionales aprobados.
        for it in list(reversed(p.items)):
            if it.id_producto != producto or it.estado_aprobacion != 'APROBADO' or restantes <= 0:
                continue
            devolver = min(float(it.cantidad), restantes)
            it.cantidad -= devolver
            restantes -= devolver
            modifico_presupuesto = True
            if it.cantidad <= 0:
                p.items.remove(it)

    danos_ajustados = []
    total_danos_descontado = 0.0
    if restantes >= 1:
        danos = (
            scoped_query(db, DanoAdicional)
            .filter(
                DanoAdicional.id_registro == reg.id_registro,
                DanoAdicional.id_producto == producto,
                DanoAdicional.estado == 'APROBADO',
            )
            .order_by(DanoAdicional.id_dano.desc())
            .all()
        )
        for d in danos:
            if restantes < 1:
                break
            d.estado = 'RECHAZADO'
            d.fecha_respuesta = datetime.now()
            nota_dev = 'Repuesto devuelto en taller'
            d.observaciones_cliente = (
                f"{d.observaciones_cliente} | {nota_dev}" if d.observaciones_cliente else nota_dev
            )[:500]
            total_danos_descontado += float(d.costo_estimado or 0.0)
            danos_ajustados.append(d.id_dano)
            restantes -= 1

    if modifico_presupuesto or (p and p.estado in ('APROBADO_TOTAL', 'APROBADO_PARCIAL') and danos_ajustados):
        recalcular(db, reg, p, actor_id)
    elif danos_ajustados:
        reg.costo_total = round(max(0.0, float(reg.costo_total or 0.0) - total_danos_descontado), 2)
        for nota in scoped_query(db, NotaDeVenta).filter_by(id_registro=reg.id_registro, estado_pago='PENDIENTE').all():
            db.delete(nota)
        registrar_cambio_relevante_trabajo(db, reg, actor_id, 'Devolución de repuesto en daño adicional')
        registrar_auditoria(
            db,
            actor_id,
            'DANO_ADICIONAL_DEVUELTO',
            'Registro',
            reg.id_registro,
            f'Orden #{reg.id_registro}: devuelto repuesto #{producto} de daño(s) {danos_ajustados}',
        )
        db.flush()
