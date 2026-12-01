import re
from typing import Optional
from pydantic import BaseModel, ConfigDict, Field, AliasChoices, field_validator

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")
_USERNAME_RE = re.compile(r"^[a-zA-Z0-9._-]{3,30}$")
_CELULAR_EC_RE = re.compile(r"^(?:09\d{8}|\+?5939\d{8}|0[2-7]\d{7})$")
_PHONE_FALLBACK_RE = re.compile(r"^[0-9+\-\s()]{9,20}$")
_BCRYPT_RE = re.compile(r"^\$2[aby]\$\d{2}\$.{53}$")


def _validar_texto_no_vacio(v: Optional[str], campo: str) -> Optional[str]:
    if v is None:
        return None
    limpio = v.strip()
    if not limpio:
        raise ValueError(f"El campo '{campo}' no puede estar vacío")
    return limpio


def _validar_email(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    limpio = v.strip().lower()
    if not limpio or not _EMAIL_RE.match(limpio):
        raise ValueError("El correo electrónico no tiene un formato válido")
    return limpio


def _validar_telefono(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    limpio = v.strip()
    if not limpio:
        return None
    solo_digitos = re.sub(r"[\s\-()]", "", limpio)
    if _CELULAR_EC_RE.match(solo_digitos):
        digits_only = re.sub(r"\D", "", solo_digitos)
        if len(set(digits_only[-8:])) == 1:
            raise ValueError("El número celular no puede ser una secuencia repetida inválida")
        return limpio
    # Rechazar letras o números con menos de 9 dígitos
    if not _PHONE_FALLBACK_RE.match(limpio):
        raise ValueError("Ingresa un número celular válido (ej. 0991234567 o +593991234567)")
    digits_only = re.sub(r"\D", "", limpio)
    if len(digits_only) < 9 or len(digits_only) > 15 or len(set(digits_only)) == 1:
        raise ValueError("Ingresa un número celular válido de 10 dígitos (ej. 0991234567)")
    return limpio


def _validar_cedula(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    limpio = v.strip()
    if not limpio:
        return None
    if not limpio.isdigit():
        raise ValueError("La cédula/RUC debe contener únicamente dígitos numéricos")
    if len(limpio) not in (10, 13):
        raise ValueError("La cédula debe tener 10 dígitos (o 13 dígitos si es RUC)")
    if len(set(limpio)) == 1:
        raise ValueError("El número de cédula ingresado no es válido")
    provincia = int(limpio[:2])
    if not ((1 <= provincia <= 24) or provincia == 30):
        raise ValueError("Código de provincia inválido en la cédula ecuatoriana (01-24 o 30)")
    if len(limpio) == 10 and int(limpio[2]) > 5:
        raise ValueError("El tercer dígito de una cédula ecuatoriana debe estar entre 0 y 5")
    if len(limpio) == 13 and limpio[10:] == "000":
        raise ValueError("Los últimos tres dígitos del RUC no pueden ser 000")
    return limpio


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
    if _BCRYPT_RE.match(v):
        return v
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
    contrasena_temporal: Optional[str] = Field(
        default=None,
        min_length=8,
        max_length=128,
        validation_alias=AliasChoices("contrasenaTemporal", "contrasena_temporal"),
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

    @field_validator("contrasena_temporal")
    @classmethod
    def check_temp_pwd(cls, v: Optional[str]) -> Optional[str]:
        return _validar_contrasena_fuerte(v)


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
