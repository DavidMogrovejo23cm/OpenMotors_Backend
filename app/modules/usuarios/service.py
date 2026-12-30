from app.core.access_scope import scoped_query
import re
import secrets
import unicodedata
import uuid
import logging
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Dict, Any
from sqlalchemy.orm import Session
from sqlalchemy import func

from app.core.exceptions import EntityNotFoundError, BusinessValidationError, ConflictError, PermissionDeniedError
from app.core.security import hash_password, verify_password, create_access_token
from app.modules.usuarios.models import Usuario, RecuperacionContrasena, TokenRevocado
from app.modules.roles.models import Rol, UsuarioRol
from app.modules.sistema.auditoria import registrar_auditoria
from app.shared.email_service import email_service
from app.shared.storage_service import storage_service

logger = logging.getLogger("openauto.usuarios")


class UsuarioService:
    @staticmethod
    def generar_usuario_base(nombre_completo: str) -> str:
        """Genera un nombre de usuario limpio (nombre.apellido) a partir de nombre y apellido."""
        texto = (nombre_completo or "").strip()
        if not texto:
            return "usuario"
        # Normalizar tildes y ñ -> n
        sin_tildes = "".join(
            ch for ch in unicodedata.normalize("NFKD", texto) if not unicodedata.combining(ch)
        ).lower()
        palabras = [re.sub(r"[^a-z0-9]", "", p) for p in sin_tildes.split()]
        palabras = [p for p in palabras if p]
        if not palabras:
            return "usuario"
        if len(palabras) == 1:
            base = palabras[0][:24]
        elif len(palabras) == 2:
            base = f"{palabras[0]}.{palabras[1]}"[:24]
        else:
            # Con 3 o más palabras: primer nombre + penúltima o última palabra (primer apellido típico: ej. Juan Carlos Pérez Gómez -> juan.perez)
            apellido = palabras[2] if len(palabras) >= 4 else palabras[-1]
            base = f"{palabras[0]}.{apellido}"[:24]
        base = base.strip(".")
        if len(base) < 3:
            base = (base + "usr")[:3]
        return base

    @staticmethod
    def generar_nombre_usuario_unico(
        db: Session,
        nombre_completo: str,
        excluir_id: Optional[int] = None,
    ) -> str:
        """Garantiza unicidad en BD para un nombre de usuario generado automáticamente."""
        base = UsuarioService.generar_usuario_base(nombre_completo)
        candidato = base
        sufijo = 2
        while True:
            q = db.query(Usuario).filter(func.lower(Usuario.nombre_usuario) == candidato.lower())
            if excluir_id is not None:
                q = q.filter(Usuario.id_usuario != excluir_id)
            if not q.first():
                return candidato
            candidato = f"{base[:20]}{sufijo}"
            sufijo += 1

    @staticmethod
    def listar_todos(db: Session) -> List[Usuario]:
        return scoped_query(db, Usuario).order_by(Usuario.id_usuario.asc()).all()

    @staticmethod
    def obtener_por_id(db: Session, id_usuario: int) -> Usuario:
        usuario = scoped_query(db, Usuario).filter(Usuario.id_usuario == id_usuario).first()
        if not usuario:
            raise EntityNotFoundError("Usuario", id_usuario)
        return usuario

    @staticmethod
    def registrar(db: Session, payload: Any, asignar_rol_cliente: bool = True, *, confirmar: bool = True) -> Usuario:
        correo_norm = (payload.correo or "").strip().lower()
        nombre_limpio = (payload.nombre_completo or "").strip()
        username_raw = (payload.nombre_usuario or "").strip()

        if not correo_norm:
            raise BusinessValidationError("El correo electrónico es obligatorio")
        if not nombre_limpio:
            raise BusinessValidationError("El nombre y apellido son obligatorios")

        if not username_raw:
            username_norm = UsuarioService.generar_nombre_usuario_unico(db, nombre_limpio)
        else:
            username_norm = username_raw

        if db.query(Usuario).filter(func.lower(Usuario.correo) == correo_norm).first():
            raise ConflictError("El correo electrónico ya está registrado")

        if db.query(Usuario).filter(func.lower(Usuario.nombre_usuario) == username_norm.lower()).first():
            raise ConflictError("El nombre de usuario ya está en uso")

        if getattr(payload, "cedula", None) and str(payload.cedula).strip():
            cedula_norm = str(payload.cedula).strip()
            if db.query(Usuario).filter(Usuario.cedula == cedula_norm).first():
                raise ConflictError("El número de cédula ya está registrado")

        raw_pwd = payload.contrasena
        if not raw_pwd or len(raw_pwd) < 8:
            raise BusinessValidationError("La contraseña debe tener al menos 8 caracteres")
        pwd_hash = hash_password(raw_pwd)

        nuevo = Usuario(
            nombre_completo=nombre_limpio,
            nombre_usuario=username_norm,
            correo=correo_norm,
            contrasena=pwd_hash,
            pais=payload.pais or "Ecuador",
            ciudad=payload.ciudad,
            descripcion=payload.descripcion,
            ruta_imagen=payload.ruta_imagen,
            telefono=payload.telefono,
            cedula=payload.cedula,
            direccion=payload.direccion,
            puntos_bonus=payload.puntos_bonus if payload.puntos_bonus is not None else 0,
            codigo_referido=payload.codigo_referido,
            referido_usado=False,
        )
        nuevo.ensure_defaults()
        db.add(nuevo)
        db.flush()
        db.refresh(nuevo)

        # Mejora sobre el backend Java original: asignar automáticamente el rol CLIENTE (id_rol=2)
        if asignar_rol_cliente:
            rol_cliente = db.query(Rol).filter(Rol.id_rol == 2).first()
            if not rol_cliente:
                rol_cliente = db.query(Rol).filter(Rol.nombre == "CLIENTE").first()
            if rol_cliente:
                ya_tiene = (
                    db.query(UsuarioRol)
                    .filter(UsuarioRol.id_usuario == nuevo.id_usuario, UsuarioRol.id_rol == rol_cliente.id_rol)
                    .first()
                )
                if not ya_tiene:
                    rel = UsuarioRol(
                        id_usuario=nuevo.id_usuario,
                        id_rol=rol_cliente.id_rol,
                        estado=1,
                        fecha_creacion=datetime.now(),
                    )
                    db.add(rel)
                    db.flush()
                    db.refresh(nuevo)

        if not confirmar:
            return nuevo
        db.commit()
        UsuarioService.enviar_bienvenida(nuevo)
        return nuevo

    @staticmethod
    def enviar_bienvenida(usuario: Usuario) -> None:
        # Intentar enviar correo de bienvenida sin bloquear el registro
        try:
            email_service.enviar_correo_bienvenida(usuario.correo, usuario.nombre_completo, usuario.nombre_usuario)
        except Exception as exc:
            logger.warning("No se pudo enviar correo de bienvenida: %s", type(exc).__name__)

    @staticmethod
    def actualizar(
        db: Session,
        id_usuario: int,
        payload: Any,
        permitir_campos_administrativos: bool = False,
    ) -> Usuario:
        usuario = UsuarioService.obtener_por_id(db, id_usuario)

        if payload.nombre_completo is not None:
            usuario.nombre_completo = payload.nombre_completo.strip()
        if payload.nombre_usuario is not None and payload.nombre_usuario.strip() != usuario.nombre_usuario:
            nuevo_un = payload.nombre_usuario.strip()
            choque = (
                db.query(Usuario)
                .filter(func.lower(Usuario.nombre_usuario) == nuevo_un.lower(), Usuario.id_usuario != id_usuario)
                .first()
            )
            if choque:
                raise ConflictError("El nombre de usuario ya está en uso")
            usuario.nombre_usuario = nuevo_un

        if payload.correo is not None and payload.correo.strip().lower() != usuario.correo.lower():
            nuevo_correo = payload.correo.strip().lower()
            choque = (
                db.query(Usuario)
                .filter(func.lower(Usuario.correo) == nuevo_correo, Usuario.id_usuario != id_usuario)
                .first()
            )
            if choque:
                raise ConflictError("El correo electrónico ya está registrado")
            usuario.correo = nuevo_correo

        if payload.contrasena is not None and payload.contrasena.strip():
            raw_pwd = payload.contrasena.strip()
            usuario.contrasena = hash_password(raw_pwd)
            # P0-09: Todo cambio de contraseña invalida tokens previos emitidos
            usuario.token_version = int(usuario.token_version or 1) + 1

        if payload.pais is not None:
            usuario.pais = payload.pais
        if payload.ciudad is not None:
            usuario.ciudad = payload.ciudad
        if payload.descripcion is not None:
            usuario.descripcion = payload.descripcion
        if payload.telefono is not None:
            usuario.telefono = payload.telefono
        if payload.cedula is not None:
            cedula_limpia = payload.cedula.strip()
            if cedula_limpia:
                choque_ced = (
                    db.query(Usuario)
                    .filter(Usuario.cedula == cedula_limpia, Usuario.id_usuario != id_usuario)
                    .first()
                )
                if choque_ced:
                    raise ConflictError("El número de cédula ya está registrado en otra cuenta")
            usuario.cedula = cedula_limpia or None
        if payload.direccion is not None:
            usuario.direccion = payload.direccion
        if permitir_campos_administrativos and payload.puntos_bonus is not None:
            usuario.puntos_bonus = payload.puntos_bonus

        if payload.ruta_imagen is not None:
            if (
                usuario.ruta_imagen
                and usuario.ruta_imagen != payload.ruta_imagen
                and "supabase.co" in usuario.ruta_imagen
            ):
                storage_service.delete_file(usuario.ruta_imagen)
            usuario.ruta_imagen = payload.ruta_imagen

        usuario.ensure_defaults()
        actor = db.info.get("actor")
        registrar_auditoria(
            db,
            actor.id_usuario if actor else id_usuario,
            "USUARIO_ACTUALIZADO",
            "Usuario",
            usuario.id_usuario,
            f"Datos actualizados de cuenta {usuario.nombre_usuario}",
        )
        db.commit()
        db.refresh(usuario)
        return usuario

    @staticmethod
    def _es_ultimo_admin_activo(db: Session, id_usuario: int) -> bool:
        admins_activos = (
            db.query(Usuario)
            .join(UsuarioRol, Usuario.id_usuario == UsuarioRol.id_usuario)
            .join(Rol, UsuarioRol.id_rol == Rol.id_rol)
            .filter(
                UsuarioRol.estado == 1,
                func.upper(Rol.nombre) == "ADMIN",
                Usuario.activo.is_not(False),
            )
            .distinct()
            .all()
        )
        return len(admins_activos) <= 1 and any(a.id_usuario == id_usuario for a in admins_activos)

    @staticmethod
    def _tiene_actividad_historica(db: Session, id_usuario: int) -> bool:
        from app.modules.vehiculos.models import Vehiculo
        from app.modules.taller.models import Registro, DiagnosticoVehiculo, RecepcionVehiculo, BitacoraReparacion
        from app.modules.inventario.models import MovimientoKardex
        from app.modules.finanzas.models import PagoEmpleado
        from app.modules.facturacion.models import Factura

        checks = [
            db.query(Vehiculo.id_vehiculo).filter(Vehiculo.id_usuario == id_usuario).first(),
            db.query(Registro.id_registro).filter(Registro.id_encargado == id_usuario).first(),
            db.query(DiagnosticoVehiculo.id_diagnostico).filter(DiagnosticoVehiculo.id_mecanico == id_usuario).first(),
            db.query(RecepcionVehiculo.id_recepcion).filter(RecepcionVehiculo.id_encargado == id_usuario).first(),
            db.query(BitacoraReparacion.id_bitacora).filter(BitacoraReparacion.id_mecanico == id_usuario).first(),
            db.query(MovimientoKardex.id_movimiento).filter(MovimientoKardex.id_usuario == id_usuario).first(),
            db.query(PagoEmpleado.id_pago).filter(PagoEmpleado.id_empleado == id_usuario).first(),
            db.query(Factura.id_factura).filter(Factura.id_usuario == id_usuario).first(),
        ]
        return any(c is not None for c in checks)

    @staticmethod
    def eliminar(db: Session, id_usuario: int) -> None:
        from app.modules.vehiculos.models import Vehiculo
        from app.modules.taller.models import (
            Registro,
            DiagnosticoVehiculo,
            DetalleDiagnostico,
            RecepcionVehiculo,
            Presupuesto,
            ItemPresupuesto,
            BitacoraReparacion,
            DanoAdicional,
            ControlCalidad,
            EntregaVehiculo,
            TrabajoSolicitado,
            OrdenMecanico,
            RecomendacionOrden,
            EnlaceSeguimiento,
            NotificacionCliente,
            CargoCobroOrden,
        )
        from app.modules.taller.pagos import PagoOrden
        from app.modules.inventario.models import MovimientoKardex, ReservaRepuesto, Producto
        from app.modules.facturacion.models import Factura, NotaDeVenta, ItemNotaDeVenta
        from app.modules.finanzas.models import PagoEmpleado, MovimientoCaja, CierreCaja
        from app.modules.personal.models import PerfilLaboral, HorarioTrabajo, AsistenciaPersonal
        from app.modules.herramientas.models import Herramienta
        from app.modules.mantenimiento.models import MantenimientoRealizado, AlertaEnviada, CitaMantenimiento
        from app.modules.combustible.models import CargaCombustible
        from app.modules.rutas.models import Ruta
        from app.modules.sistema.auditoria import AuditoriaOperacion

        usuario = UsuarioService.obtener_por_id(db, id_usuario)
        actor = db.info.get("actor")
        actor_id = actor.id_usuario if actor else None
        if actor_id and actor_id == id_usuario:
            raise BusinessValidationError("No puedes eliminar tu propia cuenta en sesión")
        if UsuarioService._es_ultimo_admin_activo(db, id_usuario):
            raise BusinessValidationError("No se puede eliminar al único administrador activo del sistema")

        nombre_eliminado = usuario.nombre_usuario
        ruta_imagen = usuario.ruta_imagen

        # 1. Si el usuario posee vehículos, liberar reservas activas y eliminar explícitamente sus órdenes y vehículos
        vehiculo_ids = [
            row[0]
            for row in db.query(Vehiculo.id_vehiculo).filter(Vehiculo.id_usuario == id_usuario).all()
        ]
        if vehiculo_ids:
            registro_ids = [
                row[0]
                for row in db.query(Registro.id_registro).filter(Registro.id_vehiculo.in_(vehiculo_ids)).all()
            ]
            if registro_ids:
                reservas_activas = (
                    db.query(ReservaRepuesto)
                    .filter(
                        ReservaRepuesto.id_registro.in_(registro_ids),
                        ReservaRepuesto.estado == "RESERVADO",
                    )
                    .order_by(ReservaRepuesto.id_producto.asc(), ReservaRepuesto.id_reserva.asc())
                    .all()
                )
                cantidades_por_producto: Dict[int, int] = {}
                for res in reservas_activas:
                    cantidades_por_producto[res.id_producto] = (
                        cantidades_por_producto.get(res.id_producto, 0) + int(res.cantidad or 0)
                    )
                for id_prod in sorted(cantidades_por_producto):
                    prod = db.query(Producto).filter(Producto.id_producto == id_prod).first()
                    if prod is not None:
                        prod.stock_reservado = max(
                            0,
                            int(prod.stock_reservado or 0) - cantidades_por_producto[id_prod],
                        )
                db.query(ReservaRepuesto).filter(ReservaRepuesto.id_registro.in_(registro_ids)).delete(
                    synchronize_session=False
                )
                db.query(MovimientoKardex).filter(MovimientoKardex.id_registro.in_(registro_ids)).update(
                    {MovimientoKardex.id_registro: None},
                    synchronize_session=False,
                )
                db.query(MovimientoCaja).filter(MovimientoCaja.id_registro.in_(registro_ids)).update(
                    {MovimientoCaja.id_registro: None},
                    synchronize_session=False,
                )
                db.query(DiagnosticoVehiculo).filter(DiagnosticoVehiculo.id_registro.in_(registro_ids)).update(
                    {DiagnosticoVehiculo.id_registro: None},
                    synchronize_session=False,
                )
                db.query(RecepcionVehiculo).filter(RecepcionVehiculo.id_registro.in_(registro_ids)).update(
                    {RecepcionVehiculo.id_registro: None},
                    synchronize_session=False,
                )

                nota_ids = [
                    row[0]
                    for row in db.query(NotaDeVenta.id_nota_venta)
                    .filter(NotaDeVenta.id_registro.in_(registro_ids))
                    .all()
                ]
                if nota_ids:
                    db.query(ItemNotaDeVenta).filter(
                        ItemNotaDeVenta.id_nota_venta.in_(nota_ids)
                    ).delete(synchronize_session=False)
                    db.query(NotaDeVenta).filter(NotaDeVenta.id_nota_venta.in_(nota_ids)).delete(
                        synchronize_session=False
                    )

                presupuesto_ids = [
                    row[0]
                    for row in db.query(Presupuesto.id_presupuesto)
                    .filter(Presupuesto.id_registro.in_(registro_ids))
                    .all()
                ]
                if presupuesto_ids:
                    db.query(ItemPresupuesto).filter(
                        ItemPresupuesto.id_presupuesto.in_(presupuesto_ids)
                    ).delete(synchronize_session=False)
                    db.query(Presupuesto).filter(
                        Presupuesto.id_presupuesto.in_(presupuesto_ids)
                    ).delete(synchronize_session=False)

                for modelo_hijo in (
                    BitacoraReparacion,
                    DanoAdicional,
                    ControlCalidad,
                    EntregaVehiculo,
                    TrabajoSolicitado,
                    OrdenMecanico,
                    RecomendacionOrden,
                    EnlaceSeguimiento,
                    NotificacionCliente,
                    PagoOrden,
                    CargoCobroOrden,
                ):
                    db.query(modelo_hijo).filter(modelo_hijo.id_registro.in_(registro_ids)).delete(
                        synchronize_session=False
                    )
                db.query(Registro).filter(Registro.id_registro.in_(registro_ids)).delete(
                    synchronize_session=False
                )

            diag_ids = [
                row[0]
                for row in db.query(DiagnosticoVehiculo.id_diagnostico)
                .filter(DiagnosticoVehiculo.id_vehiculo.in_(vehiculo_ids))
                .all()
            ]
            if diag_ids:
                db.query(DetalleDiagnostico).filter(
                    DetalleDiagnostico.id_diagnostico.in_(diag_ids)
                ).delete(synchronize_session=False)
                db.query(DiagnosticoVehiculo).filter(
                    DiagnosticoVehiculo.id_diagnostico.in_(diag_ids)
                ).delete(synchronize_session=False)

            for modelo_veh in (
                RecepcionVehiculo,
                CitaMantenimiento,
                MantenimientoRealizado,
                AlertaEnviada,
                CargaCombustible,
            ):
                db.query(modelo_veh).filter(modelo_veh.id_vehiculo.in_(vehiculo_ids)).delete(
                    synchronize_session=False
                )
            db.query(Vehiculo).filter(Vehiculo.id_vehiculo.in_(vehiculo_ids)).delete(
                synchronize_session=False
            )

        # 2. Eliminar registros personales directos del usuario (garantiza limpieza en PostgreSQL y SQLite)
        for modelo_propio, col_propia in (
            (CitaMantenimiento, CitaMantenimiento.id_usuario),
            (NotificacionCliente, NotificacionCliente.id_usuario),
            (OrdenMecanico, OrdenMecanico.id_mecanico),
            (Ruta, Ruta.id_usuario),
            (PerfilLaboral, PerfilLaboral.id_usuario),
            (HorarioTrabajo, HorarioTrabajo.id_usuario),
            (AsistenciaPersonal, AsistenciaPersonal.id_usuario),
            (RecuperacionContrasena, RecuperacionContrasena.id_usuario),
            (TokenRevocado, TokenRevocado.id_usuario),
        ):
            db.query(modelo_propio).filter(col_propia == id_usuario).delete(synchronize_session=False)

        # 3. Desvincular referencias operativas para conservar historial del taller, caja y facturación
        desvinculaciones = (
            (DiagnosticoVehiculo, DiagnosticoVehiculo.id_mecanico),
            (PagoOrden, PagoOrden.id_usuario),
            (CargoCobroOrden, CargoCobroOrden.id_usuario),
            (Registro, Registro.id_encargado),
            (RecepcionVehiculo, RecepcionVehiculo.id_encargado),
            (Presupuesto, Presupuesto.id_usuario),
            (BitacoraReparacion, BitacoraReparacion.id_mecanico),
            (DanoAdicional, DanoAdicional.id_mecanico),
            (ControlCalidad, ControlCalidad.id_revisor),
            (EntregaVehiculo, EntregaVehiculo.id_usuario_entrega),
            (TrabajoSolicitado, TrabajoSolicitado.creado_por),
            (OrdenMecanico, OrdenMecanico.asignado_por),
            (RecomendacionOrden, RecomendacionOrden.id_mecanico),
            (EnlaceSeguimiento, EnlaceSeguimiento.creado_por),
            (MovimientoKardex, MovimientoKardex.id_usuario),
            (ReservaRepuesto, ReservaRepuesto.id_usuario),
            (Factura, Factura.id_usuario),
            (NotaDeVenta, NotaDeVenta.id_usuario_cajero),
            (AuditoriaOperacion, AuditoriaOperacion.id_usuario),
            (AsistenciaPersonal, AsistenciaPersonal.registrado_por),
            (PagoEmpleado, PagoEmpleado.id_usuario_registro),
            (PagoEmpleado, PagoEmpleado.anulado_por),
            (MovimientoCaja, MovimientoCaja.id_usuario),
            (CierreCaja, CierreCaja.id_usuario_apertura),
            (CierreCaja, CierreCaja.id_usuario_cierre),
            (Herramienta, Herramienta.actualizado_por),
        )
        for modelo, columna in desvinculaciones:
            db.query(modelo).filter(columna == id_usuario).update(
                {columna: None},
                synchronize_session=False,
            )

        db.flush()
        db.delete(usuario)
        registrar_auditoria(
            db,
            actor_id,
            "USUARIO_ELIMINADO",
            "Usuario",
            id_usuario,
            f"Cuenta eliminada permanentemente: {nombre_eliminado}",
        )
        db.commit()
        if ruta_imagen:
            storage_service.delete_file(ruta_imagen)

    @staticmethod
    def login(db: Session, identificador: str, contrasena: str) -> Dict[str, Any]:
        ident = (identificador or "").strip()
        if not ident:
            raise BusinessValidationError("Debe ingresar su usuario o correo")

        usuario = (
            scoped_query(db, Usuario)
            .filter(
                (func.lower(Usuario.nombre_usuario) == ident.lower())
                | (func.lower(Usuario.correo) == ident.lower())
            )
            .first()
        )
        if not usuario:
            raise PermissionError("Credenciales inválidas")

        if not verify_password(contrasena, usuario.contrasena):
            raise PermissionError("Credenciales inválidas")
        if usuario.activo is False:
            raise PermissionDeniedError("Tu cuenta está desactivada. Contacta al dueño del taller.")
        # Verificar que tenga al menos un rol activo
        tiene_rol_activo = any(link.estado == 1 and link.rol is not None for link in (usuario.roles or []))
        if not tiene_rol_activo:
            raise PermissionDeniedError("Tu cuenta no tiene roles activos asignados. Contacta al administrador.")
        usuario.ensure_defaults()
        db.commit()
        db.refresh(usuario)

        token = create_access_token(
            id_usuario=usuario.id_usuario,
            nombre_usuario=usuario.nombre_usuario,
            correo=usuario.correo,
            token_version=int(usuario.token_version or 1),
        )
        data = usuario.to_dict(include_roles=True)
        data["token"] = token
        return data

    @staticmethod
    def cerrar_sesion(db: Session, jwt_payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not isinstance(jwt_payload, dict):
            return {"mensaje": "Sesión cerrada correctamente"}
        jti = str(jwt_payload.get("jti") or "").strip()
        id_usuario = jwt_payload.get("id_usuario")
        exp_ts = jwt_payload.get("exp")
        if jti and id_usuario:
            existente = db.query(TokenRevocado).filter(TokenRevocado.jti == jti).first()
            if not existente:
                expiracion = (
                    datetime.fromtimestamp(int(exp_ts), tz=timezone.utc).replace(tzinfo=None)
                    if exp_ts
                    else None
                )
                db.add(
                    TokenRevocado(
                        jti=jti,
                        id_usuario=int(id_usuario),
                        expiracion=expiracion,
                        fecha_revocacion=datetime.now(),
                    )
                )
                db.commit()
        return {"mensaje": "Sesión cerrada correctamente"}

    @staticmethod
    def cambiar_estado_activo(db: Session, id_usuario: int, activo: bool, actor_id: int) -> Usuario:
        usuario = UsuarioService.obtener_por_id(db, id_usuario)
        if not activo:
            if id_usuario == actor_id:
                raise BusinessValidationError("No puedes suspender tu propia cuenta mientras estás en sesión")
            es_admin = any(
                link.estado == 1 and link.rol and link.rol.nombre.upper() == "ADMIN"
                for link in (usuario.roles or [])
            )
            if es_admin:
                admins_activos = (
                    db.query(Usuario)
                    .join(UsuarioRol, Usuario.id_usuario == UsuarioRol.id_usuario)
                    .join(Rol, UsuarioRol.id_rol == Rol.id_rol)
                    .filter(
                        UsuarioRol.estado == 1,
                        func.upper(Rol.nombre) == "ADMIN",
                        Usuario.activo.is_not(False),
                    )
                    .distinct()
                    .all()
                )
                if len(admins_activos) <= 1 and any(a.id_usuario == id_usuario for a in admins_activos):
                    raise BusinessValidationError("No se puede suspender al único administrador activo del sistema")
            usuario.activo = False
            usuario.token_version = int(usuario.token_version or 1) + 1
            registrar_auditoria(
                db,
                actor_id,
                "USUARIO_SUSPENDIDO",
                "Usuario",
                usuario.id_usuario,
                f"Cuenta suspendida: {usuario.nombre_usuario}",
            )
        else:
            usuario.activo = True
            registrar_auditoria(
                db,
                actor_id,
                "USUARIO_REACTIVADO",
                "Usuario",
                usuario.id_usuario,
                f"Cuenta reactivada: {usuario.nombre_usuario}",
            )
        db.commit()
        db.refresh(usuario)
        return usuario

    @staticmethod
    def restablecer_contrasena_admin(
        db: Session,
        id_usuario: int,
        nueva_contrasena: Optional[str],
        actor_id: int,
    ) -> Dict[str, Any]:
        usuario = UsuarioService.obtener_por_id(db, id_usuario)
        pwd = (nueva_contrasena or "").strip() or f"Tmp9a{secrets.token_urlsafe(9)}"
        if len(pwd) < 6:
            raise BusinessValidationError("La contraseña debe tener al menos 6 caracteres")
        usuario.contrasena = hash_password(pwd)
        usuario.token_version = int(usuario.token_version or 1) + 1
        registrar_auditoria(
            db,
            actor_id,
            "USUARIO_CLAVE_RESTABLECIDA",
            "Usuario",
            usuario.id_usuario,
            f"Contraseña restablecida por administrador para {usuario.nombre_usuario}",
        )
        db.commit()
        db.refresh(usuario)
        return {
            "mensaje": "Contraseña restablecida exitosamente",
            "usuario": usuario.to_dict(include_roles=True),
            "contrasenaTemporal": pwd,
        }

    @staticmethod
    def usar_codigo_referido(db: Session, id_usuario: int, codigo: str) -> Dict[str, Any]:
        codigo_limpio = (codigo or "").strip().upper()
        if not codigo_limpio:
            raise BusinessValidationError("El código no puede estar vacío.")

        usuario_actual = UsuarioService.obtener_por_id(db, id_usuario)
        if usuario_actual.referido_usado:
            raise BusinessValidationError("Ya has utilizado un código de referido anteriormente.")

        if usuario_actual.codigo_referido and usuario_actual.codigo_referido.upper() == codigo_limpio:
            raise BusinessValidationError("No puedes usar tu propio código de referido.")

        referente = (
            scoped_query(db, Usuario)
            .filter(func.upper(Usuario.codigo_referido) == codigo_limpio)
            .first()
        )
        if not referente:
            raise BusinessValidationError("Código de referido inválido o no existe.")

        usuario_actual.puntos_bonus = (usuario_actual.puntos_bonus or 0) + 50
        usuario_actual.referido_usado = True
        referente.puntos_bonus = (referente.puntos_bonus or 0) + 50

        db.commit()
        db.refresh(usuario_actual)
        return {
            "mensaje": f"¡Código aplicado con éxito! Has ganado 50 puntos y tu amigo {referente.nombre_completo} también.",
            "nuevosPuntos": usuario_actual.puntos_bonus,
            "puntosBonus": usuario_actual.puntos_bonus,
        }


class RecuperacionContrasenaService:
    @staticmethod
    def solicitar_recuperacion(db: Session, correo: str) -> bool:
        correo_norm = (correo or "").strip().lower()
        usuario = scoped_query(db, Usuario).filter(func.lower(Usuario.correo) == correo_norm).first()
        if not usuario:
            return False

        # Invalidar tokens previos sin usar de este usuario
        tokens_previos = (
            db.query(RecuperacionContrasena)
            .filter(
                RecuperacionContrasena.id_usuario == usuario.id_usuario,
                RecuperacionContrasena.usado == False,  # noqa: E712
            )
            .all()
        )
        for t in tokens_previos:
            t.usado = True

        token_str = uuid.uuid4().hex + uuid.uuid4().hex[:16]
        ahora = datetime.now()
        expiracion = ahora + timedelta(minutes=30)

        nuevo_token = RecuperacionContrasena(
            token=token_str,
            id_usuario=usuario.id_usuario,
            fecha_creacion=ahora,
            fecha_expiracion=expiracion,
            usado=False,
        )
        db.add(nuevo_token)
        db.commit()

        email_service.enviar_correo_recuperacion(
            destinatario=usuario.correo,
            nombre_usuario=usuario.nombre_completo or usuario.nombre_usuario,
            token=token_str,
        )
        return True

    @staticmethod
    def validar_token(db: Session, token: str) -> Dict[str, Any]:
        token_limpio = (token or "").strip()
        reg = db.query(RecuperacionContrasena).filter(RecuperacionContrasena.token == token_limpio).first()
        if not reg:
            return {"valido": False, "mensaje": "El enlace de recuperación no existe o es inválido"}
        if reg.usado:
            return {"valido": False, "mensaje": "Este enlace de recuperación ya fue utilizado"}
        if datetime.now() > reg.fecha_expiracion:
            return {"valido": False, "mensaje": "El enlace de recuperación ha expirado"}

        return {
            "valido": True,
            "mensaje": "Token válido",
            "correo": reg.usuario.correo if reg.usuario else "",
            "nombreUsuario": reg.usuario.nombre_usuario if reg.usuario else "",
        }

    @staticmethod
    def validar_fortaleza_contrasena(pwd: str) -> None:
        if not pwd or len(pwd) < 8:
            raise BusinessValidationError("La contraseña debe tener al menos 8 caracteres")
        if not re.search(r"[A-Z]", pwd):
            raise BusinessValidationError("La contraseña debe incluir al menos una letra mayúscula")
        if not re.search(r"[a-z]", pwd):
            raise BusinessValidationError("La contraseña debe incluir al menos una letra minúscula")
        if not re.search(r"\d", pwd):
            raise BusinessValidationError("La contraseña debe incluir al menos un número")

    @staticmethod
    def restablecer_contrasena(db: Session, token: str, nueva_contrasena: str) -> bool:
        info = RecuperacionContrasenaService.validar_token(db, token)
        if not info.get("valido"):
            raise BusinessValidationError(info.get("mensaje", "Token inválido"))

        RecuperacionContrasenaService.validar_fortaleza_contrasena(nueva_contrasena)

        reg = db.query(RecuperacionContrasena).filter(RecuperacionContrasena.token == token.strip()).first()
        if not reg or not reg.usuario:
            raise BusinessValidationError("Usuario asociado al token no encontrado")

        reg.usuario.contrasena = hash_password(nueva_contrasena)
        reg.usuario.token_version = int(reg.usuario.token_version or 1) + 1
        reg.usado = True
        db.commit()
        return True

