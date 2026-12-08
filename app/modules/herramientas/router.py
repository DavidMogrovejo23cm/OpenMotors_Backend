from datetime import date
from typing import Literal, Optional
from pydantic import BaseModel, ConfigDict, Field
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session
from sqlalchemy import func
from app.core.database import get_db
from app.core.exceptions import ConflictError, EntityNotFoundError
from app.core.validaciones_ec import IntSinBool
from app.modules.herramientas.models import Herramienta
from app.modules.sistema.auditoria import registrar_auditoria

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
    numero_serie: Optional[str] = Field(default=None, max_length=100)
    cantidad: IntSinBool = Field(default=1, ge=1)
    estado: ESTADOS_HERRAMIENTA = "OPERATIVA"
    ubicacion: Optional[str] = Field(default=None, max_length=150)
    fecha_adquisicion: Optional[date] = None
    observaciones: Optional[str] = Field(default=None, max_length=1500)


herramientas_router = APIRouter(prefix="/api/herramientas", tags=["Herramientas"])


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
    registrar_auditoria(
        db,
        actor.id_usuario if actor else None,
        "HERRAMIENTA_CREADA" if es_nueva else "HERRAMIENTA_ACTUALIZADA",
        "Herramienta",
        h.id_herramienta,
        f"{h.codigo} - {h.nombre} (cant={h.cantidad}, estado={estado_previo or 'NUEVA'}->{h.estado})",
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
