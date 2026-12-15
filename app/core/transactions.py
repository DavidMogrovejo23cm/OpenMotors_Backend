"""Una transacción SQL por petición, confirmada antes de enviar los encabezados HTTP.

Los commit() de servicios anidados solo hacen flush dentro de esta unidad de
trabajo. Fuera de HTTP (migraciones, comandos, worker) conservan su significado.
"""
from contextvars import ContextVar
import logging
from sqlalchemy.orm import Session
from sqlalchemy.exc import DBAPIError, IntegrityError
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

logger = logging.getLogger('openauto.transactions')
_request_work = ContextVar('request_work', default=None)


class TransactionSession(Session):
    def commit(self):
        if self.info.get('request_managed'):
            self.flush()
        else:
            super().commit()


def register_request_session(db):
    work = _request_work.get()
    if work is None:
        return
    if work['db'] is not None and work['db'] is not db:
        raise RuntimeError('Una petición no puede usar dos sesiones independientes')
    db.info['request_managed'] = True
    work['db'] = db


def current_transaction():
    work = _request_work.get()
    return work if work is not None and not work['finished'] else None


def after_commit(callback):
    work = current_transaction()
    if work is None:
        callback()
    else:
        work['committed_callbacks'].append(callback)


def after_rollback(callback):
    work = current_transaction()
    if work is not None:
        work['rollback_callbacks'].append(callback)


def _callbacks(callbacks):
    for callback in callbacks:
        try:
            callback()
        except Exception:
            logger.exception('No se pudo completar una compensación de archivos')


def finish_request(work, success):
    if work['finished']:
        return
    db = work['db']
    try:
        if db is not None:
            if success:
                # Llamada a la clase base: esta es la única confirmación real.
                Session.commit(db)
            else:
                db.rollback()
    except BaseException:
        if db is not None:
            db.rollback()
        work['finished'] = True
        _callbacks(work['rollback_callbacks'])
        raise
    work['finished'] = True
    _callbacks(work['committed_callbacks'] if success else work['rollback_callbacks'])


def transaction_error(exc):
    if isinstance(exc, IntegrityError):
        return JSONResponse(status_code=409, content={
            'error': 'La operación viola una restricción de integridad; no se guardaron cambios.'})
    code = getattr(getattr(exc, 'orig', None), 'sqlstate', None) or getattr(getattr(exc, 'orig', None), 'pgcode', None)
    sqlite_code = getattr(getattr(exc, 'orig', None), 'sqlite_errorcode', 0)
    if code in ('40001', '40P01', '55P03') or (sqlite_code and sqlite_code & 0xff in (5, 6)):
        return JSONResponse(status_code=409, content={
            'error': 'Otra operación modificó estos datos. Actualiza e intenta de nuevo; no se guardaron cambios.',
            'reintentable': True})
    return None


class TransactionMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        work = {'db': None, 'finished': False, 'committed_callbacks': [], 'rollback_callbacks': []}
        token = _request_work.set(work)
        replaced = False

        async def transactional_send(message):
            nonlocal replaced
            if message['type'] == 'http.response.start':
                try:
                    await run_in_threadpool(finish_request, work, message['status'] < 400)
                except DBAPIError as exc:
                    response = transaction_error(exc)
                    if response is None:
                        logger.exception('Error al confirmar la transacción')
                        response = JSONResponse(status_code=503, content={
                            'error': 'No se pudo confirmar la operación. Consulta su estado antes de reintentar.'})
                    replaced = True
                    await response(scope, receive, send)
                    return
            if not replaced:
                await send(message)

        try:
            await self.app(scope, receive, transactional_send)
        finally:
            try:
                if not work['finished']:
                    await run_in_threadpool(finish_request, work, False)
            finally:
                _request_work.reset(token)
