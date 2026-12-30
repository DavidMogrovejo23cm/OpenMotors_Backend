from typing import Optional, List, Any
from pydantic import BaseModel, ConfigDict, Field, AliasChoices, field_validator

from app.core.validaciones_ec import (
    FloatSinBool,
    IntSinBool,
    validar_cedula_ruc_ecuador,
    validar_celular_ecuador,
    validar_codigo_barras,
    validar_correo_estricto,
    validar_nombre_persona,
)


class CategoriaCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    nombre: str = Field(..., min_length=1, max_length=100)
    descripcion: Optional[str] = Field(default=None, max_length=255)

    @field_validator("nombre")
    @classmethod
    def _nombre_no_vacio(cls, v: str) -> str:
        limpio = (v or "").strip()
        if not limpio:
            raise ValueError("El nombre de la categoría es obligatorio")
        return limpio


class ProductoCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    codigo_barras: Optional[str] = Field(default=None, max_length=100, validation_alias=AliasChoices("codigo_barras", "codigoBarras"))
    codigo_proveedor: Optional[str] = Field(default="", max_length=50, validation_alias=AliasChoices("codigo_proveedor", "codigoProveedor"))
    codigo_distribuidor: Optional[str] = Field(default="", max_length=50, validation_alias=AliasChoices("codigo_distribuidor", "codigoDistribuidor"))
    codigo_personal: str = Field(..., min_length=1, max_length=50, validation_alias=AliasChoices("codigo_personal", "codigoPersonal"))
    nombre: str = Field(..., min_length=1, max_length=150)
    marca: Optional[str] = Field(default="Genérico", max_length=100)
    proveedor: Optional[str] = Field(default=None, max_length=150)
    descripcion: str = Field(default="", max_length=500)
    unidad_medida: str = Field(default="UNIDAD", min_length=1, max_length=30, validation_alias=AliasChoices("unidad_medida", "unidadMedida"))
    activo: bool = True
    costo: FloatSinBool = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    pvp: FloatSinBool = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    stock: IntSinBool = Field(default=0, ge=0)
    stock_minimo: Optional[IntSinBool] = Field(default=2, ge=0, validation_alias=AliasChoices("stock_minimo", "stockMinimo"))
    duracion_estimada_km: Optional[IntSinBool] = Field(default=None, ge=0, validation_alias=AliasChoices("duracion_estimada_km", "duracionEstimadaKm"))
    ubicacion_bodega: Optional[str] = Field(default=None, max_length=100, validation_alias=AliasChoices("ubicacion_bodega", "ubicacionBodega"))
    id_categoria: IntSinBool = Field(..., ge=1, validation_alias=AliasChoices("id_categoria", "idCategoria"))
    ruta_imagenproductos: Optional[str] = Field(
        default=None, max_length=500, validation_alias=AliasChoices("ruta_imagenproductos", "rutaImagenProductos")
    )
    numero_factura_proveedor: Optional[str] = Field(
        default=None,
        max_length=100,
        validation_alias=AliasChoices("numero_factura_proveedor", "numeroFacturaProveedor", "factura"),
    )
    comprobante_url: Optional[str] = Field(
        default=None,
        max_length=500,
        validation_alias=AliasChoices("comprobante_url", "comprobanteUrl", "fotoFactura"),
    )
    exigir_factura: bool = Field(
        default=False,
        validation_alias=AliasChoices("exigir_factura", "exigirFactura"),
    )

    @field_validator("codigo_barras")
    @classmethod
    def _check_barcode(cls, v: Optional[str]) -> Optional[str]:
        return validar_codigo_barras(v)

    @field_validator("nombre", "codigo_personal", "unidad_medida")
    @classmethod
    def _texto_obligatorio(cls, v: str) -> str:
        limpio = (v or "").strip()
        if not limpio:
            raise ValueError("El campo no puede estar vacío")
        return limpio


class ProductoUpdate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    codigo_barras: Optional[str] = Field(default=None, max_length=100, validation_alias=AliasChoices("codigo_barras", "codigoBarras"))
    codigo_proveedor: Optional[str] = Field(default=None, max_length=50, validation_alias=AliasChoices("codigo_proveedor", "codigoProveedor"))
    codigo_distribuidor: Optional[str] = Field(default=None, max_length=50, validation_alias=AliasChoices("codigo_distribuidor", "codigoDistribuidor"))
    codigo_personal: Optional[str] = Field(default=None, max_length=50, validation_alias=AliasChoices("codigo_personal", "codigoPersonal"))
    nombre: Optional[str] = Field(default=None, max_length=150)
    marca: Optional[str] = Field(default=None, max_length=100)
    proveedor: Optional[str] = Field(default=None, max_length=150)
    descripcion: Optional[str] = Field(default=None, max_length=500)
    unidad_medida: Optional[str] = Field(default=None, max_length=30, validation_alias=AliasChoices("unidad_medida", "unidadMedida"))
    activo: Optional[bool] = None
    costo: Optional[FloatSinBool] = Field(default=None, ge=0.0, allow_inf_nan=False)
    pvp: Optional[FloatSinBool] = Field(default=None, ge=0.0, allow_inf_nan=False)
    stock: Optional[IntSinBool] = Field(default=None, ge=0)
    stock_minimo: Optional[IntSinBool] = Field(default=None, ge=0, validation_alias=AliasChoices("stock_minimo", "stockMinimo"))
    duracion_estimada_km: Optional[IntSinBool] = Field(default=None, ge=0, validation_alias=AliasChoices("duracion_estimada_km", "duracionEstimadaKm"))
    ubicacion_bodega: Optional[str] = Field(default=None, max_length=100, validation_alias=AliasChoices("ubicacion_bodega", "ubicacionBodega"))
    id_categoria: Optional[IntSinBool] = Field(default=None, ge=1, validation_alias=AliasChoices("id_categoria", "idCategoria"))
    ruta_imagenproductos: Optional[str] = Field(
        default=None, max_length=500, validation_alias=AliasChoices("ruta_imagenproductos", "rutaImagenProductos")
    )

    @field_validator("codigo_barras")
    @classmethod
    def _check_barcode(cls, v: Optional[str]) -> Optional[str]:
        return validar_codigo_barras(v)

    @field_validator("nombre", "codigo_personal", "unidad_medida")
    @classmethod
    def _texto_no_vacio_si_viene(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        limpio = v.strip()
        if not limpio:
            raise ValueError("El campo no puede quedar vacío")
        return limpio


class ProductoEstadoUpdate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    activo: bool


class VentaDirectaItemRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id_producto: IntSinBool = Field(..., ge=1, validation_alias=AliasChoices("id_producto", "idProducto"))
    cantidad: IntSinBool = Field(..., ge=1, le=100000)
    precio_unitario: Optional[FloatSinBool] = Field(
        default=None, ge=0.0, allow_inf_nan=False,
        validation_alias=AliasChoices("precio_unitario", "precioUnitario", "pvp"),
    )


class VentaDirectaClienteRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    tipo: Optional[str] = None
    nombre: Optional[str] = None
    cedula: Optional[str] = None
    telefono: Optional[str] = None
    correo: Optional[str] = None
    direccion: Optional[str] = None

    @field_validator("nombre")
    @classmethod
    def _check_nombre(cls, v: Optional[str]) -> Optional[str]:
        if v is None or not v.strip():
            return None
        return validar_nombre_persona(v, "nombre")

    @field_validator("cedula")
    @classmethod
    def _check_cedula(cls, v: Optional[str]) -> Optional[str]:
        return validar_cedula_ruc_ecuador(v, permitir_consumidor_final=True)

    @field_validator("telefono")
    @classmethod
    def _check_telefono(cls, v: Optional[str]) -> Optional[str]:
        return validar_celular_ecuador(v, permitir_fijo=True)

    @field_validator("correo")
    @classmethod
    def _check_correo(cls, v: Optional[str]) -> Optional[str]:
        if v is None or not v.strip():
            return None
        return validar_correo_estricto(v)


class VentaDirectaRequest(BaseModel):
    """Contrato unificado de venta de mostrador (multi-ítem + retrocompatible 1-ítem)."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    items: Optional[List[VentaDirectaItemRequest]] = None
    id_producto: Optional[IntSinBool] = Field(default=None, ge=1, validation_alias=AliasChoices("id_producto", "idProducto"))
    cantidad: Optional[IntSinBool] = Field(default=1, ge=1)
    precio_unitario: Optional[FloatSinBool] = Field(
        default=None, ge=0.0, allow_inf_nan=False,
        validation_alias=AliasChoices("precio_unitario", "precioUnitario", "pvp"),
    )
    cliente: Optional[VentaDirectaClienteRequest] = None
    cliente_nombre: Optional[str] = Field(default=None, validation_alias=AliasChoices("cliente_nombre", "clienteNombre"))
    cliente_cedula: Optional[str] = Field(default=None, validation_alias=AliasChoices("cliente_cedula", "clienteCedula"))
    cliente_telefono: Optional[str] = Field(default=None, validation_alias=AliasChoices("cliente_telefono", "clienteTelefono"))
    cliente_correo: Optional[str] = Field(default=None, validation_alias=AliasChoices("cliente_correo", "clienteCorreo"))
    cliente_direccion: Optional[str] = Field(default=None, validation_alias=AliasChoices("cliente_direccion", "clienteDireccion"))
    cliente_tipo: Optional[str] = Field(default=None, validation_alias=AliasChoices("cliente_tipo", "clienteTipo"))
    id_usuario: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_usuario", "idUsuario"))
    metodo_pago: Optional[str] = Field(
        default=None, max_length=30,
        validation_alias=AliasChoices("metodo_pago", "metodoPago", "metodo"),
    )
    referencia_pago: Optional[str] = Field(
        default=None, max_length=100,
        validation_alias=AliasChoices("referencia_pago", "referenciaPago", "numero_referencia", "referencia"),
    )
    id_operacion: Optional[str] = Field(
        default=None, min_length=1, max_length=100,
        validation_alias=AliasChoices("id_operacion", "idOperacion"),
    )

    @field_validator("cliente_nombre")
    @classmethod
    def _check_cliente_nombre(cls, v: Optional[str]) -> Optional[str]:
        if v is None or not v.strip():
            return None
        return validar_nombre_persona(v, "cliente_nombre")

    @field_validator("cliente_cedula")
    @classmethod
    def _check_cliente_cedula(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        limpio = v.strip()
        if not limpio:
            return None
        if limpio.isdigit():
            if len(limpio) not in (10, 13):
                raise ValueError("La cédula ecuatoriana debe tener 10 dígitos (o 13 si es RUC)")
            if len(set(limpio)) <= 1 and limpio not in ("9999999999", "9999999999999"):
                raise ValueError("El número de cédula/RUC ingresado no es válido")
            return limpio
        return validar_cedula_ruc_ecuador(limpio, permitir_consumidor_final=True)

    @field_validator("cliente_telefono")
    @classmethod
    def _check_cliente_telefono(cls, v: Optional[str]) -> Optional[str]:
        return validar_celular_ecuador(v, permitir_fijo=True)

    @field_validator("cliente_correo")
    @classmethod
    def _check_cliente_correo(cls, v: Optional[str]) -> Optional[str]:
        if v is None or not v.strip():
            return None
        return validar_correo_estricto(v)

    @field_validator("metodo_pago")
    @classmethod
    def _metodo_pago_valido(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        limpio = v.strip().upper()
        if not limpio:
            return None
        if limpio not in ("EFECTIVO", "TRANSFERENCIA", "TARJETA", "OTRO"):
            raise ValueError("El método de pago debe ser EFECTIVO, TRANSFERENCIA, TARJETA u OTRO")
        return limpio


class ItemComprobanteVenta(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    nombre: str = Field(..., min_length=1, validation_alias=AliasChoices("nombre", "nombreProducto", "nombre_producto"))
    cantidad: IntSinBool = Field(default=1, ge=1)
    precio_unitario: FloatSinBool = Field(
        default=0.0, ge=0.0, allow_inf_nan=False,
        validation_alias=AliasChoices("precio_unitario", "precioUnitario", "pvp"),
    )
    subtotal: FloatSinBool = Field(default=0.0, ge=0.0, allow_inf_nan=False)


class ComprobanteVentaRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    correo: str
    nombre_cliente: Optional[str] = Field(default="Consumidor Final", validation_alias=AliasChoices("nombre_cliente", "nombreCliente"))
    cedula: Optional[str] = None
    telefono: Optional[str] = None
    direccion: Optional[str] = None
    id_factura: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_factura", "idFactura"))
    referencia: Optional[str] = None
    fecha: Optional[str] = None
    cliente: Optional[dict[str, Any]] = None
    items: List[ItemComprobanteVenta] = []
    total: FloatSinBool = Field(default=0.0, ge=0.0, allow_inf_nan=False)


class ContactoProveedorRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    nombre: Optional[str] = None
    telefono: Optional[str] = None
    email: Optional[str] = None
    producto: Optional[str] = None

    @field_validator("telefono")
    @classmethod
    def _check_tel(cls, v: Optional[str]) -> Optional[str]:
        return validar_celular_ecuador(v, permitir_fijo=True)

    @field_validator("email")
    @classmethod
    def _check_email(cls, v: Optional[str]) -> Optional[str]:
        if v is None or not v.strip():
            return None
        return validar_correo_estricto(v)


class EscaneoEntradaRequest(BaseModel):
    """Solicitud de ingreso a bodega (manual o escaneo) con motivo obligatorio e idempotencia."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id_registro: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_registro", "idRegistro"))
    id_operacion: Optional[str] = Field(default=None, min_length=1, max_length=100, validation_alias=AliasChoices("id_operacion", "idOperacion"))
    codigo_barras: str = Field(..., min_length=1, max_length=100, validation_alias=AliasChoices("codigo_barras", "codigoBarras", "codigo"))
    cantidad: IntSinBool = Field(default=1, ge=1, le=100000)
    costo_unitario: Optional[FloatSinBool] = Field(default=None, ge=0.0, allow_inf_nan=False, validation_alias=AliasChoices("costo_unitario", "costoUnitario", "costo"))
    precio_venta: Optional[FloatSinBool] = Field(default=None, ge=0.0, allow_inf_nan=False, validation_alias=AliasChoices("precio_venta", "precioVenta", "pvp"))
    numero_factura_proveedor: Optional[str] = Field(default=None, validation_alias=AliasChoices("numero_factura_proveedor", "numeroFacturaProveedor", "factura"))
    comprobante_url: Optional[str] = Field(default=None, validation_alias=AliasChoices("comprobante_url", "comprobanteUrl", "fotoFactura"))
    exigir_factura: bool = Field(default=False, validation_alias=AliasChoices("exigir_factura", "exigirFactura"))
    proveedor: Optional[str] = None
    origen: Optional[str] = "COMPRA_PROVEEDOR"
    id_usuario: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_usuario", "idUsuario"))
    motivo: str = Field(..., min_length=2, max_length=500)
    registrar_gasto: bool = Field(default=False, validation_alias=AliasChoices("registrar_gasto", "registrarGasto"))
    crear_si_no_existe: Optional[bool] = Field(default=False, validation_alias=AliasChoices("crear_si_no_existe", "crearSiNoExiste"))
    nombre: Optional[str] = None
    marca: Optional[str] = "Genérico"
    unidad_medida: Optional[str] = Field(default="UNIDAD", validation_alias=AliasChoices("unidad_medida", "unidadMedida"))
    id_categoria: Optional[IntSinBool] = Field(default=None, ge=1, validation_alias=AliasChoices("id_categoria", "idCategoria"))
    stock_minimo: Optional[IntSinBool] = Field(default=2, ge=0, validation_alias=AliasChoices("stock_minimo", "stockMinimo"))
    duracion_estimada_km: Optional[IntSinBool] = Field(default=None, ge=0, validation_alias=AliasChoices("duracion_estimada_km", "duracionEstimadaKm"))

    @field_validator("motivo", "codigo_barras")
    @classmethod
    def _no_vacio(cls, v: str) -> str:
        limpio = (v or "").strip()
        if not limpio:
            raise ValueError("El campo es obligatorio")
        return limpio


class EscaneoSalidaRequest(BaseModel):
    """Solicitud de salida/despacho de bodega con motivo obligatorio e idempotencia."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id_operacion: Optional[str] = Field(default=None, min_length=1, max_length=100, validation_alias=AliasChoices("id_operacion", "idOperacion"))
    codigo_barras: str = Field(..., min_length=1, max_length=100, validation_alias=AliasChoices("codigo_barras", "codigoBarras", "codigo"))
    cantidad: IntSinBool = Field(default=1, ge=1, le=100000)
    id_registro: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_registro", "idRegistro"))
    id_usuario: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_usuario", "idUsuario"))
    origen: Optional[str] = "TALLER_ORDEN"
    motivo: str = Field(..., min_length=2, max_length=500)

    @field_validator("motivo", "codigo_barras")
    @classmethod
    def _no_vacio(cls, v: str) -> str:
        limpio = (v or "").strip()
        if not limpio:
            raise ValueError("El campo es obligatorio")
        return limpio


class AjusteInventarioRequest(BaseModel):
    """Ajuste administrativo explícito, autorizado y auditado de inventario (HU-27 / HU-30 / HU-33)."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id_producto: Optional[IntSinBool] = Field(default=None, ge=1, validation_alias=AliasChoices("id_producto", "idProducto"))
    codigo_barras: Optional[str] = Field(default=None, max_length=100, validation_alias=AliasChoices("codigo_barras", "codigoBarras", "codigo"))
    cantidad_delta: Optional[IntSinBool] = Field(default=None, ge=-100000, le=100000, validation_alias=AliasChoices("cantidad_delta", "cantidadDelta", "delta"))
    nuevo_stock: Optional[IntSinBool] = Field(default=None, ge=0, le=1000000, validation_alias=AliasChoices("nuevo_stock", "nuevoStock", "stock_nuevo", "stockNuevo"))
    motivo: str = Field(..., min_length=3, max_length=500)
    id_operacion: Optional[str] = Field(default=None, min_length=1, max_length=100, validation_alias=AliasChoices("id_operacion", "idOperacion"))

    @field_validator("motivo")
    @classmethod
    def _motivo_valido(cls, v: str) -> str:
        limpio = (v or "").strip()
        if len(limpio) < 3:
            raise ValueError("El motivo del ajuste debe tener al menos 3 caracteres")
        return limpio


class ReservaRepuestoCreate(BaseModel):
    """Reserva individual de un repuesto para una orden (Proceso 6 / Inv-4)."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id_registro: IntSinBool = Field(..., validation_alias=AliasChoices("id_registro", "idRegistro"))
    id_producto: IntSinBool = Field(..., validation_alias=AliasChoices("id_producto", "idProducto"))
    cantidad: IntSinBool = Field(default=1, ge=1, le=100000)
    id_presupuesto: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_presupuesto", "idPresupuesto"))
    id_item_presupuesto: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_item_presupuesto", "idItemPresupuesto"))
    id_usuario: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_usuario", "idUsuario"))
    id_operacion: Optional[str] = Field(default=None, min_length=1, max_length=100, validation_alias=AliasChoices("id_operacion", "idOperacion"))


class ReservaPresupuestoRequest(BaseModel):
    """Reserva todos los repuestos aprobados de un presupuesto para la orden (Proceso 6)."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id_presupuesto: IntSinBool = Field(..., validation_alias=AliasChoices("id_presupuesto", "idPresupuesto"))
    id_registro: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_registro", "idRegistro"))
    id_usuario: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_usuario", "idUsuario"))


class AsignarMecanicoRequest(BaseModel):
    """Asignación de mecánico a la orden de trabajo (Proceso 6 / HU-16)."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    id_mecanico: IntSinBool = Field(..., validation_alias=AliasChoices("id_mecanico", "idMecanico", "id_encargado", "idEncargado"))
    rol_orden: str = Field(default="PRINCIPAL", validation_alias=AliasChoices("rol_orden", "rolOrden"))
    observaciones: Optional[str] = None
    fecha_entrega_estimada: Optional[str] = Field(default=None, validation_alias=AliasChoices("fecha_entrega_estimada", "fechaEntregaEstimada"))


class LiberarReservaRequest(BaseModel):
    """Liberación de unidades reservadas (Proceso Inv-5.1)."""
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    motivo: Optional[str] = None
    id_usuario: Optional[IntSinBool] = Field(default=None, validation_alias=AliasChoices("id_usuario", "idUsuario"))
