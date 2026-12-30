from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_EVEN, ROUND_HALF_UP
from typing import List, Dict, Any, Optional
import csv
import io
from sqlalchemy.orm import Session
from sqlalchemy import func, or_, and_

from app.core.access_scope import scoped_query
from app.core.exceptions import EntityNotFoundError, BusinessValidationError, ConflictError
from app.modules.inventario.models import (
    Categoria,
    Producto,
    ContactoProveedor,
    MovimientoKardex,
    ReservaRepuesto,
)
from app.modules.sistema.auditoria import registrar_auditoria
from app.modules.usuarios.models import Usuario
from app.modules.taller.models import Registro, Presupuesto, ItemPresupuesto, DanoAdicional, Tipo
from app.shared.storage_service import storage_service
from app.shared.email_service import email_service


LEGACY_GENERIC_CODES = {"prov-001", "dist-001", ""}


def _money_round(value: float | Decimal) -> float:
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN))


def validar_factura_proveedor_obligatoria(
    numero_factura: Optional[str],
    comprobante_url: Optional[str],
) -> tuple[str, str]:
    num_limpio = (numero_factura or "").strip()
    comp_limpio = (comprobante_url or "").strip()
    if not num_limpio or len(num_limpio) < 2 or not comp_limpio:
        raise BusinessValidationError(
            "El número de factura del proveedor y la foto o PDF del comprobante son obligatorios para ingresar mercadería."
        )
    if len(num_limpio) > 100:
        raise BusinessValidationError("El número de factura del proveedor no puede superar 100 caracteres.")
    if not comp_limpio.startswith(("/api/archivos/", "/static/uploads/", "http://", "https://")):
        raise BusinessValidationError(
            "El comprobante de la factura debe ser una ruta de archivo o URL válida (/api/archivos/, /static/uploads/, http:// o https://)."
        )
    return num_limpio, comp_limpio


def _validar_codigos_unicos(
    db: Session,
    *,
    codigo_personal: Optional[str] = None,
    codigo_barras: Optional[str] = None,
    excluir_id: Optional[int] = None,
) -> None:
    """Impide duplicados y conflictos cruzados entre codigo_personal y codigo_barras."""
    if codigo_personal:
        cp_low = codigo_personal.strip().lower()
        q = db.query(Producto).filter(
            (func.lower(Producto.codigo_personal) == cp_low)
            | (func.lower(Producto.codigo_barras) == cp_low)
        )
        if excluir_id is not None:
            q = q.filter(Producto.id_producto != excluir_id)
        choque = q.first()
        if choque:
            raise ConflictError(
                f"El código interno '{codigo_personal}' ya está asociado al producto '{choque.nombre}' ({choque.codigo_personal})"
            )

    if codigo_barras:
        cb_low = codigo_barras.strip().lower()
        if cb_low in LEGACY_GENERIC_CODES:
            raise BusinessValidationError(
                f"El código '{codigo_barras}' es genérico de proveedor y no puede usarse como código de barras único"
            )
        q = db.query(Producto).filter(
            (func.lower(Producto.codigo_barras) == cb_low)
            | (func.lower(Producto.codigo_personal) == cb_low)
        )
        if excluir_id is not None:
            q = q.filter(Producto.id_producto != excluir_id)
        choque = q.first()
        if choque:
            raise ConflictError(
                f"El código de barras '{codigo_barras}' ya pertenece al producto '{choque.nombre}' ({choque.codigo_personal})"
            )


def _producto_tiene_referencias(db: Session, id_producto: int) -> bool:
    from app.modules.facturacion.models import DetalleFactura, ItemNotaDeVenta

    return bool(
        db.query(MovimientoKardex).filter_by(id_producto=id_producto).first()
        or db.query(ReservaRepuesto).filter_by(id_producto=id_producto).first()
        or db.query(DetalleFactura).filter_by(id_producto=id_producto).first()
        or db.query(ItemPresupuesto).filter_by(id_producto=id_producto).first()
        or db.query(ItemNotaDeVenta).filter_by(id_producto=id_producto).first()
        or db.query(DanoAdicional).filter_by(id_producto=id_producto).first()
        or db.query(Tipo).filter_by(id_producto=id_producto).first()
    )


class CategoriaService:
    @staticmethod
    def listar_todas(db: Session) -> List[Categoria]:
        return db.query(Categoria).order_by(Categoria.id_categoria.asc()).all()

    @staticmethod
    def obtener_por_id(db: Session, id_categoria: int) -> Categoria:
        cat = db.query(Categoria).filter(Categoria.id_categoria == id_categoria).first()
        if not cat:
            raise EntityNotFoundError("Categoría", id_categoria)
        return cat

    @staticmethod
    def crear(db: Session, payload: Any) -> Categoria:
        nombre = (payload.nombre or "").strip()
        if not nombre:
            raise BusinessValidationError("El nombre de la categoría es obligatorio")
        nueva = Categoria(nombre=nombre, descripcion=payload.descripcion)
        db.add(nueva)
        db.commit()
        db.refresh(nueva)
        return nueva

    @staticmethod
    def actualizar(db: Session, id_categoria: int, payload: Any) -> Categoria:
        cat = CategoriaService.obtener_por_id(db, id_categoria)
        nombre = (payload.nombre or "").strip()
        if not nombre:
            raise BusinessValidationError("El nombre de la categoría es obligatorio")
        cat.nombre = nombre
        cat.descripcion = payload.descripcion
        db.commit()
        db.refresh(cat)
        return cat

    @staticmethod
    def eliminar(db: Session, id_categoria: int) -> None:
        cat = CategoriaService.obtener_por_id(db, id_categoria)
        if db.query(Producto).filter_by(id_categoria=id_categoria).first():
            raise ConflictError("No se puede eliminar la categoría porque tiene productos asociados")
        db.delete(cat)
        db.commit()


class ProductoService:
    @staticmethod
    def listar_todos(db: Session, incluir_inactivos: bool = True) -> List[Producto]:
        items, _ = ProductoService.listar_filtrados(db, incluir_inactivos=incluir_inactivos)
        return items

    @staticmethod
    def listar_filtrados(
        db: Session,
        *,
        incluir_inactivos: bool = True,
        q: Optional[str] = None,
        id_categoria: Optional[int] = None,
        marca: Optional[str] = None,
        solo_disponibles: bool = False,
        sin_stock: bool = False,
        offset: int = 0,
        limit: Optional[int] = None,
    ) -> tuple[List[Producto], int]:
        query = db.query(Producto)
        if not incluir_inactivos:
            query = query.filter(Producto.activo.is_not(False))
        if id_categoria is not None:
            query = query.filter(Producto.id_categoria == id_categoria)
        if marca and marca.strip():
            query = query.filter(func.lower(func.coalesce(Producto.marca, "")).contains(marca.strip().lower()))
        if solo_disponibles:
            query = query.filter(Producto.activo.is_not(False), (Producto.stock - Producto.stock_reservado) > 0)
        if sin_stock:
            query = query.filter(or_(Producto.stock <= 0, (Producto.stock - Producto.stock_reservado) <= 0))
        if q and q.strip():
            tokens = [t.strip().lower() for t in q.strip().split() if t.strip()]
            for tok in tokens:
                query = query.filter(
                    or_(
                        func.lower(func.coalesce(Producto.nombre, "")).contains(tok),
                        func.lower(func.coalesce(Producto.codigo_personal, "")).contains(tok),
                        func.lower(func.coalesce(Producto.codigo_barras, "")).contains(tok),
                        func.lower(func.coalesce(Producto.codigo_proveedor, "")).contains(tok),
                        func.lower(func.coalesce(Producto.codigo_distribuidor, "")).contains(tok),
                        func.lower(func.coalesce(Producto.marca, "")).contains(tok),
                        func.lower(func.coalesce(Producto.descripcion, "")).contains(tok),
                    )
                )
        total = query.count()
        query = query.order_by(Producto.id_producto.asc())
        if offset > 0:
            query = query.offset(offset)
        if limit is not None:
            query = query.limit(limit)
        return query.all(), total

    @staticmethod
    def obtener_por_id(db: Session, id_producto: int) -> Producto:
        prod = db.query(Producto).filter(Producto.id_producto == id_producto).first()
        if not prod:
            raise EntityNotFoundError("Producto", id_producto)
        return prod

    @staticmethod
    def crear(db: Session, payload: Any) -> Producto:
        codigo_pers = (payload.codigo_personal or "").strip()
        nombre = (payload.nombre or "").strip()
        if not codigo_pers:
            raise BusinessValidationError("El código personal del producto es obligatorio")
        if not nombre:
            raise BusinessValidationError("El nombre del producto es obligatorio")
        if not db.query(Categoria).filter_by(id_categoria=payload.id_categoria).first():
            raise EntityNotFoundError("Categoría", payload.id_categoria)

        raw_barcode = getattr(payload, "codigo_barras", None)
        barcode_limpio = raw_barcode.strip() if isinstance(raw_barcode, str) and raw_barcode.strip() else None

        _validar_codigos_unicos(db, codigo_personal=codigo_pers, codigo_barras=barcode_limpio)

        unidad = (getattr(payload, "unidad_medida", None) or "UNIDAD").strip().upper()
        nuevo = Producto(
            codigo_barras=barcode_limpio,
            codigo_proveedor=(getattr(payload, "codigo_proveedor", None) or "").strip(),
            codigo_distribuidor=(getattr(payload, "codigo_distribuidor", None) or "").strip(),
            codigo_personal=codigo_pers,
            nombre=nombre,
            marca=(getattr(payload, "marca", "Genérico") or "Genérico").strip(),
            proveedor=(getattr(payload, "proveedor", None) or "").strip() or None,
            descripcion=(payload.descripcion or "").strip(),
            unidad_medida=unidad,
            activo=bool(getattr(payload, "activo", True)),
            costo=_money_round(float(payload.costo or 0.0)),
            pvp=_money_round(float(payload.pvp or 0.0)),
            stock=0,
            stock_minimo=int(payload.stock_minimo if payload.stock_minimo is not None else 2),
            duracion_estimada_km=getattr(payload, "duracion_estimada_km", None),
            ubicacion_bodega=(getattr(payload, "ubicacion_bodega", None) or "").strip() or None,
            fecha_registro=date.today(),
            fecha_modificacion=datetime.now(),
            id_categoria=payload.id_categoria,
            ruta_imagenproductos=payload.ruta_imagenproductos,
        )
        db.add(nuevo)
        db.flush()
        actor = db.info.get("actor")
        actor_id = actor.id_usuario if actor else None
        if payload.stock:
            from app.modules.inventario.movimientos import mover
            num_factura_raw = getattr(payload, "numero_factura_proveedor", None)
            comp_url_raw = getattr(payload, "comprobante_url", None)
            exigir_factura = bool(getattr(payload, "exigir_factura", False))
            tiene_datos_factura = bool(
                (num_factura_raw and str(num_factura_raw).strip())
                or (comp_url_raw and str(comp_url_raw).strip())
            )
            if exigir_factura or tiene_datos_factura:
                num_val, comp_val = validar_factura_proveedor_obligatoria(num_factura_raw, comp_url_raw)
                mover(
                    db,
                    nuevo,
                    int(payload.stock),
                    "COMPRA_PROVEEDOR",
                    actor_id,
                    motivo=f"Ingreso inicial con factura {num_val}",
                    numero_factura_proveedor=num_val,
                    comprobante_url=comp_val,
                    proveedor=nuevo.proveedor,
                )
            else:
                mover(db, nuevo, int(payload.stock), "SALDO_INICIAL", actor_id, motivo="Existencias iniciales del producto")
        registrar_auditoria(
            db,
            actor_id,
            "PRODUCTO_CREADO",
            "Producto",
            nuevo.id_producto,
            f"Producto creado: {nuevo.codigo_personal} - {nuevo.nombre} (stock inicial={nuevo.stock}, unidad={nuevo.unidad_medida})",
        )
        db.commit()
        db.refresh(nuevo)
        return nuevo

    @staticmethod
    def actualizar(db: Session, id_producto: int, payload: Any) -> Producto:
        from app.modules.inventario.movimientos import bloquear_producto

        prod = bloquear_producto(db, id_producto)

        # HU-27: impedir modificación arbitraria de existencias desde la ficha
        if payload.stock is not None and int(payload.stock) != int(prod.stock or 0):
            raise BusinessValidationError(
                "No se permite modificar el stock directamente desde la ficha del producto; "
                "registre una entrada, salida o ajuste auditado en Kardex"
            )

        nuevo_cod_pers = None
        if payload.codigo_personal is not None:
            cand = payload.codigo_personal.strip()
            if not cand:
                raise BusinessValidationError("El código personal del producto no puede quedar vacío")
            if cand != prod.codigo_personal:
                nuevo_cod_pers = cand

        nuevo_barcode = None
        barcode_enviado = "codigo_barras" in getattr(payload, "model_fields_set", set())
        if barcode_enviado:
            raw_cb = payload.codigo_barras
            nuevo_barcode = raw_cb.strip() if isinstance(raw_cb, str) and raw_cb.strip() else None

        _validar_codigos_unicos(
            db,
            codigo_personal=nuevo_cod_pers,
            codigo_barras=nuevo_barcode if barcode_enviado else None,
            excluir_id=id_producto,
        )

        if nuevo_cod_pers is not None:
            prod.codigo_personal = nuevo_cod_pers
        if barcode_enviado:
            prod.codigo_barras = nuevo_barcode
        if payload.codigo_proveedor is not None:
            prod.codigo_proveedor = payload.codigo_proveedor.strip()
        if payload.codigo_distribuidor is not None:
            prod.codigo_distribuidor = payload.codigo_distribuidor.strip()
        if payload.nombre is not None:
            if not payload.nombre.strip():
                raise BusinessValidationError("El nombre del producto no puede quedar vacío")
            prod.nombre = payload.nombre.strip()
        if payload.descripcion is not None:
            prod.descripcion = payload.descripcion.strip()
        if payload.unidad_medida is not None:
            prod.unidad_medida = payload.unidad_medida.strip().upper()
        if payload.activo is not None:
            if payload.activo is False and int(prod.stock_reservado or 0) > 0:
                raise ConflictError("No se puede desactivar un producto con unidades reservadas activas")
            prod.activo = bool(payload.activo)
        if payload.costo is not None:
            prod.costo = _money_round(float(payload.costo))
        if payload.pvp is not None:
            prod.pvp = _money_round(float(payload.pvp))
        if payload.id_categoria is not None:
            if not db.query(Categoria).filter_by(id_categoria=payload.id_categoria).first():
                raise EntityNotFoundError("Categoría", payload.id_categoria)
            prod.id_categoria = payload.id_categoria
        if payload.marca is not None:
            prod.marca = payload.marca.strip()
        if payload.proveedor is not None:
            prod.proveedor = payload.proveedor.strip() or None
        if payload.stock_minimo is not None:
            prod.stock_minimo = int(payload.stock_minimo)
        if payload.duracion_estimada_km is not None:
            prod.duracion_estimada_km = int(payload.duracion_estimada_km)
        if payload.ubicacion_bodega is not None:
            prod.ubicacion_bodega = payload.ubicacion_bodega.strip() or None

        if payload.ruta_imagenproductos is not None:
            if (
                prod.ruta_imagenproductos
                and prod.ruta_imagenproductos != payload.ruta_imagenproductos
                and "supabase.co" in prod.ruta_imagenproductos
            ):
                storage_service.delete_file(prod.ruta_imagenproductos)
            prod.ruta_imagenproductos = payload.ruta_imagenproductos

        prod.fecha_modificacion = datetime.now()
        actor = db.info.get("actor")
        registrar_auditoria(
            db,
            actor.id_usuario if actor else None,
            "PRODUCTO_ACTUALIZADO",
            "Producto",
            prod.id_producto,
            f"Ficha actualizada para {prod.codigo_personal} ({prod.nombre})",
        )
        db.commit()
        db.refresh(prod)
        return prod

    @staticmethod
    def cambiar_estado(db: Session, id_producto: int, activo: bool, actor_id: Optional[int]) -> Producto:
        from app.modules.inventario.movimientos import bloquear_producto

        prod = bloquear_producto(db, id_producto)
        if not activo and int(prod.stock_reservado or 0) > 0:
            raise ConflictError("No se puede desactivar un producto con reservas activas; libérelas primero")
        prod.activo = bool(activo)
        prod.fecha_modificacion = datetime.now()
        registrar_auditoria(
            db,
            actor_id,
            "PRODUCTO_REACTIVADO" if activo else "PRODUCTO_DESACTIVADO",
            "Producto",
            prod.id_producto,
            f"Producto {prod.codigo_personal} {'reactivado' if activo else 'desactivado'}",
        )
        db.commit()
        db.refresh(prod)
        return prod

    @staticmethod
    def eliminar(db: Session, id_producto: int) -> None:
        from app.modules.inventario.movimientos import bloquear_producto

        prod = bloquear_producto(db, id_producto)
        # Validar referencias ANTES de tocar archivos o eliminar
        if _producto_tiene_referencias(db, id_producto):
            raise ConflictError(
                "El producto tiene historial o referencias operativas; desactívelo en lugar de eliminarlo"
            )
        url_imagen = prod.ruta_imagenproductos
        actor = db.info.get("actor")
        registrar_auditoria(
            db,
            actor.id_usuario if actor else None,
            "PRODUCTO_ELIMINADO",
            "Producto",
            prod.id_producto,
            f"Producto sin historial eliminado: {prod.codigo_personal} ({prod.nombre})",
        )
        db.delete(prod)
        db.commit()
        if url_imagen and "supabase.co" in url_imagen:
            storage_service.delete_file(url_imagen)

    @staticmethod
    def eliminar_varios(db: Session, ids: List[int]) -> None:
        from app.modules.inventario.movimientos import bloquear_productos_ordenados

        if not ids:
            return
        ids_unicos = sorted({int(i) for i in ids})
        prods_map = bloquear_productos_ordenados(db, ids_unicos)
        for id_prod in ids_unicos:
            if _producto_tiene_referencias(db, id_prod):
                raise ConflictError("No se pueden eliminar productos con historial o referencias operativas")
        actor = db.info.get("actor")
        actor_id = actor.id_usuario if actor else None
        urls_a_borrar = []
        for id_prod in ids_unicos:
            prod = prods_map[id_prod]
            if prod.ruta_imagenproductos and "supabase.co" in prod.ruta_imagenproductos:
                urls_a_borrar.append(prod.ruta_imagenproductos)
            registrar_auditoria(
                db,
                actor_id,
                "PRODUCTO_ELIMINADO",
                "Producto",
                prod.id_producto,
                f"Producto sin historial eliminado: {prod.codigo_personal} ({prod.nombre})",
            )
            db.delete(prod)
        db.commit()
        for url in urls_a_borrar:
            storage_service.delete_file(url)

    @staticmethod
    def venta_directa(db: Session, payload: Any) -> Dict[str, Any]:
        """Venta de mostrador atómica (1 o varios productos), con bloqueo ordenado e idempotencia."""
        from app.modules.facturacion.models import Factura, DetalleFactura
        from app.modules.inventario.movimientos import (
            bloquear_productos_ordenados,
            mover,
            OperacionInventario,
            make_operation_key,
            cached,
        )

        # 1. Normalizar lista de ítems (soporta items[] multi-ítem y retrocompatibilidad id_producto raíz)
        raw_items = list(payload.items or [])
        if not raw_items:
            if payload.id_producto is None:
                raise BusinessValidationError("Debe indicar al menos un producto para registrar la venta")
            raw_items = [
                type("SingleItem", (), {
                    "id_producto": payload.id_producto,
                    "cantidad": int(payload.cantidad or 1),
                    "precio_unitario": payload.precio_unitario,
                })()
            ]

        # Agrupar productos repetidos conservando validación coherente de precio
        agrupados: Dict[int, Dict[str, Any]] = {}
        for it in raw_items:
            pid = int(it.id_producto)
            cant = int(it.cantidad)
            if cant <= 0:
                raise BusinessValidationError("La cantidad debe ser mayor a cero")
            pu = it.precio_unitario
            if pu is not None and float(pu) < 0:
                raise BusinessValidationError("El precio unitario no puede ser negativo")
            if pid in agrupados:
                prev_pu = agrupados[pid]["precio_unitario"]
                if prev_pu is not None and pu is not None and _money_round(prev_pu) != _money_round(pu):
                    raise BusinessValidationError(
                        f"El producto #{pid} aparece repetido con precios unitarios distintos"
                    )
                agrupados[pid]["cantidad"] += cant
                if prev_pu is None and pu is not None:
                    agrupados[pid]["precio_unitario"] = float(pu)
            else:
                agrupados[pid] = {"cantidad": cant, "precio_unitario": float(pu) if pu is not None else None}

        # Resolver datos de cliente (objeto cliente{} o campos planos)
        if payload.id_usuario is not None:
            if not db.query(Usuario).filter(Usuario.id_usuario == payload.id_usuario).first():
                raise EntityNotFoundError("Usuario", payload.id_usuario)

        cli = payload.cliente
        cli_nombre = (cli.nombre if cli and cli.nombre else payload.cliente_nombre) or "Consumidor Final"
        cli_cedula = cli.cedula if cli and cli.cedula is not None else payload.cliente_cedula
        cli_tel = cli.telefono if cli and cli.telefono is not None else payload.cliente_telefono
        cli_correo = cli.correo if cli and cli.correo is not None else payload.cliente_correo
        cli_dir = cli.direccion if cli and cli.direccion is not None else payload.cliente_direccion
        cli_tipo_raw = (cli.tipo if cli and cli.tipo else payload.cliente_tipo)
        if cli_tipo_raw:
            cli_tipo = cli_tipo_raw.strip().upper()
        else:
            cli_tipo = "SISTEMA" if payload.id_usuario else "EXTERNO"

        metodo_pago_raw = getattr(payload, "metodo_pago", None)
        metodo_pago = metodo_pago_raw.strip().upper() if isinstance(metodo_pago_raw, str) and metodo_pago_raw.strip() else None
        if metodo_pago is not None and metodo_pago not in ("EFECTIVO", "TRANSFERENCIA", "TARJETA", "OTRO"):
            raise BusinessValidationError("El método de pago debe ser EFECTIVO, TRANSFERENCIA, TARJETA u OTRO")
        ref_pago_raw = getattr(payload, "referencia_pago", None)
        referencia_pago = ref_pago_raw.strip() if isinstance(ref_pago_raw, str) and ref_pago_raw.strip() else None

        # 2. Idempotencia mediante id_operacion
        fingerprint_data = {
            "items": sorted(
                [(pid, d["cantidad"], d["precio_unitario"]) for pid, d in agrupados.items()],
                key=lambda x: x[0],
            ),
            "id_usuario": payload.id_usuario,
            "cliente_nombre": cli_nombre.strip(),
            "cliente_cedula": (cli_cedula or "").strip(),
            "metodo_pago": metodo_pago,
            "referencia_pago": referencia_pago,
        }
        op_key, huella = make_operation_key(db, "venta_directa", getattr(payload, "id_operacion", None), fingerprint_data)
        prev_res = cached(db, op_key, huella)
        if prev_res is not None:
            return prev_res

        # 3. Respetar orden global de locks anti-deadlock: Caja -> Producto
        if metodo_pago == "EFECTIVO":
            from app.modules.finanzas.service import CajaService
            CajaService.bloquear_operacion(db)

        # Bloquear todos los productos en orden ascendente de id_producto (anti-deadlock)
        productos_map = bloquear_productos_ordenados(db, agrupados.keys())
        # Re-verificar cache tras adquirir locks
        prev_res = cached(db, op_key, huella)
        if prev_res is not None:
            return prev_res

        # 4. Validar estado activo y existencias disponibles de TODOS los ítems antes de escribir
        lineas_preparadas = []
        total_dec = Decimal("0.00")
        for pid in sorted(agrupados.keys()):
            prod = productos_map[pid]
            cant = agrupados[pid]["cantidad"]
            if prod.activo is False:
                raise BusinessValidationError(f"El producto '{prod.nombre}' está desactivado y no puede venderse")
            if prod.stock_disponible < cant:
                raise BusinessValidationError(
                    f"Stock disponible insuficiente para '{prod.nombre}'. "
                    f"Disponible: {prod.stock_disponible} (físico: {prod.stock}, reservado: {prod.stock_reservado}), solicitado: {cant}"
                )
            # Precio unitario calculado en servidor (si se envía explícito, se valida no negativo; por defecto PVP del catálogo)
            pu_raw = agrupados[pid]["precio_unitario"]
            precio_u = Decimal(str(prod.pvp if pu_raw is None else pu_raw)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if precio_u < 0:
                raise BusinessValidationError("El precio unitario no puede ser negativo")
            subtotal_dec = (precio_u * Decimal(cant)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            total_dec += subtotal_dec
            lineas_preparadas.append({
                "prod": prod,
                "cantidad": cant,
                "precio_unitario": float(precio_u),
                "subtotal": float(subtotal_dec),
            })

        total_venta = float(total_dec)
        actor = db.info.get("actor")
        actor_id = actor.id_usuario if actor else None

        # 5. Crear 1 Factura + N DetalleFactura + N MovimientoKardex dentro de la misma transacción
        nueva_factura = Factura(
            fecha_emision=datetime.now(),
            id_usuario=payload.id_usuario,
            costo_total=total_venta,
            cliente_nombre=cli_nombre.strip(),
            cliente_cedula=(cli_cedula or "").strip() or None,
            cliente_telefono=(cli_tel or "").strip() or None,
            cliente_correo=(cli_correo or "").strip() or None,
            cliente_direccion=(cli_dir or "").strip() or None,
            cliente_tipo=cli_tipo,
            origen_venta="INVENTARIO",
            metodo_pago=metodo_pago,
            referencia_pago=referencia_pago,
        )
        db.add(nueva_factura)
        db.flush()

        items_resp = []
        productos_resp = []
        for ln in lineas_preparadas:
            prod = ln["prod"]
            detalle = DetalleFactura(
                id_factura=nueva_factura.id_factura,
                id_producto=prod.id_producto,
                descripcion=prod.nombre,
                cantidad=ln["cantidad"],
                precio_unitario=ln["precio_unitario"],
                subtotal=ln["subtotal"],
            )
            db.add(detalle)
            db.flush()
            mov = mover(
                db,
                prod,
                -ln["cantidad"],
                "VENTA_MOSTRADOR",
                actor_id,
                motivo=f"Venta mostrador factura #{nueva_factura.id_factura}",
            )
            db.add(
                OperacionInventario(
                    clave=f"detalle:{detalle.id_detalle}",
                    huella="detalle",
                    resultado={"id_movimiento": mov.id_movimiento, "id_factura": nueva_factura.id_factura},
                )
            )
            items_resp.append({
                "id_detalle": detalle.id_detalle,
                "id_producto": prod.id_producto,
                "nombre": prod.nombre,
                "codigo_personal": prod.codigo_personal,
                "cantidad": ln["cantidad"],
                "precio_unitario": ln["precio_unitario"],
                "subtotal": ln["subtotal"],
                "id_movimiento": mov.id_movimiento,
            })
            productos_resp.append(prod.to_dict())

        # Reflejar en caja cuando la venta directa se cobra en efectivo y hay sesión de caja abierta
        if metodo_pago == "EFECTIVO" and total_venta > 0:
            from app.modules.finanzas.service import CajaService
            CajaService.registrar_venta_mostrador_efectivo_si_abierta(
                db,
                id_factura=nueva_factura.id_factura,
                monto=total_venta,
                actor_id=actor_id or 0,
            )

        registrar_auditoria(
            db,
            actor_id,
            "VENTA_DIRECTA_INVENTARIO",
            "Factura",
            nueva_factura.id_factura,
            f"Venta directa #{nueva_factura.id_factura} ({len(items_resp)} ítem(s)) por ${total_venta:.2f} "
            f"[{metodo_pago or 'SIN_CLASIFICAR'}] a {nueva_factura.cliente_nombre}",
        )

        alertas_stock_minimo = [
            {
                "id_producto": prod.id_producto,
                "nombre": prod.nombre,
                "codigo_personal": prod.codigo_personal,
                "stock_actual": int(prod.stock or 0),
                "stock_disponible": prod.stock_disponible,
                "stock_minimo": int(prod.stock_minimo if prod.stock_minimo is not None else 2),
                "sin_stock": prod.sin_stock,
            }
            for ln in lineas_preparadas
            for prod in [ln["prod"]]
            if prod.alerta_stock_minimo
        ]

        resultado = {
            "exito": True,
            "id_factura": nueva_factura.id_factura,
            "idFactura": nueva_factura.id_factura,
            "total": total_venta,
            "metodo_pago": metodo_pago,
            "referencia_pago": referencia_pago,
            "items": items_resp,
            "productos": productos_resp,
            "producto": productos_resp[0],
            "alertas_stock_minimo": alertas_stock_minimo,
        }
        if op_key:
            db.add(OperacionInventario(clave=op_key, huella=huella, resultado=resultado))

        db.commit()
        return resultado

    @staticmethod
    def enviar_comprobante_venta(payload: Any, db: Optional[Session] = None) -> Dict[str, Any]:
        correo = (payload.correo or "").strip()
        if not correo or "@" not in correo or "." not in correo.split("@")[-1]:
            raise BusinessValidationError("Indique un correo electrónico válido para enviar el comprobante")

        cli = payload.cliente or {}
        nombre_cli = (payload.nombre_cliente or cli.get("nombre") or "Consumidor Final").strip()
        cedula = payload.cedula or cli.get("cedula")
        telefono = payload.telefono or cli.get("telefono")
        direccion = payload.direccion or cli.get("direccion")

        items_dict = [
            {
                "nombre": i.nombre,
                "cantidad": i.cantidad,
                "precio_unitario": i.precio_unitario,
                "subtotal": _money_round(i.cantidad * i.precio_unitario),
            }
            for i in (payload.items or [])
        ]
        total_calc = _money_round(sum(x["subtotal"] for x in items_dict)) if items_dict else _money_round(payload.total)

        # Si existe id_factura y sesión BD, corroborar que la venta está guardada y tomar sus datos reales
        if db is not None and payload.id_factura:
            from app.modules.facturacion.models import Factura, DetalleFactura
            fac = db.query(Factura).filter(Factura.id_factura == payload.id_factura).first()
            if fac:
                dets = db.query(DetalleFactura).filter(DetalleFactura.id_factura == fac.id_factura).all()
                if dets:
                    items_dict = [
                        {
                            "nombre": d.descripcion or f"Producto #{d.id_producto}",
                            "cantidad": int(d.cantidad or 1),
                            "precio_unitario": float(d.precio_unitario or 0),
                            "subtotal": float(d.subtotal or 0),
                        }
                        for d in dets
                    ]
                total_calc = _money_round(fac.costo_total or total_calc)
                nombre_cli = fac.cliente_nombre or nombre_cli
                cedula = fac.cliente_cedula or cedula
                telefono = fac.cliente_telefono or telefono
                direccion = fac.cliente_direccion or direccion

        enviado = False
        try:
            enviado = bool(
                email_service.enviar_comprobante_venta_directa(
                    destinatario=correo,
                    nombre_cliente=nombre_cli,
                    cedula=cedula,
                    telefono=telefono,
                    direccion=direccion,
                    id_factura=payload.id_factura,
                    items=items_dict,
                    total=total_calc,
                )
            )
        except Exception:
            enviado = False

        from app.core.transactions import current_transaction
        encolado = enviado and current_transaction() is not None
        return {
            "venta_guardada": True,
            "comprobante_generado": True,
            "sent": enviado and not encolado,
            "queued": encolado,
            "puede_reenviar": not enviado,
            "estado_correo": "ENCOLADO" if encolado else ("ENVIADO" if enviado else "FALLIDO"),
            "id_factura": payload.id_factura,
            "correo": correo,
            "total": total_calc,
            "mensaje": (
                "Comprobante programado para envío al correo del cliente" if encolado else
                "Comprobante enviado al correo del cliente"
                if enviado
                else "La venta quedó guardada, pero no se pudo enviar el correo. Puedes reintentar el envío sin repetir la venta."
            ),
        }


class ContactoProveedorService:
    @staticmethod
    def listar_todos(db: Session) -> List[ContactoProveedor]:
        return db.query(ContactoProveedor).order_by(ContactoProveedor.codigo.asc()).all()

    @staticmethod
    def guardar_o_actualizar(db: Session, codigo: str, payload: Any) -> ContactoProveedor:
        cod_limpio = codigo.strip()
        c = db.query(ContactoProveedor).filter(ContactoProveedor.codigo == cod_limpio).first()
        if not c:
            c = ContactoProveedor(codigo=cod_limpio)
            db.add(c)
        c.nombre = payload.nombre
        c.telefono = payload.telefono
        c.email = payload.email
        c.producto = payload.producto
        db.commit()
        db.refresh(c)
        return c

    @staticmethod
    def eliminar(db: Session, codigo: str) -> None:
        cod_limpio = codigo.strip()
        c = db.query(ContactoProveedor).filter(ContactoProveedor.codigo == cod_limpio).first()
        if c:
            db.delete(c)
            db.commit()


class KardexService:
    """Control de Kardex, escaneo, filtros avanzados, paginación y exportación."""

    @staticmethod
    def buscar_por_codigo(db: Session, codigo: str) -> Optional[Producto]:
        c = (codigo or "").strip().lower()
        if not c:
            return None
        matches = (
            db.query(Producto)
            .filter((func.lower(Producto.codigo_barras) == c) | (func.lower(Producto.codigo_personal) == c))
            .all()
        )
        if not matches and c not in LEGACY_GENERIC_CODES:
            matches = (
                db.query(Producto)
                .filter((func.lower(Producto.codigo_proveedor) == c) | (func.lower(Producto.codigo_distribuidor) == c))
                .all()
            )
        if len(matches) > 1:
            raise ConflictError("Código ambiguo: hay más de un producto; corrija los códigos antes de mover stock")
        return matches[0] if matches else None

    @staticmethod
    def escanear(db: Session, codigo: str) -> Dict[str, Any]:
        limpio = (codigo or "").strip()
        if not limpio:
            raise BusinessValidationError("Ingresa o escanea un código de barras")
        if limpio.lower() in LEGACY_GENERIC_CODES:
            return {
                "encontrado": False,
                "codigo_escaneado": limpio,
                "codigo_generico_bloqueado": True,
                "mensaje": f"El código '{limpio}' es un código genérico de proveedor y no identifica un producto único.",
            }
        prod = KardexService.buscar_por_codigo(db, limpio)
        if not prod:
            return {
                "encontrado": False,
                "codigo_escaneado": limpio,
                "mensaje": f"No se encontró ningún producto con el código '{limpio}'.",
            }
        prod_dict = prod.to_dict()
        desactivado = prod.activo is False
        return {
            "encontrado": True,
            "desactivado": desactivado,
            "codigo_escaneado": limpio,
            "mensaje": (
                f"El producto '{prod.nombre}' está desactivado y no puede venderse ni moverse hasta reactivarlo."
                if desactivado
                else f"Producto identificado: {prod.nombre}"
            ),
            "resumen_existencias": {
                "en_bodega": int(prod.stock or 0),
                "apartado_ordenes": int(prod.stock_reservado or 0),
                "disponible": int(prod.stock_disponible),
            },
            "producto": prod_dict,
        }

    @staticmethod
    def registrar_entrada(db: Session, payload: Any) -> Dict[str, Any]:
        from app.modules.inventario.movimientos import registrar_escaneo
        return registrar_escaneo(db, payload, True)

    @staticmethod
    def registrar_salida(db: Session, payload: Any) -> Dict[str, Any]:
        from app.modules.inventario.movimientos import registrar_escaneo
        return registrar_escaneo(db, payload, False)

    @staticmethod
    def registrar_ajuste(db: Session, payload: Any, actor_id: int) -> Dict[str, Any]:
        from app.modules.inventario.movimientos import registrar_ajuste
        return registrar_ajuste(db, payload, actor_id)

    @staticmethod
    def _build_kardex_query(
        db: Session,
        id_producto: Optional[int] = None,
        tipo_movimiento: Optional[str] = None,
        id_registro: Optional[int] = None,
        id_usuario: Optional[int] = None,
        origen: Optional[str] = None,
        codigo: Optional[str] = None,
        fecha_inicio: Optional[str] = None,
        fecha_fin: Optional[str] = None,
        solo_con_factura: bool = False,
    ):
        fi = ff = None
        if fecha_inicio:
            try:
                fi = date.fromisoformat(fecha_inicio[:10])
            except ValueError:
                raise BusinessValidationError("La fecha_inicio debe tener formato AAAA-MM-DD")
        if fecha_fin:
            try:
                ff = date.fromisoformat(fecha_fin[:10])
            except ValueError:
                raise BusinessValidationError("La fecha_fin debe tener formato AAAA-MM-DD")
        if fi and ff and fi > ff:
            raise BusinessValidationError("La fecha de inicio no puede ser mayor que la fecha final")

        query = scoped_query(db, MovimientoKardex)
        if id_producto is not None:
            query = query.filter(MovimientoKardex.id_producto == id_producto)
        if tipo_movimiento:
            query = query.filter(func.upper(MovimientoKardex.tipo_movimiento) == tipo_movimiento.strip().upper())
        if id_registro is not None:
            query = query.filter(MovimientoKardex.id_registro == id_registro)
        if id_usuario is not None:
            query = query.filter(MovimientoKardex.id_usuario == id_usuario)
        if origen:
            query = query.filter(func.upper(MovimientoKardex.origen) == origen.strip().upper())
        if solo_con_factura:
            query = query.filter(
                func.upper(MovimientoKardex.tipo_movimiento) == "ENTRADA",
                or_(
                    and_(
                        MovimientoKardex.numero_factura_proveedor.is_not(None),
                        func.trim(MovimientoKardex.numero_factura_proveedor) != "",
                    ),
                    and_(
                        MovimientoKardex.comprobante_url.is_not(None),
                        func.trim(MovimientoKardex.comprobante_url) != "",
                    ),
                ),
            )
        if codigo and codigo.strip():
            tokens = [t.strip().lower() for t in codigo.strip().split() if t.strip()]
            query = query.outerjoin(Producto, MovimientoKardex.id_producto == Producto.id_producto)
            for tok in tokens:
                tok_compact = tok.replace("-", "").replace(" ", "")
                conds = [
                    func.lower(func.coalesce(Producto.nombre, "")).contains(tok),
                    func.lower(func.coalesce(Producto.codigo_personal, "")).contains(tok),
                    func.lower(func.coalesce(Producto.codigo_barras, "")).contains(tok),
                    func.lower(func.coalesce(Producto.codigo_distribuidor, "")).contains(tok),
                    func.lower(func.coalesce(MovimientoKardex.codigo_escaneado, "")).contains(tok),
                    func.lower(func.coalesce(MovimientoKardex.motivo, "")).contains(tok),
                    func.lower(func.coalesce(MovimientoKardex.numero_factura_proveedor, "")).contains(tok),
                    func.lower(func.coalesce(MovimientoKardex.proveedor, "")).contains(tok),
                ]
                if tok_compact:
                    conds.extend([
                        func.replace(func.lower(func.coalesce(Producto.codigo_personal, "")), "-", "").contains(tok_compact),
                        func.replace(func.lower(func.coalesce(Producto.codigo_barras, "")), "-", "").contains(tok_compact),
                        func.replace(func.lower(func.coalesce(MovimientoKardex.codigo_escaneado, "")), "-", "").contains(tok_compact),
                        func.replace(func.lower(func.coalesce(MovimientoKardex.numero_factura_proveedor, "")), "-", "").contains(tok_compact),
                    ])
                query = query.filter(or_(*conds))
        if fi:
            query = query.filter(MovimientoKardex.fecha >= datetime.combine(fi, datetime.min.time()))
        if ff:
            query = query.filter(MovimientoKardex.fecha <= datetime.combine(ff, datetime.max.time()))
        return query

    @staticmethod
    def listar_movimientos(
        db: Session,
        id_producto: Optional[int] = None,
        tipo_movimiento: Optional[str] = None,
        id_registro: Optional[int] = None,
        id_usuario: Optional[int] = None,
        origen: Optional[str] = None,
        codigo: Optional[str] = None,
        fecha_inicio: Optional[str] = None,
        fecha_fin: Optional[str] = None,
        solo_con_factura: bool = False,
        offset: int = 0,
        limit: int = 50,
    ) -> tuple[List[Dict[str, Any]], int]:
        query = KardexService._build_kardex_query(
            db,
            id_producto=id_producto,
            tipo_movimiento=tipo_movimiento,
            id_registro=id_registro,
            id_usuario=id_usuario,
            origen=origen,
            codigo=codigo,
            fecha_inicio=fecha_inicio,
            fecha_fin=fecha_fin,
            solo_con_factura=solo_con_factura,
        )
        total = query.count()
        movs = (
            query.order_by(MovimientoKardex.fecha.desc(), MovimientoKardex.id_movimiento.desc())
            .offset(max(0, offset))
            .limit(limit)
            .all()
        )
        return [m.to_dict() for m in movs], total

    @staticmethod
    def exportar_movimientos_csv(db: Session, solo_con_factura: bool = False, **filtros) -> tuple[str, bool]:
        from app.core.validaciones_ec import sanitizar_celda_csv

        MAX_EXPORT_ROWS = 50000
        BATCH_SIZE = 1000

        query = KardexService._build_kardex_query(
            db,
            solo_con_factura=solo_con_factura,
            **filtros,
        )
        total = query.count()
        truncado = total > MAX_EXPORT_ROWS
        limite_total = min(total, MAX_EXPORT_ROWS)

        actor = db.info.get("actor")
        ocultar_costos = bool(
            actor and "ADMIN" not in actor.roles and "inventario_entradas" not in actor.permisos
        )

        buf = io.StringIO()
        writer = csv.writer(buf)
        headers = [
            "ID", "Fecha", "Tipo", "Origen", "Producto", "SKU", "Codigo_Barras",
            "Cantidad", "Stock_Anterior", "Stock_Nuevo", "Precio_Unitario",
        ]
        if not ocultar_costos:
            headers.extend(["Costo_Unitario", "Proveedor"])
        headers.extend(["Orden", "Usuario", "Factura_Proveedor", "Motivo"])
        writer.writerow(headers)

        ordered_query = query.order_by(MovimientoKardex.fecha.desc(), MovimientoKardex.id_movimiento.desc())
        offset = 0
        while offset < limite_total:
            batch_limit = min(BATCH_SIZE, limite_total - offset)
            movs = ordered_query.offset(offset).limit(batch_limit).all()
            if not movs:
                break
            for mov in movs:
                m = mov.to_dict()
                row = [
                    m["id_movimiento"],
                    sanitizar_celda_csv(m["fecha"]),
                    sanitizar_celda_csv(m["tipo_movimiento"]),
                    sanitizar_celda_csv(m["origen"]),
                    sanitizar_celda_csv(m["producto_nombre"] or ""),
                    sanitizar_celda_csv(m["codigo_personal"] or ""),
                    sanitizar_celda_csv(m["codigo_escaneado"] or ""),
                    m["cantidad"],
                    m["stock_anterior"],
                    m["stock_nuevo"],
                    m.get("precio_unitario", 0.0),
                ]
                if not ocultar_costos:
                    row.extend([
                        m.get("costo_unitario", 0.0),
                        sanitizar_celda_csv(m.get("proveedor") or ""),
                    ])
                row.extend([
                    m["id_registro"] or "",
                    sanitizar_celda_csv(m["nombre_usuario"] or ""),
                    sanitizar_celda_csv(m["numero_factura_proveedor"] or ""),
                    sanitizar_celda_csv(m["motivo"] or ""),
                ])
                writer.writerow(row)
            offset += len(movs)
        return buf.getvalue(), truncado

    @staticmethod
    def listar_alertas_stock(db: Session) -> List[Dict[str, Any]]:
        prods = (
            db.query(Producto)
            .filter(
                Producto.activo.is_not(False),
                or_(
                    Producto.stock <= Producto.stock_minimo,
                    (Producto.stock - Producto.stock_reservado) <= Producto.stock_minimo,
                ),
            )
            .order_by((Producto.stock - Producto.stock_reservado).asc(), Producto.stock.asc())
            .all()
        )
        return [p.to_dict() for p in prods]


class ReservaRepuestoService:
    """Gestión de Reservas de Repuestos y Asignación de Mecánicos."""

    @staticmethod
    def reservar_item(db: Session, payload: Any) -> Dict[str, Any]:
        from app.modules.inventario.movimientos import (
            bloquear_orden,
            bloquear_producto,
            make_operation_key,
            cached,
            construir_alerta_stock,
            consumo_neto,
            OperacionInventario,
        )

        op_key, huella = make_operation_key(
            db,
            "reserva_item",
            getattr(payload, "id_operacion", None),
            payload.model_dump(exclude={"id_operacion", "id_usuario"}),
        )
        prev = cached(db, op_key, huella)
        if prev is not None:
            return prev

        reg = bloquear_orden(db, payload.id_registro)
        from app.modules.taller.flujo import validar_reserva_orden, obtener_cupo_repuestos_aprobados
        validar_reserva_orden(db, reg)
        prod = bloquear_producto(db, payload.id_producto)
        if prod.activo is False:
            raise BusinessValidationError(f"El producto '{prod.nombre}' está desactivado")

        prev = cached(db, op_key, huella)
        if prev is not None:
            return prev

        cant = int(payload.cantidad or 1)
        if cant <= 0:
            raise BusinessValidationError("La cantidad a reservar debe ser mayor a cero.")

        if reg.flujo_integrado:
            budget = (
                scoped_query(db, Presupuesto)
                .filter_by(id_registro=reg.id_registro)
                .order_by(Presupuesto.id_presupuesto.desc())
                .first()
            )
            if budget and budget.estado in ("APROBADO_TOTAL", "APROBADO_PARCIAL", "RECHAZADO"):
                aprobados = obtener_cupo_repuestos_aprobados(db, reg.id_registro)
                autorizado = aprobados.get(payload.id_producto, 0)
                if autorizado <= 0:
                    raise BusinessValidationError(
                        "Este repuesto no está aprobado en el presupuesto ni en un daño adicional autorizado de la orden"
                    )
                reservado_activo = int(
                    db.query(func.coalesce(func.sum(ReservaRepuesto.cantidad), 0))
                    .filter(
                        ReservaRepuesto.id_registro == reg.id_registro,
                        ReservaRepuesto.id_producto == payload.id_producto,
                        ReservaRepuesto.estado == "RESERVADO",
                    )
                    .scalar()
                    or 0
                )
                ya_cubierto = reservado_activo + consumo_neto(db, reg.id_registro, payload.id_producto)
                if ya_cubierto + cant > autorizado:
                    restante = max(0, autorizado - ya_cubierto)
                    raise BusinessValidationError(
                        f"La reserva supera la cantidad aprobada para este repuesto en la orden "
                        f"(aprobado: {autorizado}, reservado/consumido: {ya_cubierto}, disponible por reservar: {restante})"
                    )

        if prod.stock_disponible < cant:
            raise BusinessValidationError(
                f"Stock insuficiente para '{prod.nombre}'. Disponible: {prod.stock_disponible}, solicitado: {cant}."
            )

        prod.stock_reservado += cant
        reserva = ReservaRepuesto(
            id_registro=payload.id_registro,
            id_producto=payload.id_producto,
            cantidad=cant,
            id_presupuesto=payload.id_presupuesto,
            id_item_presupuesto=payload.id_item_presupuesto,
            id_usuario=payload.id_usuario,
            estado="RESERVADO",
            fecha_reserva=datetime.now(),
        )
        db.add(reserva)
        db.flush()
        registrar_auditoria(
            db,
            payload.id_usuario,
            "RESERVA_CREADA",
            "ReservaRepuesto",
            reserva.id_reserva,
            f"Reserva #{reserva.id_reserva} (x{cant} prod #{prod.id_producto}) creada para orden #{reg.id_registro}",
        )
        result = {**reserva.to_dict(), **construir_alerta_stock(prod)}
        if op_key:
            db.add(OperacionInventario(clave=op_key, huella=huella, resultado=result))
        db.commit()
        db.refresh(reserva)
        db.refresh(prod)
        return {**reserva.to_dict(), **construir_alerta_stock(prod)}

    @staticmethod
    def reservar_presupuesto_aprobado(db: Session, id_presupuesto: int, id_usuario: Optional[int] = None) -> Dict[str, Any]:
        from app.modules.inventario.movimientos import bloquear_orden, bloquear_productos_ordenados, construir_alerta_stock

        presupuesto = scoped_query(db, Presupuesto).filter(Presupuesto.id_presupuesto == id_presupuesto).first()
        if not presupuesto:
            raise EntityNotFoundError("Presupuesto", id_presupuesto)

        reg = bloquear_orden(db, presupuesto.id_registro)
        from app.modules.taller.flujo import validar_reserva_orden
        validar_reserva_orden(db, reg)
        if presupuesto.estado not in ("APROBADO_TOTAL", "APROBADO_PARCIAL"):
            raise BusinessValidationError(
                f"No se pueden reservar repuestos de un presupuesto en estado '{presupuesto.estado}'. Debe estar aprobado por el cliente."
            )

        repuestos_aprobados = [
            it for it in (presupuesto.items or [])
            if str(it.tipo_item).upper() == "REPUESTO" and str(it.estado_aprobacion).upper() == "APROBADO" and it.id_producto
        ]
        if not repuestos_aprobados:
            return {
                "exito": True,
                "mensaje": "El presupuesto no contiene repuestos aprobados pendientes de reservar.",
                "reservas_creadas": [],
                "alerta_stock_minimo": False,
                "sin_stock": False,
                "mensaje_alerta": None,
            }

        # Calcular cantidades faltantes por producto (evita duplicar reservas si se editó el presupuesto)
        from app.modules.inventario.movimientos import consumo_neto

        aprobado_por_prod: Dict[int, int] = {}
        item_ref_por_prod: Dict[int, int] = {}
        for item in repuestos_aprobados:
            cant = int(item.cantidad or 1)
            if cant <= 0 or float(item.cantidad) != cant:
                raise BusinessValidationError("Los repuestos de inventario requieren unidades enteras positivas")
            aprobado_por_prod[item.id_producto] = aprobado_por_prod.get(item.id_producto, 0) + cant
            item_ref_por_prod.setdefault(item.id_producto, item.id_item)

        reservado_activo_por_prod: Dict[int, int] = {}
        for res_act in (
            scoped_query(db, ReservaRepuesto)
            .filter(
                ReservaRepuesto.id_registro == presupuesto.id_registro,
                ReservaRepuesto.estado == "RESERVADO",
            )
            .all()
        ):
            reservado_activo_por_prod[res_act.id_producto] = (
                reservado_activo_por_prod.get(res_act.id_producto, 0) + int(res_act.cantidad or 0)
            )

        requerido_por_prod: Dict[int, int] = {}
        for pid, cant_aprobada in aprobado_por_prod.items():
            ya_cubierto = reservado_activo_por_prod.get(pid, 0) + consumo_neto(db, presupuesto.id_registro, pid)
            faltante = max(0, cant_aprobada - ya_cubierto)
            if faltante > 0:
                requerido_por_prod[pid] = faltante

        if not requerido_por_prod:
            return {
                "exito": True,
                "mensaje": "Todos los repuestos aprobados ya se encuentran reservados o retirados.",
                "reservas_creadas": [],
                "alerta_stock_minimo": False,
                "sin_stock": False,
                "mensaje_alerta": None,
            }

        # Bloquear productos en orden ascendente de id_producto (anti-deadlock) y validar suma total por producto
        productos_map = bloquear_productos_ordenados(db, list(requerido_por_prod.keys()))

        for pid in sorted(requerido_por_prod.keys()):
            prod = productos_map[pid]
            if prod.activo is False:
                raise BusinessValidationError(f"El producto '{prod.nombre}' está desactivado")
            req_total = requerido_por_prod[pid]
            if prod.stock_disponible < req_total:
                raise BusinessValidationError(
                    f"Stock insuficiente para reservar '{prod.nombre}'. Disponible: {prod.stock_disponible}, Requerido: {req_total}. Por favor registre la compra con factura del proveedor (Proceso 6.1)."
                )

        reservas_creadas = []
        for pid in sorted(requerido_por_prod.keys()):
            prod = productos_map[pid]
            cant = requerido_por_prod[pid]
            prod.stock_reservado += cant
            nueva_reserva = ReservaRepuesto(
                id_registro=presupuesto.id_registro,
                id_presupuesto=presupuesto.id_presupuesto,
                id_item_presupuesto=item_ref_por_prod.get(pid),
                id_producto=prod.id_producto,
                cantidad=cant,
                estado="RESERVADO",
                fecha_reserva=datetime.now(),
                id_usuario=id_usuario,
            )
            db.add(nueva_reserva)
            reservas_creadas.append(nueva_reserva)

        db.flush()
        for r in reservas_creadas:
            registrar_auditoria(
                db,
                id_usuario,
                "RESERVA_CREADA",
                "ReservaRepuesto",
                r.id_reserva,
                f"Reserva #{r.id_reserva} (x{r.cantidad} prod #{r.id_producto}) creada desde presupuesto #{presupuesto.id_presupuesto} para orden #{presupuesto.id_registro}",
            )
        db.commit()
        for r in reservas_creadas:
            db.refresh(r)

        prods_afectados = [productos_map[pid] for pid in sorted(requerido_por_prod.keys())]
        alerta_stock = any(p.alerta_stock_minimo for p in prods_afectados)
        sin_stock_flag = any(p.sin_stock for p in prods_afectados)
        mensaje_alerta = (
            "ALERTA DE STOCK: producto(s) sin existencias disponibles tras la reserva"
            if sin_stock_flag
            else ("ALERTA DE STOCK: se alcanzó el mínimo en uno o más repuestos reservados" if alerta_stock else None)
        )
        alertas_detalle = [
            {
                "id_producto": p.id_producto,
                "nombre": p.nombre,
                "stock_actual": int(p.stock or 0),
                "stock_disponible": p.stock_disponible,
                "stock_minimo": int(p.stock_minimo if p.stock_minimo is not None else 2),
                **construir_alerta_stock(p),
            }
            for p in prods_afectados
            if p.alerta_stock_minimo
        ]

        return {
            "exito": True,
            "mensaje": f"Se reservaron exitosamente {len(reservas_creadas)} repuestos en bodega para la orden #{presupuesto.id_registro}.",
            "reservas_creadas": [r.to_dict() for r in reservas_creadas],
            "alerta_stock_minimo": alerta_stock,
            "sin_stock": sin_stock_flag,
            "mensaje_alerta": mensaje_alerta,
            "alertas_stock_minimo": alertas_detalle,
        }

    @staticmethod
    def asignar_mecanico(
        db: Session,
        id_registro: int,
        id_mecanico: int,
        observaciones: Optional[str] = None,
        fecha_entrega_estimada: Optional[str] = None,
        rol_orden: str = "PRINCIPAL",
    ) -> Dict[str, Any]:
        """Asigna un mecánico activo delegando en la lógica unificada de OrdenMecanicoService."""
        from app.modules.taller.extensiones import OrdenMecanicoService

        reg = scoped_query(db, Registro).filter(Registro.id_registro == id_registro).first()
        if not reg:
            raise EntityNotFoundError("Registro de taller", id_registro)
        if reg.estado == 3:
            raise BusinessValidationError("No se puede reasignar mecánicos a una orden entregada")

        if fecha_entrega_estimada:
            try:
                dt = datetime.fromisoformat(fecha_entrega_estimada.replace("Z", "+00:00")).replace(tzinfo=None)
                if reg.fecha and dt.date() < reg.fecha:
                    raise BusinessValidationError("La fecha estimada de entrega no puede ser anterior al ingreso")
                reg.fecha_entrega_estimada = dt
            except BusinessValidationError:
                raise
            except Exception:
                raise BusinessValidationError("La fecha estimada de entrega tiene un formato inválido")

        if observaciones:
            reg.observaciones = f"{reg.observaciones} | Asignación: {observaciones}" if reg.observaciones else f"Asignación: {observaciones}"

        actor = db.info.get("actor")
        actor_id = actor.id_usuario if actor else None
        rol_norm = (rol_orden or "PRINCIPAL").strip().upper()
        if rol_norm not in ("PRINCIPAL", "APOYO"):
            rol_norm = "PRINCIPAL"

        asignacion, mecanico = OrdenMecanicoService.aplicar_asignacion_en_sesion(
            db,
            reg,
            id_mecanico=id_mecanico,
            rol_orden=rol_norm,
            actor_id=actor_id,
            permitir_idempotente=True,
            solo_rol_mecanico=True,
        )

        # No avanzar automáticamente estado 0 -> 1 sin recepción completa (corrige P0-07)
        db.commit()
        db.refresh(reg)

        return {
            "exito": True,
            "mensaje": f"Mecánico '{mecanico.nombre_completo}' asignado a la orden #{id_registro}.",
            "id_registro": reg.id_registro,
            "id_encargado": reg.id_encargado,
            "nombre_mecanico": mecanico.nombre_completo,
            "rol_orden": asignacion.rol_orden,
            "estado_orden": reg.estado,
            "registro": reg.to_raw_dict(),
        }

    @staticmethod
    def liberar_reserva(
        db: Session,
        id_reserva: int,
        motivo: Optional[str] = None,
        id_usuario: Optional[int] = None,
    ) -> Dict[str, Any]:
        from app.modules.inventario.movimientos import bloquear_orden, bloquear_producto

        reserva = scoped_query(db, ReservaRepuesto).filter(ReservaRepuesto.id_reserva == id_reserva).first()
        if not reserva:
            raise EntityNotFoundError("Reserva de repuesto", id_reserva)

        reg_lib = bloquear_orden(db, reserva.id_registro)
        if reg_lib and reg_lib.estado == 3:
            raise BusinessValidationError("No se puede liberar una reserva de una orden ya entregada")
        reserva = (
            scoped_query(db, ReservaRepuesto)
            .filter(ReservaRepuesto.id_reserva == id_reserva)
            .with_for_update(of=ReservaRepuesto)
            .populate_existing()
            .first()
        )
        if reserva.estado != "RESERVADO":
            raise BusinessValidationError(
                f"Solo se pueden liberar reservas en estado 'RESERVADO'. Estado actual: '{reserva.estado}'."
            )

        prod = bloquear_producto(db, reserva.id_producto)
        prod.stock_reservado = max(0, int(prod.stock_reservado or 0) - int(reserva.cantidad or 0))
        reserva.estado = "LIBERADO"
        reserva.fecha_liberacion = datetime.now()
        reserva.motivo_liberacion = (motivo or "").strip() or "Liberación solicitada por cancelación o ajuste"
        if id_usuario:
            reserva.id_usuario = id_usuario

        registrar_auditoria(
            db,
            id_usuario,
            "RESERVA_LIBERADA",
            "ReservaRepuesto",
            reserva.id_reserva,
            f"Reserva #{id_reserva} (x{reserva.cantidad} prod #{reserva.id_producto}) liberada. Motivo: {reserva.motivo_liberacion}",
        )
        db.commit()
        db.refresh(reserva)
        db.refresh(prod)

        return {
            "exito": True,
            "mensaje": f"Reserva #{id_reserva} liberada. Unidades devueltas a disponibilidad.",
            "reserva": reserva.to_dict(),
            "stock_disponible": prod.stock_disponible,
        }

    @staticmethod
    def retirar_repuesto_reservado(
        db: Session,
        id_reserva: int,
        id_usuario: Optional[int] = None,
        id_operacion: Optional[str] = None,
    ) -> Dict[str, Any]:
        from app.modules.inventario.movimientos import retirar_reserva
        return retirar_reserva(db, id_reserva, id_usuario, id_operacion=id_operacion)

    @staticmethod
    def listar_reservas_por_registro(db: Session, id_registro: int) -> List[Dict[str, Any]]:
        reservas = (
            scoped_query(db, ReservaRepuesto)
            .filter(ReservaRepuesto.id_registro == id_registro)
            .order_by(ReservaRepuesto.fecha_reserva.desc())
            .all()
        )
        return [r.to_dict() for r in reservas]

    @staticmethod
    def listar_todas(db: Session, estado: Optional[str] = None) -> List[Dict[str, Any]]:
        query = scoped_query(db, ReservaRepuesto)
        if estado:
            query = query.filter(func.upper(ReservaRepuesto.estado) == estado.strip().upper())
        reservas = query.order_by(ReservaRepuesto.fecha_reserva.desc()).all()
        return [r.to_dict() for r in reservas]
