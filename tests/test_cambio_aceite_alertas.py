import os
import pytest
from fastapi.testclient import TestClient

os.environ["DB_URL"] = "sqlite:///./test_cambio_aceite.sqlite"
os.environ["JWT_SECRET"] = "supersecretkeyforoiltesting123456789"

from app.main import app
from app.core.database import Base, engine
from app.core.seeder import init_db_and_seed


@pytest.fixture(scope="module")
def client():
    Base.metadata.drop_all(bind=engine)
    init_db_and_seed()
    with TestClient(app) as c:
        yield c
    if os.path.exists("./test_cambio_aceite.sqlite"):
        try:
            os.remove("./test_cambio_aceite.sqlite")
        except OSError:
            pass


def _login(client: TestClient, username: str, password: str = "123456") -> dict:
    res = client.post("/api/usuarios/login", json={"nombre_usuario": username, "contrasena": password})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['token']}"}


def test_flujo_completo_cambio_aceite_intervalo_personalizado_y_alertas(client: TestClient):
    h_admin = _login(client, "admin")
    h_cliente = _login(client, "cliente")

    # Obtener id del cliente demo
    users_res = client.get("/api/usuarios", headers=h_admin)
    assert users_res.status_code == 200
    cli = next(u for u in users_res.json() if u["nombre_usuario"] == "cliente")
    id_cliente = cli["id_usuario"]

    # Crear vehículo con 50.000 km
    v_res = client.post(
        "/api/vehiculos",
        json={
            "placa": "OBA-5050",
            "anio": 2023,
            "marca": "Chevrolet",
            "modelo": "Sail",
            "kilometraje": 50000,
            "cilindraje": 1500,
            "id_usuario": id_cliente,
        },
        headers=h_admin,
    )
    assert v_res.status_code == 201, v_res.text
    vid = v_res.json()["id_vehiculo"]

    # Borrar el registro inicial para comprobar comportamiento SIN_REGISTRO (sin porcentajes > 100%)
    del_res = client.delete(f"/api/mantenimientos/vehiculo/{vid}/CAMBIO_ACEITE", headers=h_admin)
    assert del_res.status_code == 204

    st_sin = client.get(f"/api/alertas/vehiculo/{vid}", headers=h_admin).json()
    assert len(st_sin) == 1
    assert st_sin[0]["registrado"] is False
    assert st_sin[0]["estado"] == "SIN_REGISTRO"
    assert st_sin[0]["porcentajeDesgaste"] == 0

    # Registrar cambio de aceite con intervalo personalizado de 5.000 km y tipo de aceite
    reg_res = client.post(
        "/api/mantenimientos",
        json={
            "id_vehiculo": vid,
            "tipo": "ACEITE",  # alias legacy debe normalizarse a CAMBIO_ACEITE
            "km_servicio": 50000,
            "intervalo_km": 5000,
            "aceite_utilizado": "Castrol GTX 10W-30 Semisintético",
            "observaciones": "Incluyó cambio de filtro de aceite",
        },
        headers=h_admin,
    )
    assert reg_res.status_code == 200, reg_res.text
    reg_data = reg_res.json()
    assert reg_data["tipo"] == "CAMBIO_ACEITE"
    assert reg_data["intervalo_km"] == 5000
    assert reg_data["aceite_utilizado"] == "Castrol GTX 10W-30 Semisintético"

    # Verificar notificación persistente al cliente tras registrar cambio de aceite
    notifs_1 = client.get("/api/notificaciones", headers=h_cliente).json()
    assert any("OBA-5050" in n["titulo"] and "55.000 km" in n["mensaje"] and "Castrol GTX" in n["mensaje"] for n in notifs_1)

    # Estado actual debe ser OK, 0%, próximo cambio en 55.000 km
    st_ok = client.get(f"/api/alertas/vehiculo/{vid}", headers=h_cliente).json()[0]
    assert st_ok["registrado"] is True
    assert st_ok["estado"] == "OK"
    assert st_ok["porcentajeDesgaste"] == 0
    assert st_ok["proximoCambioKm"] == 55000
    assert st_ok["aceiteUtilizado"] == "Castrol GTX 10W-30 Semisintético"

    # Subir odómetro a 54.000 km (80% -> PROXIMO)
    assert client.put(f"/api/vehiculos/{vid}", json={"kilometraje": 54000}, headers=h_cliente).status_code == 200
    st_prx = client.get(f"/api/alertas/vehiculo/{vid}", headers=h_cliente).json()[0]
    assert st_prx["estado"] == "PROXIMO"
    assert st_prx["porcentajeDesgaste"] == 80
    assert st_prx["kmRestante"] == 1000

    notifs_2 = client.get("/api/notificaciones", headers=h_cliente).json()
    prx_notifs = [n for n in notifs_2 if "Próximo cambio de aceite" in n["titulo"] and "OBA-5050" in n["titulo"]]
    assert len(prx_notifs) == 1

    # Verificar que re-verificar no duplica la notificación del mismo ciclo
    assert client.post(f"/api/alertas/verificar/{vid}", headers=h_admin).status_code == 200
    notifs_2b = client.get("/api/notificaciones", headers=h_cliente).json()
    prx_notifs_b = [n for n in notifs_2b if "Próximo cambio de aceite" in n["titulo"] and "OBA-5050" in n["titulo"]]
    assert len(prx_notifs_b) == 1

    # Subir odómetro a 55.400 km (excedido 400 km -> VENCIDO, porcentaje tope 100%)
    assert client.put(f"/api/vehiculos/{vid}", json={"kilometraje": 55400}, headers=h_cliente).status_code == 200
    st_ven = client.get(f"/api/alertas/vehiculo/{vid}", headers=h_cliente).json()[0]
    assert st_ven["estado"] == "VENCIDO"
    assert st_ven["porcentajeDesgaste"] == 100
    assert st_ven["kmRestante"] == 0
    assert st_ven["kmExcedido"] == 400

    notifs_3 = client.get("/api/notificaciones", headers=h_cliente).json()
    assert any("Cambio de aceite vencido" in n["titulo"] and "OBA-5050" in n["titulo"] for n in notifs_3)

    # Endpoint global /api/alertas/aceite devuelve el vehículo con su aceite e intervalo real
    lista_cli = client.get("/api/alertas/aceite", headers=h_cliente).json()
    item_cli = next(x for x in lista_cli if x["id_vehiculo"] == vid)
    assert item_cli["estado"] == "VENCIDO"
    assert item_cli["intervaloKm"] == 5000
    assert item_cli["aceiteUtilizado"] == "Castrol GTX 10W-30 Semisintético"

    # Mecánico registra un nuevo cambio ahora a 55.400 km con aceite sintético cada 7.500 km
    reg_res2 = client.post(
        "/api/mantenimientos",
        json={
            "id_vehiculo": vid,
            "tipo": "CAMBIO_ACEITE",
            "km_servicio": 55400,
            "intervalo_km": 7500,
            "aceite_utilizado": "Mobil 1 5W-30 Full Synthetic",
        },
        headers=h_admin,
    )
    assert reg_res2.status_code == 200
    st_reset = client.get(f"/api/alertas/vehiculo/{vid}", headers=h_cliente).json()[0]
    assert st_reset["estado"] == "OK"
    assert st_reset["porcentajeDesgaste"] == 0
    assert st_reset["ultimoCambioKm"] == 55400
    assert st_reset["intervaloKm"] == 7500
    assert st_reset["proximoCambioKm"] == 62900
    assert st_reset["aceiteUtilizado"] == "Mobil 1 5W-30 Full Synthetic"
