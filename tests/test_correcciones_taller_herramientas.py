"""Pruebas de las correcciones de Taller y Herramientas (RF-20, RF-21, RF-25, RF-28..31, RF-34)."""
from __future__ import annotations

import io
from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.authorization import CurrentUser
from app.core.exceptions import BusinessValidationError, EntityNotFoundError
from app.modules.facturacion.models import DetalleFactura, Factura
from app.modules.herramientas.models import Herramienta
from app.modules.inventario.models import MovimientoKardex, Producto, ReservaRepuesto
from app.modules.inventario.movimientos import OperacionInventario, consumo_neto
from app.modules.sistema.auditoria import AuditoriaOperacion
from app.modules.taller.extensiones import RecomendacionOrdenService
from app.modules.taller.models import (
    BitacoraReparacion,
    ControlCalidad,
    DanoAdicional,
    DiagnosticoVehiculo,
    ItemPresupuesto,
    Presupuesto,
    RecepcionVehiculo,
    RecomendacionOrden,
    Registro,
)
from app.modules.taller.repuestos_orden import descontar_devolucion, recalcular
from app.modules.taller.schemas import RecomendacionOrdenCreate
from app.modules.taller.service import RegistroService
from tests.test_flujo_inventario_herramientas import request_ok
from tests.test_permisos import api  # noqa: F401


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (6, 6), (20, 140, 200)).save(buf, format="PNG")
    return buf.getvalue()


def test_rf25_recalcular_conserva_danos_aprobados_y_devolucion_total(api):  # noqa: F811
    client, headers, engine = api

    with Session(engine) as db:
        db.add(
            DanoAdicional(
                id_registro=1,
                id_mecanico=2,
                descripcion="Bujía dañada",
                id_producto=1,
                costo_estimado=25.0,
                estado="APROBADO",
            )
        )
        p = db.get(Presupuesto, 1)
        p.estado = "APROBADO_TOTAL"
        p.items.append(
            ItemPresupuesto(
                tipo_item="REPUESTO",
                id_producto=1,
                descripcion="Filtro",
                cantidad=2,
                precio_unitario=10.0,
                subtotal=20.0,
                estado_aprobacion="APROBADO",
            )
        )
        db.commit()

    # Utilizar 1 unidad adicional vía endpoint para disparar recalcular
    r = client.post(
        "/api/registros/1/repuestos/utilizar",
        headers=headers[1],
        json={"id_producto": 1, "cantidad": 1, "id_operacion": "add-dano-1"},
    )
    assert r.status_code == 200, r.text

    with Session(engine) as db:
        reg = db.get(Registro, 1)
        p = db.get(Presupuesto, 1)
        # 30 de presupuesto (3 x 10) + 25 de daño aprobado = 55
        assert p.total_aprobado == 30.0
        assert reg.costo_total == 55.0

    # Devolver 3 unidades del presupuesto (deja items vacío) + 1 del daño adicional = 4?
    # Primero devolvemos solo las 3 del presupuesto (solo 1 consumida por utilizar; ajustamos consumo para probar devolución total de 3)
    with Session(engine) as db:
        p = db.get(Presupuesto, 1)
        reg = db.get(Registro, 1)
        descontar_devolucion(db, reg, 1, 3, 1)
        db.commit()

    with Session(engine) as db:
        p = db.get(Presupuesto, 1)
        reg = db.get(Registro, 1)
        assert p.items == []
        assert p.estado == "PENDIENTE"
        assert p.total_aprobado == 0.0
        # Conserva el daño adicional aprobado ($25)
        assert reg.costo_total == 25.0

    # Ahora devolver 1 unidad adicional que excede el presupuesto vacío -> descuenta el DanoAdicional aprobado
    with Session(engine) as db:
        reg = db.get(Registro, 1)
        descontar_devolucion(db, reg, 1, 1, 1)
        db.commit()

    with Session(engine) as db:
        reg = db.get(Registro, 1)
        dano = db.scalars(select(DanoAdicional).where(DanoAdicional.id_registro == 1)).one()
        assert dano.estado == "RECHAZADO"
        assert reg.costo_total == 0.0


def test_rf25_asociar_factura_y_reemplazar_detalles_locks_y_validaciones(api):  # noqa: F811
    client, headers, engine = api

    with Session(engine) as db:
        # Orden 3 en flujo integrado con presupuesto activo -> debe rechazar asociar_factura
        reg3 = db.get(Registro, 3)
        reg3.flujo_integrado = True
        db.add(
            Presupuesto(
                numero_presupuesto="PRE-TEST-3",
                id_registro=3,
                id_vehiculo=1,
                id_usuario=4,
                estado="BORRADOR",
                total_presupuestado=30.0,
            )
        )
        fac_libre = Factura(id_usuario=4, costo_total=40.0, origen_venta="TALLER")
        fac_inv = Factura(id_usuario=4, costo_total=10.0, origen_venta="INVENTARIO")
        db.add_all([fac_libre, fac_inv])
        db.flush()
        id_fac_libre = fac_libre.id_factura
        id_fac_inv = fac_inv.id_factura
        db.commit()

    assert (
        client.put(f"/api/registros/3/factura", json={"idFactura": id_fac_libre}, headers=headers[1]).status_code == 400
    )

    # Orden sin flujo integrado pero ENTREGADA -> rechazada
    with Session(engine) as db:
        reg3 = db.get(Registro, 3)
        reg3.flujo_integrado = False
        reg3.estado = 3
        db.commit()
    assert (
        client.put(f"/api/registros/3/factura", json={"idFactura": id_fac_libre}, headers=headers[1]).status_code == 400
    )

    # Reabrir orden 3 para probar rechazo de factura de venta directa INVENTARIO y movimiento previo
    with Session(engine) as db:
        reg3 = db.get(Registro, 3)
        reg3.estado = 1
        db.commit()

    assert (
        client.put(f"/api/registros/3/factura", json={"idFactura": id_fac_inv}, headers=headers[1]).status_code == 400
    )

    # Factura con detalle que ya movió Kardex en otro contexto (sin orden) NO debe mutar MovimientoKardex.id_registro
    with Session(engine) as db:
        fac_mov = Factura(id_usuario=4, costo_total=10.0, origen_venta="TALLER")
        db.add(fac_mov)
        db.flush()
        det = DetalleFactura(id_factura=fac_mov.id_factura, id_producto=1, descripcion="Filtro", cantidad=1, precio_unitario=10.0, subtotal=10.0)
        db.add(det)
        db.flush()
        mov = MovimientoKardex(
            id_producto=1,
            tipo_movimiento="SALIDA",
            cantidad=1,
            stock_anterior=10,
            stock_nuevo=9,
            origen="DETALLE_FACTURA",
            id_registro=None,
        )
        db.add(mov)
        db.flush()
        db.add(
            OperacionInventario(
                clave=f"detalle:{det.id_detalle}",
                huella="detalle",
                resultado={"id_movimiento": mov.id_movimiento, "id_factura": fac_mov.id_factura},
            )
        )
        id_fac_mov = fac_mov.id_factura
        id_mov = mov.id_movimiento
        db.commit()

    assert (
        client.put(f"/api/registros/3/factura", json={"idFactura": id_fac_mov}, headers=headers[1]).status_code == 400
    )
    with Session(engine) as db:
        assert db.get(MovimientoKardex, id_mov).id_registro is None

    # reemplazar_detalles_factura sincroniza stock en aumento y reversión con locks ordenados
    res_rep1 = client.put(
        "/api/registros/3/detalles-factura",
        json={
            "observaciones": "Ajuste inicial",
            "detalles": [{"id_producto": 1, "descripcion": "Filtro", "cantidad": 2, "precio_unitario": 10.0}],
        },
        headers=headers[1],
    )
    assert res_rep1.status_code == 200, res_rep1.text
    assert res_rep1.json()["costo_total"] == 20.0
    with Session(engine) as db:
        assert db.get(Producto, 1).stock == 8
        assert consumo_neto(db, 3, 1) == 2

    res_rep2 = client.put(
        "/api/registros/3/detalles-factura",
        json={
            "detalles": [{"id_producto": 1, "descripcion": "Filtro", "cantidad": 1, "precio_unitario": 10.0}],
        },
        headers=headers[1],
    )
    assert res_rep2.status_code == 200, res_rep2.text
    assert res_rep2.json()["costo_total"] == 10.0
    with Session(engine) as db:
        assert db.get(Producto, 1).stock == 9
        assert consumo_neto(db, 3, 1) == 1


def test_rf20_recomendaciones_crud_bloqueos_y_observaciones_seguras(api):  # noqa: F811
    client, headers, engine = api

    # Crear recomendación válida como MECANICO (orden 1 está asignada a mecánico 2)
    r_create = client.post(
        "/api/registros/1/recomendaciones",
        json={"prioridad": "PREVENTIVA", "descripcion": "Cambiar banda en 5000 km"},
        headers=headers[2],
    )
    assert r_create.status_code == 201, r_create.text
    rec_id = r_create.json()["id_recomendacion"]

    # Actualizar y eliminar vía HTTP (ADMIN)
    r_upd = client.put(
        f"/api/registros/1/recomendaciones/{rec_id}",
        json={"prioridad": "URGENTE", "descripcion": "Cambiar banda de inmediato"},
        headers=headers[1],
    )
    assert r_upd.status_code == 200, r_upd.text
    assert r_upd.json()["prioridad"] == "URGENTE"
    assert r_upd.json()["descripcion"] == "Cambiar banda de inmediato"

    # Verificar alcance en servicio: mecánico 3 (no asignado a orden 1) no puede actualizar/eliminar
    with Session(engine) as db:
        db.info["actor"] = CurrentUser(id_usuario=3, roles=frozenset({"MECANICO"}), permisos=frozenset())
        try:
            RecomendacionOrdenService.actualizar(
                db, 1, rec_id, type("P", (), {"prioridad": "INFORMATIVA", "descripcion": "Intento ajeno"})(), 3
            )
            assert False, "Debió fallar por alcance"
        except EntityNotFoundError:
            pass

    r_del = client.delete(f"/api/registros/1/recomendaciones/{rec_id}", headers=headers[1])
    assert r_del.status_code == 204
    assert client.get("/api/registros/1/recomendaciones", headers=headers[1]).json() == []

    # Verificar auditoría
    with Session(engine) as db:
        acciones = [
            a.accion
            for a in db.scalars(select(AuditoriaOperacion).where(AuditoriaOperacion.entidad == "RecomendacionOrden")).all()
        ]
        assert "RECOMENDACION_CREADA" in acciones
        assert "RECOMENDACION_ACTUALIZADA" in acciones
        assert "RECOMENDACION_ELIMINADA" in acciones

    # Orden ENTREGADA bloquea creación, actualización y eliminación
    rec2 = client.post(
        "/api/registros/1/recomendaciones",
        json={"prioridad": "INFORMATIVA", "descripcion": "Revisar presión de llantas"},
        headers=headers[1],
    ).json()
    with Session(engine) as db:
        db.get(Registro, 1).estado = 3
        db.commit()

    assert (
        client.post(
            "/api/registros/1/recomendaciones",
            json={"prioridad": "URGENTE", "descripcion": "Otra recomendación"},
            headers=headers[1],
        ).status_code
        == 400
    )
    assert (
        client.put(
            f"/api/registros/1/recomendaciones/{rec2['id_recomendacion']}",
            json={"prioridad": "URGENTE"},
            headers=headers[1],
        ).status_code
        == 400
    )
    assert (
        client.delete(
            f"/api/registros/1/recomendaciones/{rec2['id_recomendacion']}",
            headers=headers[1],
        ).status_code
        == 400
    )

    # Helper de observaciones seguras: no duplica y trunca limpiamente a 1000 chars
    obs = RegistroService._anexar_observacion("A" * 985, "Presupuesto rechazado")
    assert len(obs) <= 1000
    assert obs.endswith("Presupuesto rechazado")
    obs_repetida = RegistroService._anexar_observacion(obs, "Presupuesto rechazado")
    assert obs_repetida == obs


def test_rf21_listado_registros_valida_estado_y_fechas(api):  # noqa: F811
    client, headers, _ = api

    assert client.get("/api/registros?estado=4", headers=headers[1]).status_code == 400
    assert client.get("/api/registros?estado=-1", headers=headers[1]).status_code == 400
    assert client.get("/api/registros?fecha_inicio=2026-13-01", headers=headers[1]).status_code == 400
    assert client.get("/api/registros?fecha_fin=invalida", headers=headers[1]).status_code == 400
    assert client.get("/api/registros?fecha_inicio=2026-01-01-extra", headers=headers[1]).status_code == 400
    assert (
        client.get(
            "/api/registros?fecha_inicio=2026-12-20&fecha_fin=2026-12-01",
            headers=headers[1],
        ).status_code
        == 400
    )

    ok = client.get("/api/registros?estado=1&fecha_inicio=2020-01-01&fecha_fin=2099-12-31", headers=headers[1])
    assert ok.status_code == 200
    assert ok.headers["X-Total-Count"] == str(len(ok.json())) == "3"


def test_rf31_rf34_pago_flujo_integrado_consumo_y_referencia_normalizada(api):  # noqa: F811
    client, headers, engine = api

    # Orden 3 en flujo_integrado=True sin completar etapas -> POST /pagos debe rechazar con 400
    with Session(engine) as db:
        reg3 = db.get(Registro, 3)
        reg3.flujo_integrado = True
        reg3.costo_total = 10.0
        db.commit()

    assert (
        client.post(
            "/api/registros/3/pagos",
            json={"monto": 10, "metodo_pago": "EFECTIVO", "id_operacion": "sin-etapas"},
            headers=headers[1],
        ).status_code
        == 400
    )

    # Completar etapas de orden 3 sin NotaDeVenta para probar sincronización directa de consumo tras pago total
    with Session(engine) as db:
        db.add(
            RecepcionVehiculo(
                id_registro=3,
                id_vehiculo=1,
                kilometraje=1500,
                foto_frente="a",
                foto_posterior="b",
                foto_lateral_izq="c",
                foto_lateral_der="d",
                firma_cliente="f",
            )
        )
        db.add(DiagnosticoVehiculo(id_registro=3, id_vehiculo=1, id_mecanico=3))
        p3 = Presupuesto(
            numero_presupuesto="PRE-TEST-3B",
            id_registro=3,
            id_vehiculo=1,
            id_usuario=4,
            estado="APROBADO_TOTAL",
            total_presupuestado=10.0,
            total_aprobado=10.0,
        )
        p3.items.append(
            ItemPresupuesto(
                tipo_item="REPUESTO",
                id_producto=1,
                descripcion="Filtro",
                cantidad=1,
                precio_unitario=10.0,
                subtotal=10.0,
                estado_aprobacion="APROBADO",
            )
        )
        db.add(p3)
        db.add(BitacoraReparacion(id_registro=3, id_mecanico=3, horas_trabajadas=1, descripcion_trabajo="Instalación"))
        # Simulamos reserva activa sin retirar aún y control de calidad aprobado tras consumo simulado o directo
        # Primero consumimos vía reserva para pasar validar_etapa('calidad'/'cobro'), luego probamos orden no-integrada sin consumo previo
        db.commit()

    # Probar sincronización de consumo pendiente en pago directo (orden 1 con presupuesto aprobado, flujo_integrado=False)
    with Session(engine) as db:
        p1 = db.get(Presupuesto, 1)
        p1.estado = "APROBADO_TOTAL"
        p1.total_presupuestado = 10.0
        p1.total_aprobado = 10.0
        p1.items.append(
            ItemPresupuesto(
                tipo_item="REPUESTO",
                id_producto=1,
                descripcion="Filtro",
                cantidad=1,
                precio_unitario=10.0,
                subtotal=10.0,
                estado_aprobacion="APROBADO",
            )
        )
        # Eliminar nota 1 y desvincular factura 1 para probar rama directa de registrar_pago_orden con costo_total=10
        from app.modules.facturacion.models import NotaDeVenta
        n1 = db.get(NotaDeVenta, 1)
        if n1:
            db.delete(n1)
        reg1 = db.get(Registro, 1)
        reg1.id_factura = None
        reg1.costo_total = 10.0
        db.commit()

    # Idempotencia con referencia con espacios / vacía / None
    r_p1 = client.post(
        "/api/registros/1/pagos",
        json={"monto": 5, "metodo_pago": "TRANSFERENCIA", "numero_referencia": "  REF-100  ", "id_operacion": "op-ref-1"},
        headers=headers[1],
    )
    assert r_p1.status_code == 201, r_p1.text

    r_p1_rep = client.post(
        "/api/registros/1/pagos",
        json={"monto": 5, "metodo_pago": "TRANSFERENCIA", "numero_referencia": "REF-100", "id_operacion": "op-ref-1"},
        headers=headers[1],
    )
    assert r_p1_rep.status_code == 201, r_p1_rep.text

    r_p1_diff = client.post(
        "/api/registros/1/pagos",
        json={"monto": 5, "metodo_pago": "TRANSFERENCIA", "numero_referencia": "REF-999", "id_operacion": "op-ref-1"},
        headers=headers[1],
    )
    assert r_p1_diff.status_code == 400

    # Segundo pago con referencia "" y reintento con None -> idempotente y al completar PAGADO sincroniza consumo del presupuesto
    r_p2 = client.post(
        "/api/registros/1/pagos",
        json={"monto": 5, "metodo_pago": "EFECTIVO", "numero_referencia": "   ", "id_operacion": "op-ref-2"},
        headers=headers[1],
    )
    assert r_p2.status_code == 201, r_p2.text
    assert r_p2.json()["estado_pago"] == "PAGADO"

    r_p2_rep = client.post(
        "/api/registros/1/pagos",
        json={"monto": 5, "metodo_pago": "EFECTIVO", "numero_referencia": None, "id_operacion": "op-ref-2"},
        headers=headers[1],
    )
    assert r_p2_rep.status_code == 201, r_p2_rep.text

    with Session(engine) as db:
        assert consumo_neto(db, 1, 1) == 1
        assert db.get(Producto, 1).stock == 9


def test_rf28_rf29_rf30_herramientas_parcial_cantidad_cero_imagen_y_filtros(api, tmp_path, monkeypatch):  # noqa: F811
    client, headers, engine = api
    upload_root = tmp_path / "uploads"
    monkeypatch.setattr("app.shared.storage_service.LOCAL_UPLOAD_ROOT", upload_root)
    monkeypatch.setattr("app.shared.storage_service.storage_service._supabase_configured", lambda: False)
    auth_admin = {"Authorization": headers[1]["Authorization"]}

    # Subir dos imágenes reales
    up1 = client.post(
        "/api/herramientas/upload",
        files={"archivo": ("h1.png", _png_bytes(), "image/png")},
        headers=auth_admin,
    ).json()["url"]
    up2 = client.post(
        "/api/herramientas/upload",
        files={"archivo": ("h2.png", _png_bytes(), "image/png")},
        headers=auth_admin,
    ).json()["url"]

    from app.shared.storage_service import storage_service
    assert storage_service.resolver_archivo_local(up1).is_file()
    assert storage_service.resolver_archivo_local(up2).is_file()

    # Crear herramientas: una operativa y una compartiendo up2, otra con cantidad=0 en BAJA
    h1 = request_ok(
        client,
        "POST",
        "/api/herramientas",
        headers[1],
        {
            "codigo": "T-001",
            "nombre": "Gato Hidráulico",
            "marca": "Truper",
            "modelo": "GH-2T",
            "ubicacion": "Estante A",
            "cantidad": 2,
            "estado": "OPERATIVA",
            "ruta_imagen": up1,
        },
    )
    h2 = request_ok(
        client,
        "POST",
        "/api/herramientas",
        headers[1],
        {
            "codigo": "T-002",
            "nombre": "Compresor de Aire",
            "ubicacion": "Estante B",
            "cantidad": 0,
            "estado": "BAJA",
            "ruta_imagen": up2,
        },
    )
    h3 = request_ok(
        client,
        "POST",
        "/api/herramientas",
        headers[1],
        {
            "codigo": "T-003",
            "nombre": "Llave Impacto",
            "ubicacion": "Estante A",
            "cantidad": 1,
            "estado": "MANTENIMIENTO",
            "ruta_imagen": up2,
        },
    )

    # Cantidad 0 rechazada en OPERATIVA
    assert (
        client.post(
            "/api/herramientas",
            json={"codigo": "T-BAD", "nombre": "Taladro", "cantidad": 0, "estado": "OPERATIVA"},
            headers=headers[1],
        ).status_code
        == 400
    )

    # PATCH parcial solo ADMIN (MECANICO y CLIENTE -> 403)
    assert client.patch(f"/api/herramientas/{h1['id_herramienta']}", json={"ubicacion": "Zona 2"}, headers=headers[2]).status_code == 403
    assert client.patch(f"/api/herramientas/{h1['id_herramienta']}", json={"ubicacion": "Zona 2"}, headers=headers[4]).status_code == 403

    # PUT y PATCH parciales NO borran marca, modelo ni ruta_imagen
    r_put = client.put(
        f"/api/herramientas/{h1['id_herramienta']}",
        json={"ubicacion": "Estante C"},
        headers=headers[1],
    )
    assert r_put.status_code == 200, r_put.text
    assert r_put.json()["marca"] == "Truper"
    assert r_put.json()["modelo"] == "GH-2T"
    assert r_put.json()["ruta_imagen"] == up1
    assert r_put.json()["ubicacion"] == "Estante C"

    # Limpiar ruta_imagen de h1 -> elimina archivo local porque nadie más lo usa
    r_patch_clear = client.patch(
        f"/api/herramientas/{h1['id_herramienta']}",
        json={"ruta_imagen": None, "estado": "DANADA", "cantidad": 0},
        headers=headers[1],
    )
    assert r_patch_clear.status_code == 200, r_patch_clear.text
    assert r_patch_clear.json()["ruta_imagen"] is None
    assert r_patch_clear.json()["cantidad"] == 0
    assert storage_service.resolver_archivo_local(up1) is None

    # Cambiar ruta_imagen de h2 -> NO elimina up2 porque h3 aún la usa
    r_patch_h2 = client.patch(
        f"/api/herramientas/{h2['id_herramienta']}",
        json={"ruta_imagen": None},
        headers=headers[1],
    )
    assert r_patch_h2.status_code == 200
    assert storage_service.resolver_archivo_local(up2) is not None

    # Filtros de GET /api/herramientas con alias, q, ubicacion, offset/limit y X-Total-Count
    r_disp = client.get("/api/herramientas?estado=DISPONIBLE", headers=headers[2])
    assert r_disp.status_code == 200
    assert r_disp.json() == []  # h1 pasó a DANADA

    r_mant = client.get("/api/herramientas?estado=EN_MANTENIMIENTO", headers=headers[2])
    assert [item["codigo"] for item in r_mant.json()] == ["T-003"]

    r_fuera = client.get("/api/herramientas?estado=FUERA_SERVICIO", headers=headers[2])
    assert {item["codigo"] for item in r_fuera.json()} == {"T-001", "T-002"}

    r_q = client.get("/api/herramientas?q=truper&ubicacion=estante", headers=headers[2])
    assert [item["codigo"] for item in r_q.json()] == ["T-001"]
    assert r_q.headers["X-Total-Count"] == "1"

    r_pag = client.get("/api/herramientas?offset=1&limit=1", headers=headers[2])
    assert r_pag.status_code == 200
    assert r_pag.headers["X-Total-Count"] == "3"
    assert len(r_pag.json()) == 1


def test_revisar_nota_venta_idempotencia_referencia_presupuesto_parcial_flujo_y_producto_inactivo(api):  # noqa: F811
    client, headers, engine = api
    from app.modules.taller.models import DanoAdicional, ItemPresupuesto, Presupuesto
    from app.modules.inventario.models import Producto

    # 1. Preparar Nota de Venta en orden 1 y validar idempotencia de numero_referencia con espacios
    request_ok(client, "POST", "/api/presupuestos", headers[1], {
        "id_registro": 1,
        "id_vehiculo": 1,
        "id_usuario": 4,
        "aprobar_inmediatamente": True,
        "items": [
            {"tipo_item": "MANO_OBRA", "descripcion": "Mano de obra", "cantidad": 1, "precio_unitario": 20.0},
            {"tipo_item": "REPUESTO", "id_producto": 1, "descripcion": "Filtro", "cantidad": 1, "precio_unitario": 10.0},
        ],
    })
    nota = request_ok(client, "POST", "/api/notas-venta/preparar", headers[1], {"id_registro": 1})
    p_nv = client.post(
        f"/api/notas-venta/{nota['id_nota_venta']}/confirmar-pago",
        json={"monto": 30.0, "metodo_pago": "TRANSFERENCIA", "numero_referencia": "  REF-NV-1  ", "id_operacion": "op-nv-ref"},
        headers=headers[1],
    )
    assert p_nv.status_code == 200, p_nv.text
    p_nv_rep = client.post(
        f"/api/notas-venta/{nota['id_nota_venta']}/confirmar-pago",
        json={"monto": 30.0, "metodo_pago": "TRANSFERENCIA", "numero_referencia": "REF-NV-1", "id_operacion": "op-nv-ref"},
        headers=headers[1],
    )
    assert p_nv_rep.status_code == 200, p_nv_rep.text
    assert p_nv_rep.json().get("idempotente") is True

    # 2. En /api/registros/{id}/flujo, mecánico sin inventario_entradas no ve costo_unitario
    flujo_mec = client.get("/api/registros/1/flujo", headers=headers[2])
    assert flujo_mec.status_code == 200, flujo_mec.text
    rep_mec = flujo_mec.json()["repuestos_consumidos"]
    assert len(rep_mec) >= 1
    assert "costo_unitario" not in rep_mec[0]

    flujo_adm = client.get("/api/registros/1/flujo", headers=headers[1])
    assert "costo_unitario" in flujo_adm.json()["repuestos_consumidos"][0]

    # 3. En orden 2, presupuesto APROBADO_PARCIAL + DanoAdicional aprobado: editar solo descuento conserva POSTERGADO y daños
    with Session(engine) as db:
        p2 = Presupuesto(
            id_registro=2,
            id_vehiculo=2,
            id_usuario=5,
            numero_presupuesto="PRE-PARCIAL-2",
            estado="APROBADO_PARCIAL",
            subtotal_mano_obra=50.0,
            subtotal_repuestos=0.0,
            total_presupuestado=50.0,
            total_aprobado=20.0,
        )
        db.add(p2)
        db.flush()
        db.add_all([
            ItemPresupuesto(id_presupuesto=p2.id_presupuesto, tipo_item="MANO_OBRA", descripcion="Item aprobado", cantidad=1, precio_unitario=20.0, subtotal=20.0, estado_aprobacion="APROBADO"),
            ItemPresupuesto(id_presupuesto=p2.id_presupuesto, tipo_item="MANO_OBRA", descripcion="Item postergado", cantidad=1, precio_unitario=30.0, subtotal=30.0, estado_aprobacion="POSTERGADO"),
            DanoAdicional(id_registro=2, descripcion="Daño extra aprobado", costo_estimado=15.0, estado="APROBADO"),
        ])
        db.get(Registro, 2).costo_total = 35.0
        db.commit()
        p2_id = p2.id_presupuesto

    r_upd = client.put(
        f"/api/presupuestos/{p2_id}",
        json={"observaciones": "Ajuste sin tocar items", "descuento": 5.0},
        headers=headers[1],
    )
    assert r_upd.status_code == 200, r_upd.text
    with Session(engine) as db:
        p2_db = db.get(Presupuesto, p2_id)
        assert p2_db.estado == "APROBADO_PARCIAL"
        assert p2_db.total_aprobado == 15.0
        estados_items = {it.descripcion: it.estado_aprobacion for it in p2_db.items}
        assert estados_items["Item postergado"] == "POSTERGADO"
        assert db.get(Registro, 2).costo_total == 30.0  # 15 + 15 de daño aprobado

    # 4. reemplazar_detalles_factura rechaza agregar producto desactivado
    with Session(engine) as db:
        prod_inactivo = Producto(codigo_personal="INACT-1", codigo_barras="7869990001112", nombre="Bujía Inactiva", id_categoria=1, stock=5, costo=2.0, pvp=5.0, activo=False)
        db.add(prod_inactivo)
        db.commit()
        pid_inact = prod_inactivo.id_producto

    r_det_inact = client.put(
        "/api/registros/2/detalles-factura",
        json={"detalles": [{"id_producto": pid_inact, "descripcion": "Bujía Inactiva", "cantidad": 1, "precio_unitario": 5.0}]},
        headers=headers[1],
    )
    assert r_det_inact.status_code == 400
    assert "desactivado" in r_det_inact.text
