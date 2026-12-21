"""Pruebas de factura de proveedor obligatoria con foto/PDF e historial de compras en Kardex."""
from __future__ import annotations

import io
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.database import Base, get_db
from app.core.migrations import migrate_workshop_schema
from app.core.security import create_access_token, hash_password
from app.main import app
from app.modules.inventario.models import Categoria, MovimientoKardex
from app.modules.roles.models import Rol, UsuarioRol
from app.modules.taller.models import Tipo
from app.modules.usuarios.models import Usuario
from app.modules.vehiculos.models import Vehiculo


def _png_valido() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), color=(15, 118, 110)).save(buf, format="PNG")
    return buf.getvalue()


def _pdf_valido() -> bytes:
    return (
        b"%PDF-1.4\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >>\nendobj\n"
        b"xref\n0 4\n"
        b"0000000000 65535 f \n"
        b"0000000009 00000 n \n"
        b"0000000058 00000 n \n"
        b"0000000115 00000 n \n"
        b"trailer\n<< /Size 4 /Root 1 0 R >>\n"
        b"startxref\n190\n%%EOF\n"
    )


@pytest.fixture()
def env_facturas(monkeypatch, tmp_path: Path):
    import app.shared.storage_service as storage_mod

    monkeypatch.setattr(storage_mod, "LOCAL_UPLOAD_ROOT", tmp_path / "uploads")

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)

    with Session(engine) as db:
        db.add_all([
            Rol(id_rol=1, nombre="ADMIN"),
            Rol(id_rol=2, nombre="CLIENTE"),
            Rol(id_rol=3, nombre="MECANICO"),
        ])
        db.add_all([
            Usuario(
                id_usuario=1,
                nombre_completo="Admin Facturas",
                nombre_usuario="admin_fac",
                correo="admin.fac@test.local",
                contrasena=hash_password("Admin1234!"),
                activo=True,
            ),
            Usuario(
                id_usuario=2,
                nombre_completo="Cliente Taller",
                nombre_usuario="cli_fac",
                correo="cli.fac@test.local",
                contrasena=hash_password("Cliente123!"),
                cedula="1710034065",
                telefono="0991112233",
                activo=True,
            ),
        ])
        db.flush()
        db.add_all([
            UsuarioRol(id_usuario=1, id_rol=1, estado=1),
            UsuarioRol(id_usuario=2, id_rol=2, estado=1),
        ])
        db.add(Categoria(id_categoria=1, nombre="Lubricantes", descripcion="Aceites y fluidos"))
        db.add(Tipo(id_tipo=1, nombre="Cambio de aceite", descripcion="Mantenimiento"))
        db.add(
            Vehiculo(
                id_vehiculo=1,
                nombre_vehiculo="Toyota Hilux",
                placa="ABC-1234",
                marca="Toyota",
                modelo="Hilux",
                anio=2022,
                tipo_vehiculo="CAMIONETA",
                id_usuario=2,
            )
        )
        db.commit()

    def _override_db():
        with Session(engine) as db:
            yield db

    prev = app.dependency_overrides.copy()
    app.dependency_overrides[get_db] = _override_db

    client = TestClient(app)
    headers_admin = {
        "Authorization": f"Bearer {create_access_token(1, 'admin_fac', 'admin.fac@test.local')}",
    }
    try:
        yield client, headers_admin, engine
    finally:
        client.close()
        app.dependency_overrides.clear()
        app.dependency_overrides.update(prev)
        engine.dispose()


def _subir_comprobante(client: TestClient, headers: dict, nombre: str, contenido: bytes, mime: str) -> str:
    res = client.post(
        "/api/kardex/subir-factura-proveedor",
        files={"archivo": (nombre, contenido, mime)},
        headers=headers,
    )
    assert res.status_code == 200, res.text
    url = res.json()["url"]
    assert url.startswith("/api/archivos/compras_proveedores/")
    return url


def test_crear_producto_con_stock_exige_factura_y_registra_primera_factura(env_facturas):
    client, h_admin, engine = env_facturas
    png_bytes = _png_valido()
    url_foto = _subir_comprobante(client, h_admin, "factura_inicial.png", png_bytes, "image/png")

    base_payload = {
        "codigo_personal": "ACE-5W30-01",
        "codigo_barras": "7861234567890",
        "nombre": "Aceite Sintético 5W30",
        "marca": "Mobil",
        "proveedor": "Lubricantes del Sur",
        "costo": 18.5,
        "pvp": 29.0,
        "stock": 6,
        "id_categoria": 1,
        "exigir_factura": True,
    }

    # 1. Falta número de factura y comprobante -> 400
    r_sin_nada = client.post("/api/productos", json=base_payload, headers=h_admin)
    assert r_sin_nada.status_code == 400
    assert "obligatorios" in r_sin_nada.text

    # 2. Falta foto/PDF -> 400
    r_sin_foto = client.post(
        "/api/productos",
        json={**base_payload, "numero_factura_proveedor": "FAC-001-0001"},
        headers=h_admin,
    )
    assert r_sin_foto.status_code == 400
    assert "obligatorios" in r_sin_foto.text

    # 3. Falta número de factura (incluso sin flag explícito por envío parcial) -> 400
    r_parcial = client.post(
        "/api/productos",
        json={**base_payload, "exigir_factura": False, "comprobante_url": url_foto},
        headers=h_admin,
    )
    assert r_parcial.status_code == 400

    # Verificar que no quedó creado ningún producto huérfano
    assert client.get("/api/productos", headers=h_admin).json() == []

    # 4. Con factura + comprobante subido -> 201 y movimiento inicial registrado con factura y proveedor
    r_ok = client.post(
        "/api/productos",
        json={
            **base_payload,
            "numero_factura_proveedor": "  FAC-001-0001  ",
            "comprobante_url": url_foto,
        },
        headers=h_admin,
    )
    assert r_ok.status_code == 201, r_ok.text
    prod = r_ok.json()
    assert prod["stock"] == 6
    id_producto = prod["id_producto"]

    hist = client.get(
        f"/api/kardex/movimientos/paginado?solo_con_factura=true&id_producto={id_producto}",
        headers=h_admin,
    )
    assert hist.status_code == 200, hist.text
    data = hist.json()
    assert data["total"] == 1
    mov = data["items"][0]
    assert mov["tipo_movimiento"] == "ENTRADA"
    assert mov["origen"] == "COMPRA_PROVEEDOR"
    assert mov["numero_factura_proveedor"] == "FAC-001-0001"
    assert mov["comprobante_url"] == url_foto
    assert mov["proveedor"] == "Lubricantes del Sur"

    # 5. Descargar comprobante vía /api/archivos/... requiere JWT válido y devuelve bytes reales
    assert client.get(url_foto).status_code == 401
    r_dl = client.get(url_foto, headers=h_admin)
    assert r_dl.status_code == 200
    assert r_dl.content == png_bytes


def test_crear_producto_con_stock_cero_no_exige_factura(env_facturas):
    client, h_admin, _ = env_facturas

    r_ok = client.post(
        "/api/productos",
        json={
            "codigo_personal": "FIL-ACE-00",
            "nombre": "Filtro de Aceite Genérico",
            "costo": 4.0,
            "pvp": 8.0,
            "stock": 0,
            "id_categoria": 1,
            "exigir_factura": True,
        },
        headers=h_admin,
    )
    assert r_ok.status_code == 201, r_ok.text
    prod = r_ok.json()
    assert prod["stock"] == 0

    hist = client.get(
        f"/api/kardex/movimientos/paginado?id_producto={prod['id_producto']}",
        headers=h_admin,
    )
    assert hist.status_code == 200
    assert hist.json()["total"] == 0


def test_varios_ingresos_conservan_historial_facturas_y_busqueda(env_facturas):
    client, h_admin, _ = env_facturas

    # Crear producto inicial con stock 0
    r_prod = client.post(
        "/api/productos",
        json={
            "codigo_personal": "ACE-10W40",
            "codigo_barras": "7869988776655",
            "nombre": "Aceite Mineral 10W40",
            "costo": 10.0,
            "pvp": 17.5,
            "stock": 0,
            "id_categoria": 1,
        },
        headers=h_admin,
    )
    assert r_prod.status_code == 201, r_prod.text
    id_prod = r_prod.json()["id_producto"]

    png_bytes = _png_valido()
    pdf_bytes = _pdf_valido()
    foto_a = _subir_comprobante(client, h_admin, "factura_a.png", png_bytes, "image/png")
    foto_b = _subir_comprobante(client, h_admin, "factura_b.pdf", pdf_bytes, "application/pdf")

    # Rechazar entrada con exigir_factura=True si falta factura o foto
    r_fail_sin_fac = client.post(
        "/api/kardex/entrada",
        json={
            "codigo_barras": "7869988776655",
            "cantidad": 5,
            "proveedor": "Proveedor Alpha",
            "comprobante_url": foto_a,
            "motivo": "Ingreso sin número de factura",
            "exigir_factura": True,
        },
        headers=h_admin,
    )
    assert r_fail_sin_fac.status_code == 400
    assert "obligatorios" in r_fail_sin_fac.text

    r_fail_sin_foto = client.post(
        "/api/kardex/entrada",
        json={
            "codigo_barras": "7869988776655",
            "cantidad": 5,
            "proveedor": "Proveedor Alpha",
            "numero_factura_proveedor": "FAC-A-101",
            "motivo": "Ingreso sin foto",
            "exigir_factura": True,
        },
        headers=h_admin,
    )
    assert r_fail_sin_foto.status_code == 400
    assert "obligatorios" in r_fail_sin_foto.text

    # Compra A: Factura A / Proveedor A / Foto A
    r_comp_a = client.post(
        "/api/kardex/entrada",
        json={
            "codigo_barras": "7869988776655",
            "cantidad": 10,
            "costo_unitario": 10.5,
            "proveedor": "Distribuidora Alpha",
            "numero_factura_proveedor": "FAC-A-101",
            "comprobante_url": foto_a,
            "motivo": "Primera compra de aceite",
            "exigir_factura": True,
        },
        headers=h_admin,
    )
    assert r_comp_a.status_code == 201, r_comp_a.text
    assert r_comp_a.json()["stock_nuevo"] == 10

    # Compra B: Factura B / Proveedor B / PDF B
    r_comp_b = client.post(
        "/api/kardex/entrada",
        json={
            "codigo_barras": "7869988776655",
            "cantidad": 15,
            "costo_unitario": 11.0,
            "proveedor": "Importadora Beta",
            "numero_factura_proveedor": "FAC-B-202",
            "comprobante_url": foto_b,
            "motivo": "Segunda compra de aceite",
            "exigir_factura": True,
        },
        headers=h_admin,
    )
    assert r_comp_b.status_code == 201, r_comp_b.text
    assert r_comp_b.json()["stock_nuevo"] == 25

    # Movimiento sin factura (legacy entrada + salida + ajuste) no deben aparecer en solo_con_factura=true
    r_legacy = client.post(
        "/api/kardex/entrada",
        json={
            "codigo_barras": "7869988776655",
            "cantidad": 2,
            "motivo": "Ingreso legacy sin factura",
        },
        headers=h_admin,
    )
    assert r_legacy.status_code == 201
    r_sal = client.post(
        "/api/kardex/salida",
        json={
            "codigo_barras": "7869988776655",
            "cantidad": 3,
            "motivo": "Despacho a taller",
        },
        headers=h_admin,
    )
    assert r_sal.status_code == 200

    # Consultar historial solo_con_factura=true filtrado por id_producto
    r_hist = client.get(
        f"/api/kardex/movimientos/paginado?solo_con_factura=true&id_producto={id_prod}",
        headers=h_admin,
    )
    assert r_hist.status_code == 200, r_hist.text
    hist_data = r_hist.json()
    assert hist_data["total"] == 2
    items = hist_data["items"]
    assert len(items) == 2

    # Ambas entradas históricas conservan su propio proveedor, factura y comprobante sin sobrescribirse
    por_factura = {m["numero_factura_proveedor"]: m for m in items}
    assert set(por_factura.keys()) == {"FAC-A-101", "FAC-B-202"}
    assert por_factura["FAC-A-101"]["proveedor"] == "Distribuidora Alpha"
    assert por_factura["FAC-A-101"]["comprobante_url"] == foto_a
    assert por_factura["FAC-B-202"]["proveedor"] == "Importadora Beta"
    assert por_factura["FAC-B-202"]["comprobante_url"] == foto_b

    # Búsqueda por número de factura
    r_busq_fac = client.get(
        f"/api/kardex/movimientos/paginado?solo_con_factura=true&id_producto={id_prod}&codigo=FAC-A-101",
        headers=h_admin,
    )
    assert r_busq_fac.status_code == 200
    assert r_busq_fac.json()["total"] == 1
    assert r_busq_fac.json()["items"][0]["proveedor"] == "Distribuidora Alpha"

    # Búsqueda por nombre de proveedor
    r_busq_prov = client.get(
        f"/api/kardex/movimientos/paginado?solo_con_factura=true&id_producto={id_prod}&codigo=Importadora%20Beta",
        headers=h_admin,
    )
    assert r_busq_prov.status_code == 200
    assert r_busq_prov.json()["total"] == 1
    assert r_busq_prov.json()["items"][0]["numero_factura_proveedor"] == "FAC-B-202"

    # Listado plano y exportación CSV con solo_con_factura=true y columna Proveedor
    r_list = client.get(
        f"/api/kardex/movimientos?solo_con_factura=true&id_producto={id_prod}",
        headers=h_admin,
    )
    assert r_list.status_code == 200
    assert r_list.headers.get("X-Total-Count") == "2"
    assert len(r_list.json()) == 2

    r_csv = client.get(
        f"/api/kardex/exportar?solo_con_factura=true&id_producto={id_prod}",
        headers=h_admin,
    )
    assert r_csv.status_code == 200
    csv_lines = r_csv.text.strip().splitlines()
    assert len(csv_lines) == 3  # cabecera + 2 facturas
    assert "Proveedor" in csv_lines[0]
    assert "Distribuidora Alpha" in r_csv.text
    assert "Importadora Beta" in r_csv.text

    # Descargar ambos archivos (foto PNG y PDF) con JWT admin
    dl_a = client.get(foto_a, headers=h_admin)
    assert dl_a.status_code == 200
    assert dl_a.content == png_bytes
    dl_b = client.get(foto_b, headers=h_admin)
    assert dl_b.status_code == 200
    assert dl_b.content == pdf_bytes
    assert dl_b.headers["content-type"].startswith("application/pdf")


def test_devolucion_taller_no_exige_factura_proveedor(env_facturas):
    client, h_admin, _ = env_facturas

    r_reg = client.post(
        "/api/registros",
        json={"id_vehiculo": 1, "flujo_integrado": False},
        headers=h_admin,
    )
    assert r_reg.status_code == 201, r_reg.text
    id_reg = r_reg.json()["id_registro"]

    r_prod = client.post(
        "/api/productos",
        json={
            "codigo_personal": "PAST-FR-01",
            "codigo_barras": "7860000111222",
            "nombre": "Pastillas Freno",
            "costo": 15.0,
            "pvp": 28.0,
            "stock": 10,
            "id_categoria": 1,
        },
        headers=h_admin,
    )
    assert r_prod.status_code == 201, r_prod.text
    id_prod = r_prod.json()["id_producto"]

    r_sal = client.post(
        "/api/kardex/salida",
        json={
            "codigo_barras": "7860000111222",
            "cantidad": 3,
            "id_registro": id_reg,
            "origen": "TALLER_ORDEN",
            "motivo": "Repuesto entregado a mecánica",
        },
        headers=h_admin,
    )
    assert r_sal.status_code == 200, r_sal.text

    # Devolución desde taller con exigir_factura=True NO debe exigir factura ni comprobante
    r_dev = client.post(
        "/api/kardex/entrada",
        json={
            "codigo_barras": "7860000111222",
            "cantidad": 1,
            "id_registro": id_reg,
            "origen": "DEVOLUCION_TALLER",
            "motivo": "Sobrante devuelto a bodega",
            "exigir_factura": True,
        },
        headers=h_admin,
    )
    assert r_dev.status_code == 201, r_dev.text
    dev_data = r_dev.json()
    assert dev_data["stock_nuevo"] == 8
    assert dev_data["movimiento"]["origen"] == "DEVOLUCION_TALLER"
    assert dev_data["movimiento"]["numero_factura_proveedor"] is None
    assert dev_data["movimiento"]["comprobante_url"] is None
    assert dev_data["movimiento"]["proveedor"] is None

    # No aparece en el historial de compras con factura
    r_hist = client.get(
        f"/api/kardex/movimientos/paginado?solo_con_factura=true&id_producto={id_prod}",
        headers=h_admin,
    )
    assert r_hist.status_code == 200
    assert r_hist.json()["total"] == 0


def test_migracion_idempotente_agrega_proveedor_movimientos_kardex():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE movimientos_kardex ("
                    "id_movimiento INTEGER PRIMARY KEY, "
                    "id_producto INTEGER NOT NULL, "
                    "tipo_movimiento VARCHAR(20) NOT NULL, "
                    "cantidad INTEGER NOT NULL)"
                )
            )
        migrate_workshop_schema(engine)
        migrate_workshop_schema(engine)
        cols = {c["name"] for c in inspect(engine).get_columns("movimientos_kardex")}
        assert "proveedor" in cols
    finally:
        engine.dispose()
