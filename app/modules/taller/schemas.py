from decimal import Decimal
from typing import Optional, List, Literal
from pydantic import BaseModel, ConfigDict, Field, AliasChoices, field_validator, model_validator

from app.core.validaciones_ec import (
    FloatSinBool,
    IntSinBool,
    validar_cedula_ruc_ecuador,
    validar_codigos_dtc,
    validar_nombre_persona,
)


class TipoCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    nombre: str
    descripcion: Optional[str] = None
    id_producto: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_producto", "idProducto"))
    concepto_manual: Optional[str] = Field(default=None, validation_alias=AliasChoices("concepto_manual", "conceptoManual"))
    concepto_cantidad: Optional[IntSinBool] = Field(default=1, validation_alias=AliasChoices("concepto_cantidad", "conceptoCantidad"))
    concepto_precio_unitario: Optional[FloatSinBool] = Field(
        default=0.0, validation_alias=AliasChoices("concepto_precio_unitario", "conceptoPrecioUnitario")
    )


class RegistroCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    fecha: Optional[str] = None
    fecha_entrega_estimada: Optional[str] = Field(
        default=None, validation_alias=AliasChoices("fecha_entrega_estimada", "fechaEntregaEstimada")
    )
    horas_estimadas: Optional[FloatSinBool] = Field(
        default=None, gt=0.0, allow_inf_nan=False, validation_alias=AliasChoices("horas_estimadas", "horasEstimadas")
    )
    descripcion: Optional[str] = None
    observaciones: Optional[str] = None
    costo_total: FloatSinBool = Field(default=0.0, ge=0.0, allow_inf_nan=False, validation_alias=AliasChoices("costo_total", "costoTotal"))
    id_vehiculo: IntSinBool = Field(
        ...,
        validation_alias=AliasChoices("id_vehiculo", "idVehiculo", "id_carro", "idCarro"),
    )
    id_encargado: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_encargado", "idEncargado"))
    id_tipo: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_tipo", "idTipo"))
    id_factura: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_factura", "idFactura"))
    kilometraje: Optional[IntSinBool] = Field(default=None, ge=0, le=5_000_000)
    estado: Literal[0] = 0
    flujo_integrado: bool = True


class EstimacionOrdenUpdate(BaseModel):
    """RF-15 / HU-17: Actualización de fecha y tiempo estimado de trabajo."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    fecha_entrega_estimada: Optional[str] = Field(
        default=None, validation_alias=AliasChoices("fecha_entrega_estimada", "fechaEntregaEstimada")
    )
    horas_estimadas: Optional[FloatSinBool] = Field(
        default=None, gt=0.0, allow_inf_nan=False, validation_alias=AliasChoices("horas_estimadas", "horasEstimadas")
    )
    motivo: Optional[str] = Field(default=None, max_length=500)


class DetalleDiagnosticoInput(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    sistema: Optional[str] = "GENERAL"
    parte: str
    estado: str
    observacion: Optional[str] = None
    foto_evidencia: Optional[str] = Field(default=None, validation_alias=AliasChoices("foto_evidencia", "fotoEvidencia"))
    requiere_repuesto: Optional[bool] = Field(default=False, validation_alias=AliasChoices("requiere_repuesto", "requiereRepuesto"))


class DiagnosticoCreate(BaseModel):
    origen_diagnostico: Literal["CRITERIO_TECNICO", "ESCANER", "AMBOS"]
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id_vehiculo: IntSinBool = Field(
        ...,
        validation_alias=AliasChoices("id_vehiculo", "idVehiculo", "id_carro", "idCarro"),
    )
    id_mecanico: IntSinBool = Field(..., validation_alias=AliasChoices("id_mecanico", "idMecanico"))
    id_registro: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_registro", "idRegistro"))
    id_recepcion: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_recepcion", "idRecepcion"))
    kilometraje_ingreso: Optional[IntSinBool] = Field(
        default=None, ge=0, le=5_000_000, validation_alias=AliasChoices("kilometraje_ingreso", "kilometrajeIngreso")
    )
    escaner_utilizado: Optional[str] = Field(
        default=None, max_length=150, validation_alias=AliasChoices("escaner_utilizado", "escanerUtilizado")
    )
    codigos_dtc: Optional[str] = Field(
        default=None, max_length=500, validation_alias=AliasChoices("codigos_dtc", "codigosDtc", "codigosError")
    )
    descripcion_escaner: Optional[str] = Field(
        default=None, validation_alias=AliasChoices("descripcion_escaner", "descripcionEscaner")
    )
    observaciones_generales: Optional[str] = Field(
        default=None, validation_alias=AliasChoices("observaciones_generales", "observacionesGenerales")
    )
    problemas_adicionales: Optional[str] = Field(
        default=None, validation_alias=AliasChoices("problemas_adicionales", "problemasAdicionales")
    )
    fotos_problemas: Optional[str] = Field(
        default=None, validation_alias=AliasChoices("fotos_problemas", "fotosProblemas")
    )
    detalles: List[DetalleDiagnosticoInput] = []

    @field_validator("codigos_dtc")
    @classmethod
    def _check_dtc(cls, v: Optional[str]) -> Optional[str]:
        return validar_codigos_dtc(v)


class RecepcionCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id_vehiculo: IntSinBool = Field(
        ...,
        validation_alias=AliasChoices("id_vehiculo", "idVehiculo", "id_carro", "idCarro"),
    )
    id_encargado: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_encargado", "idEncargado"))
    id_registro: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_registro", "idRegistro"))
    kilometraje: IntSinBool = Field(..., ge=0, le=5_000_000)
    nivel_combustible: str = Field(default="1/2", validation_alias=AliasChoices("nivel_combustible", "nivelCombustible"))
    luces_tablero: Optional[str] = Field(default=None, validation_alias=AliasChoices("luces_tablero", "lucesTablero"))
    danos_previos: Optional[str] = Field(default=None, validation_alias=AliasChoices("danos_previos", "danosPrevios"))
    sin_danos_previos: bool = Field(default=False, validation_alias=AliasChoices("sin_danos_previos", "sinDanosPrevios"))
    foto_frente: Optional[str] = Field(default=None, validation_alias=AliasChoices("foto_frente", "fotoFrente"))
    foto_posterior: Optional[str] = Field(default=None, validation_alias=AliasChoices("foto_posterior", "fotoPosterior"))
    foto_lateral_izq: Optional[str] = Field(default=None, validation_alias=AliasChoices("foto_lateral_izq", "fotoLateralIzq"))
    foto_lateral_der: Optional[str] = Field(default=None, validation_alias=AliasChoices("foto_lateral_der", "fotoLateralDer"))
    firma_cliente: Optional[str] = Field(default=None, validation_alias=AliasChoices("firma_cliente", "firmaCliente"))
    observaciones: Optional[str] = None
    crear_orden_automatica: Optional[bool] = Field(
        default=True, validation_alias=AliasChoices("crear_orden_automatica", "crearOrdenAutomatica")
    )


class RecepcionUpdate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    kilometraje: Optional[IntSinBool] = Field(default=None, ge=0, le=5_000_000)
    nivel_combustible: Optional[str] = Field(default=None, validation_alias=AliasChoices("nivel_combustible", "nivelCombustible"))
    luces_tablero: Optional[str] = Field(default=None, validation_alias=AliasChoices("luces_tablero", "lucesTablero"))
    danos_previos: Optional[str] = Field(default=None, validation_alias=AliasChoices("danos_previos", "danosPrevios"))
    sin_danos_previos: Optional[bool] = Field(default=None, validation_alias=AliasChoices("sin_danos_previos", "sinDanosPrevios"))
    foto_frente: Optional[str] = Field(default=None, validation_alias=AliasChoices("foto_frente", "fotoFrente"))
    foto_posterior: Optional[str] = Field(default=None, validation_alias=AliasChoices("foto_posterior", "fotoPosterior"))
    foto_lateral_izq: Optional[str] = Field(default=None, validation_alias=AliasChoices("foto_lateral_izq", "fotoLateralIzq"))
    foto_lateral_der: Optional[str] = Field(default=None, validation_alias=AliasChoices("foto_lateral_der", "fotoLateralDer"))
    firma_cliente: Optional[str] = Field(default=None, validation_alias=AliasChoices("firma_cliente", "firmaCliente"))
    observaciones: Optional[str] = None
    id_registro: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_registro", "idRegistro"))
    id_encargado: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_encargado", "idEncargado"))


class ItemPresupuestoInput(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    tipo_item: str = Field(default="REPUESTO", validation_alias=AliasChoices("tipo_item", "tipoItem"))  # "REPUESTO" o "MANO_OBRA"
    id_producto: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_producto", "idProducto"))
    descripcion: str
    cantidad: FloatSinBool = Field(default=1.0, ge=0.01, allow_inf_nan=False)
    precio_unitario: FloatSinBool = Field(default=0.0, ge=0.0, allow_inf_nan=False, validation_alias=AliasChoices("precio_unitario", "precioUnitario"))
    es_adicional: Optional[bool] = Field(default=False, validation_alias=AliasChoices("es_adicional", "esAdicional"))


class PresupuestoCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id_registro: IntSinBool = Field(..., validation_alias=AliasChoices("id_registro", "idRegistro"))
    id_vehiculo: IntSinBool = Field(
        ...,
        validation_alias=AliasChoices("id_vehiculo", "idVehiculo", "id_carro", "idCarro"),
    )
    id_diagnostico: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_diagnostico", "idDiagnostico"))
    id_usuario: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_usuario", "idUsuario"))
    descuento: Optional[FloatSinBool] = Field(default=0, ge=0, allow_inf_nan=False)
    costo_diagnostico: Optional[FloatSinBool] = Field(default=0.0, ge=0, allow_inf_nan=False, validation_alias=AliasChoices("costo_diagnostico", "costoDiagnostico"))
    observaciones: Optional[str] = None
    aprobar_inmediatamente: Optional[bool] = Field(default=False, validation_alias=AliasChoices("aprobar_inmediatamente", "aprobarInmediatamente"))
    consumir_repuestos: Optional[bool] = Field(default=False, validation_alias=AliasChoices("consumir_repuestos", "consumirRepuestos"))
    items: List[ItemPresupuestoInput] = []


class PresupuestoUpdate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    descuento: Optional[FloatSinBool] = Field(default=None, ge=0.0, allow_inf_nan=False)
    costo_diagnostico: Optional[FloatSinBool] = Field(default=None, ge=0.0, allow_inf_nan=False, validation_alias=AliasChoices("costo_diagnostico", "costoDiagnostico"))
    observaciones: Optional[str] = None
    aprobar_inmediatamente: Optional[bool] = Field(default=False, validation_alias=AliasChoices("aprobar_inmediatamente", "aprobarInmediatamente"))
    consumir_repuestos: Optional[bool] = Field(default=False, validation_alias=AliasChoices("consumir_repuestos", "consumirRepuestos"))
    items: Optional[List[ItemPresupuestoInput]] = None


class PresupuestoDecisionRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    decision: str  # "APROBADO_TOTAL", "APROBADO_PARCIAL", "RECHAZADO"
    items_aprobados_ids: Optional[List[int]] = Field(
        default=None, validation_alias=AliasChoices("items_aprobados_ids", "itemsAprobadosIds")
    )
    motivo: Optional[str] = None
    cobrar_solo_diagnostico: Optional[bool] = Field(
        default=False, validation_alias=AliasChoices("cobrar_solo_diagnostico", "cobrarSoloDiagnostico")
    )
    consumir_repuestos: Optional[bool] = Field(default=False, validation_alias=AliasChoices("consumir_repuestos", "consumirRepuestos"))


class BitacoraReparacionCreate(BaseModel):
    """Registro de horas trabajadas y fotos de la reparación (Proceso 7)."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id_registro: IntSinBool = Field(..., validation_alias=AliasChoices("id_registro", "idRegistro"))
    id_mecanico: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_mecanico", "idMecanico"))
    horas_trabajadas: FloatSinBool = Field(..., gt=0.0, allow_inf_nan=False, validation_alias=AliasChoices("horas_trabajadas", "horasTrabajadas"))
    descripcion_trabajo: str = Field(..., validation_alias=AliasChoices("descripcion_trabajo", "descripcionTrabajo"))
    fotos_evidencia: Optional[str] = Field(default=None, validation_alias=AliasChoices("fotos_evidencia", "fotosEvidencia"))
    repuestos_instalados: Optional[str] = Field(default=None, validation_alias=AliasChoices("repuestos_instalados", "repuestosInstalados"))


class DanoAdicionalCreate(BaseModel):
    """Reporte de nuevo daño detectado durante la reparación (Proceso 7.1)."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id_registro: IntSinBool = Field(..., validation_alias=AliasChoices("id_registro", "idRegistro"))
    id_mecanico: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_mecanico", "idMecanico"))
    descripcion: str
    fotos_evidencia: Optional[str] = Field(default=None, validation_alias=AliasChoices("fotos_evidencia", "fotosEvidencia"))
    repuesto_sugerido: Optional[str] = Field(default=None, validation_alias=AliasChoices("repuesto_sugerido", "repuestoSugerido"))
    id_producto: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_producto", "idProducto"))
    costo_estimado: Optional[FloatSinBool] = Field(default=0.0, ge=0.0, allow_inf_nan=False, validation_alias=AliasChoices("costo_estimado", "costoEstimado"))


class DanoAdicionalDecisionRequest(BaseModel):
    """Respuesta del cliente a daño adicional (Proceso 7.1)."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    aprobado: bool
    observaciones_cliente: Optional[str] = Field(default=None, validation_alias=AliasChoices("observaciones_cliente", "observacionesCliente"))
    consumir_repuestos: Optional[bool] = Field(default=False, validation_alias=AliasChoices("consumir_repuestos", "consumirRepuestos"))


class ControlCalidadCreate(BaseModel):
    """Inspección post-reparación y escaneo OBD2 (Procesos 8, 8.1 y 9)."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id_registro: IntSinBool = Field(..., validation_alias=AliasChoices("id_registro", "idRegistro"))
    id_revisor: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_revisor", "idRevisor"))
    paso_inspeccion: bool = Field(..., validation_alias=AliasChoices("paso_inspeccion", "pasoInspeccion"))
    escaner_utilizado: Optional[str] = Field(default=None, validation_alias=AliasChoices("escaner_utilizado", "escanerUtilizado"))
    codigos_dtc_detectados: Optional[str] = Field(default="Sin códigos de falla", validation_alias=AliasChoices("codigos_dtc_detectados", "codigosDtcDetectados"))
    consumir_repuestos: Optional[bool] = Field(default=False, validation_alias=AliasChoices("consumir_repuestos", "consumirRepuestos"))
    observaciones: Optional[str] = None
    motivo_devolucion: Optional[str] = Field(default=None, validation_alias=AliasChoices("motivo_devolucion", "motivoDevolucion"))


class EntregaVehiculoCreate(BaseModel):
    """Entrega formal del vehículo al cliente con validación de pago y firma (Proceso 15)."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id_registro: IntSinBool = Field(..., validation_alias=AliasChoices("id_registro", "idRegistro"))
    persona_recibe: str = Field(..., validation_alias=AliasChoices("persona_recibe", "personaRecibe"))
    cedula_recibe: Optional[str] = Field(default=None, validation_alias=AliasChoices("cedula_recibe", "cedulaRecibe"))
    firma_cliente_entrega: Optional[str] = Field(default=None, validation_alias=AliasChoices("firma_cliente_entrega", "firmaClienteEntrega", "firma"))
    kilometraje_salida: Optional[IntSinBool] = Field(default=None, ge=0, le=5_000_000, validation_alias=AliasChoices("kilometraje_salida", "kilometrajeSalida"))
    observaciones: Optional[str] = None
    id_usuario_entrega: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_usuario_entrega", "idUsuarioEntrega"))

    @field_validator("persona_recibe")
    @classmethod
    def _check_persona(cls, v: str) -> str:
        return validar_nombre_persona(v, "quien recibe") or ""

    @field_validator("cedula_recibe")
    @classmethod
    def _check_cedula(cls, v: Optional[str]) -> Optional[str]:
        return validar_cedula_ruc_ecuador(v, permitir_consumidor_final=False)


class BitacoraReparacionUpdate(BaseModel):
    """Edición de bitácora propia mientras la orden siga abierta."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    horas_trabajadas: Optional[FloatSinBool] = Field(default=None, gt=0.0, allow_inf_nan=False, validation_alias=AliasChoices("horas_trabajadas", "horasTrabajadas"))
    descripcion_trabajo: Optional[str] = Field(default=None, min_length=1, validation_alias=AliasChoices("descripcion_trabajo", "descripcionTrabajo"))
    fotos_evidencia: Optional[str] = Field(default=None, validation_alias=AliasChoices("fotos_evidencia", "fotosEvidencia"))
    repuestos_instalados: Optional[str] = Field(default=None, validation_alias=AliasChoices("repuestos_instalados", "repuestosInstalados"))


class DetalleOrdenItemInput(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id_producto: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_producto", "idProducto"))
    descripcion: str = Field(..., min_length=1)
    cantidad: IntSinBool = Field(default=1, ge=1)
    precio_unitario: FloatSinBool = Field(default=0.0, allow_inf_nan=False, validation_alias=AliasChoices("precio_unitario", "precioUnitario"))

    @model_validator(mode="after")
    def _validar_precio_descuento(self) -> "DetalleOrdenItemInput":
        desc = self.descripcion.strip()
        es_descuento = desc.upper().startswith("[DESC")
        if es_descuento:
            if self.id_producto is not None:
                raise ValueError("Un descuento no puede estar vinculado a un producto de inventario")
            if self.precio_unitario > 0:
                raise ValueError("El monto de un descuento no puede ser positivo")
        elif self.precio_unitario < 0:
            raise ValueError("El precio unitario no puede ser negativo salvo en descuentos")
        return self


class ReemplazarDetallesFacturaRequest(BaseModel):
    """P0-04: Reemplaza los ítems de detalle de una orden desde FacturaEditor.tsx."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    observaciones: Optional[str] = None
    detalles: List[DetalleOrdenItemInput] = []


class TrabajoSolicitadoCreate(BaseModel):
    """HU-15 / HU-17: Trabajo solicitado o adicional dentro de la orden."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    titulo: str = Field(..., min_length=1, max_length=200)
    descripcion: Optional[str] = Field(default=None, max_length=1000)
    tipo: Literal["SOLICITADO", "ADICIONAL", "DIAGNOSTICO"] = "SOLICITADO"
    orden_lista: Optional[IntSinBool] = Field(default=None, ge=1, validation_alias=AliasChoices("orden_lista", "ordenLista"))
    es_adicional: bool = Field(default=False, validation_alias=AliasChoices("es_adicional", "esAdicional"))
    horas_estimadas: Optional[FloatSinBool] = Field(default=None, gt=0.0, allow_inf_nan=False, validation_alias=AliasChoices("horas_estimadas", "horasEstimadas"))


class TrabajoSolicitadoUpdate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    titulo: Optional[str] = Field(default=None, min_length=1, max_length=200)
    descripcion: Optional[str] = Field(default=None, max_length=1000)
    tipo: Optional[Literal["SOLICITADO", "ADICIONAL", "DIAGNOSTICO"]] = None
    orden_lista: Optional[IntSinBool] = Field(default=None, ge=1, validation_alias=AliasChoices("orden_lista", "ordenLista"))
    estado: Optional[Literal["PENDIENTE", "EN_PROCESO", "COMPLETADO", "CANCELADO"]] = None
    es_adicional: Optional[bool] = Field(default=None, validation_alias=AliasChoices("es_adicional", "esAdicional"))
    horas_estimadas: Optional[FloatSinBool] = Field(default=None, gt=0.0, allow_inf_nan=False, validation_alias=AliasChoices("horas_estimadas", "horasEstimadas"))
    motivo_ajuste_estimacion: Optional[str] = Field(default=None, max_length=500, validation_alias=AliasChoices("motivo_ajuste_estimacion", "motivoAjusteEstimacion"))


class OrdenMecanicoCreate(BaseModel):
    """HU-16: Asignación de mecánico adicional o principal a una orden."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id_mecanico: IntSinBool = Field(..., ge=1, validation_alias=AliasChoices("id_mecanico", "idMecanico"))
    rol_orden: Literal["PRINCIPAL", "APOYO"] = Field(default="APOYO", validation_alias=AliasChoices("rol_orden", "rolOrden"))


class RecomendacionOrdenCreate(BaseModel):
    """HU-22: Recomendación técnica priorizada para el vehículo."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    prioridad: Literal["INFORMATIVA", "PREVENTIVA", "URGENTE"] = "PREVENTIVA"
    descripcion: str = Field(..., min_length=3, max_length=1000)


class EnlaceSeguimientoCreate(BaseModel):
    """HU-58: Generación de enlace privado temporal para seguimiento de orden."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    horas_vigencia: IntSinBool = Field(default=72, ge=1, le=720, validation_alias=AliasChoices("horas_vigencia", "horasVigencia"))





class RepuestoOrdenCreate(BaseModel):
    id_producto: IntSinBool = Field(gt=0)
    cantidad: IntSinBool = Field(gt=0)
    id_operacion: str = Field(min_length=1, max_length=100)


class CargoCobroCreate(BaseModel):
    """Cargo administrativo de cobro; nunca acredita un pago ni modifica inventario."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    descripcion: str = Field(..., min_length=3, max_length=200)
    monto: Decimal = Field(..., gt=0, max_digits=12, decimal_places=2)
    id_operacion: str = Field(..., min_length=8, max_length=100)
