from typing import Optional
from pydantic import BaseModel, ConfigDict, Field, AliasChoices
from app.core.validaciones_ec import FloatSinBool, IntSinBool


class FacturaCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id_usuario: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_usuario", "idUsuario"))
    costo_total: FloatSinBool = Field(default=0.0, ge=0.0, allow_inf_nan=False, validation_alias=AliasChoices("costo_total", "costoTotal"))
    cliente_nombre: Optional[str] = Field(default=None, validation_alias=AliasChoices("cliente_nombre", "clienteNombre"))
    cliente_cedula: Optional[str] = Field(default=None, validation_alias=AliasChoices("cliente_cedula", "clienteCedula"))
    cliente_telefono: Optional[str] = Field(default=None, validation_alias=AliasChoices("cliente_telefono", "clienteTelefono"))
    cliente_correo: Optional[str] = Field(default=None, validation_alias=AliasChoices("cliente_correo", "clienteCorreo"))
    cliente_direccion: Optional[str] = Field(default=None, validation_alias=AliasChoices("cliente_direccion", "clienteDireccion"))
    cliente_tipo: Optional[str] = Field(default="SISTEMA", validation_alias=AliasChoices("cliente_tipo", "clienteTipo"))
    origen_venta: Optional[str] = Field(default="TALLER", validation_alias=AliasChoices("origen_venta", "origenVenta"))


class FacturaUpdate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id_usuario: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_usuario", "idUsuario"))
    costo_total: Optional[FloatSinBool] = Field(default=None, ge=0.0, allow_inf_nan=False, validation_alias=AliasChoices("costo_total", "costoTotal"))
    cliente_nombre: Optional[str] = Field(default=None, validation_alias=AliasChoices("cliente_nombre", "clienteNombre"))
    cliente_cedula: Optional[str] = Field(default=None, validation_alias=AliasChoices("cliente_cedula", "clienteCedula"))
    cliente_telefono: Optional[str] = Field(default=None, validation_alias=AliasChoices("cliente_telefono", "clienteTelefono"))
    cliente_correo: Optional[str] = Field(default=None, validation_alias=AliasChoices("cliente_correo", "clienteCorreo"))
    cliente_direccion: Optional[str] = Field(default=None, validation_alias=AliasChoices("cliente_direccion", "clienteDireccion"))
    cliente_tipo: Optional[str] = Field(default=None, validation_alias=AliasChoices("cliente_tipo", "clienteTipo"))
    origen_venta: Optional[str] = Field(default=None, validation_alias=AliasChoices("origen_venta", "origenVenta"))


class DetalleFacturaCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id_factura: IntSinBool = Field(..., validation_alias=AliasChoices("id_factura", "idFactura"))
    id_producto: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_producto", "idProducto"))
    descripcion: Optional[str] = None
    cantidad: IntSinBool = Field(default=1, ge=1)
    precio_unitario: Optional[FloatSinBool] = Field(default=None, ge=0.0, allow_inf_nan=False, validation_alias=AliasChoices("precio_unitario", "precioUnitario"))
    subtotal: Optional[FloatSinBool] = Field(default=None, ge=0.0, allow_inf_nan=False)


class PrepararCobroRequest(BaseModel):
    """Preparar la liquidación previa al cobro (Proceso 10 / Fin-1)."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id_registro: IntSinBool = Field(..., validation_alias=AliasChoices("id_registro", "idRegistro"))
    descuento: Optional[FloatSinBool] = Field(default=None, ge=0.0, allow_inf_nan=False)
    tarifa_hora_mecanico: Optional[FloatSinBool] = Field(default=10.0, ge=0.0, allow_inf_nan=False, validation_alias=AliasChoices("tarifa_hora_mecanico", "tarifaHoraMecanico"))
    observaciones: Optional[str] = None


class ConfirmarPagoRequest(BaseModel):
    """Registro y confirmación del pago para emisión de Nota de Venta (Procesos 11, 11.1 y 12)."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    metodo_pago: str = Field(..., min_length=1, validation_alias=AliasChoices("metodo_pago", "metodoPago"))  # EFECTIVO, TRANSFERENCIA, TARJETA
    monto_recibido: FloatSinBool = Field(..., gt=0.0, allow_inf_nan=False, validation_alias=AliasChoices("monto_recibido", "montoRecibido", "monto"))
    numero_referencia: Optional[str] = Field(default=None, max_length=100, validation_alias=AliasChoices("numero_referencia", "numeroReferencia"))
    comprobante_url: Optional[str] = Field(default=None, validation_alias=AliasChoices("comprobante_url", "comprobanteUrl"))
    id_usuario_cajero: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_usuario_cajero", "idUsuarioCajero"))
    id_operacion: Optional[str] = Field(default=None, min_length=1, max_length=100)


