from datetime import date
from typing import Optional
from pydantic import BaseModel, ConfigDict, Field, AliasChoices, model_validator
from app.core.validaciones_ec import FloatSinBool, IntSinBool


class CargaCombustibleCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id_vehiculo: IntSinBool = Field(
        ..., ge=1,
        validation_alias=AliasChoices("id_vehiculo", "idVehiculo", "id_carro", "idCarro"),
    )
    placa: Optional[str] = None
    fecha: Optional[date] = None
    litros: FloatSinBool = Field(..., gt=0, allow_inf_nan=False)
    costo_total: FloatSinBool = Field(..., ge=0, allow_inf_nan=False, validation_alias=AliasChoices("costo_total", "costoTotal"))
    km_actual: IntSinBool = Field(..., ge=0, le=5_000_000, validation_alias=AliasChoices("km_actual", "kmActual"))
    km_anterior: Optional[IntSinBool] = Field(default=None, ge=0, le=5_000_000, validation_alias=AliasChoices("km_anterior", "kmAnterior"))
    notas: Optional[str] = None

    @model_validator(mode="after")
    def validar_kilometrajes(self):
        if self.km_anterior is not None and self.km_actual < self.km_anterior:
            raise ValueError("El kilometraje actual no puede ser menor al anterior")
        return self


class PrecioCombustibleUpdate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    precio: FloatSinBool = Field(..., gt=0, allow_inf_nan=False)

