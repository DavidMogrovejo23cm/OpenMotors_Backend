import re
from typing import Optional
from pydantic import BaseModel, ConfigDict, Field, AliasChoices, field_validator

from app.core.validaciones_ec import (
    validar_cedula_ruc_ecuador,
    validar_celular_ecuador,
    validar_ciudad_ec,
    validar_correo_estricto,
    validar_nombre_persona,
)

_USERNAME_RE = re.compile(r"^[a-zA-Z0-9._-]{3,30}$")


def _validar_texto_no_vacio(v: Optional[str], campo: str) -> Optional[str]:
    return validar_nombre_persona(v, campo)


def _validar_email(v: Optional[str]) -> Optional[str]:
    return validar_correo_estricto(v)


def _validar_telefono(v: Optional[str]) -> Optional[str]:
    return validar_celular_ecuador(v, permitir_fijo=False)


def _validar_cedula(v: Optional[str]) -> Optional[str]:
    return validar_cedula_ruc_ecuador(v, permitir_consumidor_final=False)


def _validar_username_opcional(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    limpio = v.strip()
    if not limpio:
        return None
    if not _USERNAME_RE.match(limpio):
        raise ValueError("El usuario debe tener entre 3 y 30 caracteres (solo letras, números, punto o guiones)")
    return limpio


def _validar_contrasena_fuerte(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    if len(v.encode("utf-8")) > 72:
        raise ValueError("La contraseña no puede superar 72 bytes UTF-8")
    if any(ch.isspace() for ch in v):
        raise ValueError("La contraseña no debe contener espacios en blanco")
    if len(v) < 8:
        raise ValueError("La contraseña fuerte debe tener al menos 8 caracteres")
    if not any(ch.isupper() for ch in v):
        raise ValueError("La contraseña debe incluir al menos una letra mayúscula")
    if not any(ch.islower() for ch in v):
        raise ValueError("La contraseña debe incluir al menos una letra minúscula")
    if not any(ch.isdigit() for ch in v):
        raise ValueError("La contraseña debe incluir al menos un número")
    return v


class UsuarioCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    nombre_completo: str = Field(..., min_length=2, validation_alias=AliasChoices("nombre_completo", "nombreCompleto"))
    nombre_usuario: Optional[str] = Field(default=None, validation_alias=AliasChoices("nombre_usuario", "nombreUsuario"))
    correo: str
    contrasena: str = Field(..., min_length=8, max_length=128)
    pais: Optional[str] = "Ecuador"
    ciudad: Optional[str] = None
    descripcion: Optional[str] = None
    ruta_imagen: Optional[str] = Field(default=None, validation_alias=AliasChoices("ruta_imagen", "rutaImagen"))
    telefono: Optional[str] = None
    cedula: Optional[str] = None
    direccion: Optional[str] = None
    puntos_bonus: Optional[int] = Field(default=0, validation_alias=AliasChoices("puntos_bonus", "puntosBonus"))
    codigo_referido: Optional[str] = Field(default=None, validation_alias=AliasChoices("codigo_referido", "codigoReferido"))

    @field_validator("nombre_completo")
    @classmethod
    def check_nombre(cls, v: str) -> str:
        return _validar_texto_no_vacio(v, "nombre_completo") or ""

    @field_validator("nombre_usuario")
    @classmethod
    def check_username(cls, v: Optional[str]) -> Optional[str]:
        return _validar_username_opcional(v)

    @field_validator("correo")
    @classmethod
    def check_correo(cls, v: str) -> str:
        return _validar_email(v) or ""

    @field_validator("telefono")
    @classmethod
    def check_telefono(cls, v: Optional[str]) -> Optional[str]:
        return _validar_telefono(v)

    @field_validator("cedula")
    @classmethod
    def check_cedula(cls, v: Optional[str]) -> Optional[str]:
        return _validar_cedula(v)

    @field_validator("contrasena")
    @classmethod
    def check_contrasena(cls, v: str) -> str:
        return _validar_contrasena_fuerte(v) or ""

    @field_validator("ciudad")
    @classmethod
    def check_ciudad(cls, v: Optional[str]) -> Optional[str]:
        return validar_ciudad_ec(v)


class UsuarioUpdate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    nombre_completo: Optional[str] = Field(default=None, validation_alias=AliasChoices("nombre_completo", "nombreCompleto"))
    nombre_usuario: Optional[str] = Field(default=None, validation_alias=AliasChoices("nombre_usuario", "nombreUsuario"))
    correo: Optional[str] = None
    contrasena: Optional[str] = Field(default=None, min_length=8, max_length=128)
    pais: Optional[str] = None
    ciudad: Optional[str] = None
    descripcion: Optional[str] = None
    ruta_imagen: Optional[str] = Field(default=None, validation_alias=AliasChoices("ruta_imagen", "rutaImagen"))
    telefono: Optional[str] = None
    cedula: Optional[str] = None
    direccion: Optional[str] = None
    puntos_bonus: Optional[int] = Field(default=None, validation_alias=AliasChoices("puntos_bonus", "puntosBonus"))
    codigo_referido: Optional[str] = Field(default=None, validation_alias=AliasChoices("codigo_referido", "codigoReferido"))

    @field_validator("nombre_completo")
    @classmethod
    def check_nombre(cls, v: Optional[str]) -> Optional[str]:
        return _validar_texto_no_vacio(v, "nombre_completo")

    @field_validator("nombre_usuario")
    @classmethod
    def check_username(cls, v: Optional[str]) -> Optional[str]:
        return _validar_username_opcional(v)

    @field_validator("correo")
    @classmethod
    def check_correo(cls, v: Optional[str]) -> Optional[str]:
        return _validar_email(v)

    @field_validator("telefono")
    @classmethod
    def check_telefono(cls, v: Optional[str]) -> Optional[str]:
        return _validar_telefono(v)

    @field_validator("cedula")
    @classmethod
    def check_cedula(cls, v: Optional[str]) -> Optional[str]:
        return _validar_cedula(v)

    @field_validator("contrasena")
    @classmethod
    def check_contrasena(cls, v: Optional[str]) -> Optional[str]:
        return _validar_contrasena_fuerte(v)

    @field_validator("ciudad")
    @classmethod
    def check_ciudad(cls, v: Optional[str]) -> Optional[str]:
        return validar_ciudad_ec(v)


class LoginRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    nombre_usuario: Optional[str] = Field(default=None, validation_alias=AliasChoices("nombre_usuario", "nombreUsuario"))
    correo: Optional[str] = None
    contrasena: str = ""


class UsarReferidoRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    codigo: str


class SolicitarRecuperacionRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    correo: str


class ValidarTokenRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    token: str


class RestablecerContrasenaRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    token: str
    nueva_contrasena: str = Field(
        ...,
        min_length=8,
        max_length=128,
        validation_alias=AliasChoices("nueva_contrasena", "nuevaContrasena"),
    )

    @field_validator("nueva_contrasena")
    @classmethod
    def check_nueva(cls, v: str) -> str:
        return _validar_contrasena_fuerte(v) or ""


class ClienteCreate(BaseModel):
    """Alta interna de un cliente por personal del taller."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    nombre_completo: str = Field(..., min_length=2, validation_alias=AliasChoices("nombreCompleto", "nombre_completo"))
    nombre_usuario: Optional[str] = Field(default=None, validation_alias=AliasChoices("nombreUsuario", "nombre_usuario"))
    correo: str
    contrasena: Optional[str] = Field(
        default=None,
        min_length=8,
        max_length=128,
        validation_alias=AliasChoices("contrasena", "password", "contrasenaTemporal", "contrasena_temporal"),
    )
    telefono: Optional[str] = None
    cedula: Optional[str] = None
    direccion: Optional[str] = None
    ciudad: Optional[str] = None

    @field_validator("nombre_completo")
    @classmethod
    def check_nombre(cls, v: str) -> str:
        return _validar_texto_no_vacio(v, "nombre_completo") or ""

    @field_validator("nombre_usuario")
    @classmethod
    def check_username(cls, v: Optional[str]) -> Optional[str]:
        return _validar_username_opcional(v)

    @field_validator("correo")
    @classmethod
    def check_correo(cls, v: str) -> str:
        return _validar_email(v) or ""

    @field_validator("telefono")
    @classmethod
    def check_telefono(cls, v: Optional[str]) -> Optional[str]:
        return _validar_telefono(v)

    @field_validator("cedula")
    @classmethod
    def check_cedula(cls, v: Optional[str]) -> Optional[str]:
        return _validar_cedula(v)

    @field_validator("contrasena")
    @classmethod
    def check_pwd(cls, v: Optional[str]) -> Optional[str]:
        return _validar_contrasena_fuerte(v)

    @field_validator("ciudad")
    @classmethod
    def check_ciudad(cls, v: Optional[str]) -> Optional[str]:
        return validar_ciudad_ec(v)


class UsuarioEstadoUpdate(BaseModel):
    """Activación o suspensión lógica de una cuenta."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    activo: bool


class AdminResetPasswordRequest(BaseModel):
    """Restablecimiento de contraseña directo por el administrador."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    nueva_contrasena: Optional[str] = Field(
        default=None,
        min_length=8,
        max_length=128,
        validation_alias=AliasChoices("nueva_contrasena", "nuevaContrasena"),
    )

    @field_validator("nueva_contrasena")
    @classmethod
    def check_pwd(cls, v: Optional[str]) -> Optional[str]:
        return _validar_contrasena_fuerte(v)
