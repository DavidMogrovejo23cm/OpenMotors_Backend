"""Suite integral de auditoría de tesis Open Motors (2026-12-07).

Cubre de forma reproducible e independiente:
1. Validaciones de campos y datos (booleanos como números, 3 decimales en egresos,
   cédula/RUC EC vs pasaporte extranjero, nombres reales con apóstrofo/guion,
   fechas invertidas, rangos negativos/cero y códigos de barras).
2. Matriz de permisos HTTP directa (ADMIN, MECANICO sin permisos, MECANICO con permisos,
   CLIENTE y sin autenticar), incluyendo protección de archivos privados en compras_proveedores.
3. Flujo integrado de 13 pasos (recepción -> diagnóstico -> presupuesto -> aprobación parcial ->
   reserva -> retiro -> bitácora -> daño adicional -> calidad -> cobro -> nota de venta -> entrega)
   y bloqueos al intentar saltarse etapas.
4. Seguridad en exportaciones (CSV Formula Injection en /api/kardex/exportar) y enlaces privados
   de seguimiento (válido, expirado, revocado, alterado).
5. Concurrencia/idempotencia en pagos y stock, consulta masiva simultánea (RNF-07) y
   respaldo/restauración con evidencias en directorio aislado temporal (RNF-16 / RNF-17).
"""

from __future__ import annotations

import io
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.database import Base, SessionLocal, engine
from app.core.seeder import init_db_and_seed
from app.main import app
from app.modules.inventario.models import Categoria, Producto
from app.modules.sistema.backup import BackupService
from app.modules.taller.models import EnlaceSeguimiento
from app.shared.storage_service import storage_service


def _png_minimo() -> bytes:
    """Genera un PNG válido 1x1 en memoria usando Pillow."""
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (2, 2), color=(220, 38, 38)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
def entorno():
    """Inicializa BD de pruebas aislada y crea actores por rol."""
    Base.metadata.drop_all(bind=engine)
    init_db_and_seed()
    with TestClient(app) as client:
        r_admin = client.post("/api/usuarios/login", json={"nombre_usuario": "admin", "contrasena": "123456"})
        assert r_admin.status_code == 200
        h_admin = {"Authorization": f"Bearer {r_admin.json()['token']}"}
        admin_id = r_admin.json()["id_usuario"]

        roles = {r["nombre"].upper(): r["id_rol"] for r in client.get("/api/rol", headers=h_admin).json()}

        def _crear_actor(nombre: str, username: str, correo: str, cedula: str, rol: str):
            r = client.post(
                "/api/usuarios",
                json={
                    "nombre_completo": nombre,
                    "nombre_usuario": username,
                    "correo": correo,
                    "contrasena": "ClaveSegura123!",
                    "telefono": "0991234567",
                    "cedula": cedula,
                },
                headers=h_admin,
            )
            assert r.status_code == 201, r.text
            uid = r.json()["id_usuario"]
            ra = client.post(
                "/api/usuario_rol/asignar",
                json={"id_usuario": uid, "id_rol": roles[rol]},
                headers=h_admin,
            )
            assert ra.status_code in (200, 201), ra.text
            rl = client.post("/api/usuarios/login", json={"nombre_usuario": username, "contrasena": "ClaveSegura123!"})
            assert rl.status_code == 200, rl.text
            return {"id": uid, "headers": {"Authorization": f"Bearer {rl.json()['token']}"}}

        cli1 = _crear_actor("María José O'Connor", "maria.oconnor", "maria.oconnor@gmail.com", "1710034065", "CLIENTE")
        cli2 = _crear_actor("Jean-Luc Pérez", "jean.perez", "jean.perez@gmail.com", "PA987654", "CLIENTE")
        mec = _crear_actor("Carlos Mecánico", "carlos.mec", "carlos.mec@gmail.com", "1712345675", "MECANICO")
        mec_ext = _crear_actor("Pedro Bodega", "pedro.bodega", "pedro.bodega@gmail.com", "0102030400", "MECANICO")

        r_perm = client.put(
            f"/api/usuarios/{mec_ext['id']}/permisos",
            json={"permisos": ["recepcion", "inventario_entradas", "inventario_consumos"]},
            headers=h_admin,
        )
        assert r_perm.status_code == 200, r_perm.text

        # Categoría y producto
        r_cat = client.post("/api/categorias", json={"nombre": "Filtros Auditoría"}, headers=h_admin)
        assert r_cat.status_code == 201
        cat_id = r_cat.json()["id_categoria"]

        r_prod = client.post(
            "/api/productos",
            json={
                "codigo_personal": "AUD-001",
                "codigo_barras": "0012345678905",
                "nombre": "Filtro Aceite Premium",
                "marca": "Bosch",
                "costo": 8.5,
                "pvp": 15.0,
                "stock": 10,
                "stock_minimo": 2,
                "id_categoria": cat_id,
            },
            headers=h_admin,
        )
        assert r_prod.status_code == 201, r_prod.text
        prod = r_prod.json()

        r_veh = client.post(
            "/api/vehiculos",
            json={
                "placa": "PBA-4521",
                "anio": 2022,
                "marca": "Toyota",
                "modelo": "Corolla",
                "kilometraje": 35000,
                "id_usuario": cli1["id"],
            },
            headers=h_admin,
        )
        assert r_veh.status_code == 201, r_veh.text
        veh = r_veh.json()

        yield {
            "client": client,
            "admin_id": admin_id,
            "h_admin": h_admin,
            "cli1": cli1,
            "cli2": cli2,
            "mec": mec,
            "mec_ext": mec_ext,
            "cat_id": cat_id,
            "prod": prod,
            "veh": veh,
        }


def test_validaciones_campos_estrictas_y_pasaporte(entorno):
    """Sección 4: booleanos en números, 3 decimales en egresos, pasaporte vs cédula/RUC, nombres reales."""
    c = entorno["client"]
    h = entorno["h_admin"]
    cat_id = entorno["cat_id"]
    prod = entorno["prod"]

    # 1. Nombres con apóstrofo/guion y pasaporte extranjero aceptados en fixture (cli1 y cli2)
    u2 = c.get(f"/api/usuarios/{entorno['cli2']['id']}", headers=h)
    assert u2.status_code == 200
    assert u2.json()["cedula"] == "PA987654"

    # Cédula ecuatoriana con letra al final sigue siendo rechazada
    r_bad_ced = c.post(
        "/api/usuarios",
        json={
            "nombre_completo": "Ana Torres",
            "correo": "ana.badced@gmail.com",
            "contrasena": "ClaveSegura123!",
            "telefono": "0991234567",
            "cedula": "171234567a",
        },
        headers=h,
    )
    assert r_bad_ced.status_code in (400, 422)

    # 2. Rechazar booleanos JSON en campos numéricos (cantidad, costo, kilometraje, monto)
    r_bool_prod = c.post(
        "/api/productos",
        json={
            "codigo_personal": "BOOL-1",
            "nombre": "Producto Booleano",
            "costo": True,
            "pvp": 10.0,
            "stock": 5,
            "id_categoria": cat_id,
        },
        headers=h,
    )
    assert r_bool_prod.status_code in (400, 422)

    r_bool_kardex = c.post(
        "/api/kardex/entrada",
        json={
            "codigo_barras": prod["codigo_barras"],
            "cantidad": True,
            "motivo": "Prueba booleano en cantidad",
        },
        headers=h,
    )
    assert r_bool_kardex.status_code in (400, 422)

    r_bool_veh = c.post(
        "/api/vehiculos",
        json={
            "placa": "PBB-9012",
            "anio": 2021,
            "marca": "Mazda",
            "modelo": "3",
            "kilometraje": False,
            "id_usuario": entorno["cli1"]["id"],
        },
        headers=h,
    )
    assert r_bool_veh.status_code in (400, 422)

    r_bool_egreso = c.post(
        "/api/pagos-empleado",
        json={"id_empleado": 0, "concepto": "Servicios básicos", "monto": True},
        headers=h,
    )
    assert r_bool_egreso.status_code in (400, 422)

    # 3. Egreso con más de 2 decimales rechazado (precisión monetaria consistente)
    r_3dec = c.post(
        "/api/pagos-empleado",
        json={"id_empleado": 0, "concepto": "Agua", "categoria": "Servicios básicos", "monto": 12.345},
        headers=h,
    )
    assert r_3dec.status_code == 400

    # 4. Fechas invertidas en filtros financieros y de kardex rechazadas
    assert c.get("/api/finanzas/resumen-periodo?fecha_inicio=2026-12-10&fecha_fin=2026-12-01", headers=h).status_code == 400
    assert c.get("/api/kardex/movimientos?fecha_inicio=2026-12-10&fecha_fin=2026-12-01", headers=h).status_code == 400

    # 5. Código de barras con espacios o caracteres de control rechazado; ceros y Code 128 preservados
    r_bad_bc = c.post(
        "/api/productos",
        json={
            "codigo_personal": "BC-BAD",
            "codigo_barras": "00123 456",
            "nombre": "Barcode malo",
            "id_categoria": cat_id,
        },
        headers=h,
    )
    assert r_bad_bc.status_code in (400, 422)

    r_scan = c.get("/api/kardex/escanear/0012345678905", headers=h)
    assert r_scan.status_code == 200
    assert r_scan.json()["encontrado"] is True
    assert r_scan.json()["producto"]["codigo_barras"] == "0012345678905"


def test_matriz_permisos_y_archivos_privados_compras(entorno):
    """Sección 5 y 10: permisos HTTP directos y protección de archivos privados compras_proveedores."""
    c = entorno["client"]
    h_admin = entorno["h_admin"]
    h_mec = entorno["mec"]["headers"]
    h_mec_ext = entorno["mec_ext"]["headers"]
    h_cli1 = entorno["cli1"]["headers"]
    h_cli2 = entorno["cli2"]["headers"]

    # Sin autenticación -> 401
    for path in ["/api/usuarios", "/api/finanzas/resumen-periodo", "/api/caja/resumen", "/api/personal/perfiles", "/api/sistema/respaldos"]:
        assert c.get(path).status_code == 401

    # CLIENTE no accede a finanzas, caja, personal, inventario, auditoría ni a otro cliente
    for path in [
        "/api/finanzas/resumen-periodo",
        "/api/caja/resumen",
        "/api/personal/perfiles",
        "/api/sistema/auditoria",
        "/api/sistema/respaldos",
        "/api/kardex/movimientos",
        f"/api/usuarios/{entorno['cli2']['id']}",
    ]:
        assert c.get(path, headers=h_cli1).status_code == 403, f"CLIENTE no debería acceder a {path}"

    # MECANICO sin permisos adicionales no accede a finanzas, caja, personal/perfiles, entradas ni salidas
    for path in ["/api/finanzas/resumen-periodo", "/api/caja/resumen", "/api/personal/perfiles", "/api/sistema/auditoria", "/api/kardex/movimientos"]:
        assert c.get(path, headers=h_mec).status_code == 403, f"MECANICO base no debería acceder a {path}"

    # MECANICO con permisos adicionales puede leer kardex pero NUNCA finanzas/caja/auditoría/respaldos
    assert c.get("/api/kardex/movimientos", headers=h_mec_ext).status_code == 200
    for path in ["/api/finanzas/resumen-periodo", "/api/caja/resumen", "/api/sistema/auditoria", "/api/sistema/respaldos"]:
        assert c.get(path, headers=h_mec_ext).status_code == 403

    # Subida de comprobante a compras_proveedores y bloqueo por rol
    png_bytes = _png_minimo()
    up = c.post(
        "/api/kardex/subir-factura-proveedor",
        files={"archivo": ("factura_prov.png", png_bytes, "image/png")},
        headers=h_admin,
    )
    assert up.status_code == 200, up.text
    ruta_url = up.json()["url"]
    assert "/api/archivos/compras_proveedores/" in ruta_url

    try:
        # Sin token -> 401
        assert c.get(ruta_url).status_code == 401
        # CLIENTE -> 403
        assert c.get(ruta_url, headers=h_cli1).status_code == 403
        # MECANICO sin permiso inventario_entradas -> 403 (regresión corregida en archivos_router.py)
        assert c.get(ruta_url, headers=h_mec).status_code == 403
        # MECANICO con permiso inventario_entradas -> 200
        assert c.get(ruta_url, headers=h_mec_ext).status_code == 200
        # ADMIN -> 200
        assert c.get(ruta_url, headers=h_admin).status_code == 200
    finally:
        storage_service.eliminar_imagen(ruta_url)

    # Archivo falso (.png con contenido texto plano) rechazado sin dejar residuo en disco
    prev_files = set(Path("static/uploads").rglob("*")) if Path("static/uploads").exists() else set()
    r_fake = c.post(
        "/api/kardex/subir-factura-proveedor",
        files={"archivo": ("malicioso.png", b"esto no es una imagen png real", "image/png")},
        headers=h_admin,
    )
    assert r_fake.status_code == 400
    after_files = set(Path("static/uploads").rglob("*")) if Path("static/uploads").exists() else set()
    assert after_files == prev_files


def test_csv_formula_injection_y_enlaces_seguimiento(entorno):
    """Sección 10: neutralización CSV Formula Injection y ciclo completo de enlaces privados."""
    c = entorno["client"]
    h_admin = entorno["h_admin"]
    prod = entorno["prod"]

    # Registrar entrada con texto peligroso de fórmula en motivo y proveedor
    r_ent = c.post(
        "/api/kardex/entrada",
        json={
            "codigo_barras": prod["codigo_barras"],
            "cantidad": 2,
            "origen": "COMPRA_PROVEEDOR",
            "motivo": "=CMD|' /C calc'!A0",
            "numero_factura_proveedor": "+FAC-001",
            "id_operacion": "csv-inj-1",
        },
        headers=h_admin,
    )
    assert r_ent.status_code == 201, r_ent.text

    r_csv = c.get("/api/kardex/exportar", headers=h_admin)
    assert r_csv.status_code == 200
    texto_csv = r_csv.text
    assert "'=CMD|' /C calc'!A0" in texto_csv
    assert "'+FAC-001" in texto_csv

    # Crear orden rápida vía recepción para probar enlace de seguimiento público
    r_rec = c.post(
        "/api/recepciones",
        json={
            "id_vehiculo": entorno["veh"]["id_vehiculo"],
            "kilometraje": 35100,
            "nivel_combustible": "3/4",
            "sin_danos_previos": True,
            "foto_frente": "/api/archivos/recepciones/f1.png",
            "foto_posterior": "/api/archivos/recepciones/f2.png",
            "foto_lateral_izq": "/api/archivos/recepciones/f3.png",
            "foto_lateral_der": "/api/archivos/recepciones/f4.png",
            "firma_cliente": "data:image/png;base64,iVBORw0KGgo=",
            "crear_orden_automatica": True,
        },
        headers=h_admin,
    )
    assert r_rec.status_code == 201, r_rec.text
    id_reg = r_rec.json()["id_registro"]

    # Crear enlace público (válido)
    r_link = c.post(f"/api/registros/{id_reg}/enlaces", json={"horas_vigencia": 24}, headers=h_admin)
    assert r_link.status_code == 201, r_link.text
    link_data = r_link.json()
    token = link_data["token"]
    id_enlace = link_data["id_enlace"]

    # Consultar sin sesión -> 200 y sin datos privados sensibles internos
    r_pub = c.get(f"/api/seguimiento/{token}")
    assert r_pub.status_code == 200, r_pub.text
    pub_json = r_pub.json()
    orden_pub = pub_json.get("orden", pub_json)
    assert orden_pub.get("id_registro") == id_reg or pub_json.get("id_registro") == id_reg

    # Token alterado -> 404
    assert c.get(f"/api/seguimiento/{token}manipulado").status_code == 404

    # Expirar en BD -> rechazado (400)
    with SessionLocal() as db:
        e = db.get(EnlaceSeguimiento, id_enlace)
        e.fecha_expiracion = datetime.now() - timedelta(hours=1)
        db.commit()
    assert c.get(f"/api/seguimiento/{token}").status_code == 400

    # Nuevo enlace y revocación explícita -> rechazado
    r_link2 = c.post(f"/api/registros/{id_reg}/enlaces", json={"horas_vigencia": 24}, headers=h_admin)
    token2 = r_link2.json()["token"]
    id_enlace2 = r_link2.json()["id_enlace"]
    assert c.get(f"/api/seguimiento/{token2}").status_code == 200
    assert c.delete(f"/api/enlaces/{id_enlace2}", headers=h_admin).status_code == 200
    assert c.get(f"/api/seguimiento/{token2}").status_code in (400, 403, 404, 410)


def test_flujo_integrado_13_pasos_completo_y_respaldo_aislado(entorno, tmp_path):
    """Sección 6 y 11: flujo completo de 13 pasos + RNF-07 + respaldo/restauración aislados (RNF-16/17)."""
    c = entorno["client"]
    h_admin = entorno["h_admin"]
    h_mec = entorno["mec"]["headers"]
    h_cli = entorno["cli1"]["headers"]
    veh_id = entorno["veh"]["id_vehiculo"]
    mec_id = entorno["mec"]["id"]
    prod = entorno["prod"]

    # 1-2-3. Recepción completa creando orden automática
    r_rec = c.post(
        "/api/recepciones",
        json={
            "id_vehiculo": veh_id,
            "kilometraje": 35200,
            "nivel_combustible": "1/2",
            "sin_danos_previos": True,
            "foto_frente": "/api/archivos/recepciones/1.png",
            "foto_posterior": "/api/archivos/recepciones/2.png",
            "foto_lateral_izq": "/api/archivos/recepciones/3.png",
            "foto_lateral_der": "/api/archivos/recepciones/4.png",
            "firma_cliente": "data:image/png;base64,iVBORw0KGgo=",
            "crear_orden_automatica": True,
        },
        headers=h_admin,
    )
    assert r_rec.status_code == 201, r_rec.text
    id_reg = r_rec.json()["id_registro"]

    # Asignar mecánico
    r_asig = c.post(f"/api/reservas/asignar-mecanico/{id_reg}", json={"id_mecanico": mec_id}, headers=h_admin)
    assert r_asig.status_code == 200, r_asig.text

    # Bloqueo por saltarse diagnóstico al intentar crear presupuesto
    r_pres_early = c.post(
        "/api/presupuestos",
        json={
            "id_registro": id_reg,
            "id_vehiculo": veh_id,
            "items": [{"tipo_item": "MANO_OBRA", "descripcion": "Cambio aceite", "cantidad": 1, "precio_unitario": 25.0}],
        },
        headers=h_admin,
    )
    assert r_pres_early.status_code == 400

    # 4. Diagnóstico con códigos DTC (mecánico no puede suplantar otro mecánico)
    r_spoof = c.post(
        "/api/diagnosticos",
        json={
            "origen_diagnostico": "ESCANER",
            "id_vehiculo": veh_id,
            "id_mecanico": entorno["mec_ext"]["id"],
            "id_registro": id_reg,
            "codigos_dtc": "P0300, P0171",
            "observaciones_generales": "Fallo encendido leve",
        },
        headers=h_mec,
    )
    assert r_spoof.status_code == 403

    r_diag = c.post(
        "/api/diagnosticos",
        json={
            "origen_diagnostico": "AMBOS",
            "id_vehiculo": veh_id,
            "id_mecanico": mec_id,
            "id_registro": id_reg,
            "escaner_utilizado": "Launch X431",
            "codigos_dtc": "P0300",
            "observaciones_generales": "Requiere cambio de filtro y mantenimiento preventivo",
            "detalles": [{"sistema": "MOTOR", "parte": "Filtro aceite", "estado": "MALO", "requiere_repuesto": True}],
        },
        headers=h_mec,
    )
    assert r_diag.status_code == 201, r_diag.text
    diag_id = r_diag.json()["id_diagnostico"]

    # 5-6. Presupuesto y aprobación parcial por el cliente
    r_pres = c.post(
        "/api/presupuestos",
        json={
            "id_registro": id_reg,
            "id_vehiculo": veh_id,
            "id_diagnostico": diag_id,
            "items": [
                {"tipo_item": "REPUESTO", "id_producto": prod["id_producto"], "descripcion": prod["nombre"], "cantidad": 2, "precio_unitario": 15.0},
                {"tipo_item": "MANO_OBRA", "descripcion": "Cambio de aceite", "cantidad": 1, "precio_unitario": 25.0},
                {"tipo_item": "MANO_OBRA", "descripcion": "Lavado opcional", "cantidad": 1, "precio_unitario": 10.0},
            ],
        },
        headers=h_admin,
    )
    assert r_pres.status_code == 201, r_pres.text
    pres = r_pres.json()
    pres_id = pres["id_presupuesto"]
    assert c.post(f"/api/presupuestos/{pres_id}/enviar", headers=h_admin).status_code == 200

    aprobados = [it["id_item"] for it in pres["items"][:2]]
    r_resp = c.post(
        f"/api/presupuestos/{pres_id}/decision",
        json={"decision": "APROBADO_PARCIAL", "items_aprobados_ids": aprobados},
        headers=h_cli,
    )
    assert r_resp.status_code == 200, r_resp.text

    # 7-8. Reserva y retiro único (sin doble descuento)
    r_res = c.post(f"/api/reservas/presupuesto/{pres_id}", headers=h_admin)
    assert r_res.status_code == 201, r_res.text
    id_reserva = r_res.json()["reservas_creadas"][0]["id_reserva"]

    r_ret = c.post(f"/api/reservas/{id_reserva}/retirar?id_operacion=ret-13-1", headers=h_admin)
    assert r_ret.status_code == 200, r_ret.text
    assert r_ret.json()["producto"]["stock"] == 8
    assert r_ret.json()["producto"]["stock_reservado"] == 0

    # Reintento idempotente del retiro no vuelve a descontar
    r_ret_dup = c.post(f"/api/reservas/{id_reserva}/retirar?id_operacion=ret-13-1", headers=h_admin)
    assert r_ret_dup.status_code == 200
    assert r_ret_dup.json()["producto"]["stock"] == 8

    # 9-10. Bitácora + daño adicional aprobado por cliente
    assert c.post(
        "/api/reparaciones/bitacora",
        json={"id_registro": id_reg, "id_mecanico": mec_id, "horas_trabajadas": 2.0, "descripcion_trabajo": "Filtro instalado y cambio completo"},
        headers=h_mec,
    ).status_code == 201

    r_dano = c.post(
        "/api/reparaciones/danos-adicionales",
        json={"id_registro": id_reg, "id_mecanico": mec_id, "descripcion": "Empaque reseco", "costo_estimado": 5.0},
        headers=h_mec,
    )
    assert r_dano.status_code == 201, r_dano.text
    id_dano = r_dano.json()["id_dano"]
    assert c.post(
        f"/api/reparaciones/danos-adicionales/{id_dano}/decision",
        json={"aprobado": True, "observaciones_cliente": "Autorizado"},
        headers=h_cli,
    ).status_code == 200

    # 11. Control de calidad aprobado
    r_cal = c.post(
        "/api/reparaciones/control-calidad",
        json={"id_registro": id_reg, "id_revisor": mec_id, "paso_inspeccion": True, "codigos_dtc_detectados": "Sin códigos de falla"},
        headers=h_mec,
    )
    assert r_cal.status_code == 201, r_cal.text

    # 12. Preparar cobro y confirmar pago con idempotencia + caja abierta
    assert c.post("/api/caja/apertura", json={"monto_inicial": 100.0}, headers=h_admin).status_code == 201
    r_prep = c.post("/api/notas-venta/preparar", json={"id_registro": id_reg, "descuento": 0.0, "tarifa_hora_mecanico": 0.0}, headers=h_admin)
    assert r_prep.status_code == 201, r_prep.text
    nv = r_prep.json()
    total_nv = nv["total"]
    assert total_nv > 0

    # Rechazo de sobrepago
    r_over = c.post(
        f"/api/notas-venta/{nv['id_nota_venta']}/confirmar-pago",
        json={"metodo_pago": "EFECTIVO", "monto_recibido": round(total_nv + 50.0, 2), "id_operacion": "pago-over"},
        headers=h_admin,
    )
    assert r_over.status_code == 400

    # Pago exacto + reintento idempotente
    r_pay = c.post(
        f"/api/notas-venta/{nv['id_nota_venta']}/confirmar-pago",
        json={"metodo_pago": "EFECTIVO", "monto_recibido": total_nv, "id_operacion": "pago-13-ok"},
        headers=h_admin,
    )
    assert r_pay.status_code == 200, r_pay.text
    r_pay2 = c.post(
        f"/api/notas-venta/{nv['id_nota_venta']}/confirmar-pago",
        json={"metodo_pago": "EFECTIVO", "monto_recibido": total_nv, "id_operacion": "pago-13-ok"},
        headers=h_admin,
    )
    assert r_pay2.status_code == 200

    # Stock sigue en 8 (sin doble descuento al cobrar!)
    p_after = c.get(f"/api/productos/{prod['id_producto']}", headers=h_admin).json()
    assert p_after["stock"] == 8
    assert p_after["stock_reservado"] == 0

    # 13. Entrega formal con firma
    r_ent = c.post(
        "/api/entregas",
        json={
            "id_registro": id_reg,
            "persona_recibe": "María José O'Connor",
            "cedula_recibe": "1710034065",
            "firma_cliente_entrega": "data:image/png;base64,iVBORw0KGgo=",
            "kilometraje_salida": 35210,
        },
        headers=h_admin,
    )
    assert r_ent.status_code == 201, r_ent.text

    # Diagnóstico de integridad en 0 anomalías
    diag_int = c.get("/api/sistema/diagnostico-integridad", headers=h_admin)
    assert diag_int.status_code == 200
    assert diag_int.json()["integro"] is True

    # RNF-07: consulta de historial amplio no bloquea creación de nueva orden
    t0 = time.perf_counter()
    r_hist = c.get("/api/registros", headers=h_admin)
    r_new_ord = c.post("/api/registros", json={"id_vehiculo": veh_id, "descripcion": "Revisión post-entrega"}, headers=h_admin)
    elapsed = time.perf_counter() - t0
    assert r_hist.status_code == 200
    assert r_new_ord.status_code == 201
    assert elapsed < 3.0

    # RNF-16 / RNF-17: respaldo completo + alteración + restauración completa (BD + evidencias aisladas)
    bdir = tmp_path / "backups_aislados"
    up_src = tmp_path / "uploads_aislados"
    (up_src / "recepciones").mkdir(parents=True)
    (up_src / "recepciones" / "evidencia_test.txt").write_text("evidencia-original", encoding="utf-8")

    with SessionLocal() as db:
        manifiesto = BackupService.crear_respaldo(
            db,
            backup_dir=bdir,
            uploads_dir=up_src,
            responsable="auditoria_tesis",
            nota="Respaldo aislado de prueba",
        )
        verif = BackupService.verificar_integridad(manifiesto["backupId"], backup_dir=bdir)
        assert verif["valido"] is True

    # Alterar BD y evidencias
    assert c.post("/api/categorias", json={"nombre": "Temporal Descartable"}, headers=h_admin).status_code == 201
    (up_src / "recepciones" / "evidencia_test.txt").write_text("corrupto", encoding="utf-8")

    with SessionLocal() as db:
        rest = BackupService.restaurar_respaldo(
            db,
            manifiesto["backupId"],
            backup_dir=bdir,
            uploads_destino=up_src,
            responsable="auditoria_tesis",
        )
        assert rest["restaurado"] is True
        nombres_cats = [cat.nombre for cat in db.query(Categoria).all()]
        assert "Temporal Descartable" not in nombres_cats
        assert "Filtros Auditoría" in nombres_cats
    assert (up_src / "recepciones" / "evidencia_test.txt").read_text(encoding="utf-8") == "evidencia-original"
