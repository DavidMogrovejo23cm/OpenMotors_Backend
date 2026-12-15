"""Repuestos utilizados y presupuesto se modifican en la misma transacción."""
from datetime import datetime
from app.core.access_scope import scoped_query
from app.core.exceptions import BusinessValidationError
from app.modules.taller.models import Presupuesto, ItemPresupuesto
from app.modules.facturacion.models import NotaDeVenta
from app.modules.inventario.movimientos import (
    bloquear_orden, bloquear_producto, make_operation_key, cached,
    OperacionInventario, consumo_neto, asegurar_consumo,
)
from app.modules.taller.flujo import validar_etapa, registrar_cambio_relevante_trabajo
from app.modules.sistema.auditoria import registrar_auditoria


def presupuesto_actual(db, reg):
    return scoped_query(db, Presupuesto).filter_by(id_registro=reg.id_registro).order_by(Presupuesto.id_presupuesto.desc()).first()


def recalcular(db, reg, p, actor_id):
    for it in p.items:
        it.subtotal = round(float(it.cantidad) * float(it.precio_unitario), 2)
    p.subtotal_mano_obra = round(sum(it.subtotal for it in p.items if it.tipo_item == 'MANO_OBRA'), 2)
    p.subtotal_repuestos = round(sum(it.subtotal for it in p.items if it.tipo_item != 'MANO_OBRA'), 2)
    p.total_presupuestado = max(0, round(p.subtotal_mano_obra + p.subtotal_repuestos - float(p.descuento or 0), 2))
    aprobados = [it for it in p.items if it.estado_aprobacion == 'APROBADO']
    if p.estado in ('APROBADO_TOTAL', 'APROBADO_PARCIAL') or aprobados:
        p.estado = 'APROBADO_TOTAL' if len(aprobados) == len(p.items) else 'APROBADO_PARCIAL'
        p.total_aprobado = max(0, round(sum(it.subtotal for it in aprobados) - float(p.descuento or 0), 2))
        p.fecha_respuesta = datetime.now()
        reg.costo_total = p.total_aprobado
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
    asegurar_consumo(db, id_registro, prod.id_producto, actual + payload.cantidad, 'TALLER_ORDEN', actor_id)
    result = {'exito': True, 'presupuesto': p.to_dict()}
    db.add(OperacionInventario(clave=key, huella=fingerprint, resultado=result))
    db.commit()
    return result


def descontar_devolucion(db, reg, producto, cantidad, actor_id):
    """Conserva precios, descuentos y decisiones de los demás conceptos."""
    p = presupuesto_actual(db, reg)
    if not p or p.estado not in ('APROBADO_TOTAL', 'APROBADO_PARCIAL'):
        return
    # Reducir solo unidades aprobadas; un daño adicional tiene su propio cobro.
    restantes = cantidad
    for it in list(reversed(p.items)):
        if it.id_producto != producto or it.estado_aprobacion != 'APROBADO' or restantes <= 0:
            continue
        devolver = min(float(it.cantidad), restantes)
        it.cantidad -= devolver
        restantes -= devolver
        if it.cantidad <= 0:
            p.items.remove(it)
    recalcular(db, reg, p, actor_id)
