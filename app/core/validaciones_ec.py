"""Validaciones oficiales de datos de Ecuador (nombres, cédula/RUC, celular, correo y campos de vehículos)."""

from __future__ import annotations

import re
from typing import Annotated, Any, Optional
from pydantic import BeforeValidator

_NOMBRE_PERSONA_RE = re.compile(
    r"^[A-Za-zÁÉÍÓÚáéíóúÑñÜü]+(?:(?:['\-][A-Za-zÁÉÍÓÚáéíóúÑñÜü]+)|\s+[A-Za-zÁÉÍÓÚáéíóúÑñÜü]+(?:['\-][A-Za-zÁÉÍÓÚáéíóúÑñÜü]+)*)*$"
)
_PASAPORTE_RE = re.compile(r"^[A-Z]{1,4}-?\d{4,12}[A-Z0-9-]{0,6}$")
_DTC_TOKEN_RE = re.compile(r"^[PBCU][0-3][0-9A-F]{3}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def rechazar_booleano_en_numero(v: Any) -> Any:
    """Impide que Pydantic convierta booleanos JSON (true/false) en enteros o flotantes."""
    if isinstance(v, bool):
        raise ValueError("El valor numérico no puede ser booleano (true/false)")
    return v


IntSinBool = Annotated[int, BeforeValidator(rechazar_booleano_en_numero)]
FloatSinBool = Annotated[float, BeforeValidator(rechazar_booleano_en_numero)]


def sanitizar_celda_csv(valor: Any) -> Any:
    """Neutraliza fórmulas peligrosas (CSV/Excel Injection) sin alterar números puros."""
    if valor is None or isinstance(valor, (int, float)):
        return valor
    texto = str(valor)
    if not texto:
        return texto
    limpio_izq = texto.lstrip(" ")
    if limpio_izq.startswith(_CSV_FORMULA_PREFIXES):
        return f"'{texto}"
    return texto


def verificar_digito_control_gs1(codigo: str) -> Optional[bool]:
    """Verifica dígito de control GS1 (Módulo 10) para EAN-8, UPC-A (12) y EAN-13.
    Devuelve None si el código no corresponde a un estándar numérico GS1 de 8/12/13 dígitos."""
    limpio = (codigo or "").strip()
    if not limpio.isdigit() or len(limpio) not in (8, 12, 13):
        return None
    digitos = [int(ch) for ch in limpio]
    cuerpo, verificador = digitos[:-1], digitos[-1]
    suma = 0
    for idx, d in enumerate(reversed(cuerpo)):
        suma += d * (3 if idx % 2 == 0 else 1)
    esperado = (10 - (suma % 10)) % 10
    return esperado == verificador


def validar_codigo_barras(v: Optional[str]) -> Optional[str]:
    """Valida código de barras conservando ceros a la izquierda y códigos alfanuméricos Code 128/39."""
    if v is None:
        return None
    limpio = v.strip()
    if not limpio:
        return None
    if _CONTROL_CHARS_RE.search(limpio):
        raise ValueError("El código de barras contiene caracteres de control no permitidos")
    if len(limpio) < 3 or len(limpio) > 100:
        raise ValueError("El código de barras debe tener entre 3 y 100 caracteres")
    if any(ch.isspace() for ch in limpio):
        raise ValueError("El código de barras no debe contener espacios internos")
    return limpio


def validar_codigos_dtc(v: Optional[str]) -> Optional[str]:
    """Valida códigos OBD-II (ej. P0300, C0123) si se ingresan en formato técnico o textos de ausencia."""
    if v is None:
        return None
    limpio = re.sub(r"\s+", " ", v.strip())
    if not limpio:
        return None
    if len(limpio) > 500:
        raise ValueError("El campo de códigos DTC no puede superar 500 caracteres")
    if _CONTROL_CHARS_RE.search(limpio):
        raise ValueError("El campo de códigos DTC contiene caracteres no válidos")
    return limpio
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
    # Distinguir pasaporte / documento extranjero alfanumérico (sin aplicar Módulo 10/11 ecuatoriano)
    cand_pas = limpio.upper()
    if not limpio.isdigit():
        if _PASAPORTE_RE.match(cand_pas) and 6 <= len(cand_pas) <= 20:
            return cand_pas
        raise ValueError(
            "Ingresa una cédula ecuatoriana (10 dígitos), RUC (13 dígitos) o pasaporte válido (ej. PA123456)"
        )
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
