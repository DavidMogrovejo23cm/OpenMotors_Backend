"""Validaciones oficiales de datos de Ecuador (nombres, cédula/RUC, celular, correo y campos de vehículos)."""

from __future__ import annotations

import re
from typing import Optional

_NOMBRE_PERSONA_RE = re.compile(r"^[A-Za-zÁÉÍÓÚáéíóúÑñÜü]+(?:\s+[A-Za-zÁÉÍÓÚáéíóúÑñÜü]+)*$")
_CIUDAD_RE = re.compile(r"^[A-Za-zÁÉÍÓÚáéíóúÑñÜü]+(?:[\s.\-]+[A-Za-zÁÉÍÓÚáéíóúÑñÜü]+)*\.?$")
_COLOR_RE = re.compile(r"^[A-Za-zÁÉÍÓÚáéíóúÑñÜü]+(?:[\s/\-]+[A-Za-zÁÉÍÓÚáéíóúÑñÜü]+)*$")
_VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{8,17}$")

_LOCAL_EMAIL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9._%+-]{0,62}[a-z0-9])?$")
_DOMAIN_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_TLD_RE = re.compile(r"^[a-z]{2,12}$")

_CELULAR_EC_RE = re.compile(r"^(?:09\d{8}|\+?5939\d{8})$")
_FIJO_EC_RE = re.compile(r"^(?:0[2-7]\d{7}|\+?593[2-7]\d{7})$")

_TYPO_DOMINIOS: dict[str, str] = {
    "gamil.com": "gmail.com",
    "gmial.com": "gmail.com",
    "gmal.com": "gmail.com",
    "gmai.com": "gmail.com",
    "gmaill.com": "gmail.com",
    "gmail.co": "gmail.com",
    "gmail.con": "gmail.com",
    "gmail.cm": "gmail.com",
    "gmail.om": "gmail.com",
    "gmail.cmo": "gmail.com",
    "hotmial.com": "hotmail.com",
    "hotmal.com": "hotmail.com",
    "hotmail.con": "hotmail.com",
    "outlok.com": "outlook.com",
    "outloo.com": "outlook.com",
    "outlook.con": "outlook.com",
    "yaho.com": "yahoo.com",
    "yahoo.con": "yahoo.com",
}


def validar_nombre_persona(v: Optional[str], campo: str = "nombre") -> Optional[str]:
    if v is None:
        return None
    limpio = re.sub(r"\s+", " ", v.strip())
    if not limpio:
        raise ValueError(f"El campo '{campo}' no puede estar vacío")
    if len(limpio) < 2:
        raise ValueError(f"El campo '{campo}' debe tener al menos 2 letras")
    if not _NOMBRE_PERSONA_RE.match(limpio):
        raise ValueError(f"El campo '{campo}' solo debe contener letras y espacios (sin números ni símbolos)")
    return limpio


def validar_ciudad_ec(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    limpio = re.sub(r"\s+", " ", v.strip())
    if not limpio:
        return None
    if len(limpio) < 2 or not _CIUDAD_RE.match(limpio):
        raise ValueError("La ciudad solo debe contener letras y espacios")
    return limpio


def validar_correo_estricto(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    limpio = v.strip().lower()
    if not limpio:
        raise ValueError("El correo electrónico es obligatorio")
    if " " in limpio or limpio.count("@") != 1:
        raise ValueError("Ingresa un correo electrónico válido (ej. nombre@gmail.com)")
    local, dominio = limpio.split("@", 1)
    if ".." in local or not _LOCAL_EMAIL_RE.match(local):
        raise ValueError("La parte inicial del correo electrónico no es válida")
    if dominio in _TYPO_DOMINIOS:
        sugerido = _TYPO_DOMINIOS[dominio]
        raise ValueError(f"El dominio '@{dominio}' parece mal escrito; verifica si quisiste escribir '@{sugerido}'")
    etiquetas = dominio.split(".")
    if len(etiquetas) < 2 or any(not _DOMAIN_LABEL_RE.match(et) for et in etiquetas):
        raise ValueError("El dominio del correo electrónico no es válido (ej. @gmail.com)")
    if not _TLD_RE.match(etiquetas[-1]):
        raise ValueError("La extensión del dominio del correo no es válida (ej. .com, .ec)")
    return limpio


def validar_celular_ecuador(v: Optional[str], permitir_fijo: bool = False) -> Optional[str]:
    if v is None:
        return None
    limpio = v.strip()
    if not limpio:
        return None
    compacto = re.sub(r"[\s\-()]", "", limpio)
    es_celular = bool(_CELULAR_EC_RE.match(compacto))
    es_fijo = permitir_fijo and bool(_FIJO_EC_RE.match(compacto))
    if not (es_celular or es_fijo):
        raise ValueError("Ingresa un celular válido de Ecuador de 10 dígitos que empiece con 09 (o +5939...)")
    solo_digitos = re.sub(r"\D", "", compacto)
    ultimos = solo_digitos[-8:] if es_celular else solo_digitos[-7:]
    if len(set(ultimos)) <= 1:
        raise ValueError("El número celular no puede tener dígitos repetidos inválidos")
    return limpio


def _modulo10_cedula(diez_digitos: str) -> bool:
    coef = (2, 1, 2, 1, 2, 1, 2, 1, 2)
    suma = 0
    for idx, c in enumerate(coef):
        prod = int(diez_digitos[idx]) * c
        if prod >= 10:
            prod -= 9
        suma += prod
    esperado = (10 - (suma % 10)) % 10
    return esperado == int(diez_digitos[9])


def _modulo11(digitos: str, coef: tuple[int, ...], pos_verificador: int) -> bool:
    suma = sum(int(digitos[i]) * c for i, c in enumerate(coef))
    residuo = suma % 11
    esperado = 0 if residuo == 0 else 11 - residuo
    if esperado == 10:
        return False
    return esperado == int(digitos[pos_verificador])


def validar_cedula_ruc_ecuador(v: Optional[str], permitir_consumidor_final: bool = False) -> Optional[str]:
    if v is None:
        return None
    limpio = v.strip()
    if not limpio:
        return None
    if permitir_consumidor_final and limpio in ("9999999999", "9999999999999"):
        return limpio
    if not limpio.isdigit():
        raise ValueError("La cédula/RUC debe contener únicamente dígitos numéricos")
    if len(limpio) not in (10, 13):
        raise ValueError("La cédula ecuatoriana debe tener 10 dígitos (o 13 si es RUC)")
    if len(set(limpio)) <= 1:
        raise ValueError("El número de cédula/RUC ingresado no es válido")

    provincia = int(limpio[:2])
    if not ((1 <= provincia <= 24) or provincia == 30):
        raise ValueError("La cédula debe empezar con un código de provincia válido de Ecuador (01–24 o 30)")

    tercer = int(limpio[2])
    if len(limpio) == 10:
        if tercer > 5:
            raise ValueError("El tercer dígito de una cédula ecuatoriana debe estar entre 0 y 5")
        if not _modulo10_cedula(limpio):
            raise ValueError("El dígito verificador de la cédula ecuatoriana no es válido")
        return limpio

    # RUC de 13 dígitos
    if tercer <= 5:
        if limpio[10:] == "000":
            raise ValueError("El establecimiento del RUC no puede terminar en 000")
        if not _modulo10_cedula(limpio[:10]):
            raise ValueError("El RUC de persona natural no tiene un dígito verificador válido")
        return limpio
    if tercer == 9:
        if limpio[10:] == "000":
            raise ValueError("El establecimiento del RUC no puede terminar en 000")
        if not _modulo11(limpio, (4, 3, 2, 7, 6, 5, 4, 3, 2), 9):
            raise ValueError("El RUC de sociedad privada no tiene un dígito verificador válido")
        return limpio
    if tercer == 6:
        if limpio[9:] == "0000":
            raise ValueError("El establecimiento del RUC público no puede terminar en 0000")
        if not _modulo11(limpio, (3, 2, 7, 6, 5, 4, 3, 2), 8):
            raise ValueError("El RUC de entidad pública no tiene un dígito verificador válido")
        return limpio

    raise ValueError("El tercer dígito del RUC ecuatoriano no es válido (debe ser 0–5, 6 o 9)")


def validar_color_vehiculo(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    limpio = re.sub(r"\s+", " ", v.strip())
    if not limpio:
        return None
    if len(limpio) < 2 or not _COLOR_RE.match(limpio):
        raise ValueError("El color del vehículo solo debe contener letras")
    return limpio


def validar_vin_vehiculo(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    limpio = v.strip().upper()
    if not limpio:
        return None
    if not _VIN_RE.match(limpio):
        raise ValueError("El VIN/chasis debe tener entre 8 y 17 caracteres alfanuméricos válidos (sin I, O ni Q)")
    return limpio
