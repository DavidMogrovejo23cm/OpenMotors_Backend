from app.core.access_scope import scoped_query
from typing import List, Optional, Any
from sqlalchemy.orm import Session
from sqlalchemy import func

from app.core.exceptions import EntityNotFoundError, BusinessValidationError, ConflictError, PermissionDeniedError
from app.modules.vehiculos.models import Vehiculo
from app.modules.mantenimiento.service import AlertaMantenimientoService
from app.shared.storage_service import storage_service


class VehiculoService:
    @staticmethod
    def listar_todas(db: Session) -> List[Vehiculo]:
        return scoped_query(db, Vehiculo).order_by(Vehiculo.id_vehiculo.asc()).all()

    @staticmethod
    def obtener_por_id(db: Session, id_vehiculo: int) -> Vehiculo:
        vehiculo = scoped_query(db, Vehiculo).filter(Vehiculo.id_vehiculo == id_vehiculo).first()
        if not vehiculo:
            raise EntityNotFoundError("Vehiculo", id_vehiculo)
        return vehiculo

    @staticmethod
    def obtener_por_placa(db: Session, placa: str) -> Optional[Vehiculo]:
        placa_norm = (placa or "").strip().upper()
        return scoped_query(db, Vehiculo).filter(func.upper(Vehiculo.placa) == placa_norm).first()

    @staticmethod
    def listar_por_usuario(db: Session, id_usuario: int) -> List[Vehiculo]:
        return scoped_query(db, Vehiculo).filter(Vehiculo.id_usuario == id_usuario).order_by(Vehiculo.id_vehiculo.asc()).all()

    @staticmethod
    def listar_por_cedula(db: Session, cedula: str) -> List[Vehiculo]:
        """Proceso 1: Búsqueda del vehículo por la cédula del cliente."""
        from app.modules.usuarios.models import Usuario
        ced_norm = (cedula or "").strip()
        return (
            scoped_query(db, Vehiculo)
            .join(Usuario, Vehiculo.id_usuario == Usuario.id_usuario)
            .filter(Usuario.cedula == ced_norm)
            .order_by(Vehiculo.id_vehiculo.asc())
            .all()
        )

    @staticmethod
    def crear(db: Session, payload: Any, *, confirmar: bool = True) -> Vehiculo:
        placa_norm = (payload.placa or "").strip().upper()
        if not placa_norm:
            raise BusinessValidationError("La placa es obligatoria")
        if not (payload.marca or "").strip() or not (payload.modelo or "").strip():
            raise BusinessValidationError("La marca y el modelo son obligatorios")
        actor = db.info.get("actor")
        id_propietario = payload.id_usuario
        # Defensa en profundidad: un cliente solo puede registrar vehículos en su propia cuenta
        if actor and not actor.roles.intersection({"ADMIN", "MECANICO"}):
            if id_propietario is not None and int(id_propietario) != actor.id_usuario:
                raise PermissionDeniedError("Solo puede registrar vehículos a su propia cuenta")
            id_propietario = actor.id_usuario

        from app.modules.usuarios.models import Usuario
        propietario = scoped_query(db, Usuario).filter_by(id_usuario=id_propietario).first()
        if not propietario:
            raise EntityNotFoundError("Propietario", id_propietario)
        if propietario.activo is False:
            raise BusinessValidationError("No se puede asociar un vehículo a una cuenta desactivada")
        if payload.kilometraje is not None and payload.kilometraje < 0:
            raise BusinessValidationError("El kilometraje no puede ser negativo")

        if db.query(Vehiculo.id_vehiculo).filter(func.upper(Vehiculo.placa) == placa_norm).first():
            raise ConflictError(f"La placa {placa_norm} ya está registrada")

        nueva = Vehiculo(
            placa=placa_norm,
            anio=payload.anio if payload.anio is not None else 2024,
            marca=(payload.marca or "").strip(),
            modelo=(payload.modelo or "").strip(),
            nombre_vehiculo=payload.nombre_vehiculo or f"{payload.marca} {payload.modelo}".strip(),
            tipo_vehiculo=payload.tipo_vehiculo or "Automóvil",
            kilometraje=payload.kilometraje if payload.kilometraje is not None else 0,
            cilindraje=payload.cilindraje if payload.cilindraje is not None else 1600,
            color=(payload.color or "").strip() or None if getattr(payload, "color", None) else None,
            vin=(payload.vin or "").strip().upper() or None if getattr(payload, "vin", None) else None,
            id_usuario=id_propietario,
            ruta_imagen_vehiculo=payload.ruta_imagen_vehiculo,
        )
        db.add(nueva)
        db.flush()
        db.refresh(nueva)

        # Inicializar mantenimientos preventivos con el kilometraje actual de ingreso
        AlertaMantenimientoService.inicializar_mantenimientos_vehiculo(
            db, nueva.id_vehiculo, nueva.cilindraje or 1600, nueva.kilometraje or 0,
            confirmar=confirmar,
        )
        return nueva

    @staticmethod
    def actualizar(db: Session, id_vehiculo: int, payload: Any) -> Vehiculo:
        vehiculo = VehiculoService.obtener_por_id(db, id_vehiculo)
        km_anterior = vehiculo.kilometraje or 0

        if payload.placa is not None:
            nueva_placa = payload.placa.strip().upper()
            if not nueva_placa:
                raise BusinessValidationError("La placa no puede estar vacía")
            if nueva_placa != vehiculo.placa.upper():
                choque = (
                    db.query(Vehiculo)
                    .filter(func.upper(Vehiculo.placa) == nueva_placa, Vehiculo.id_vehiculo != id_vehiculo)
                    .first()
                )
                if choque:
                    raise ConflictError(f"La placa {nueva_placa} ya está registrada en otro vehículo")
                vehiculo.placa = nueva_placa

        if payload.anio is not None:
            vehiculo.anio = payload.anio
        if payload.marca is not None:
            if not payload.marca.strip():
                raise BusinessValidationError("La marca no puede estar vacía")
            vehiculo.marca = payload.marca.strip()
        if payload.modelo is not None:
            if not payload.modelo.strip():
                raise BusinessValidationError("El modelo no puede estar vacío")
            vehiculo.modelo = payload.modelo.strip()
        if payload.nombre_vehiculo is not None:
            vehiculo.nombre_vehiculo = payload.nombre_vehiculo
        if payload.tipo_vehiculo is not None:
            vehiculo.tipo_vehiculo = payload.tipo_vehiculo
        if getattr(payload, "color", None) is not None:
            vehiculo.color = payload.color.strip() or None
        if getattr(payload, "vin", None) is not None:
            vehiculo.vin = payload.vin.strip().upper() or None
        if payload.kilometraje is not None:
            if payload.kilometraje < 0:
                raise BusinessValidationError("El kilometraje no puede ser negativo")
            if payload.kilometraje < km_anterior:
                if not getattr(payload, "confirmar_retroceso_km", False):
                    raise BusinessValidationError(
                        f"El kilometraje ingresado ({payload.kilometraje} km) es menor al actual ({km_anterior} km). "
                        "Confirme la corrección con confirmar_retroceso_km=true."
                    )
                from app.modules.sistema.auditoria import registrar_auditoria
                actor = db.info.get("actor")
                registrar_auditoria(
                    db,
                    actor.id_usuario if actor else None,
                    "VEHICULO_KM_CORREGIDO",
                    "Vehiculo",
                    vehiculo.id_vehiculo,
                    f"Kilometraje corregido de {km_anterior} a {payload.kilometraje} km. "
                    f"Motivo: {getattr(payload, 'motivo_retroceso_km', None) or 'Confirmado por usuario'}",
                )
            vehiculo.kilometraje = payload.kilometraje
        if payload.cilindraje is not None:
            vehiculo.cilindraje = payload.cilindraje
        if payload.id_usuario is not None:
            from app.modules.usuarios.models import Usuario
            nuevo_dueno = db.query(Usuario).filter(Usuario.id_usuario == payload.id_usuario).first()
            if not nuevo_dueno:
                raise EntityNotFoundError("Propietario", payload.id_usuario)
            if nuevo_dueno.activo is False:
                raise BusinessValidationError("No se puede asociar el vehículo a una cuenta desactivada")
            dueno_anterior = vehiculo.id_usuario
            vehiculo.id_usuario = payload.id_usuario
            if dueno_anterior != payload.id_usuario:
                from app.modules.sistema.auditoria import registrar_auditoria
                actor = db.info.get("actor")
                registrar_auditoria(
                    db,
                    actor.id_usuario if actor else None,
                    "VEHICULO_PROPIETARIO_ACTUALIZADO",
                    "Vehiculo",
                    vehiculo.id_vehiculo,
                    f"Vehículo {vehiculo.placa} reasignado de usuario #{dueno_anterior} a #{payload.id_usuario} ({nuevo_dueno.nombre_completo})",
                )

        if payload.ruta_imagen_vehiculo is not None:
            if (
                vehiculo.ruta_imagen_vehiculo
                and vehiculo.ruta_imagen_vehiculo != payload.ruta_imagen_vehiculo
            ):
                storage_service.delete_file(vehiculo.ruta_imagen_vehiculo)
            vehiculo.ruta_imagen_vehiculo = payload.ruta_imagen_vehiculo

        db.commit()
        db.expire(vehiculo, ["usuario"])
        db.refresh(vehiculo)

        # Si cambió el kilometraje, verificar alertas de mantenimiento
        if payload.kilometraje is not None and payload.kilometraje != km_anterior:
            AlertaMantenimientoService.verificar_y_enviar_alertas(db, vehiculo)

        return vehiculo

    @staticmethod
    def eliminar(db: Session, id_vehiculo: int) -> None:
        vehiculo = VehiculoService.obtener_por_id(db, id_vehiculo)
        if vehiculo.ruta_imagen_vehiculo and "supabase.co" in vehiculo.ruta_imagen_vehiculo:
            storage_service.delete_file(vehiculo.ruta_imagen_vehiculo)
        db.delete(vehiculo)
        db.commit()

