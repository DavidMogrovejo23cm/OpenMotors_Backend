"""Una sola vía transaccional para movimientos físicos de inventario y reservas.

Invariantes garantizadas:
- stock >= 0, stock_reservado >= 0, stock_reservado <= stock
- stock_disponible == max(0, stock - stock_reservado)
- stock == sum(ENTRADA) - sum(SALIDA) + sum(AJUSTE: stock_nuevo - stock_anterior)
- stock_reservado == sum(reservas_repuesto.cantidad WHERE estado == 'RESERVADO')
- Bloqueo en orden estable ascendente por id_producto para reducir deadlocks.
"""
from datetime import date, datetime
import hashlib
import json
from sqlalchemy import Column, String, JSON, update, func, case
from app.core.database import Base
from app.core.access_scope import scoped_query
from app.core.exceptions import BusinessValidationError, EntityNotFoundError, ConflictError
from app.modules.inventario.models import Producto, MovimientoKardex, ReservaRepuesto
from app.modules.sistema.auditoria import registrar_auditoria
from app.modules.taller.models import Registro


class OperacionInventario(Base):
    __tablename__ = "operaciones_inventario"
    clave = Column(String(160), primary_key=True)
    huella = Column(String(64), nullable=False)
    resultado = Column(JSON, nullable=False)


ORIGENES_ENTRADA_PERMITIDOS = frozenset({
    "COMPRA_PROVEEDOR",
    "SALDO_INICIAL",
    "DEVOLUCION_TALLER",
    "REPOSICION",
    "INGRESO_MANUAL",
    "AJUSTE_MANUAL",
    "AJUSTE_AUDITADO",
    "ESCANEO_MANUAL",
    "ANULACION_FACTURA",
    "ANULACION_DETALLE_ORDEN",
})

ORIGENES_SALIDA_PERMITIDOS = frozenset({
    "TALLER_ORDEN",
    "RETIRO_INSTALACION_TALLER",
    "VENTA_MOSTRADOR",
    "SALIDA_MANUAL",
    "AJUSTE_MANUAL",
    "AJUSTE_AUDITADO",
    "ESCANEO_MANUAL",
    "CONSUMO_INTERNO",
    "MERMA",
})


def construir_alerta_stock(prod: Producto) -> dict:
    """Devuelve los campos estándar de alerta de stock mínimo / sin stock para respuestas de API."""
    sin_stock = bool(prod.sin_stock)
    alerta = bool(prod.alerta_stock_minimo)
    mensaje = (
        "ALERTA DE STOCK: producto sin existencias disponibles"
        if sin_stock
        else ("ALERTA DE STOCK: se alcanzó el mínimo" if alerta else None)
    )
    return {
        "alerta_stock_minimo": alerta,
        "sin_stock": sin_stock,
        "mensaje_alerta": mensaje,
    }


def bloquear_orden(db, id_registro):
    if id_registro is None:
        return None
    reg = scoped_query(db, Registro).filter(Registro.id_registro == id_registro).with_for_update(of=Registro).first()
    if not reg:
        raise EntityNotFoundError("Orden", id_registro)
    return reg


def bloquear_producto(db, id_producto):
    prod = (
        db.query(Producto)
        .filter(Producto.id_producto == id_producto)
        .with_for_update(of=Producto)
        .populate_existing()
        .first()
    )
    if not prod:
        raise EntityNotFoundError("Producto", id_producto)
    return prod


def bloquear_productos_ordenados(db, ids_productos):
    """Bloquea múltiples productos en orden ascendente de id_producto para evitar deadlocks."""
    ordenados = sorted({int(pid) for pid in ids_productos})
    return {pid: bloquear_producto(db, pid) for pid in ordenados}


def mover(db, prod, delta, origen, usuario=None, orden=None, motivo=None, tipo_movimiento_override=None, **extras):
    if not isinstance(delta, int) or isinstance(delta, bool) or not delta:
        raise BusinessValidationError("La cantidad del movimiento debe ser un entero distinto de cero")
    condition = Producto.id_producto == prod.id_producto
    if delta < 0:
        condition = condition & (Producto.stock - Producto.stock_reservado >= -delta)
    result = db.execute(
        update(Producto)
        .where(condition)
        .values(stock=Producto.stock + delta, fecha_modificacion=datetime.now())
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        db.refresh(prod)
        disp = prod.stock_disponible
        raise BusinessValidationError(
            f"Stock insuficiente para '{prod.nombre}'. Puedes usar o vender {disp} unidad(es) "
            f"(en bodega: {prod.stock}, apartadas para órdenes: {prod.stock_reservado})."
        )
    db.refresh(prod)
    tipo_mov = tipo_movimiento_override or ("ENTRADA" if delta > 0 else "SALIDA")
    mov = MovimientoKardex(
        id_producto=prod.id_producto,
        tipo_movimiento=tipo_mov,
        cantidad=abs(delta),
        stock_anterior=prod.stock - delta,
        stock_nuevo=prod.stock,
        origen=origen,
        id_usuario=usuario,
        id_registro=orden,
        motivo=motivo,
        codigo_escaneado=prod.codigo_barras or prod.codigo_personal,
        costo_unitario=float(prod.costo or 0),
        precio_unitario=float(prod.pvp or 0),
        **extras,
    )
    db.add(mov)
    db.flush()
    return mov


def consumo_neto(db, orden, producto):
    value = (
        db.query(
            func.coalesce(
                func.sum(
                    case(
                        (MovimientoKardex.tipo_movimiento == "SALIDA", MovimientoKardex.cantidad),
                        (MovimientoKardex.tipo_movimiento == "ENTRADA", -MovimientoKardex.cantidad),
                        (MovimientoKardex.tipo_movimiento == "AJUSTE", MovimientoKardex.stock_anterior - MovimientoKardex.stock_nuevo),
                        else_=0,
                    )
                ),
                0,
            )
        )
        .filter(MovimientoKardex.id_registro == orden, MovimientoKardex.id_producto == producto)
        .scalar()
    )
    return max(0, int(value))


def devoluciones_orden(db, orden: int, producto: int) -> int:
    """Total de unidades devueltas (ENTRADA) para una pareja (orden, producto)."""
    value = (
        db.query(func.coalesce(func.sum(MovimientoKardex.cantidad), 0))
        .filter(
            MovimientoKardex.id_registro == orden,
            MovimientoKardex.id_producto == producto,
            MovimientoKardex.tipo_movimiento == "ENTRADA",
        )
        .scalar()
    )
    return max(0, int(value or 0))


def asegurar_consumo(db, orden, producto, cantidad, origen, usuario=None, cerrar_reservas=False, permitir_en_cobro=False):
    if cantidad <= 0 or int(cantidad) != cantidad:
        raise BusinessValidationError("Los repuestos de inventario requieren cantidades enteras positivas")
    reg = bloquear_orden(db, orden)
    prod = bloquear_producto(db, producto)
    consumo_actual = consumo_neto(db, orden, producto)
    difference = max(0, int(cantidad) - consumo_actual)
    if difference > 0:
        from app.modules.taller.flujo import validar_consumo_orden
        validar_consumo_orden(
            db,
            reg,
            id_producto=producto,
            cantidad_adicional=difference,
            permitir_en_cobro=permitir_en_cobro,
        )
    if cerrar_reservas:
        pending = (
            db.query(ReservaRepuesto)
            .filter_by(id_registro=orden, id_producto=producto, estado="RESERVADO")
            .order_by(ReservaRepuesto.id_reserva)
            .with_for_update(of=ReservaRepuesto)
            .all()
        )
        retired_hist = int(
            db.query(func.coalesce(func.sum(ReservaRepuesto.cantidad), 0))
            .filter_by(id_registro=orden, id_producto=producto, estado="RETIRADO")
            .scalar()
            or 0
        )
        retired_vigente = max(0, retired_hist - devoluciones_orden(db, orden, producto))
        for reserva in pending:
            if retired_vigente + reserva.cantidad > cantidad:
                raise BusinessValidationError(
                    "Hay reservas superiores a los repuestos aprobados; libere el excedente antes de cobrar"
                )
            if prod.stock_reservado < reserva.cantidad:
                raise BusinessValidationError("La reserva necesita conciliación de inventario")
            prod.stock_reservado -= reserva.cantidad
            reserva.estado = "RETIRADO"
            reserva.fecha_retiro = datetime.now()
            retired_vigente += reserva.cantidad
        db.flush()
    return mover(db, prod, -difference, origen, usuario, orden, "Consumo único de repuestos de la orden") if difference else None


def liberar_reservas_orden(db, id_registro: int, motivo: str, actor_id=None) -> int:
    """Libera atómicamente todas las reservas RESERVADO de una orden bloqueando productos en orden."""
    reservas = (
        db.query(ReservaRepuesto)
        .filter_by(id_registro=id_registro, estado="RESERVADO")
        .order_by(ReservaRepuesto.id_producto.asc(), ReservaRepuesto.id_reserva.asc())
        .with_for_update(of=ReservaRepuesto)
        .all()
    )
    if not reservas:
        return 0
    productos = bloquear_productos_ordenados(db, [r.id_producto for r in reservas])
    ahora = datetime.now()
    for reserva in reservas:
        prod = productos[reserva.id_producto]
        prod.stock_reservado = max(0, int(prod.stock_reservado or 0) - int(reserva.cantidad or 0))
        reserva.estado = "LIBERADO"
        reserva.fecha_liberacion = ahora
        reserva.motivo_liberacion = motivo
        if actor_id:
            reserva.id_usuario = actor_id
    db.flush()
    registrar_auditoria(
        db,
        actor_id,
        "RESERVAS_LIBERADAS_ORDEN",
        "Registro",
        id_registro,
        f"Se liberaron {len(reservas)} reserva(s) activa(s) de orden #{id_registro}. Motivo: {motivo}",
    )
    return len(reservas)


def make_operation_key(db, prefix: str, key: str | None, data: dict):
    if not key:
        return None, None
    actor = db.info.get("actor")
    actor_id = actor.id_usuario if actor else 0
    fingerprint = hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()
    return f"{prefix}:{actor_id}:{key}", fingerprint


def cache_key(db, payload, kind):
    actor = db.info.get("actor")
    key = getattr(payload, "id_operacion", None)
    if not key:
        return None, None
    data = payload.model_dump(exclude={"id_operacion", "id_usuario"})
    fingerprint = hashlib.sha256(json.dumps({"tipo": kind, **data}, sort_keys=True, default=str).encode()).hexdigest()
    return f"mov:{actor.id_usuario if actor else payload.id_usuario or 0}:{key}", fingerprint


def cached(db, key, fingerprint):
    previous = db.get(OperacionInventario, key) if key else None
    if previous:
        if previous.huella != fingerprint:
            raise ConflictError("La operación ya existe con otros datos")
        return previous.resultado
    return None


def registrar_escaneo(db, payload, entrada=True):
    from app.modules.inventario.service import KardexService

    key, fingerprint = cache_key(db, payload, "ENTRADA" if entrada else "SALIDA")
    previous = cached(db, key, fingerprint)
    if previous is not None:
        return previous
    motivo = (payload.motivo or "").strip()
    if len(motivo) < 2:
        raise BusinessValidationError("El motivo del movimiento es obligatorio")

    origen_norm = (payload.origen or ("COMPRA_PROVEEDOR" if entrada else "TALLER_ORDEN")).strip().upper()
    permitidos = ORIGENES_ENTRADA_PERMITIDOS if entrada else ORIGENES_SALIDA_PERMITIDOS
    if origen_norm not in permitidos:
        raise BusinessValidationError(
            f"El origen '{origen_norm}' no es válido para {'entradas' if entrada else 'salidas'} de inventario"
        )

    reg = bloquear_orden(db, getattr(payload, "id_registro", None))
    if reg and reg.estado == 3:
        raise BusinessValidationError("La orden ya fue entregada; no se pueden mover repuestos")
    if not entrada and reg and reg.estado == 2:
        raise BusinessValidationError("La orden ya está finalizada; reábrela si necesitas registrar más repuestos")
    codigo = payload.codigo_barras.strip()
    if not codigo:
        raise BusinessValidationError("Debe ingresar un código de barras")
    from app.modules.inventario.service import LEGACY_GENERIC_CODES, _validar_codigos_unicos
    if codigo.lower() in LEGACY_GENERIC_CODES:
        raise BusinessValidationError(
            f"El código '{codigo}' es genérico de proveedor y no identifica un producto único"
        )
    prod = KardexService.buscar_por_codigo(db, codigo)
    if not prod and entrada and payload.crear_si_no_existe and payload.nombre:
        actor = db.info.get("actor")
        if actor and "ADMIN" not in actor.roles and "inventario_entradas" not in actor.permisos:
            raise BusinessValidationError("No tiene permisos para crear nuevos productos en el catálogo")
        from app.core.validaciones_ec import validar_codigo_barras
        try:
            codigo_barras_val = validar_codigo_barras(codigo)
        except ValueError as exc:
            raise BusinessValidationError(str(exc))
        _validar_codigos_unicos(db, codigo_personal=codigo, codigo_barras=codigo_barras_val)

        from app.modules.inventario.models import Categoria
        if payload.id_categoria is not None:
            category = db.query(Categoria).filter_by(id_categoria=payload.id_categoria).first()
            if not category:
                raise EntityNotFoundError("Categoria", payload.id_categoria)
        else:
            category = db.query(Categoria).first()
            if not category:
                category = Categoria(nombre="Repuestos Generales")
                db.add(category)
                db.flush()
        prod = Producto(
            nombre=payload.nombre.strip(),
            codigo_personal=codigo,
            codigo_barras=codigo_barras_val,
            id_categoria=category.id_categoria,
            unidad_medida=(getattr(payload, "unidad_medida", None) or "UNIDAD").strip().upper(),
            activo=True,
            stock=0,
            stock_reservado=0,
            costo=payload.costo_unitario or 0,
            pvp=payload.precio_venta or 0,
            marca=payload.marca,
            stock_minimo=payload.stock_minimo if payload.stock_minimo is not None else 2,
            duracion_estimada_km=getattr(payload, "duracion_estimada_km", None),
        )
        db.add(prod)
        db.flush()
        registrar_auditoria(
            db,
            payload.id_usuario,
            "PRODUCTO_CREADO",
            "Producto",
            prod.id_producto,
            f"Producto creado vía escaneo: {prod.codigo_personal} - {prod.nombre} (unidad={prod.unidad_medida})",
        )
    if not prod:
        raise EntityNotFoundError("Producto con código " + codigo)
    prod = bloquear_producto(db, prod.id_producto)
    if prod.activo is False:
        raise BusinessValidationError(f"El producto '{prod.nombre}' está desactivado; reactívelo antes de mover stock")

    previous = cached(db, key, fingerprint)
    if previous is not None:
        return previous
    if not entrada and reg:
        from app.modules.taller.flujo import validar_consumo_orden
        validar_consumo_orden(
            db,
            reg,
            id_producto=prod.id_producto,
            cantidad_adicional=int(payload.cantidad),
        )
    if entrada and origen_norm == "DEVOLUCION_TALLER" and not reg:
        raise BusinessValidationError("Selecciona la orden de trabajo a la que pertenece la devolución")
    if entrada and reg:
        if origen_norm != "DEVOLUCION_TALLER":
            raise BusinessValidationError("Las entradas vinculadas a órdenes deben registrarse como devolución")
        if float(reg.monto_pagado or 0) > 0 or str(reg.estado_pago or "").upper() == "PAGADO":
            raise BusinessValidationError(
                "Esta orden ya fue cobrada; devolver repuestos requiere confirmar la política de reembolso o nota de crédito (VAL-05)"
            )
        consumido = consumo_neto(db, reg.id_registro, prod.id_producto)
        if payload.cantidad > consumido:
            raise BusinessValidationError(
                f"La devolución supera el consumo registrado para esta orden (máximo a devolver: {consumido} unidad(es))"
            )
    origen_final = origen_norm
    mov_extras = {}
    if entrada:
        from app.modules.inventario.service import validar_factura_proveedor_obligatoria

        num_raw = getattr(payload, "numero_factura_proveedor", None)
        comp_raw = getattr(payload, "comprobante_url", None)
        tiene_comprobante = bool(comp_raw and str(comp_raw).strip())
        if origen_final != "DEVOLUCION_TALLER" and (getattr(payload, "exigir_factura", False) or tiene_comprobante):
            num_factura_limpio, comp_url_limpio = validar_factura_proveedor_obligatoria(
                num_raw,
                comp_raw,
            )
        else:
            num_factura_limpio = (num_raw or "").strip() or None
            comp_url_limpio = (comp_raw or "").strip() or None

        prov_limpio = (payload.proveedor or "").strip()
        if payload.costo_unitario is not None:
            prod.costo = payload.costo_unitario
        if payload.precio_venta is not None:
            prod.pvp = payload.precio_venta
        if prov_limpio:
            prod.proveedor = prov_limpio
        db.flush()

        mov_extras = {
            "numero_factura_proveedor": num_factura_limpio,
            "comprobante_url": comp_url_limpio,
        }
        if origen_final != "DEVOLUCION_TALLER":
            mov_extras["proveedor"] = prov_limpio or prod.proveedor

    mov = mover(
        db,
        prod,
        payload.cantidad if entrada else -payload.cantidad,
        origen_final,
        payload.id_usuario,
        getattr(payload, "id_registro", None),
        motivo,
        **mov_extras,
    )

    if entrada and reg and origen_final == "DEVOLUCION_TALLER":
        from app.modules.taller.repuestos_orden import descontar_devolucion
        descontar_devolucion(db, reg, prod.id_producto, payload.cantidad, payload.id_usuario)

    gasto_registrado = None
    if entrada and getattr(payload, "registrar_gasto", False):
        if origen_final != "COMPRA_PROVEEDOR":
            raise BusinessValidationError("Solo las entradas con origen COMPRA_PROVEEDOR pueden registrar egreso automático")
        actor = db.info.get("actor")
        if actor and "ADMIN" not in actor.roles:
            raise BusinessValidationError("Solo el administrador puede registrar egresos financieros de compras")
        costo_u = float(payload.costo_unitario if payload.costo_unitario is not None else (prod.costo or 0.0))
        monto_compra = round(costo_u * int(payload.cantidad), 2)
        if monto_compra <= 0:
            raise BusinessValidationError("Indique un costo unitario positivo para registrar el egreso de compra")
        from app.modules.finanzas.models import PagoEmpleado
        from app.modules.finanzas.service import FinanzasService
        FinanzasService.asegurar_categorias(db)
        gasto = PagoEmpleado(
            id_empleado=0,
            fecha=date.today(),
            concepto=f"Compra inventario: {prod.nombre} (x{payload.cantidad})",
            categoria="Compra inventario",
            monto=monto_compra,
            notas=f"Factura proveedor: {payload.numero_factura_proveedor or 'S/N'} | {motivo}",
            beneficiario=payload.proveedor or prod.proveedor,
            comprobante_ref=payload.numero_factura_proveedor,
            id_movimiento_kardex=mov.id_movimiento,
            id_usuario_registro=payload.id_usuario,
            fecha_registro=datetime.now(),
        )
        db.add(gasto)
        db.flush()
        gasto_registrado = gasto.to_dict()

    registrar_auditoria(
        db,
        payload.id_usuario,
        f"KARDEX_{mov.tipo_movimiento}",
        "MovimientoKardex",
        mov.id_movimiento,
        f"{mov.tipo_movimiento} ({origen_final}) x{mov.cantidad} de {prod.codigo_personal}: {mov.stock_anterior}->{mov.stock_nuevo}. Motivo: {motivo}",
    )

    response = {
        "exito": True,
        "tipo": mov.tipo_movimiento,
        "mensaje": "Movimiento registrado",
        "producto": prod.to_dict(),
        "movimiento": mov.to_dict(),
        "stock_anterior": mov.stock_anterior,
        "stock_nuevo": mov.stock_nuevo,
        "alerta_stock_minimo": prod.alerta_stock_minimo,
        "sin_stock": prod.sin_stock,
        "mensaje_alerta": (
            "ALERTA DE STOCK: producto sin existencias disponibles"
            if prod.sin_stock
            else ("ALERTA DE STOCK: se alcanzó el mínimo" if prod.alerta_stock_minimo else None)
        ),
        "gasto_registrado": gasto_registrado,
    }
    if key:
        db.add(OperacionInventario(clave=key, huella=fingerprint, resultado=response))
    db.commit()
    return response


def registrar_ajuste(db, payload, actor_id: int):
    """Ajuste administrativo auditado con tipo_movimiento='AJUSTE' e idempotencia."""
    from app.modules.inventario.service import KardexService

    key, fingerprint = make_operation_key(
        db,
        "ajuste",
        getattr(payload, "id_operacion", None),
        payload.model_dump(exclude={"id_operacion"}),
    )
    previous = cached(db, key, fingerprint)
    if previous is not None:
        return previous

    prod = None
    if payload.id_producto is not None:
        prod = bloquear_producto(db, payload.id_producto)
    elif payload.codigo_barras:
        found = KardexService.buscar_por_codigo(db, payload.codigo_barras)
        if not found:
            raise EntityNotFoundError("Producto con código " + payload.codigo_barras)
        prod = bloquear_producto(db, found.id_producto)
    else:
        raise BusinessValidationError("Indique id_producto o codigo_barras para realizar el ajuste")

    if prod.activo is False:
        raise BusinessValidationError(f"El producto '{prod.nombre}' está desactivado; reactívelo antes de ajustar stock")

    if payload.cantidad_delta is not None:
        delta = int(payload.cantidad_delta)
    elif payload.nuevo_stock is not None:
        delta = int(payload.nuevo_stock) - int(prod.stock or 0)
    else:
        raise BusinessValidationError("Indique cantidad_delta o nuevo_stock")

    if delta == 0:
        raise BusinessValidationError("El ajuste debe modificar las existencias en al menos 1 unidad")
    if int(prod.stock or 0) + delta < int(prod.stock_reservado or 0):
        raise BusinessValidationError(
            f"No puedes dejar menos unidades en bodega que las apartadas para órdenes ({prod.stock_reservado})."
        )

    mov = mover(
        db,
        prod,
        delta,
        "AJUSTE_AUDITADO",
        actor_id,
        None,
        payload.motivo.strip(),
        tipo_movimiento_override="AJUSTE",
    )
    registrar_auditoria(
        db,
        actor_id,
        "KARDEX_AJUSTE",
        "MovimientoKardex",
        mov.id_movimiento,
        f"Ajuste auditado de {prod.codigo_personal} ({mov.stock_anterior}->{mov.stock_nuevo}, delta {delta:+d}). Motivo: {payload.motivo.strip()}",
    )
    response = {
        "exito": True,
        "tipo": "AJUSTE",
        "delta": delta,
        "mensaje": "Ajuste de inventario registrado",
        "producto": prod.to_dict(),
        "movimiento": mov.to_dict(),
        "stock_anterior": mov.stock_anterior,
        "stock_nuevo": mov.stock_nuevo,
        **construir_alerta_stock(prod),
    }
    if key:
        db.add(OperacionInventario(clave=key, huella=fingerprint, resultado=response))
    db.commit()
    return response


def retirar_reserva(db, reserva_id, usuario, id_operacion: str | None = None):
    op_key, huella = make_operation_key(
        db,
        "retiro_reserva",
        id_operacion,
        {"id_reserva": int(reserva_id)},
    )
    prev_res = cached(db, op_key, huella)
    if prev_res is not None:
        return prev_res

    reserva = scoped_query(db, ReservaRepuesto).filter_by(id_reserva=reserva_id).first()
    if not reserva:
        raise EntityNotFoundError("Reserva", reserva_id)
    reg = bloquear_orden(db, reserva.id_registro)
    reserva = (
        scoped_query(db, ReservaRepuesto)
        .filter_by(id_reserva=reserva_id)
        .with_for_update(of=ReservaRepuesto)
        .populate_existing()
        .first()
    )
    if reserva.estado == "RETIRADO":
        prod_actual = bloquear_producto(db, reserva.id_producto)
        res_idem = {
            "exito": True,
            "mensaje": "El consumo ya estaba registrado",
            "reserva": reserva.to_dict(),
            "producto": prod_actual.to_dict(),
            "movimiento_kardex": None,
        }
        if op_key and not db.get(OperacionInventario, op_key):
            db.add(OperacionInventario(clave=op_key, huella=huella, resultado=res_idem))
            db.commit()
        return res_idem
    if reserva.estado != "RESERVADO":
        raise BusinessValidationError("La reserva no está disponible para retirar")
    if reg.estado in (2, 3):
        raise BusinessValidationError("La orden ya está finalizada o entregada; no se pueden retirar reservas")

    prod = bloquear_producto(db, reserva.id_producto)
    if prod.activo is False:
        raise BusinessValidationError(f"El producto '{prod.nombre}' está desactivado; reactívelo antes de retirar")
    if prod.stock_reservado < reserva.cantidad:
        raise BusinessValidationError("La reserva necesita conciliación de inventario")

    # Regla única coherente entre devoluciones, reservas RETIRADO y consumo_neto:
    # 1. Calcular cuántas unidades retiradas por reservas previas siguen vigentes (netas de devoluciones).
    retirado_previo = int(
        db.query(func.coalesce(func.sum(ReservaRepuesto.cantidad), 0))
        .filter_by(id_registro=reserva.id_registro, id_producto=reserva.id_producto, estado="RETIRADO")
        .scalar()
        or 0
    )
    dev_previas = devoluciones_orden(db, reserva.id_registro, reserva.id_producto)
    retirado_vigente = max(0, retirado_previo - dev_previas)
    # 2. Consumo directo (no atribuible a reservas previas vigentes) disponible para conciliar sin doble descuento.
    consumo_actual = consumo_neto(db, reserva.id_registro, reserva.id_producto)
    directo_disponible = max(0, consumo_actual - retirado_vigente)
    a_descontar = max(0, int(reserva.cantidad) - directo_disponible)

    # 3. Validar etapas y aprobaciones del flujo integrado antes de consumir físicamente.
    from app.modules.taller.flujo import validar_consumo_orden
    validar_consumo_orden(
        db,
        reg,
        id_producto=reserva.id_producto,
        cantidad_adicional=a_descontar,
    )

    prod.stock_reservado -= int(reserva.cantidad)
    reserva.estado = "RETIRADO"
    reserva.fecha_retiro = datetime.now()
    reserva.id_usuario = usuario
    db.flush()

    mov = (
        mover(
            db,
            prod,
            -a_descontar,
            "RETIRO_INSTALACION_TALLER",
            usuario,
            reserva.id_registro,
            f"Retiro de reserva #{reserva.id_reserva} para instalación en orden #{reserva.id_registro}",
        )
        if a_descontar > 0
        else None
    )
    registrar_auditoria(
        db,
        usuario,
        "RESERVA_RETIRADA",
        "ReservaRepuesto",
        reserva.id_reserva,
        f"Reserva #{reserva.id_reserva} (x{reserva.cantidad}) retirada en orden #{reserva.id_registro}; salida física={a_descontar}",
    )
    resultado = {
        "exito": True,
        "mensaje": "Consumo registrado" if mov else "Consumo ya registrado; reserva conciliada sin otra salida",
        "reserva": reserva.to_dict(),
        "producto": prod.to_dict(),
        "movimiento_kardex": mov.to_dict() if mov else None,
    }
    if op_key:
        db.add(OperacionInventario(clave=op_key, huella=huella, resultado=resultado))
    db.commit()
    return resultado


def importar_consumos_anteriores(db):
    from app.modules.facturacion.models import DetalleFactura

    if db.get(OperacionInventario, "migracion:consumos-v1"):
        return
    for detail in db.query(DetalleFactura).filter(DetalleFactura.id_producto.is_not(None)).order_by(DetalleFactura.id_detalle).all():
        if db.get(OperacionInventario, f"detalle:{detail.id_detalle}"):
            continue
        prod = db.query(Producto).filter_by(id_producto=detail.id_producto).first()
        if not prod:
            continue
        reg = db.query(Registro).filter_by(id_factura=detail.id_factura).first()
        difference = detail.cantidad
        if reg:
            billed = (
                db.query(func.sum(DetalleFactura.cantidad))
                .filter(
                    DetalleFactura.id_factura == detail.id_factura,
                    DetalleFactura.id_producto == detail.id_producto,
                    DetalleFactura.id_detalle <= detail.id_detalle,
                )
                .scalar()
            )
            difference = max(0, int(billed) - consumo_neto(db, reg.id_registro, detail.id_producto))
        mov = None
        if difference:
            mov = MovimientoKardex(
                id_producto=prod.id_producto,
                tipo_movimiento="SALIDA",
                origen="LEGADO_CONCILIACION",
                cantidad=difference,
                stock_anterior=prod.stock,
                stock_nuevo=prod.stock,
                id_registro=reg.id_registro if reg else None,
                costo_unitario=prod.costo,
                precio_unitario=prod.pvp,
                motivo="Consumo de factura antigua importado sin modificar stock físico",
            )
            db.add(mov)
            db.flush()
        db.add(
            OperacionInventario(
                clave=f"detalle:{detail.id_detalle}",
                huella="detalle",
                resultado={"id_movimiento": mov.id_movimiento if mov else None, "id_factura": detail.id_factura},
            )
        )
    db.add(OperacionInventario(clave="migracion:consumos-v1", huella="v1", resultado={}))
    db.commit()
