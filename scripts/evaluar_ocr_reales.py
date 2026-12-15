"""Evaluación local y privada de fotografías reales autorizadas (sin conexión externa).

Estructura esperada del directorio raíz (fuera de Git):
  <carpeta>/buena_calidad/PBC1234_01.jpg
  <carpeta>/dificiles/GXA4829_noche.jpg
  <carpeta>/motos/IA482A_01.jpg
  <carpeta>/negativos/sin_placa_01.jpg

El prefijo antes del primer '_' (o el nombre sin extensión) es la matrícula real esperada,
excepto dentro de la carpeta 'negativos', donde se espera rechazo (sin lectura).
"""
from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("JWT_SECRET", "eval_local_solo_lectura_32_caracteres_00")

from app.core.config import settings
from app.shared.ocr_service import ocr_service
from app.shared.plate_image import preparar

settings.FLASK_OCR_URL = ""
EXTENSIONES = {".jpg", ".jpeg", ".png", ".webp"}


def etiqueta_desde_nombre(path: Path) -> str:
    if path.parent.name.lower() == "negativos":
        return ""
    base = path.stem.split("_", 1)[0]
    return re.sub(r"[^A-Z0-9]", "", base.upper())


def main() -> int:
    if len(sys.argv) < 2:
        print("Uso: python scripts/evaluar_ocr_reales.py /ruta/privada/a/fotos_autorizadas")
        return 2
    raiz = Path(sys.argv[1]).expanduser().resolve()
    if not raiz.is_dir():
        print(f"No existe el directorio: {raiz}")
        return 1

    archivos = sorted(p for p in raiz.rglob("*") if p.is_file() and p.suffix.lower() in EXTENSIONES)
    if not archivos:
        print("No se encontraron imágenes (.jpg, .jpeg, .png, .webp).")
        return 1

    resumen: dict[str, dict[str, int]] = {}
    tiempos: list[float] = []
    for img_path in archivos:
        grupo = img_path.parent.name.lower()
        esperado = etiqueta_desde_nombre(img_path)
        st = resumen.setdefault(grupo, {"total": 0, "ok": 0, "rej": 0, "fp": 0})
        st["total"] += 1

        t0 = time.perf_counter()
        prep, avisos = preparar(img_path.read_bytes())
        res = ocr_service.reconocer_placa(prep, img_path.name)
        ms = (time.perf_counter() - t0) * 1000.0
        tiempos.append(ms)
        pred = (res.get("placa") or "").upper()

        if not esperado:
            if pred:
                st["fp"] += 1
                print(f"[FP]  {img_path.relative_to(raiz)} -> {pred} (conf={res.get('confianza')}) {ms:.0f}ms")
            else:
                st["ok"] += 1
        else:
            if not pred:
                st["rej"] += 1
                print(f"[REJ] {img_path.relative_to(raiz)} esperado={esperado} avisos={avisos} {ms:.0f}ms")
            elif pred == esperado:
                st["ok"] += 1
            else:
                print(f"[ERR] {img_path.relative_to(raiz)} esperado={esperado} leido={pred} conf={res.get('confianza')} {ms:.0f}ms")

    print("\n=== Resumen local (sin envío externo) ===")
    for grp, st in sorted(resumen.items()):
        pct = 100.0 * st["ok"] / max(1, st["total"])
        extra = f"FP={st['fp']}" if grp == "negativos" else f"rechazos={st['rej']}"
        print(f"  {grp:16s}: {st['ok']}/{st['total']} ({pct:.1f}%) | {extra}")
    print(f"  Latencia media: {sum(tiempos)/len(tiempos):.1f} ms ({len(tiempos)} imágenes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
