from typing import Optional
from datetime import date, datetime
from pydantic import BaseModel, ConfigDict, Field, AliasChoices
from fastapi import APIRouter, Body, Depends, Query, Response, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.authorization import CurrentUser, require_roles
from app.core.database import get_db
from app.core.exceptions import BusinessValidationError, EntityNotFoundError
from app.core.validaciones_ec import FloatSinBool, IntSinBool
from app.modules.finanzas.models import PagoEmpleado
from app.modules.finanzas.service import FinanzasService, CajaService, _parse_date_range, _parse_money
from app.modules.sistema.auditoria import registrar_auditoria
from app.modules.usuarios.models import Usuario


class PagoEmpleadoCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore", str_strip_whitespace=True)

    id_empleado: IntSinBool = Field(..., ge=0, validation_alias=AliasChoices("id_empleado", "idEmpleado"))
    fecha: Optional[str] = None
    concepto: str = Field(..., min_length=1, max_length=255)
    categoria: Optional[str] = Field(default=None, max_length=100)
    monto: FloatSinBool = Field(..., gt=0, allow_inf_nan=False)
    notas: Optional[str] = None
    periodo_cubierto: Optional[str] = Field(default=None, max_length=100, validation_alias=AliasChoices("periodo_cubierto", "periodoCubierto"))
    periodo_inicio: Optional[str] = Field(default=None, max_length=20, validation_alias=AliasChoices("periodo_inicio", "periodoInicio"))
    periodo_fin: Optional[str] = Field(default=None, max_length=20, validation_alias=AliasChoices("periodo_fin", "periodoFin"))
    metodo_pago: Optional[str] = Field(default=None, max_length=40, validation_alias=AliasChoices("metodo_pago", "metodoPago"))
    beneficiario: Optional[str] = Field(default=None, max_length=150)
    comprobante_ref: Optional[str] = Field(default=None, max_length=150, validation_alias=AliasChoices("comprobante_ref", "comprobanteRef"))


class CategoriaMovimientoCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore", str_strip_whitespace=True)

    nombre: str = Field(..., min_length=2, max_length=100)
    tipo: str = Field(default="EGRESO")
    descripcion: Optional[str] = Field(default=None, max_length=255)
    es_personal: bool = Field(default=False, validation_alias=AliasChoices("es_personal", "esPersonal"))


class CategoriaMovimientoUpdate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore", str_strip_whitespace=True)

    nombre: Optional[str] = Field(default=None, min_length=2, max_length=100)
    tipo: Optional[str] = Field(default=None)
    descripcion: Optional[str] = Field(default=None, max_length=255)
    es_personal: Optional[bool] = Field(default=None, validation_alias=AliasChoices("es_personal", "esPersonal"))


class CategoriaEstadoUpdate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    activa: Optional[bool] = Field(default=None, validation_alias=AliasChoices("activa", "activo"))


class CajaAperturaRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    monto_inicial: FloatSinBool = Field(default=0.0, ge=0.0, allow_inf_nan=False, validation_alias=AliasChoices("monto_inicial", "montoInicial"))
    observaciones: Optional[str] = None
    es_aporte_adicional: bool = Field(default=False, validation_alias=AliasChoices("es_aporte_adicional", "esAporteAdicional"))


class CajaMovimientoCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore", str_strip_whitespace=True)

    tipo: str  # INGRESO | RETIRO
    monto: FloatSinBool = Field(..., gt=0.0, allow_inf_nan=False)
    motivo: str = Field(..., min_length=3, max_length=255)
    referencia: Optional[str] = Field(default=None, max_length=100)
    observaciones: Optional[str] = Field(default=None, max_length=500)


class CajaCierreRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    monto_fisico_contado: FloatSinBool = Field(..., ge=0.0, allow_inf_nan=False, validation_alias=AliasChoices("monto_fisico_contado", "montoFisicoContado"))
    observaciones: Optional[str] = None


admin_dep = [Depends(require_roles("ADMIN"))]
pagos_router = APIRouter(prefix="/api/pagos-empleado", tags=["Pagos a Empleados"], dependencies=admin_dep)
finanzas_router = APIRouter(prefix="/api/finanzas", tags=["Gestión Financiera"], dependencies=admin_dep)
caja_router = APIRouter(prefix="/api/caja", tags=["Caja y Efectivo"], dependencies=admin_dep)


# ==========================================
# PAGOS A EMPLEADOS Y EGRESOS (/api/pagos-empleado)
# ==========================================

@pagos_router.get("")
@pagos_router.get("/", include_in_schema=False)
def listar_pagos(
    fecha_inicio: Optional[str] = Query(default=None),
    fecha_fin: Optional[str] = Query(default=None),
    categoria: Optional[str] = Query(default=None),
    periodo_cubierto: Optional[str] = Query(default=None),
    id_empleado: Optional[int] = Query(default=None),
    incluir_anulados: bool = Query(default=False),
    db: Session = Depends(get_db),
):
    fi, ff = _parse_date_range(fecha_inicio, fecha_fin)
    q = db.query(PagoEmpleado)
    if not incluir_anulados:
        q = q.filter(PagoEmpleado.anulado.is_not(True))
    if fi:
        q = q.filter(PagoEmpleado.fecha >= fi)
    if ff:
        q = q.filter(PagoEmpleado.fecha <= ff)
    if id_empleado is not None:
        q = q.filter(PagoEmpleado.id_empleado == id_empleado)
    if periodo_cubierto:
        q = q.filter(func.lower(PagoEmpleado.periodo_cubierto).contains(periodo_cubierto.strip().lower()))
    if categoria:
        cat_norm = categoria.strip().lower()
        q = q.filter(
            (func.lower(PagoEmpleado.categoria) == cat_norm)
            | (func.lower(PagoEmpleado.concepto) == cat_norm)
        )
    pagos = q.order_by(PagoEmpleado.fecha.desc(), PagoEmpleado.id_pago.desc()).all()
    return [p.to_dict() for p in pagos]


@pagos_router.get("/{id_empleado}")
def listar_pagos_por_empleado(
    id_empleado: int,
    fecha_inicio: Optional[str] = Query(default=None),
    fecha_fin: Optional[str] = Query(default=None),
    periodo_cubierto: Optional[str] = Query(default=None),
    incluir_anulados: bool = Query(default=False),
    db: Session = Depends(get_db),
):
    fi, ff = _parse_date_range(fecha_inicio, fecha_fin)
    q = db.query(PagoEmpleado).filter(PagoEmpleado.id_empleado == id_empleado)
    if not incluir_anulados:
        q = q.filter(PagoEmpleado.anulado.is_not(True))
    if fi:
        q = q.filter(PagoEmpleado.fecha >= fi)
    if ff:
        q = q.filter(PagoEmpleado.fecha <= ff)
    if periodo_cubierto:
        q = q.filter(func.lower(PagoEmpleado.periodo_cubierto).contains(periodo_cubierto.strip().lower()))
    pagos = q.order_by(PagoEmpleado.fecha.desc(), PagoEmpleado.id_pago.desc()).all()
    return [p.to_dict() for p in pagos]


@pagos_router.post("", status_code=status.HTTP_201_CREATED)
@pagos_router.post("/", status_code=status.HTTP_201_CREATED, include_in_schema=False)
def registrar_pago(
    payload: PagoEmpleadoCreate,
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(require_roles("ADMIN")),
):
    # id_empleado=0 representa los gastos generales en la interfaz de contabilidad.
    beneficiario_default = payload.beneficiario
    if payload.id_empleado:
        empleado = db.get(Usuario, payload.id_empleado)
        if not empleado:
            raise EntityNotFoundError("Empleado", payload.id_empleado)
        if empleado.activo is False:
            raise BusinessValidationError("El empleado está inactivo o suspendido")
        if not any(link.estado == 1 and link.rol and link.rol.nombre in ("MECANICO", "ADMIN") for link in empleado.roles):
            raise BusinessValidationError("Seleccione un empleado activo del taller")
        if not beneficiario_default:
            beneficiario_default = empleado.nombre_completo
    fecha_parsed = date.today()
    if payload.fecha:
        try:
            fecha_parsed = date.fromisoformat(payload.fecha[:10])
        except ValueError:
            raise BusinessValidationError("La fecha del gasto debe tener formato AAAA-MM-DD")

    categoria_validada = FinanzasService.validar_categoria_egreso(db, payload.categoria, payload.concepto)
    metodo_norm = payload.metodo_pago.strip().upper() if payload.metodo_pago else None
    if metodo_norm and metodo_norm not in ("EFECTIVO", "TRANSFERENCIA", "TARJETA", "OTRO"):
        raise BusinessValidationError("Método de pago inválido. Use EFECTIVO, TRANSFERENCIA, TARJETA u OTRO.")

    p_inicio, p_fin = _parse_date_range(payload.periodo_inicio, payload.periodo_fin)
    periodo_txt = payload.periodo_cubierto
    if not periodo_txt and (p_inicio or p_fin):
        if p_inicio and p_fin:
            periodo_txt = f"{p_inicio.isoformat()} a {p_fin.isoformat()}"
        else:
            periodo_txt = (p_inicio or p_fin).isoformat()

    monto_validado = _parse_money(payload.monto, allow_zero=False)

    nuevo = PagoEmpleado(
        id_empleado=payload.id_empleado,
        fecha=fecha_parsed,
        concepto=payload.concepto.strip(),
        categoria=categoria_validada,
        monto=monto_validado,
        notas=payload.notas,
        periodo_cubierto=periodo_txt,
        periodo_inicio=p_inicio,
        periodo_fin=p_fin,
        metodo_pago=metodo_norm,
        beneficiario=beneficiario_default,
        comprobante_ref=payload.comprobante_ref,
        id_usuario_registro=actor.id_usuario,
        anulado=False,
        fecha_registro=datetime.now(),
    )
    db.add(nuevo)
    db.flush()

    nota_caja_auditoria = ""
    if metodo_norm == "EFECTIVO":
        descontado_caja = CajaService.registrar_egreso_efectivo_si_abierta(
            db,
            id_pago=nuevo.id_pago,
            monto=monto_validado,
            concepto=nuevo.concepto,
            actor_id=actor.id_usuario,
        )
        if descontado_caja:
            nota_caja_auditoria = f" [descontado de caja ref=EGRESO-{nuevo.id_pago}]"
        else:
            nota_caja_auditoria = " [fuera de caja chica: caja cerrada]"
            nota_fuera = "Registrado fuera de caja chica (caja cerrada)"
            if nuevo.notas:
                nuevo.notas = f"{nuevo.notas.strip()} | {nota_fuera}"[:500]
            else:
                nuevo.notas = nota_fuera

    registrar_auditoria(
        db,
        actor.id_usuario,
        "PAGO_EGRESO_REGISTRADO",
        "PagoEmpleado",
        nuevo.id_pago,
        f"Egreso '{nuevo.concepto}' ({nuevo.categoria}) por ${nuevo.monto:.2f}"
        + (f" periodo={nuevo.periodo_cubierto}" if nuevo.periodo_cubierto else "")
        + nota_caja_auditoria,
    )
    db.commit()
    db.refresh(nuevo)
    return nuevo.to_dict()


@pagos_router.delete("/{id_pago}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_pago(
    id_pago: int,
    motivo: Optional[str] = Query(default="Anulación administrativa"),
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(require_roles("ADMIN")),
):
    CajaService.bloquear_operacion(db)
    pago = db.query(PagoEmpleado).filter(PagoEmpleado.id_pago == id_pago).with_for_update().first()
    if not pago:
        raise EntityNotFoundError("Pago / Egreso", id_pago)
    if pago.anulado:
        raise BusinessValidationError(f"El pago/egreso #{id_pago} ya se encuentra anulado")

    # HU-53 / Fase 5: Anulación lógica auditable en lugar de borrado físico silencioso
    pago.anulado = True
    pago.motivo_anulacion = (motivo or "Anulación administrativa").strip()[:300]
    pago.anulado_por = actor.id_usuario
    pago.fecha_anulacion = datetime.now()

    revertido_caja = CajaService.revertir_egreso_efectivo_si_corresponde(
        db,
        id_pago=pago.id_pago,
        monto=float(pago.monto or 0.0),
        concepto=pago.concepto,
        actor_id=actor.id_usuario,
    )
    nota_reversion = " [ingreso compensatorio registrado en caja]" if revertido_caja else ""
    registrar_auditoria(
        db,
        actor.id_usuario,
        "PAGO_EGRESO_ANULADO",
        "PagoEmpleado",
        pago.id_pago,
        f"Anulado egreso #{pago.id_pago} ({pago.concepto} ${pago.monto:.2f}): {pago.motivo_anulacion}{nota_reversion}",
    )
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ==========================================
# GESTIÓN FINANCIERA (/api/finanzas)
# ==========================================

@finanzas_router.get("/categorias")
def listar_categorias_financieras(
    tipo: Optional[str] = Query(default=None),
    incluir_inactivas: bool = Query(default=False),
    db: Session = Depends(get_db),
):
    """RF-33 / HU-43: Catálogo oficial de clasificación financiera."""
    return FinanzasService.listar_categorias(db, tipo=tipo, incluir_inactivas=incluir_inactivas)


@finanzas_router.post("/categorias", status_code=status.HTTP_201_CREATED)
def crear_categoria_financiera(
    payload: CategoriaMovimientoCreate,
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(require_roles("ADMIN")),
):
    return FinanzasService.crear_categoria(
        db,
        nombre=payload.nombre,
        tipo=payload.tipo,
        descripcion=payload.descripcion,
        es_personal=payload.es_personal,
        actor_id=actor.id_usuario,
    )


@finanzas_router.put("/categorias/{id_categoria}")
def actualizar_categoria_financiera(
    id_categoria: int,
    payload: CategoriaMovimientoUpdate,
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(require_roles("ADMIN")),
):
    return FinanzasService.actualizar_categoria(
        db,
        id_categoria=id_categoria,
        nombre=payload.nombre,
        tipo=payload.tipo,
        descripcion=payload.descripcion,
        es_personal=payload.es_personal,
        actor_id=actor.id_usuario,
        fields_set=payload.model_fields_set,
    )


@finanzas_router.patch("/categorias/{id_categoria}/estado")
def cambiar_estado_categoria_financiera(
    id_categoria: int,
    payload: Optional[CategoriaEstadoUpdate] = Body(default=None),
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(require_roles("ADMIN")),
):
    return FinanzasService.cambiar_estado_categoria(
        db,
        id_categoria=id_categoria,
        activa=payload.activa if payload is not None else None,
        actor_id=actor.id_usuario,
    )


@finanzas_router.get("/deudas")
def consultar_deudas_clientes(
    id_cliente: Optional[int] = Query(default=None),
    q: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
):
    """RF-36 / HU-46: Consulta consolidada de deudas y cuentas por cobrar agrupadas por cliente."""
    return FinanzasService.consultar_deudas_clientes(db, id_cliente=id_cliente, q=q)


@finanzas_router.get("/resumen-periodo")
def obtener_resumen_financiero_periodo(
    fecha_inicio: Optional[str] = Query(default=None),
    fecha_fin: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
):
    """RF-38 / HU-48: Resumen financiero de ingresos, egresos y saldo neto por período."""
    return FinanzasService.resumen_financiero_periodo(db, fecha_inicio=fecha_inicio, fecha_fin=fecha_fin)


# ==========================================
# CAJA Y EFECTIVO (/api/caja)
# ==========================================

@caja_router.get("/resumen")
def obtener_resumen_caja(db: Session = Depends(get_db)):
    """RF-37 / HU-47: Estado actual, saldo disponible y resumen del día de caja."""
    return CajaService.resumen(db)


@caja_router.get("/movimientos")
def listar_movimientos_caja(
    fecha_inicio: Optional[str] = Query(default=None),
    fecha_fin: Optional[str] = Query(default=None),
    tipo: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
):
    return CajaService.listar_movimientos(db, fecha_inicio=fecha_inicio, fecha_fin=fecha_fin, tipo=tipo)


@caja_router.get("/cierres")
def listar_cierres_caja(db: Session = Depends(get_db)):
    return CajaService.listar_cierres(db)


@caja_router.post("/apertura", status_code=status.HTTP_201_CREATED)
def abrir_caja(
    payload: CajaAperturaRequest,
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(require_roles("ADMIN")),
):
    return CajaService.abrir_caja(
        db,
        payload.monto_inicial,
        payload.observaciones,
        actor.id_usuario,
        es_aporte_adicional=payload.es_aporte_adicional,
    )


@caja_router.post("/movimientos", status_code=status.HTTP_201_CREATED)
def registrar_movimiento_caja(
    payload: CajaMovimientoCreate,
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(require_roles("ADMIN")),
):
    return CajaService.registrar_movimiento(
        db,
        tipo=payload.tipo,
        monto_raw=payload.monto,
        motivo=payload.motivo,
        referencia=payload.referencia,
        observaciones=payload.observaciones,
        actor_id=actor.id_usuario,
    )


@caja_router.post("/cierre", status_code=status.HTTP_200_OK)
def cerrar_caja(
    payload: CajaCierreRequest,
    db: Session = Depends(get_db),
    actor: CurrentUser = Depends(require_roles("ADMIN")),
):
    return CajaService.cerrar_caja(db, payload.monto_fisico_contado, payload.observaciones, actor.id_usuario)
