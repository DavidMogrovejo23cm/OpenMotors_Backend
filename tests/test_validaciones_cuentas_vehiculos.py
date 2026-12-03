"""Pruebas de usuario automático único, validaciones de cuenta, autenticación y asociación vehículo-propietario."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.core.database import Base, SessionLocal, engine
from app.core.seeder import init_db_and_seed
from app.main import app
from app.modules.sistema.auditoria import AuditoriaOperacion


@pytest.fixture()
def client():
    Base.metadata.drop_all(bind=engine)
    init_db_and_seed()
    with TestClient(app) as c:
        yield c


def _login_admin(client: TestClient) -> dict[str, str]:
    r = client.post("/api/usuarios/login", json={"nombre_usuario": "admin", "contrasena": "123456"})
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['token']}"}


def test_usuario_automatico_unico_y_validaciones_registro_y_login(client: TestClient):
    # 1. Sugerencia automática limpia a partir de nombre y apellido con tildes/ñ
    s1 = client.get("/api/usuarios/sugerir-usuario", params={"nombre_completo": "María José Núñez"})
    assert s1.status_code == 200, s1.text
    assert s1.json()["nombre_usuario"] == "maria.nunez"
    assert s1.json()["disponible"] is True

    # 2. Validaciones estrictas en registro público: nombre solo letras, contraseña débil, cédula EC Módulo 10, celular EC, correo válido
    base_payload = {
        "nombre_completo": "María José Núñez",
        "correo": "maria.nunez@gmail.com",
        "contrasena": "ClaveFuerte123!",
        "cedula": "1712345600",
        "telefono": "0991234567",
        "ciudad": "Quito",
        "direccion": "Av. Amazonas y Patria",
    }

    assert client.post("/api/usuarios/registro", json={**base_payload, "nombre_completo": "María123 Núñez"}).status_code == 400
    assert client.post("/api/usuarios/registro", json={**base_payload, "nombre_completo": "María@ Núñez"}).status_code == 400
    assert client.post("/api/usuarios/registro", json={**base_payload, "ciudad": "Quito 123"}).status_code == 400
    assert client.post("/api/usuarios/registro", json={**base_payload, "contrasena": "debil"}).status_code == 400
    assert client.post("/api/usuarios/registro", json={**base_payload, "contrasena": "sinmayuscula1"}).status_code == 400
    assert client.post("/api/usuarios/registro", json={**base_payload, "cedula": "9912345678"}).status_code == 400
    assert client.post("/api/usuarios/registro", json={**base_payload, "cedula": "1712345678"}).status_code == 400  # dígito verificador inválido
    assert client.post("/api/usuarios/registro", json={**base_payload, "cedula": "12345"}).status_code == 400
    assert client.post("/api/usuarios/registro", json={**base_payload, "telefono": "12345"}).status_code == 400
    assert client.post("/api/usuarios/registro", json={**base_payload, "telefono": "1234567890"}).status_code == 400  # no es 09...
    assert client.post("/api/usuarios/registro", json={**base_payload, "telefono": "0999999999"}).status_code == 400
    assert client.post("/api/usuarios/registro", json={**base_payload, "correo": "correo-invalido"}).status_code == 400
    assert client.post("/api/usuarios/registro", json={**base_payload, "correo": "maria@gamil.com"}).status_code == 400
    assert client.post("/api/usuarios/registro", json={**base_payload, "correo": "maria@gmail.con"}).status_code == 400

    # 3. Registro válido SIN nombre_usuario -> genera "maria.nunez" automáticamente
    r1 = client.post("/api/usuarios/registro", json=base_payload)
    assert r1.status_code == 201, r1.text
    u1 = r1.json()["usuario"]
    assert u1["nombre_usuario"] == "maria.nunez"

    # 4. Segundo registro con el mismo nombre y apellido -> genera "maria.nunez2" único (probando RUC natural válido)
    s2 = client.get("/api/usuarios/sugerir-usuario", params={"nombre_completo": "María José Núñez"})
    assert s2.status_code == 200
    assert s2.json()["nombre_usuario"] == "maria.nunez2"

    r2 = client.post(
        "/api/usuarios/registro",
        json={
            **base_payload,
            "correo": "maria.nunez2@gmail.com",
            "cedula": "1710034065001",
            "telefono": "+593991234567",
        },
    )
    assert r2.status_code == 201, r2.text
    assert r2.json()["usuario"]["nombre_usuario"] == "maria.nunez2"

    # 5. Autenticación por usuario generado y por correo
    login_usr = client.post("/api/usuarios/login", json={"nombre_usuario": "maria.nunez", "contrasena": "ClaveFuerte123!"})
    assert login_usr.status_code == 200
    login_mail = client.post("/api/usuarios/login", json={"correo": "maria.nunez@gmail.com", "contrasena": "ClaveFuerte123!"})
    assert login_mail.status_code == 200
    assert client.post("/api/usuarios/login", json={"nombre_usuario": "maria.nunez", "contrasena": "Incorrecta123!"}).status_code == 401


def test_edicion_cuenta_validaciones_y_actualizacion_datos(client: TestClient):
    h_admin = _login_admin(client)

    # Crear cuenta cliente
    r = client.post(
        "/api/usuarios/registro",
        json={
            "nombre_completo": "Carlos Andrade",
            "correo": "carlos.andrade@gmail.com",
            "contrasena": "Password123!",
            "cedula": "1712345618",
            "telefono": "0991112233",
            "direccion": "Av. 10 de Agosto",
        },
    )
    assert r.status_code == 201
    uid = r.json()["usuario"]["id_usuario"]
    tok = client.post("/api/usuarios/login", json={"correo": "carlos.andrade@gmail.com", "contrasena": "Password123!"}).json()["token"]
    h_cli = {"Authorization": f"Bearer {tok}"}

    # Rechazar datos inválidos al editar cuenta
    assert client.put(f"/api/usuarios/{uid}", json={"nombre_completo": "Carlos 99"}, headers=h_cli).status_code == 400
    assert client.put(f"/api/usuarios/{uid}", json={"telefono": "abc"}, headers=h_cli).status_code == 400
    assert client.put(f"/api/usuarios/{uid}", json={"telefono": "0812345678"}, headers=h_cli).status_code == 400
    assert client.put(f"/api/usuarios/{uid}", json={"cedula": "9999999999"}, headers=h_cli).status_code == 400
    assert client.put(f"/api/usuarios/{uid}", json={"cedula": "1712345610"}, headers=h_cli).status_code == 400
    assert client.put(f"/api/usuarios/{uid}", json={"correo": "mal-correo"}, headers=h_cli).status_code == 400
    assert client.put(f"/api/usuarios/{uid}", json={"contrasena": "123456"}, headers=h_cli).status_code == 400

    # Actualizar cuenta propia con datos válidos
    upd = client.put(
        f"/api/usuarios/{uid}",
        json={
            "nombre_completo": "Carlos Eduardo Andrade",
            "nombre_usuario": "carlos.andrade.ec",
            "correo": "carlos.nuevo@gmail.com",
            "telefono": "0987654321",
            "cedula": "1712345626",
            "ciudad": "Cuenca",
            "direccion": "Calle Larga 100",
        },
        headers=h_cli,
    )
    assert upd.status_code == 200, upd.text
    body = upd.json()
    assert body["nombre_completo"] == "Carlos Eduardo Andrade"
    assert body["nombre_usuario"] == "carlos.andrade.ec"
    assert body["correo"] == "carlos.nuevo@gmail.com"
    assert body["telefono"] == "0987654321"
    assert body["cedula"] == "1712345626"
    assert body["ciudad"] == "Cuenca"

    # Admin también puede ver los cambios persistidos
    got = client.get(f"/api/usuarios/{uid}", headers=h_admin)
    assert got.status_code == 200
    assert got.json()["nombre_usuario"] == "carlos.andrade.ec"


def test_edicion_vehiculo_validaciones_y_asociacion_propietario(client: TestClient):
    h_admin = _login_admin(client)

    # Crear dos clientes propietarios
    c1 = client.post(
        "/api/usuarios/clientes",
        json={"nombre_completo": "Ana Torres", "correo": "ana.torres@gmail.com", "cedula": "1712345634", "telefono": "0991112201"},
        headers=h_admin,
    )
    c2 = client.post(
        "/api/usuarios/clientes",
        json={"nombre_completo": "Luis Vega", "correo": "luis.vega@gmail.com", "cedula": "1712345642", "telefono": "0991112202"},
        headers=h_admin,
    )
    assert c1.status_code == 201 and c2.status_code == 201
    id_c1 = c1.json()["usuario"]["id_usuario"]
    id_c2 = c2.json()["usuario"]["id_usuario"]

    # Rechazar vehículo con color numérico o VIN inválido
    assert client.post(
        "/api/vehiculos",
        json={"placa": "PBA-1234", "marca": "Toyota", "modelo": "Yaris", "anio": 2022, "color": "Rojo 123", "id_usuario": id_c1},
        headers=h_admin,
    ).status_code == 400
    assert client.post(
        "/api/vehiculos",
        json={"placa": "PBA-1234", "marca": "Toyota", "modelo": "Yaris", "anio": 2022, "vin": "INVALID-O-Q", "id_usuario": id_c1},
        headers=h_admin,
    ).status_code == 400

    # Rechazar vehículo con placa inválida o propietario inexistente
    assert client.post(
        "/api/vehiculos",
        json={"placa": "123456", "marca": "Toyota", "modelo": "Yaris", "anio": 2022, "id_usuario": id_c1},
        headers=h_admin,
    ).status_code == 400
    assert client.post(
        "/api/vehiculos",
        json={"placa": "PBA-1234", "marca": "Toyota", "modelo": "Yaris", "anio": 2022, "id_usuario": 999999},
        headers=h_admin,
    ).status_code == 404

    # Crear vehículo asociado a Cliente 1
    rv = client.post(
        "/api/vehiculos",
        json={"placa": "pba-1234", "marca": "Toyota", "modelo": "Yaris", "anio": 2022, "kilometraje": 15000, "id_usuario": id_c1},
        headers=h_admin,
    )
    assert rv.status_code == 201, rv.text
    veh = rv.json()
    vid = veh["id_vehiculo"]
    assert veh["placa"] == "PBA-1234"
    assert veh["id_usuario"] == id_c1
    assert veh["usuario"]["nombre_completo"] == "Ana Torres"

    # Editar datos del vehículo y reasociar propietario a Cliente 2
    assert client.put(f"/api/vehiculos/{vid}", json={"placa": "XX"}, headers=h_admin).status_code == 400
    upd = client.put(
        f"/api/vehiculos/{vid}",
        json={
            "placa": "PBA-5678",
            "marca": "Toyota",
            "modelo": "Corolla Cross",
            "anio": 2023,
            "kilometraje": 18500,
            "color": "Gris Metálico",
            "id_usuario": id_c2,
        },
        headers=h_admin,
    )
    assert upd.status_code == 200, upd.text
    v_upd = upd.json()
    assert v_upd["placa"] == "PBA-5678"
    assert v_upd["modelo"] == "Corolla Cross"
    assert v_upd["id_usuario"] == id_c2
    assert v_upd["usuario"]["id_usuario"] == id_c2
    assert v_upd["usuario"]["nombre_completo"] == "Luis Vega"

    # Verificar persistencia en GET /api/vehiculos/usuario/{id} y auditoría de cambio de propietario
    assert len(client.get(f"/api/vehiculos/usuario/{id_c1}", headers=h_admin).json()) == 0
    lista_c2 = client.get(f"/api/vehiculos/usuario/{id_c2}", headers=h_admin).json()
    assert len(lista_c2) == 1 and lista_c2[0]["placa"] == "PBA-5678"

    with SessionLocal() as db:
        ev = db.query(AuditoriaOperacion).filter_by(accion="VEHICULO_PROPIETARIO_ACTUALIZADO", id_referencia=vid).first()
        assert ev is not None


def test_crear_cliente_con_contrasena_directa_y_alertas_stock(client: TestClient):
    h_admin = _login_admin(client)

    # 1. Crear cliente pasando contraseña directa (sin contraseña temporal)
    res_cli = client.post(
        "/api/usuarios/clientes",
        json={
            "nombre_completo": "Elena Castro",
            "correo": "elena.castro@gmail.com",
            "contrasena": "MiClaveFuerte2026!",
            "cedula": "1712345659",
            "telefono": "0998887766",
        },
        headers=h_admin,
    )
    assert res_cli.status_code == 201, res_cli.text
    usr = res_cli.json()["usuario"]
    assert usr["nombre_usuario"] == "elena.castro"

    # El cliente puede autenticarse inmediatamente con la contraseña elegida
    res_login = client.post(
        "/api/usuarios/login",
        json={"nombre_usuario": "elena.castro", "contrasena": "MiClaveFuerte2026!"},
    )
    assert res_login.status_code == 200, res_login.text

    # 2. Alertas de stock bajo mínimo y sin stock
    cats = client.get("/api/categorias", headers=h_admin).json()
    id_cat = cats[0]["id_categoria"] if cats else client.post(
        "/api/categorias", json={"nombre": "Repuestos Test"}, headers=h_admin
    ).json()["id_categoria"]

    p_res = client.post(
        "/api/productos",
        json={
            "codigo_personal": "ALR-STOCK-01",
            "nombre": "Banda de distribución",
            "id_categoria": id_cat,
            "costo": 15.0,
            "pvp": 30.0,
            "stock": 5,
            "stock_minimo": 2,
        },
        headers=h_admin,
    )
    assert p_res.status_code == 201, p_res.text
    pid = p_res.json()["id_producto"]
    assert p_res.json()["alerta_stock_minimo"] is False
    assert p_res.json()["sin_stock"] is False

    # Bajar stock a 2 (bajo mínimo) mediante salida real de Kardex → alerta_stock_minimo=True, sin_stock=False
    sal_low = client.post(
        "/api/kardex/salida",
        json={"codigo": "ALR-STOCK-01", "cantidad": 3, "motivo": "Prueba alerta bajo mínimo"},
        headers=h_admin,
    )
    assert sal_low.status_code == 200, sal_low.text
    assert sal_low.json()["alerta_stock_minimo"] is True
    assert sal_low.json()["sin_stock"] is False

    alertas_low = client.get("/api/kardex/alertas-stock", headers=h_admin).json()
    assert any(a["id_producto"] == pid and a["alerta_stock_minimo"] is True and a["sin_stock"] is False for a in alertas_low)

    # Bajar stock a 0 (sin stock) mediante salida real de Kardex → sin_stock=True
    sal_zero = client.post(
        "/api/kardex/salida",
        json={"codigo": "ALR-STOCK-01", "cantidad": 2, "motivo": "Prueba alerta sin stock"},
        headers=h_admin,
    )
    assert sal_zero.status_code == 200, sal_zero.text
    assert sal_zero.json()["alerta_stock_minimo"] is True
    assert sal_zero.json()["sin_stock"] is True
    assert "sin existencias" in (sal_zero.json()["mensaje_alerta"] or "").lower()

    alertas_zero = client.get("/api/kardex/alertas-stock", headers=h_admin).json()
    assert any(a["id_producto"] == pid and a["sin_stock"] is True for a in alertas_zero)
