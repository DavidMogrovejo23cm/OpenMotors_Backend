import re
from datetime import date
from typing import Optional
from pydantic import BaseModel, ConfigDict, Field, AliasChoices, field_validator

from app.core.validaciones_ec import IntSinBool, validar_color_vehiculo, validar_vin_vehiculo

_PLACA_RE = re.compile(r"^[A-Z0-9-]{5,10}$")


def _validar_placa(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    limpio = v.strip().upper()
    if not limpio:
        raise ValueError("La placa del vehículo es obligatoria")
    if not _PLACA_RE.match(limpio):
        raise ValueError("La placa debe tener entre 5 y 10 caracteres alfanuméricos (ej. ABC-1234)")
    letras = sum(ch.isalpha() for ch in limpio)
    digitos = sum(ch.isdigit() for ch in limpio)
    if letras < 2 or digitos < 2:
        raise ValueError("La placa debe incluir letras y números válidos (ej. ABC-1234)")
    return limpio


def _validar_anio(v: Optional[int]) -> Optional[int]:
    if v is None:
        return None
    max_anio = date.today().year + 1
    if v < 1950 or v > max_anio:
        raise ValueError(f"El año del vehículo debe estar entre 1950 y {max_anio}")
    return v


def _validar_texto_req(v: Optional[str], nombre: str, min_len: int = 1) -> Optional[str]:
    if v is None:
        return None
    limpio = v.strip()
    if len(limpio) < min_len:
        raise ValueError(f"El campo '{nombre}' debe tener al menos {min_len} carácter(es)")
    return limpio


class VehiculoCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    placa: str = Field(..., min_length=5, max_length=10)
    anio: IntSinBool = Field(default=2024, ge=1950, le=2100)
    marca: str = Field(..., min_length=2, max_length=100)
    modelo: str = Field(..., min_length=1, max_length=100)
    nombre_vehiculo: Optional[str] = Field(
        default=None,
        max_length=150,
        validation_alias=AliasChoices("nombre_vehiculo", "nombreVehiculo", "nombre_carro", "nombreCarro"),
    )
    tipo_vehiculo: Optional[str] = Field(
        default=None,
        max_length=100,
        validation_alias=AliasChoices("tipo_vehiculo", "tipoVehiculo", "tipo_carro", "tipoCarro"),
    )
    kilometraje: Optional[IntSinBool] = Field(default=0, ge=0, le=5_000_000)
    cilindraje: Optional[IntSinBool] = Field(default=1600, ge=0, le=20000)
    color: Optional[str] = Field(default=None, max_length=60)
    vin: Optional[str] = Field(default=None, max_length=50)
    id_usuario: IntSinBool = Field(
        ...,
        ge=1,
        validation_alias=AliasChoices("id_usuario", "idUsuario"),
    )
    ruta_imagen_vehiculo: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(
            "ruta_imagen_vehiculo", "rutaImagenVehiculo", "ruta_imagen_carros", "rutaImagenCarros"
        ),
    )

    @field_validator("placa")
    @classmethod
    def check_placa(cls, v: str) -> str:
        return _validar_placa(v) or ""

    @field_validator("anio")
    @classmethod
    def check_anio(cls, v: int) -> int:
        return _validar_anio(v) or v

    @field_validator("marca")
    @classmethod
    def check_marca(cls, v: str) -> str:
        return _validar_texto_req(v, "marca", 2) or ""

    @field_validator("modelo")
    @classmethod
    def check_modelo(cls, v: str) -> str:
        return _validar_texto_req(v, "modelo", 1) or ""

    @field_validator("color")
    @classmethod
    def check_color(cls, v: Optional[str]) -> Optional[str]:
        return validar_color_vehiculo(v)

    @field_validator("vin")
    @classmethod
    def check_vin(cls, v: Optional[str]) -> Optional[str]:
        return validar_vin_vehiculo(v)


class VehiculoUpdate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    placa: Optional[str] = None
    anio: Optional[IntSinBool] = Field(default=None, ge=1950, le=2100)
    marca: Optional[str] = None
    modelo: Optional[str] = None
    nombre_vehiculo: Optional[str] = Field(
        default=None,
        max_length=150,
        validation_alias=AliasChoices("nombre_vehiculo", "nombreVehiculo", "nombre_carro", "nombreCarro"),
    )
    tipo_vehiculo: Optional[str] = Field(
        default=None,
        max_length=100,
        validation_alias=AliasChoices("tipo_vehiculo", "tipoVehiculo", "tipo_carro", "tipoCarro"),
    )
    kilometraje: Optional[IntSinBool] = Field(default=None, ge=0, le=5_000_000)
    cilindraje: Optional[IntSinBool] = Field(default=None, ge=0, le=20000)
    color: Optional[str] = Field(default=None, max_length=60)
    vin: Optional[str] = Field(default=None, max_length=50)
    confirmar_retroceso_km: Optional[bool] = Field(
        default=False,
        validation_alias=AliasChoices("confirmar_retroceso_km", "confirmarRetrocesoKm"),
    )
    motivo_retroceso_km: Optional[str] = Field(
        default=None,
        max_length=300,
        validation_alias=AliasChoices("motivo_retroceso_km", "motivoRetrocesoKm"),
    )
    id_usuario: Optional[IntSinBool] = Field(
        default=None,
        ge=1,
        validation_alias=AliasChoices("id_usuario", "idUsuario"),
    )
    ruta_imagen_vehiculo: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(
            "ruta_imagen_vehiculo", "rutaImagenVehiculo", "ruta_imagen_carros", "rutaImagenCarros"
        ),
    )

    @field_validator("placa")
    @classmethod
    def check_placa(cls, v: Optional[str]) -> Optional[str]:
        return _validar_placa(v)

    @field_validator("anio")
    @classmethod
    def check_anio(cls, v: Optional[int]) -> Optional[int]:
        return _validar_anio(v)

    @field_validator("marca")
    @classmethod
    def check_marca(cls, v: Optional[str]) -> Optional[str]:
        return _validar_texto_req(v, "marca", 2)

    @field_validator("modelo")
    @classmethod
    def check_modelo(cls, v: Optional[str]) -> Optional[str]:
        return _validar_texto_req(v, "modelo", 1)

    @field_validator("color")
    @classmethod
    def check_color(cls, v: Optional[str]) -> Optional[str]:
        return validar_color_vehiculo(v)

    @field_validator("vin")
    @classmethod
    def check_vin(cls, v: Optional[str]) -> Optional[str]:
        return validar_vin_vehiculo(v)
