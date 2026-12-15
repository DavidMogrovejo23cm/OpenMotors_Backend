"""Preparación, localización y rectificación geométrica local de matrículas (CPU)."""
from __future__ import annotations

from io import BytesIO
from typing import Optional

import cv2
import numpy as np
from PIL import Image, ImageOps

MAX_PIXELS = 16_000_000
ALLOWED_FORMATS = {"JPEG", "PNG", "WEBP"}


def decodificar_imagen_bgr(content: bytes) -> tuple[np.ndarray, list[str]]:
    """Valida formato/tamaño, aplica rotación EXIF y calcula avisos de captura."""
    with Image.open(BytesIO(content)) as original:
        if original.format not in ALLOWED_FORMATS or original.width * original.height > MAX_PIXELS:
            raise ValueError("Utiliza JPEG, PNG o WebP de hasta 16 megapíxeles.")
        rgb = ImageOps.exif_transpose(original).convert("RGB")
    rgb.thumbnail((1600, 1200))
    bgr = np.array(rgb)[:, :, ::-1].copy()

    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    avisos: list[str] = []
    if float(gray.mean()) < 55.0:
        avisos.append("Iluminación insuficiente.")
    if float(cv2.Laplacian(gray, cv2.CV_64F).var()) < 45.0:
        avisos.append("Posible desenfoque.")
    return bgr, avisos


def _ordenar_puntos(pts: np.ndarray) -> np.ndarray:
    pts = pts.reshape(4, 2).astype(np.float32)
    s = pts.sum(axis=1)
    d = np.diff(pts, axis=1).ravel()
    return np.array(
        [
            pts[np.argmin(s)],  # superior-izquierda
            pts[np.argmin(d)],  # superior-derecha
            pts[np.argmax(s)],  # inferior-derecha
            pts[np.argmax(d)],  # inferior-izquierda
        ],
        dtype=np.float32,
    )


def warp_cuadrilatero(img: np.ndarray, pts: np.ndarray, pad_ratio: float = 0.04) -> Optional[np.ndarray]:
    """Aplica corrección de perspectiva a partir de 4 vértices ordenados."""
    rect = _ordenar_puntos(pts)
    tl, tr, br, bl = rect
    w = int(round(max(float(np.linalg.norm(tr - tl)), float(np.linalg.norm(br - bl)))))
    h = int(round(max(float(np.linalg.norm(bl - tl)), float(np.linalg.norm(br - tr)))))
    if w < 36 or h < 16:
        return None
    if h > w * 1.15:
        rect = np.array([bl, tl, tr, br], dtype=np.float32)
        w, h = h, w
    center = rect.mean(axis=0, keepdims=True)
    rect = center + (rect - center) * (1.0 + pad_ratio)
    dst = np.array([[0, 0], [w - 1, 0], [w - 1, h - 1], [0, h - 1]], dtype=np.float32)
    matrix = cv2.getPerspectiveTransform(rect, dst)
    return cv2.warpPerspective(img, matrix, (w, h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)


def rectificar_recorte(crop_bgr: np.ndarray) -> Optional[np.ndarray]:
    """Intenta enderezar una matrícula inclinada dentro de un recorte."""
    h, w = crop_bgr.shape[:2]
    if h < 20 or w < 40:
        return None
    gray = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2GRAY)
    clahe = cv2.createCLAHE(2.0, (8, 8)).apply(gray)
    _, th = cv2.threshold(clahe, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    cnts, _ = cv2.findContours(th, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cnts:
        return None
    biggest = max(cnts, key=cv2.contourArea)
    if cv2.contourArea(biggest) < (h * w) * 0.30:
        return None
    rect = cv2.minAreaRect(biggest)
    pts = cv2.boxPoints(rect).astype(np.float32)
    return warp_cuadrilatero(crop_bgr, pts, pad_ratio=0.03)


def mejorar_contraste(crop_bgr: np.ndarray) -> np.ndarray:
    """Normaliza iluminación desigual (sombras, noche o reflejos) con CLAHE."""
    gray = cv2.cvtColor(crop_bgr, cv2.COLOR_BGR2GRAY)
    clahe = cv2.createCLAHE(clipLimit=2.2, tileGridSize=(8, 8)).apply(gray)
    return cv2.cvtColor(clahe, cv2.COLOR_GRAY2BGR)


def detectar_candidatos_opencv(bgr: np.ndarray, max_candidatos: int = 6) -> list[np.ndarray]:
    """Localiza regiones candidatas de matrículas (autos 1 línea y motos 2 líneas) con OpenCV."""
    h_img, w_img = bgr.shape[:2]
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    clahe = cv2.createCLAHE(clipLimit=2.5, tileGridSize=(8, 8)).apply(gray)
    blur = cv2.GaussianBlur(clahe, (5, 5), 0)

    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    mask_white = cv2.inRange(hsv, (0, 0, 125), (180, 75, 255))
    mask_yellow = cv2.inRange(hsv, (12, 70, 90), (40, 255, 255))
    mask_color = cv2.bitwise_or(mask_white, mask_yellow)
    k_close = cv2.getStructuringElement(cv2.MORPH_RECT, (11, 5))
    mask_color = cv2.morphologyEx(mask_color, cv2.MORPH_CLOSE, k_close)
    mask_color = cv2.morphologyEx(mask_color, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5)))

    rect_k = cv2.getStructuringElement(cv2.MORPH_RECT, (17, 5))
    blackhat = cv2.morphologyEx(clahe, cv2.MORPH_BLACKHAT, rect_k)
    grad_x = np.absolute(cv2.Sobel(blackhat, cv2.CV_32F, 1, 0, ksize=-1))
    max_g = float(grad_x.max())
    grad_u8 = (255.0 * grad_x / max_g).astype(np.uint8) if max_g > 0 else grad_x.astype(np.uint8)
    grad_u8 = cv2.GaussianBlur(grad_u8, (5, 5), 0)
    grad_u8 = cv2.morphologyEx(grad_u8, cv2.MORPH_CLOSE, rect_k)
    _, thresh_morph = cv2.threshold(grad_u8, 0, 255, cv2.THRESH_BINARY | cv2.THRESH_OTSU)
    thresh_morph = cv2.erode(thresh_morph, None, iterations=1)
    thresh_morph = cv2.dilate(thresh_morph, None, iterations=2)

    edges = cv2.Canny(blur, 50, 160)
    edges = cv2.dilate(edges, cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3)), iterations=1)
    adapt = cv2.adaptiveThreshold(blur, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 21, 5)

    scored: list[tuple[float, np.ndarray]] = []
    seen_boxes: list[tuple[int, int, int, int]] = []
    img_area = float(h_img * w_img)

    for source_idx, binary in enumerate((mask_color, edges, thresh_morph, adapt)):
        contours, _ = cv2.findContours(binary, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        for cnt in sorted(contours, key=cv2.contourArea, reverse=True)[:35]:
            area = cv2.contourArea(cnt)
            if area < img_area * 0.008 or area > img_area * 0.92:
                continue
            rect = cv2.minAreaRect(cnt)
            (_, _), (rw, rh), _ = rect
            if rw < 20 or rh < 12:
                continue
            long_s, short_s = max(rw, rh), min(rw, rh)
            ratio = long_s / max(1.0, short_s)
            if not (1.12 <= ratio <= 5.6):
                continue
            rect_area = rw * rh
            rectangularity = area / max(1.0, rect_area)
            if rectangularity < 0.45:
                continue

            bx, by, bw, bh = cv2.boundingRect(cnt)
            duplicado = False
            for sx, sy, sw, sh in seen_boxes:
                ix = max(0, min(bx + bw, sx + sw) - max(bx, sx))
                iy = max(0, min(by + bh, sy + sh) - max(by, sy))
                inter = ix * iy
                union = bw * bh + sw * sh - inter
                if union > 0 and inter / union > 0.65:
                    duplicado = True
                    break
            if duplicado:
                continue

            peri = cv2.arcLength(cnt, True)
            poly = cv2.approxPolyDP(cnt, 0.03 * peri, True)
            if len(poly) == 4 and cv2.isContourConvex(poly) and cv2.contourArea(poly) > rect_area * 0.65:
                pts = poly.reshape(4, 2).astype(np.float32)
            else:
                pts = cv2.boxPoints(rect).astype(np.float32)

            crop = warp_cuadrilatero(bgr, pts, pad_ratio=0.05)
            if crop is None:
                continue

            cg = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
            sx_val = float(np.abs(cv2.Sobel(cg, cv2.CV_32F, 1, 0, ksize=3)).mean())
            score = rectangularity * 2.0 + min(sx_val / 30.0, 2.5) + (0.6 if source_idx == 0 else 0.0)
            scored.append((score, crop))
            seen_boxes.append((bx, by, bw, bh))

    full_ratio = w_img / max(1.0, float(h_img))
    if 1.1 <= full_ratio <= 5.5:
        scored.append((0.5, bgr))
        deskewed = rectificar_recorte(bgr)
        if deskewed is not None:
            scored.append((2.2, deskewed))

    scored.sort(key=lambda item: item[0], reverse=True)
    return [crop for _, crop in scored[:max_candidatos]]


def preparar(content: bytes) -> tuple[bytes, list[str]]:
    """Compatibilidad: valida la imagen, normaliza EXIF y devuelve PNG + avisos."""
    bgr, avisos = decodificar_imagen_bgr(content)
    ok, encoded = cv2.imencode(".png", bgr)
    if not ok:
        raise ValueError("No se pudo codificar la imagen procesada.")
    return encoded.tobytes(), avisos
