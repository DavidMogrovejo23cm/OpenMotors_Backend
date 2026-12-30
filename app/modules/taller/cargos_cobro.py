"""Cargos administrativos de la orden con comprobantes y reintentos seguros."""
from decimal import Decimal
from types import SimpleNamespace

from app.core.access_scope import scoped_query
from app.core.exceptions import BusinessValidationError, ConflictError
from app.modules.facturacion.models import NotaDeVenta
from app.modules.facturacion.service import NotaDeVentaService
from app.modules.inventario.movimientos import bloquear_orden
from app.modules.sistema.auditoria import registrar_auditoria
from app.modules.taller.models import CargoCobroOrden
from app.modules.taller.pagos import recalcular_estado_pago_registro


def _resultado(reg):
    return {'exito': True, 'id_registro': reg.id_registro, 'total': float(reg.costo_total),
            'monto_pagado': float(reg.monto_pagado or 0),
            'saldo_pendiente': round(float(reg.costo_total) - float(reg.monto_pagado or 0), 2)}


def agregar_cargo(db, id_registro, payload, actor_id):
    reg = bloquear_orden(db, id_registro)
    anterior = scoped_query(db, CargoCobroOrden).filter_by(id_registro=id_registro, id_operacion=payload.id_operacion).first()
    if anterior:
        if anterior.monto != payload.monto or anterior.descripcion != payload.descripcion or anterior.id_usuario != actor_id:
            raise ConflictError('La operación ya existe con otros datos de cargo')
        return _resultado(reg)
    if reg.estado == 3:
        raise BusinessValidationError('No se pueden añadir cargos a una orden entregada')
    if reg.estado != 2:
        raise BusinessValidationError('Completa el control de calidad antes de añadir un monto en Cobro')
    nuevo_total = Decimal(str(reg.costo_total or 0)) + payload.monto
    if nuevo_total > Decimal('9999999999.99'):
        raise BusinessValidationError('El nuevo total excede el límite permitido')
    nota_previa = scoped_query(db, NotaDeVenta).filter_by(id_registro=id_registro).order_by(NotaDeVenta.id_nota_venta.desc()).first()
    db.add(CargoCobroOrden(id_registro=id_registro, id_usuario=actor_id,
                          id_operacion=payload.id_operacion, descripcion=payload.descripcion, monto=payload.monto))
    reg.costo_total = float(nuevo_total)
    recalcular_estado_pago_registro(reg)
    db.flush()
    nota = NotaDeVentaService.preparar_cobro(db, SimpleNamespace(
        id_registro=id_registro, descuento=None,
        observaciones=nota_previa.observaciones if nota_previa else None,
    ), commit=False)
    if Decimal(str(nota['total'])) > Decimal('9999999999.99'):
        raise BusinessValidationError('El nuevo total excede el límite permitido')
    registrar_auditoria(db, actor_id, 'CARGO_COBRO_AGREGADO', 'Registro', id_registro,
                        f'Cargo de ${payload.monto:.2f}: {payload.descripcion}; total ${reg.costo_total:.2f}')
    result = _resultado(reg)
    db.commit()
    return result
