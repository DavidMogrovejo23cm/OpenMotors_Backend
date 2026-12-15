import logging
import os
from typing import Generator
from sqlalchemy import create_engine, event
from sqlalchemy.orm import declarative_base, sessionmaker, Session
from sqlalchemy.pool import NullPool
from app.core.config import settings

logger = logging.getLogger("openauto.database")

db_url = settings.sqlalchemy_database_url
is_sqlite = db_url.startswith("sqlite")

engine_kwargs = {}
if is_sqlite:
    engine_kwargs["connect_args"] = {"check_same_thread": False, "timeout": 15}
    if ":memory:" not in db_url:
        # En SQLite en archivo, NullPool evita agotamiento del QueuePool (5+10) ante peticiones concurrentes del Dashboard.
        engine_kwargs["poolclass"] = NullPool
else:
    # Pool dimensionado para PostgreSQL local en Docker (configurable por variables de entorno)
    engine_kwargs.update(
        {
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
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=10000")
        if ":memory:" not in db_url:
            cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base = declarative_base()


def get_db() -> Generator[Session, None, None]:
    """Dependencia de FastAPI para obtener una sesión de BD por request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

