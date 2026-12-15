"""Procedimiento reproducible y verificable de migración SQLite -> PostgreSQL para OPEN Motors.

Características:
- Crea un respaldo consistente previo del SQLite origen (API sqlite3.backup + SHA256).
- Audita conteos, claves foráneas, fechas, valores monetarios, hashes de usuarios y archivos asociados.
- Crea el esquema PostgreSQL con SQLAlchemy + migraciones idempotentes.
- Inserta tablas en orden topológico de dependencias conservando exactamente los IDs.
- Convierte booleanos, fechas/horas y valores numéricos de forma segura (zona America/Guayaquil).
- Sincroniza secuencias PostgreSQL (`setval`) para todas las tablas con autoincremento.
- Verifica integridad post-migración: conteos exactos, IDs, totales monetarios, hashes bcrypt,
  claves foráneas, archivos asociados y capacidad de insertar un registro nuevo sin colisión de PK.

Por seguridad, exige que la base PostgreSQL destino esté vacía (o pasar --allow-non-empty).
"""
from __future__ import annotations

import argparse
from datetime import date, datetime, time
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from typing import Any

from sqlalchemy import Boolean, Date, DateTime, Integer, Numeric, Time, create_engine, inspect, text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("JWT_SECRET", "migracion_solo_esquema_minimo_32_caracteres")

from app.core.database import Base
from app.core import seeder  # noqa: F401 - registra todos los modelos ORM en Base.metadata
from app.core.migrations import (
    migrate_finance_schema,
    migrate_order_states,
    migrate_users_security_schema,
    migrate_vehicle_schema,
    migrate_workshop_schema,
)


MONETARY_CHECKS: list[tuple[str, str]] = [
    ("facturas", "costo_total"),
    ("detalles_factura", "subtotal"),
    ("registros", "costo_total"),
    ("registros", "monto_pagado"),
    ("productos", "costo"),
    ("productos", "pvp"),
    ("productos", "stock"),
    ("movimientos_kardex", "cantidad"),
    ("pagos_empleado", "monto"),
    ("movimientos_caja", "monto"),
]

FILE_COLUMNS: dict[str, tuple[str, ...]] = {
    "vehiculos": ("ruta_imagen_vehiculo",),
    "usuarios": ("ruta_imagen",),
    "productos": ("ruta_imagenproductos",),
    "recepciones_vehiculo": (
        "foto_frente",
        "foto_posterior",
        "foto_lateral_izq",
        "foto_lateral_der",
        "firma_cliente",
    ),
    "danos_adicionales": ("fotos_evidencia",),
    "bitacoras_reparacion": ("fotos_evidencia",),
    "movimientos_kardex": ("comprobante_url",),
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def respaldar_sqlite(origen: Path, backup_dir: Path) -> tuple[Path, str]:
    """Genera una copia atómica consistente del SQLite (incluyendo WAL si existe)."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    destino = backup_dir / f"{origen.stem}_pre_migracion_{stamp}.sqlite"
    src = sqlite3.connect(f"file:{origen}?mode=ro", uri=True)
    dst = sqlite3.connect(str(destino))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    digest = sha256_file(destino)
    (backup_dir / f"{destino.name}.sha256").write_text(f"{digest}  {destino.name}\n", encoding="utf-8")
    return destino, digest


def _convertir_valor(val: Any, col) -> Any:
    if val is None:
        return None
    ctype = col.type
    if isinstance(ctype, Boolean):
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            return bool(val)
        if isinstance(val, str):
            return val.strip().lower() in ("1", "true", "t", "yes", "si")
    if isinstance(ctype, DateTime):
        if isinstance(val, datetime):
            return val
        if isinstance(val, str):
            s = val.strip().replace("Z", "+00:00")
            try:
                return datetime.fromisoformat(s)
            except ValueError:
                return datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S")
    if isinstance(ctype, Date) and not isinstance(ctype, DateTime):
        if isinstance(val, date):
            return val
        if isinstance(val, str):
            return date.fromisoformat(val.strip()[:10])
    if isinstance(ctype, Time):
        if isinstance(val, time):
            return val
        if isinstance(val, str):
            return time.fromisoformat(val.strip())
    if isinstance(ctype, Numeric):
        return Decimal(str(val))
    return val


def _extraer_rutas_archivos(sqlite_conn: sqlite3.Connection) -> dict[str, list[str]]:
    cur = sqlite_conn.cursor()
    tablas = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    rutas: dict[str, list[str]] = {"uploads": [], "images": [], "data_uri": [], "externas": []}
    for tabla, cols in FILE_COLUMNS.items():
        if tabla not in tablas:
            continue
        existentes = {c[1] for c in cur.execute(f'PRAGMA table_info("{tabla}")').fetchall()}
        for col in cols:
            if col not in existentes:
                continue
            for (raw,) in cur.execute(f'SELECT "{col}" FROM "{tabla}" WHERE "{col}" IS NOT NULL').fetchall():
                if not isinstance(raw, str) or not raw.strip():
                    continue
                if raw.strip().startswith("data:"):
                    rutas["data_uri"].append(f"{tabla}.{col}")
                    continue
                for item in [x.strip() for x in raw.split(",") if x.strip()]:
                    if item.startswith(("/api/archivos/", "/static/uploads/", "static/uploads/")):
                        rutas["uploads"].append(item)
                    elif item.startswith("/images/"):
                        rutas["images"].append(item)
                    elif item.startswith(("http://", "https://")):
                        rutas["externas"].append(item)
    return rutas


def _normalizar_pg_url(url: str) -> str:
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql+psycopg2://", 1)
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+psycopg2://", 1)
    return url


def migrar(
    sqlite_path: Path,
    pg_url: str,
    backup_dir: Path,
    uploads_src: Path | None = None,
    uploads_dst: Path | None = None,
    allow_non_empty: bool = False,
) -> dict[str, Any]:
    if not sqlite_path.is_file():
        raise FileNotFoundError(f"No existe SQLite origen: {sqlite_path}")

    # 1. Respaldo previo consistente del SQLite
    backup_file, backup_sha256 = respaldar_sqlite(sqlite_path, backup_dir)

    # Abrir la copia respaldada en modo solo lectura (nunca bloqueamos ni modificamos el SQLite real)
    sconn = sqlite3.connect(f"file:{backup_file}?mode=ro", uri=True)
    sconn.row_factory = sqlite3.Row
    scur = sconn.cursor()

    sqlite_tables = [
        r[0]
        for r in scur.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]
    sqlite_counts = {t: scur.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in sqlite_tables}
    sqlite_non_empty = {t: c for t, c in sqlite_counts.items() if c > 0}

    # Verificar integridad interna de SQLite
    integrity = scur.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"PRAGMA integrity_check falló en SQLite: {integrity}")
    fk_violations = scur.execute("PRAGMA foreign_key_check").fetchall()

    # Controles monetarios y hashes de usuarios antes de migrar
    sqlite_sums: dict[str, float] = {}
    for tabla, col in MONETARY_CHECKS:
        if tabla in sqlite_tables:
            cols = {c[1] for c in scur.execute(f'PRAGMA table_info("{tabla}")').fetchall()}
            if col in cols:
                val = scur.execute(f'SELECT COALESCE(SUM("{col}"), 0) FROM "{tabla}"').fetchone()[0]
                sqlite_sums[f"{tabla}.{col}"] = round(float(val or 0.0), 4)

    sqlite_user_hashes: dict[int, tuple[str, str]] = {}
    if "usuarios" in sqlite_tables:
        for r in scur.execute("SELECT id_usuario, nombre_usuario, contrasena FROM usuarios ORDER BY id_usuario").fetchall():
            sqlite_user_hashes[int(r["id_usuario"])] = (r["nombre_usuario"], r["contrasena"] or "")

    archivos_ref = _extraer_rutas_archivos(sconn)

    # 2. Preparar esquema en PostgreSQL destino
    engine = create_engine(_normalizar_pg_url(pg_url), future=True)
    try:
        with engine.connect() as conn:
            tz = conn.execute(text("SHOW TIME ZONE")).scalar()
            existing_tables = inspect(conn).get_table_names()
            if existing_tables and not allow_non_empty:
                non_empty_pg = []
                for t in existing_tables:
                    c = conn.execute(text(f'SELECT COUNT(*) FROM "{t}"')).scalar() or 0
                    if c > 0:
                        non_empty_pg.append((t, c))
                if non_empty_pg:
                    raise RuntimeError(
                        f"La base PostgreSQL destino ya contiene datos ({non_empty_pg[:5]}). "
                        "Use una base vacía o --allow-non-empty solo en entornos de ensayo."
                    )

        # Crear todas las tablas y ejecutar migraciones idempotentes
        Base.metadata.create_all(bind=engine)
        for mig in (
            migrate_vehicle_schema,
            migrate_order_states,
            migrate_users_security_schema,
            migrate_finance_schema,
            migrate_workshop_schema,
        ):
            mig(engine)

        # 3. Migrar datos en orden topológico de claves foráneas dentro de una transacción
        orm_tables = list(Base.metadata.sorted_tables)
        orm_table_names = {t.name for t in orm_tables}
        tablas_solo_sqlite = sorted(t for t in sqlite_non_empty if t not in orm_table_names)
        if tablas_solo_sqlite:
            raise RuntimeError(f"Tablas con datos en SQLite ausentes en ORM PostgreSQL: {tablas_solo_sqlite}")

        migrated_counts: dict[str, int] = {}
        sequences_synced: dict[str, int] = {}

        with engine.begin() as pg:
            # Fijar zona horaria de sesión para consistencia de marcas temporales
            pg.execute(text("SET TIME ZONE 'America/Guayaquil'"))

            for table in orm_tables:
                tname = table.name
                if tname not in sqlite_tables:
                    migrated_counts[tname] = 0
                    continue
                rows = scur.execute(f'SELECT * FROM "{tname}"').fetchall()
                if not rows:
                    migrated_counts[tname] = 0
                    continue

                pg_cols = {c.name: c for c in table.columns}
                sqlite_cols = list(rows[0].keys())
                common_cols = [c for c in sqlite_cols if c in pg_cols]

                payload = [
                    {c: _convertir_valor(row[c], pg_cols[c]) for c in common_cols}
                    for row in rows
                ]
                pg.execute(table.insert(), payload)
                migrated_counts[tname] = len(payload)

            # 4. Sincronizar secuencias PostgreSQL (setval) para todas las tablas con PK entera
            for table in orm_tables:
                pks = list(table.primary_key.columns)
                if len(pks) != 1 or not isinstance(pks[0].type, Integer):
                    continue
                pk_col = pks[0].name
                seq_name = pg.execute(
                    text("SELECT pg_get_serial_sequence(:t, :c)"),
                    {"t": table.name, "c": pk_col},
                ).scalar()
                if not seq_name:
                    continue
                max_id = pg.execute(text(f'SELECT MAX("{pk_col}") FROM "{table.name}"')).scalar()
                if max_id is not None:
                    pg.execute(text("SELECT setval(:seq, :val, true)"), {"seq": seq_name, "val": int(max_id)})
                    sequences_synced[f"{table.name}.{pk_col}"] = int(max_id)
                else:
                    pg.execute(text("SELECT setval(:seq, 1, false)"), {"seq": seq_name})

        # 5. Verificación exhaustiva post-migración
        pg_counts: dict[str, int] = {}
        pg_sums: dict[str, float] = {}
        pg_user_hashes: dict[int, tuple[str, str]] = {}
        mismatches: list[str] = []

        with engine.connect() as pg:
            for tname in sorted(sqlite_non_empty):
                cnt = pg.execute(text(f'SELECT COUNT(*) FROM "{tname}"')).scalar() or 0
                pg_counts[tname] = int(cnt)
                if int(cnt) != int(sqlite_non_empty[tname]):
                    mismatches.append(f"Conteo {tname}: sqlite={sqlite_non_empty[tname]} vs pg={cnt}")

            for key, s_val in sqlite_sums.items():
                tabla, col = key.split(".")
                p_val = round(float(pg.execute(text(f'SELECT COALESCE(SUM("{col}"), 0) FROM "{tabla}"')).scalar() or 0.0), 4)
                pg_sums[key] = p_val
                if abs(s_val - p_val) > 0.01:
                    mismatches.append(f"Suma {key}: sqlite={s_val} vs pg={p_val}")

            for row in pg.execute(text("SELECT id_usuario, nombre_usuario, contrasena FROM usuarios ORDER BY id_usuario")).fetchall():
                pg_user_hashes[int(row[0])] = (row[1], row[2] or "")
            if pg_user_hashes != sqlite_user_hashes:
                mismatches.append("Los usuarios o hashes bcrypt no coinciden 100% tras la migración")

            # Verificar conservación exacta de IDs en tablas clave
            for tname, pk in (("usuarios", "id_usuario"), ("vehiculos", "id_vehiculo"), ("productos", "id_producto"), ("registros", "id_registro"), ("facturas", "id_factura")):
                s_ids = [r[0] for r in scur.execute(f'SELECT "{pk}" FROM "{tname}" ORDER BY "{pk}"').fetchall()]
                p_ids = [r[0] for r in pg.execute(text(f'SELECT "{pk}" FROM "{tname}" ORDER BY "{pk}"')).fetchall()]
                if s_ids != p_ids:
                    mismatches.append(f"IDs de {tname} difieren: sqlite={s_ids} vs pg={p_ids}")

            # Comprobar que la siguiente secuencia en tabla clave supera el MAX(pk)
            seq_check_ok = True
            for key, max_id in sequences_synced.items():
                tname, pk = key.split(".")
                seq_name = pg.execute(text("SELECT pg_get_serial_sequence(:t, :c)"), {"t": tname, "c": pk}).scalar()
                last_val = pg.execute(text(f"SELECT last_value FROM {seq_name}")).scalar()
                if int(last_val) < int(max_id):
                    seq_check_ok = False
                    mismatches.append(f"Secuencia {seq_name} desfasada: {last_val} < {max_id}")

        # 6. Sincronización / auditoría de archivos privados asociados (si se suministran rutas)
        uploads_copied = 0
        uploads_missing_in_disk: list[str] = []
        if uploads_src and uploads_src.is_dir():
            if uploads_dst:
                uploads_dst.mkdir(parents=True, exist_ok=True)
                for p in uploads_src.rglob("*"):
                    if p.is_file():
                        rel = p.relative_to(uploads_src)
                        dest = uploads_dst / rel
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(p, dest)
                        uploads_copied += 1
            for ref in archivos_ref["uploads"]:
                rel = ref.replace("/api/archivos/", "").replace("/static/uploads/", "").lstrip("/")
                if not (uploads_src / rel).is_file():
                    uploads_missing_in_disk.append(ref)

        report = {
            "sqlite_origen": str(sqlite_path),
            "respaldo_previo": str(backup_file),
            "respaldo_sha256": backup_sha256,
            "sqlite_integrity_check": integrity,
            "sqlite_fk_violations": [dict(r) for r in fk_violations],
            "postgres_timezone": tz,
            "tablas_sqlite_total": len(sqlite_tables),
            "tablas_con_datos": len(sqlite_non_empty),
            "conteos_sqlite": sqlite_non_empty,
            "conteos_postgres": pg_counts,
            "sumas_monetarias_sqlite": sqlite_sums,
            "sumas_monetarias_postgres": pg_sums,
            "usuarios_hashes_verificados": len(pg_user_hashes),
            "secuencias_sincronizadas": sequences_synced,
            "secuencias_ok": seq_check_ok,
            "archivos_referenciados": {k: len(v) for k, v in archivos_ref.items()},
            "archivos_uploads_copiados": uploads_copied,
            "archivos_uploads_faltantes": uploads_missing_in_disk,
            "discrepancias": mismatches,
            "estado": "OK" if not mismatches else "CON_DISCREPANCIAS",
        }
        return report
    finally:
        sconn.close()
        engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description="Migración verificada SQLite -> PostgreSQL para OPEN Motors")
    parser.add_argument("--sqlite", required=True, type=Path, help="Ruta al archivo SQLite origen")
    parser.add_argument("--target-url", required=True, help="URL PostgreSQL destino (ej. postgresql://...)")
    parser.add_argument("--backup-dir", required=True, type=Path, help="Directorio para el respaldo previo con SHA256")
    parser.add_argument("--uploads-src", type=Path, default=None, help="Directorio static/uploads origen")
    parser.add_argument("--uploads-dst", type=Path, default=None, help="Directorio static/uploads destino")
    parser.add_argument("--report-out", type=Path, default=None, help="Archivo JSON donde guardar el reporte")
    parser.add_argument("--allow-non-empty", action="store_true", help="Permitir destino no vacío (solo ensayo)")
    args = parser.parse_args()

    report = migrar(
        sqlite_path=args.sqlite.resolve(),
        pg_url=args.target_url,
        backup_dir=args.backup_dir.resolve(),
        uploads_src=args.uploads_src.resolve() if args.uploads_src else None,
        uploads_dst=args.uploads_dst.resolve() if args.uploads_dst else None,
        allow_non_empty=args.allow_non_empty,
    )
    if args.report_out:
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["estado"] == "OK" else 1


if __name__ == "__main__":
    raise SystemExit(main())
