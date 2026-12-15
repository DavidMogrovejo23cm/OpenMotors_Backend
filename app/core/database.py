import logging
import os
from typing import Generator
from sqlalchemy import create_engine, event
from sqlalchemy.orm import declarative_base, sessionmaker, Session
from sqlalchemy.pool import NullPool, StaticPool
from sqlalchemy.engine import make_url
from fastapi import Request
from app.core.transactions import TransactionSession, register_request_session
from app.core.config import settings

logger = logging.getLogger("openauto.database")

db_url = settings.sqlalchemy_database_url
is_sqlite = db_url.startswith("sqlite")
is_memory = is_sqlite and make_url(db_url).database in (None, "", ":memory:")

engine_kwargs = {}
if is_sqlite:
    engine_kwargs["connect_args"] = {"check_same_thread": False, "timeout": 15}
    if not is_memory:
        # En SQLite en archivo, NullPool evita agotamiento del QueuePool (5+10) ante peticiones concurrentes del Dashboard.
        engine_kwargs["poolclass"] = NullPool
    else:
        engine_kwargs["poolclass"] = StaticPool
else:
    # Pool dimensionado para PostgreSQL local en Docker (configurable por variables de entorno)
    engine_kwargs.update(
        {
            "isolation_level": "SERIALIZABLE",
            "pool_size": int(os.getenv("DB_POOL_SIZE", "15")),
            "max_overflow": int(os.getenv("DB_MAX_OVERFLOW", "15")),
            "pool_timeout": 30,
            "pool_recycle": 1800,
            "pool_pre_ping": True,
        }
    )

engine = create_engine(db_url, **engine_kwargs)

if is_sqlite:
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, connection_record):
        dbapi_connection.isolation_level = None
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA synchronous=FULL")
        cursor.execute("PRAGMA busy_timeout=10000")
        if not is_memory:
            cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()

    @event.listens_for(engine, "begin")
    def _begin_sqlite(connection):
        mode = connection.get_execution_options().get("sqlite_tx_mode", "DEFERRED")
        connection.exec_driver_sql("BEGIN IMMEDIATE" if mode == "IMMEDIATE" else "BEGIN")
else:
    @event.listens_for(engine, "connect")
    def _set_postgres_durability(dbapi_connection, connection_record):
        previous = dbapi_connection.autocommit
        dbapi_connection.autocommit = True
        try:
            with dbapi_connection.cursor() as cursor:
                cursor.execute("SET synchronous_commit = on")
        finally:
            dbapi_connection.autocommit = previous

SessionLocal = sessionmaker(class_=TransactionSession, autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


def get_db(request: Request) -> Generator[Session, None, None]:
    """Dependencia de FastAPI para obtener una sesión de BD por request."""
    db = SessionLocal()
    register_request_session(db)
    try:
        if db.get_bind().dialect.name == "sqlite" and request.method not in ("GET", "HEAD", "OPTIONS"):
            db.connection(execution_options={"sqlite_tx_mode": "IMMEDIATE"})
        yield db
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()

