import asyncio
from io import BytesIO
from fastapi import UploadFile
from PIL import Image, ImageDraw, ImageFont
from app.shared.ocr_service import ocr_service, _normalizar_placa_ec
from app.shared.plate_image import preparar
from app.modules.vehiculos import router


def test_reconocer_no_escribe_en_vehiculo(monkeypatch):
    monkeypatch.setattr(router.VehiculoService, "obtener_por_id", lambda *args: object())

    def escritura_prohibida(*args):
        raise AssertionError("La lectura OCR intentó escribir")

    monkeypatch.setattr(router.VehiculoService, "actualizar", escritura_prohibida)
    monkeypatch.setattr(ocr_service, "_leer", lambda *args: ("ABC1234", "ABC1234", None))
    buffer = BytesIO()
    Image.new("RGB", (240, 80), "white").save(buffer, "JPEG")
    buffer.seek(0)
    imagen = UploadFile(filename="sintetica.jpg", file=buffer)
    res = asyncio.run(router.proponer_placa_por_ocr(7, imagen, object()))
    assert res["success"] and res["placa"] == "ABC1234" and res["confianza"] is None


def test_normalizar_placa_ecuatoriana_formatos_y_exclusiones():
    assert _normalizar_placa_ec("PBC-1234") == "PBC1234"
    assert _normalizar_placa_ec("PCA-412") == "PCA412"
    assert _normalizar_placa_ec("IA-482A") == "IA482A"
    # Corrección conservadora de 1 carácter ambiguo en posición de letra/dígito
    assert _normalizar_placa_ec("0XX1855") == "OXX1855"
    # Palabras comunes de carrocería/taller nunca deben aceptarse como matrícula
    assert _normalizar_placa_ec("ECUADOR") is None
    assert _normalizar_placa_ec("TOYOTA") is None
    assert _normalizar_placa_ec("TALLER") is None


def test_ocr_dos_etapas_auto_inclinado_y_negativo():
    # Placa sintética inclinada sobre fondo con rayas
    plate = Image.new("RGB", (320, 100), "white")
    draw = ImageDraw.Draw(plate)
    draw.rectangle((2, 2, 317, 97), outline="black", width=2)
    try:
        font = ImageFont.truetype("/usr/share/fonts/TTF/DejaVuSans-Bold.ttf", 48)
    except Exception:
        font = ImageFont.load_default()
    draw.text((38, 22), "PBC1234", font=font, fill="black")
    rot = plate.rotate(10, expand=True, fillcolor=(60, 65, 72))

    bg = Image.new("RGB", (700, 360), (50, 55, 62))
    bd = ImageDraw.Draw(bg)
    for x in range(0, 700, 22):
        bd.line((x, 0, x - 140, 360), fill=(95, 98, 104), width=3)
    bg.paste(rot, (180, 110))

    buf = BytesIO()
    bg.save(buf, "JPEG")
    prep, _ = preparar(buf.getvalue())
    res = ocr_service.reconocer_placa(prep, "inclinada.jpg")
    assert res["success"] is True
    assert res["placa"] == "PBC1234"
    assert res["confianza"] is None or (0.0 <= res["confianza"] <= 1.0)

    # Imagen negativa sin placa
    neg = Image.new("RGB", (640, 360), (45, 50, 58))
    buf_neg = BytesIO()
    neg.save(buf_neg, "JPEG")
    prep_neg, _ = preparar(buf_neg.getvalue())
    res_neg = ocr_service.reconocer_placa(prep_neg, "vacia.jpg")
    assert res_neg["success"] is False
    assert res_neg["placa"] is None
