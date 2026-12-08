from app.core.access_scope import scoped_query
from typing import Optional, List, Tuple
from pydantic import BaseModel, ConfigDict, Field, AliasChoices, field_validator
from fastapi import APIRouter, Depends, BackgroundTasks
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.validaciones_ec import IntSinBool, validar_correo_estricto
from app.modules.usuarios.models import Usuario
from app.modules.roles.models import UsuarioRol
from app.shared.email_service import email_service

ofertas_router = APIRouter(prefix="/api/ofertas", tags=["Ofertas y Marketing"])


class OfertaIndividualRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore", str_strip_whitespace=True)

    correo: Optional[str] = None
    nombre: Optional[str] = "Cliente"
    titulo: str = Field(default="¡Promoción Especial Open Auto!", min_length=1, max_length=200, validation_alias=AliasChoices("titulo", "asunto"))
    mensaje: str = Field(..., min_length=1, max_length=10000)
    roles: Optional[List[IntSinBool]] = None
    descuento: Optional[str] = None
    validez: Optional[str] = None
    imagenUrl: Optional[str] = Field(default=None, validation_alias=AliasChoices("imagenUrl", "imagen_url"))

    @field_validator("correo")
    @classmethod
    def validar_correo(cls, value):
        return validar_correo_estricto(value) if value is not None else None


class OfertaMasivaRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore", str_strip_whitespace=True)

    titulo: str = Field(default="¡Oferta Exclusiva Open Auto!", min_length=1, max_length=200, validation_alias=AliasChoices("titulo", "asunto"))
    mensaje: str = Field(..., min_length=1, max_length=10000)
    roles: Optional[List[IntSinBool]] = None
    descuento: Optional[str] = None
    validez: Optional[str] = None
    imagenUrl: Optional[str] = Field(default=None, validation_alias=AliasChoices("imagenUrl", "imagen_url"))
    correos: Optional[List[str]] = None
    idsUsuarios: Optional[List[int]] = Field(
        default=None, validation_alias=AliasChoices("idsUsuarios", "ids_usuarios")
    )
    soloClientes: Optional[bool] = Field(default=True, validation_alias=AliasChoices("soloClientes", "solo_clientes"))

    @field_validator("correos")
    @classmethod
    def validar_correos(cls, values):
        return [validar_correo_estricto(value) for value in values] if values is not None else None


def _enviar_lote_en_segundo_plano(destinatarios: List[Tuple[str, str]], payload: OfertaMasivaRequest) -> None:
    for correo, nombre in destinatarios:
        try:
            email_service.enviar_correo_oferta(
                destinatario=correo,
                nombre_cliente=nombre,
                titulo=payload.titulo,
                mensaje=payload.mensaje,
                descuento=payload.descuento,
                validez=payload.validez,
            )
        except Exception:
            pass


@ofertas_router.post("/enviar")
def enviar_oferta_individual(payload: OfertaIndividualRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    if payload.correo is None:
        return enviar_oferta_masiva(OfertaMasivaRequest(**payload.model_dump(exclude={"correo", "nombre"})), background_tasks, db)
    background_tasks.add_task(
        email_service.enviar_correo_oferta,
        destinatario=payload.correo.strip(),
        nombre_cliente=payload.nombre or "Cliente",
        titulo=payload.titulo or "¡Promoción Especial Open Auto!",
        mensaje=payload.mensaje,
        descuento=payload.descuento,
        validez=payload.validez,
    )
    return {
        "mensaje": f"Oferta programada para envío en segundo plano a {payload.correo}",
        "enviados": 0,
        "programados": 1,
        "total": 1,
    }


@ofertas_router.post("/enviar-emails")
def enviar_oferta_masiva(
    payload: OfertaMasivaRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    destinatarios: List[Tuple[str, str]] = []

    if payload.correos:
        for c in payload.correos:
            if c and c.strip():
                destinatarios.append((c.strip(), "Cliente"))
    elif payload.idsUsuarios:
        usuarios = scoped_query(db, Usuario).filter(Usuario.id_usuario.in_(payload.idsUsuarios)).all()
        for u in usuarios:
            if u.correo:
                destinatarios.append((u.correo, u.nombre_completo))
    else:
        if payload.soloClientes:
            rels = db.query(UsuarioRol).filter(UsuarioRol.id_rol.in_(payload.roles if payload.roles is not None else [2]), UsuarioRol.estado == 1).all()
            ids = [r.id_usuario for r in rels]
            usuarios = scoped_query(db, Usuario).filter(Usuario.id_usuario.in_(ids)).all() if ids else []
        else:
            usuarios = scoped_query(db, Usuario).all()

        for u in usuarios:
            if u.correo:
                destinatarios.append((u.correo, u.nombre_completo))

    destinatarios = list(dict.fromkeys(destinatarios))
    background_tasks.add_task(_enviar_lote_en_segundo_plano, destinatarios, payload)

    return {
        "mensaje": f"Campaña enviada a cola en segundo plano para {len(destinatarios)} destinatarios",
        "enviados": 0,
        "programados": len(destinatarios),
        "total": len(destinatarios),
        "totalDestinatarios": len(destinatarios),
    }

