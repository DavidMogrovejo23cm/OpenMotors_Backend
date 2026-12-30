from app.core.access_scope import scoped_query
from typing import Optional, Dict, Any, Literal, List, Union
from pydantic import BaseModel, ConfigDict, Field
from fastapi import APIRouter, Depends, UploadFile, File, Query, Body, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.authorization import CurrentUser, current_user, require_roles
from app.modules.facturacion.schemas import ConfirmarPagoRequest
from app.modules.taller.models import Registro
from app.modules.facturacion.models import NotaDeVenta
from app.modules.taller.pagos import registrar_abono
from app.core.exceptions import EntityNotFoundError
from app.modules.taller.schemas import (
    CargoCobroCreate,
    RepuestoOrdenCreate,
    TipoCreate,
    RegistroCreate,
    EstimacionOrdenUpdate,
    DiagnosticoCreate,
    RecepcionCreate,
    RecepcionUpdate,
    PresupuestoCreate,
    PresupuestoUpdate,
    PresupuestoDecisionRequest,
    BitacoraReparacionCreate,
    BitacoraReparacionUpdate,
    DanoAdicionalCreate,
    DanoAdicionalDecisionRequest,
    ControlCalidadCreate,
    EntregaVehiculoCreate,
    ReemplazarDetallesFacturaRequest,
    TrabajoSolicitadoCreate,
    TrabajoSolicitadoUpdate,
    OrdenMecanicoCreate,
    RecomendacionOrdenCreate,
    EnlaceSeguimientoCreate,
)
from app.modules.taller.service import (
    TipoService,
    RegistroService,
    DiagnosticoService,
    RecepcionService,
    PresupuestoService,
    ReparacionService,
    EntregaService,
)
from app.modules.taller.extensiones import (
    TrabajoSolicitadoService,
    OrdenMecanicoService,
    RecomendacionOrdenService,
    EnlaceSeguimientoService,
    NotificacionClienteService,
    obtener_repuestos_consumidos_orden,
)
from app.modules.facturacion.service import DetalleFacturaService
from app.shared.ocr_service import reconocer_subida
from app.shared.storage_service import storage_service

tipos_router = APIRouter(prefix="/api/tipos", tags=["Tipos de Servicio"])
registros_router = APIRouter(prefix="/api/registros", tags=["Registros de Taller"])
diagnosticos_router = APIRouter(prefix="/api/diagnosticos", tags=["Diagnósticos Mecánicos"])
recepciones_router = APIRouter(prefix="/api/recepciones", tags=["Hojas de Recepción"])
presupuestos_router = APIRouter(prefix="/api/presupuestos", tags=["Presupuestos de Taller"])
reparaciones_router = APIRouter(prefix="/api/reparaciones", tags=["Fase C: Reparación y Control de Calidad"])
entregas_router = APIRouter(prefix="/api/entregas", tags=["Fase E: Entrega de Vehículo - Proceso 15"])
seguimiento_router = APIRouter(tags=["Seguimiento Público de Orden"])
notificaciones_router = APIRouter(prefix="/api/notificaciones", tags=["Notificaciones del Cliente"])


# ==========================================
# TIPOS DE SERVICIO (/api/tipos)
# ==========================================

@tipos_router.post("", status_code=status.HTTP_201_CREATED)
@tipos_router.post("/", status_code=status.HTTP_201_CREATED, include_in_schema=False)
def crear_tipo(payload: TipoCreate, db: Session = Depends(get_db)):
    t = TipoService.crear(db, payload)
    return t.to_dict()


@tipos_router.get("")
@tipos_router.get("/", include_in_schema=False)
def listar_tipos(db: Session = Depends(get_db)):
    tipos = TipoService.listar_todos(db)
    return [t.to_dict() for t in tipos]


@tipos_router.get("/{id_tipo}")
def obtener_tipo(id_tipo: int, db: Session = Depends(get_db)):
    try:
        t = TipoService.obtener_por_id(db, id_tipo)
        return t.to_dict()
    except EntityNotFoundError:
        return Response(status_code=status.HTTP_404_NOT_FOUND)


@tipos_router.put("/{id_tipo}")
def actualizar_tipo(id_tipo: int, payload: TipoCreate, db: Session = Depends(get_db)):
    t = TipoService.actualizar(db, id_tipo, payload)
    return t.to_dict()


@tipos_router.delete("/{id_tipo}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_tipo(id_tipo: int, db: Session = Depends(get_db)):
    TipoService.eliminar(db, id_tipo)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ==========================================
# REGISTROS DE TALLER (/api/registros)
# ==========================================

@registros_router.post("", status_code=status.HTTP_201_CREATED)
@registros_router.post("/", status_code=status.HTTP_201_CREATED, include_in_schema=False)
def crear_registro(payload: RegistroCreate, db: Session = Depends(get_db)):
    return RegistroService.crear(db, payload)


@registros_router.post("/test")
def test_registro():
    return "POST OK"


@registros_router.put("/{id_registro}/factura")
def asociar_factura_a_registro(
    id_registro: int,
    payload: Optional[Union[Dict[str, Any], List[Dict[str, Any]]]] = Body(default=None),
    idFactura: Optional[int] = Query(default=None),
    db: Session = Depends(get_db),
):
    if isinstance(payload, list):
        actor = db.info.get("actor")
        req = ReemplazarDetallesFacturaRequest(detalles=payload)
        return RegistroService.reemplazar_detalles_factura(
            db, id_registro, req, actor.id_usuario if actor else None
        )
    id_fac = idFactura
    if id_fac is None and isinstance(payload, dict):
        id_fac = payload.get("idFactura") or payload.get("id_factura")
    if id_fac is None:
        return JSONResponse(status_code=400, content={"error": "Debe indicar idFactura"})
    return RegistroService.asociar_factura(db, id_registro, int(id_fac))


@registros_router.put("/{id_registro}/detalles-factura")
def reemplazar_detalles_factura_registro(
    id_registro: int,
    payload: ReemplazarDetallesFacturaRequest,
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(require_roles("ADMIN")),
):
    """P0-04: Reemplaza ítems y observaciones de la factura de una orden abierta sin pagos."""
    return RegistroService.reemplazar_detalles_factura(db, id_registro, payload, actor.id_usuario)


@registros_router.patch("/{id_registro}/estado")
def actualizar_estado_registro(
    id_registro: int,
    estado: Optional[int] = Query(default=None, ge=0, le=3),
    payload: Optional[Dict[str, Any]] = Body(default=None),
    db: Session = Depends(get_db),
    _: CurrentUser = Depends(require_roles("ADMIN", "MECANICO")),
):
    nuevo_estado = estado
    if nuevo_estado is None and payload:
        nuevo_estado = payload.get("estado")
    if nuevo_estado is None:
        return JSONResponse(status_code=400, content={"error": "El parámetro 'estado' es obligatorio"})
    if isinstance(nuevo_estado, bool) or not isinstance(nuevo_estado, int) or nuevo_estado not in (0, 1, 2, 3):
        return JSONResponse(status_code=400, content={"error": "Estado de trabajo inválido"})
    return RegistroService.cambiar_estado(db, id_registro, nuevo_estado)


@registros_router.get("/usuario/{id_usuario}")
def listar_registros_por_usuario(id_usuario: int, db: Session = Depends(get_db)):
    return RegistroService.listar_por_cliente(db, id_usuario)


@registros_router.delete("/{id_registro}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_registro(id_registro: int, db: Session = Depends(get_db)):
    RegistroService.eliminar(db, id_registro)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@registros_router.get("")
@registros_router.get("/", include_in_schema=False)
def listar_registros(
    response: Response,
    estado: Optional[int] = Query(default=None),
    fecha_inicio: Optional[str] = Query(default=None),
    fecha_fin: Optional[str] = Query(default=None),
    offset: int = Query(default=0, ge=0),
    limit: Optional[int] = Query(default=None, ge=1, le=500),
    db: Session = Depends(get_db),
):
    total = RegistroService.contar_todos(db, estado=estado, fecha_inicio=fecha_inicio, fecha_fin=fecha_fin)
    response.headers["X-Total-Count"] = str(total)
    return RegistroService.listar_todos_dto(
        db,
        estado=estado,
        fecha_inicio=fecha_inicio,
        fecha_fin=fecha_fin,
        offset=offset,
        limit=limit,
    )


@registros_router.get("/resumen")
def listar_resumen_registros(db: Session = Depends(get_db)):
    return RegistroService.listar_todos_dto(db, incluir_imagen=False)


@registros_router.get("/cliente/{id_cliente}")
def listar_registros_cliente(id_cliente: int, db: Session = Depends(get_db)):
    return RegistroService.listar_por_cliente(db, id_cliente)


@registros_router.get("/encargado/{id_encargado}")
def listar_registros_encargado(id_encargado: int, db: Session = Depends(get_db)):
    return RegistroService.listar_por_encargado(db, id_encargado)


@registros_router.get("/historial/{id_cliente}")
def obtener_historial_cliente(id_cliente: int, db: Session = Depends(get_db)):
    return RegistroService.listar_por_cliente(db, id_cliente)


@registros_router.get("/buscar/placa")
def buscar_registros_por_placa(placa: str = Query(""), db: Session = Depends(get_db)):
    return RegistroService.buscar_por_placa(db, placa)


@registros_router.get("/buscar/nombre")
def buscar_registros_por_nombre(nombre: str = Query(""), db: Session = Depends(get_db)):
    return RegistroService.buscar_por_nombre_cliente(db, nombre)


@registros_router.get("/{id_factura}/detalles-factura")
def obtener_detalles_de_factura_desde_registro(id_factura: int, db: Session = Depends(get_db)):
    dets = DetalleFacturaService.listar_por_factura(db, id_factura)
    return [d.to_dict() for d in dets]


@registros_router.post("/ocr/historial")
async def buscar_historial_por_ocr(
    archivo: UploadFile = File(...),
    db: Session = Depends(get_db),
):
    if not archivo:
        return JSONResponse(status_code=400, content={"error": "El archivo está vacío"})
    ocr_result = await reconocer_subida(archivo)
    if not ocr_result.get("success") or not ocr_result.get("placa"):
        return JSONResponse(
            status_code=400,
            content={"error": "No se pudo detectar la placa en la imagen", "detalleOcr": ocr_result},
        )
    placa_detectada = ocr_result["placa"].strip().upper()
    historial = RegistroService.buscar_por_placa(db, placa_detectada)
    if not historial:
        return JSONResponse(
            status_code=404,
            content={
                "mensaje": "No se encontraron registros para la placa detectada",
                "placaDetectada": placa_detectada,
                "historial": [],
            },
        )
    return {
        "mensaje": "Historial encontrado exitosamente",
        "placaDetectada": placa_detectada,
        "totalRegistros": len(historial),
        "historial": historial,
    }


@registros_router.get("/reportes/trabajos")
def reporte_trabajos_por_periodo(
    fecha_inicio: Optional[str] = Query(default=None),
    fecha_fin: Optional[str] = Query(default=None),
    estado: Optional[int] = Query(default=None),
    id_encargado: Optional[int] = Query(default=None),
    id_tipo: Optional[int] = Query(default=None),
    db: Session = Depends(get_db),
    _: CurrentUser = Depends(require_roles("ADMIN")),
):
    """RF-54 / HU-65: Reporte consolidado de trabajos realizados por período y filtros."""
    return RegistroService.reporte_trabajos(
        db,
        fecha_inicio=fecha_inicio,
        fecha_fin=fecha_fin,
        estado=estado,
        id_encargado=id_encargado,
        id_tipo=id_tipo,
    )


@registros_router.patch("/{id_registro}/estimacion")
def actualizar_estimacion_orden(
    id_registro: int,
    payload: EstimacionOrdenUpdate,
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(require_roles("ADMIN", "MECANICO")),
):
    """RF-15 / HU-17: Actualiza la estimación de fecha y horas de trabajo de la orden."""
    return RegistroService.actualizar_estimacion(db, id_registro, payload, actor.id_usuario)


@registros_router.get("/{id_registro}")
def obtener_registro(id_registro: int, db: Session = Depends(get_db)):
    try:
        return RegistroService.obtener_por_id_dto(db, id_registro)
    except EntityNotFoundError:
        return Response(status_code=status.HTTP_404_NOT_FOUND)


# ==========================================
# DIAGNÓSTICOS (/api/diagnosticos)
# ==========================================

@diagnosticos_router.get("/plantilla-8-sistemas")
def obtener_plantilla_8_sistemas():
    """Retorna los 8 sistemas del auto con sus puntos de inspección sugeridos (Proceso 3)."""
    return DiagnosticoService.plantilla_8_sistemas()


@diagnosticos_router.post("", status_code=status.HTTP_201_CREATED)
@diagnosticos_router.post("/", status_code=status.HTTP_201_CREATED, include_in_schema=False)
def crear_diagnostico(payload: DiagnosticoCreate, db: Session = Depends(get_db)):
    """Registra la revisión de los 8 sistemas, códigos DTC del escáner y problemas encontrados."""
    if "ADMIN" not in db.info["actor"].roles:
        payload.id_mecanico = db.info["actor"].id_usuario
    diag = DiagnosticoService.crear(db, payload)
    return diag.to_dict()


@diagnosticos_router.get("/registro/{id_registro}")
def listar_diagnosticos_por_registro(id_registro: int, db: Session = Depends(get_db)):
    diags = DiagnosticoService.listar_por_registro(db, id_registro)
    return [d.to_dict() for d in diags]


@diagnosticos_router.get("/vehiculo/{id_vehiculo}")
@diagnosticos_router.get("/carro/{id_vehiculo}", include_in_schema=False)
def listar_diagnosticos_por_vehiculo(id_vehiculo: int, db: Session = Depends(get_db)):
    diags = DiagnosticoService.listar_por_vehiculo(db, id_vehiculo)
    return [d.to_dict() for d in diags]


@diagnosticos_router.get("/mecanico/{id_mecanico}")
def listar_diagnosticos_por_mecanico(id_mecanico: int, db: Session = Depends(get_db)):
    diags = DiagnosticoService.listar_por_mecanico(db, id_mecanico)
    return [d.to_dict() for d in diags]


@diagnosticos_router.get("/{id_diagnostico}")
def obtener_diagnostico(id_diagnostico: int, db: Session = Depends(get_db)):
    try:
        diag = DiagnosticoService.obtener_por_id(db, id_diagnostico)
        return diag.to_dict()
    except EntityNotFoundError:
        return Response(status_code=status.HTTP_404_NOT_FOUND)


@diagnosticos_router.post("/fotos-evidencia")
def subir_foto_evidencia_diagnostico(
    archivo: Optional[UploadFile] = File(default=None),
    file: Optional[UploadFile] = File(default=None),
    sistema: Optional[str] = Query(default="GENERAL"),
):
    """Sube foto o reporte PDF de escáner (HU-25) durante la inspección."""
    upload = archivo or file
    if not upload or not upload.filename:
        return JSONResponse(status_code=400, content={"error": "Archivo no proporcionado"})
    prefix = f"diag_{sistema.lower()}" if sistema else "diag"
    url = storage_service.upload_file(upload, "diagnosticos", prefix, allow_pdf=True)
    return {"url": url, "sistema": sistema}


# ==========================================
# HOJAS DE RECEPCIÓN (/api/recepciones)
# ==========================================

@recepciones_router.post("", status_code=status.HTTP_201_CREATED)
@recepciones_router.post("/", status_code=status.HTTP_201_CREATED, include_in_schema=False)
def crear_recepcion(payload: RecepcionCreate, db: Session = Depends(get_db)):
    """Registra la hoja de recepción del auto (Proceso 2: km, combustible, testigos, fotos y firma)."""
    return RecepcionService.crear(db, payload)


@recepciones_router.get("")
@recepciones_router.get("/", include_in_schema=False)
def listar_recepciones(db: Session = Depends(get_db)):
    return RecepcionService.listar_todas(db)


@recepciones_router.get("/{id_recepcion}")
def obtener_recepcion(id_recepcion: int, db: Session = Depends(get_db)):
    try:
        return RecepcionService.obtener_por_id(db, id_recepcion)
    except EntityNotFoundError:
        return Response(status_code=status.HTTP_404_NOT_FOUND)


@recepciones_router.put("/{id_recepcion}")
def actualizar_recepcion(
    id_recepcion: int, payload: RecepcionUpdate, db: Session = Depends(get_db)
):
    """Actualiza datos, fotos o firma de una recepción existente."""
    try:
        return RecepcionService.actualizar(db, id_recepcion, payload)
    except EntityNotFoundError:
        return Response(status_code=status.HTTP_404_NOT_FOUND)


@recepciones_router.get("/vehiculo/{id_vehiculo}")
def listar_recepciones_por_vehiculo(id_vehiculo: int, db: Session = Depends(get_db)):
    return RecepcionService.listar_por_vehiculo(db, id_vehiculo)


@recepciones_router.get("/registro/{id_registro}")
def obtener_recepcion_por_registro(id_registro: int, db: Session = Depends(get_db)):
    res = RecepcionService.obtener_por_registro(db, id_registro)
    if not res:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    return res


@recepciones_router.get("/{id_recepcion}/validar")
def validar_recepcion_proceso_2_1(id_recepcion: int, db: Session = Depends(get_db)):
    """Verifica si la recepción cumple con el Proceso 2.1 (4 fotos, combustible, km y firma)."""
    try:
        return RecepcionService.validar_completitud(db, id_recepcion)
    except EntityNotFoundError:
        return Response(status_code=status.HTTP_404_NOT_FOUND)


@recepciones_router.post("/fotos")
def subir_foto_recepcion(
    archivo: Optional[UploadFile] = File(default=None),
    file: Optional[UploadFile] = File(default=None),
    tipo: str = Query(..., description="frente | posterior | lateral_izq | lateral_der | firma | tablero"),
):
    """Sube una foto de la recepción o firma del cliente y retorna su URL privada."""
    upload = archivo or file
    if not upload or not upload.filename:
        return JSONResponse(status_code=400, content={"error": "Archivo no proporcionado"})
    prefix = f"rec_{tipo}"
    url = storage_service.upload_file(upload, "recepciones", prefix)
    return {"url": url, "tipo": tipo}


# ==========================================
# PRESUPUESTOS Y COTIZACIONES (/api/presupuestos) - PROCESO 5
# ==========================================

@presupuestos_router.post("", status_code=status.HTTP_201_CREATED)
@presupuestos_router.post("/", status_code=status.HTTP_201_CREATED, include_in_schema=False)
def crear_presupuesto(payload: PresupuestoCreate, db: Session = Depends(get_db)):
    """Crea un presupuesto con desglose de repuestos y mano de obra (Proceso 5)."""
    return PresupuestoService.crear(db, payload)


@presupuestos_router.get("")
@presupuestos_router.get("/", include_in_schema=False)
def listar_presupuestos(db: Session = Depends(get_db)):
    return PresupuestoService.listar_todos(db)


@presupuestos_router.get("/{id_presupuesto}")
def obtener_presupuesto(id_presupuesto: int, db: Session = Depends(get_db)):
    try:
        return PresupuestoService.obtener_por_id(db, id_presupuesto)
    except EntityNotFoundError:
        return Response(status_code=status.HTTP_404_NOT_FOUND)


@presupuestos_router.put("/{id_presupuesto}")
def actualizar_presupuesto(
    id_presupuesto: int,
    payload: PresupuestoUpdate,
    db: Session = Depends(get_db),
    _: CurrentUser = Depends(require_roles("ADMIN")),
):
    """Permite editar conceptos, repuestos, precios, descuento y observaciones de un presupuesto mientras la orden no tenga pagos ni haya sido entregada."""
    try:
        return PresupuestoService.actualizar(db, id_presupuesto, payload)
    except EntityNotFoundError:
        return Response(status_code=status.HTTP_404_NOT_FOUND)


@presupuestos_router.get("/registro/{id_registro}")
def listar_presupuestos_por_registro(id_registro: int, db: Session = Depends(get_db)):
    return PresupuestoService.listar_por_registro(db, id_registro)


@presupuestos_router.get("/vehiculo/{id_vehiculo}")
def listar_presupuestos_por_vehiculo(id_vehiculo: int, db: Session = Depends(get_db)):
    return PresupuestoService.listar_por_vehiculo(db, id_vehiculo)


@presupuestos_router.post("/{id_presupuesto}/enviar")
def enviar_presupuesto_al_cliente(id_presupuesto: int, db: Session = Depends(get_db)):
    """Cambia el estado del presupuesto a ENVIADO para revisión del cliente."""
    try:
        return PresupuestoService.enviar_al_cliente(db, id_presupuesto)
    except EntityNotFoundError:
        return Response(status_code=status.HTTP_404_NOT_FOUND)


@presupuestos_router.post("/{id_presupuesto}/decision")
def responder_presupuesto_cliente(
    id_presupuesto: int, payload: PresupuestoDecisionRequest, db: Session = Depends(get_db)
):
    """
    Registra la decisión del cliente sobre el presupuesto:
    - APROBADO_TOTAL: Aprobación total de mano de obra y repuestos -> Avanza a Proceso 6.
    - APROBADO_PARCIAL (Proceso 5.1): Ajuste de presupuesto, se aprueba solo parte de los ítems.
    - RECHAZADO (Proceso 5.2): Se rechaza el trabajo. Si aplica, se cobra costo de diagnóstico.
    """
    try:
        return PresupuestoService.registrar_decision_cliente(db, id_presupuesto, payload)
    except EntityNotFoundError:
        return Response(status_code=status.HTTP_404_NOT_FOUND)


# ==========================================
# FASE C: REPARACIÓN, DAÑOS ADICIONALES Y CONTROL DE CALIDAD (/api/reparaciones)
# ==========================================

@reparaciones_router.post("/bitacora", status_code=status.HTTP_201_CREATED)
def registrar_avance_reparacion(payload: BitacoraReparacionCreate, db: Session = Depends(get_db)):
    """Registra horas trabajadas, avance técnico y fotos de la reparación (Proceso 7)."""
    if "ADMIN" not in db.info["actor"].roles:
        payload.id_mecanico = db.info["actor"].id_usuario
    return ReparacionService.registrar_bitacora(db, payload)


@reparaciones_router.get("/bitacora/{id_registro}")
def listar_bitacoras_orden(id_registro: int, db: Session = Depends(get_db)):
    """Consulta la bitácora técnica de una orden de taller."""
    return ReparacionService.listar_bitacoras_por_registro(db, id_registro)


@reparaciones_router.put("/bitacora/{id_bitacora}")
def actualizar_bitacora_reparacion(
    id_bitacora: int,
    payload: BitacoraReparacionUpdate,
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(require_roles("ADMIN", "MECANICO")),
):
    """Permite editar una entrada propia de bitácora mientras la orden siga abierta."""
    return ReparacionService.actualizar_bitacora(
        db, id_bitacora, payload, actor.id_usuario, es_admin=("ADMIN" in actor.roles)
    )


@reparaciones_router.delete("/bitacora/{id_bitacora}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_bitacora_reparacion(
    id_bitacora: int,
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(require_roles("ADMIN", "MECANICO")),
):
    """Permite eliminar un avance de bitácora erróneo (solo autor o ADMIN, en órdenes no entregadas)."""
    ReparacionService.eliminar_bitacora(
        db, id_bitacora, actor.id_usuario, es_admin=("ADMIN" in actor.roles)
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@reparaciones_router.post("/danos-adicionales", status_code=status.HTTP_201_CREATED)
def reportar_dano_adicional(payload: DanoAdicionalCreate, db: Session = Depends(get_db)):
    """
    Reporta un nuevo daño encontrado durante la intervención mecánica (Proceso 7.1).
    Queda pendiente de autorización del cliente antes de continuar o cobrar.
    """
    if "ADMIN" not in db.info["actor"].roles:
        payload.id_mecanico = db.info["actor"].id_usuario
    return ReparacionService.reportar_dano_adicional(db, payload)


@reparaciones_router.post("/danos-adicionales/{id_dano}/decision")
def responder_dano_adicional(
    id_dano: int, payload: DanoAdicionalDecisionRequest, db: Session = Depends(get_db)
):
    """Registra la respuesta del cliente (APROBADO / RECHAZADO) para el trabajo adicional."""
    return ReparacionService.responder_dano_adicional(db, id_dano, payload)


@reparaciones_router.get("/danos-adicionales/{id_registro}")
def listar_danos_adicionales_orden(id_registro: int, db: Session = Depends(get_db)):
    """Lista todos los daños adicionales detectados en una orden."""
    return ReparacionService.listar_danos_por_registro(db, id_registro)


@reparaciones_router.post("/control-calidad", status_code=status.HTTP_201_CREATED)
def registrar_control_calidad(payload: ControlCalidadCreate, db: Session = Depends(get_db)):
    """
    Inspección final de calidad y escaneo OBD2 post-reparación:
    - Si pasa (Proceso 9): Marca vehículo como LISTO PARA ENTREGA (estado 3).
    - Si no pasa (Proceso 8.1): Devuelve al mecánico para corregir sin costo extra.
    """
    payload.id_revisor = db.info["actor"].id_usuario
    return ReparacionService.registrar_control_calidad(db, payload)


@reparaciones_router.get("/control-calidad/{id_registro}")
def listar_controles_calidad_orden(id_registro: int, db: Session = Depends(get_db)):
    """Obtiene el historial de revisiones de calidad y escaneo final de la orden."""
    return ReparacionService.listar_controles_por_registro(db, id_registro)


@reparaciones_router.post("/fotos")
def subir_foto_reparacion(
    archivo: Optional[UploadFile] = File(default=None),
    file: Optional[UploadFile] = File(default=None),
    tipo: str = Query(..., description="proceso_reparacion | dano_adicional | escaneo_final"),
):
    """Sube fotos o PDF tomadas durante la reparación o evidencia de daños ocultos."""
    upload = archivo or file
    if not upload or not upload.filename:
        return JSONResponse(status_code=400, content={"error": "Archivo no proporcionado"})
    url = storage_service.upload_file(upload, "reparaciones", f"rep_{tipo}", allow_pdf=True)
    return {"url": url, "tipo": tipo}


# ==========================================
# FASE E: ENTREGA DEL VEHÍCULO (/api/entregas) - PROCESO 15
# ==========================================

@entregas_router.post("", status_code=status.HTTP_201_CREATED)
@entregas_router.post("/", status_code=status.HTTP_201_CREATED, include_in_schema=False)
def registrar_entrega_vehiculo(payload: EntregaVehiculoCreate, db: Session = Depends(get_db)):
    """
    Proceso 15: Entrega física del vehículo al cliente.
    Verifica que la orden esté pagada, registra firma de salida y reinicia ciclos de desgaste.
    """
    payload.id_usuario_entrega = db.info["actor"].id_usuario
    return EntregaService.entregar_vehiculo(db, payload)


@entregas_router.get("/registro/{id_registro}")
def obtener_entrega_por_registro(id_registro: int, db: Session = Depends(get_db)):
    res = EntregaService.obtener_entrega_por_registro(db, id_registro)
    if not res:
        return Response(status_code=status.HTTP_404_NOT_FOUND)
    return res


@entregas_router.get("")
@entregas_router.get("/", include_in_schema=False)
def listar_entregas_realizadas(db: Session = Depends(get_db)):
    return EntregaService.listar_entregas(db)






@registros_router.post("/{id_registro}/pagos", status_code=201)
def registrar_pago_orden(id_registro: int, payload: ConfirmarPagoRequest,
                        db: Session = Depends(get_db),
                        actor: CurrentUser = Depends(require_roles("ADMIN"))):
    from app.modules.taller.estados import EstadoPago
    from app.modules.taller.flujo import validar_etapa, obtener_cupo_repuestos_aprobados
    from app.modules.inventario.movimientos import asegurar_consumo

    metodo_norm = (payload.metodo_pago or "").strip().upper()
    if metodo_norm == "EFECTIVO":
        from app.modules.finanzas.service import CajaService
        CajaService.bloquear_operacion(db)

    reg = scoped_query(db, Registro).filter(Registro.id_registro == id_registro).with_for_update(of=Registro).first()
    if not reg:
        raise EntityNotFoundError("Orden", id_registro)
    if reg.flujo_integrado:
        validar_etapa(db, reg, "cobro")
    nota = scoped_query(db, NotaDeVenta).filter(NotaDeVenta.id_registro == id_registro).order_by(NotaDeVenta.id_nota_venta.desc()).first()
    if nota:
        from app.modules.facturacion.service import NotaDeVentaService
        payload.id_usuario_cajero = actor.id_usuario
        NotaDeVentaService.confirmar_pago(db, nota.id_nota_venta, payload)
        db.refresh(reg)
        if reg.estado_pago == EstadoPago.PAGADO:
            cupo = obtener_cupo_repuestos_aprobados(db, reg.id_registro)
            hubo_consumo = False
            for pid, qty in sorted(cupo.items()):
                if qty > 0:
                    mov = asegurar_consumo(
                        db,
                        reg.id_registro,
                        pid,
                        qty,
                        "COBRO_ORDEN",
                        actor.id_usuario,
                        cerrar_reservas=True,
                        permitir_en_cobro=True,
                    )
                    if mov is not None:
                        hubo_consumo = True
            if hubo_consumo:
                db.commit()
    else:
        reg.costo_total = RegistroService.construir_listado_dto(db, reg)["costo_total"]
        registrar_abono(db, reg, payload.monto_recibido, payload.metodo_pago, actor.id_usuario, payload.numero_referencia, payload.id_operacion)
        if reg.estado_pago == EstadoPago.PAGADO:
            cupo = obtener_cupo_repuestos_aprobados(db, reg.id_registro)
            for pid, qty in sorted(cupo.items()):
                if qty > 0:
                    asegurar_consumo(
                        db,
                        reg.id_registro,
                        pid,
                        qty,
                        "COBRO_ORDEN",
                        actor.id_usuario,
                        cerrar_reservas=True,
                        permitir_en_cobro=True,
                    )
        db.commit()
    db.refresh(reg)
    return RegistroService.construir_listado_dto(db, reg)


@registros_router.get("/{id_registro}/flujo")
def obtener_flujo_orden(id_registro: int, db: Session = Depends(get_db)):
    from app.modules.inventario.service import ReservaRepuestoService
    actor = db.info.get("actor")
    es_staff = bool(actor and actor.roles.intersection({"ADMIN", "MECANICO"}))
    puede_ver_costos = bool(actor and ("ADMIN" in actor.roles or "inventario_entradas" in actor.permisos))
    reg = RegistroService.obtener_por_id_dto(db, id_registro)
    from app.modules.taller.aceite_orden import cambio_aceite_solicitado
    from app.modules.mantenimiento.service import MantenimientoService
    orden = scoped_query(db, Registro).filter_by(id_registro=id_registro).first()
    ultimo_aceite = MantenimientoService.obtener_ultimo_cambio_aceite(db, orden.id_vehiculo)
    repuestos_orden = obtener_repuestos_consumidos_orden(db, id_registro, ocultar_costos=(not puede_ver_costos))
    return {
        "registro": reg,
        "cambio_aceite_solicitado": cambio_aceite_solicitado(db, orden),
        "cambio_aceite_registrado": bool(ultimo_aceite and ultimo_aceite.id_registro == id_registro),
        "recepcion": RecepcionService.obtener_por_registro(db, id_registro),
        "diagnosticos": [d.to_dict() for d in DiagnosticoService.listar_por_registro(db, id_registro)],
        "presupuestos": PresupuestoService.listar_por_registro(db, id_registro),
        "reservas": ReservaRepuestoService.listar_reservas_por_registro(db, id_registro),
        "repuestos_consumidos": repuestos_orden,
        "repuestos_utilizados": repuestos_orden,
        "trabajos": TrabajoSolicitadoService.listar(db, id_registro),
        "mecanicos": OrdenMecanicoService.listar(db, id_registro),
        "recomendaciones": RecomendacionOrdenService.listar_por_registro(db, id_registro),
        "enlaces": EnlaceSeguimientoService.listar(db, id_registro) if es_staff else [],
        "bitacoras": ReparacionService.listar_bitacoras_por_registro(db, id_registro),
        "danos": ReparacionService.listar_danos_por_registro(db, id_registro),
        "controles": ReparacionService.listar_controles_por_registro(db, id_registro),
        "entrega": EntregaService.obtener_entrega_por_registro(db, id_registro),
    }


# ==========================================
# HU-15 / HU-17: TRABAJOS SOLICITADOS
# ==========================================

@registros_router.get("/{id_registro}/trabajos")
def listar_trabajos_orden(id_registro: int, db: Session = Depends(get_db)):
    return TrabajoSolicitadoService.listar(db, id_registro)


@registros_router.post("/{id_registro}/trabajos", status_code=status.HTTP_201_CREATED)
def crear_trabajo_orden(
    id_registro: int,
    payload: TrabajoSolicitadoCreate,
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(require_roles("ADMIN", "MECANICO")),
):
    return TrabajoSolicitadoService.crear(db, id_registro, payload, actor.id_usuario)


@registros_router.put("/{id_registro}/trabajos/{id_trabajo}")
def actualizar_trabajo_orden(
    id_registro: int,
    id_trabajo: int,
    payload: TrabajoSolicitadoUpdate,
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(require_roles("ADMIN", "MECANICO")),
):
    return TrabajoSolicitadoService.actualizar(db, id_registro, id_trabajo, payload, actor.id_usuario)


@registros_router.delete("/{id_registro}/trabajos/{id_trabajo}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_trabajo_orden(
    id_registro: int,
    id_trabajo: int,
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(require_roles("ADMIN", "MECANICO")),
):
    TrabajoSolicitadoService.eliminar(db, id_registro, id_trabajo, actor.id_usuario)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ==========================================
# HU-16: MÚLTIPLES MECÁNICOS POR ORDEN
# ==========================================

@registros_router.get("/{id_registro}/mecanicos")
def listar_mecanicos_orden(
    id_registro: int,
    incluir_inactivos: bool = Query(default=False),
    db: Session = Depends(get_db),
):
    return OrdenMecanicoService.listar(db, id_registro, incluir_inactivos=incluir_inactivos)


@registros_router.post("/{id_registro}/mecanicos", status_code=status.HTTP_201_CREATED)
def asignar_mecanico_orden(
    id_registro: int,
    payload: OrdenMecanicoCreate,
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(require_roles("ADMIN")),
):
    return OrdenMecanicoService.asignar(db, id_registro, payload.id_mecanico, payload.rol_orden, actor.id_usuario)


@registros_router.delete("/{id_registro}/mecanicos/{id_mecanico}")
def retirar_mecanico_orden(
    id_registro: int,
    id_mecanico: int,
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(require_roles("ADMIN")),
):
    return OrdenMecanicoService.retirar(db, id_registro, id_mecanico, actor.id_usuario)


# ==========================================
# HU-22: RECOMENDACIONES TÉCNICAS PRIORIZADAS
# ==========================================

@registros_router.get("/{id_registro}/recomendaciones")
def listar_recomendaciones_orden(id_registro: int, db: Session = Depends(get_db)):
    return RecomendacionOrdenService.listar_por_registro(db, id_registro)


class RecomendacionOrdenUpdate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    prioridad: Optional[Literal["INFORMATIVA", "PREVENTIVA", "URGENTE"]] = None
    descripcion: Optional[str] = Field(default=None, min_length=3, max_length=1000)


@registros_router.post("/{id_registro}/recomendaciones", status_code=status.HTTP_201_CREATED)
def crear_recomendacion_orden(
    id_registro: int,
    payload: RecomendacionOrdenCreate,
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(require_roles("ADMIN", "MECANICO")),
):
    return RecomendacionOrdenService.crear(db, id_registro, payload, actor.id_usuario)


@registros_router.put("/{id_registro}/recomendaciones/{id_recomendacion}")
def actualizar_recomendacion_orden(
    id_registro: int,
    id_recomendacion: int,
    payload: RecomendacionOrdenUpdate,
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(require_roles("ADMIN", "MECANICO")),
):
    return RecomendacionOrdenService.actualizar(db, id_registro, id_recomendacion, payload, actor.id_usuario)


@registros_router.delete("/{id_registro}/recomendaciones/{id_recomendacion}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_recomendacion_orden(
    id_registro: int,
    id_recomendacion: int,
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(require_roles("ADMIN", "MECANICO")),
):
    RecomendacionOrdenService.eliminar(db, id_registro, id_recomendacion, actor.id_usuario)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@registros_router.get("/vehiculo/{id_vehiculo}/recomendaciones")
def listar_recomendaciones_vehiculo(id_vehiculo: int, db: Session = Depends(get_db)):
    return RecomendacionOrdenService.listar_por_vehiculo(db, id_vehiculo)


# ==========================================
# HU-58: ENLACES PRIVADOS DE SEGUIMIENTO
# ==========================================

@registros_router.post("/{id_registro}/enlaces", status_code=status.HTTP_201_CREATED)
def crear_enlace_seguimiento(
    id_registro: int,
    payload: Optional[EnlaceSeguimientoCreate] = Body(default=None),
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(require_roles("ADMIN")),
):
    horas = payload.horas_vigencia if payload else 72
    return EnlaceSeguimientoService.generar(db, id_registro, horas, actor.id_usuario)


@registros_router.get("/{id_registro}/enlaces")
def listar_enlaces_seguimiento(
    id_registro: int,
    db: Session = Depends(get_db),
    _: CurrentUser = Depends(require_roles("ADMIN")),
):
    return EnlaceSeguimientoService.listar(db, id_registro)


@seguimiento_router.delete("/api/enlaces/{id_enlace}")
def revocar_enlace_seguimiento(
    id_enlace: int,
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(require_roles("ADMIN")),
):
    return EnlaceSeguimientoService.revocar(db, id_enlace, actor.id_usuario)


@seguimiento_router.get("/api/seguimiento/{token}")
def obtener_seguimiento_publico(token: str, db: Session = Depends(get_db)):
    """HU-58: Vista de solo lectura para seguimiento del cliente mediante enlace privado con expiración."""
    return EnlaceSeguimientoService.consultar_publico(db, token)


# ==========================================
# HU-63: NOTIFICACIONES PERSISTENTES AL CLIENTE
# ==========================================

@notificaciones_router.get("")
@notificaciones_router.get("/", include_in_schema=False)
def listar_notificaciones(
    solo_no_leidas: bool = Query(default=False),
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(current_user),
):
    return NotificacionClienteService.listar_para_usuario(db, actor.id_usuario, solo_no_leidas=solo_no_leidas)


@notificaciones_router.patch("/{id_notificacion}/leer")
def marcar_notificacion_leida(
    id_notificacion: int,
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(current_user),
):
    return NotificacionClienteService.marcar_leida(
        db, id_notificacion, actor.id_usuario, es_admin=("ADMIN" in actor.roles)
    )


@registros_router.post("/{id_registro}/repuestos/utilizar")
def utilizar_repuesto_orden(
    id_registro: int,
    payload: RepuestoOrdenCreate,
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(require_roles("ADMIN")),
):
    from app.modules.taller.repuestos_orden import agregar_y_utilizar
    return agregar_y_utilizar(db, id_registro, payload, actor.id_usuario)


@registros_router.post("/{id_registro}/cargos-cobro")
def agregar_cargo_cobro(
    id_registro: int,
    payload: CargoCobroCreate,
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(require_roles("ADMIN")),
):
    from app.modules.taller.cargos_cobro import agregar_cargo
    return agregar_cargo(db, id_registro, payload, actor.id_usuario)
