from typing import Optional
from pydantic import BaseModel, ConfigDict, Field, AliasChoices
from app.core.validaciones_ec import IntSinBool


class ParametroUpdate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    intervalo_km: IntSinBool = Field(..., gt=0, validation_alias=AliasChoices("intervalo_km", "intervaloKm"))
    descripcion: Optional[str] = None


class MantenimientoRegistrarRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id_vehiculo: IntSinBool = Field(
        ..., ge=1,
        validation_alias=AliasChoices("id_vehiculo", "idVehiculo", "id_carro", "idCarro"),
    )
    tipo: str = Field(..., min_length=1, max_length=100)
    km_servicio: IntSinBool = Field(..., ge=0, validation_alias=AliasChoices("km_servicio", "kmServicio"))


class CitaMantenimientoCreate(BaseModel):
    """Agendamiento de cita preventiva a partir del aviso de desgaste (Proceso 16)."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id_vehiculo: IntSinBool = Field(
        ..., ge=1,
        validation_alias=AliasChoices("id_vehiculo", "idVehiculo", "id_carro", "idCarro"),
    )
    id_usuario: Optional[IntSinBool] = Field(default=None, ge=1, validation_alias=AliasChoices("id_usuario", "idUsuario"))
    fecha_agendada: str = Field(..., validation_alias=AliasChoices("fecha_agendada", "fechaAgendada"))
    piezas_a_revisar: Optional[str] = Field(default=None, validation_alias=AliasChoices("piezas_a_revisar", "piezasARevisar"))
    observaciones: Optional[str] = None


