"""Comparación con el código original del commit indicado. Ejecutar desde el backend."""
import io
import os
import resource
import subprocess
import sys
import time
from pathlib import Path
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.core.config import settings
from app.shared.ocr_service import ocr_service
from app.shared.plate_image import preparar

settings.FLASK_OCR_URL = ""
original = {}
exec(subprocess.check_output(["git", "show", sys.argv[1]+":app/shared/ocr_service.py"]), original)
font = ImageFont.truetype("NotoSansMono-Regular.ttf", 48)


def distancia(a, b):
    row = list(range(len(b)+1))
    for i, c in enumerate(a, 1):
        nxt = [i]
        for j, d in enumerate(b, 1):
            nxt.append(min(nxt[-1]+1, row[j]+1, row[j-1]+(c != d)))
        row = nxt
    return row[-1]


def muestra(tipo):
    etiqueta = "PBI1805" if tipo != "sin placa" else ""
    im = Image.new("RGB", (320, 100), "white")
    draw = ImageDraw.Draw(im)
    draw.rectangle((2,2,317,97), outline="black", width=2)
    draw.text((50,17), etiqueta, font=font, fill="black")
    if tipo == "sucia": draw.line((55,47,210,55), fill="gray", width=3)
    if tipo == "noche": im = ImageEnhance.Brightness(im).enhance(.17)
    if tipo == "reflejo": draw.rectangle((105,25,117,65), fill="white")
    if tipo == "inclinada": im = im.rotate(9, expand=True, fillcolor="gray")
    if tipo == "baja resolución": im = im.resize((96,30))
    if tipo == "desenfoque": im = im.filter(ImageFilter.GaussianBlur(2))
    if tipo == "fondo complejo":
        bg = Image.new("RGB",(800,400),"#39414a")
        bd = ImageDraw.Draw(bg)
        for x in range(0,800,21): bd.line((x,0,x-150,400),fill="#61645c",width=4)
        bg.paste(im,(242,180)); im=bg
    buf=io.BytesIO(); im.save(buf,"JPEG")
    return etiqueta,buf.getvalue()


if __name__ == "__main__":
    casos = ["limpia","sucia","noche","reflejo","inclinada","baja resolución","desenfoque","fondo complejo","sin placa"]
    for nombre, servicio in [("original",original["ocr_service"]),("actual",ocr_service)]:
        tiempos=[]; correctas=errores=caracteres=falsos=0
        cpu=time.process_time()
        for caso in casos:
            esperado,contenido=muestra(caso)
            inicio=time.perf_counter()
            if nombre == "actual": contenido,_=preparar(contenido)
            valor=servicio.reconocer_placa(contenido).get("placa") or ""
            tiempos.append(time.perf_counter()-inicio)
            if esperado:
                correctas+=valor==esperado; errores+=distancia(esperado,valor); caracteres+=len(esperado)
            else: falsos+=bool(valor)
            print(f"- {nombre}, {caso}: {valor or 'sin lectura'}",flush=True)
        print(f"\n{nombre}: {correctas}/8 exactas, CER {errores}/{caracteres}, falsos positivos {falsos}/1, media {sum(tiempos)/len(tiempos):.3f} s, CPU {time.process_time()-cpu:.2f} s, RSS máximo acumulado {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss} KiB.\n",flush=True)
