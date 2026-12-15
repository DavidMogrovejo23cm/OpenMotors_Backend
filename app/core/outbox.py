"""Correo persistente: solo se publica después del commit y se reintenta tras reiniciar.

Entrega al menos una vez. Sin idempotencia del proveedor, una caída después de
aceptar el correo y antes de registrar el resultado puede ocasionar duplicados.
"""
import asyncio
from datetime import datetime, timedelta
import logging
import uuid
from sqlalchemy import Column, String, Integer, Text, DateTime, and_, select, update
from app.core.database import Base, SessionLocal
from app.core.transactions import current_transaction

logger = logging.getLogger('openauto.outbox')


class CorreoPendiente(Base):
    __tablename__ = 'correos_pendientes'
    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    destinatario = Column(String(320), nullable=False)
    asunto = Column(String(500), nullable=False)
    contenido = Column(Text, nullable=False)
    estado = Column(String(20), nullable=False, default='PENDIENTE', index=True)
    intentos = Column(Integer, nullable=False, default=0)
    disponible_desde = Column(DateTime, nullable=False, default=datetime.now, index=True)
    lease = Column(String(36), nullable=True)
    creado = Column(DateTime, nullable=False, default=datetime.now)


def encolar_correo(destinatario, asunto, contenido):
    work = current_transaction()
    if work is None or work['db'] is None:
        return False
    work['db'].add(CorreoPendiente(destinatario=destinatario, asunto=asunto, contenido=contenido))
    return True


def procesar_pendientes(session_factory=SessionLocal, enviar=None, limite=20):
    if enviar is None:
        from app.shared.email_service import email_service
        enviar = email_service._enviar_ahora
    procesados = 0
    for _ in range(limite):
        ahora = datetime.now()
        with session_factory() as db:
            eligible = and_(CorreoPendiente.estado.in_(['PENDIENTE', 'PROCESANDO']), CorreoPendiente.disponible_desde <= ahora)
            row_id = db.scalar(select(CorreoPendiente.id).where(eligible).order_by(CorreoPendiente.creado).limit(1))
            if row_id is None:
                break
            lease = str(uuid.uuid4())
            claimed = db.execute(update(CorreoPendiente).where(CorreoPendiente.id == row_id, eligible).values(
                estado='PROCESANDO', lease=lease, disponible_desde=ahora + timedelta(minutes=5),
                intentos=CorreoPendiente.intentos + 1).returning(CorreoPendiente.destinatario, CorreoPendiente.asunto, CorreoPendiente.contenido, CorreoPendiente.intentos)).first()
            db.commit()
        if claimed is None:
            continue
        try:
            enviado = enviar(claimed.destinatario, claimed.asunto, claimed.contenido)
        except Exception:
            logger.exception('Fallo del proveedor de correo; se reintentará')
            enviado = False
        with session_factory() as db:
            terminal = enviado or claimed.intentos >= 10
            db.execute(update(CorreoPendiente).where(CorreoPendiente.id == row_id, CorreoPendiente.lease == lease).values(
                estado='ENVIADO' if enviado else ('FALLIDO' if terminal else 'PENDIENTE'),
                contenido='' if terminal else claimed.contenido, lease=None,
                disponible_desde=datetime.now() + timedelta(seconds=min(3600, 30 * 2 ** claimed.intentos))))
            db.commit()
        procesados += 1
    return procesados


async def outbox_loop():
    while True:
        try:
            await asyncio.to_thread(procesar_pendientes)
        except Exception:
            logger.exception('No se pudo procesar la cola de correo')
        await asyncio.sleep(5)
