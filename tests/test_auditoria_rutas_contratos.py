"""Auditoría integral de rutas, contratos API, casos límite y relaciones entre módulos.

Usa una base SQLite aislada en memoria (sin tocar producción ni enviar correos externos).
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

os.environ.setdefault("JWT_SECRET", "auditoria-rutas-contratos-secret-key-min-32-chars")
os.environ.setdefault("DB_URL", "sqlite://")

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.core.database import Base, get_db
from app.core.security import create_access_token, hash_password
from app.main import app
from app.modules.roles.models import Rol, UsuarioRol
from app.modules.taller.models import Tipo
from app.modules.usuarios.models import Usuario, RecuperacionContrasena


@pytest.fixture
def env_api(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)

    # Semilla mínima controlada de auditoría (sin correos ni servicios externos)
    with Session(engine) as db:
        db.add_all([
            Rol(id_rol=1, nombre="ADMIN"),
            Rol(id_rol=2, nombre="CLIENTE"),
            Rol(id_rol=3, nombre="MECANICO"),
        ])
        db.add_all([
            Usuario(
                id_usuario=1,
                nombre_completo="Admin Auditoria",
                nombre_usuario="admin_aud",
                correo="admin.aud@test.local",
                contrasena=hash_password("Admin1234!"),
                activo=True,
            ),
            Usuario(
                id_usuario=2,
                nombre_completo="Mecanico Uno",
                nombre_usuario="mec_aud1",
                correo="mec1.aud@test.local",
                contrasena=hash_password("Mecanico1!"),
                activo=True,
            ),
            Usuario(
                id_usuario=3,
                nombre_completo="Mecanico Dos",
                nombre_usuario="mec_aud2",
                correo="mec2.aud@test.local",
                contrasena=hash_password("Mecanico2!"),
                activo=True,
            ),
            Usuario(
                id_usuario=4,
                nombre_completo="Cliente Uno",
                nombre_usuario="cli_aud1",
                correo="cli1.aud@test.local",
                contrasena=hash_password("Cliente123!"),
                cedula="1710034065",
                telefono="0991112233",
                direccion="Av. Remigio Crespo 123",
                activo=True,
            ),
            Usuario(
                id_usuario=5,
                nombre_completo="Cliente Dos",
                nombre_usuario="cli_aud2",
                correo="cli2.aud@test.local",
                contrasena=hash_password("Cliente456!"),
                cedula="0102030405",
                telefono="0994445566",
                activo=True,
            ),
        ])
        db.flush()
        for uid, rid in [(1, 1), (2, 3), (3, 3), (4, 2), (5, 2)]:
            db.add(UsuarioRol(id_usuario=uid, id_rol=rid, estado=1))
        db.add(Tipo(id_tipo=1, nombre="Mantenimiento general", descripcion="Revisión periódica"))
        db.commit()

    def _override_db():
        with Session(engine) as db:
            yield db

    prev = app.dependency_overrides.copy()
    app.dependency_overrides[get_db] = _override_db

    # Neutralizar cualquier envío externo de correo durante pruebas y registrar llamadas
    from app.shared.email_service import email_service
    sent_emails: list[dict] = []

    def _capture_email(nombre_metodo: str):
        def _fake(*args, **kwargs):
            sent_emails.append({"metodo": nombre_metodo, "args": args, "kwargs": kwargs})
            return True
        return _fake

    for attr in (
        "enviar_correo_bienvenida",
        "enviar_correo_recuperacion",
        "enviar_factura_orden",
        "enviar_comprobante_venta",
        "enviar_oferta",
        "enviar_alerta_mantenimiento",
    ):
        if hasattr(email_service, attr):
            monkeypatch.setattr(email_service, attr, _capture_email(attr))

    client = TestClient(app)

    def _hdr(uid: int, uname: str, mail: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {create_access_token(uid, uname, mail)}",
            "Content-Type": "application/json",
        }

    headers = {
        "admin": _hdr(1, "admin_aud", "admin.aud@test.local"),
        "mec1": _hdr(2, "mec_aud1", "mec1.aud@test.local"),
        "mec2": _hdr(3, "mec_aud2", "mec2.aud@test.local"),
        "cli1": _hdr(4, "cli_aud1", "cli1.aud@test.local"),
        "cli2": _hdr(5, "cli_aud2", "cli2.aud@test.local"),
    }
    try:
        yield client, headers, engine, sent_emails
    finally:
        client.close()
        app.dependency_overrides.clear()
        app.dependency_overrides.update(prev)
        engine.dispose()


def test_autenticacion_sesion_vencida_y_recuperacion_completa(env_api):
    client, headers, engine, sent_emails = env_api

    # 1. Health y login válido / inválido
    assert client.get("/api/health").status_code == 200
    bad = client.post("/api/usuarios/login", json={"correo": "admin.aud@test.local", "contrasena": "incorrecta"})
    assert bad.status_code == 401

    ok = client.post("/api/usuarios/login", json={"correo": "admin.aud@test.local", "contrasena": "Admin1234!"})
    assert ok.status_code == 200
    assert ok.json()["token"]

    # 2. Acceso sin sesión -> 401
    assert client.get("/api/registros").status_code == 401
    assert client.get("/api/productos").status_code == 401

    # 3. Token expirado -> 401
    expired = jwt.encode(
        {
            "sub": "admin.aud@test.local",
            "id_usuario": 1,
            "nombre_usuario": "admin_aud",
            "exp": datetime.now(timezone.utc) - timedelta(minutes=5),
        },
        settings.JWT_SECRET,
        algorithm="HS256",
    )
    assert client.get("/api/registros", headers={"Authorization": f"Bearer {expired}"}).status_code == 401

    # 4. Registro público + sugerencia de usuario
    sug = client.get("/api/usuarios/sugerir-usuario", params={"nombre_completo": "Carlos Mendoza"})
    assert sug.status_code == 200
    assert sug.json().get("disponible") is True

    reg = client.post(
        "/api/usuarios/registro",
        json={
            "nombre_completo": "Carlos Mendoza",
            "nombre_usuario": "carlos.mendoza",
            "correo": "carlos.mendoza@test.local",
            "contrasena": "Password123!",
            "cedula": "1713175071",
            "telefono": "0998887766",
            "direccion": "Calle Larga 456",
            "ciudad": "Cuenca",
        },
    )
    assert reg.status_code in (200, 201), reg.text

    # Duplicado de correo -> 409 o 400 controlado (nunca 500)
    dup = client.post(
        "/api/usuarios/registro",
        json={
            "nombre_completo": "Carlos Mendoza",
            "nombre_usuario": "carlos.mendoza2",
            "correo": "carlos.mendoza@test.local",
            "contrasena": "Password123!",
            "cedula": "1713175071",
            "telefono": "0998887766",
            "direccion": "Calle Larga 456",
            "ciudad": "Cuenca",
        },
    )
    assert dup.status_code in (400, 409)

    # 5. Recuperación de contraseña completa (correo inexistente, invalidación de token previo,
    #    expiración, contraseña débil, uso único, invalidación de clave vieja y JWT previo)
    rec_missing = client.post("/api/usuarios/recuperacion/solicitar", json={"correo": "noexiste@test.local"})
    assert rec_missing.status_code == 404
    with Session(engine) as db:
        assert db.query(RecuperacionContrasena).count() == 0

    rec_1 = client.post("/api/usuarios/recuperacion/solicitar", json={"correo": "cli1.aud@test.local"})
    assert rec_1.status_code == 200
    assert any(e["metodo"] == "enviar_correo_recuperacion" and e["kwargs"].get("destinatario") == "cli1.aud@test.local" for e in sent_emails)
    with Session(engine) as db:
        tok_1 = db.query(RecuperacionContrasena).order_by(RecuperacionContrasena.id.desc()).first()
        assert tok_1 is not None and tok_1.usado is False
        token_1_val = tok_1.token

    # Segunda solicitud invalida el token previo y emite uno nuevo
    rec_2 = client.post("/api/usuarios/recuperacion/solicitar", json={"correo": "cli1.aud@test.local"})
    assert rec_2.status_code == 200
    with Session(engine) as db:
        tok_1_ref = db.query(RecuperacionContrasena).filter_by(token=token_1_val).first()
        tok_2 = db.query(RecuperacionContrasena).order_by(RecuperacionContrasena.id.desc()).first()
        assert tok_1_ref is not None and tok_1_ref.usado is True
        assert tok_2 is not None and tok_2.token != token_1_val and tok_2.usado is False
        token_val = tok_2.token

    assert client.post("/api/usuarios/recuperacion/validar-token", json={"token": token_1_val}).status_code == 400
    assert client.post("/api/usuarios/recuperacion/validar-token", json={"token": "token-invalido"}).status_code == 400
    val_ok = client.post("/api/usuarios/recuperacion/validar-token", json={"token": token_val})
    assert val_ok.status_code == 200 and val_ok.json().get("valido") is True

    # Contraseña débil rechazada sin quemar el token
    weak_reset = client.post(
        "/api/usuarios/recuperacion/restablecer",
        json={"token": token_val, "nueva_contrasena": "simple"},
    )
    assert weak_reset.status_code == 400
    with Session(engine) as db:
        assert db.query(RecuperacionContrasena).filter_by(token=token_val).first().usado is False

    # Token expirado debe fallar en validar y restablecer
    with Session(engine) as db:
        t_exp = RecuperacionContrasena(
            token="token-expirado-auditoria-0001",
            id_usuario=4,
            fecha_creacion=datetime.now() - timedelta(hours=2),
            fecha_expiracion=datetime.now() - timedelta(minutes=1),
            usado=False,
        )
        db.add(t_exp)
        db.commit()
    assert client.post("/api/usuarios/recuperacion/validar-token", json={"token": "token-expirado-auditoria-0001"}).status_code == 400
    assert client.post(
        "/api/usuarios/recuperacion/restablecer",
        json={"token": "token-expirado-auditoria-0001", "nueva_contrasena": "NuevaClave123!"},
    ).status_code == 400

    # Restablecer con token vigente
    reset_ok = client.post(
        "/api/usuarios/recuperacion/restablecer",
        json={"token": token_val, "nueva_contrasena": "NuevaClave123!"},
    )
    assert reset_ok.status_code == 200

    # Persistencia: token marcado usado, reutilización rechazada, clave vieja 401, clave nueva 200
    with Session(engine) as db:
        assert db.query(RecuperacionContrasena).filter_by(token=token_val).first().usado is True
    assert client.post(
        "/api/usuarios/recuperacion/restablecer",
        json={"token": token_val, "nueva_contrasena": "OtraClave123!"},
    ).status_code == 400
    assert client.post("/api/usuarios/login", json={"correo": "cli1.aud@test.local", "contrasena": "Cliente123!"}).status_code == 401
    login_new = client.post("/api/usuarios/login", json={"correo": "cli1.aud@test.local", "contrasena": "NuevaClave123!"})
    assert login_new.status_code == 200

    # El token previo al cambio de contraseña queda invalidado automáticamente (401)
    assert client.post("/api/usuarios/logout", headers=headers["cli1"]).status_code == 401

    # Logout con el nuevo token -> 200, y luego ese token revocado ya no puede consultar recursos (401)
    new_hdr = {"Authorization": f"Bearer {login_new.json()['token']}"}
    assert client.post("/api/usuarios/logout", headers=new_hdr).status_code == 200
    assert client.get("/api/notificaciones", headers=new_hdr).status_code == 401


def test_crud_vehiculos_inventario_proveedores_herramientas_personal_y_limites(env_api):
    client, headers, _, _ = env_api

    # 1. Vehículos CRUD + alias /api/carros + validaciones
    v1 = client.post(
        "/api/vehiculos",
        headers=headers["admin"],
        json={
            "placa": "PBA-4567",
            "marca": "Toyota",
            "modelo": "Corolla",
            "anio": 2021,
            "tipo_vehiculo": "Sedán",
            "kilometraje": 35000,
            "id_usuario": 4,
        },
    )
    assert v1.status_code == 201, v1.text
    vid = v1.json()["id_vehiculo"]

    # Placa duplicada -> 400/409 controlado
    v_dup = client.post(
        "/api/vehiculos",
        headers=headers["admin"],
        json={
            "placa": "PBA-4567",
            "marca": "Toyota",
            "modelo": "Corolla",
            "anio": 2021,
            "tipo_vehiculo": "Sedán",
            "kilometraje": 35000,
            "id_usuario": 4,
        },
    )
    assert v_dup.status_code in (400, 409)

    # Alias /api/carros devuelve el mismo vehículo; ID inexistente -> 404
    assert client.get(f"/api/carros/{vid}", headers=headers["admin"]).status_code == 200
    assert client.get("/api/vehiculos/999999", headers=headers["admin"]).status_code == 404
    # Cliente 2 no ve vehículo de Cliente 1
    assert client.get(f"/api/vehiculos/{vid}", headers=headers["cli2"]).status_code in (403, 404)

    # 2. Categoría + Producto + Proveedor + Kardex (stock insuficiente y entrada)
    cat = client.post("/api/categorias", headers=headers["admin"], json={"nombre": "Filtros Auditoria"})
    assert cat.status_code == 201
    cat_id = cat.json()["id_categoria"]

    prov = client.put(
        "/api/proveedores-contactos/PROV-AUD",
        headers=headers["admin"],
        json={"nombre": "Distribuidora Cuenca", "telefono": "0992223344", "correo": "ventas@prov.local"},
    )
    assert prov.status_code in (200, 201), prov.text
    assert any(p["codigo"] == "PROV-AUD" for p in client.get("/api/proveedores-contactos", headers=headers["admin"]).json())

    prod = client.post(
        "/api/productos",
        headers=headers["admin"],
        json={
            "codigo_personal": "AUD-001",
            "codigo_barras": "789111222333",
            "codigo_proveedor": "PROV-AUD",
            "nombre": "Filtro de aceite OEM",
            "id_categoria": cat_id,
            "costo": 6.5,
            "pvp": 12.0,
            "stock": 3,
            "stock_minimo": 2,
        },
    )
    assert prod.status_code == 201, prod.text
    pid = prod.json()["id_producto"]

    # Venta directa con cantidad mayor al stock -> 400/409 controlado (nunca 500)
    sobreventa = client.post(
        "/api/productos/venta-directa",
        headers=headers["admin"],
        json={"id_producto": pid, "cantidad": 20, "metodo_pago": "EFECTIVO"},
    )
    assert sobreventa.status_code in (400, 409)

    # Entrada Kardex con proveedor + verificación de stock y paginación
    ent = client.post(
        "/api/kardex/entrada",
        headers=headers["admin"],
        json={
            "codigo_barras": "789111222333",
            "cantidad": 5,
            "motivo": "Reposición auditoría",
            "proveedor": "Distribuidora Cuenca",
        },
    )
    assert ent.status_code == 201, ent.text
    assert client.get(f"/api/productos/{pid}", headers=headers["admin"]).json()["stock"] == 8

    kpag = client.get("/api/kardex/movimientos/paginado", params={"limit": 10, "offset": 0}, headers=headers["admin"])
    assert kpag.status_code == 200
    assert kpag.json()["total"] >= 1

    # Búsqueda en historial de movimientos por nombre, SKU (con y sin guion), código de barras y texto inexistente
    k_by_name = client.get("/api/kardex/movimientos/paginado", params={"codigo": "filtro aceite"}, headers=headers["admin"])
    assert k_by_name.status_code == 200 and k_by_name.json()["total"] >= 1
    k_by_sku = client.get("/api/kardex/movimientos/paginado", params={"codigo": "aud001"}, headers=headers["admin"])
    assert k_by_sku.status_code == 200 and k_by_sku.json()["total"] >= 1
    k_by_bar = client.get("/api/kardex/movimientos/paginado", params={"codigo": "789111222333"}, headers=headers["admin"])
    assert k_by_bar.status_code == 200 and k_by_bar.json()["total"] >= 1
    k_miss = client.get("/api/kardex/movimientos/paginado", params={"codigo": "NO-EXISTE-ZZZ"}, headers=headers["admin"])
    assert k_miss.status_code == 200 and k_miss.json()["total"] == 0

    # 3. Herramientas (admin crea, mecánico lee, cliente prohibido)
    herr_bad = client.post(
        "/api/herramientas",
        headers=headers["admin"],
        json={"nombre": "Sin código"},
    )
    assert herr_bad.status_code in (400, 422)
    herr = client.post(
        "/api/herramientas",
        headers=headers["admin"],
        json={"codigo": "HERR-AUD-1", "nombre": "Escáner OBD2 Autel", "estado": "DISPONIBLE", "cantidad": 2},
    )
    assert herr.status_code == 201, herr.text
    assert client.get("/api/herramientas", headers=headers["mec1"]).status_code == 200
    assert client.get("/api/herramientas", headers=headers["cli1"]).status_code == 403

    # 4. Personal (perfil laboral, horarios, asistencia y desempeño)
    plab = client.put(
        "/api/personal/2/perfil-laboral",
        headers=headers["admin"],
        json={"cargo": "Mecánico Senior", "tipo_remuneracion": "FIJO", "sueldo_base": 650.0},
    )
    assert plab.status_code == 200, plab.text
    assert client.get("/api/personal/2/perfil-laboral", headers=headers["mec1"]).status_code == 200
    assert client.get("/api/personal/3/perfil-laboral", headers=headers["mec1"]).status_code == 403
    assert client.get("/api/personal/reportes/desempeno", headers=headers["admin"]).status_code == 200
    assert client.get("/api/personal/reportes/desempeno", headers=headers["mec1"]).status_code == 403

    # 5. Mantenimiento y alertas
    assert client.get("/api/mantenimiento-parametros", headers=headers["admin"]).status_code == 200
    assert client.get(f"/api/alertas/vehiculo/{vid}/semaforo", headers=headers["admin"]).status_code == 200
    assert client.get(f"/api/alertas/vehiculo/{vid}/semaforo", headers=headers["cli1"]).status_code == 200
    assert client.get(f"/api/alertas/vehiculo/{vid}/semaforo", headers=headers["cli2"]).status_code in (403, 404)

    # 6. Sistema: auditoría e integridad (solo admin)
    assert client.get("/api/sistema/auditoria", headers=headers["admin"]).status_code == 200
    assert client.get("/api/sistema/auditoria", headers=headers["mec1"]).status_code == 403
    assert client.get("/api/sistema/diagnostico-integridad", headers=headers["admin"]).status_code == 200


def test_flujo_completo_orden_descuentos_finanzas_caja_y_seguimiento_publico(env_api):
    client, headers, engine, _ = env_api

    # Abrir caja diaria
    apertura = client.post("/api/caja/apertura", headers=headers["admin"], json={"monto_inicial": 100.0})
    assert apertura.status_code in (200, 201), apertura.text

    # Crear vehículo, categoría y repuesto
    veh = client.post(
        "/api/vehiculos",
        headers=headers["admin"],
        json={"placa": "AAB-8901", "marca": "Chevrolet", "modelo": "Onix", "anio": 2022, "tipo_vehiculo": "Sedán", "kilometraje": 20000, "id_usuario": 4},
    )
    assert veh.status_code == 201
    vid = veh.json()["id_vehiculo"]

    cat = client.post("/api/categorias", headers=headers["admin"], json={"nombre": "Lubricantes"})
    prod = client.post(
        "/api/productos",
        headers=headers["admin"],
        json={"codigo_personal": "LUB-1", "codigo_barras": "789999888777", "nombre": "Aceite 5W30", "id_categoria": cat.json()["id_categoria"], "costo": 18.0, "pvp": 32.0, "stock": 6, "stock_minimo": 2},
    )
    pid = prod.json()["id_producto"]

    # 1. Crear orden y asignar mecánico 1
    orden = client.post(
        "/api/registros",
        headers=headers["admin"],
        json={
            "flujo_integrado": True,
            "id_vehiculo": vid,
            "id_encargado": 2,
            "id_tipo": 1,
            "kilometraje": 20000,
            "observaciones": "Cambio de aceite y revisión",
        },
    )
    assert orden.status_code == 201, orden.text
    oid = orden.json()["id_registro"]

    # Validar regresiones de descuentos:
    # 1) Negativo sin [DESC -> 400/422
    bad_det = client.put(
        f"/api/registros/{oid}/detalles-factura",
        headers=headers["admin"],
        json={"detalles": [{"descripcion": "Mano de obra", "cantidad": 1, "precio_unitario": -10.0}]},
    )
    assert bad_det.status_code in (400, 422)

    # 2) Descuento vinculado a producto de inventario -> 400/422 y stock intacto
    bad_desc_prod = client.put(
        f"/api/registros/{oid}/detalles-factura",
        headers=headers["admin"],
        json={"detalles": [{"descripcion": "[DESC|PUNTOS:100] Descuento", "id_producto": pid, "cantidad": 1, "precio_unitario": -5.0}]},
    )
    assert bad_desc_prod.status_code in (400, 422)
    assert client.get(f"/api/productos/{pid}", headers=headers["admin"]).json()["stock"] == 6

    # 3) Descuento con monto positivo -> 400/422
    bad_desc_pos = client.put(
        f"/api/registros/{oid}/detalles-factura",
        headers=headers["admin"],
        json={"detalles": [{"descripcion": "[DESC|PUNTOS:100] Descuento", "cantidad": 1, "precio_unitario": 5.0}]},
    )
    assert bad_desc_pos.status_code in (400, 422)

    # 4) Descuento que supera el subtotal (total negativo) -> 400 sin truncar silenciosamente
    bad_desc_over = client.put(
        f"/api/registros/{oid}/detalles-factura",
        headers=headers["admin"],
        json={
            "detalles": [
                {"descripcion": "[MANO] Revisión general", "cantidad": 1, "precio_unitario": 20.0},
                {"descripcion": "[DESC|PUNTOS:5000] Excedido", "cantidad": 1, "precio_unitario": -50.0},
            ]
        },
    )
    assert bad_desc_over.status_code == 400

    # 5) Descuento válido -> persiste total exacto y desglose coherente en detalles_factura
    ok_det = client.put(
        f"/api/registros/{oid}/detalles-factura",
        headers=headers["admin"],
        json={
            "detalles": [
                {"descripcion": "[MANO] Revisión general", "cantidad": 1, "precio_unitario": 40.0},
                {"descripcion": "[DESC|PUNTOS:500] Descuento fidelidad", "cantidad": 1, "precio_unitario": -5.0},
            ]
        },
    )
    assert ok_det.status_code == 200, ok_det.text
    assert ok_det.json()["costo_total"] == pytest.approx(35.0)
    fac_id = ok_det.json()["id_factura"]
    assert fac_id is not None
    dets_guardados = client.get(f"/api/registros/{fac_id}/detalles-factura", headers=headers["admin"]).json()
    assert len(dets_guardados) == 2
    assert sum(float(d["subtotal"]) for d in dets_guardados) == pytest.approx(35.0)

    # 2. Recepción sin reasignaciones involuntarias + aislamiento entre mecánicos
    assert client.put("/api/usuarios/2/permisos", headers=headers["admin"], json={"permisos": ["recepcion", "inventario_consumos"]}).status_code == 200
    assert client.put("/api/usuarios/3/permisos", headers=headers["admin"], json={"permisos": ["recepcion"]}).status_code == 200
    # Mecánico 1 crea recepción sin enviar id_encargado -> servidor registra actor (2) sin alterar orden
    rec = client.post(
        "/api/recepciones",
        headers=headers["mec1"],
        json={
            "id_registro": oid,
            "id_vehiculo": vid,
            "kilometraje": 20000,
            "nivel_combustible": "1/2",
            "sin_danos_previos": True,
            "foto_frente": "https://img.test/f.jpg",
            "foto_posterior": "https://img.test/p.jpg",
            "foto_lateral_izq": "https://img.test/i.jpg",
            "foto_lateral_der": "https://img.test/d.jpg",
            "firma_cliente": "data:image/png;base64,iVBORw0KGgo=",
            "crear_orden_automatica": False,
        },
    )
    assert rec.status_code == 201, rec.text
    assert rec.json()["id_encargado"] == 2
    rec_id = rec.json()["id_recepcion"]

    # Mecánico 2 (NO asignado) no puede leer ni modificar flujo ni recepción de mec1
    assert client.get(f"/api/registros/{oid}/flujo", headers=headers["mec2"]).status_code in (403, 404)
    assert client.put(f"/api/recepciones/{rec_id}", headers=headers["mec2"], json={"observaciones": "Intento ajeno"}).status_code in (403, 404)

    # Asignar temporalmente a mec2 como APOYO: puede actualizar observaciones sin id_encargado,
    # pero NO puede reasignar id_encargado a sí mismo (403) y rec.id_encargado persiste en 2
    assert client.post(f"/api/registros/{oid}/mecanicos", headers=headers["admin"], json={"id_mecanico": 3, "rol_orden": "APOYO"}).status_code in (200, 201)
    try_reassign = client.put(
        f"/api/recepciones/{rec_id}",
        headers=headers["mec2"],
        json={"id_encargado": 3, "observaciones": "Intentando apropiar recepción"},
    )
    assert try_reassign.status_code == 403
    upd_rec = client.put(
        f"/api/recepciones/{rec_id}",
        headers=headers["mec2"],
        json={"observaciones": "Verificado por apoyo"},
    )
    assert upd_rec.status_code == 200, upd_rec.text
    rec_persistida = client.get(f"/api/recepciones/{rec_id}", headers=headers["admin"]).json()
    assert rec_persistida["id_encargado"] == 2
    assert rec_persistida["observaciones"] == "Verificado por apoyo"
    # Retirar a mec2 para comprobar nuevamente aislamiento estricto en diagnóstico
    assert client.delete(f"/api/registros/{oid}/mecanicos/3", headers=headers["admin"]).status_code in (200, 204)

    # 3. Diagnóstico por mecánico 1 (mecánico 2 NO puede tocar esta orden -> 403/404)
    diag_ajeno = client.post(
        "/api/diagnosticos",
        headers=headers["mec2"],
        json={"id_registro": oid, "id_vehiculo": vid, "id_mecanico": 3, "kilometraje_ingreso": 20000, "origen_diagnostico": "CRITERIO_TECNICO", "observaciones_generales": "Intento ajeno", "detalles": []},
    )
    assert diag_ajeno.status_code in (403, 404)

    diag = client.post(
        "/api/diagnosticos",
        headers=headers["mec1"],
        json={"id_registro": oid, "id_vehiculo": vid, "id_mecanico": 2, "id_recepcion": rec_id, "kilometraje_ingreso": 20000, "origen_diagnostico": "CRITERIO_TECNICO", "observaciones_generales": "Aceite degradado", "detalles": []},
    )
    assert diag.status_code == 201, diag.text

    # 4. Presupuesto -> Enviar -> Aprobar por Cliente 1 (Cliente 2 bloqueado)
    pres = client.post(
        "/api/presupuestos",
        headers=headers["admin"],
        json={
            "id_registro": oid,
            "id_vehiculo": vid,
            "id_diagnostico": diag.json()["id_diagnostico"],
            "items": [
                {"tipo_item": "MANO_OBRA", "descripcion": "Cambio de aceite", "cantidad": 1, "precio_unitario": 20.0},
                {"tipo_item": "REPUESTO", "id_producto": pid, "descripcion": "Aceite 5W30", "cantidad": 1, "precio_unitario": 32.0},
            ],
        },
    )
    assert pres.status_code == 201, pres.text
    pres_id = pres.json()["id_presupuesto"]
    assert client.post(f"/api/presupuestos/{pres_id}/enviar", headers=headers["admin"]).status_code == 200
    assert client.post(f"/api/presupuestos/{pres_id}/decision", headers=headers["cli2"], json={"decision": "APROBADO_TOTAL"}).status_code in (403, 404)
    assert client.post(f"/api/presupuestos/{pres_id}/decision", headers=headers["cli1"], json={"decision": "APROBADO_TOTAL"}).status_code == 200

    # 5. Reservar y retirar repuesto -> stock baja de 6 a 5
    res = client.post(f"/api/reservas/presupuesto/{pres_id}", headers=headers["mec1"])
    assert res.status_code in (200, 201), res.text
    reservas = client.get(f"/api/reservas/registro/{oid}", headers=headers["mec1"]).json()
    assert len(reservas) == 1
    assert client.post(f"/api/reservas/{reservas[0]['id_reserva']}/retirar", headers=headers["mec1"]).status_code == 200
    assert client.get(f"/api/productos/{pid}", headers=headers["admin"]).json()["stock"] == 5

    # 6. Bitácora + Control de calidad aprobado -> orden pasa a Finalizada (2)
    assert client.post("/api/reparaciones/bitacora", headers=headers["mec1"], json={"id_registro": oid, "descripcion_trabajo": "Aceite reemplazado", "horas_trabajadas": 1.0}).status_code == 201
    cal = client.post("/api/reparaciones/control-calidad", headers=headers["mec1"], json={"id_registro": oid, "paso_inspeccion": True, "observaciones": "Sin fugas"})
    assert cal.status_code == 201, cal.text
    assert client.get(f"/api/registros/{oid}", headers=headers["admin"]).json()["estado"] == 2

    # 7. Preparar liquidación + Cobrar -> refleja en Finanzas y permite Entrega
    prep = client.post("/api/notas-venta/preparar", headers=headers["admin"], json={"id_registro": oid, "tarifa_hora_mecanico": 10.0})
    assert prep.status_code in (200, 201), prep.text
    orden_actual = client.get(f"/api/registros/{oid}", headers=headers["admin"]).json()
    total_orden = orden_actual["costo_total"]
    assert total_orden == pytest.approx(52.0)

    pago = client.post(
        f"/api/registros/{oid}/pagos",
        headers=headers["admin"],
        json={"monto_recibido": total_orden, "metodo_pago": "EFECTIVO", "id_operacion": "aud-pago-001"},
    )
    assert pago.status_code in (200, 201), pago.text

    resumen_fin = client.get("/api/finanzas/resumen-periodo", headers=headers["admin"]).json()
    assert resumen_fin["total_ingresos"] >= 52.0

    # 8. Entrega y enlace público de seguimiento + revocación
    ent = client.post(
        "/api/entregas",
        headers=headers["admin"],
        json={
            "id_registro": oid,
            "persona_recibe": "Cliente Uno",
            "cedula_recibe": "1710034065",
            "kilometraje_salida": 20005,
            "firma_cliente_entrega": "data:image/png;base64,iVBORw0KGgo=",
            "observaciones": "Conforme",
        },
    )
    assert ent.status_code == 201, ent.text
    assert client.get(f"/api/registros/{oid}", headers=headers["admin"]).json()["estado"] == 3

    enlace = client.post(f"/api/registros/{oid}/enlaces", headers=headers["admin"], json={"horas_vigencia": 24})
    assert enlace.status_code == 201, enlace.text
    token_pub = enlace.json()["token"]
    seg_ok = client.get(f"/api/seguimiento/{token_pub}")
    assert seg_ok.status_code == 200
    assert seg_ok.json()["orden"]["estado"] == 3

    assert client.delete(f"/api/enlaces/{enlace.json()['id_enlace']}", headers=headers["admin"]).status_code == 200
    assert client.get(f"/api/seguimiento/{token_pub}").status_code in (400, 403, 404, 410)

    # Notificaciones del cliente generadas por el flujo
    notifs_cli = client.get("/api/notificaciones", headers=headers["cli1"])
    assert notifs_cli.status_code == 200
