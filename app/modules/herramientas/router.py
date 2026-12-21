import re
from datetime import date
from typing import Literal, Optional
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator
from fastapi import APIRouter, Depends, File, Query, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from sqlalchemy import func
from app.core.database import get_db
from app.core.exceptions import ConflictError, EntityNotFoundError
from app.core.validaciones_ec import IntSinBool
from app.modules.herramientas.models import Herramienta
from app.modules.sistema.auditoria import registrar_auditoria
from app.shared.storage_service import storage_service

_CODIGO_HERRAMIENTA_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_PREFIJOS_RUTA_IMAGEN = ("/api/archivos/", "/static/uploads/", "http://", "https://")

ESTADOS_HERRAMIENTA = Literal[
    "OPERATIVA",
    "EN_MANTENIMIENTO",
    "DANADA",
    "BAJA",
    # Retrocompatibilidad con estados previos
    "DISPONIBLE",
    "MANTENIMIENTO",
    "FUERA_SERVICIO",
]


class HerramientaInput(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    codigo: str = Field(min_length=1, max_length=60)
    nombre: str = Field(min_length=1, max_length=150)
    categoria: Optional[str] = Field(default="GENERAL", max_length=80)
    marca: Optional[str] = Field(default=None, max_length=100)
    modelo: Optional[str] = Field(default=None, max_length=100)
    numero_serie: Optional[str] = Field(default=None, max_length=100)
    cantidad: IntSinBool = Field(default=1, ge=1)
    estado: ESTADOS_HERRAMIENTA = "OPERATIVA"
    ubicacion: Optional[str] = Field(default=None, max_length=150)
    fecha_adquisicion: Optional[date] = None
    observaciones: Optional[str] = Field(default=None, max_length=1500)
    ruta_imagen: Optional[str] = Field(
        default=None,
        max_length=500,
        validation_alias=AliasChoices("ruta_imagen", "rutaImagen"),
    )

    @field_validator("codigo")
    @classmethod
    def validar_codigo(cls, v: str) -> str:
        limpio = v.strip()
        if not limpio:
            raise ValueError("El código de herramienta no puede estar vacío")
        if len(limpio) > 60:
            raise ValueError("El código de herramienta no puede superar 60 caracteres")
        if not _CODIGO_HERRAMIENTA_RE.match(limpio):
            raise ValueError(
                "El código de herramienta solo puede contener letras, números, guion (-), punto (.) o guion bajo (_)"
            )
        return limpio

    @field_validator("nombre")
    @classmethod
    def validar_nombre(cls, v: str) -> str:
        limpio = v.strip()
        if len(limpio) < 2:
            raise ValueError("El nombre de la herramienta debe tener al menos 2 caracteres")
        if len(limpio) > 150:
            raise ValueError("El nombre de la herramienta no puede superar 150 caracteres")
        return limpio

    @field_validator("marca", "modelo", "ubicacion", "numero_serie", "observaciones")
    @classmethod
    def limpiar_texto_opcional(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        limpio = v.strip()
        return limpio or None

    @field_validator("ruta_imagen")
    @classmethod
    def validar_ruta_imagen(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        limpio = v.strip()
        if not limpio:
            return None
        if not limpio.startswith(_PREFIJOS_RUTA_IMAGEN):
            raise ValueError(
                "La ruta de imagen debe comenzar con /api/archivos/, /static/uploads/, http:// o https://"
            )
        return limpio


herramientas_router = APIRouter(prefix="/api/herramientas", tags=["Herramientas"])


@herramientas_router.post("/upload")
def subir_imagen_herramienta(
    archivo: Optional[UploadFile] = File(default=None),
    file: Optional[UploadFile] = File(default=None),
):
    up = archivo or file
    if not up or not up.filename:
        return JSONResponse(status_code=400, content={"error": "El archivo está vacío"})
    url = storage_service.upload_file(up, "herramientas", "herramienta")
    return {"url": url}


@herramientas_router.get("")
@herramientas_router.get("/", include_in_schema=False)
def listar_herramientas(
    estado: Optional[str] = Query(default=None),
    categoria: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
):
    q = db.query(Herramienta)
    if estado:
        q = q.filter(func.upper(Herramienta.estado) == estado.strip().upper())
    if categoria:
        q = q.filter(func.lower(Herramienta.categoria) == categoria.strip().lower())
    return [h.to_dict() for h in q.order_by(Herramienta.nombre).all()]


@herramientas_router.get("/{id_herramienta}")
def obtener_herramienta(id_herramienta: int, db: Session = Depends(get_db)):
    h = db.get(Herramienta, id_herramienta)
    if not h:
        raise EntityNotFoundError("Herramienta", id_herramienta)
    return h.to_dict()


def guardar(db, payload, herramienta=None):
    from app.core.exceptions import BusinessValidationError
    data = payload.model_dump()
    data["codigo"] = data["codigo"].strip().upper()
    data["nombre"] = data["nombre"].strip()
    data["categoria"] = (data.get("categoria") or "GENERAL").strip() or "GENERAL"
    if not data["codigo"] or not data["nombre"]:
        raise BusinessValidationError("Código y nombre son obligatorios")
    query = db.query(Herramienta).filter(func.upper(Herramienta.codigo) == data["codigo"])
    if herramienta:
        query = query.filter(Herramienta.id_herramienta != herramienta.id_herramienta)
    if query.first():
        raise ConflictError("El código de herramienta ya está registrado")
    es_nueva = herramienta is None
    estado_previo = herramienta.estado if herramienta else None
    h = herramienta or Herramienta()
    for key, value in data.items():
        setattr(h, key, value)
    actor = db.info.get("actor")
    if actor:
        h.actualizado_por = actor.id_usuario
    db.add(h)
    db.flush()
    marca_modelo = " / ".join(part for part in (h.marca, h.modelo) if part)
    info_modelo = f" [{marca_modelo}]" if marca_modelo else ""
    registrar_auditoria(
        db,
        actor.id_usuario if actor else None,
        "HERRAMIENTA_CREADA" if es_nueva else "HERRAMIENTA_ACTUALIZADA",
        "Herramienta",
        h.id_herramienta,
        f"{h.codigo} - {h.nombre}{info_modelo} (cant={h.cantidad}, estado={estado_previo or 'NUEVA'}->{h.estado})",
    )
    db.commit()
    db.refresh(h)
    return h.to_dict()


@herramientas_router.post("", status_code=201)
@herramientas_router.post("/", status_code=201, include_in_schema=False)
def crear_herramienta(payload: HerramientaInput, db: Session = Depends(get_db)):
    return guardar(db, payload)


@herramientas_router.put("/{id_herramienta}")
def actualizar_herramienta(id_herramienta: int, payload: HerramientaInput, db: Session = Depends(get_db)):
    h = db.get(Herramienta, id_herramienta)
    if not h:
        raise EntityNotFoundError("Herramienta", id_herramienta)
    return guardar(db, payload, h)
