"""Pruebas del módulo de Herramientas: subida de foto, permisos de acceso y validaciones."""

from __future__ import annotations

import io
from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.modules.sistema.auditoria import AuditoriaOperacion
from tests.test_permisos import api  # noqa: F401


def _crear_imagen_bytes(fmt: str = "PNG") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (30, 120, 210)).save(buf, format=fmt)
    return buf.getvalue()


def test_subida_y_lectura_foto_herramienta_y_permisos(api, tmp_path, monkeypatch):  # noqa: F811
    client, headers, _ = api
    monkeypatch.setattr("app.shared.storage_service.LOCAL_UPLOAD_ROOT", tmp_path / "uploads")
    monkeypatch.setattr("app.shared.storage_service.storage_service._supabase_configured", lambda: False)

    auth_admin = {"Authorization": headers[1]["Authorization"]}
    auth_mecanico = {"Authorization": headers[2]["Authorization"]}
    auth_cliente = {"Authorization": headers[4]["Authorization"]}

    png_bytes = _crear_imagen_bytes("PNG")
    jpg_bytes = _crear_imagen_bytes("JPEG")

    # ADMIN sube PNG (campo 'archivo') -> 200
    r_png = client.post(
        "/api/herramientas/upload",
        files={"archivo": ("torquimetro.png", png_bytes, "image/png")},
        headers=auth_admin,
    )
    assert r_png.status_code == 200, r_png.text
    url_png = r_png.json()["url"]
    assert url_png.startswith("/api/archivos/herramientas/")

    # ADMIN sube JPEG (campo 'file') -> 200
    r_jpg = client.post(
        "/api/herramientas/upload",
        files={"file": ("escaner.jpg", jpg_bytes, "image/jpeg")},
        headers=auth_admin,
    )
    assert r_jpg.status_code == 200, r_jpg.text
    url_jpg = r_jpg.json()["url"]
    assert url_jpg.startswith("/api/archivos/herramientas/")

    # Rechazo 400 con archivo vacío, sin archivo o no-imagen
    r_sin_archivo = client.post("/api/herramientas/upload", headers=auth_admin)
    assert r_sin_archivo.status_code == 400

    r_vacio = client.post(
        "/api/herramientas/upload",
        files={"archivo": ("vacio.png", b"", "image/png")},
        headers=auth_admin,
    )
    assert r_vacio.status_code == 400

    r_txt = client.post(
        "/api/herramientas/upload",
        files={"archivo": ("script.txt", b"no es una imagen", "text/plain")},
        headers=auth_admin,
    )
    assert r_txt.status_code == 400

    r_fake_png = client.post(
        "/api/herramientas/upload",
        files={"archivo": ("falsa.png", b"\x89PNG\r\n\x1a\ncorrupta", "image/png")},
        headers=auth_admin,
    )
    assert r_fake_png.status_code == 400

    # Rechazo 403 para MECANICO y CLIENTE al intentar subir foto
    r_mec_upload = client.post(
        "/api/herramientas/upload",
        files={"archivo": ("torquimetro.png", png_bytes, "image/png")},
        headers=auth_mecanico,
    )
    assert r_mec_upload.status_code == 403

    r_cli_upload = client.post(
        "/api/herramientas/upload",
        files={"archivo": ("torquimetro.png", png_bytes, "image/png")},
        headers=auth_cliente,
    )
    assert r_cli_upload.status_code == 403

    # Lectura de la foto subida vía /api/archivos/herramientas/...
    r_get_admin = client.get(url_png, headers=auth_admin)
    assert r_get_admin.status_code == 200
    assert r_get_admin.content == png_bytes

    r_get_mec = client.get(url_png, headers=auth_mecanico)
    assert r_get_mec.status_code == 200
    assert r_get_mec.content == png_bytes

    r_get_cli = client.get(url_png, headers=auth_cliente)
    assert r_get_cli.status_code == 403

    r_get_anon = client.get(url_png)
    assert r_get_anon.status_code == 401


def test_creacion_edicion_herramienta_marca_modelo_ruta_imagen_sin_ubicacion(api):  # noqa: F811
    client, headers, engine = api

    payload_crear = {
        "codigo": "  h-torq_01.a  ",
        "nombre": "  Torquímetro Digital  ",
        "marca": "  Snap-On  ",
        "modelo": "  TECH2FR100  ",
        "numero_serie": "   ",
        "observaciones": "   ",
        "cantidad": 2,
        "ruta_imagen": "/api/archivos/herramientas/ejemplo.png",
    }
    r_create = client.post("/api/herramientas", json=payload_crear, headers=headers[1])
    assert r_create.status_code == 201, r_create.text
    creada = r_create.json()
    assert creada["codigo"] == "H-TORQ_01.A"
    assert creada["nombre"] == "Torquímetro Digital"
    assert creada["marca"] == "Snap-On"
    assert creada["modelo"] == "TECH2FR100"
    assert creada["ubicacion"] is None
    assert creada["numero_serie"] is None
    assert creada["observaciones"] is None
    assert creada["ruta_imagen"] == "/api/archivos/herramientas/ejemplo.png"

    # Edición usando alias rutaImagen y sin exigir ubicacion
    payload_editar = {
        "codigo": "H-TORQ_01.A",
        "nombre": "Torquímetro Digital Pro",
        "marca": "Snap-On",
        "modelo": "TECH3FR250",
        "cantidad": 3,
        "estado": "EN_MANTENIMIENTO",
        "rutaImagen": "https://cdn.example.com/herramientas/tech3.jpg",
    }
    r_edit = client.put(
        f"/api/herramientas/{creada['id_herramienta']}",
        json=payload_editar,
        headers=headers[1],
    )
    assert r_edit.status_code == 200, r_edit.text
    editada = r_edit.json()
    assert editada["nombre"] == "Torquímetro Digital Pro"
    assert editada["modelo"] == "TECH3FR250"
    assert editada["ruta_imagen"] == "https://cdn.example.com/herramientas/tech3.jpg"
    assert editada["ubicacion"] is None

    # Auditoría incluye marca y modelo
    with Session(engine) as db:
        audits = db.scalars(
            select(AuditoriaOperacion).where(AuditoriaOperacion.entidad == "Herramienta")
        ).all()
        assert len(audits) == 2
        assert "Snap-On" in (audits[0].detalle or "")
        assert "TECH2FR100" in (audits[0].detalle or "")
        assert "TECH3FR250" in (audits[1].detalle or "")


def test_validaciones_rechazadas_herramienta(api):  # noqa: F811
    client, headers, _ = api

    base = {
        "codigo": "HERR-100",
        "nombre": "Llave Dinamométrica",
        "cantidad": 1,
    }

    casos_invalidos = [
        {**base, "codigo": ""},
        {**base, "codigo": "   "},
        {**base, "codigo": "HERR 100"},
        {**base, "codigo": "HERR@100"},
        {**base, "codigo": "HERR/100"},
        {**base, "codigo": "A" * 61},
        {**base, "nombre": ""},
        {**base, "nombre": "   "},
        {**base, "nombre": "A"},
        {**base, "nombre": " A "},
        {**base, "cantidad": 0},
        {**base, "cantidad": -3},
        {**base, "cantidad": True},
        {**base, "cantidad": False},
        {**base, "ruta_imagen": "javascript:alert(1)"},
        {**base, "ruta_imagen": "archivo.png"},
        {**base, "ruta_imagen": "ftp://servidor/foto.png"},
    ]

    for payload in casos_invalidos:
        resp = client.post("/api/herramientas", json=payload, headers=headers[1])
        assert resp.status_code in (400, 422), (payload, resp.status_code, resp.text)
