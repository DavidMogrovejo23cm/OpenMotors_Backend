"""Pruebas específicas de PostgreSQL real (separadas de SQLite).

Se omiten automáticamente si PG_TEST_DATABASE_URL no está configurado.
Valida:
1. Migración idempotente en esquema PostgreSQL limpio.
2. Bloqueos y concurrencia sobre stock sin valores negativos.
3. Respaldo, restauración y sincronización real de secuencias PostgreSQL
   seguida de nueva inserción sin colisión de clave primaria.
"""

from __future__ import annotations

import os
from pathlib import Path
import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker


PG_URL = os.getenv("PG_TEST_DATABASE_URL", "").strip()
pytestmark = pytest.mark.skipif(
    not PG_URL or not PG_URL.startswith(("postgresql://", "postgres://")),
    reason="Requiere PG_TEST_DATABASE_URL apuntando a un servidor PostgreSQL aislado",
)


def _connect_pg():
    url = PG_URL.replace("postgres://", "postgresql://", 1).replace("postgresql://", "postgresql+psycopg2://", 1)
    engine = create_engine(url, future=True)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    return engine, SessionLocal


def test_pg_migracion_idempotente_y_restauracion_secuencias(tmp_path: Path):
    """Comprueba creación/migración idempotente y restauración con setval en PostgreSQL real."""
    from app.core.database import Base
    from app.core import seeder  # Registra todos los modelos relacionados en Base.metadata.
    from app.core.migrations import (
        migrate_vehicle_schema, migrate_order_states, migrate_workshop_schema,
        migrate_users_security_schema, migrate_finance_schema,
    )
    from app.modules.inventario.models import Categoria, Producto
    from app.modules.sistema.backup import BackupService

    engine, SessionLocal = _connect_pg()
    try:
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        for _ in range(2):
            for migrate in (migrate_vehicle_schema, migrate_order_states,
                            migrate_users_security_schema, migrate_finance_schema,
                            migrate_workshop_schema):
                migrate(engine)

        insp = inspect(engine)
        assert "ultimo_cambio_trabajo" in {c["name"] for c in insp.get_columns("registros")}
        assert "metodo_pago" in {c["name"] for c in insp.get_columns("facturas")}

        with SessionLocal() as db:
            cat = Categoria(nombre="PG-Cat-1", descripcion="Prueba PG")
            db.add(cat)
            db.flush()
            prod = Producto(
                codigo_personal="PG-SKU-001",
                codigo_barras="770000111222",
                nombre="Aceite PG 5W30",
                costo=10.0,
                pvp=18.0,
                stock=10,
                id_categoria=cat.id_categoria,
            )
            db.add(prod)
            db.commit()
            cat_id = cat.id_categoria
            prod_id = prod.id_producto

            bdir = tmp_path / "pg_backups"
            info = BackupService.crear_respaldo(db, backup_dir=bdir, responsable="CI_PG")

            # Mutar después del respaldo
            prod.stock = 99
            db.commit()

            # Restaurar y validar sincronización de secuencias
            res = BackupService.restaurar_respaldo(
                db,
                info["backupId"],
                backup_dir=bdir,
                crear_respaldo_previo=True,
                responsable="CI_PG",
            )
            assert res["restaurado"] is True
            assert len(res["secuenciasActualizadas"]) > 0

            # Insertar nuevos registros SIN colisión de PK
            cat2 = Categoria(nombre="PG-Cat-PostRestore", descripcion="Sin colisión")
            db.add(cat2)
            db.flush()
            assert cat2.id_categoria > cat_id

            prod2 = Producto(
                codigo_personal="PG-SKU-002",
                codigo_barras="770000111223",
                nombre="Filtro PG PostRestore",
                costo=5.0,
                pvp=9.0,
                stock=3,
                id_categoria=cat2.id_categoria,
            )
            db.add(prod2)
            db.commit()
            assert prod2.id_producto > prod_id

            # Verificar integridad básica de lectura
            total_prods = db.execute(text("SELECT COUNT(*) FROM productos")).scalar()
            assert total_prods == 2
    finally:
        engine.dispose()


def test_pg_serializable_rechaza_actualizacion_perdida():
    """Dos decisiones sobre la misma lectura: una confirma y la otra debe reintentarse."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from uuid import uuid4
    from sqlalchemy.exc import DBAPIError
    url = PG_URL.replace('postgres://', 'postgresql://', 1)
    pg = create_engine(url, isolation_level='SERIALIZABLE')
    table = 'acid_counter_' + uuid4().hex
    barrier = Barrier(2)
    try:
        with pg.begin() as conn:
            conn.exec_driver_sql(f'CREATE TABLE {table} (id integer PRIMARY KEY, valor integer NOT NULL CHECK (valor >= 0))')
            conn.exec_driver_sql(f'INSERT INTO {table} VALUES (1, 0)')
            assert conn.exec_driver_sql('SHOW transaction_isolation').scalar_one() == 'serializable'
            assert conn.exec_driver_sql('SHOW fsync').scalar_one() == 'on'
            assert conn.exec_driver_sql('SHOW full_page_writes').scalar_one() == 'on'
        def increment(_):
            try:
                with pg.begin() as conn:
                    current = conn.exec_driver_sql(f'SELECT valor FROM {table} WHERE id=1').scalar_one()
                    barrier.wait(timeout=10)
                    conn.execute(text(f'UPDATE {table} SET valor=:valor WHERE id=1'), {'valor': current + 1})
                return 'ok'
            except DBAPIError as exc:
                return getattr(exc.orig, 'pgcode', None)
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(increment, range(2)))
        assert sorted(outcomes) == ['40001', 'ok']
        with pg.connect() as conn:
            assert conn.exec_driver_sql(f'SELECT valor FROM {table}').scalar_one() == 1
    finally:
        with pg.begin() as conn:
            conn.exec_driver_sql(f'DROP TABLE IF EXISTS {table}')
        pg.dispose()
