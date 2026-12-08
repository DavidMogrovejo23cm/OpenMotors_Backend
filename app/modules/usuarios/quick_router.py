from app.core.access_scope import scoped_query
import secrets
from typing import Optional
from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, ConfigDict, Field, AliasChoices, ValidationError, model_validator
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.validaciones_ec import IntSinBool
from app.core.exceptions import BusinessValidationError, ConflictError
from app.modules.usuarios.models import Usuario
from app.modules.usuarios.schemas import UsuarioCreate
from app.modules.usuarios.service import UsuarioService
from app.modules.vehiculos.models import Vehiculo
from app.modules.vehiculos.schemas import VehiculoCreate
from app.modules.vehiculos.service import VehiculoService

quick_accounts_router = APIRouter(prefix="/api/quick-accounts", tags=["Cuentas Rápidas"])


class QuickAccountCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    nombre_completo: str = Field(..., validation_alias=AliasChoices("nombre_completo", "nombreCompleto"))
    correo: str
    telefono: Optional[str] = None
    cedula: Optional[str] = None
    placa: str
    marca: str
    modelo: str
    anio: IntSinBool = 2024
    kilometraje: Optional[IntSinBool] = 0
    cilindraje: Optional[IntSinBool] = 1600

    @model_validator(mode="after")
    def validar_datos_completos(self):
        # Validar ambos registros antes de realizar cualquier escritura.
        cliente = UsuarioCreate(
            nombre_completo=self.nombre_completo, correo=self.correo,
            telefono=self.telefono, cedula=self.cedula, contrasena="ValidacionInterna123!",
        )
        vehiculo = VehiculoCreate(
            placa=self.placa, marca=self.marca, modelo=self.modelo, anio=self.anio,
            kilometraje=self.kilometraje, cilindraje=self.cilindraje, id_usuario=1,
        )
        for campo in ("nombre_completo", "correo", "telefono", "cedula"):
            setattr(self, campo, getattr(cliente, campo))
        for campo in ("placa", "marca", "modelo", "anio", "kilometraje", "cilindraje"):
            setattr(self, campo, getattr(vehiculo, campo))
        return self


@quick_accounts_router.post("/create", status_code=status.HTTP_201_CREATED)
def crear_cuenta_rapida(payload: QuickAccountCreate, db: Session = Depends(get_db)):
    """Crea o vincula rápidamente un cliente y su vehículo en recepción."""
    correo_limpio = payload.correo.strip().lower()
    placa_limpia = payload.placa.strip().upper()
    if not all(str(value or "").strip() for value in (
        payload.nombre_completo, payload.correo, payload.placa, payload.marca, payload.modelo,
    )):
        raise BusinessValidationError("Complete nombre, correo, placa, marca y modelo")
    if payload.kilometraje is not None and payload.kilometraje < 0:
        raise BusinessValidationError("El kilometraje no puede ser negativo")

    # Buscar usuario existente por correo o cédula
    usuario = scoped_query(db, Usuario).filter(Usuario.correo == correo_limpio).first()
    if not usuario and payload.cedula:
        usuario = scoped_query(db, Usuario).filter(Usuario.cedula == payload.cedula.strip()).first()

    vehiculo = VehiculoService.obtener_por_placa(db, placa_limpia)
    if vehiculo and (not usuario or vehiculo.id_usuario != usuario.id_usuario):
        raise ConflictError("La placa ya está asociada a otro propietario; revise los datos del cliente")

    usuario_nuevo = usuario is None
    if usuario_nuevo:
        username_candidato = UsuarioService.generar_nombre_usuario_unico(db, payload.nombre_completo)
        contrasena_temporal = f"Om9a{secrets.token_hex(6)}!"

        try:
            nuevo_user_data = UsuarioCreate(
                nombre_completo=payload.nombre_completo,
                nombre_usuario=username_candidato,
                correo=correo_limpio,
                contrasena=contrasena_temporal,
                telefono=payload.telefono,
                cedula=payload.cedula,
                ciudad="Quito",
                pais="Ecuador",
                descripcion="Cliente registrado vía Quick Account en taller",
            )
        except ValidationError as exc:
            primer_error = exc.errors()[0].get("msg", "Datos del cliente inválidos") if exc.errors() else "Datos del cliente inválidos"
            raise BusinessValidationError(primer_error.replace("Value error, ", ""))
        usuario = UsuarioService.registrar(db, nuevo_user_data, asignar_rol_cliente=True, confirmar=False)

    # Buscar o crear vehículo
    if not vehiculo:
        try:
            vehiculo_in = VehiculoCreate(
                placa=placa_limpia,
                marca=payload.marca,
                modelo=payload.modelo,
                anio=payload.anio,
                kilometraje=payload.kilometraje or 0,
                cilindraje=payload.cilindraje if payload.cilindraje is not None else 1600,
                id_usuario=usuario.id_usuario,
                nombre_vehiculo=f"{payload.marca} {payload.modelo}",
            )
        except ValidationError as exc:
            primer_error = exc.errors()[0].get("msg", "Datos del vehículo inválidos") if exc.errors() else "Datos del vehículo inválidos"
            raise BusinessValidationError(primer_error.replace("Value error, ", ""))
        vehiculo = VehiculoService.crear(db, vehiculo_in, confirmar=False)

    db.commit()
    if usuario_nuevo:
        UsuarioService.enviar_bienvenida(usuario)
    v_dict = vehiculo.to_dict()
    return {
        "usuario": usuario.to_dict(include_roles=True),
        "carro": v_dict,
        "vehiculo": v_dict,
    }
