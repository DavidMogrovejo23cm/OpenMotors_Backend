"""Pruebas de horas válidas (>0), eliminación de avances de bitácora y alcance/notificaciones por mecánico."""
from sqlalchemy.orm import Session

from tests.test_permisos import api  # noqa: F401
from tests.test_flujo_inventario_herramientas import request_ok
from app.modules.taller.models import BitacoraReparacion, Registro


def test_horas_validas_rechaza_cero_y_negativos_y_acepta_decimales_como_030(api):
    client, h, _ = api

    # Bitácora: rechaza 0 y negativos
    for invalido in (0, 0.0, -1, -0.3):
        r = client.post(
            "/api/reparaciones/bitacora",
            headers=h[2],
            json={"id_registro": 1, "descripcion_trabajo": "Prueba", "horas_trabajadas": invalido},
        )
        assert r.status_code in (400, 422), f"Debió rechazar horas={invalido}: {r.status_code} {r.text}"

    # Bitácora: acepta 0.30
    ok = request_ok(
        client,
        "POST",
        "/api/reparaciones/bitacora",
        h[2],
        {"id_registro": 1, "descripcion_trabajo": "Ajuste rápido", "horas_trabajadas": 0.30},
    )
    assert ok["horas_trabajadas"] == 0.3

    # Editar bitácora: rechaza 0 y negativos, acepta 1.5
    assert (
        client.put(
            f"/api/reparaciones/bitacora/{ok['id_bitacora']}",
            headers=h[2],
            json={"horas_trabajadas": 0},
        ).status_code
        in (400, 422)
    )
    upd = request_ok(
        client,
        "PUT",
        f"/api/reparaciones/bitacora/{ok['id_bitacora']}",
        h[2],
        {"horas_trabajadas": 1.5},
    )
    assert upd["horas_trabajadas"] == 1.5

    # Tareas y estimación: aceptan 0.30 y rechazan 0 / negativos
    assert (
        client.post(
            "/api/registros/1/trabajos",
            headers=h[2],
            json={"titulo": "Revisión", "tipo": "SOLICITADO", "horas_estimadas": 0},
        ).status_code
        in (400, 422)
    )
    t_ok = request_ok(
        client,
        "POST",
        "/api/registros/1/trabajos",
        h[2],
        {"titulo": "Revisión rápida", "tipo": "SOLICITADO", "horas_estimadas": 0.30},
    )
    assert t_ok["horas_estimadas"] == 0.3

    assert (
        client.patch(
            "/api/registros/1/estimacion",
            headers=h[1],
            json={"horas_estimadas": -2},
        ).status_code
        in (400, 422)
    )
    est_ok = request_ok(
        client,
        "PATCH",
        "/api/registros/1/estimacion",
        h[1],
        {"horas_estimadas": 0.30},
    )
    assert est_ok["horas_estimadas"] == 0.3


def test_eliminar_bitacora_por_autor_y_admin_respeta_permisos_y_entrega(api):
    client, h, engine = api

    # Mecánico 2 crea un avance
    bit = request_ok(
        client,
        "POST",
        "/api/reparaciones/bitacora",
        h[2],
        {"id_registro": 1, "descripcion_trabajo": "Avance equivocado", "horas_trabajadas": 0.5},
    )
    bid = bit["id_bitacora"]

    # Cliente no puede eliminar (403) y otro mecánico fuera de alcance no puede eliminar (403/404)
    assert client.delete(f"/api/reparaciones/bitacora/{bid}", headers=h[4]).status_code == 403
    assert client.delete(f"/api/reparaciones/bitacora/{bid}", headers=h[3]).status_code in (403, 404)

    # El propio mecánico 2 sí puede eliminar su avance
    r_del = client.delete(f"/api/reparaciones/bitacora/{bid}", headers=h[2])
    assert r_del.status_code == 204, r_del.text
    with Session(engine) as db:
        assert db.get(BitacoraReparacion, bid) is None

    # Admin puede eliminar avance en orden abierta, pero NO en orden entregada
    bit2 = request_ok(
        client,
        "POST",
        "/api/reparaciones/bitacora",
        h[2],
        {"id_registro": 1, "descripcion_trabajo": "Avance 2", "horas_trabajadas": 1},
    )
    with Session(engine) as db:
        db.get(Registro, 1).estado = 3
        db.commit()
    assert client.delete(f"/api/reparaciones/bitacora/{bit2['id_bitacora']}", headers=h[1]).status_code == 400

    with Session(engine) as db:
        db.get(Registro, 1).estado = 1
        db.commit()
    assert client.delete(f"/api/reparaciones/bitacora/{bit2['id_bitacora']}", headers=h[1]).status_code == 204


def test_alcance_y_notificaciones_mecanico_asignado_vs_sin_asignar(api):
    client, h, _ = api

    # 1) Orden con mecánico específico asignado (#2): solo visible y notificada para mecánico #2
    reg_especifica = request_ok(
        client,
        "POST",
        "/api/registros",
        h[1],
        {"id_vehiculo": 1, "id_encargado": 2, "descripcion": "Frenos específicos"},
    )
    rid_esp = reg_especifica["id_registro"]

    ids_mec2 = {r["id_registro"] for r in request_ok(client, "GET", "/api/registros", h[2])}
    ids_mec3 = {r["id_registro"] for r in request_ok(client, "GET", "/api/registros", h[3])}
    assert rid_esp in ids_mec2
    assert rid_esp not in ids_mec3

    notifs_mec2 = request_ok(client, "GET", "/api/notificaciones", h[2])
    notifs_mec3 = request_ok(client, "GET", "/api/notificaciones", h[3])
    assert any(n["id_registro"] == rid_esp for n in notifs_mec2)
    assert not any(n["id_registro"] == rid_esp for n in notifs_mec3)

    # 2) Orden SIN mecánico asignado (id_encargado=None): visible y notificada para TODOS los mecánicos (#2 y #3)
    reg_abierta = request_ok(
        client,
        "POST",
        "/api/registros",
        h[1],
        {"id_vehiculo": 1, "id_encargado": None, "descripcion": "Revisión general abierta"},
    )
    rid_ab = reg_abierta["id_registro"]

    ids_mec2 = {r["id_registro"] for r in request_ok(client, "GET", "/api/registros", h[2])}
    ids_mec3 = {r["id_registro"] for r in request_ok(client, "GET", "/api/registros", h[3])}
    assert rid_ab in ids_mec2
    assert rid_ab in ids_mec3

    # También aparece en /api/registros/encargado/{id} (usado por notificaciones del frontend)
    enc2 = {r["id_registro"] for r in request_ok(client, "GET", "/api/registros/encargado/2", h[2])}
    enc3 = {r["id_registro"] for r in request_ok(client, "GET", "/api/registros/encargado/3", h[3])}
    assert rid_ab in enc2 and rid_ab in enc3
    assert rid_esp in enc2 and rid_esp not in enc3

    notifs_mec2 = request_ok(client, "GET", "/api/notificaciones", h[2])
    notifs_mec3 = request_ok(client, "GET", "/api/notificaciones", h[3])
    assert any(n["id_registro"] == rid_ab for n in notifs_mec2)
    assert any(n["id_registro"] == rid_ab for n in notifs_mec3)

    # 3) Al asignar posteriormente a mecánico #3 en la orden abierta -> deja de verse para mecánico #2 y notifica a #3
    request_ok(
        client,
        "POST",
        f"/api/registros/{rid_ab}/mecanicos",
        h[1],
        {"id_mecanico": 3, "rol_orden": "PRINCIPAL"},
    )
    ids_mec2_post = {r["id_registro"] for r in request_ok(client, "GET", "/api/registros", h[2])}
    ids_mec3_post = {r["id_registro"] for r in request_ok(client, "GET", "/api/registros", h[3])}
    assert rid_ab not in ids_mec2_post
    assert rid_ab in ids_mec3_post
