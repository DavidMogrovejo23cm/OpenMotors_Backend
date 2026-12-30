from app.core.access_scope import scoped_query
from datetime import datetime
from decimal import Decimal, InvalidOperation
from sqlalchemy import Column, Integer, String, Numeric, DateTime, ForeignKey, UniqueConstraint, CheckConstraint
from sqlalchemy.orm import Session
from app.core.database import Base
from app.core.exceptions import BusinessValidationError
from app.modules.taller.estados import EstadoPago

class PagoOrden(Base):
    __tablename__ = "pagos_orden"
    __table_args__ = (UniqueConstraint("id_registro", "id_operacion"), CheckConstraint("monto > 0", name="ck_pagos_orden_monto"))
    id_operacion = Column(String(100), nullable=True)
    id_pago = Column(Integer, primary_key=True)
    id_registro = Column(Integer, ForeignKey("registros.id_registro", ondelete="CASCADE"), nullable=False, index=True)
    monto = Column(Numeric(12, 2), nullable=False)
    metodo = Column(String(30), nullable=False)
    referencia = Column(String(100), nullable=True)
    id_usuario = Column(Integer, ForeignKey("usuarios.id_usuario", ondelete="SET NULL"), nullable=True)
    fecha = Column(DateTime, nullable=False, default=datetime.now)

def registrar_abono(db: Session, reg, monto, metodo: str, actor: int, referencia=None, id_operacion=None):
    referencia = (referencia or "").strip() or None
    metodo_norm = (metodo or "").strip().upper()
    if id_operacion:
        anterior = scoped_query(db, PagoOrden).filter_by(id_registro=reg.id_registro, id_operacion=id_operacion).first()
        if anterior:
            ref_anterior = (anterior.referencia or "").strip() or None
            if float(anterior.monto) != float(monto) or anterior.metodo != metodo_norm or ref_anterior != referencia:
                raise BusinessValidationError("La operación ya existe con otros datos de pago")
            return False
    try:
        valor = Decimal(str(monto))
    except InvalidOperation:
        raise BusinessValidationError("Monto inválido")
    if not valor.is_finite() or valor <= 0 or valor > Decimal("9999999999.99") or valor != valor.quantize(Decimal("0.01")):
        raise BusinessValidationError("El monto debe ser positivo y tener máximo dos decimales")
    metodo = metodo_norm
    if metodo not in {"EFECTIVO", "TRANSFERENCIA", "TARJETA"}:
        raise BusinessValidationError("Método de pago inválido")
    pagado = Decimal(str(reg.monto_pagado or 0)).quantize(Decimal("0.01"))
    total = Decimal(str(reg.costo_total or 0)).quantize(Decimal("0.01"))
    if valor > total - pagado:
        raise BusinessValidationError("El monto supera el saldo pendiente")
    db.add(PagoOrden(id_registro=reg.id_registro, monto=valor, metodo=metodo, referencia=referencia, id_usuario=actor, id_operacion=id_operacion))
    reg.monto_pagado = float(pagado + valor)
    reg.estado_pago = EstadoPago.PAGADO if pagado + valor == total else EstadoPago.PARCIAL
    if reg.estado_pago == EstadoPago.PAGADO:
        reg.fecha_facturado = datetime.now()
    if metodo == "EFECTIVO":
        from app.modules.finanzas.service import CajaService
        CajaService.registrar_cobro_efectivo_si_abierta(db, reg.id_registro, float(valor), actor)


def recalcular_estado_pago_registro(reg) -> str:
    """Recalcula estado_pago y fecha_facturado de una orden según costo_total y monto_pagado."""
    pagado = Decimal(str(reg.monto_pagado or 0)).quantize(Decimal("0.01"))
    total = Decimal(str(reg.costo_total or 0)).quantize(Decimal("0.01"))
    if pagado <= Decimal("0.00"):
        reg.estado_pago = EstadoPago.PENDIENTE
        reg.fecha_facturado = None
    elif pagado >= total:
        reg.estado_pago = EstadoPago.PAGADO
        if reg.fecha_facturado is None:
            reg.fecha_facturado = datetime.now()
    else:
        reg.estado_pago = EstadoPago.PARCIAL
        reg.fecha_facturado = None
    return reg.estado_pago

