"""Servicio local de reconocimiento de matrículas vehiculares en dos etapas (CPU / ONNX)."""
from __future__ import annotations

from functools import lru_cache
from threading import Lock
import io
import logging
import re
from typing import Optional

import cv2
import numpy as np
import requests
from PIL import Image

from app.core.config import settings
from app.shared.plate_image import (
    decodificar_imagen_bgr,
    detectar_candidatos_opencv,
    mejorar_contraste,
    rectificar_recorte,
)

logger = logging.getLogger("openauto.ocr")

# Patrones válidos de matrículas ecuatorianas (ANT):
# - Autos/camionetas 4 dígitos: ABC1234
# - Autos antiguos 3 dígitos:   ABC123
# - Motocicletas (art. 126):    AB123C
# - Diplomáticas/especiales:    AB1234
EC_STRICT_PATTERNS = (
    re.compile(r"^([A-Z]{3})(\d{4})$"),
    re.compile(r"^([A-Z]{3})(\d{3})$"),
    re.compile(r"^([A-Z]{2})(\d{3})([A-Z])$"),
    re.compile(r"^([A-Z]{2})(\d{4})$"),
)

# Patrones para extracción desde texto libre (fallback ddddocr/pytesseract)
PLATE_PATTERNS = (
    re.compile(r"\b([A-Z]{3}[-]?\d{3,4})\b"),
    re.compile(r"\b([A-Z]{2}[-]?\d{3}[A-Z])\b"),
    re.compile(r"\b([A-Z]{2,3}[-]?\d{3,4}[A-Z]?)\b"),
)

# Palabras frecuentes en vehículos y talleres que nunca deben aceptarse como matrícula
PALABRAS_EXCLUIDAS = {
    "ECUADOR",
    "TOYOTA",
    "CHEVROLET",
    "SERVICIO",
    "TALLER",
    "MOTORS",
    "QUITO",
    "TURBO",
    "HONDA",
    "NISSAN",
    "HYUNDAI",
    "SUZUKI",
    "MAZDA",
}

DETECTOR_MODEL_NAME = "yolo-v9-t-384-license-plate-end2end"
OCR_MODEL_NAME = "cct-s-v2-global-model"


def _normalizar_placa_ec(raw: str, estricto: bool = True) -> Optional[str]:
    """Valida y normaliza una lectura según formatos de matrículas ecuatorianas."""
    if not raw:
        return None
    limpio = re.sub(r"[^A-Z0-9]", "", raw.upper())
    if not limpio or limpio in PALABRAS_EXCLUIDAS:
        return None
    for pat in EC_STRICT_PATTERNS:
        if pat.match(limpio):
            return limpio

    # Corrección posicional conservadora (máximo 1 carácter ambiguo en posición incompatible)
    a_digito = dict(zip("OIBSZGQT", "01852607"))
    a_letra = {"0": "O", "1": "I", "8": "B", "5": "S", "2": "Z", "6": "G", "4": "A"}
    n_alpha = sum(c.isalpha() for c in limpio)
    n_digit = sum(c.isdigit() for c in limpio)
    if n_alpha >= 2 and n_digit >= 2:
        for formato in ("LLLDDDD", "LLLDDD", "LLDDDL"):
            if len(limpio) != len(formato):
                continue
            cand = "".join((a_letra if pos == "L" else a_digito).get(c, c) for c, pos in zip(limpio, formato))
            if all((c.isalpha() if pos == "L" else c.isdigit()) for c, pos in zip(cand, formato)):
                diffs = sum(a != b for a, b in zip(limpio, cand))
                if diffs <= 1:
                    return cand

    if not estricto:
        con_guion = re.sub(r"[^A-Z0-9-]", " ", raw.upper())
        for pattern in PLATE_PATTERNS:
            match = pattern.search(con_guion)
            if match:
                cand = match.group(1).replace("-", "")
                if cand not in PALABRAS_EXCLUIDAS:
                    return cand
    return None


def _extraer_candidato_placa(texto: str) -> Optional[str]:
    return _normalizar_placa_ec(texto, estricto=False)


def alternativas_contextuales(lectura: str) -> list[str]:
    """Propone variantes solo en posiciones incompatibles con un formato ecuatoriano."""
    a_digito = dict(zip("OIBSZG", "018526"))
    a_letra = {v: k for k, v in a_digito.items()}
    raw = lectura.upper().replace("-", "")
    alternativas: list[str] = []
    for formato in ("LLLDDDD", "LLLDDD", "LLDDDL"):
        if len(raw) != len(formato):
            continue
        variante = "".join(
            (a_letra if pos == "L" else a_digito).get(c, c)
            for c, pos in zip(raw, formato)
        )
        if all((c.isalpha() if pos == "L" else c.isdigit()) for c, pos in zip(variante, formato)):
            if variante != raw and variante not in alternativas:
                alternativas.append(variante)
    return alternativas


@lru_cache(maxsize=1)
def _motores_onnx():
    """Carga única en CPU de detector YOLO-v9-t ONNX y reconocedor CCT-s-v2 ONNX."""
    from open_image_models import create_detector
    from fast_plate_ocr import LicensePlateRecognizer

    detector = create_detector(DETECTOR_MODEL_NAME, conf_thresh=0.22)
    recognizer = LicensePlateRecognizer(OCR_MODEL_NAME)
    return detector, recognizer


@lru_cache(maxsize=1)
def _motor_local():
    import ddddocr

    return ddddocr.DdddOcr(show_ad=False)


_motor_lock = Lock()
_capacidad = Lock()


class OcrService:
    """
    Servicio de reconocimiento óptico de matrículas en dos etapas (100% local en CPU):
    1) Etapa principal ONNX Runtime: localización con YOLO-v9-t + respaldo/rectificación OpenCV
       + reconocimiento de 1 y 2 líneas con CCT-s-v2-global.
    2) Respaldo local con `ddddocr` / `pytesseract` si los modelos ONNX no están disponibles.
    3) Respaldo opcional al microservicio externo solo si `FLASK_OCR_URL` está configurado.
    """

    @staticmethod
    def _evaluar_recorte_onnx(recognizer, crop_bgr: np.ndarray) -> tuple[Optional[str], float, str]:
        preds = recognizer.run(crop_bgr, return_confidence=True)
        if not preds:
            return None, 0.0, ""
        pred = preds[0]
        raw = (pred.plate or "").replace("_", "").strip()
        if not raw:
            return None, 0.0, ""
        probs = np.asarray(pred.char_probs, dtype=np.float32).ravel()
        used = probs[: len(raw)] if len(probs) >= len(raw) else probs
        score = float(np.mean(used)) if len(used) > 0 else 0.0
        placa = _normalizar_placa_ec(raw, estricto=True)
        return placa, score, raw

    def _leer_dos_etapas_onnx(self, bgr: np.ndarray) -> Optional[tuple[str, str, Optional[float]]]:
        detector, recognizer = _motores_onnx()
        h_img, w_img = bgr.shape[:2]

        best_placa: Optional[str] = None
        best_raw = ""
        best_score = 0.0

        with _motor_lock:
            # Etapa 1A: Detección especializada ONNX (YOLO-v9-t)
            dets = sorted(detector.predict(bgr), key=lambda d: d.confidence, reverse=True)[:3]
            for det in dets:
                box = det.bounding_box
                pw = max(1, box.x2 - box.x1)
                ph = max(1, box.y2 - box.y1)
                pad_x, pad_y = int(pw * 0.05), int(ph * 0.05)
                x1, y1 = max(0, box.x1 - pad_x), max(0, box.y1 - pad_y)
                x2, y2 = min(w_img, box.x2 + pad_x), min(h_img, box.y2 + pad_y)
                crop = bgr[y1:y2, x1:x2]
                if crop.size == 0:
                    continue
                placa, score, raw = self._evaluar_recorte_onnx(recognizer, crop)
                if placa and score > best_score:
                    best_placa, best_score, best_raw = placa, score, raw
                if score < 0.92:
                    for variante in (mejorar_contraste(crop), rectificar_recorte(crop)):
                        if variante is None:
                            continue
                        p2, s2, r2 = self._evaluar_recorte_onnx(recognizer, variante)
                        if p2 and s2 > best_score:
                            best_placa, best_score, best_raw = p2, s2, r2

            # Etapa 1B: Respaldo OpenCV (recortes muy cercanos o fondos muy texturizados)
            if best_placa is None or best_score < 0.72:
                for crop in detectar_candidatos_opencv(bgr, max_candidatos=6):
                    placa, score, raw = self._evaluar_recorte_onnx(recognizer, crop)
                    if placa and score >= 0.78 and score > best_score:
                        best_placa, best_score, best_raw = placa, score, raw
                        if best_score >= 0.93:
                            break
                    if score < 0.90:
                        p2, s2, r2 = self._evaluar_recorte_onnx(recognizer, mejorar_contraste(crop))
                        if p2 and s2 >= 0.78 and s2 > best_score:
                            best_placa, best_score, best_raw = p2, s2, r2

        if best_placa and best_score >= 0.65:
            logger.info("[OCR-ONNX] Matrícula detectada en dos etapas")
            confianza = round(best_score, 4) if 0.0 <= best_score <= 1.0 else None
            return best_placa, best_raw, confianza
        return None

    def _leer(self, content: bytes, filename: str) -> Optional[tuple[str, str, Optional[float]]]:
        if not content:
            return None

        # 1. Arquitectura principal en dos etapas (ONNX Runtime CPU + OpenCV)
        try:
            bgr, _ = decodificar_imagen_bgr(content)
            lectura_onnx = self._leer_dos_etapas_onnx(bgr)
            if lectura_onnx is not None:
                return lectura_onnx
            # Si ONNX corrió correctamente y rechazó la imagen (ej. sin placa),
            # no caer a motores menos precisos para evitar falsos positivos.
            return None
        except Exception as exc:
            logger.debug("[OCR-ONNX] Motor ONNX no disponible, usando respaldo local: %s", exc)

        # 2. Respaldo local con ddddocr (solo si ONNX no está instalado/disponible)
        try:
            with _motor_lock:
                salida = _motor_local().classification(content, probability=True)
            raw_text = salida.get("text", "") if isinstance(salida, dict) else salida
            score = salida.get("confidence") if isinstance(salida, dict) else None
            placa = _extraer_candidato_placa(raw_text)
            if placa:
                logger.info("[OCR-PYTHON] Placa detectada con ddddocr")
                return placa, raw_text, score if isinstance(score, (int, float)) and 0 <= score <= 1 else None
        except Exception as exc:
            logger.debug("[OCR-PYTHON] ddddocr no disponible o sin resultado: %s", exc)

        # 3. Respaldo local con pytesseract
        try:
            import pytesseract  # type: ignore

            img = Image.open(io.BytesIO(content))
            datos = pytesseract.image_to_data(img, config="--psm 7", timeout=5, output_type=pytesseract.Output.DICT)
            palabras = [(t, float(c)) for t, c in zip(datos["text"], datos["conf"]) if t.strip()]
            raw_text = " ".join(t for t, _ in palabras)
            placa = _extraer_candidato_placa(raw_text)
            if placa:
                logger.info("[OCR-PYTHON] Placa detectada con pytesseract")
                conf = palabras[0][1] / 100.0 if len(palabras) == 1 and 0 <= palabras[0][1] <= 100 else None
                return placa, raw_text, conf
        except Exception as exc:
            logger.debug("[OCR-PYTHON] pytesseract no disponible o sin resultado: %s", exc)

        # 4. Respaldo opcional externo solo si está explícitamente configurado
        if not settings.FLASK_OCR_URL:
            return None
        try:
            resp = requests.post(
                settings.FLASK_OCR_URL,
                files={"image": (filename or "placa.jpg", content, "image/jpeg")},
                timeout=8,
            )
            if resp.ok and isinstance(resp.json(), dict):
                placa = resp.json().get("placa")
                if placa:
                    candidato = _extraer_candidato_placa(str(placa))
                    if candidato:
                        return candidato, str(placa), None
        except Exception as exc:
            logger.warning("[OCR-FLASK] Servidor Flask OCR no disponible: %s", exc)
            raise RuntimeError("Servidor OCR no disponible. Contacte con un administrador.") from exc

        return None

    def reconocer_placa(self, content: bytes, filename: str = "placa.jpg") -> dict:
        try:
            lectura = self._leer(content, filename)
            if lectura:
                placa, texto, confianza = lectura
                return {
                    "success": True,
                    "placa": placa,
                    "textoReconocido": texto,
                    "confianza": confianza,
                    "alternativas": alternativas_contextuales(placa),
                }
            return {"success": False, "placa": None, "error": "No se detectó ninguna placa válida"}
        except Exception as exc:
            return {"success": False, "placa": None, "error": str(exc)}


ocr_service = OcrService()


async def reconocer_subida(archivo):
    from fastapi import HTTPException
    from starlette.concurrency import run_in_threadpool
    from app.shared.plate_image import preparar

    content = await archivo.read(10 * 1024 * 1024 + 1)
    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(413, "La imagen supera 10 MiB.")

    def procesar():
        try:
            imagen, avisos = preparar(content)
        except (ValueError, OSError, Image.DecompressionBombError):
            raise HTTPException(422, "Imagen inválida o demasiado grande.")
        resultado = ocr_service.reconocer_placa(imagen, "matricula.png")
        return {**resultado, "avisos": avisos}

    if not _capacidad.acquire(blocking=False):
        raise HTTPException(429, "El lector está ocupado. Vuelve a intentarlo.")
    try:
        return await run_in_threadpool(procesar)
    finally:
        _capacidad.release()
