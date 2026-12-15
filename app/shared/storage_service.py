import hashlib
import hmac
import io
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Optional, Tuple
import requests
from fastapi import UploadFile
from PIL import Image, UnidentifiedImageError
from app.core.config import settings

logger = logging.getLogger("openauto.storage")

ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
ALLOWED_PDF_EXTENSIONS = {".pdf"}
MAX_FILE_SIZE = 5 * 1024 * 1024  # 5 MB
LOCAL_UPLOAD_ROOT = Path("static/uploads")
SIGNED_URL_DEFAULT_TTL = 900  # 15 minutos
Image.MAX_IMAGE_PIXELS = 25_000_000  # Protección contra decompression bombs

_PDF_HEADER_RE = re.compile(rb"^%PDF-(?:1\.[0-7]|2\.0)\b")
_PDF_OBJ_RE = re.compile(rb"\b\d+\s+\d+\s+obj\b")
_PDF_ROOT_RE = re.compile(rb"(/Type\s*/Catalog\b|/Root\s+\d+\s+\d+\s+R\b)")
_PDF_XREF_RE = re.compile(rb"(\bxref\b|/Type\s*/XRef\b)")
_PDF_DANGEROUS_RE = re.compile(rb"/(?:JavaScript|JS|Launch|SubmitForm|ImportData)\b")


def _validar_estructura_pdf(content: bytes) -> Tuple[bool, str]:
    """Valida estructura mínima real de un PDF (no solo prefijo %PDF-)."""
    trimmed = content.lstrip()
    if not _PDF_HEADER_RE.match(trimmed):
        return False, "Cabecera PDF inválida o versión no soportada"
    if len(trimmed) < 64:
        return False, "Archivo PDF incompleto o truncado"
    if not (_PDF_OBJ_RE.search(trimmed) and b"endobj" in trimmed):
        return False, "El archivo PDF carece de objetos válidos (obj/endobj)"
    if not _PDF_ROOT_RE.search(trimmed):
        return False, "El archivo PDF no contiene un catálogo raíz válido (/Catalog o /Root)"
    if not (_PDF_XREF_RE.search(trimmed) and b"startxref" in trimmed and b"%%EOF" in trimmed[-1024:]):
        return False, "El archivo PDF carece de tabla de referencias (xref/startxref/%%EOF)"
    if _PDF_DANGEROUS_RE.search(trimmed):
        return False, "El archivo PDF contiene acciones activas o scripts no permitidos"
    return True, "OK"


def _validar_imagen_pillow(content: bytes, expected_magic: str) -> Tuple[bool, str]:
    """Decodifica y verifica estructuralmente la imagen con Pillow (evita cabeceras falsas/corruptas)."""
    expected_pil = {
        "jpeg": "JPEG",
        "png": "PNG",
        "gif": "GIF",
        "webp": "WEBP",
    }.get(expected_magic)
    try:
        with Image.open(io.BytesIO(content)) as img:
            fmt = (img.format or "").upper()
            width, height = img.size
            if expected_pil and fmt != expected_pil:
                return False, "El formato real de la imagen no coincide con la extensión"
            if width <= 0 or height <= 0:
                return False, "La imagen no tiene dimensiones válidas"
            if fmt == "PNG":
                if b"IHDR" not in content or b"IDAT" not in content or b"IEND" not in content:
                    return False, "La imagen PNG está incompleta o truncada"
            else:
                img.load()
        return True, "OK"
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, SyntaxError, ValueError):
        return False, "La imagen está dañada o su contenido binario no es decodificable"


def _detectar_tipo_magic(content: bytes) -> Optional[str]:
    """Valida la firma binaria real (magic bytes) del archivo."""
    if not content:
        return None
    if content.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "webp"
    if content.lstrip().startswith(b"%PDF-"):
        return "pdf"
    return None


def _media_type_para_ruta(ruta: str) -> str:
    ext = os.path.splitext(ruta.lower())[1]
    return {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".gif": "image/gif",
        ".webp": "image/webp",
        ".pdf": "application/pdf",
    }.get(ext, "application/octet-stream")


class StorageService:
    """
    Servicio de almacenamiento privado para evidencias, firmas, perfiles y comprobantes.
    - Valida extensión, tamaño real y magic bytes (imágenes y opcionalmente PDF).
    - En Supabase Storage mantiene el bucket privado y genera URLs firmadas.
    - En almacenamiento local guarda en `static/uploads/<carpeta>` y sirve vía
      endpoint protegido (`/api/archivos/<ruta>` con JWT o firma HMAC temporal).
    """

    def _base_url(self) -> str:
        url = (settings.SUPABASE_URL or "").strip()
        return url[:-1] if url.endswith("/") else url

    def _auth_key(self) -> str:
        srk = (settings.SUPABASE_SERVICE_ROLE_KEY or "").strip()
        return srk if srk else (settings.SUPABASE_ANON_KEY or "").strip()

    def _supabase_configured(self) -> bool:
        return bool(self._base_url() and self._auth_key())

    def leer_contenido_limitado(self, file: UploadFile, max_bytes: int = MAX_FILE_SIZE) -> bytes:
        """Lee el stream en bloques evitando agotar memoria si el archivo supera el límite."""
        chunks: list[bytes] = []
        total = 0
        file.file.seek(0)
        while True:
            chunk = file.file.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                from app.core.exceptions import BusinessValidationError
                raise BusinessValidationError("El archivo no puede ser mayor a 5MB")
            chunks.append(chunk)
        return b"".join(chunks)

    def validar_imagen(
        self,
        file: UploadFile,
        content: bytes,
        allow_pdf: bool = False,
    ) -> Tuple[bool, str]:
        if not content:
            return False, "El archivo está vacío"
        if len(content) > MAX_FILE_SIZE:
            return False, "El archivo no puede ser mayor a 5MB"
        filename = file.filename or ""
        ext = os.path.splitext(filename.lower())[1]
        allowed_ext = ALLOWED_EXTENSIONS | (ALLOWED_PDF_EXTENSIONS if allow_pdf else set())
        if ext not in allowed_ext:
            if allow_pdf:
                return False, "El archivo debe ser una imagen (jpg, png, gif, webp) o PDF"
            return False, "El archivo debe ser una imagen (jpg, png, gif, webp)"

        magic = _detectar_tipo_magic(content)
        expected_magic = {
            ".jpg": "jpeg",
            ".jpeg": "jpeg",
            ".png": "png",
            ".gif": "gif",
            ".webp": "webp",
            ".pdf": "pdf",
        }.get(ext)
        if magic is None or magic != expected_magic:
            if allow_pdf:
                return False, "El contenido binario del archivo no coincide con una imagen o PDF válido"
            return False, "El contenido binario del archivo no corresponde a una imagen válida"

        if magic == "pdf":
            return _validar_estructura_pdf(content)
        return _validar_imagen_pillow(content, expected_magic)

    def firmar_ruta(self, ruta: str, ttl_seconds: int = SIGNED_URL_DEFAULT_TTL) -> str:
        """Genera una URL firmada temporalmente con HMAC-SHA256 para acceso controlado."""
        limpia = self.normalizar_ruta_relativa(ruta)
        exp = int(time.time()) + max(30, int(ttl_seconds))
        sig = hmac.new(
            settings.JWT_SECRET.encode("utf-8"),
            f"{limpia}:{exp}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return f"/api/archivos/{limpia}?exp={exp}&sig={sig}"

    def verificar_firma(self, ruta: str, exp: Optional[int], sig: Optional[str]) -> bool:
        if not exp or not sig:
            return False
        if int(exp) < int(time.time()):
            return False
        limpia = self.normalizar_ruta_relativa(ruta)
        esperada = hmac.new(
            settings.JWT_SECRET.encode("utf-8"),
            f"{limpia}:{int(exp)}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(esperada, str(sig))

    def normalizar_ruta_relativa(self, ruta_o_url: str) -> str:
        limpia = (ruta_o_url or "").strip().split("?", 1)[0]
        for pref in ("/api/archivos/", "api/archivos/", "/static/uploads/", "static/uploads/"):
            if limpia.startswith(pref):
                limpia = limpia[len(pref):]
                break
        return limpia.lstrip("/")

    def resolver_archivo_local(self, ruta_relativa: str) -> Optional[Path]:
        """Resuelve una ruta dentro de LOCAL_UPLOAD_ROOT previniendo path traversal."""
        limpia = self.normalizar_ruta_relativa(ruta_relativa)
        if not limpia or ".." in Path(limpia).parts:
            return None
        base = LOCAL_UPLOAD_ROOT.resolve()
        destino = (base / limpia).resolve()
        try:
            destino.relative_to(base)
        except ValueError:
            return None
        return destino if destino.is_file() else None

    def media_type(self, ruta: str) -> str:
        return _media_type_para_ruta(ruta)

    def _ensure_bucket(self) -> None:
        if not self._supabase_configured():
            return
        bucket = settings.SUPABASE_BUCKET
        auth_key = self._auth_key()
        headers = {
            "Authorization": f"Bearer {auth_key}",
            "apikey": auth_key,
            "Content-Type": "application/json",
        }
        try:
            r = requests.get(
                f"{self._base_url()}/storage/v1/bucket/{bucket}",
                headers=headers,
                timeout=10,
            )
            if r.ok:
                requests.put(
                    f"{self._base_url()}/storage/v1/bucket/{bucket}",
                    headers=headers,
                    json={"public": False, "file_size_limit": MAX_FILE_SIZE},
                    timeout=10,
                )
                return
            requests.post(
                f"{self._base_url()}/storage/v1/bucket",
                headers=headers,
                json={
                    "id": bucket,
                    "name": bucket,
                    "public": False,
                    "file_size_limit": MAX_FILE_SIZE,
                },
                timeout=10,
            )
        except Exception as exc:
            logger.warning("[SUPABASE] ensure_bucket warning: %s", exc)

    def subir_archivo(self, file: UploadFile, content: bytes, carpeta: str) -> str:
        original_name = os.path.basename(file.filename or "archivo.jpg")
        sanitized = re.sub(r"[^a-zA-Z0-9.-]", "_", original_name)
        nombre_archivo = f"{uuid.uuid4()}_{sanitized}"
        carpeta_limpia = carpeta.strip("/")
        ruta = f"{carpeta_limpia}/{nombre_archivo}" if carpeta_limpia else nombre_archivo

        if self._supabase_configured():
            self._ensure_bucket()
            bucket = settings.SUPABASE_BUCKET
            auth_key = self._auth_key()
            upload_url = f"{self._base_url()}/storage/v1/object/{bucket}/{ruta}"
            content_type = _media_type_para_ruta(nombre_archivo)
            resp = requests.post(
                upload_url,
                data=content,
                headers={
                    "Authorization": f"Bearer {auth_key}",
                    "apikey": auth_key,
                    "Content-Type": content_type,
                    "x-upsert": "true",
                },
                timeout=30,
            )
            if not resp.ok:
                raise RuntimeError(f"Error de Supabase {resp.status_code}: {resp.text}")
            # Devolver ruta privada administrada por el backend
            from app.core.transactions import after_rollback
            after_rollback(lambda: self._eliminar_imagen_ahora(f"/api/archivos/{ruta}"))
            return f"/api/archivos/{ruta}"

        # Almacenamiento local privado en static/uploads/ (servido por /api/archivos/{ruta})
        dest_dir = LOCAL_UPLOAD_ROOT / carpeta_limpia
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = dest_dir / nombre_archivo
        dest_path.write_bytes(content)
        from app.core.transactions import after_rollback
        after_rollback(lambda: dest_path.unlink(missing_ok=True))
        return f"/api/archivos/{ruta}"

    def obtener_url_firmada_supabase(self, ruta_relativa: str, expires_in: int = SIGNED_URL_DEFAULT_TTL) -> Optional[str]:
        if not self._supabase_configured():
            return None
        bucket = settings.SUPABASE_BUCKET
        auth_key = self._auth_key()
        limpia = self.normalizar_ruta_relativa(ruta_relativa)
        try:
            resp = requests.post(
                f"{self._base_url()}/storage/v1/object/sign/{bucket}/{limpia}",
                json={"expiresIn": expires_in},
                headers={
                    "Authorization": f"Bearer {auth_key}",
                    "apikey": auth_key,
                    "Content-Type": "application/json",
                },
                timeout=10,
            )
            if resp.ok:
                signed = resp.json().get("signedURL") or resp.json().get("signedUrl")
                if signed:
                    return f"{self._base_url()}/storage/v1{signed}" if signed.startswith("/") else signed
        except Exception as exc:
            logger.warning("[SUPABASE] No se pudo firmar archivo: %s", exc)
        return None

    def subir_imagen_usuario(self, file: UploadFile, content: bytes) -> str:
        return self.subir_archivo(file, content, "usuarios/perfil/")

    def subir_imagen_vehiculo(self, file: UploadFile, content: bytes) -> str:
        return self.subir_archivo(file, content, "vehiculos/perfil/")

    def subir_imagen_producto(self, file: UploadFile, content: bytes) -> str:
        return self.subir_archivo(file, content, "productos/imagen/")

    def ensure_bucket(self) -> None:
        self._ensure_bucket()

    def upload_file(
        self,
        file: UploadFile,
        carpeta: str,
        prefix: str = "",
        allow_pdf: bool = False,
    ) -> str:
        content = self.leer_contenido_limitado(file, MAX_FILE_SIZE)
        valid, message = self.validar_imagen(file, content, allow_pdf=allow_pdf)
        if not valid:
            from app.core.exceptions import BusinessValidationError
            raise BusinessValidationError(message)
        folder = carpeta.strip("/") + "/"
        return self.subir_archivo(file, content, folder)

    def delete_file(self, url_imagen: str) -> None:
        self.eliminar_imagen(url_imagen)

    def eliminar_imagen(self, url_imagen: str) -> None:
        from app.core.transactions import after_commit
        after_commit(lambda: self._eliminar_imagen_ahora(url_imagen))

    def _eliminar_imagen_ahora(self, url_imagen: str) -> None:
        if not url_imagen or not url_imagen.strip():
            return
        if not url_imagen.startswith("http"):
            archivo_local = self.resolver_archivo_local(url_imagen)
            if archivo_local:
                try:
                    archivo_local.unlink(missing_ok=True)
                except Exception as exc:
                    logger.warning("[LOCAL] No se pudo eliminar archivo local: %s", exc)
            if not self._supabase_configured():
                return
        if not self._supabase_configured():
            return
        try:
            bucket = settings.SUPABASE_BUCKET
            token = f"/object/public/{bucket}/"
            idx = url_imagen.find(token)
            if idx != -1:
                ruta = url_imagen[idx + len(token):]
            else:
                ruta = self.normalizar_ruta_relativa(url_imagen)
            delete_url = f"{self._base_url()}/storage/v1/object/{bucket}/{ruta}"
            auth_key = self._auth_key()
            requests.delete(
                delete_url,
                headers={
                    "Authorization": f"Bearer {auth_key}",
                    "apikey": auth_key,
                },
                timeout=10,
            )
        except Exception as exc:
            logger.warning("[SUPABASE] No se pudo eliminar imagen anterior: %s", exc)


storage_service = StorageService()
