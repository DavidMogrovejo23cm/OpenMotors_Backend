"""Servicio de respaldo y recuperación de base de datos (RNF-16 / RNF-17)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tarfile
import tempfile
import uuid
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import Date, DateTime, Numeric, Time, delete, select, text
from sqlalchemy.orm import Session

from app.core.database import Base
from app.core.exceptions import BusinessValidationError, EntityNotFoundError


_BACKUP_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def obtener_directorio_respaldos(backup_dir: Optional[str | Path] = None) -> Path:
    """Devuelve y crea (si no existe) el directorio configurado para respaldos."""
    ruta = Path(backup_dir) if backup_dir is not None else Path(os.getenv("OPENMOTORS_BACKUP_DIR", "backups"))
    ruta.mkdir(parents=True, exist_ok=True)
    return ruta


def _validar_backup_id(backup_id: str) -> str:
    limpio = (backup_id or "").strip()
    if not limpio or ".." in limpio or not _BACKUP_ID_RE.match(limpio):
        raise BusinessValidationError("Identificador de respaldo inválido")
    return limpio


def _serializar_valor(valor: Any) -> Any:
    if isinstance(valor, datetime):
        return {"__tipo__": "datetime", "valor": valor.isoformat()}
    if isinstance(valor, date):
        return {"__tipo__": "date", "valor": valor.isoformat()}
    if isinstance(valor, time):
        return {"__tipo__": "time", "valor": valor.isoformat()}
    if isinstance(valor, Decimal):
        return {"__tipo__": "decimal", "valor": str(valor)}
    if isinstance(valor, (bytes, bytearray)):
        return {"__tipo__": "bytes", "valor": bytes(valor).hex()}
    return valor


def _deserializar_valor(valor: Any, columna: Any) -> Any:
    if valor is None:
        return None
    if isinstance(valor, dict) and "__tipo__" in valor:
        tipo = valor["__tipo__"]
        bruto = valor["valor"]
        if tipo == "datetime":
            return datetime.fromisoformat(bruto)
        if tipo == "date":
            return date.fromisoformat(bruto)
        if tipo == "time":
            return time.fromisoformat(bruto)
        if tipo == "decimal":
            return Decimal(bruto)
        if tipo == "bytes":
            return bytes.fromhex(bruto)
    if isinstance(valor, str):
        if isinstance(columna.type, DateTime):
            return datetime.fromisoformat(valor)
        if isinstance(columna.type, Date):
            return date.fromisoformat(valor[:10])
        if isinstance(columna.type, Time):
            return time.fromisoformat(valor)
        if isinstance(columna.type, Numeric):
            return Decimal(valor)
    return valor


def _sha256_archivo(ruta: Path) -> str:
    h = hashlib.sha256()
    with ruta.open("rb") as f:
        for bloque in iter(lambda: f.read(65536), b""):
            h.update(bloque)
    return h.hexdigest()


class BackupService:
    """Gestiona respaldos lógicos (JSON verificable) y físicos (SQLite) con restauración segura."""

    @staticmethod
    def _resolver_sqlite_origen(db: Session, sqlite_path: Optional[str | Path] = None) -> Optional[Path]:
        if sqlite_path is not None:
            p = Path(sqlite_path)
            return p if p.exists() and p.is_file() else None
        bind = db.get_bind()
        if bind is None or bind.dialect.name != "sqlite":
            return None
        db_name = getattr(bind.url, "database", None)
        if not db_name or db_name == ":memory:":
            return None
        p = Path(db_name)
        return p if p.exists() and p.is_file() else None

    @classmethod
    def crear_respaldo(
        cls,
        db: Session,
        *,
        backup_dir: Optional[str | Path] = None,
        sqlite_path: Optional[str | Path] = None,
        uploads_dir: Optional[str | Path] = None,
        responsable: str = "SYSTEM",
        nota: Optional[str] = None,
        max_retencion: Optional[int] = None,
    ) -> dict[str, Any]:
        """Genera un respaldo consistente JSON (+ SQLite y archivo tar.gz de evidencias si aplica) con SHA-256."""
        directorio = obtener_directorio_respaldos(backup_dir)
        ahora = datetime.now()
        stamp = f"{ahora.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        backup_id = f"backup_{stamp}"

        tablas_datos: dict[str, list[dict[str, Any]]] = {}
        conteos: dict[str, int] = {}
        total_registros = 0

        for tabla in Base.metadata.sorted_tables:
            filas = db.execute(select(tabla)).mappings().all()
            serializadas = [
                {col: _serializar_valor(val) for col, val in dict(fila).items()}
                for fila in filas
            ]
            tablas_datos[tabla.name] = serializadas
            conteos[tabla.name] = len(serializadas)
            total_registros += len(serializadas)

        archivo_json = directorio / f"{backup_id}.json"
        paquete = {
            "backupId": backup_id,
            "creadoEn": ahora.isoformat(),
            "responsable": responsable,
            "nota": (nota or "").strip() or None,
            "tablas": tablas_datos,
        }
        archivo_json.write_text(
            json.dumps(paquete, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        sha256_json = _sha256_archivo(archivo_json)

        archivo_sqlite_nombre: Optional[str] = None
        sha256_sqlite: Optional[str] = None
        origen_sqlite = cls._resolver_sqlite_origen(db, sqlite_path=sqlite_path)
        if origen_sqlite is not None:
            archivo_sqlite = directorio / f"{backup_id}.sqlite"
            src_conn = sqlite3.connect(str(origen_sqlite))
            dst_conn = sqlite3.connect(str(archivo_sqlite))
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
                src_conn.close()
            archivo_sqlite_nombre = archivo_sqlite.name
            sha256_sqlite = _sha256_archivo(archivo_sqlite)

        archivo_evidencias_nombre: Optional[str] = None
        sha256_evidencias: Optional[str] = None
        total_archivos_evidencia = 0
        if uploads_dir is not None:
            carpeta_evidencias = Path(uploads_dir)
            if carpeta_evidencias.exists() and carpeta_evidencias.is_dir():
                archivo_tar = directorio / f"{backup_id}.evidencias.tar.gz"
                with tarfile.open(archivo_tar, "w:gz") as tar:
                    for item in sorted(carpeta_evidencias.rglob("*")):
                        if item.is_file():
                            tar.add(item, arcname=str(item.relative_to(carpeta_evidencias)))
                            total_archivos_evidencia += 1
                archivo_evidencias_nombre = archivo_tar.name
                sha256_evidencias = _sha256_archivo(archivo_tar)

        manifiesto = {
            "backupId": backup_id,
            "creadoEn": ahora.isoformat(),
            "responsable": responsable,
            "nota": (nota or "").strip() or None,
            "tipo": "SQLITE+JSON" if archivo_sqlite_nombre else "JSON",
            "archivoJson": archivo_json.name,
            "tamanoJsonBytes": archivo_json.stat().st_size,
            "sha256Json": sha256_json,
            "archivoSqlite": archivo_sqlite_nombre,
            "sha256Sqlite": sha256_sqlite,
            "archivoEvidencias": archivo_evidencias_nombre,
            "sha256Evidencias": sha256_evidencias,
            "totalArchivosEvidencia": total_archivos_evidencia,
            "totalTablas": len(conteos),
            "totalRegistros": total_registros,
            "conteos": conteos,
        }
        archivo_manifiesto = directorio / f"{backup_id}.manifest.json"
        archivo_manifiesto.write_text(
            json.dumps(manifiesto, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        cls._registrar_ejecucion(directorio, "CREAR", manifiesto)
        if max_retencion is not None and max_retencion > 0:
            cls.aplicar_retencion(directorio, max_respaldos=max_retencion)
        return manifiesto

    @staticmethod
    def _registrar_ejecucion(directorio: Path, accion: str, detalle: dict[str, Any]) -> None:
        log_path = directorio / "backup_ejecuciones.jsonl"
        evento = {
            "fecha": datetime.now().isoformat(),
            "accion": accion,
            "estado": detalle.get("estado", "OK"),
            "backupId": detalle.get("backupId"),
            "respaldoPrevioId": detalle.get("respaldoPrevioId"),
            "responsable": detalle.get("responsable"),
            "totalRegistros": detalle.get("totalRegistros"),
            "totalArchivosEvidencia": detalle.get("totalArchivosEvidencia", 0),
            "error": detalle.get("error"),
        }
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(evento, ensure_ascii=False) + "\n")

    @classmethod
    def aplicar_retencion(cls, backup_dir: Optional[str | Path] = None, *, max_respaldos: int = 14) -> list[str]:
        """Elimina respaldos más antiguos excedentes conservando los N más recientes."""
        directorio = obtener_directorio_respaldos(backup_dir)
        lista = cls.listar_respaldos(directorio)
        eliminados: list[str] = []
        if max_respaldos <= 0 or len(lista) <= max_respaldos:
            return eliminados
        for viejo in lista[max_respaldos:]:
            bid = viejo.get("backupId")
            if not bid:
                continue
            for sufijo in (".manifest.json", ".json", ".sqlite", ".evidencias.tar.gz"):
                p = directorio / f"{bid}{sufijo}"
                if p.exists():
                    p.unlink()
            eliminados.append(str(bid))
        return eliminados

    @staticmethod
    def listar_respaldos(backup_dir: Optional[str | Path] = None) -> list[dict[str, Any]]:
        """Lista los respaldos registrados desde el más reciente al más antiguo."""
        directorio = obtener_directorio_respaldos(backup_dir)
        resultados: list[dict[str, Any]] = []
        for ruta in sorted(directorio.glob("*.manifest.json"), reverse=True):
            try:
                info = json.loads(ruta.read_text(encoding="utf-8"))
                archivo_json = info.get("archivoJson")
                info["disponible"] = bool(archivo_json and (directorio / archivo_json).exists())
                resultados.append(info)
            except Exception:
                continue
        resultados.sort(key=lambda r: r.get("creadoEn") or "", reverse=True)
        return resultados

    @classmethod
    def _cargar_manifiesto(cls, backup_id: str, backup_dir: Optional[str | Path] = None) -> tuple[Path, dict[str, Any]]:
        limpio = _validar_backup_id(backup_id)
        directorio = obtener_directorio_respaldos(backup_dir)
        ruta_manifiesto = directorio / f"{limpio}.manifest.json"
        if not ruta_manifiesto.exists():
            raise EntityNotFoundError(f"Respaldo '{limpio}' no encontrado")
        manifiesto = json.loads(ruta_manifiesto.read_text(encoding="utf-8"))
        return directorio, manifiesto

    @classmethod
    def verificar_integridad(
        cls,
        backup_id: str,
        backup_dir: Optional[str | Path] = None,
    ) -> dict[str, Any]:
        """Comprueba presencia física y hash SHA-256 del respaldo (y PRAGMA integrity_check si hay SQLite)."""
        directorio, manifiesto = cls._cargar_manifiesto(backup_id, backup_dir=backup_dir)
        archivo_json = directorio / str(manifiesto.get("archivoJson") or "")
        if not archivo_json.exists():
            raise EntityNotFoundError("El archivo de respaldo JSON no existe en disco")

        sha_actual_json = _sha256_archivo(archivo_json)
        json_valido = sha_actual_json == manifiesto.get("sha256Json")

        sqlite_integrity: Optional[str] = None
        sqlite_valido = True
        nombre_sqlite = manifiesto.get("archivoSqlite")
        if nombre_sqlite:
            archivo_sqlite = directorio / str(nombre_sqlite)
            if not archivo_sqlite.exists():
                sqlite_valido = False
                sqlite_integrity = "missing"
            else:
                sha_actual_sqlite = _sha256_archivo(archivo_sqlite)
                if sha_actual_sqlite != manifiesto.get("sha256Sqlite"):
                    sqlite_valido = False
                    sqlite_integrity = "checksum_mismatch"
                else:
                    conn = sqlite3.connect(str(archivo_sqlite))
                    try:
                        res = conn.execute("PRAGMA integrity_check").fetchone()
                        sqlite_integrity = str(res[0]) if res else "unknown"
                        sqlite_valido = sqlite_integrity == "ok"
                    finally:
                        conn.close()

        evidencias_valido = True
        nombre_ev = manifiesto.get("archivoEvidencias")
        if nombre_ev:
            archivo_ev = directorio / str(nombre_ev)
            evidencias_valido = archivo_ev.exists() and (_sha256_archivo(archivo_ev) == manifiesto.get("sha256Evidencias"))

        return {
            "backupId": manifiesto["backupId"],
            "valido": bool(json_valido and sqlite_valido and evidencias_valido),
            "jsonValido": json_valido,
            "sha256Esperado": manifiesto.get("sha256Json"),
            "sha256Actual": sha_actual_json,
            "sqliteValido": sqlite_valido,
            "sqliteIntegrity": sqlite_integrity,
            "evidenciasValido": evidencias_valido,
            "totalRegistros": manifiesto.get("totalRegistros", 0),
            "totalTablas": manifiesto.get("totalTablas", 0),
        }

    @staticmethod
    def _preparar_staging_evidencias(archivo_ev: Path, staging_dir: Path) -> int:
        """Valida seguridad del tar.gz (sin path traversal, symlinks ni dispositivos) y extrae en staging temporal."""
        staging_resolved = staging_dir.resolve()
        archivos = 0
        try:
            with tarfile.open(archivo_ev, "r:gz") as tar:
                for miembro in tar.getmembers():
                    nombre = (miembro.name or "").strip()
                    if not nombre:
                        continue
                    if miembro.issym() or miembro.islnk() or miembro.isdev() or miembro.ischr() or miembro.isblk() or miembro.isfifo():
                        raise BusinessValidationError(
                            f"El respaldo de evidencias contiene un elemento no permitido (enlace o dispositivo): '{nombre}'"
                        )
                    if nombre.startswith("/") or nombre.startswith("\\") or ".." in Path(nombre).parts:
                        raise BusinessValidationError(
                            f"Ruta insegura detectada dentro del respaldo de evidencias: '{nombre}'"
                        )
                    if miembro.isdir():
                        dir_obj = (staging_resolved / nombre).resolve()
                        if dir_obj != staging_resolved and staging_resolved not in dir_obj.parents:
                            raise BusinessValidationError("Ruta insegura detectada dentro del respaldo de evidencias")
                        dir_obj.mkdir(parents=True, exist_ok=True)
                        continue
                    if not miembro.isfile():
                        raise BusinessValidationError(
                            f"Tipo de entrada no soportado en el respaldo de evidencias: '{nombre}'"
                        )
                    objetivo = (staging_resolved / nombre).resolve()
                    if staging_resolved not in objetivo.parents:
                        raise BusinessValidationError("Ruta insegura detectada dentro del respaldo de evidencias")
                    objetivo.parent.mkdir(parents=True, exist_ok=True)
                    src_f = tar.extractfile(miembro)
                    if src_f is None:
                        raise BusinessValidationError(f"No se pudo leer el archivo de evidencia '{nombre}'")
                    objetivo.write_bytes(src_f.read())
                    archivos += 1
        except BusinessValidationError:
            raise
        except (tarfile.TarError, OSError, EOFError) as exc:
            raise BusinessValidationError(f"El archivo de evidencias está corrupto o no es un tar.gz válido: {exc}")
        return archivos

    @staticmethod
    def _sincronizar_secuencias_postgresql(db: Session) -> list[str]:
        """Sincroniza secuencias serial/identity en PostgreSQL sin silenciar errores."""
        secuencias_actualizadas: list[str] = []
        for tabla in Base.metadata.sorted_tables:
            pk_cols = list(tabla.primary_key.columns)
            if len(pk_cols) != 1 or not pk_cols[0].autoincrement:
                continue
            col_name = pk_cols[0].name
            try:
                seq_row = db.execute(
                    text("SELECT pg_get_serial_sequence(:tabla_nombre, :col_nombre)"),
                    {"tabla_nombre": tabla.name, "col_nombre": col_name},
                ).fetchone()
                seq_name = seq_row[0] if seq_row else None
                if not seq_name:
                    continue
                max_row = db.execute(
                    text(f'SELECT MAX("{col_name}") FROM "{tabla.name}"')
                ).fetchone()
                max_val = max_row[0] if max_row else None
                if max_val is None:
                    db.execute(
                        text("SELECT setval(:seq_name, 1, false)"),
                        {"seq_name": seq_name},
                    )
                else:
                    db.execute(
                        text("SELECT setval(:seq_name, :max_val, true)"),
                        {"seq_name": seq_name, "max_val": int(max_val)},
                    )
                secuencias_actualizadas.append(f"{tabla.name}.{col_name}:{seq_name}")
            except Exception as exc:
                raise BusinessValidationError(
                    f"Error al sincronizar la secuencia PostgreSQL de {tabla.name}.{col_name}: {exc}"
                ) from exc
        return secuencias_actualizadas

    @staticmethod
    def _reemplazar_directorio_evidencias(staging_dir: Path, destino_ev: Path) -> None:
        """Reemplaza el directorio de evidencias en etapas (respaldando el previo antes del cambio)."""
        destino_ev = destino_ev.resolve()
        destino_ev.parent.mkdir(parents=True, exist_ok=True)
        prev_backup = destino_ev.parent / f".{destino_ev.name}_prev_{uuid.uuid4().hex[:8]}"
        prev_movido = False
        try:
            if destino_ev.exists():
                shutil.move(str(destino_ev), str(prev_backup))
                prev_movido = True
            shutil.move(str(staging_dir), str(destino_ev))
        except Exception:
            if destino_ev.exists():
                shutil.rmtree(destino_ev, ignore_errors=True)
            if prev_movido and prev_backup.exists():
                shutil.move(str(prev_backup), str(destino_ev))
            raise
        else:
            from app.core.transactions import current_transaction, after_commit, after_rollback
            if current_transaction() is not None:
                def undo_swap():
                    if destino_ev.exists():
                        shutil.rmtree(destino_ev)
                    if prev_movido and prev_backup.exists():
                        shutil.move(str(prev_backup), str(destino_ev))
                after_rollback(undo_swap)
                after_commit(lambda: shutil.rmtree(prev_backup, ignore_errors=True))
            elif prev_movido and prev_backup.exists():
                shutil.rmtree(prev_backup, ignore_errors=True)

    @classmethod
    def restaurar_respaldo(
        cls,
        db: Session,
        backup_id: str,
        *,
        backup_dir: Optional[str | Path] = None,
        uploads_destino: Optional[str | Path] = None,
        crear_respaldo_previo: bool = True,
        responsable: str = "SYSTEM",
    ) -> dict[str, Any]:
        """Valida paquete completo, crea respaldo preventivo y restaura BD y evidencias en etapas seguras.

        Nota honesta de consistencia: la base de datos y el sistema de archivos no comparten una
        transacción atómica única; por eso se valida y prepara todo antes de mutar, se genera respaldo
        preventivo y se reemplazan evidencias mediante directorio temporal reversible.
        """
        directorio, manifiesto = cls._cargar_manifiesto(backup_id, backup_dir=backup_dir)
        bid = str(manifiesto.get("backupId") or backup_id)

        # 1. Validación completa de integridad y formato ANTES de modificar BD o archivos
        try:
            verif = cls.verificar_integridad(bid, backup_dir=directorio)
            if not verif["jsonValido"]:
                raise BusinessValidationError(
                    "El archivo de respaldo está corrupto o fue alterado (falló verificación SHA-256)"
                )
            archivo_json = directorio / str(manifiesto.get("archivoJson") or f"{bid}.json")
            try:
                paquete = json.loads(archivo_json.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError) as exc:
                raise BusinessValidationError(f"El archivo JSON del respaldo no es válido: {exc}")

            if not isinstance(paquete, dict) or not isinstance(paquete.get("tablas"), dict):
                raise BusinessValidationError("El formato del respaldo es inválido: falta el objeto 'tablas'")
            tablas_datos: dict[str, list[dict[str, Any]]] = paquete["tablas"]

            # Pre-deserializar y validar todas las filas ANTES de borrar o escribir en BD
            datos_preparados: list[tuple[Any, list[dict[str, Any]]]] = []
            for tabla in Base.metadata.sorted_tables:
                if tabla.name not in tablas_datos:
                    continue
                filas = tablas_datos[tabla.name]
                if not isinstance(filas, list):
                    raise BusinessValidationError(f"Formato inválido para la tabla '{tabla.name}' en el respaldo")
                cols = {c.name: c for c in tabla.columns}
                filas_tipadas: list[dict[str, Any]] = []
                for idx, fila in enumerate(filas):
                    if not isinstance(fila, dict):
                        raise BusinessValidationError(
                            f"Fila #{idx} inválida en tabla '{tabla.name}': se esperaba un objeto"
                        )
                    try:
                        filas_tipadas.append(
                            {
                                col: _deserializar_valor(val, cols[col])
                                for col, val in fila.items()
                                if col in cols
                            }
                        )
                    except Exception as exc:
                        raise BusinessValidationError(
                            f"Valor inválido en tabla '{tabla.name}' fila #{idx}: {exc}"
                        )
                datos_preparados.append((tabla, filas_tipadas))

            # Validar y extraer evidencias en directorio temporal staging ANTES de tocar BD
            staging_root: Optional[Path] = None
            staging_dir: Optional[Path] = None
            archivos_evidencia_preparados = 0
            debe_restaurar_evidencias = bool(uploads_destino is not None and manifiesto.get("archivoEvidencias"))
            if debe_restaurar_evidencias:
                if not verif.get("evidenciasValido"):
                    raise BusinessValidationError("El paquete de evidencias falló la verificación SHA-256")
                archivo_ev = directorio / str(manifiesto["archivoEvidencias"])
                destino_ev_parent = Path(uploads_destino).resolve().parent
                destino_ev_parent.mkdir(parents=True, exist_ok=True)
                staging_root = Path(tempfile.mkdtemp(prefix=".om_restore_stage_", dir=str(destino_ev_parent)))
                staging_dir = staging_root / "uploads"
                staging_dir.mkdir(parents=True, exist_ok=True)
                try:
                    archivos_evidencia_preparados = cls._preparar_staging_evidencias(archivo_ev, staging_dir)
                except Exception:
                    shutil.rmtree(staging_root, ignore_errors=True)
                    raise
        except Exception as exc:
            cls._registrar_ejecucion(
                directorio,
                "RESTAURAR_ERROR",
                {
                    "estado": "FALLIDO_VALIDACION",
                    "backupId": bid,
                    "responsable": responsable,
                    "error": str(exc),
                },
            )
            raise

        # 2. Crear respaldo preventivo recuperable antes de mutar la BD
        respaldo_previo_id: Optional[str] = None
        if crear_respaldo_previo:
            try:
                prev_info = cls.crear_respaldo(
                    db,
                    backup_dir=directorio,
                    uploads_dir=uploads_destino,
                    responsable=responsable,
                    nota=f"Respaldo preventivo automático previo a restaurar {bid}",
                )
                respaldo_previo_id = str(prev_info.get("backupId"))
            except Exception as exc:
                if staging_root is not None:
                    shutil.rmtree(staging_root, ignore_errors=True)
                cls._registrar_ejecucion(
                    directorio,
                    "RESTAURAR_ERROR",
                    {
                        "estado": "FALLIDO_RESPALDO_PREVIO",
                        "backupId": bid,
                        "responsable": responsable,
                        "error": str(exc),
                    },
                )
                raise BusinessValidationError(
                    f"No se pudo crear el respaldo preventivo antes de restaurar: {exc}"
                ) from exc

        # 3. Restaurar BD y secuencias dentro de una transacción con rollback ante cualquier fallo
        bind = db.get_bind()
        es_sqlite = bind is not None and bind.dialect.name == "sqlite"
        es_pg = bind is not None and bind.dialect.name == "postgresql"
        tablas_restauradas = 0
        registros_restaurados = 0
        secuencias_actualizadas: list[str] = []

        try:
            if es_sqlite:
                db.execute(text("PRAGMA defer_foreign_keys = ON"))

            for tabla in reversed(Base.metadata.sorted_tables):
                if tabla.name in tablas_datos:
                    db.execute(delete(tabla))

            for tabla, filas_tipadas in datos_preparados:
                tablas_restauradas += 1
                if filas_tipadas:
                    db.execute(tabla.insert(), filas_tipadas)
                    registros_restaurados += len(filas_tipadas)

            if es_pg:
                secuencias_actualizadas = cls._sincronizar_secuencias_postgresql(db)

            db.commit()
            db.expire_all()
        except Exception as exc:
            db.rollback()
            if staging_root is not None:
                shutil.rmtree(staging_root, ignore_errors=True)
            cls._registrar_ejecucion(
                directorio,
                "RESTAURAR_ERROR",
                {
                    "estado": "FALLIDO_BD_ROLLBACK",
                    "backupId": bid,
                    "respaldoPrevioId": respaldo_previo_id,
                    "responsable": responsable,
                    "error": str(exc),
                },
            )
            raise
        finally:
            if es_sqlite:
                try:
                    db.execute(text("PRAGMA foreign_keys = ON"))
                    db.commit()
                except Exception:
                    pass

        # 4. Reemplazo en etapas de evidencias (separado del commit de BD; no atómico BD+FS)
        archivos_evidencia_restaurados = 0
        if debe_restaurar_evidencias and staging_dir is not None and uploads_destino is not None:
            try:
                cls._reemplazar_directorio_evidencias(staging_dir, Path(uploads_destino))
                archivos_evidencia_restaurados = archivos_evidencia_preparados
            except Exception as exc:
                cls._registrar_ejecucion(
                    directorio,
                    "RESTAURAR_PARCIAL",
                    {
                        "estado": "BD_RESTAURADA_ARCHIVOS_FALLIDOS",
                        "backupId": bid,
                        "respaldoPrevioId": respaldo_previo_id,
                        "responsable": responsable,
                        "totalRegistros": registros_restaurados,
                        "totalArchivosEvidencia": 0,
                        "error": str(exc),
                    },
                )
                raise BusinessValidationError(
                    "La base de datos fue restaurada, pero falló el reemplazo de archivos de evidencia "
                    f"(se conservaron los archivos previos). Respaldo previo disponible: {respaldo_previo_id}. "
                    f"Detalle: {exc}"
                ) from exc
            finally:
                if staging_root is not None:
                    shutil.rmtree(staging_root, ignore_errors=True)
        elif staging_root is not None:
            shutil.rmtree(staging_root, ignore_errors=True)

        cls._registrar_ejecucion(
            directorio,
            "RESTAURAR",
            {
                "estado": "OK",
                "backupId": bid,
                "respaldoPrevioId": respaldo_previo_id,
                "responsable": responsable,
                "totalRegistros": registros_restaurados,
                "totalArchivosEvidencia": archivos_evidencia_restaurados,
            },
        )

        return {
            "backupId": bid,
            "estado": "COMPLETO",
            "restaurado": True,
            "respaldoPrevioId": respaldo_previo_id,
            "tablasRestauradas": tablas_restauradas,
            "registrosRestaurados": registros_restaurados,
            "secuenciasActualizadas": secuencias_actualizadas,
            "archivosEvidenciaRestaurados": archivos_evidencia_restaurados,
            "avisoConsistencia": (
                "La base de datos se restauró en transacción y las evidencias en etapa separada; "
                "no existe atomicidad única entre BD y sistema de archivos."
            ),
            "restauradoEn": datetime.now().isoformat(),
        }

    @staticmethod
    def restaurar_archivo_sqlite(origen_sqlite: str | Path, destino_sqlite: str | Path) -> dict[str, Any]:
        """Restaura una copia física SQLite verificando previamente PRAGMA integrity_check."""
        origen = Path(origen_sqlite)
        destino = Path(destino_sqlite)
        if not origen.exists():
            raise EntityNotFoundError(f"Archivo SQLite no encontrado: {origen}")

        check_conn = sqlite3.connect(str(origen))
        try:
            res = check_conn.execute("PRAGMA integrity_check").fetchone()
            if not res or str(res[0]) != "ok":
                raise BusinessValidationError("El archivo SQLite de respaldo falló PRAGMA integrity_check")
        finally:
            check_conn.close()

        destino.parent.mkdir(parents=True, exist_ok=True)
        src_conn = sqlite3.connect(str(origen))
        dst_conn = sqlite3.connect(str(destino))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()

        return {
            "restaurado": True,
            "origen": str(origen),
            "destino": str(destino),
        }
