"""Pruebas reales de transacciones por HTTP, concurrencia y persistencia en archivo."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import sqlite3
import subprocess
import sys

import pytest
from fastapi import FastAPI, Depends
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.exc import IntegrityError
from app.core.transactions import TransactionMiddleware, TransactionSession, register_request_session
from app.core.outbox import CorreoPendiente, encolar_correo, procesar_pendientes
from app.core.integrity import migrate_integrity


@pytest.fixture
def acid_env(tmp_path):
    path = tmp_path / 'acid.sqlite'
    engine = create_engine(f'sqlite:///{path}', connect_args={'check_same_thread': False, 'timeout': 10})
    @event.listens_for(engine, 'connect')
    def configure(conn, _):
        conn.isolation_level = None
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA synchronous=FULL')
        conn.execute('PRAGMA foreign_keys=ON')
    @event.listens_for(engine, 'begin')
    def begin(conn):
        conn.exec_driver_sql('BEGIN IMMEDIATE' if conn.get_execution_options().get('sqlite_tx_mode') == 'IMMEDIATE' else 'BEGIN')
    with engine.begin() as conn:
        conn.exec_driver_sql('CREATE TABLE counters (id INTEGER PRIMARY KEY, value INTEGER NOT NULL CHECK(value >= 0))')
        conn.exec_driver_sql('INSERT INTO counters VALUES (1, 10)')
    CorreoPendiente.__table__.create(engine)
    sessions = sessionmaker(engine, class_=TransactionSession, autoflush=False)
    app = FastAPI()
    app.add_middleware(TransactionMiddleware)
    def db_dependency():
        with sessions() as db:
            register_request_session(db)
            db.connection(execution_options={'sqlite_tx_mode': 'IMMEDIATE'})
            yield db
    yield app, sessions, db_dependency, path, engine
    engine.dispose()


def value(sessions):
    with sessions() as db:
        return db.scalar(text('SELECT value FROM counters WHERE id=1'))


def test_commit_interno_no_persiste_si_falla_otro_paso(acid_env):
    app, sessions, dependency, _, _ = acid_env
    @app.post('/fallar')
    def fail(db=Depends(dependency)):
        db.execute(text('UPDATE counters SET value=5 WHERE id=1'))
        db.commit()
        raise RuntimeError('Fallo después del primer servicio')
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.post('/fallar').status_code == 500
    assert value(sessions) == 10


def test_respuesta_error_tambien_revierte_commit_interno(acid_env):
    app, sessions, dependency, _, _ = acid_env
    @app.post('/rechazar')
    def fail(db=Depends(dependency)):
        db.execute(text('UPDATE counters SET value=5 WHERE id=1'))
        db.commit()
        return JSONResponse(status_code=400, content={'error': 'Rechazado'})
    with TestClient(app) as client:
        assert client.post('/rechazar').status_code == 400
    assert value(sessions) == 10


def test_confirmacion_es_visible_antes_de_responder(acid_env):
    app, sessions, dependency, path, _ = acid_env
    @app.post('/ok')
    def ok(db=Depends(dependency)):
        db.execute(text('UPDATE counters SET value=7 WHERE id=1'))
        db.commit()
        return {'ok': True}
    async def receive():
        return {'type': 'http.request', 'body': b''}
    messages = []
    async def send(message):
        if message['type'] == 'http.response.start':
            with sqlite3.connect(path) as db:
                assert db.execute('SELECT value FROM counters').fetchone()[0] == 7
        messages.append(message)
    import asyncio
    asyncio.run(app({'type': 'http', 'method': 'POST', 'path': '/ok', 'raw_path': b'/ok', 'query_string': b'',
                     'headers': [], 'scheme': 'http', 'server': ('test', 80), 'client': ('test', 1), 'http_version': '1.1'}, receive, send))
    assert messages[0]['status'] == 200
    assert value(sessions) == 7


def test_fallo_de_commit_final_no_devuelve_exito(acid_env, monkeypatch):
    app, sessions, dependency, _, _ = acid_env
    @app.post('/ok')
    def ok(db=Depends(dependency)):
        db.execute(text('UPDATE counters SET value=7 WHERE id=1'))
        return {'ok': True}
    from sqlalchemy.orm import Session
    def fail_commit(self):
        raise IntegrityError('commit', {}, Exception('Restricción diferida'))
    monkeypatch.setattr(Session, 'commit', fail_commit)
    with TestClient(app) as client:
        response = client.post('/ok')
    assert response.status_code == 409
    assert 'ok' not in response.json()
    assert value(sessions) == 10


def test_dos_peticiones_no_pierden_actualizaciones(acid_env):
    app, sessions, dependency, _, _ = acid_env
    @app.post('/descontar')
    def consume(db=Depends(dependency)):
        current = db.scalar(text('SELECT value FROM counters WHERE id=1'))
        db.execute(text('UPDATE counters SET value=:v WHERE id=1'), {'v': current - 1})
        db.commit()
        return {'ok': True}
    with TestClient(app) as client:
        with ThreadPoolExecutor(max_workers=5) as pool:
            responses = list(pool.map(lambda _: client.post('/descontar'), range(10)))
    assert all(r.status_code == 200 for r in responses)
    assert value(sessions) == 0


def test_no_hay_lectura_sucia_y_rollback_libera_bloqueo(acid_env):
    _, sessions, _, path, _ = acid_env
    with sessions() as writer:
        writer.execute(text('UPDATE counters SET value=1 WHERE id=1'))
        with sqlite3.connect(path) as reader:
            assert reader.execute('SELECT value FROM counters').fetchone()[0] == 10
        writer.rollback()
    assert value(sessions) == 10


def test_durabilidad_tras_terminar_proceso_sin_cerrar_sesion(acid_env):
    _, _, _, path, _ = acid_env
    script = '''import os, sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.execute('PRAGMA synchronous=FULL')
c.execute('UPDATE counters SET value=3 WHERE id=1')
c.commit()
os._exit(0)
'''
    subprocess.run([sys.executable, '-c', script, str(path)], check=True)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT value FROM counters').fetchone()[0] == 3
        assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'


def test_correo_revertido_no_llega_al_worker_y_fallo_se_reintenta(acid_env):
    app, sessions, dependency, _, _ = acid_env
    @app.post('/correo/{fallar}')
    def queue(fallar: bool, db=Depends(dependency)):
        assert encolar_correo('cliente@example.org', 'Orden', '<p>Confirmada</p>')
        db.commit()
        if fallar:
            return JSONResponse(status_code=400, content={})
        return {'encolado': True}
    with TestClient(app) as client:
        assert client.post('/correo/true').status_code == 400
        assert procesar_pendientes(sessions, lambda *a: pytest.fail('No debe enviarse')) == 0
        assert client.post('/correo/false').status_code == 200
    assert procesar_pendientes(sessions, lambda *a: False) == 1
    with sessions() as db:
        row = db.scalar(select(CorreoPendiente))
        assert row.estado == 'PENDIENTE' and row.intentos == 1
        row.disponible_desde = datetime.now() - timedelta(seconds=1)
        db.commit()
    enviados = []
    assert procesar_pendientes(sessions, lambda *a: enviados.append(a) or True) == 1
    assert len(enviados) == 1
    assert procesar_pendientes(sessions, lambda *a: pytest.fail('No duplicar')) == 0
    with sessions() as db:
        row = db.scalar(select(CorreoPendiente))
        assert row.estado == 'ENVIADO' and row.contenido == ''


def test_restricciones_migran_bases_existentes_sin_recrear_tablas(acid_env):
    _, _, _, _, engine = acid_env
    with engine.begin() as db:
        db.exec_driver_sql('CREATE TABLE productos (id INTEGER PRIMARY KEY, stock INTEGER, stock_reservado INTEGER, costo REAL, pvp REAL)')
        db.exec_driver_sql('INSERT INTO productos VALUES (1, 5, 2, 1, 2)')
    migrate_integrity(engine)
    migrate_integrity(engine)
    for sql in ('UPDATE productos SET stock=-1', 'UPDATE productos SET stock_reservado=6', 'UPDATE productos SET costo=-1'):
        with pytest.raises(IntegrityError):
            with engine.begin() as db:
                db.exec_driver_sql(sql)
    with engine.connect() as db:
        assert db.exec_driver_sql('SELECT stock FROM productos').scalar_one() == 5


def test_configuracion_real_sqlite_exige_integridad_y_durabilidad():
    from app.core.database import engine, SessionLocal
    assert issubclass(SessionLocal.class_, TransactionSession)
    if engine.dialect.name != 'sqlite':
        pytest.skip('Configuración SQLite')
    with engine.connect() as db:
        assert db.exec_driver_sql('PRAGMA foreign_keys').scalar_one() == 1
        assert db.exec_driver_sql('PRAGMA synchronous').scalar_one() == 2
        assert db.exec_driver_sql('PRAGMA read_uncommitted').scalar_one() == 0
        assert db.exec_driver_sql('PRAGMA journal_mode').scalar_one().lower() == 'wal'


def test_borrado_archivo_se_pospone_y_se_cancela_si_falla_sql(acid_env, tmp_path):
    app, _, dependency, _, _ = acid_env
    from app.core.transactions import after_commit
    evidence = tmp_path / 'evidencia.txt'
    evidence.write_text('evidencia original')
    @app.post('/borrar/{fallar}')
    def delete(fallar: bool, db=Depends(dependency)):
        after_commit(lambda: evidence.unlink())
        assert evidence.exists()
        if fallar:
            raise RuntimeError('Abortar transacción')
        return {'ok': True}
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.post('/borrar/true').status_code == 500
        assert evidence.read_text() == 'evidencia original'
        assert client.post('/borrar/false').status_code == 200
        assert not evidence.exists()


def test_restaurar_evidencias_recupera_directorio_si_falla_commit(acid_env, tmp_path):
    app, sessions, dependency, _, _ = acid_env
    from app.modules.sistema.backup import BackupService
    destino = tmp_path / 'uploads'
    destino.mkdir()
    (destino / 'original.txt').write_text('Original')
    staging = tmp_path / 'staging'
    staging.mkdir()
    (staging / 'nuevo.txt').write_text('Restaurado')
    @app.post('/restaurar')
    def restore(db=Depends(dependency)):
        db.execute(text('UPDATE counters SET value=4 WHERE id=1'))
        db.commit()
        BackupService._reemplazar_directorio_evidencias(staging, destino)
        assert (destino / 'nuevo.txt').exists()
        raise RuntimeError('Abortar después del reemplazo')
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.post('/restaurar').status_code == 500
    assert (destino / 'original.txt').read_text() == 'Original'
    assert not (destino / 'nuevo.txt').exists()
    assert value(sessions) == 10
