import re
from datetime import date
from typing import Literal, Optional
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator, model_validator
from fastapi import APIRouter, Depends, File, Query, Response, UploadFile
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from sqlalchemy import func, or_
from app.core.authorization import CurrentUser, require_roles
from app.core.database import get_db
from app.core.exceptions import BusinessValidationError, ConflictError, EntityNotFoundError
from app.core.validaciones_ec import IntSinBool
from app.modules.herramientas.models import Herramienta
from app.modules.sistema.auditoria import registrar_auditoria
from app.shared.storage_service import storage_service

_CODIGO_HERRAMIENTA_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_PREFIJOS_RUTA_IMAGEN = ("/api/archivos/", "/static/uploads/", "http://", "https://")
_ESTADOS_CANTIDAD_CERO = {"DANADA", "BAJA", "FUERA_SERVICIO"}
_ALIAS_ESTADOS_HERRAMIENTA = {
    "OPERATIVA": ("OPERATIVA", "DISPONIBLE"),
    "DISPONIBLE": ("OPERATIVA", "DISPONIBLE"),
    "EN_MANTENIMIENTO": ("EN_MANTENIMIENTO", "MANTENIMIENTO"),
    "MANTENIMIENTO": ("EN_MANTENIMIENTO", "MANTENIMIENTO"),
    "BAJA": ("BAJA", "FUERA_SERVICIO"),
    "DANADA": ("DANADA", "FUERA_SERVICIO"),
    "FUERA_SERVICIO": ("BAJA", "DANADA", "FUERA_SERVICIO"),
}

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


def _validar_codigo_valor(v: str) -> str:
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


def _validar_nombre_valor(v: str) -> str:
    limpio = v.strip()
    if len(limpio) < 2:
        raise ValueError("El nombre de la herramienta debe tener al menos 2 caracteres")
    if len(limpio) > 150:
        raise ValueError("El nombre de la herramienta no puede superar 150 caracteres")
    return limpio


def _limpiar_texto_opcional(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    limpio = v.strip()
    return limpio or None


def _validar_ruta_imagen_valor(v: Optional[str]) -> Optional[str]:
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


class HerramientaInput(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    codigo: str = Field(min_length=1, max_length=60)
    nombre: str = Field(min_length=1, max_length=150)
    categoria: Optional[str] = Field(default="GENERAL", max_length=80)
    marca: Optional[str] = Field(default=None, max_length=100)
    modelo: Optional[str] = Field(default=None, max_length=100)
    numero_serie: Optional[str] = Field(default=None, max_length=100)
    cantidad: IntSinBool = Field(default=1, ge=0)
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
        return _validar_codigo_valor(v)

    @field_validator("nombre")
    @classmethod
    def validar_nombre(cls, v: str) -> str:
        return _validar_nombre_valor(v)

    @field_validator("marca", "modelo", "ubicacion", "numero_serie", "observaciones")
    @classmethod
    def limpiar_texto_opcional(cls, v: Optional[str]) -> Optional[str]:
        return _limpiar_texto_opcional(v)

    @field_validator("ruta_imagen")
    @classmethod
    def validar_ruta_imagen(cls, v: Optional[str]) -> Optional[str]:
        return _validar_ruta_imagen_valor(v)

    @model_validator(mode="after")
    def validar_cantidad_por_estado(self) -> "HerramientaInput":
        if self.estado not in _ESTADOS_CANTIDAD_CERO and self.cantidad < 1:
            raise ValueError(
                "La cantidad debe ser al menos 1 cuando la herramienta está operativa o en mantenimiento"
            )
        return self


class HerramientaUpdate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    codigo: Optional[str] = Field(default=None, min_length=1, max_length=60)
    nombre: Optional[str] = Field(default=None, min_length=1, max_length=150)
    categoria: Optional[str] = Field(default=None, max_length=80)
    marca: Optional[str] = Field(default=None, max_length=100)
    modelo: Optional[str] = Field(default=None, max_length=100)
    numero_serie: Optional[str] = Field(default=None, max_length=100)
    cantidad: Optional[IntSinBool] = Field(default=None, ge=0)
    estado: Optional[ESTADOS_HERRAMIENTA] = None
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
    def validar_codigo(cls, v: Optional[str]) -> Optional[str]:
        return _validar_codigo_valor(v) if v is not None else None

    @field_validator("nombre")
    @classmethod
    def validar_nombre(cls, v: Optional[str]) -> Optional[str]:
        return _validar_nombre_valor(v) if v is not None else None

    @field_validator("marca", "modelo", "ubicacion", "numero_serie", "observaciones")
    @classmethod
    def limpiar_texto_opcional(cls, v: Optional[str]) -> Optional[str]:
        return _limpiar_texto_opcional(v)

    @field_validator("ruta_imagen")
    @classmethod
    def validar_ruta_imagen(cls, v: Optional[str]) -> Optional[str]:
        return _validar_ruta_imagen_valor(v)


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
    response: Response,
    estado: Optional[str] = Query(default=None),
    categoria: Optional[str] = Query(default=None),
    ubicacion: Optional[str] = Query(default=None),
    q: Optional[str] = Query(default=None),
    offset: int = Query(default=0, ge=0),
    limit: Optional[int] = Query(default=None, ge=1, le=500),
    db: Session = Depends(get_db),
):
    query = db.query(Herramienta)
    if estado and estado.strip():
        estado_up = estado.strip().upper()
        equivalentes = _ALIAS_ESTADOS_HERRAMIENTA.get(estado_up)
        if equivalentes:
            query = query.filter(func.upper(Herramienta.estado).in_(equivalentes))
        else:
            query = query.filter(func.upper(Herramienta.estado) == estado_up)
    if categoria and categoria.strip():
        query = query.filter(func.lower(Herramienta.categoria) == categoria.strip().lower())
    if ubicacion and ubicacion.strip():
        query = query.filter(
            func.lower(func.coalesce(Herramienta.ubicacion, "")).contains(ubicacion.strip().lower())
        )
    if q and q.strip():
        term = q.strip().lower()
        query = query.filter(
            or_(
                func.lower(func.coalesce(Herramienta.codigo, "")).contains(term),
                func.lower(func.coalesce(Herramienta.nombre, "")).contains(term),
                func.lower(func.coalesce(Herramienta.marca, "")).contains(term),
                func.lower(func.coalesce(Herramienta.modelo, "")).contains(term),
                func.lower(func.coalesce(Herramienta.numero_serie, "")).contains(term),
                func.lower(func.coalesce(Herramienta.ubicacion, "")).contains(term),
                func.lower(func.coalesce(Herramienta.categoria, "")).contains(term),
            )
        )
    total = int(query.count())
    response.headers["X-Total-Count"] = str(total)
    query = query.order_by(Herramienta.nombre.asc(), Herramienta.id_herramienta.asc())
    if offset > 0:
        query = query.offset(offset)
    if limit is not None:
        query = query.limit(limit)
    return [h.to_dict() for h in query.all()]


@herramientas_router.get("/{id_herramienta}")
def obtener_herramienta(id_herramienta: int, db: Session = Depends(get_db)):
    h = db.get(Herramienta, id_herramienta)
    if not h:
        raise EntityNotFoundError("Herramienta", id_herramienta)
    return h.to_dict()


def guardar(db, payload, herramienta=None):
    es_nueva = herramienta is None
    data = payload.model_dump() if es_nueva else payload.model_dump(exclude_unset=True)

    if "codigo" in data:
        if data["codigo"] is None:
            raise BusinessValidationError("El código de herramienta es obligatorio")
        data["codigo"] = data["codigo"].strip().upper()
        if not data["codigo"]:
            raise BusinessValidationError("Código y nombre son obligatorios")
    if "nombre" in data:
        if data["nombre"] is None:
            raise BusinessValidationError("El nombre de la herramienta es obligatorio")
        data["nombre"] = data["nombre"].strip()
        if not data["nombre"]:
            raise BusinessValidationError("Código y nombre son obligatorios")
    if "categoria" in data:
        data["categoria"] = (data.get("categoria") or "GENERAL").strip() or "GENERAL"
    if "estado" in data and data["estado"] is None:
        raise BusinessValidationError("El estado de la herramienta no puede ser nulo")
    if "cantidad" in data and data["cantidad"] is None:
        raise BusinessValidationError("La cantidad de la herramienta no puede ser nula")

    if "codigo" in data:
        query = db.query(Herramienta).filter(func.upper(Herramienta.codigo) == data["codigo"])
        if herramienta:
            query = query.filter(Herramienta.id_herramienta != herramienta.id_herramienta)
        if query.first():
            raise ConflictError("El código de herramienta ya está registrado")

    estado_resultante = data.get("estado", herramienta.estado if herramienta else "OPERATIVA")
    cantidad_resultante = data.get("cantidad", herramienta.cantidad if herramienta else 1)
    if estado_resultante not in _ESTADOS_CANTIDAD_CERO and int(cantidad_resultante) < 1:
        raise BusinessValidationError(
            "La cantidad debe ser al menos 1 cuando la herramienta está operativa o en mantenimiento"
        )

    estado_previo = herramienta.estado if herramienta else None
    ruta_anterior = herramienta.ruta_imagen if herramienta else None
    h = herramienta or Herramienta()
    for key, value in data.items():
        setattr(h, key, value)
    actor = db.info.get("actor")
    if actor:
        h.actualizado_por = actor.id_usuario
    db.add(h)
    db.flush()

    if not es_nueva and ruta_anterior and ruta_anterior != h.ruta_imagen:
        otra_usa = (
            db.query(Herramienta.id_herramienta)
            .filter(
                Herramienta.ruta_imagen == ruta_anterior,
                Herramienta.id_herramienta != h.id_herramienta,
            )
            .first()
        )
        if not otra_usa:
            storage_service.eliminar_imagen(ruta_anterior)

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
def crear_herramienta(
    payload: HerramientaInput,
    db: Session = Depends(get_db),
    _: CurrentUser = Depends(require_roles("ADMIN")),
):
    return guardar(db, payload)


@herramientas_router.put("/{id_herramienta}")
def actualizar_herramienta(
    id_herramienta: int,
    payload: HerramientaUpdate,
    db: Session = Depends(get_db),
    _: CurrentUser = Depends(require_roles("ADMIN")),
):
    h = db.get(Herramienta, id_herramienta)
    if not h:
        raise EntityNotFoundError("Herramienta", id_herramienta)
    return guardar(db, payload, h)


@herramientas_router.patch("/{id_herramienta}")
def actualizar_herramienta_parcial(
    id_herramienta: int,
    payload: HerramientaUpdate,
    db: Session = Depends(get_db),
    _: CurrentUser = Depends(require_roles("ADMIN")),
):
    h = db.get(Herramienta, id_herramienta)
    if not h:
        raise EntityNotFoundError("Herramienta", id_herramienta)
    return guardar(db, payload, h)
