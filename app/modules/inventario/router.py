from typing import List, Optional
from fastapi import APIRouter, Depends, UploadFile, File, Form, Response, Query, status
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy.orm import Session

from app.core.authorization import CurrentUser, require_roles
from app.core.database import get_db
from app.core.exceptions import EntityNotFoundError
from app.modules.inventario.schemas import (
    CategoriaCreate,
    ProductoCreate,
    ProductoUpdate,
    ProductoEstadoUpdate,
    VentaDirectaRequest,
    ComprobanteVentaRequest,
    ContactoProveedorRequest,
    EscaneoEntradaRequest,
    EscaneoSalidaRequest,
    AjusteInventarioRequest,
    ReservaRepuestoCreate,
    ReservaPresupuestoRequest,
    AsignarMecanicoRequest,
    LiberarReservaRequest,
)
from app.modules.inventario.service import (
    CategoriaService,
    ProductoService,
    ContactoProveedorService,
    KardexService,
    ReservaRepuestoService,
)
from app.shared.storage_service import storage_service

categorias_router = APIRouter(prefix="/api/categorias", tags=["Categorías"])
productos_router = APIRouter(prefix="/api/productos", tags=["Productos"])
proveedores_router = APIRouter(prefix="/api/proveedores-contactos", tags=["Contactos de Proveedores"])
kardex_router = APIRouter(prefix="/api/kardex", tags=["Kardex y Escaneo Móvil"])
reservas_router = APIRouter(prefix="/api/reservas", tags=["Reservas de Repuestos y Mecánicos - Proceso 6"])


# ==========================================
# CATEGORÍAS (/api/categorias)
# ==========================================

@categorias_router.post("", status_code=status.HTTP_201_CREATED)
@categorias_router.post("/", status_code=status.HTTP_201_CREATED, include_in_schema=False)
def crear_categoria(payload: CategoriaCreate, db: Session = Depends(get_db)):
    cat = CategoriaService.crear(db, payload)
    return cat.to_dict()


@categorias_router.get("")
@categorias_router.get("/", include_in_schema=False)
def listar_categorias(db: Session = Depends(get_db)):
    cats = CategoriaService.listar_todas(db)
    return [c.to_dict() for c in cats]


@categorias_router.get("/{id_categoria}")
def obtener_categoria(id_categoria: int, db: Session = Depends(get_db)):
    try:
        cat = CategoriaService.obtener_por_id(db, id_categoria)
        return cat.to_dict()
    except EntityNotFoundError:
        return Response(status_code=status.HTTP_404_NOT_FOUND)


@categorias_router.put("/{id_categoria}")
def actualizar_categoria(id_categoria: int, payload: CategoriaCreate, db: Session = Depends(get_db)):
    cat = CategoriaService.actualizar(db, id_categoria, payload)
    return cat.to_dict()


@categorias_router.delete("/{id_categoria}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_categoria(id_categoria: int, db: Session = Depends(get_db)):
    CategoriaService.eliminar(db, id_categoria)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ==========================================
# PRODUCTOS (/api/productos)
# ==========================================

@productos_router.get("")
@productos_router.get("/", include_in_schema=False)
def listar_productos(
    response: Response,
    incluir_inactivos: bool = Query(default=True),
    q: Optional[str] = Query(default=None),
    id_categoria: Optional[int] = Query(default=None, ge=1),
    marca: Optional[str] = Query(default=None),
    solo_disponibles: bool = Query(default=False),
    sin_stock: bool = Query(default=False),
    offset: int = Query(default=0, ge=0),
    limit: Optional[int] = Query(default=None, ge=1, le=1000),
    db: Session = Depends(get_db),
):
    prods, total = ProductoService.listar_filtrados(
        db,
        incluir_inactivos=incluir_inactivos,
        q=q,
        id_categoria=id_categoria,
        marca=marca,
        solo_disponibles=solo_disponibles,
        sin_stock=sin_stock,
        offset=offset,
        limit=limit,
    )
    response.headers["X-Total-Count"] = str(total)
    return [p.to_dict() for p in prods]


@productos_router.get("/{id_producto}")
def obtener_producto(id_producto: int, db: Session = Depends(get_db)):
    prod = ProductoService.obtener_por_id(db, id_producto)
    return prod.to_dict()


@productos_router.post("", status_code=status.HTTP_201_CREATED)
@productos_router.post("/", status_code=status.HTTP_201_CREATED, include_in_schema=False)
def crear_producto(payload: ProductoCreate, db: Session = Depends(get_db)):
    nuevo = ProductoService.crear(db, payload)
    return nuevo.to_dict()


@productos_router.put("/{id_producto}")
def actualizar_producto(id_producto: int, payload: ProductoUpdate, db: Session = Depends(get_db)):
    prod = ProductoService.actualizar(db, id_producto, payload)
    return prod.to_dict()


@productos_router.patch("/{id_producto}/estado")
def cambiar_estado_producto(
    id_producto: int,
    payload: ProductoEstadoUpdate,
    db: Session = Depends(get_db),
):
    """HU-27: Desactiva o reactiva un producto sin borrar su historial."""
    actor = db.info.get("actor")
    prod = ProductoService.cambiar_estado(db, id_producto, payload.activo, actor.id_usuario if actor else None)
    return prod.to_dict()


@productos_router.delete("/{id_producto}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_producto(id_producto: int, db: Session = Depends(get_db)):
    ProductoService.eliminar(db, id_producto)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@productos_router.post("/eliminar", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_varios_productos(ids: List[int], db: Session = Depends(get_db)):
    ProductoService.eliminar_varios(db, ids)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@productos_router.post("/upload")
def subir_imagen_producto(
    archivo: Optional[UploadFile] = File(default=None),
    file: Optional[UploadFile] = File(default=None),
    codigoPersonal: str = Form("prod"),
):
    up = archivo or file
    if not up or not up.filename:
        return JSONResponse(status_code=400, content={"error": "El archivo está vacío"})
    url = storage_service.upload_file(up, "productos", f"prod_{codigoPersonal}")
    return {"url": url}


@productos_router.post("/venta-directa")
def registrar_venta_directa(payload: VentaDirectaRequest, db: Session = Depends(get_db)):
    return ProductoService.venta_directa(db, payload)


@productos_router.post("/venta-comprobante")
def enviar_comprobante_venta(payload: ComprobanteVentaRequest, db: Session = Depends(get_db)):
    return ProductoService.enviar_comprobante_venta(payload, db=db)


# ==========================================
# CONTACTOS DE PROVEEDORES (/api/proveedores-contactos)
# ==========================================

@proveedores_router.get("")
@proveedores_router.get("/", include_in_schema=False)
def listar_contactos_proveedores(db: Session = Depends(get_db)):
    contactos = ContactoProveedorService.listar_todos(db)
    return [c.to_dict() for c in contactos]


@proveedores_router.put("/{codigo}")
def guardar_contacto_proveedor(
    codigo: str, payload: ContactoProveedorRequest, db: Session = Depends(get_db)
):
    c = ContactoProveedorService.guardar_o_actualizar(db, codigo, payload)
    return c.to_dict()


@proveedores_router.delete("/{codigo}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_contacto_proveedor(codigo: str, db: Session = Depends(get_db)):
    ContactoProveedorService.eliminar(db, codigo)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ==========================================
# KARDEX Y ESCANEO MÓVIL (/api/kardex)
# ==========================================

@kardex_router.get("/escanear/{codigo}")
def escanear_codigo_repuesto(codigo: str, db: Session = Depends(get_db)):
    return KardexService.escanear(db, codigo)


@kardex_router.post("/entrada", status_code=status.HTTP_201_CREATED)
def registrar_entrada_kardex(payload: EscaneoEntradaRequest, db: Session = Depends(get_db)):
    payload.id_usuario = db.info["actor"].id_usuario
    return KardexService.registrar_entrada(db, payload)


@kardex_router.post("/salida")
def registrar_salida_kardex(payload: EscaneoSalidaRequest, db: Session = Depends(get_db)):
    payload.id_usuario = db.info["actor"].id_usuario
    return KardexService.registrar_salida(db, payload)


@kardex_router.post("/ajuste", status_code=status.HTTP_201_CREATED)
def registrar_ajuste_kardex(
    payload: AjusteInventarioRequest,
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(require_roles("ADMIN")),
):
    """Ajuste administrativo explícito, autorizado y auditado de inventario (HU-27 / HU-30)."""
    return KardexService.registrar_ajuste(db, payload, actor.id_usuario)


@kardex_router.get("/movimientos")
def listar_movimientos_kardex(
    response: Response,
    id_producto: Optional[int] = Query(default=None),
    tipo_movimiento: Optional[str] = Query(default=None, description="ENTRADA | SALIDA | AJUSTE"),
    id_registro: Optional[int] = Query(default=None, description="Filtrar por orden de taller"),
    id_usuario: Optional[int] = Query(default=None, description="Filtrar por usuario responsable"),
    origen: Optional[str] = Query(default=None, description="Filtrar por origen"),
    codigo: Optional[str] = Query(default=None, description="Filtrar por código de barras o SKU"),
    fecha_inicio: Optional[str] = Query(default=None, description="AAAA-MM-DD"),
    fecha_fin: Optional[str] = Query(default=None, description="AAAA-MM-DD"),
    solo_con_factura: bool = Query(default=False, description="Filtrar solo ingresos con factura de proveedor"),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=1000),
    db: Session = Depends(get_db),
):
    items, total = KardexService.listar_movimientos(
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
        offset=offset,
        limit=limit,
    )
    response.headers["X-Total-Count"] = str(total)
    return items


@kardex_router.get("/movimientos/paginado")
def listar_movimientos_kardex_paginado(
    id_producto: Optional[int] = Query(default=None),
    tipo_movimiento: Optional[str] = Query(default=None),
    id_registro: Optional[int] = Query(default=None),
    id_usuario: Optional[int] = Query(default=None),
    origen: Optional[str] = Query(default=None),
    codigo: Optional[str] = Query(default=None),
    fecha_inicio: Optional[str] = Query(default=None),
    fecha_fin: Optional[str] = Query(default=None),
    solo_con_factura: bool = Query(default=False),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=1000),
    db: Session = Depends(get_db),
):
    items, total = KardexService.listar_movimientos(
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
        offset=offset,
        limit=limit,
    )
    return {"total": total, "offset": offset, "limit": limit, "items": items}


@kardex_router.get("/exportar")
def exportar_kardex_csv(
    id_producto: Optional[int] = Query(default=None),
    tipo_movimiento: Optional[str] = Query(default=None),
    id_registro: Optional[int] = Query(default=None),
    id_usuario: Optional[int] = Query(default=None),
    origen: Optional[str] = Query(default=None),
    codigo: Optional[str] = Query(default=None),
    fecha_inicio: Optional[str] = Query(default=None),
    fecha_fin: Optional[str] = Query(default=None),
    solo_con_factura: bool = Query(default=False),
    db: Session = Depends(get_db),
):
    contenido, truncado = KardexService.exportar_movimientos_csv(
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
    return PlainTextResponse(
        content=contenido,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="kardex_openmotors.csv"',
            "X-Export-Truncated": "true" if truncado else "false",
        },
    )


@kardex_router.get("/alertas-stock")
def listar_alertas_stock_minimo(db: Session = Depends(get_db)):
    return KardexService.listar_alertas_stock(db)


@kardex_router.post("/subir-factura-proveedor")
def subir_factura_proveedor_movil(
    archivo: Optional[UploadFile] = File(default=None),
    file: Optional[UploadFile] = File(default=None),
):
    up = archivo or file
    if not up or not up.filename:
        return JSONResponse(status_code=400, content={"error": "Archivo no proporcionado"})
    url = storage_service.upload_file(up, "compras_proveedores", "factura_prov", allow_pdf=True)
    return {"url": url, "nombre_archivo": up.filename}


# ==========================================
# RESERVAS DE REPUESTOS Y ASIGNACIÓN DE MECÁNICO
# ==========================================

@reservas_router.post("", status_code=status.HTTP_201_CREATED)
@reservas_router.post("/", status_code=status.HTTP_201_CREATED, include_in_schema=False)
def reservar_repuesto_individual(payload: ReservaRepuestoCreate, db: Session = Depends(get_db)):
    payload.id_usuario = db.info["actor"].id_usuario
    return ReservaRepuestoService.reservar_item(db, payload)


@reservas_router.post("/presupuesto/{id_presupuesto}", status_code=status.HTTP_201_CREATED)
def reservar_repuestos_de_presupuesto(
    id_presupuesto: int,
    id_usuario: Optional[int] = Query(default=None),
    db: Session = Depends(get_db),
):
    id_usuario = db.info["actor"].id_usuario
    return ReservaRepuestoService.reservar_presupuesto_aprobado(db, id_presupuesto, id_usuario)


@reservas_router.post("/asignar-mecanico/{id_registro}")
def asignar_mecanico_a_orden(
    id_registro: int,
    payload: AsignarMecanicoRequest,
    db: Session = Depends(get_db),
):
    return ReservaRepuestoService.asignar_mecanico(
        db,
        id_registro=id_registro,
        id_mecanico=payload.id_mecanico,
        observaciones=payload.observaciones,
        fecha_entrega_estimada=payload.fecha_entrega_estimada,
        rol_orden=payload.rol_orden,
    )


@reservas_router.get("/registro/{id_registro}")
def listar_reservas_por_orden(id_registro: int, db: Session = Depends(get_db)):
    return ReservaRepuestoService.listar_reservas_por_registro(db, id_registro)


@reservas_router.get("")
@reservas_router.get("/", include_in_schema=False)
def listar_todas_las_reservas(
    estado: Optional[str] = Query(default=None, description="RESERVADO | RETIRADO | LIBERADO"),
    db: Session = Depends(get_db),
):
    return ReservaRepuestoService.listar_todas(db, estado=estado)


@reservas_router.post("/{id_reserva}/liberar")
def liberar_reserva_repuesto(
    id_reserva: int,
    payload: Optional[LiberarReservaRequest] = None,
    db: Session = Depends(get_db),
):
    motivo = payload.motivo if payload else None
    id_usuario = db.info["actor"].id_usuario
    return ReservaRepuestoService.liberar_reserva(db, id_reserva, motivo=motivo, id_usuario=id_usuario)


@reservas_router.post("/{id_reserva}/retirar")
def retirar_repuesto_para_instalacion(
    id_reserva: int,
    id_usuario: Optional[int] = Query(default=None),
    id_operacion: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
):
    id_usuario = db.info["actor"].id_usuario
    return ReservaRepuestoService.retirar_repuesto_reservado(
        db,
        id_reserva,
        id_usuario=id_usuario,
        id_operacion=id_operacion,
    )
