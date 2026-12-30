from app.core.access_scope import scoped_query
import logging
import re
from datetime import date, datetime
from typing import List, Optional, Dict, Any, Tuple
from sqlalchemy.orm import Session
from sqlalchemy import func

from app.core.exceptions import EntityNotFoundError, BusinessValidationError
from app.modules.taller.models import (
    CargoCobroOrden,
    Tipo,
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
)
from app.modules.vehiculos.models import Vehiculo
from app.modules.usuarios.models import Usuario
from app.modules.facturacion.models import Factura, DetalleFactura, NotaDeVenta
from app.modules.mantenimiento.models import MantenimientoRealizado
from app.modules.mantenimiento.service import AlertaMantenimientoService, MantenimientoService
from app.shared.email_service import email_service

from app.modules.taller.pagos import PagoOrden
from app.modules.taller.estados import EstadoOrden, EstadoPago, aplicar_estado

logger = logging.getLogger("openauto.taller")


class TipoService:
    @staticmethod
    def listar_todos(db: Session) -> List[Tipo]:
        return db.query(Tipo).order_by(Tipo.id_tipo.asc()).all()

    @staticmethod
    def obtener_por_id(db: Session, id_tipo: int) -> Tipo:
        t = db.query(Tipo).filter(Tipo.id_tipo == id_tipo).first()
        if not t:
            raise EntityNotFoundError("Tipo de servicio", id_tipo)
        return t

    @staticmethod
    def crear(db: Session, payload: Any) -> Tipo:
        nuevo = Tipo(
            nombre=(payload.nombre or "").strip(),
            descripcion=payload.descripcion,
            id_producto=payload.id_producto,
            concepto_manual=payload.concepto_manual,
            concepto_cantidad=payload.concepto_cantidad if payload.concepto_cantidad is not None else 1,
            concepto_precio_unitario=float(payload.concepto_precio_unitario or 0.0),
        )
        db.add(nuevo)
        db.commit()
        db.refresh(nuevo)
        return nuevo

    @staticmethod
    def actualizar(db: Session, id_tipo: int, payload: Any) -> Tipo:
        t = TipoService.obtener_por_id(db, id_tipo)
        t.nombre = (payload.nombre or t.nombre).strip()
        t.descripcion = payload.descripcion
        t.id_producto = payload.id_producto
        t.concepto_manual = payload.concepto_manual
        t.concepto_cantidad = payload.concepto_cantidad if payload.concepto_cantidad is not None else 1
        t.concepto_precio_unitario = float(payload.concepto_precio_unitario or 0.0)
        db.commit()
        db.refresh(t)
        return t

    @staticmethod
    def eliminar(db: Session, id_tipo: int) -> None:
        t = TipoService.obtener_por_id(db, id_tipo)
        db.delete(t)
        db.commit()


def _conciliar_detalles_cargos(detalles, nota, cargos):
    """Usa el comprobante vigente si la factura original ya no refleja el cobro."""
    if nota and cargos:
        total_detalles = round(sum(float(d.get("subtotal") or 0) for d in detalles), 2)
        total_nota = round(sum(float(it.subtotal or 0) for it in nota.items), 2)
        if total_detalles != total_nota:
            return [{"idDetalleFactura": it.id_item, "tipo_item": it.tipo_item,
                     "id_producto": it.id_producto, "idProducto": it.id_producto,
                     "descripcion": it.descripcion, "cantidad": it.cantidad,
                     "precioUnitario": it.precio_unitario, "subtotal": it.subtotal} for it in nota.items]
    return detalles


class RegistroService:
    @staticmethod
    def _validar_fecha_iso_estricta(val: Optional[str], campo: str) -> Optional[date]:
        if val is None:
            return None
        limpio = str(val).strip()
        if not limpio:
            return None
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", limpio):
            raise BusinessValidationError(f"La {campo} debe tener formato AAAA-MM-DD")
        try:
            return date.fromisoformat(limpio)
        except ValueError:
            raise BusinessValidationError(f"La {campo} debe tener formato AAAA-MM-DD")

    @staticmethod
    def _validar_filtros_listado(
        estado: Optional[int] = None,
        fecha_inicio: Optional[str] = None,
        fecha_fin: Optional[str] = None,
    ) -> Tuple[Optional[int], Optional[date], Optional[date]]:
        if estado is not None:
            if isinstance(estado, bool) or estado not in (0, 1, 2, 3):
                raise BusinessValidationError("Estado de trabajo inválido")
        fi = RegistroService._validar_fecha_iso_estricta(fecha_inicio, "fecha_inicio")
        ff = RegistroService._validar_fecha_iso_estricta(fecha_fin, "fecha_fin")
        if fi and ff and fi > ff:
            raise BusinessValidationError("La fecha de inicio no puede ser mayor que la fecha final")
        return estado, fi, ff

    @staticmethod
    def _anexar_observacion(actual: Optional[str], aviso: str, limite: int = 1000) -> str:
        aviso_limpio = (aviso or "").strip(" |")
        base = (actual or "").strip(" |")
        if not aviso_limpio:
            return base[:limite]
        if not base:
            return aviso_limpio[:limite]
        segmentos = [seg.strip() for seg in base.split(" | ") if seg.strip()]
        if aviso_limpio in segmentos:
            return base[:limite]
        combinado = f"{base} | {aviso_limpio}"
        if len(combinado) <= limite:
            return combinado
        if len(aviso_limpio) >= limite:
            return aviso_limpio[:limite]
        espacio_base = limite - len(aviso_limpio) - 3
        if espacio_base <= 6:
            return aviso_limpio[:limite]
        return f"{base[:espacio_base - 3].rstrip()}... | {aviso_limpio}"

    @staticmethod
    def _parse_date(val: Optional[str]) -> date:
        if not val:
            return date.today()
        try:
            return date.fromisoformat(val[:10])
        except Exception:
            return date.today()

    @staticmethod
    def _parse_datetime(val: Optional[str]) -> Optional[datetime]:
        if not val:
            return None
        try:
            return datetime.fromisoformat(val.replace("Z", "+00:00"))
        except Exception:
            return None

    @staticmethod
    def construir_listado_dto(db: Session, reg: Registro) -> Dict[str, Any]:
        vehiculo = reg.vehiculo or scoped_query(db, Vehiculo).filter(Vehiculo.id_vehiculo == reg.id_vehiculo).first()
        cliente = vehiculo.usuario if vehiculo else None
        encargado = reg.encargado or (
            scoped_query(db, Usuario).filter(Usuario.id_usuario == reg.id_encargado).first()
            if reg.id_encargado
            else None
        )
        tipo_obj = reg.tipo or (
            db.query(Tipo).filter(Tipo.id_tipo == reg.id_tipo).first()
            if reg.id_tipo
            else None
        )

        detalles_dto: List[Dict[str, Any]] = []
        costo_final = float(reg.costo_total or 0.0)

        if reg.id_factura:
            factura = reg.factura or scoped_query(db, Factura).filter(Factura.id_factura == reg.id_factura).first()
            if factura and factura.costo_total is not None and factura.costo_total > 0:
                from app.modules.taller.repuestos_orden import total_adicionales_cobro_orden
                costo_final = round(float(factura.costo_total) + total_adicionales_cobro_orden(db, reg.id_registro), 2)
            dets = (
                scoped_query(db, DetalleFactura)
                .filter(DetalleFactura.id_factura == reg.id_factura)
                .order_by(DetalleFactura.id_detalle.asc())
                .all()
            )
            detalles_dto = [d.to_dict() for d in dets]

        nota = scoped_query(db, NotaDeVenta).filter(NotaDeVenta.id_registro == reg.id_registro).order_by(NotaDeVenta.id_nota_venta.desc()).first()
        if nota:
            costo_final = float(nota.total)
            if not reg.id_factura:
                detalles_dto = [{"idDetalleFactura": item.id_item, "tipo_item": item.tipo_item, "id_producto": item.id_producto, "idProducto": item.id_producto, "descripcion": item.descripcion, "cantidad": item.cantidad, "precioUnitario": item.precio_unitario, "subtotal": item.subtotal} for item in nota.items]
        cargos_cobro = scoped_query(db, CargoCobroOrden).filter_by(id_registro=reg.id_registro).order_by(CargoCobroOrden.id_cargo).all()
        if reg.id_factura or not nota:
            detalles_dto = [*detalles_dto, *[
                {"idDetalleFactura": -it.id_cargo, "tipo_item": "CARGO_ADICIONAL", "descripcion": it.descripcion, "cantidad": 1,
                 "precioUnitario": float(it.monto), "subtotal": float(it.monto)}
                for it in cargos_cobro
            ]]
        detalles_dto = _conciliar_detalles_cargos(detalles_dto, nota, cargos_cobro)
        pagos = scoped_query(db, PagoOrden).filter(PagoOrden.id_registro == reg.id_registro).order_by(PagoOrden.id_pago).all()
        return {
            "cargos_cobro": [c.to_dict() for c in cargos_cobro],
            "pagos": [{"id_pago": p.id_pago, "monto": float(p.monto), "metodo": p.metodo, "fecha": p.fecha.isoformat()} for p in pagos],
            "id_registro": reg.id_registro,
            "id_vehiculo": reg.id_vehiculo,
            "id_cliente": cliente.id_usuario if cliente else 0,
            "nombre_cliente": cliente.nombre_completo if cliente else "Cliente General",
            "cliente_cedula": cliente.cedula if cliente else None,
            "cliente_telefono": cliente.telefono if cliente else None,
            "cliente_correo": cliente.correo if cliente else None,
            "cliente_direccion": cliente.direccion if cliente else None,
            "id_encargado": encargado.id_usuario if encargado else (reg.id_encargado or 0),
            "nombre_encargado": encargado.nombre_completo if encargado else "Por asignar",
            "marca_vehiculo": vehiculo.marca if vehiculo else "",
            "modelo_vehiculo": vehiculo.modelo if vehiculo else "",
            "placa": vehiculo.placa if vehiculo else "",
            "ruta_imagen_vehiculo": vehiculo.ruta_imagen_vehiculo if vehiculo else None,
            "fecha": reg.fecha.isoformat() if reg.fecha else date.today().isoformat(),
            "fecha_entrega_estimada": (
                reg.fecha_entrega_estimada.isoformat() if reg.fecha_entrega_estimada else None
            ),
            "horas_estimadas": round(float(reg.horas_estimadas), 2) if reg.horas_estimadas is not None else None,
            "fecha_completado": reg.fecha_completado.isoformat() if reg.fecha_completado else None,
            "fecha_entregado": reg.fecha_entregado.isoformat() if reg.fecha_entregado else None,
            "fecha_facturado": reg.fecha_facturado.isoformat() if reg.fecha_facturado else None,
            "descripcion": reg.descripcion or "",
            "observaciones": reg.observaciones or "",
            "id_tipo": reg.id_tipo,
            "tipo_servicio": tipo_obj.nombre if tipo_obj else "Servicio General",
            "kilometraje": (
                reg.kilometraje
                if reg.kilometraje is not None
                else (vehiculo.kilometraje if vehiculo and vehiculo.kilometraje is not None else 0)
            ),
            "costo_total": round(costo_final, 2),
            "id_factura": reg.id_factura,
            "detalles": detalles_dto,
            "estado": reg.estado if reg.estado is not None else 0,
            "estado_pago": reg.estado_pago,
            "monto_pagado": round(float(reg.monto_pagado or 0), 2),
            "saldo_pendiente": round(max(0, costo_final - float(reg.monto_pagado or 0)), 2),
            "revision_estado": reg.revision_estado,
            "estado_legacy": reg.estado_legacy,
            "flujo_integrado": reg.flujo_integrado,
        }

    @staticmethod
    def _parse_estimada_estricta(val: Optional[str], fecha_ingreso: date) -> Optional[datetime]:
        if val is None or not str(val).strip():
            return None
        try:
            dt = datetime.fromisoformat(str(val).strip().replace("Z", "+00:00"))
        except ValueError:
            raise BusinessValidationError("La fecha estimada de entrega tiene un formato inválido")
        if dt.date() < fecha_ingreso:
            raise BusinessValidationError("La fecha estimada de entrega no puede ser anterior a la fecha de ingreso")
        return dt.replace(tzinfo=None)

    @staticmethod
    def crear(db: Session, payload: Any) -> Dict[str, Any]:
        vehiculo = scoped_query(db, Vehiculo).filter(Vehiculo.id_vehiculo == payload.id_vehiculo).first()
        if not vehiculo:
            raise EntityNotFoundError("Vehiculo", payload.id_vehiculo)

        fecha_ingreso = RegistroService._parse_date(payload.fecha)
        fecha_estimada = RegistroService._parse_estimada_estricta(payload.fecha_entrega_estimada, fecha_ingreso)
        horas_est = getattr(payload, "horas_estimadas", None)
        if horas_est is not None and float(horas_est) <= 0:
            raise BusinessValidationError("Las horas estimadas deben ser mayores a cero")

        km_reg = payload.kilometraje if payload.kilometraje is not None else (vehiculo.kilometraje or 0)
        if km_reg < 0:
            raise BusinessValidationError("El kilometraje no puede ser negativo")
        costo_inicial = float(payload.costo_total or 0.0)
        if costo_inicial < 0:
            raise BusinessValidationError("El costo total no puede ser negativo")

        nuevo = Registro(
            fecha=fecha_ingreso,
            fecha_entrega_estimada=fecha_estimada,
            horas_estimadas=round(float(horas_est), 2) if horas_est is not None else None,
            descripcion=payload.descripcion,
            observaciones=payload.observaciones,
            costo_total=costo_inicial,
            id_vehiculo=payload.id_vehiculo,
            id_encargado=payload.id_encargado,
            id_tipo=payload.id_tipo,
            id_factura=payload.id_factura,
            kilometraje=km_reg,
            estado=EstadoOrden.PENDIENTE,
            flujo_integrado=getattr(payload, "flujo_integrado", True),
        )
        db.add(nuevo)
        db.flush()

        if nuevo.id_encargado:
            from app.modules.taller.models import OrdenMecanico
            actor = db.info.get("actor")
            db.add(
                OrdenMecanico(
                    id_registro=nuevo.id_registro,
                    id_mecanico=nuevo.id_encargado,
                    rol_orden="PRINCIPAL",
                    activo=True,
                    asignado_por=actor.id_usuario if actor else None,
                    fecha_asignacion=datetime.now(),
                )
            )

        from app.modules.taller.extensiones import notificar_mecanicos_orden
        notificar_mecanicos_orden(
            db,
            nuevo,
            id_mecanico_especifico=nuevo.id_encargado,
            motivo="nueva_orden",
        )

        # Si el kilometraje de ingreso es mayor al actual de la vehiculo, actualizar la vehiculo
        if km_reg and (vehiculo.kilometraje is None or km_reg > vehiculo.kilometraje):
            vehiculo.kilometraje = km_reg
            db.flush()
            AlertaMantenimientoService.verificar_y_enviar_alertas(db, vehiculo)

        db.commit()
        db.refresh(nuevo)
        return RegistroService.construir_listado_dto(db, nuevo)

    @staticmethod
    def construir_listados_batch(
        db: Session,
        regs: List[Registro],
        *,
        incluir_imagen: bool = True,
    ) -> List[Dict[str, Any]]:
        """Construye DTOs de listado en lote evitando consultas N+1 (4 consultas fijas totales)."""
        if not regs:
            return []
        reg_ids = [r.id_registro for r in regs]
        fac_ids = list({r.id_factura for r in regs if r.id_factura})

        detalles_por_fac: Dict[int, List[Dict[str, Any]]] = {}
        if fac_ids:
            dets = (
                scoped_query(db, DetalleFactura)
                .filter(DetalleFactura.id_factura.in_(fac_ids))
                .order_by(DetalleFactura.id_detalle.asc())
                .all()
            )
            for d in dets:
                detalles_por_fac.setdefault(d.id_factura, []).append(d.to_dict())

        notas_por_reg: Dict[int, NotaDeVenta] = {}
        notas = (
            scoped_query(db, NotaDeVenta)
            .filter(NotaDeVenta.id_registro.in_(reg_ids))
            .order_by(NotaDeVenta.id_nota_venta.desc())
            .all()
        )
        for n in notas:
            if n.id_registro not in notas_por_reg:
                notas_por_reg[n.id_registro] = n

        cargos_por_reg: Dict[int, list] = {}
        for cargo in scoped_query(db, CargoCobroOrden).filter(CargoCobroOrden.id_registro.in_(reg_ids)).order_by(CargoCobroOrden.id_cargo).all():
            cargos_por_reg.setdefault(cargo.id_registro, []).append(cargo)

        pagos_por_reg: Dict[int, List[Dict[str, Any]]] = {}
        pagos = (
            scoped_query(db, PagoOrden)
            .filter(PagoOrden.id_registro.in_(reg_ids))
            .order_by(PagoOrden.id_pago.asc())
            .all()
        )
        for p in pagos:
            pagos_por_reg.setdefault(p.id_registro, []).append(
                {"id_pago": p.id_pago, "monto": float(p.monto), "metodo": p.metodo, "fecha": p.fecha.isoformat()}
            )

        danos_por_reg: Dict[int, float] = {}
        reg_ids_con_fac = [r.id_registro for r in regs if r.id_factura and r.id_registro not in notas_por_reg]
        if reg_ids_con_fac:
            for d in (
                scoped_query(db, DanoAdicional)
                .filter(DanoAdicional.id_registro.in_(reg_ids_con_fac), DanoAdicional.estado == "APROBADO")
                .all()
            ):
                danos_por_reg[d.id_registro] = round(
                    danos_por_reg.get(d.id_registro, 0.0) + float(d.costo_estimado or 0.0),
                    2,
                )

        out: List[Dict[str, Any]] = []
        for reg in regs:
            vehiculo = reg.vehiculo
            cliente = vehiculo.usuario if vehiculo else None
            encargado = reg.encargado
            tipo_obj = reg.tipo
            costo_final = float(reg.costo_total or 0.0)
            detalles_dto: List[Dict[str, Any]] = []

            if reg.id_factura:
                if reg.factura and reg.factura.costo_total is not None and reg.factura.costo_total > 0:
                    costo_final = round(
                        float(reg.factura.costo_total) + danos_por_reg.get(reg.id_registro, 0.0)
                        + sum(float(c.monto) for c in cargos_por_reg.get(reg.id_registro, [])),
                        2,
                    )
                detalles_dto = detalles_por_fac.get(reg.id_factura, [])

            nota = notas_por_reg.get(reg.id_registro)
            if nota:
                costo_final = float(nota.total)
                if not reg.id_factura:
                    detalles_dto = [
                        {
                            "idDetalleFactura": item.id_item,
                            "tipo_item": item.tipo_item,
                            "id_producto": item.id_producto,
                            "idProducto": item.id_producto,
                            "descripcion": item.descripcion,
                            "cantidad": item.cantidad,
                            "precioUnitario": item.precio_unitario,
                            "subtotal": item.subtotal,
                        }
                        for item in (nota.items or [])
                    ]

            cargos_cobro = cargos_por_reg.get(reg.id_registro, [])
            if reg.id_factura or not nota:
                detalles_dto = [*detalles_dto, *[
                    {"idDetalleFactura": -it.id_cargo, "tipo_item": "CARGO_ADICIONAL", "descripcion": it.descripcion, "cantidad": 1,
                     "precioUnitario": float(it.monto), "subtotal": float(it.monto)}
                    for it in cargos_cobro
                ]]
            detalles_dto = _conciliar_detalles_cargos(detalles_dto, nota, cargos_cobro)
            item: Dict[str, Any] = {
                "cargos_cobro": [c.to_dict() for c in cargos_cobro],
                "pagos": pagos_por_reg.get(reg.id_registro, []),
                "id_registro": reg.id_registro,
                "id_vehiculo": reg.id_vehiculo,
                "id_cliente": cliente.id_usuario if cliente else 0,
                "nombre_cliente": cliente.nombre_completo if cliente else "Cliente General",
                "cliente_cedula": cliente.cedula if cliente else None,
                "cliente_telefono": cliente.telefono if cliente else None,
                "cliente_correo": cliente.correo if cliente else None,
                "cliente_direccion": cliente.direccion if cliente else None,
                "id_encargado": encargado.id_usuario if encargado else (reg.id_encargado or 0),
                "nombre_encargado": encargado.nombre_completo if encargado else "Por asignar",
                "marca_vehiculo": vehiculo.marca if vehiculo else "",
                "modelo_vehiculo": vehiculo.modelo if vehiculo else "",
                "placa": vehiculo.placa if vehiculo else "",
                "fecha": reg.fecha.isoformat() if reg.fecha else date.today().isoformat(),
                "fecha_entrega_estimada": (
                    reg.fecha_entrega_estimada.isoformat() if reg.fecha_entrega_estimada else None
                ),
                "horas_estimadas": round(float(reg.horas_estimadas), 2) if reg.horas_estimadas is not None else None,
                "fecha_completado": reg.fecha_completado.isoformat() if reg.fecha_completado else None,
                "fecha_entregado": reg.fecha_entregado.isoformat() if reg.fecha_entregado else None,
                "fecha_facturado": reg.fecha_facturado.isoformat() if reg.fecha_facturado else None,
                "descripcion": reg.descripcion or "",
                "observaciones": reg.observaciones or "",
                "id_tipo": reg.id_tipo,
                "tipo_servicio": tipo_obj.nombre if tipo_obj else "Servicio General",
                "kilometraje": (
                    reg.kilometraje
                    if reg.kilometraje is not None
                    else (vehiculo.kilometraje if vehiculo and vehiculo.kilometraje is not None else 0)
                ),
                "costo_total": round(costo_final, 2),
                "id_factura": reg.id_factura,
                "detalles": detalles_dto,
                "estado": reg.estado if reg.estado is not None else 0,
                "estado_pago": reg.estado_pago,
                "monto_pagado": round(float(reg.monto_pagado or 0), 2),
                "saldo_pendiente": round(max(0, costo_final - float(reg.monto_pagado or 0)), 2),
                "revision_estado": reg.revision_estado,
                "estado_legacy": reg.estado_legacy,
                "flujo_integrado": reg.flujo_integrado,
            }
            if incluir_imagen:
                item["ruta_imagen_vehiculo"] = vehiculo.ruta_imagen_vehiculo if vehiculo else None
            out.append(item)
        return out

    @staticmethod
    def listar_todos_dto(
        db: Session,
        *,
        estado: Optional[int] = None,
        fecha_inicio: Optional[str] = None,
        fecha_fin: Optional[str] = None,
        offset: int = 0,
        limit: Optional[int] = None,
        incluir_imagen: bool = True,
    ) -> List[Dict[str, Any]]:
        estado_val, fi, ff = RegistroService._validar_filtros_listado(
            estado=estado, fecha_inicio=fecha_inicio, fecha_fin=fecha_fin
        )
        query = scoped_query(db, Registro)
        if estado_val is not None:
            query = query.filter(Registro.estado == estado_val)
        if fi is not None:
            query = query.filter(Registro.fecha >= fi)
        if ff is not None:
            query = query.filter(Registro.fecha <= ff)
        query = query.order_by(Registro.id_registro.desc())
        if offset and offset > 0:
            query = query.offset(offset)
        if limit is not None and limit > 0:
            query = query.limit(limit)
        regs = query.all()
        return RegistroService.construir_listados_batch(db, regs, incluir_imagen=incluir_imagen)

    @staticmethod
    def contar_todos(
        db: Session,
        *,
        estado: Optional[int] = None,
        fecha_inicio: Optional[str] = None,
        fecha_fin: Optional[str] = None,
    ) -> int:
        estado_val, fi, ff = RegistroService._validar_filtros_listado(
            estado=estado, fecha_inicio=fecha_inicio, fecha_fin=fecha_fin
        )
        query = scoped_query(db, Registro)
        if estado_val is not None:
            query = query.filter(Registro.estado == estado_val)
        if fi is not None:
            query = query.filter(Registro.fecha >= fi)
        if ff is not None:
            query = query.filter(Registro.fecha <= ff)
        return int(query.count())

    @staticmethod
    def obtener_por_id_dto(db: Session, id_registro: int) -> Dict[str, Any]:
        reg = scoped_query(db, Registro).filter(Registro.id_registro == id_registro).first()
        if not reg:
            raise EntityNotFoundError("Registro", id_registro)
        return RegistroService.construir_listado_dto(db, reg)

    @staticmethod
    def listar_por_cliente(db: Session, id_cliente: int) -> List[Dict[str, Any]]:
        regs = (
            scoped_query(db, Registro)
            .join(Vehiculo, Registro.id_vehiculo == Vehiculo.id_vehiculo)
            .filter(Vehiculo.id_usuario == id_cliente)
            .order_by(Registro.id_registro.desc())
            .all()
        )
        return RegistroService.construir_listados_batch(db, regs)

    @staticmethod
    def listar_por_encargado(db: Session, id_encargado: int) -> List[Dict[str, Any]]:
        from app.modules.taller.models import OrdenMecanico
        ids_equipo = [
            row[0]
            for row in db.query(OrdenMecanico.id_registro)
            .filter(OrdenMecanico.id_mecanico == id_encargado, OrdenMecanico.activo == True)  # noqa: E712
            .all()
        ]
        ids_con_cualquier_mec = [
            row[0]
            for row in db.query(OrdenMecanico.id_registro)
            .filter(OrdenMecanico.activo == True)  # noqa: E712
            .distinct()
            .all()
        ]
        sin_asignar = Registro.id_encargado.is_(None)
        if ids_con_cualquier_mec:
            sin_asignar = sin_asignar & (~Registro.id_registro.in_(ids_con_cualquier_mec))
        cond = (Registro.id_encargado == id_encargado) | sin_asignar
        if ids_equipo:
            cond = cond | Registro.id_registro.in_(ids_equipo)
        regs = (
            scoped_query(db, Registro)
            .filter(cond)
            .order_by(Registro.id_registro.desc())
            .all()
        )
        return RegistroService.construir_listados_batch(db, regs)

    @staticmethod
    def buscar_por_placa(db: Session, placa: str) -> List[Dict[str, Any]]:
        q = (placa or "").strip().upper()
        regs = (
            scoped_query(db, Registro)
            .join(Vehiculo, Registro.id_vehiculo == Vehiculo.id_vehiculo)
            .filter(func.upper(Vehiculo.placa).contains(q))
            .order_by(Registro.id_registro.desc())
            .all()
        )
        return RegistroService.construir_listados_batch(db, regs)

    @staticmethod
    def buscar_por_nombre_cliente(db: Session, nombre: str) -> List[Dict[str, Any]]:
        q = (nombre or "").strip().lower()
        regs = (
            scoped_query(db, Registro)
            .join(Vehiculo, Registro.id_vehiculo == Vehiculo.id_vehiculo)
            .join(Usuario, Vehiculo.id_usuario == Usuario.id_usuario)
            .filter(func.lower(Usuario.nombre_completo).contains(q))
            .order_by(Registro.id_registro.desc())
            .all()
        )
        return RegistroService.construir_listados_batch(db, regs)

    @staticmethod
    def asociar_factura(db: Session, id_registro: int, id_factura: int) -> Dict[str, Any]:
        from app.modules.inventario.models import MovimientoKardex, ReservaRepuesto
        from app.modules.inventario.movimientos import OperacionInventario, bloquear_orden

        reg = bloquear_orden(db, id_registro)
        factura = scoped_query(db, Factura).filter(Factura.id_factura == id_factura).first()
        if not factura:
            raise EntityNotFoundError("Factura", id_factura)

        if reg.estado == EstadoOrden.ENTREGADA:
            raise BusinessValidationError("No se puede asociar un comprobante a una orden ya entregada")
        if float(reg.monto_pagado or 0) > 0:
            raise BusinessValidationError("No se puede reemplazar el comprobante de una orden con pagos")
        if db.query(Registro).filter(Registro.id_factura == id_factura, Registro.id_registro != id_registro).first():
            raise BusinessValidationError("El comprobante ya pertenece a otra orden")
        if str(factura.origen_venta or "").strip().upper() == "INVENTARIO":
            raise BusinessValidationError("No se puede asociar una factura de venta directa de inventario a una orden de taller")

        if reg.flujo_integrado:
            tiene_presupuesto = (
                db.query(Presupuesto.id_presupuesto)
                .filter(Presupuesto.id_registro == id_registro, Presupuesto.estado != "RECHAZADO")
                .first()
                is not None
            )
            tiene_reservas = (
                db.query(ReservaRepuesto.id_reserva)
                .filter(
                    ReservaRepuesto.id_registro == id_registro,
                    ReservaRepuesto.estado.in_(("RESERVADO", "RETIRADO")),
                )
                .first()
                is not None
            )
            tiene_kardex = (
                db.query(MovimientoKardex.id_movimiento)
                .filter(MovimientoKardex.id_registro == id_registro)
                .first()
                is not None
            )
            if tiene_presupuesto or tiene_reservas or tiene_kardex:
                raise BusinessValidationError(
                    "La orden con flujo integrado ya tiene presupuesto, reservas o movimientos de inventario asociados"
                )

        for detail in db.query(DetalleFactura).filter_by(id_factura=id_factura).all():
            operation = db.get(OperacionInventario, f"detalle:{detail.id_detalle}")
            if operation and operation.resultado.get("id_movimiento"):
                mov = db.get(MovimientoKardex, operation.resultado["id_movimiento"])
                if mov and mov.id_registro != id_registro:
                    raise BusinessValidationError(
                        "La factura contiene movimientos de inventario de otro contexto y no puede reasignarse a esta orden"
                    )

        reg.id_factura = id_factura
        if factura.costo_total and factura.costo_total > 0:
            from app.modules.taller.repuestos_orden import total_adicionales_cobro_orden
            reg.costo_total = round(float(factura.costo_total) + total_adicionales_cobro_orden(db, id_registro), 2)
        db.commit()
        db.refresh(reg)
        return RegistroService.construir_listado_dto(db, reg)

    @staticmethod
    def cambiar_estado(db: Session, id_registro: int, nuevo_estado: int) -> Dict[str, Any]:
        reg = scoped_query(db, Registro).filter(Registro.id_registro == id_registro).with_for_update(of=Registro).first()
        if not reg:
            raise EntityNotFoundError("Registro", id_registro)

        # Regla de Proceso 2.1: Bloquear avance si la recepción no está completa (4 fotos y firma)
        if reg.estado == EstadoOrden.PENDIENTE and nuevo_estado != EstadoOrden.PENDIENTE:
            rec = (
                scoped_query(db, RecepcionVehiculo)
                .filter(RecepcionVehiculo.id_registro == id_registro)
                .first()
            )
            if not rec:
                rec = (
                    scoped_query(db, RecepcionVehiculo)
                    .filter(RecepcionVehiculo.id_vehiculo == reg.id_vehiculo)
                    .order_by(RecepcionVehiculo.fecha_ingreso.desc())
                    .first()
                )
            if rec and not rec.esta_completa:
                faltantes_txt = ", ".join(rec.faltantes)
                raise BusinessValidationError(
                    f"Proceso 2.1: No se permite avanzar la orden a la siguiente fase sin completar la recepción. Faltan: {faltantes_txt}"
                )

        if reg.flujo_integrado:
            from app.modules.taller.flujo import validar_etapa
            if nuevo_estado == 3 and reg.estado != 3:
                raise BusinessValidationError("Registre la entrega con la firma y datos de quien recibe")
            if nuevo_estado == 1: validar_etapa(db, reg, "diagnostico")
            if nuevo_estado == 2: validar_etapa(db, reg, "cobro")
        if nuevo_estado == EstadoOrden.ENTREGADA:
            costo_efectivo = float(reg.costo_total or 0.0)
            if costo_efectivo <= 0:
                costo_efectivo = float(RegistroService.construir_listado_dto(db, reg).get("costo_total") or 0.0)
            if costo_efectivo > 0 and reg.estado_pago != EstadoPago.PAGADO:
                raise BusinessValidationError("No se puede entregar una orden con saldo pendiente")
        estado_anterior = reg.estado
        aplicar_estado(reg, nuevo_estado)
        if estado_anterior != reg.estado:
            from app.modules.sistema.auditoria import registrar_auditoria
            from app.modules.taller.extensiones import notificar_cambio_estado_cliente
            actor = db.info.get("actor")
            registrar_auditoria(
                db,
                actor.id_usuario if actor else None,
                "ORDEN_ESTADO_CAMBIADO",
                "Registro",
                reg.id_registro,
                f"Orden #{reg.id_registro} cambió de estado {estado_anterior} -> {reg.estado}",
            )
            notificar_cambio_estado_cliente(db, reg, estado_anterior, reg.estado)

        db.commit()
        db.refresh(reg)
        dto = RegistroService.construir_listado_dto(db, reg)

        # Enviar el comprobante al entregar, sin registrar un cobro adicional.
        if nuevo_estado == EstadoOrden.ENTREGADA and dto.get("cliente_correo"):
            try:
                email_service.enviar_factura_mantenimiento(
                    destinatario=dto["cliente_correo"],
                    nombre_cliente=dto["nombre_cliente"],
                    cedula_cliente=dto.get("cliente_cedula"),
                    telefono_cliente=dto.get("cliente_telefono"),
                    direccion_cliente=dto.get("cliente_direccion"),
                    id_factura=dto.get("id_factura") or reg.id_registro,
                    vehiculo_desc=f"{dto.get('marca_vehiculo', '')} {dto.get('modelo_vehiculo', '')}".strip(),
                    placa=dto.get("placa", ""),
                    encargado=dto.get("nombre_encargado", ""),
                    tipo_servicio=dto.get("tipo_servicio", "Mantenimiento"),
                    observaciones=dto.get("observaciones"),
                    detalles=dto.get("detalles", []),
                    costo_total=dto.get("costo_total", 0.0),
                )
            except Exception as exc:
                logger.warning(f"No se pudo enviar correo de factura para registro {id_registro}: {exc}")

        return dto

    @staticmethod
    def reemplazar_detalles_factura(db: Session, id_registro: int, payload: Any, actor_id: Optional[int] = None) -> Dict[str, Any]:
        """P0-04: Actualiza los ítems de factura de una orden sin pagos registrados, sincronizando stock y totales en servidor."""
        from decimal import Decimal, ROUND_HALF_UP
        from app.modules.inventario.models import Producto, ReservaRepuesto
        from app.modules.inventario.movimientos import (
            asegurar_consumo,
            bloquear_orden,
            bloquear_productos_ordenados,
            consumo_neto,
            devoluciones_orden,
            mover,
        )

        reg = bloquear_orden(db, id_registro)
        if reg.estado == EstadoOrden.ENTREGADA:
            raise BusinessValidationError("La orden ya fue entregada; no se pueden modificar sus detalles")
        if float(reg.monto_pagado or 0.0) > 0:
            raise BusinessValidationError("La orden tiene pagos registrados; no se pueden modificar sus detalles")

        veh = reg.vehiculo or db.query(Vehiculo).filter(Vehiculo.id_vehiculo == reg.id_vehiculo).first()
        cliente = veh.usuario if veh else None
        if not reg.id_factura:
            fac = Factura(
                fecha_emision=datetime.now(),
                id_usuario=cliente.id_usuario if cliente else None,
                costo_total=0.0,
                cliente_nombre=cliente.nombre_completo if cliente else "Cliente Taller",
                cliente_cedula=cliente.cedula if cliente else None,
                cliente_telefono=cliente.telefono if cliente else None,
                cliente_correo=cliente.correo if cliente else None,
                cliente_direccion=cliente.direccion if cliente else None,
                cliente_tipo="SISTEMA" if cliente else "EXTERNO",
                origen_venta="TALLER",
            )
            db.add(fac)
            db.flush()
            reg.id_factura = fac.id_factura
        else:
            fac = db.query(Factura).filter(Factura.id_factura == reg.id_factura).first()
            if not fac:
                raise EntityNotFoundError("Factura", reg.id_factura)

        productos_previos = {
            d.id_producto
            for d in db.query(DetalleFactura).filter(DetalleFactura.id_factura == fac.id_factura).all()
            if d.id_producto
        }
        db.query(DetalleFactura).filter(DetalleFactura.id_factura == fac.id_factura).delete()
        db.flush()

        nuevos_productos: Dict[int, int] = {}
        total_fac = Decimal("0.00")
        for item in (payload.detalles or []):
            desc = (item.descripcion or "").strip()
            if not desc:
                raise BusinessValidationError("Cada ítem debe tener una descripción")
            es_desc = desc.upper().startswith("[DESC")
            cant = int(item.cantidad)
            pu = Decimal(str(item.precio_unitario))
            if es_desc:
                if item.id_producto is not None:
                    raise BusinessValidationError("Un descuento no puede estar vinculado a un producto de inventario")
                if pu > 0:
                    raise BusinessValidationError("El monto de un descuento no puede ser positivo")
            elif pu < 0:
                raise BusinessValidationError("El precio unitario no puede ser negativo salvo en descuentos")
            if item.id_producto:
                prod = db.query(Producto).filter(Producto.id_producto == item.id_producto).first()
                if not prod:
                    raise EntityNotFoundError("Producto", item.id_producto)
                if prod.activo is False and cant > 0 and item.id_producto not in productos_previos:
                    raise BusinessValidationError(f"El producto '{prod.nombre}' está desactivado y no puede agregarse")
                nuevos_productos[item.id_producto] = nuevos_productos.get(item.id_producto, 0) + cant
            sub = (Decimal(cant) * pu).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            total_fac += sub
            db.add(
                DetalleFactura(
                    id_factura=fac.id_factura,
                    id_producto=item.id_producto,
                    descripcion=desc,
                    cantidad=cant,
                    precio_unitario=float(pu.quantize(Decimal("0.01"))),
                    subtotal=float(sub),
                )
            )
        db.flush()

        # Sincronizar inventario en orden determinístico por id_producto (locks ordenados antes del ciclo)
        todos_ids = sorted(productos_previos | set(nuevos_productos.keys()))
        productos_map = bloquear_productos_ordenados(db, todos_ids) if todos_ids else {}
        for pid in todos_ids:
            req_cant = nuevos_productos.get(pid, 0)
            retirado = int(
                db.query(func.coalesce(func.sum(ReservaRepuesto.cantidad), 0))
                .filter(
                    ReservaRepuesto.id_registro == reg.id_registro,
                    ReservaRepuesto.id_producto == pid,
                    ReservaRepuesto.estado == "RETIRADO",
                )
                .scalar()
                or 0
            )
            retirado_vigente = max(0, retirado - devoluciones_orden(db, reg.id_registro, pid))
            objetivo = max(req_cant, retirado_vigente)
            actual = consumo_neto(db, reg.id_registro, pid)
            if objetivo > actual:
                asegurar_consumo(db, reg.id_registro, pid, objetivo, "DETALLE_FACTURA", actor_id)
            elif objetivo < actual:
                mover(
                    db,
                    productos_map[pid],
                    actual - objetivo,
                    "ANULACION_DETALLE_ORDEN",
                    actor_id,
                    orden=reg.id_registro,
                    motivo=f"Ajuste de detalles en orden #{reg.id_registro}",
                )

        if total_fac < Decimal("0.00"):
            raise BusinessValidationError("Los descuentos no pueden superar el subtotal de la orden")
        from app.modules.taller.repuestos_orden import total_adicionales_cobro_orden
        fac.costo_total = float(total_fac)
        reg.costo_total = round(float(fac.costo_total) + total_adicionales_cobro_orden(db, reg.id_registro), 2)
        if payload.observaciones is not None:
            reg.observaciones = payload.observaciones
        db.commit()
        db.refresh(reg)
        return RegistroService.construir_listado_dto(db, reg)

    @staticmethod
    def eliminar(db: Session, id_registro: int) -> None:
        from app.modules.finanzas.models import MovimientoCaja
        from app.modules.inventario.models import MovimientoKardex
        from app.modules.inventario.movimientos import liberar_reservas_orden
        from app.modules.sistema.auditoria import registrar_auditoria

        reg = scoped_query(db, Registro).filter(Registro.id_registro == id_registro).first()
        if not reg:
            raise EntityNotFoundError("Registro", id_registro)
        if reg.estado not in (EstadoOrden.PENDIENTE, EstadoOrden.EN_PROCESO):
            raise BusinessValidationError(
                "Solo se pueden eliminar órdenes de trabajo en estado Pendiente o En proceso"
            )
        tiene_pago = (
            db.query(PagoOrden.id_pago)
            .filter(PagoOrden.id_registro == id_registro)
            .first()
            is not None
        )
        tiene_caja = (
            db.query(MovimientoCaja.id_movimiento)
            .filter(MovimientoCaja.id_registro == id_registro)
            .first()
            is not None
        )
        if float(reg.monto_pagado or 0) > 0 or tiene_pago or tiene_caja:
            raise BusinessValidationError(
                "No se puede eliminar una orden con pagos o movimientos de caja registrados"
            )
        tiene_kardex = (
            db.query(MovimientoKardex.id_movimiento)
            .filter(MovimientoKardex.id_registro == id_registro)
            .first()
        )
        if tiene_kardex:
            raise BusinessValidationError(
                "No se puede eliminar una orden con movimientos de inventario registrados en Kardex"
            )
        actor = db.info.get("actor")
        actor_id = actor.id_usuario if actor else None
        # Liberar reservas activas antes de eliminar la orden para no congelar stock_reservado
        liberar_reservas_orden(
            db,
            reg.id_registro,
            motivo=f"Eliminación de orden #{reg.id_registro}",
            actor_id=actor_id,
        )
        # Eliminar diagnósticos y recepciones vinculados a la orden para no dejar registros huérfanos
        for diag in db.query(DiagnosticoVehiculo).filter(DiagnosticoVehiculo.id_registro == id_registro).all():
            db.delete(diag)
        for rec in db.query(RecepcionVehiculo).filter(RecepcionVehiculo.id_registro == id_registro).all():
            db.delete(rec)
        # Si existe una factura borrador exclusiva de esta orden sin pagos, desvincularla y limpiarla
        id_fac = reg.id_factura
        if id_fac is not None:
            otra_orden = (
                db.query(Registro.id_registro)
                .filter(Registro.id_factura == id_fac, Registro.id_registro != id_registro)
                .first()
            )
            if otra_orden is None:
                reg.id_factura = None
                db.flush()
                fac = db.query(Factura).filter(Factura.id_factura == id_fac).first()
                if fac is not None:
                    db.delete(fac)
        registrar_auditoria(
            db,
            actor_id,
            "ORDEN_ELIMINADA",
            "Registro",
            reg.id_registro,
            f"Orden #{reg.id_registro} eliminada (reservas activas liberadas)",
        )
        db.delete(reg)
        db.commit()

    @staticmethod
    def actualizar_estimacion(db: Session, id_registro: int, payload: Any, actor_id: int) -> Dict[str, Any]:
        """RF-15 / HU-17: Actualiza la fecha y horas estimadas de una orden abierta."""
        reg = scoped_query(db, Registro).filter(Registro.id_registro == id_registro).first()
        if not reg:
            raise EntityNotFoundError("Registro", id_registro)
        if reg.estado == EstadoOrden.ENTREGADA:
            raise BusinessValidationError("No se puede modificar la estimación de una orden ya entregada")

        fecha_ingreso = reg.fecha or date.today()
        if payload.fecha_entrega_estimada is not None:
            reg.fecha_entrega_estimada = RegistroService._parse_estimada_estricta(
                payload.fecha_entrega_estimada, fecha_ingreso
            )
        if payload.horas_estimadas is not None:
            if float(payload.horas_estimadas) <= 0:
                raise BusinessValidationError("Las horas estimadas deben ser mayores a cero")
            reg.horas_estimadas = round(float(payload.horas_estimadas), 2)
        if getattr(payload, "motivo", None):
            reg.motivo_ajuste_estimacion = payload.motivo.strip()

        from app.modules.sistema.auditoria import registrar_auditoria
        registrar_auditoria(
            db,
            actor_id,
            "ORDEN_ESTIMACION_ACTUALIZADA",
            "Registro",
            reg.id_registro,
            f"Estimación actualizada para orden #{reg.id_registro}: "
            f"entrega={reg.fecha_entrega_estimada.isoformat() if reg.fecha_entrega_estimada else 'N/A'}, "
            f"horas={reg.horas_estimadas}"
            + (f", motivo={reg.motivo_ajuste_estimacion}" if reg.motivo_ajuste_estimacion else ""),
        )
        db.commit()
        db.refresh(reg)
        return RegistroService.construir_listado_dto(db, reg)

    @staticmethod
    def reporte_trabajos(
        db: Session,
        fecha_inicio: Optional[str] = None,
        fecha_fin: Optional[str] = None,
        estado: Optional[int] = None,
        id_encargado: Optional[int] = None,
        id_tipo: Optional[int] = None,
    ) -> Dict[str, Any]:
        """RF-54 / HU-65: Genera reporte consolidado de trabajos por período y filtros."""
        fi: Optional[date] = None
        ff: Optional[date] = None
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

        query = scoped_query(db, Registro)
        if fi:
            query = query.filter(Registro.fecha >= fi)
        if ff:
            query = query.filter(Registro.fecha <= ff)
        if estado is not None:
            if estado not in (0, 1, 2, 3):
                raise BusinessValidationError("Estado de trabajo inválido")
            query = query.filter(Registro.estado == estado)
        if id_encargado is not None:
            query = query.filter(Registro.id_encargado == id_encargado)
        if id_tipo is not None:
            query = query.filter(Registro.id_tipo == id_tipo)

        regs = query.order_by(Registro.fecha.desc(), Registro.id_registro.desc()).all()
        conteo = {0: 0, 1: 0, 2: 0, 3: 0}
        total_facturado = 0.0
        total_cobrado = 0.0
        total_pendiente = 0.0
        horas_totales = 0.0
        items = []

        for reg in regs:
            dto = RegistroService.construir_listado_dto(db, reg)
            est = int(dto.get("estado") or 0)
            conteo[est] = conteo.get(est, 0) + 1
            costo = float(dto.get("costo_total") or 0.0)
            pagado = float(dto.get("monto_pagado") or 0.0)
            saldo = float(dto.get("saldo_pendiente") or 0.0)
            horas_orden = sum(
                float(b.horas_trabajadas or 0.0)
                for b in db.query(BitacoraReparacion).filter(BitacoraReparacion.id_registro == reg.id_registro).all()
            )
            total_facturado += costo
            total_cobrado += pagado
            total_pendiente += saldo
            horas_totales += horas_orden
            items.append({
                **dto,
                "horas_trabajadas": round(horas_orden, 2),
            })

        return {
            "filtros": {
                "fecha_inicio": fi.isoformat() if fi else None,
                "fecha_fin": ff.isoformat() if ff else None,
                "estado": estado,
                "id_encargado": id_encargado,
                "id_tipo": id_tipo,
            },
            "resumen": {
                "total_ordenes": len(items),
                "total_facturado": round(total_facturado, 2),
                "total_cobrado": round(total_cobrado, 2),
                "total_pendiente": round(total_pendiente, 2),
                "horas_trabajadas_totales": round(horas_totales, 2),
                "conteo_por_estado": {
                    "pendiente": conteo[0],
                    "en_proceso": conteo[1],
                    "finalizada": conteo[2],
                    "entregada": conteo[3],
                },
            },
            "items": items,
        }


class DiagnosticoService:
    @staticmethod
    def plantilla_8_sistemas() -> List[Dict[str, Any]]:
        """Retorna la lista de los 8 sistemas del auto y puntos de inspección sugeridos para el mecánico."""
        return [
            {
                "sistema": "MOTOR",
                "nombre": "1. Sistema de Motor",
                "descripcion": "Inspección de fugas, correas/cadenas, soportes, ruidos y componentes internos",
                "partes_sugeridas": [
                    "Aceite de motor y filtro",
                    "Fugas de aceite o refrigerante",
                    "Correa o cadena de distribución",
                    "Banda de accesorios",
                    "Soportes de motor",
                    "Bujías y bobinas de encendido",
                ],
            },
            {
                "sistema": "FRENOS",
                "nombre": "2. Sistema de Frenos",
                "descripcion": "Revisión de fricción, hidráulica y discos/tambores",
                "partes_sugeridas": [
                    "Pastillas de freno delanteras",
                    "Pastillas o zapatas traseras",
                    "Discos y tambores de freno",
                    "Líquido de frenos (nivel y punto de ebullición)",
                    "Mangueras y tuberías de freno",
                    "Freno de estacionamiento (mano)",
                ],
            },
            {
                "sistema": "SUSPENSION",
                "nombre": "3. Sistema de Suspensión",
                "descripcion": "Amortiguación, estabilidad y articulaciones",
                "partes_sugeridas": [
                    "Amortiguadores delanteros",
                    "Amortiguadores traseros",
                    "Bases y rodamientos de amortiguador",
                    "Bujes de horquillas/trapecios",
                    "Rótulas y terminales",
                    "Barras estabilizadoras y enlaces",
                ],
            },
            {
                "sistema": "DIRECCION",
                "nombre": "4. Sistema de Dirección",
                "descripcion": "Mecanismo de guiado y asistencia hidráulica o electro-asistida",
                "partes_sugeridas": [
                    "Caja o cremallera de dirección",
                    "Terminales axiales y de dirección",
                    "Líquido o asistencia de dirección",
                    "Alineación y juego de volante",
                ],
            },
            {
                "sistema": "TRANSMISION",
                "nombre": "5. Sistema de Transmisión",
                "descripcion": "Tracción, caja de cambios y embrague",
                "partes_sugeridas": [
                    "Embrague (disco, plato y collarín)",
                    "Fluido de transmisión (manual o automática)",
                    "Juntas homocinéticas y fuelles/guardapolvos",
                    "Soportes de transmisión",
                ],
            },
            {
                "sistema": "SISTEMA_ELECTRICO",
                "nombre": "6. Sistema Eléctrico",
                "descripcion": "Batería, carga, arranque, cableado y alumbrado",
                "partes_sugeridas": [
                    "Batería (voltaje y estado de salud)",
                    "Alternador y sistema de carga",
                    "Motor de arranque",
                    "Luces altas, bajas, direccionales y freno",
                    "Fusibles y arneses eléctricos",
                ],
            },
            {
                "sistema": "CLIMATIZACION",
                "nombre": "7. Sistema de Climatización (A/C y Calefacción)",
                "descripcion": "Compresor, refrigerante y flujo de aire de cabina",
                "partes_sugeridas": [
                    "Compresor de A/C",
                    "Presión de gas refrigerante",
                    "Filtro de cabina/polen",
                    "Ventilador/blower y calefacción",
                ],
            },
            {
                "sistema": "ESCAPE_EMISIONES",
                "nombre": "8. Sistema de Escape y Emisiones",
                "descripcion": "Gases de combustión, catalizador y sensores",
                "partes_sugeridas": [
                    "Convertidor catalítico",
                    "Sensores de oxígeno (O2)",
                    "Silenciador y tubería de escape",
                    "Fugas de gases o soportes de escape",
                ],
            },
        ]

    @staticmethod
    def crear(db: Session, payload: Any) -> DiagnosticoVehiculo:
        vehiculo = scoped_query(db, Vehiculo).filter(Vehiculo.id_vehiculo == payload.id_vehiculo).first()
        if not vehiculo:
            raise EntityNotFoundError("Vehículo", payload.id_vehiculo)

        mecanico = scoped_query(db, Usuario).filter(Usuario.id_usuario == payload.id_mecanico).first()
        if not mecanico:
            raise EntityNotFoundError("Responsable del diagnóstico", payload.id_mecanico)
        if not any(link.estado == 1 and link.rol and link.rol.nombre in ("ADMIN", "MECANICO") for link in mecanico.roles):
            raise BusinessValidationError("El responsable debe ser un mecánico o administrador activo")
        if not payload.id_registro and not payload.id_recepcion:
            raise BusinessValidationError("Seleccione la orden o recepción correspondiente al diagnóstico")
        rec = None
        if payload.id_recepcion:
            rec = scoped_query(db, RecepcionVehiculo).filter_by(id_recepcion=payload.id_recepcion).first()
            if not rec or rec.id_vehiculo != payload.id_vehiculo:
                raise BusinessValidationError("La recepción no corresponde al vehículo del diagnóstico")
            if payload.id_registro and rec.id_registro != payload.id_registro:
                raise BusinessValidationError("La recepción no corresponde a la orden del diagnóstico")
            payload.id_registro = rec.id_registro
        reg = scoped_query(db, Registro).filter_by(id_registro=payload.id_registro).first()
        if not reg or reg.id_vehiculo != payload.id_vehiculo:
            raise BusinessValidationError("El diagnóstico debe corresponder a la orden y vehículo seleccionados")
        if reg.estado in (EstadoOrden.FINALIZADA, EstadoOrden.ENTREGADA):
            raise BusinessValidationError("No se puede diagnosticar una orden finalizada o entregada")
        if rec is None:
            rec = scoped_query(db, RecepcionVehiculo).filter_by(id_registro=reg.id_registro).order_by(RecepcionVehiculo.id_recepcion.desc()).first()
        if not rec or not rec.esta_completa:
            raise BusinessValidationError("Complete la recepción con las cuatro fotos y la firma del cliente")
        payload.id_recepcion = rec.id_recepcion
        if payload.kilometraje_ingreso is not None and payload.kilometraje_ingreso < rec.kilometraje:
            raise BusinessValidationError("El kilometraje del diagnóstico no puede ser menor al de recepción")
        if not any(str(text or "").strip() for text in (
            payload.observaciones_generales, payload.problemas_adicionales,
            payload.descripcion_escaner, *(d.observacion for d in payload.detalles),
        )):
            raise BusinessValidationError("Describa los hallazgos del diagnóstico")
        if payload.origen_diagnostico in ("ESCANER", "AMBOS") and not any(
            str(text or "").strip() for text in (payload.codigos_dtc, payload.descripcion_escaner)
        ):
            raise BusinessValidationError("Registre los códigos o resultados observados en el escáner")
        nuevo = DiagnosticoVehiculo(
            id_vehiculo=payload.id_vehiculo,
            id_mecanico=payload.id_mecanico,
            origen_diagnostico=payload.origen_diagnostico,
            id_registro=getattr(payload, "id_registro", None),
            id_recepcion=getattr(payload, "id_recepcion", None),
            fecha=datetime.now(),
            kilometraje_ingreso=payload.kilometraje_ingreso if payload.kilometraje_ingreso is not None else rec.kilometraje,
            escaner_utilizado=getattr(payload, "escaner_utilizado", None),
            codigos_dtc=getattr(payload, "codigos_dtc", None),
            descripcion_escaner=getattr(payload, "descripcion_escaner", None),
            observaciones_generales=payload.observaciones_generales,
            problemas_adicionales=getattr(payload, "problemas_adicionales", None),
            fotos_problemas=getattr(payload, "fotos_problemas", None),
        )
        db.add(nuevo)
        db.flush()

        detalles_email = []
        for det in (payload.detalles or []):
            d_obj = DetalleDiagnostico(
                id_diagnostico=nuevo.id_diagnostico,
                sistema=getattr(det, "sistema", "GENERAL") or "GENERAL",
                parte=det.parte,
                estado=det.estado,
                observacion=det.observacion,
                foto_evidencia=getattr(det, "foto_evidencia", None),
                requiere_repuesto=bool(getattr(det, "requiere_repuesto", False)),
            )
            db.add(d_obj)
            detalles_email.append({
                "sistema": d_obj.sistema,
                "parte": det.parte,
                "estado": det.estado,
                "observacion": det.observacion,
            })

        if payload.kilometraje_ingreso and (
            vehiculo.kilometraje is None or payload.kilometraje_ingreso > vehiculo.kilometraje
        ):
            vehiculo.kilometraje = payload.kilometraje_ingreso

        # Iniciar el trabajo cuando el diagnóstico se vincula a una orden pendiente.
        if nuevo.id_registro:
            reg = scoped_query(db, Registro).filter(Registro.id_registro == nuevo.id_registro).first()
            if reg and reg.estado == EstadoOrden.PENDIENTE:
                from app.modules.taller.extensiones import notificar_cambio_estado_cliente
                prev_estado = reg.estado
                aplicar_estado(reg, EstadoOrden.EN_PROCESO)
                notificar_cambio_estado_cliente(db, reg, prev_estado, reg.estado)

        db.commit()
        db.refresh(nuevo)

        # Enviar informe de diagnóstico por correo al dueño del auto
        try:
            dueno = vehiculo.usuario or scoped_query(db, Usuario).filter(Usuario.id_usuario == vehiculo.id_usuario).first()
            if dueno and dueno.correo:
                email_service.enviar_informe_diagnostico(
                    destinatario=dueno.correo,
                    nombre_cliente=dueno.nombre_completo,
                    nombre_mecanico=mecanico.nombre_completo if mecanico else "Mecánico Open Auto",
                    vehiculo_desc=f"{vehiculo.marca} {vehiculo.modelo}",
                    placa=vehiculo.placa,
                    kilometraje=nuevo.kilometraje_ingreso,
                    observaciones_generales=nuevo.observaciones_generales,
                    detalles=detalles_email,
                )
        except Exception as exc:
            logger.warning(f"No se pudo enviar correo de diagnóstico: {exc}")

        return nuevo

    @staticmethod
    def listar_por_vehiculo(db: Session, id_vehiculo: int) -> List[DiagnosticoVehiculo]:
        return (
            scoped_query(db, DiagnosticoVehiculo)
            .filter(DiagnosticoVehiculo.id_vehiculo == id_vehiculo)
            .order_by(DiagnosticoVehiculo.fecha.desc())
            .all()
        )

    @staticmethod
    def listar_por_mecanico(db: Session, id_mecanico: int) -> List[DiagnosticoVehiculo]:
        return (
            scoped_query(db, DiagnosticoVehiculo)
            .filter(DiagnosticoVehiculo.id_mecanico == id_mecanico)
            .order_by(DiagnosticoVehiculo.fecha.desc())
            .all()
        )

    @staticmethod
    def listar_por_registro(db: Session, id_registro: int) -> List[DiagnosticoVehiculo]:
        return (
            scoped_query(db, DiagnosticoVehiculo)
            .filter(DiagnosticoVehiculo.id_registro == id_registro)
            .order_by(DiagnosticoVehiculo.fecha.desc())
            .all()
        )

    @staticmethod
    def obtener_por_id(db: Session, id_diagnostico: int) -> DiagnosticoVehiculo:
        diag = (
            scoped_query(db, DiagnosticoVehiculo)
            .filter(DiagnosticoVehiculo.id_diagnostico == id_diagnostico)
            .first()
        )
        if not diag:
            raise EntityNotFoundError("Diagnóstico", id_diagnostico)
        return diag


class RecepcionService:
    @staticmethod
    def crear(db: Session, payload: Any) -> Dict[str, Any]:
        vehiculo = scoped_query(db, Vehiculo).filter(Vehiculo.id_vehiculo == payload.id_vehiculo).first()
        if not vehiculo:
            raise EntityNotFoundError("Vehículo", payload.id_vehiculo)

        km_ingreso = int(payload.kilometraje or 0)
        if vehiculo.kilometraje is None or km_ingreso > vehiculo.kilometraje:
            vehiculo.kilometraje = km_ingreso
            db.flush()
            AlertaMantenimientoService.verificar_y_enviar_alertas(db, vehiculo)

        actor = db.info.get("actor")
        encargado_id = payload.id_encargado or (actor.id_usuario if actor else None)

        id_reg = payload.id_registro
        if id_reg:
            orden = scoped_query(db, Registro).filter_by(id_registro=id_reg).first()
            if not orden or orden.id_vehiculo != payload.id_vehiculo:
                raise BusinessValidationError("La recepción debe corresponder a la orden y vehículo seleccionados")
            if orden.estado != EstadoOrden.PENDIENTE:
                raise BusinessValidationError("La recepción solo puede registrarse en una orden pendiente")
            if scoped_query(db, RecepcionVehiculo).filter_by(id_registro=id_reg).first():
                raise BusinessValidationError("La orden ya tiene recepción; actualice la existente")
            orden.kilometraje = km_ingreso
        if not id_reg and getattr(payload, "crear_orden_automatica", True):
            nueva_orden = Registro(
                fecha=date.today(),
                descripcion=f"Ingreso por recepción en taller ({payload.nivel_combustible} tanque)",
                observaciones=payload.danos_previos or payload.observaciones,
                costo_total=0.0,
                id_vehiculo=payload.id_vehiculo,
                id_encargado=encargado_id,
                kilometraje=km_ingreso,
                estado=EstadoOrden.PENDIENTE,
                flujo_integrado=True,
            )
            db.add(nueva_orden)
            db.flush()
            id_reg = nueva_orden.id_registro
            if encargado_id:
                from app.modules.taller.models import OrdenMecanico
                db.add(
                    OrdenMecanico(
                        id_registro=id_reg,
                        id_mecanico=encargado_id,
                        rol_orden="PRINCIPAL",
                        activo=True,
                        asignado_por=actor.id_usuario if actor else None,
                        fecha_asignacion=datetime.now(),
                    )
                )

        sin_danos = bool(getattr(payload, "sin_danos_previos", False))
        danos_txt = (payload.danos_previos or "").strip()
        obs_txt = (payload.observaciones or "").strip()
        luces_txt = (payload.luces_tablero or "").strip()
        # HU-12: Distinguir "sin daños" (sin_danos_previos=True o texto explícito) de "sin evaluación"
        # Si se envían explícitamente campos vacíos sin marcar sin_danos_previos y sin evidencias de ingreso, rechazar.
        campos_vacios_explicitos = (
            payload.danos_previos is not None
            and payload.observaciones is not None
            and not danos_txt
            and not obs_txt
            and not luces_txt
            and not sin_danos
        )
        if campos_vacios_explicitos:
            raise BusinessValidationError(
                "Registre la evaluación física del vehículo (daños previos, observaciones o marque 'sin daños previos')."
            )
        danos_guardar = danos_txt or ("Sin daños previos visibles" if sin_danos else payload.danos_previos)

        nueva_rec = RecepcionVehiculo(
            id_vehiculo=payload.id_vehiculo,
            id_encargado=encargado_id,
            id_registro=id_reg,
            fecha_ingreso=datetime.now(),
            kilometraje=km_ingreso,
            nivel_combustible=payload.nivel_combustible or "1/2",
            luces_tablero=payload.luces_tablero,
            danos_previos=danos_guardar,
            sin_danos_previos=sin_danos,
            foto_frente=payload.foto_frente,
            foto_posterior=payload.foto_posterior,
            foto_lateral_izq=payload.foto_lateral_izq,
            foto_lateral_der=payload.foto_lateral_der,
            firma_cliente=payload.firma_cliente,
            observaciones=payload.observaciones,
        )
        db.add(nueva_rec)
        db.commit()
        db.refresh(nueva_rec)
        return nueva_rec.to_dict()

    @staticmethod
    def actualizar(db: Session, id_recepcion: int, payload: Any) -> Dict[str, Any]:
        rec = scoped_query(db, RecepcionVehiculo).filter(RecepcionVehiculo.id_recepcion == id_recepcion).first()
        if not rec:
            raise EntityNotFoundError("Recepción", id_recepcion)

        datos = payload if isinstance(payload, dict) else payload.model_dump(exclude_unset=True)
        if rec.registro and rec.registro.estado != EstadoOrden.PENDIENTE:
            raise BusinessValidationError("La recepción no puede modificarse después de iniciar el diagnóstico")
        if "id_registro" in datos and datos["id_registro"] != rec.id_registro:
            raise BusinessValidationError("No se puede cambiar la orden de una recepción registrada")
        if "id_encargado" in datos and datos["id_encargado"] is not None and int(datos["id_encargado"]) != rec.id_encargado:
            actor = db.info.get("actor")
            if actor is not None and "ADMIN" not in actor.roles:
                from app.core.exceptions import PermissionDeniedError
                raise PermissionDeniedError("No puede reasignar el responsable de una recepción existente")
            rec.id_encargado = int(datos["id_encargado"])
        campos_editables = {
            "kilometraje",
            "nivel_combustible",
            "luces_tablero",
            "danos_previos",
            "sin_danos_previos",
            "foto_frente",
            "foto_posterior",
            "foto_lateral_izq",
            "foto_lateral_der",
            "firma_cliente",
            "observaciones",
        }
        for key, val in datos.items():
            if key in campos_editables and val is not None:
                setattr(rec, key, val)

        if rec.kilometraje and rec.vehiculo:
            if rec.vehiculo.kilometraje is None or rec.kilometraje > rec.vehiculo.kilometraje:
                rec.vehiculo.kilometraje = rec.kilometraje
        if rec.registro:
            rec.registro.kilometraje = rec.kilometraje

        db.commit()
        db.refresh(rec)
        return rec.to_dict()

    @staticmethod
    def obtener_por_id(db: Session, id_recepcion: int) -> Dict[str, Any]:
        rec = scoped_query(db, RecepcionVehiculo).filter(RecepcionVehiculo.id_recepcion == id_recepcion).first()
        if not rec:
            raise EntityNotFoundError("Recepción", id_recepcion)
        return rec.to_dict()

    @staticmethod
    def listar_todas(db: Session) -> List[Dict[str, Any]]:
        recs = scoped_query(db, RecepcionVehiculo).order_by(RecepcionVehiculo.fecha_ingreso.desc()).all()
        return [r.to_dict() for r in recs]

    @staticmethod
    def listar_por_vehiculo(db: Session, id_vehiculo: int) -> List[Dict[str, Any]]:
        recs = (
            scoped_query(db, RecepcionVehiculo)
            .filter(RecepcionVehiculo.id_vehiculo == id_vehiculo)
            .order_by(RecepcionVehiculo.fecha_ingreso.desc())
            .all()
        )
        return [r.to_dict() for r in recs]

    @staticmethod
    def obtener_por_registro(db: Session, id_registro: int) -> Optional[Dict[str, Any]]:
        rec = (
            scoped_query(db, RecepcionVehiculo)
            .filter(RecepcionVehiculo.id_registro == id_registro)
            .first()
        )
        return rec.to_dict() if rec else None

    @staticmethod
    def validar_completitud(db: Session, id_recepcion: int) -> Dict[str, Any]:
        rec = scoped_query(db, RecepcionVehiculo).filter(RecepcionVehiculo.id_recepcion == id_recepcion).first()
        if not rec:
            raise EntityNotFoundError("Recepción", id_recepcion)
        return {
            "id_recepcion": rec.id_recepcion,
            "completa": rec.esta_completa,
            "faltantes": rec.faltantes,
            "puede_avanzar_fase_b": rec.esta_completa,
        }


class PresupuestoService:
    @staticmethod
    def generar_numero_presupuesto(db: Session) -> str:
        from app.core.documentos import siguiente_numero
        return siguiente_numero(db, Presupuesto, "numero_presupuesto", "PRE")

    @staticmethod
    def crear(db: Session, payload: Any) -> Dict[str, Any]:
        reg = scoped_query(db, Registro).filter(Registro.id_registro == payload.id_registro).first()
        if not reg:
            raise EntityNotFoundError("Registro / Orden de trabajo", payload.id_registro)

        vehiculo = scoped_query(db, Vehiculo).filter(Vehiculo.id_vehiculo == payload.id_vehiculo).first()
        if not vehiculo:
            raise EntityNotFoundError("Vehículo", payload.id_vehiculo)

        reg = scoped_query(db, Registro).filter_by(id_registro=payload.id_registro).with_for_update(of=Registro).first()
        if reg.flujo_integrado:
            latest = scoped_query(db, Presupuesto).filter_by(id_registro=reg.id_registro).order_by(Presupuesto.id_presupuesto.desc()).first()
            if latest and latest.estado != "RECHAZADO":
                raise BusinessValidationError("Ya existe un presupuesto activo para esta orden")
            if not payload.items:
                raise BusinessValidationError("Agregue al menos un trabajo o repuesto al presupuesto")
        if reg.id_vehiculo != payload.id_vehiculo:
            raise BusinessValidationError("El presupuesto no corresponde al vehículo de la orden")
        from app.modules.taller.flujo import validar_etapa
        validar_etapa(db, reg, "presupuesto")
        if reg.flujo_integrado and reg.monto_pagado:
            raise BusinessValidationError("No se puede cambiar el presupuesto después de registrar pagos")
        for item in payload.items:
            if item.id_producto and item.cantidad != int(item.cantidad):
                raise BusinessValidationError("Los repuestos de inventario requieren unidades enteras")
        numero = PresupuestoService.generar_numero_presupuesto(db)
        descuento = float(payload.descuento or 0.0)
        costo_diag = float(payload.costo_diagnostico or 0.0)

        subtotal_mo = 0.0
        subtotal_rep = 0.0

        aprobar_directo = bool(getattr(payload, "aprobar_inmediatamente", False))
        presupuesto = Presupuesto(
            numero_presupuesto=numero,
            id_registro=payload.id_registro,
            id_vehiculo=payload.id_vehiculo,
            id_diagnostico=payload.id_diagnostico,
            id_usuario=payload.id_usuario,
            fecha_emision=datetime.now(),
            fecha_respuesta=datetime.now() if aprobar_directo else None,
            estado="APROBADO_TOTAL" if aprobar_directo else "BORRADOR",
            descuento=descuento,
            costo_diagnostico=costo_diag,
            observaciones=payload.observaciones,
        )
        db.add(presupuesto)
        db.flush()

        # Procesar items
        items_db = []
        for item in payload.items:
            cant = float(item.cantidad or 1.0)
            pu = float(item.precio_unitario or 0.0)
            subt = round(cant * pu, 2)
            tipo_item = str(item.tipo_item or "REPUESTO").upper()

            if tipo_item == "MANO_OBRA":
                subtotal_mo += subt
            else:
                subtotal_rep += subt

            nuevo_item = ItemPresupuesto(
                id_presupuesto=presupuesto.id_presupuesto,
                tipo_item=tipo_item,
                id_producto=item.id_producto,
                descripcion=item.descripcion.strip(),
                cantidad=cant,
                precio_unitario=pu,
                subtotal=subt,
                estado_aprobacion="APROBADO" if aprobar_directo else "PENDIENTE",
                es_adicional=bool(item.es_adicional),
            )
            items_db.append(nuevo_item)
            db.add(nuevo_item)

        presupuesto.subtotal_mano_obra = round(subtotal_mo, 2)
        presupuesto.subtotal_repuestos = round(subtotal_rep, 2)
        presupuesto.total_presupuestado = max(0.0, round(subtotal_mo + subtotal_rep - descuento, 2))
        presupuesto.total_aprobado = presupuesto.total_presupuestado if aprobar_directo else 0.0

        if aprobar_directo and reg:
            from app.modules.taller.repuestos_orden import total_adicionales_cobro_orden
            from app.modules.taller.pagos import recalcular_estado_pago_registro
            danos_aprobados = total_adicionales_cobro_orden(db, reg.id_registro)
            reg.costo_total = round(float(presupuesto.total_aprobado or 0.0) + danos_aprobados, 2)
            recalcular_estado_pago_registro(reg)
            if reg.estado == EstadoOrden.PENDIENTE or (reg.flujo_integrado and reg.estado == EstadoOrden.FINALIZADA):
                aplicar_estado(reg, EstadoOrden.EN_PROCESO)
            if bool(getattr(payload, "consumir_repuestos", False)):
                db.flush()
                from app.modules.taller.repuestos_orden import sincronizar_consumo_repuestos_orden
                actor = db.info.get("actor")
                sincronizar_consumo_repuestos_orden(
                    db,
                    reg,
                    actor.id_usuario if actor else None,
                    origen="PRESUPUESTO_APROBADO",
                    permitir_devolucion=False,
                )

        db.commit()
        db.refresh(presupuesto)
        return presupuesto.to_dict()

    @staticmethod
    def actualizar(db: Session, id_presupuesto: int, payload: Any) -> Dict[str, Any]:
        """Actualiza ítems, repuestos, precios, descuento y observaciones de un presupuesto abierto sin pagos."""
        p = scoped_query(db, Presupuesto).filter(Presupuesto.id_presupuesto == id_presupuesto).first()
        if not p:
            raise EntityNotFoundError("Presupuesto", id_presupuesto)

        reg = scoped_query(db, Registro).filter_by(id_registro=p.id_registro).with_for_update(of=Registro).first()
        if not reg:
            raise EntityNotFoundError("Registro / Orden de trabajo", p.id_registro)
        if reg.estado == EstadoOrden.ENTREGADA:
            raise BusinessValidationError("La orden ya fue entregada; no se puede editar el presupuesto")
        if float(reg.monto_pagado or 0.0) > 0:
            raise BusinessValidationError("La orden tiene pagos registrados; no se puede editar el presupuesto")
        if p.estado == "RECHAZADO":
            raise BusinessValidationError("Este presupuesto fue rechazado; crea uno nuevo para volver a cotizar")

        aprobar_directo = bool(getattr(payload, "aprobar_inmediatamente", False))
        consumir_auto = bool(getattr(payload, "consumir_repuestos", False))
        ya_aprobado = p.estado in ("APROBADO_TOTAL", "APROBADO_PARCIAL")
        queda_aprobado = ya_aprobado or aprobar_directo
        total_anterior = float(p.total_aprobado if ya_aprobado else p.total_presupuestado or 0.0)
        productos_candidatos: set[int] = set()

        if payload.descuento is not None:
            p.descuento = float(payload.descuento)
        if payload.costo_diagnostico is not None:
            p.costo_diagnostico = float(payload.costo_diagnostico)
        if payload.observaciones is not None:
            p.observaciones = payload.observaciones

        if payload.items is not None:
            if reg.flujo_integrado and not payload.items:
                raise BusinessValidationError("Agregue al menos un trabajo o repuesto al presupuesto")
            for item in payload.items:
                if not (item.descripcion or "").strip():
                    raise BusinessValidationError("Cada concepto del presupuesto debe tener una descripción")
                if item.id_producto and item.cantidad != int(item.cantidad):
                    raise BusinessValidationError("Los repuestos de inventario requieren unidades enteras")

            # Validar que no se reduzcan por debajo de lo ya retirado/consumido en bodega
            # (si consumir_repuestos=True y queda aprobado, el excedente se devuelve automáticamente)
            from app.modules.inventario.movimientos import consumo_neto
            from app.modules.inventario.models import Producto, ReservaRepuesto

            danos_aprobados_prod: Dict[int, int] = {}
            for da in (
                scoped_query(db, DanoAdicional)
                .filter_by(id_registro=reg.id_registro, estado="APROBADO")
                .all()
            ):
                if da.id_producto:
                    danos_aprobados_prod[da.id_producto] = danos_aprobados_prod.get(da.id_producto, 0) + 1

            nuevos_por_prod: Dict[int, int] = {}
            for item in payload.items:
                if item.id_producto:
                    nuevos_por_prod[item.id_producto] = nuevos_por_prod.get(item.id_producto, 0) + int(item.cantidad)

            previos_por_prod = {it.id_producto for it in (p.items or []) if it.id_producto}
            productos_candidatos = previos_por_prod | set(nuevos_por_prod.keys())
            if not (consumir_auto and queda_aprobado):
                for pid in sorted(productos_candidatos):
                    consumido = consumo_neto(db, reg.id_registro, pid)
                    cupo_nuevo = nuevos_por_prod.get(pid, 0) + danos_aprobados_prod.get(pid, 0)
                    if consumido > cupo_nuevo:
                        prod = db.query(Producto).filter(Producto.id_producto == pid).first()
                        nombre_prod = prod.nombre if prod else f"Producto #{pid}"
                        raise BusinessValidationError(
                            f"Ya se retiraron {consumido} unidad(es) de '{nombre_prod}' en esta orden. "
                            f"Devuelve el repuesto en bodega antes de reducirlo a {cupo_nuevo}."
                        )

            # Si había reservas activas (aún no retiradas) cuyo total excede la nueva cantidad, liberar el excedente
            from app.modules.inventario.movimientos import bloquear_productos_ordenados
            reservas_activas = (
                scoped_query(db, ReservaRepuesto)
                .filter(
                    ReservaRepuesto.id_registro == reg.id_registro,
                    ReservaRepuesto.estado == "RESERVADO",
                )
                .order_by(ReservaRepuesto.id_reserva.desc())
                .with_for_update(of=ReservaRepuesto)
                .all()
            )
            reservado_por_prod: Dict[int, List[ReservaRepuesto]] = {}
            for res in reservas_activas:
                reservado_por_prod.setdefault(res.id_producto, []).append(res)

            pids_bloquear = sorted(set(reservado_por_prod.keys()) | productos_candidatos)
            productos_bloqueados = bloquear_productos_ordenados(db, pids_bloquear) if pids_bloquear else {}
            ahora_lib = datetime.now()
            motivo_lib = f"Ajuste de presupuesto #{p.numero_presupuesto} en orden #{reg.id_registro}"[:255]

            for pid, res_list in reservado_por_prod.items():
                cupo_nuevo = nuevos_por_prod.get(pid, 0) + danos_aprobados_prod.get(pid, 0)
                consumido = consumo_neto(db, reg.id_registro, pid)
                max_reservable = max(0, cupo_nuevo - consumido)
                total_reservado = sum(int(r.cantidad or 0) for r in res_list)
                exceso = total_reservado - max_reservable
                if exceso > 0:
                    prod = productos_bloqueados.get(pid)
                    for res in res_list:
                        if exceso <= 0:
                            break
                        cant_res = int(res.cantidad or 0)
                        if cant_res <= exceso:
                            res.estado = "LIBERADO"
                            res.fecha_liberacion = ahora_lib
                            res.motivo_liberacion = motivo_lib
                            if prod:
                                prod.stock_reservado = max(0, int(prod.stock_reservado or 0) - cant_res)
                            exceso -= cant_res
                        else:
                            res.cantidad = cant_res - exceso
                            res.motivo_liberacion = motivo_lib
                            if prod:
                                prod.stock_reservado = max(0, int(prod.stock_reservado or 0) - exceso)
                            exceso = 0

            # Reemplazar ítems del presupuesto
            p.items.clear()
            db.flush()

            subtotal_mo = 0.0
            subtotal_rep = 0.0
            estado_item = "APROBADO" if queda_aprobado else "PENDIENTE"
            for item in payload.items:
                cant = float(item.cantidad or 1.0)
                pu = float(item.precio_unitario or 0.0)
                subt = round(cant * pu, 2)
                tipo_item = str(item.tipo_item or "REPUESTO").upper()
                if tipo_item == "MANO_OBRA":
                    subtotal_mo += subt
                else:
                    subtotal_rep += subt
                p.items.append(
                    ItemPresupuesto(
                        id_presupuesto=p.id_presupuesto,
                        tipo_item=tipo_item,
                        id_producto=item.id_producto,
                        descripcion=item.descripcion.strip(),
                        cantidad=cant,
                        precio_unitario=pu,
                        subtotal=subt,
                        estado_aprobacion=estado_item,
                        es_adicional=bool(item.es_adicional),
                    )
                )

            p.subtotal_mano_obra = round(subtotal_mo, 2)
            p.subtotal_repuestos = round(subtotal_rep, 2)

        p.total_presupuestado = max(
            0.0,
            round(float(p.subtotal_mano_obra or 0.0) + float(p.subtotal_repuestos or 0.0) - float(p.descuento or 0.0), 2),
        )

        if queda_aprobado:
            from app.modules.taller.repuestos_orden import total_adicionales_cobro_orden
            if not p.fecha_respuesta:
                p.fecha_respuesta = datetime.now()
            if payload.items is None and p.estado == "APROBADO_PARCIAL" and not aprobar_directo:
                aprobados_sub = sum(
                    float(item.subtotal or 0.0)
                    for item in p.items
                    if item.estado_aprobacion == "APROBADO"
                )
                p.total_aprobado = max(0.0, round(aprobados_sub - float(p.descuento or 0.0), 2))
            else:
                p.estado = "APROBADO_TOTAL"
                for item in p.items:
                    item.estado_aprobacion = "APROBADO"
                p.total_aprobado = p.total_presupuestado
            danos_aprobados = total_adicionales_cobro_orden(db, reg.id_registro)
            reg.costo_total = round(float(p.total_aprobado or 0.0) + danos_aprobados, 2)
            from app.modules.taller.pagos import recalcular_estado_pago_registro
            recalcular_estado_pago_registro(reg)
            if reg.estado == EstadoOrden.PENDIENTE:
                aplicar_estado(reg, EstadoOrden.EN_PROCESO)
            elif reg.estado == EstadoOrden.FINALIZADA:
                from app.modules.taller.flujo import registrar_cambio_relevante_trabajo
                actor = db.info.get("actor")
                registrar_cambio_relevante_trabajo(
                    db,
                    reg,
                    actor.id_usuario if actor else None,
                    f"Presupuesto #{p.numero_presupuesto} modificado",
                )
            if consumir_auto:
                db.flush()
                from app.modules.taller.repuestos_orden import sincronizar_consumo_repuestos_orden
                actor = db.info.get("actor")
                sincronizar_consumo_repuestos_orden(
                    db,
                    reg,
                    actor.id_usuario if actor else None,
                    origen="PRESUPUESTO_APROBADO",
                    permitir_devolucion=True,
                    productos_candidatos=productos_candidatos,
                )
        else:
            p.total_aprobado = 0.0

        # Eliminar nota de venta pendiente (sin pagos) para que el cobro se recalcule con el nuevo presupuesto
        notas_pendientes = (
            scoped_query(db, NotaDeVenta)
            .filter(NotaDeVenta.id_registro == reg.id_registro, NotaDeVenta.estado_pago == "PENDIENTE")
            .all()
        )
        for nota_p in notas_pendientes:
            db.delete(nota_p)

        from app.modules.sistema.auditoria import registrar_auditoria
        actor = db.info.get("actor")
        registrar_auditoria(
            db,
            actor.id_usuario if actor else None,
            "PRESUPUESTO_ACTUALIZADO",
            "Presupuesto",
            p.id_presupuesto,
            f"Orden #{reg.id_registro}: presupuesto {p.numero_presupuesto} actualizado (${total_anterior:.2f} -> ${p.total_presupuestado:.2f})",
        )

        db.commit()
        db.refresh(p)
        return p.to_dict()

    @staticmethod
    def obtener_por_id(db: Session, id_presupuesto: int) -> Dict[str, Any]:
        p = scoped_query(db, Presupuesto).filter(Presupuesto.id_presupuesto == id_presupuesto).first()
        if not p:
            raise EntityNotFoundError("Presupuesto", id_presupuesto)
        return p.to_dict()

    @staticmethod
    def listar_todos(db: Session) -> List[Dict[str, Any]]:
        pres = scoped_query(db, Presupuesto).order_by(Presupuesto.id_presupuesto.desc()).all()
        return [p.to_dict() for p in pres]

    @staticmethod
    def listar_por_registro(db: Session, id_registro: int) -> List[Dict[str, Any]]:
        pres = (
            scoped_query(db, Presupuesto)
            .filter(Presupuesto.id_registro == id_registro)
            .order_by(Presupuesto.id_presupuesto.desc())
            .all()
        )
        return [p.to_dict() for p in pres]

    @staticmethod
    def listar_por_vehiculo(db: Session, id_vehiculo: int) -> List[Dict[str, Any]]:
        pres = (
            scoped_query(db, Presupuesto)
            .filter(Presupuesto.id_vehiculo == id_vehiculo)
            .order_by(Presupuesto.id_presupuesto.desc())
            .all()
        )
        return [p.to_dict() for p in pres]

    @staticmethod
    def enviar_al_cliente(db: Session, id_presupuesto: int) -> Dict[str, Any]:
        p = scoped_query(db, Presupuesto).filter(Presupuesto.id_presupuesto == id_presupuesto).first()
        if not p:
            raise EntityNotFoundError("Presupuesto", id_presupuesto)
        if p.estado not in ("BORRADOR", "ENVIADO"):
            raise BusinessValidationError(f"No se puede enviar un presupuesto que ya está en estado {p.estado}.")

        p.estado = "ENVIADO"
        db.commit()
        db.refresh(p)
        return p.to_dict()

    @staticmethod
    def registrar_decision_cliente(db: Session, id_presupuesto: int, payload: Any) -> Dict[str, Any]:
        """
        Procesa la respuesta del cliente según el diagrama de flujo (Proceso 5):
        - APROBADO_TOTAL: Se aprueba la totalidad de repuestos y mano de obra -> Avanza a Proceso 6.
        - APROBADO_PARCIAL (Proceso 5.1): Ajuste de presupuesto, se aprueban ciertos ítems y otros se postergan.
        - RECHAZADO (Proceso 5.2): Se rechaza el presupuesto. Si aplica cobrar diagnóstico, se fija dicho costo y se entrega sin reparación.
        """
        p = scoped_query(db, Presupuesto).filter(Presupuesto.id_presupuesto == id_presupuesto).first()
        if not p:
            raise EntityNotFoundError("Presupuesto", id_presupuesto)

        decision = (payload.decision or "").strip().upper()
        if decision not in ("APROBADO_TOTAL", "APROBADO_PARCIAL", "RECHAZADO"):
            raise BusinessValidationError(
                f"Decisión inválida: '{decision}'. Debe ser 'APROBADO_TOTAL', 'APROBADO_PARCIAL' o 'RECHAZADO'."
            )

        reg = scoped_query(db, Registro).filter(Registro.id_registro == p.id_registro).with_for_update(of=Registro).first()
        if reg and reg.flujo_integrado and p.estado != "ENVIADO":
            raise BusinessValidationError("Envíe el presupuesto al cliente antes de registrar su respuesta")
        ahora = datetime.now()
        p.fecha_respuesta = ahora
        p.motivo_rechazo_ajuste = payload.motivo

        if decision == "APROBADO_TOTAL":
            p.estado = "APROBADO_TOTAL"
            for item in p.items:
                item.estado_aprobacion = "APROBADO"
            p.total_aprobado = p.total_presupuestado
            if reg:
                from app.modules.taller.repuestos_orden import total_adicionales_cobro_orden
                from app.modules.taller.pagos import recalcular_estado_pago_registro
                danos_aprobados = total_adicionales_cobro_orden(db, reg.id_registro)
                reg.costo_total = round(float(p.total_aprobado or 0.0) + danos_aprobados, 2)
                recalcular_estado_pago_registro(reg)
                # Iniciar una orden pendiente tras aprobar el presupuesto.
                if reg.estado == EstadoOrden.PENDIENTE or (reg.flujo_integrado and reg.estado == EstadoOrden.FINALIZADA):
                    aplicar_estado(reg, EstadoOrden.EN_PROCESO)
                if bool(getattr(payload, "consumir_repuestos", False)):
                    db.flush()
                    from app.modules.taller.repuestos_orden import sincronizar_consumo_repuestos_orden
                    actor = db.info.get("actor")
                    sincronizar_consumo_repuestos_orden(
                        db,
                        reg,
                        actor.id_usuario if actor else None,
                        origen="PRESUPUESTO_APROBADO",
                        permitir_devolucion=False,
                    )

        elif decision == "APROBADO_PARCIAL":
            p.estado = "APROBADO_PARCIAL"
            ids_aprobados = set(payload.items_aprobados_ids or [])
            if not ids_aprobados.issubset({item.id_item for item in p.items}):
                raise BusinessValidationError("Los conceptos seleccionados no pertenecen a este presupuesto")
            if not ids_aprobados:
                raise BusinessValidationError("Para aprobación parcial (Proceso 5.1) debe especificar al menos un ítem aprobado.")

            suma_aprobada = 0.0
            for item in p.items:
                if item.id_item in ids_aprobados:
                    item.estado_aprobacion = "APROBADO"
                    suma_aprobada += float(item.subtotal or 0.0)
                else:
                    item.estado_aprobacion = "POSTERGADO"

            # Aplicar descuento si no excede el subtotal aprobado
            total_neto = max(0.0, round(suma_aprobada - float(p.descuento or 0.0), 2))
            p.total_aprobado = total_neto
            if reg:
                from app.modules.taller.repuestos_orden import total_adicionales_cobro_orden
                from app.modules.taller.pagos import recalcular_estado_pago_registro
                danos_aprobados = total_adicionales_cobro_orden(db, reg.id_registro)
                reg.costo_total = round(float(p.total_aprobado or 0.0) + danos_aprobados, 2)
                recalcular_estado_pago_registro(reg)
                if reg.estado == EstadoOrden.PENDIENTE or (reg.flujo_integrado and reg.estado == EstadoOrden.FINALIZADA):
                    aplicar_estado(reg, EstadoOrden.EN_PROCESO)
                if bool(getattr(payload, "consumir_repuestos", False)):
                    db.flush()
                    from app.modules.taller.repuestos_orden import sincronizar_consumo_repuestos_orden
                    actor = db.info.get("actor")
                    sincronizar_consumo_repuestos_orden(
                        db,
                        reg,
                        actor.id_usuario if actor else None,
                        origen="PRESUPUESTO_APROBADO",
                        permitir_devolucion=False,
                    )

        elif decision == "RECHAZADO":
            p.estado = "RECHAZADO"
            p.cobrar_solo_diagnostico = bool(payload.cobrar_solo_diagnostico)
            for item in p.items:
                item.estado_aprobacion = "RECHAZADO"

            if p.cobrar_solo_diagnostico:
                p.total_aprobado = round(float(p.costo_diagnostico or 0.0), 2)
            else:
                p.total_aprobado = 0.0

            if reg:
                from app.modules.inventario.movimientos import liberar_reservas_orden
                from app.modules.taller.extensiones import notificar_cambio_estado_cliente
                from app.modules.taller.repuestos_orden import total_adicionales_cobro_orden
                from app.modules.taller.pagos import recalcular_estado_pago_registro
                actor = db.info.get("actor")
                # P0-05: Al rechazar presupuesto liberar automáticamente reservas activas de la orden
                liberar_reservas_orden(
                    db,
                    reg.id_registro,
                    motivo=f"Presupuesto #{p.numero_presupuesto} rechazado por cliente",
                    actor_id=actor.id_usuario if actor else None,
                )
                danos_aprobados = total_adicionales_cobro_orden(db, reg.id_registro)
                reg.costo_total = round(float(p.total_aprobado or 0.0) + danos_aprobados, 2)
                recalcular_estado_pago_registro(reg)
                # El rechazo pertenece al presupuesto; no implica entregar el vehículo.
                # La decisión RECHAZADO permanece en el presupuesto.
                reg.observaciones = RegistroService._anexar_observacion(
                    reg.observaciones, "Presupuesto rechazado"
                )
                if reg.flujo_integrado:
                    prev_estado = reg.estado
                    aplicar_estado(reg, EstadoOrden.FINALIZADA)
                    notificar_cambio_estado_cliente(db, reg, prev_estado, reg.estado)

        db.commit()
        db.refresh(p)
        if reg:
            db.refresh(reg)
        return p.to_dict()


class ReparacionService:
    """
    Control de la Fase C: Reparar y revisar el vehículo (Procesos 7, 7.1, 8, 8.1 y 9).
    """

    @staticmethod
    def registrar_bitacora(db: Session, payload: Any) -> Dict[str, Any]:
        """
        Proceso 7: Anotar horas trabajadas, avance técnico y fotos de la reparación.
        """
        reg = scoped_query(db, Registro).filter(Registro.id_registro == payload.id_registro).first()
        if not reg:
            raise EntityNotFoundError("Registro de taller", payload.id_registro)
        if reg.estado == EstadoOrden.ENTREGADA:
            raise BusinessValidationError("No se pueden registrar avances en bitácora de una orden ya entregada")

        from app.modules.taller.flujo import validar_etapa
        # Permite anotar avances de trabajo desde que exista recepción completa y diagnóstico,
        # sin obligar a cerrar el presupuesto definitivo antes de trabajar.
        validar_etapa(db, reg, "presupuesto")
        actor = db.info.get("actor")
        es_mecanico_puro = bool(actor and "MECANICO" in actor.roles and "ADMIN" not in actor.roles)
        if payload.id_mecanico:
            id_mec = payload.id_mecanico
        elif es_mecanico_puro:
            id_mec = actor.id_usuario
        else:
            id_mec = reg.id_encargado or (actor.id_usuario if actor else None)
        desc_limpia = (payload.descripcion_trabajo or "").strip()
        if not desc_limpia:
            raise BusinessValidationError("La descripción del trabajo en bitácora es obligatoria")
        horas = round(float(payload.horas_trabajadas or 0.0), 2)
        if horas <= 0:
            raise BusinessValidationError("Las horas trabajadas deben ser mayores a 0 (ej. 0.30, 0.5, 1, 2)")

        bitacora = BitacoraReparacion(
            id_registro=payload.id_registro,
            id_mecanico=id_mec,
            horas_trabajadas=horas,
            descripcion_trabajo=desc_limpia,
            fotos_evidencia=payload.fotos_evidencia,
            repuestos_instalados=payload.repuestos_instalados,
            fecha=datetime.now(),
        )
        db.add(bitacora)
        db.flush()

        # Si estaba en recepción (0), pasa a en proceso (1)
        if reg.estado == EstadoOrden.PENDIENTE:
            from app.modules.taller.extensiones import notificar_cambio_estado_cliente
            prev_estado = reg.estado
            aplicar_estado(reg, EstadoOrden.EN_PROCESO)
            notificar_cambio_estado_cliente(db, reg, prev_estado, reg.estado)

        from app.modules.taller.flujo import registrar_cambio_relevante_trabajo
        from app.modules.sistema.auditoria import registrar_auditoria
        actor = db.info.get("actor")
        actor_id = actor.id_usuario if actor else id_mec
        registrar_cambio_relevante_trabajo(
            db, reg, actor_id, f"Nueva bitácora #{bitacora.id_bitacora} registrada"
        )
        registrar_auditoria(
            db, actor_id, "BITACORA_CREADA", "BitacoraReparacion", bitacora.id_bitacora,
            f"Orden #{reg.id_registro}: nueva bitácora ({bitacora.horas_trabajadas}h)",
        )

        db.commit()
        db.refresh(bitacora)
        return bitacora.to_dict()

    @staticmethod
    def actualizar_bitacora(db: Session, id_bitacora: int, payload: Any, actor_id: int, es_admin: bool = False) -> Dict[str, Any]:
        bit = scoped_query(db, BitacoraReparacion).filter(BitacoraReparacion.id_bitacora == id_bitacora).first()
        if not bit:
            raise EntityNotFoundError("Bitácora de reparación", id_bitacora)
        reg = bit.registro or db.query(Registro).filter(Registro.id_registro == bit.id_registro).first()
        if reg and reg.estado == EstadoOrden.ENTREGADA:
            raise BusinessValidationError("No se puede editar la bitácora de una orden entregada")
        if not es_admin and bit.id_mecanico != actor_id:
            from app.core.exceptions import PermissionDeniedError
            raise PermissionDeniedError("Solo puede editar sus propias entradas de bitácora")
        cambio_relevante = False
        if payload.descripcion_trabajo is not None:
            desc = payload.descripcion_trabajo.strip()
            if not desc:
                raise BusinessValidationError("La descripción del trabajo no puede estar vacía")
            if desc != bit.descripcion_trabajo:
                cambio_relevante = True
            bit.descripcion_trabajo = desc
        if payload.horas_trabajadas is not None:
            nuevas_horas = round(float(payload.horas_trabajadas), 2)
            if nuevas_horas <= 0:
                raise BusinessValidationError("Las horas trabajadas deben ser mayores a 0 (ej. 0.30, 0.5, 1, 2)")
            if nuevas_horas != float(bit.horas_trabajadas or 0.0):
                cambio_relevante = True
            bit.horas_trabajadas = nuevas_horas
        if payload.fotos_evidencia is not None:
            if payload.fotos_evidencia != bit.fotos_evidencia:
                cambio_relevante = True
            bit.fotos_evidencia = payload.fotos_evidencia
        if payload.repuestos_instalados is not None:
            if payload.repuestos_instalados != bit.repuestos_instalados:
                cambio_relevante = True
            bit.repuestos_instalados = payload.repuestos_instalados
        if cambio_relevante and reg:
            from app.modules.taller.flujo import registrar_cambio_relevante_trabajo
            registrar_cambio_relevante_trabajo(
                db, reg, actor_id, f"Bitácora #{bit.id_bitacora} editada"
            )
        from app.modules.sistema.auditoria import registrar_auditoria
        registrar_auditoria(
            db, actor_id, "BITACORA_ACTUALIZADA", "BitacoraReparacion", bit.id_bitacora,
            f"Orden #{bit.id_registro}: bitácora #{bit.id_bitacora} modificada por usuario #{actor_id}",
        )
        db.commit()
        db.refresh(bit)
        return bit.to_dict()

    @staticmethod
    def eliminar_bitacora(db: Session, id_bitacora: int, actor_id: int, es_admin: bool = False) -> None:
        bit = scoped_query(db, BitacoraReparacion).filter(BitacoraReparacion.id_bitacora == id_bitacora).first()
        if not bit:
            raise EntityNotFoundError("Bitácora de reparación", id_bitacora)
        reg = bit.registro or db.query(Registro).filter(Registro.id_registro == bit.id_registro).first()
        if reg and reg.estado == EstadoOrden.ENTREGADA:
            raise BusinessValidationError("No se puede eliminar un avance de una orden entregada")
        if not es_admin and bit.id_mecanico != actor_id:
            from app.core.exceptions import PermissionDeniedError
            raise PermissionDeniedError("Solo puede eliminar sus propios avances de trabajo")

        id_reg = bit.id_registro
        desc_resumen = (bit.descripcion_trabajo or "")[:80]
        db.delete(bit)
        db.flush()
        if reg:
            from app.modules.taller.flujo import registrar_cambio_relevante_trabajo
            registrar_cambio_relevante_trabajo(
                db, reg, actor_id, f"Bitácora #{id_bitacora} eliminada"
            )
        from app.modules.sistema.auditoria import registrar_auditoria
        registrar_auditoria(
            db, actor_id, "BITACORA_ELIMINADA", "BitacoraReparacion", id_bitacora,
            f"Orden #{id_reg}: bitácora #{id_bitacora} eliminada ('{desc_resumen}') por usuario #{actor_id}",
        )
        db.commit()

    @staticmethod
    def listar_bitacoras_por_registro(db: Session, id_registro: int) -> List[Dict[str, Any]]:
        bits = (
            scoped_query(db, BitacoraReparacion)
            .filter(BitacoraReparacion.id_registro == id_registro)
            .order_by(BitacoraReparacion.fecha.desc())
            .all()
        )
        return [b.to_dict() for b in bits]

    @staticmethod
    def reportar_dano_adicional(db: Session, payload: Any) -> Dict[str, Any]:
        """
        Proceso 7.1: Notificar hallazgo de daño adicional no contemplado inicialmente.
        Requiere aprobación del cliente antes de continuar el trabajo adicional.
        """
        reg = scoped_query(db, Registro).filter(Registro.id_registro == payload.id_registro).first()
        if not reg:
            raise EntityNotFoundError("Registro de taller", payload.id_registro)
        if reg.estado == EstadoOrden.ENTREGADA:
            raise BusinessValidationError("No se pueden reportar daños adicionales en una orden ya entregada")

        from app.modules.taller.flujo import validar_etapa
        # Permite anotar avances de trabajo desde que exista recepción completa y diagnóstico,
        # sin obligar a cerrar el presupuesto definitivo antes de trabajar.
        validar_etapa(db, reg, "presupuesto")
        id_mec = payload.id_mecanico or reg.id_encargado

        dano = DanoAdicional(
            id_registro=payload.id_registro,
            id_mecanico=id_mec,
            descripcion=payload.descripcion.strip(),
            fotos_evidencia=payload.fotos_evidencia,
            repuesto_sugerido=payload.repuesto_sugerido,
            id_producto=payload.id_producto,
            costo_estimado=float(payload.costo_estimado or 0.0),
            estado="PENDIENTE",
            fecha_deteccion=datetime.now(),
        )
        db.add(dano)
        db.flush()
        from app.modules.taller.flujo import registrar_cambio_relevante_trabajo
        from app.modules.sistema.auditoria import registrar_auditoria
        actor = db.info.get("actor")
        actor_id = actor.id_usuario if actor else id_mec
        registrar_cambio_relevante_trabajo(
            db, reg, actor_id, f"Daño adicional #{dano.id_dano} reportado"
        )
        registrar_auditoria(
            db, actor_id, "DANO_ADICIONAL_REPORTADO", "DanoAdicional", dano.id_dano,
            f"Orden #{reg.id_registro}: daño adicional reportado ('{dano.descripcion}')",
        )
        db.commit()
        db.refresh(dano)
        return dano.to_dict()

    @staticmethod
    def responder_dano_adicional(db: Session, id_dano: int, payload: Any) -> Dict[str, Any]:
        """
        Proceso 7.1: Registrar respuesta del cliente sobre el daño adicional.
        Si es aprobado, se suma el costo estimado a la orden de trabajo.
        """
        dano = scoped_query(db, DanoAdicional).filter(DanoAdicional.id_dano == id_dano).first()
        if not dano:
            raise EntityNotFoundError("Daño adicional", id_dano)

        reg = (
            scoped_query(db, Registro)
            .filter(Registro.id_registro == dano.id_registro)
            .with_for_update(of=Registro)
            .first()
        )
        dano = (
            scoped_query(db, DanoAdicional)
            .filter(DanoAdicional.id_dano == id_dano)
            .with_for_update(of=DanoAdicional)
            .first()
        )
        if reg and reg.estado == EstadoOrden.ENTREGADA:
            raise BusinessValidationError("No se puede responder un daño adicional de una orden ya entregada")
        if str(dano.estado or "").upper() != "PENDIENTE":
            raise BusinessValidationError(f"El daño adicional ya fue respondido ({dano.estado})")

        aprobado = bool(payload.aprobado)
        dano.estado = "APROBADO" if aprobado else "RECHAZADO"
        dano.fecha_respuesta = datetime.now()
        dano.observaciones_cliente = payload.observaciones_cliente

        if reg and aprobado and float(dano.costo_estimado or 0.0) > 0:
            from app.modules.taller.pagos import recalcular_estado_pago_registro
            from app.modules.facturacion.models import ItemNotaDeVenta
            from app.modules.inventario.models import Producto

            costo_dano = round(float(dano.costo_estimado or 0.0), 2)
            reg.costo_total = round(float(reg.costo_total or 0.0) + costo_dano, 2)
            recalcular_estado_pago_registro(reg)

            nota = (
                scoped_query(db, NotaDeVenta)
                .filter(NotaDeVenta.id_registro == reg.id_registro)
                .order_by(NotaDeVenta.id_nota_venta.desc())
                .with_for_update(of=NotaDeVenta)
                .first()
            )
            if nota:
                costo_u = 0.0
                if dano.id_producto:
                    prod = db.query(Producto).filter(Producto.id_producto == dano.id_producto).first()
                    if prod:
                        costo_u = float(prod.costo or 0.0)
                        nota.costo_repuestos_taller = round(float(nota.costo_repuestos_taller or 0.0) + costo_u, 2)
                    nota.subtotal_repuestos = round(float(nota.subtotal_repuestos or 0.0) + costo_dano, 2)
                    tipo_it = "REPUESTO"
                else:
                    nota.subtotal_mano_obra = round(float(nota.subtotal_mano_obra or 0.0) + costo_dano, 2)
                    tipo_it = "MANO_OBRA"

                db.add(
                    ItemNotaDeVenta(
                        id_nota_venta=nota.id_nota_venta,
                        tipo_item=tipo_it,
                        id_producto=dano.id_producto,
                        descripcion=f"[Adicional aprobado]: {dano.descripcion}",
                        cantidad=1.0,
                        precio_unitario=costo_dano,
                        subtotal=costo_dano,
                        costo_unitario=costo_u,
                    )
                )
                nota.total = round(float(nota.total or 0.0) + costo_dano, 2)
                nota.ganancia_neta_taller = round(
                    float(nota.total or 0.0)
                    - float(nota.costo_repuestos_taller or 0.0)
                    - float(nota.pago_mecanico or 0.0),
                    2,
                )
                nota.estado_pago = reg.estado_pago
                if nota.estado_pago != "PAGADO":
                    nota.fecha_pago = None

        from app.modules.sistema.auditoria import registrar_auditoria
        actor = db.info.get("actor")
        actor_id = actor.id_usuario if actor else None
        if reg and aprobado:
            from app.modules.taller.flujo import registrar_cambio_relevante_trabajo
            registrar_cambio_relevante_trabajo(
                db, reg, actor_id, f"Daño adicional #{dano.id_dano} aprobado por cliente"
            )
            if dano.id_producto and bool(getattr(payload, "consumir_repuestos", False)):
                db.flush()
                from app.modules.taller.repuestos_orden import sincronizar_consumo_repuestos_orden
                sincronizar_consumo_repuestos_orden(
                    db,
                    reg,
                    actor_id,
                    origen="DANO_ADICIONAL_APROBADO",
                    permitir_devolucion=False,
                )
        registrar_auditoria(
            db, actor_id, "DANO_ADICIONAL_RESPONDIDO", "DanoAdicional", dano.id_dano,
            f"Orden #{dano.id_registro}: daño adicional #{dano.id_dano} {dano.estado}",
        )

        db.commit()
        db.refresh(dano)
        if reg:
            db.refresh(reg)

        return {
            "exito": True,
            "mensaje": f"Daño adicional {'APROBADO' if aprobado else 'RECHAZADO'} por el cliente.",
            "dano": dano.to_dict(),
            "costo_total_actualizado": reg.costo_total if reg else None,
            "estado_pago": reg.estado_pago if reg else None,
            "saldo_pendiente": round(max(0.0, float(reg.costo_total or 0.0) - float(reg.monto_pagado or 0.0)), 2) if reg else None,
        }

    @staticmethod
    def listar_danos_por_registro(db: Session, id_registro: int) -> List[Dict[str, Any]]:
        danos = (
            scoped_query(db, DanoAdicional)
            .filter(DanoAdicional.id_registro == id_registro)
            .order_by(DanoAdicional.fecha_deteccion.desc())
            .all()
        )
        return [d.to_dict() for d in danos]

    @staticmethod
    def registrar_control_calidad(db: Session, payload: Any) -> Dict[str, Any]:
        """
        Proceso 8 y 8.1: Revisión post-reparación y escaneo OBD2.
        - Si pasa (Proceso 9): Se marca orden finalizada (estado 2) y fecha de completado.
        - Si no pasa (Proceso 8.1): Se devuelve al mecánico para corregir el problema SIN cobrar extra (estado 1).
        """
        reg = scoped_query(db, Registro).filter(Registro.id_registro == payload.id_registro).first()
        if not reg:
            raise EntityNotFoundError("Registro de taller", payload.id_registro)
        if reg.estado == EstadoOrden.ENTREGADA:
            raise BusinessValidationError("No se puede registrar control de calidad en una orden ya entregada")

        from app.modules.taller.flujo import validar_etapa
        if bool(getattr(payload, "consumir_repuestos", False)):
            if reg.estado not in (EstadoOrden.EN_PROCESO, EstadoOrden.FINALIZADA):
                raise BusinessValidationError("El control requiere una orden en proceso o finalizada")
            from app.modules.taller.repuestos_orden import sincronizar_consumo_repuestos_orden
            actor = db.info.get("actor")
            actor_id = actor.id_usuario if actor else (payload.id_revisor or reg.id_encargado)
            sincronizar_consumo_repuestos_orden(
                db,
                reg,
                actor_id,
                origen="CONSUMO_AUTOMATICO_ORDEN",
                permitir_devolucion=False,
            )
        validar_etapa(db, reg, "calidad")
        if reg.estado not in (EstadoOrden.EN_PROCESO, EstadoOrden.FINALIZADA):
            raise BusinessValidationError("El control requiere una orden en proceso o finalizada")
        if not payload.paso_inspeccion and not (payload.motivo_devolucion or "").strip():
            raise BusinessValidationError("Indique el motivo de devolución a reparación")
        paso = bool(payload.paso_inspeccion)
        accion = "APROBADO_LISTO" if paso else "DEVUELTO_A_MECANICO"

        ahora = datetime.now()
        from datetime import timedelta
        if getattr(reg, "ultimo_cambio_trabajo", None) and ahora <= reg.ultimo_cambio_trabajo:
            ahora = reg.ultimo_cambio_trabajo + timedelta(microseconds=1)
        from app.modules.inventario.models import MovimientoKardex
        ultimo_mov = (
            db.query(func.max(MovimientoKardex.fecha))
            .filter(MovimientoKardex.id_registro == reg.id_registro)
            .scalar()
        )
        if ultimo_mov and ahora <= ultimo_mov:
            ahora = ultimo_mov + timedelta(microseconds=1)

        control = ControlCalidad(
            id_registro=payload.id_registro,
            id_revisor=payload.id_revisor or reg.id_encargado,
            fecha=ahora,
            paso_inspeccion=paso,
            escaner_utilizado=payload.escaner_utilizado,
            codigos_dtc_detectados=payload.codigos_dtc_detectados or "Sin códigos de falla",
            observaciones=payload.observaciones,
            motivo_devolucion=payload.motivo_devolucion if not paso else None,
            accion_tomada=accion,
        )
        db.add(control)

        prev_estado = reg.estado
        if paso:
            # Proceso 9: Trabajo finalizado, listo para entrega.
            aplicar_estado(reg, EstadoOrden.FINALIZADA)
            if not reg.fecha_completado:
                reg.fecha_completado = ahora
            mensaje = "El vehículo superó exitosamente el control de calidad y escaneo final. Marcado como LISTO PARA ENTREGA."
        else:
            # Proceso 8.1: Devolver al mecánico sin costo extra (Garantía interna de taller)
            aplicar_estado(reg, EstadoOrden.EN_PROCESO)
            motivo = payload.motivo_devolucion or "No superó la prueba de calidad"
            reg.observaciones = RegistroService._anexar_observacion(
                reg.observaciones, f"[Control Calidad - Reproceso sin costo]: {motivo}"
            )
            mensaje = f"Control de calidad no superado. Vehículo devuelto al mecánico responsable para corrección sin costo extra: {motivo}"
        from app.modules.taller.extensiones import notificar_cambio_estado_cliente
        notificar_cambio_estado_cliente(db, reg, prev_estado, reg.estado)

        db.commit()
        db.refresh(control)
        db.refresh(reg)

        return {
            "exito": True,
            "mensaje": mensaje,
            "control": control.to_dict(),
            "estado_orden": reg.estado,
            "registro": reg.to_raw_dict(),
        }

    @staticmethod
    def listar_controles_por_registro(db: Session, id_registro: int) -> List[Dict[str, Any]]:
        controles = (
            scoped_query(db, ControlCalidad)
            .filter(ControlCalidad.id_registro == id_registro)
            .order_by(ControlCalidad.fecha.desc())
            .all()
        )
        return [c.to_dict() for c in controles]


class EntregaService:
    """
    Gestión de la Entrega Física del Vehículo al cliente (Proceso 15).
    Verifica pago previo, registra firma de conformidad y reinicia ciclos de desgaste de repuestos.
    """

    @staticmethod
    def entregar_vehiculo(db: Session, payload: Any) -> Dict[str, Any]:
        reg = scoped_query(db, Registro).filter(Registro.id_registro == payload.id_registro).first()
        if not reg:
            raise EntityNotFoundError("Registro / Orden de taller", payload.id_registro)

        from app.modules.taller.flujo import validar_etapa
        validar_etapa(db, reg, "entrega")
        if reg.flujo_integrado and (not payload.firma_cliente_entrega or not payload.persona_recibe.strip()):
            raise BusinessValidationError("La entrega requiere nombre y firma de quien recibe")
        # Regla estricta Proceso 11.1 / Proceso 15: La orden debe estar PAGADA
        # El pago se consulta de forma independiente al estado del trabajo.
        nota = (
            scoped_query(db, NotaDeVenta)
            .filter(NotaDeVenta.id_registro == reg.id_registro)
            .order_by(NotaDeVenta.id_nota_venta.desc())
            .first()
        )
        esta_pagada = reg.estado_pago == EstadoPago.PAGADO
        if not esta_pagada and reg.costo_total > 0:
            raise BusinessValidationError(
                "Proceso 11.1 / Proceso 15: No se puede entregar el vehículo al cliente. "
                "La orden no ha sido pagada. Debe confirmarse el pago y emitirse la Nota de Venta primero."
            )

        vehiculo = scoped_query(db, Vehiculo).filter(Vehiculo.id_vehiculo == reg.id_vehiculo).first()
        km_salida = int(payload.kilometraje_salida or reg.kilometraje or (vehiculo.kilometraje if vehiculo else 0) or 0)

        # Actualizar kilometraje del vehículo si aumentó
        if vehiculo and km_salida > (vehiculo.kilometraje or 0):
            vehiculo.kilometraje = km_salida

        ahora = datetime.now()
        if reg.estado == EstadoOrden.ENTREGADA:
            raise BusinessValidationError("El vehículo ya fue entregado")
        prev_estado = reg.estado
        aplicar_estado(reg, EstadoOrden.ENTREGADA)
        from app.modules.taller.extensiones import notificar_cambio_estado_cliente
        notificar_cambio_estado_cliente(db, reg, prev_estado, reg.estado)

        entrega = EntregaVehiculo(
            id_registro=reg.id_registro,
            id_vehiculo=reg.id_vehiculo,
            id_usuario_entrega=payload.id_usuario_entrega,
            fecha_entrega=ahora,
            kilometraje_salida=km_salida,
            firma_cliente_entrega=payload.firma_cliente_entrega,
            persona_recibe=payload.persona_recibe.strip(),
            cedula_recibe=payload.cedula_recibe,
            observaciones=payload.observaciones,
        )
        db.add(entrega)

        # Reiniciar ciclo de cambio de aceite si la orden/presupuesto incluyó cambio de aceite
        presupuesto = (
            scoped_query(db, Presupuesto)
            .filter(Presupuesto.id_registro == reg.id_registro)
            .order_by(Presupuesto.id_presupuesto.desc())
            .first()
        )
        aceite_detectado: Optional[str] = None
        if presupuesto and presupuesto.items:
            for item in presupuesto.items:
                if str(item.estado_aprobacion).upper() == "APROBADO":
                    desc_item = (item.descripcion or "").strip()
                    if "aceite" in desc_item.lower() and not any(x in desc_item.lower() for x in ("filtro", "cambio", "mano de obra", "caja", "transmis", "direcci", "diferencial")):
                        aceite_detectado = desc_item
                        break
        from app.modules.taller.aceite_orden import cambio_aceite_solicitado
        if cambio_aceite_solicitado(db, reg):
            # Si ya había un registro de aceite en esta misma orden, respetar su intervalo y aceite
            existente_aceite = MantenimientoService.obtener_ultimo_cambio_aceite(db, reg.id_vehiculo)
            if not (existente_aceite and existente_aceite.id_registro == reg.id_registro):
                MantenimientoService.registrar_o_actualizar(
                    db,
                    reg.id_vehiculo,
                    "CAMBIO_ACEITE",
                    km_salida,
                    aceite_utilizado=aceite_detectado,
                    id_registro=reg.id_registro,
                    notificar_cliente=True,
                )

        db.commit()
        db.refresh(entrega)
        db.refresh(reg)
        if vehiculo:
            db.refresh(vehiculo)

        return {
            "exito": True,
            "mensaje": f"Vehículo placa {vehiculo.placa if vehiculo else ''} entregado exitosamente a {entrega.persona_recibe}.",
            "entrega": entrega.to_dict(),
            "estado_orden": reg.estado,
            "registro": reg.to_raw_dict(),
        }

    @staticmethod
    def obtener_entrega_por_registro(db: Session, id_registro: int) -> Optional[Dict[str, Any]]:
        ent = scoped_query(db, EntregaVehiculo).filter(EntregaVehiculo.id_registro == id_registro).first()
        return ent.to_dict() if ent else None

    @staticmethod
    def listar_entregas(db: Session) -> List[Dict[str, Any]]:
        ents = scoped_query(db, EntregaVehiculo).order_by(EntregaVehiculo.fecha_entrega.desc()).all()
        return [e.to_dict() for e in ents]




