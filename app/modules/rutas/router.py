from app.core.access_scope import scoped_query
from typing import Optional
from pydantic import BaseModel, ConfigDict, Field, AliasChoices
from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.validaciones_ec import FloatSinBool, IntSinBool
from app.core.exceptions import EntityNotFoundError
from app.modules.rutas.models import Ruta


class RutaCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore", str_strip_whitespace=True)

    id_usuario: IntSinBool = Field(..., ge=1, validation_alias=AliasChoices("id_usuario", "idUsuario"))
    nombre_ruta: str = Field(..., min_length=1, max_length=150, validation_alias=AliasChoices("nombre_ruta", "nombreRuta"))
    descripcion: Optional[str] = None
    origen_lat: FloatSinBool = Field(default=0.0, ge=-90, le=90, allow_inf_nan=False, validation_alias=AliasChoices("origen_lat", "origenLat"))
    origen_lng: FloatSinBool = Field(default=0.0, ge=-180, le=180, allow_inf_nan=False, validation_alias=AliasChoices("origen_lng", "origenLng"))
    destino_lat: FloatSinBool = Field(default=0.0, ge=-90, le=90, allow_inf_nan=False, validation_alias=AliasChoices("destino_lat", "destinoLat"))
    destino_lng: FloatSinBool = Field(default=0.0, ge=-180, le=180, allow_inf_nan=False, validation_alias=AliasChoices("destino_lng", "destinoLng"))
    distancia_km: FloatSinBool = Field(default=0.0, ge=0, allow_inf_nan=False, validation_alias=AliasChoices("distancia_km", "distanciaKm"))
    duracion_minutos: IntSinBool = Field(default=0, ge=0, validation_alias=AliasChoices("duracion_minutos", "duracionMinutos"))


class RutaUpdate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore", str_strip_whitespace=True)

    id_usuario: Optional[IntSinBool] = Field(default=None, ge=1, validation_alias=AliasChoices("id_usuario", "idUsuario"))
    nombre_ruta: Optional[str] = Field(default=None, min_length=1, max_length=150, validation_alias=AliasChoices("nombre_ruta", "nombreRuta"))
    descripcion: Optional[str] = None
    origen_lat: Optional[FloatSinBool] = Field(default=None, ge=-90, le=90, allow_inf_nan=False, validation_alias=AliasChoices("origen_lat", "origenLat"))
    origen_lng: Optional[FloatSinBool] = Field(default=None, ge=-180, le=180, allow_inf_nan=False, validation_alias=AliasChoices("origen_lng", "origenLng"))
    destino_lat: Optional[FloatSinBool] = Field(default=None, ge=-90, le=90, allow_inf_nan=False, validation_alias=AliasChoices("destino_lat", "destinoLat"))
    destino_lng: Optional[FloatSinBool] = Field(default=None, ge=-180, le=180, allow_inf_nan=False, validation_alias=AliasChoices("destino_lng", "destinoLng"))
    distancia_km: Optional[FloatSinBool] = Field(default=None, ge=0, allow_inf_nan=False, validation_alias=AliasChoices("distancia_km", "distanciaKm"))
    duracion_minutos: Optional[IntSinBool] = Field(default=None, ge=0, validation_alias=AliasChoices("duracion_minutos", "duracionMinutos"))


rutas_router = APIRouter(prefix="/api/rutas", tags=["Rutas GPS"])


@rutas_router.get("")
@rutas_router.get("/", include_in_schema=False)
def listar_todas_rutas(db: Session = Depends(get_db)):
    rutas = scoped_query(db, Ruta).order_by(Ruta.id_ruta.desc()).all()
    return [r.to_dict() for r in rutas]


@rutas_router.post("", status_code=status.HTTP_201_CREATED)
@rutas_router.post("/", status_code=status.HTTP_201_CREATED, include_in_schema=False)
def crear_ruta(payload: RutaCreate, db: Session = Depends(get_db)):
    nueva = Ruta(
        id_usuario=payload.id_usuario,
        nombre_ruta=payload.nombre_ruta.strip(),
        descripcion=payload.descripcion,
        origen_lat=payload.origen_lat,
        origen_lng=payload.origen_lng,
        destino_lat=payload.destino_lat,
        destino_lng=payload.destino_lng,
        distancia_km=payload.distancia_km,
        duracion_minutos=payload.duracion_minutos,
    )
    db.add(nueva)
    db.commit()
    db.refresh(nueva)
    return nueva.to_dict()


@rutas_router.get("/usuario/{id_usuario}")
def listar_rutas_por_usuario(id_usuario: int, db: Session = Depends(get_db)):
    rutas = scoped_query(db, Ruta).filter(Ruta.id_usuario == id_usuario).order_by(Ruta.id_ruta.desc()).all()
    return [r.to_dict() for r in rutas]


@rutas_router.get("/{id_ruta}")
def obtener_ruta(id_ruta: int, db: Session = Depends(get_db)):
    r = scoped_query(db, Ruta).filter(Ruta.id_ruta == id_ruta).first()
    if not r:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    return r.to_dict()


@rutas_router.put("/{id_ruta}")
def actualizar_ruta(id_ruta: int, payload: RutaUpdate, db: Session = Depends(get_db)):
    r = scoped_query(db, Ruta).filter(Ruta.id_ruta == id_ruta).first()
    if not r:
        raise EntityNotFoundError("Ruta", id_ruta)
    if payload.nombre_ruta is not None:
        r.nombre_ruta = payload.nombre_ruta.strip()
    if payload.descripcion is not None:
        r.descripcion = payload.descripcion
    if payload.origen_lat is not None:
        r.origen_lat = payload.origen_lat
    if payload.origen_lng is not None:
        r.origen_lng = payload.origen_lng
    if payload.destino_lat is not None:
        r.destino_lat = payload.destino_lat
    if payload.destino_lng is not None:
        r.destino_lng = payload.destino_lng
    if payload.distancia_km is not None:
        r.distancia_km = payload.distancia_km
    if payload.duracion_minutos is not None:
        r.duracion_minutos = payload.duracion_minutos

    db.commit()
    db.refresh(r)
    return r.to_dict()


@rutas_router.delete("/{id_ruta}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_ruta(id_ruta: int, db: Session = Depends(get_db)):
    r = scoped_query(db, Ruta).filter(Ruta.id_ruta == id_ruta).first()
    if r:
        db.delete(r)
        db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)

