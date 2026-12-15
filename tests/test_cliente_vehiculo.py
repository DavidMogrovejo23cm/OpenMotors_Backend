"""Pruebas de autorización y creación de vehículo propio por parte del rol CLIENTE."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.main import app
from app.core.database import Base, get_db
from app.core.security import create_access_token
from app.modules.usuarios.models import Usuario
from app.modules.roles.models import Rol, UsuarioRol
from app.modules.vehiculos.models import Vehiculo


@pytest.fixture
def entorno_clientes():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([Rol(id_rol=1, nombre="ADMIN"), Rol(id_rol=2, nombre="CLIENTE")])
        db.add_all(
            [
                Usuario(id_usuario=1, nombre_completo="Admin Demo", nombre_usuario="admin", correo="admin@test.local", contrasena="unused"),
                Usuario(id_usuario=2, nombre_completo="Cliente Uno", nombre_usuario="cli1", correo="cli1@test.local", contrasena="unused"),
                Usuario(id_usuario=3, nombre_completo="Cliente Dos", nombre_usuario="cli2", correo="cli2@test.local", contrasena="unused"),
            ]
        )
        db.flush()
        db.add_all(
            [
                UsuarioRol(id_usuario=1, id_rol=1, estado=1),
                UsuarioRol(id_usuario=2, id_rol=2, estado=1),
                UsuarioRol(id_usuario=3, id_rol=2, estado=1),
            ]
        )
        db.add(Vehiculo(id_vehiculo=1, placa="PBX-9999", marca="Kia", modelo="Rio", anio=2021, id_usuario=3))
        db.commit()

    def session():
        with Session(engine) as db:
            yield db

    prev = app.dependency_overrides.copy()
    app.dependency_overrides[get_db] = session
    headers = {
        "cli1": {"Authorization": "Bearer " + create_access_token(2, "cli1", "cli1@test.local")},
        "cli2": {"Authorization": "Bearer " + create_access_token(3, "cli2", "cli2@test.local")},
    }
    client = TestClient(app, raise_server_exceptions=True)
    try:
        yield client, headers
    finally:
        client.close()
        app.dependency_overrides.clear()
        app.dependency_overrides.update(prev)
        engine.dispose()


def test_cliente_puede_registrar_su_propio_vehiculo(entorno_clientes):
    client, headers = entorno_clientes
    resp = client.post(
        "/api/carros",
        headers=headers["cli1"],
        json={
            "placa": "PBA-1234",
            "marca": "Toyota",
            "modelo": "Corolla",
            "anio": 2023,
            "tipo_vehiculo": "Sedán",
            "kilometraje": 15000,
            "id_usuario": 2,
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["placa"] == "PBA-1234"
    assert body["id_usuario"] == 2

    listado = client.get("/api/vehiculos/usuario/2", headers=headers["cli1"])
    assert listado.status_code == 200
    assert any(v["placa"] == "PBA-1234" for v in listado.json())


def test_cliente_no_puede_registrar_vehiculo_en_cuenta_ajena(entorno_clientes):
    client, headers = entorno_clientes
    resp = client.post(
        "/api/vehiculos",
        headers=headers["cli1"],
        json={
            "placa": "PBA-5678",
            "marca": "Chevrolet",
            "modelo": "Onix",
            "anio": 2022,
            "tipo_vehiculo": "Sedán",
            "kilometraje": 8000,
            "id_usuario": 3,
        },
    )
    assert resp.status_code == 403


def test_cliente_recibe_409_si_la_placa_ya_pertenece_a_otro_cliente(entorno_clientes):
    client, headers = entorno_clientes
    resp = client.post(
        "/api/vehiculos",
        headers=headers["cli1"],
        json={
            "placa": "PBX-9999",
            "marca": "Kia",
            "modelo": "Rio",
            "anio": 2021,
            "tipo_vehiculo": "Sedán",
            "kilometraje": 20000,
            "id_usuario": 2,
        },
    )
    assert resp.status_code == 409
