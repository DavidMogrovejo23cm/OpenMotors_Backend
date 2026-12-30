from app.core.access_scope import scoped_query
from datetime import datetime
from typing import List, Optional, Dict, Any
from sqlalchemy.orm import Session
from sqlalchemy import func

from app.core.exceptions import EntityNotFoundError, BusinessValidationError
from app.modules.facturacion.models import (
    Factura,
    DetalleFactura,
    NotaDeVenta,
    ItemNotaDeVenta,
)
from app.modules.inventario.models import Producto, MovimientoKardex, ReservaRepuesto
from app.modules.taller.models import (
    Registro,
    Presupuesto,
    ItemPresupuesto,
    DanoAdicional,
    BitacoraReparacion,
)
from app.modules.vehiculos.models import Vehiculo
from app.modules.usuarios.models import Usuario


class FacturaService:
    @staticmethod
    def listar_todas(db: Session) -> List[Factura]:
        return scoped_query(db, Factura).order_by(Factura.id_factura.desc()).all()

    @staticmethod
    def obtener_por_id(db: Session, id_factura: int) -> Factura:
        factura = scoped_query(db, Factura).filter(Factura.id_factura == id_factura).first()
        if not factura:
            raise EntityNotFoundError("Factura", id_factura)
        return factura

    @staticmethod
    def crear(db: Session, payload: Any) -> Factura:
        """Crea la cabecera de factura.

        Cuando se agregan o eliminan líneas mediante `DetalleFacturaService`,
        `costo_total` se recalcula automáticamente desde `DetalleFactura.subtotal`.
        """
        costo_total = float(payload.costo_total or 0.0)
        if costo_total < 0:
            raise BusinessValidationError("El costo total de la factura no puede ser negativo")
        nueva = Factura(
            fecha_emision=datetime.now(),
            id_usuario=payload.id_usuario,
            costo_total=round(costo_total, 2),
            cliente_nombre=payload.cliente_nombre,
            cliente_cedula=payload.cliente_cedula,
            cliente_telefono=payload.cliente_telefono,
            cliente_correo=payload.cliente_correo,
            cliente_direccion=payload.cliente_direccion,
            cliente_tipo=payload.cliente_tipo or ("SISTEMA" if payload.id_usuario else "EXTERNO"),
            origen_venta=payload.origen_venta or "TALLER",
        )
        db.add(nueva)
        db.commit()
        db.refresh(nueva)
        return nueva

    @staticmethod
    def actualizar(db: Session, id_factura: int, payload: Any) -> Factura:
        """Actualiza datos de la factura asegurando consistencia con sus detalles.

        Si existen `DetalleFactura`, recalcula `costo_total` desde sus subtotales y
        rechaza intentos de sobrescribir `costo_total` con un valor inconsistente.
        """
        factura = scoped_query(db, Factura).filter(Factura.id_factura == id_factura).with_for_update(of=Factura).first()
        if not factura:
            raise EntityNotFoundError("Factura", id_factura)
        reg = scoped_query(db, Registro).filter(Registro.id_factura == id_factura).with_for_update(of=Registro).first()
        if reg and float(reg.monto_pagado or 0) > 0:
            raise BusinessValidationError("La orden tiene pagos registrados; no se puede alterar el comprobante")
        if payload.id_usuario is not None:
            factura.id_usuario = payload.id_usuario

        detalles = scoped_query(db, DetalleFactura).filter(DetalleFactura.id_factura == id_factura).all()
        if detalles:
            total_detalles = round(max(0.0, sum(float(d.subtotal or 0.0) for d in detalles)), 2)
            if payload.costo_total is not None and round(float(payload.costo_total), 2) != total_detalles:
                raise BusinessValidationError(
                    "La factura tiene detalles registrados; su total se calcula desde los detalles y no puede sobrescribirse manualmente"
                )
            factura.costo_total = total_detalles
            if reg:
                from app.modules.taller.repuestos_orden import total_adicionales_cobro_orden
                reg.costo_total = round(total_detalles + total_adicionales_cobro_orden(db, reg.id_registro), 2)
        elif payload.costo_total is not None:
            if float(payload.costo_total) < 0:
                raise BusinessValidationError("El costo total de la factura no puede ser negativo")
            factura.costo_total = round(float(payload.costo_total), 2)

        if payload.cliente_nombre is not None:
            factura.cliente_nombre = payload.cliente_nombre
        if payload.cliente_cedula is not None:
            factura.cliente_cedula = payload.cliente_cedula
        if payload.cliente_telefono is not None:
            factura.cliente_telefono = payload.cliente_telefono
        if payload.cliente_correo is not None:
            factura.cliente_correo = payload.cliente_correo
        if payload.cliente_direccion is not None:
            factura.cliente_direccion = payload.cliente_direccion
        if payload.cliente_tipo is not None:
            factura.cliente_tipo = payload.cliente_tipo
        if payload.origen_venta is not None:
            factura.origen_venta = payload.origen_venta

        db.commit()
        db.refresh(factura)
        return factura

    @staticmethod
    def recalcular_total(db: Session, id_factura: int) -> Factura:
        factura = FacturaService.obtener_por_id(db, id_factura)
        detalles = scoped_query(db, DetalleFactura).filter(DetalleFactura.id_factura == id_factura).all()
        total = sum(float(d.subtotal or 0.0) for d in detalles)
        factura.costo_total = round(max(0.0, total), 2)
        db.commit()
        db.refresh(factura)
        return factura

    @staticmethod
    def eliminar(db: Session, id_factura: int) -> None:
        fac_peek = scoped_query(db, Factura).filter(Factura.id_factura == id_factura).first()
        if not fac_peek:
            raise EntityNotFoundError("Factura", id_factura)
        if (
            str(fac_peek.origen_venta or "").upper() == "INVENTARIO"
            and str(fac_peek.metodo_pago or "").upper() == "EFECTIVO"
        ):
            from app.modules.finanzas.service import CajaService
            CajaService.bloquear_operacion(db)
        factura = scoped_query(db, Factura).filter(Factura.id_factura == id_factura).with_for_update(of=Factura).first()
        if not factura:
            raise EntityNotFoundError("Factura", id_factura)
        reg = scoped_query(db, Registro).filter(Registro.id_factura == id_factura).with_for_update(of=Registro).first()
        if reg:
            if float(reg.monto_pagado or 0) > 0:
                raise BusinessValidationError("La orden tiene pagos registrados; no se puede alterar el comprobante")
            raise BusinessValidationError(
                "La factura está asociada a una orden de trabajo; modifique los detalles desde la orden"
            )
        from app.modules.inventario.movimientos import bloquear_productos_ordenados, mover, OperacionInventario
        dets = scoped_query(db, DetalleFactura).filter_by(id_factura=id_factura).all()
        prod_ids = [det.id_producto for det in dets if det.id_producto]
        prods_map = bloquear_productos_ordenados(db, prod_ids) if prod_ids else {}
        actor_id = db.info.get("actor").id_usuario if db.info.get("actor") else None
        for det in dets:
            if det.id_producto and det.id_producto in prods_map:
                mover(
                    db,
                    prods_map[det.id_producto],
                    det.cantidad,
                    "ANULACION_FACTURA",
                    actor_id,
                    motivo=f"Anulación factura #{id_factura}",
                )
            op_det = db.get(OperacionInventario, f"detalle:{det.id_detalle}")
            if op_det is not None:
                db.delete(op_det)
        if (
            str(factura.origen_venta or "").upper() == "INVENTARIO"
            and str(factura.metodo_pago or "").upper() == "EFECTIVO"
            and float(factura.costo_total or 0) > 0
        ):
            from app.modules.finanzas.service import CajaService
            CajaService.revertir_venta_mostrador_efectivo_si_abierta(
                db,
                id_factura=id_factura,
                monto=float(factura.costo_total or 0),
                actor_id=actor_id or 0,
            )
        from app.modules.sistema.auditoria import registrar_auditoria
        actor = db.info.get("actor")
        registrar_auditoria(
            db,
            actor.id_usuario if actor else None,
            "FACTURA_ANULADA",
            "Factura",
            id_factura,
            f"Factura #{id_factura} anulada (total ${float(factura.costo_total or 0):.2f}, cliente: {factura.cliente_nombre or 'N/A'})",
        )
        db.delete(factura)
        db.commit()


class DetalleFacturaService:
    @staticmethod
    def listar_por_factura(db: Session, id_factura: int) -> List[DetalleFactura]:
        return (
            scoped_query(db, DetalleFactura)
            .filter(DetalleFactura.id_factura == id_factura)
            .order_by(DetalleFactura.id_detalle.asc())
            .all()
        )

    @staticmethod
    def crear(db: Session, payload: Any) -> DetalleFactura:
        factura = scoped_query(db, Factura).filter(Factura.id_factura == payload.id_factura).with_for_update(of=Factura).first()
        if not factura:
            raise EntityNotFoundError("Factura", payload.id_factura)
        reg = scoped_query(db, Registro).filter(Registro.id_factura == payload.id_factura).with_for_update(of=Registro).first()
        if reg and float(reg.monto_pagado or 0) > 0:
            raise BusinessValidationError("No se puede modificar una orden con pagos registrados")
        cantidad = int(payload.cantidad or 1)
        if cantidad <= 0:
            raise BusinessValidationError("La cantidad debe ser mayor a cero")

        descripcion = (payload.descripcion or "").strip()
        es_descuento = descripcion.startswith("[DESC")

        prod = None
        if payload.id_producto:
            from app.modules.inventario.movimientos import bloquear_producto
            prod = bloquear_producto(db, payload.id_producto)
            if prod.activo is False:
                raise BusinessValidationError(f"El producto '{prod.nombre}' está desactivado y no puede agregarse al comprobante")
            precio_unit = (
                float(payload.precio_unitario)
                if payload.precio_unitario is not None
                else float(prod.pvp)
            )
            if not es_descuento and precio_unit < 0:
                raise BusinessValidationError("El precio unitario no puede ser negativo")
            if not descripcion:
                descripcion = prod.nombre
        else:
            precio_unit = float(payload.precio_unitario or 0.0)
            if not es_descuento and precio_unit < 0:
                raise BusinessValidationError("El precio unitario no puede ser negativo salvo en descuentos")
            if not descripcion:
                descripcion = "Servicio mecánico"

        # P0-08: El servidor calcula siempre el subtotal con precisión Decimal (ignora subtotal enviado por cliente)
        from decimal import Decimal, ROUND_HALF_UP
        subtotal = float(
            (Decimal(str(cantidad)) * Decimal(str(precio_unit))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        )

        nuevo = DetalleFactura(
            id_factura=factura.id_factura,
            id_producto=payload.id_producto,
            descripcion=descripcion,
            cantidad=cantidad,
            precio_unitario=round(precio_unit, 2),
            subtotal=subtotal,
        )
        db.add(nuevo)
        db.flush()
        if payload.id_producto:
            from app.modules.inventario.movimientos import asegurar_consumo, mover, OperacionInventario
            if reg:
                if reg.estado in (2, 3):
                    from app.modules.taller.flujo import validar_consumo_orden
                    validar_consumo_orden(db, reg, id_producto=payload.id_producto, cantidad_adicional=cantidad)
                total = db.query(func.sum(DetalleFactura.cantidad)).filter_by(id_factura=factura.id_factura, id_producto=payload.id_producto).scalar()
                mov = asegurar_consumo(db, reg.id_registro, payload.id_producto, int(total), "DETALLE_FACTURA", db.info.get("actor").id_usuario if db.info.get("actor") else None)
            else:
                mov = mover(db, prod, -cantidad, "DETALLE_FACTURA", db.info.get("actor").id_usuario if db.info.get("actor") else None, motivo=f"Factura #{factura.id_factura}, detalle #{nuevo.id_detalle}")
            db.add(OperacionInventario(clave=f"detalle:{nuevo.id_detalle}", huella="detalle", resultado={"id_movimiento": mov.id_movimiento if mov else None, "id_factura": factura.id_factura}))
        db.flush()
        factura.costo_total = round(float(db.query(func.coalesce(func.sum(DetalleFactura.subtotal), 0)).filter_by(id_factura=factura.id_factura).scalar()), 2)
        if reg:
            from app.modules.taller.repuestos_orden import total_adicionales_cobro_orden
            reg.costo_total = round(float(factura.costo_total or 0.0) + total_adicionales_cobro_orden(db, reg.id_registro), 2)
        db.commit()
        db.refresh(nuevo)
        return nuevo

    @staticmethod
    def eliminar(db: Session, id_detalle: int) -> None:
        det = scoped_query(db, DetalleFactura).filter(DetalleFactura.id_detalle == id_detalle).first()
        if not det:
            raise EntityNotFoundError("Detalle de factura", id_detalle)

        id_factura = det.id_factura
        fac_peek = scoped_query(db, Factura).filter(Factura.id_factura == id_factura).first()
        if (
            fac_peek
            and str(fac_peek.origen_venta or "").upper() == "INVENTARIO"
            and str(fac_peek.metodo_pago or "").upper() == "EFECTIVO"
        ):
            from app.modules.finanzas.service import CajaService
            CajaService.bloquear_operacion(db)

        factura = (
            scoped_query(db, Factura)
            .filter(Factura.id_factura == id_factura)
            .with_for_update(of=Factura)
            .first()
        )
        if not factura:
            raise EntityNotFoundError("Factura", id_factura)
        reg = (
            scoped_query(db, Registro)
            .filter(Registro.id_factura == id_factura)
            .with_for_update(of=Registro)
            .first()
        )
        if reg and float(reg.monto_pagado or 0) > 0:
            raise BusinessValidationError("La orden tiene pagos registrados; no se puede alterar el comprobante")
        det = (
            scoped_query(db, DetalleFactura)
            .filter(DetalleFactura.id_detalle == id_detalle)
            .with_for_update(of=DetalleFactura)
            .first()
        )
        if not det:
            raise EntityNotFoundError("Detalle de factura", id_detalle)

        id_prod = det.id_producto
        cant_det = int(det.cantidad or 0)
        monto_eliminado = round(float(det.subtotal or 0.0), 2)
        actor_id = db.info.get("actor").id_usuario if db.info.get("actor") else None

        from app.modules.inventario.movimientos import OperacionInventario
        op_det = db.get(OperacionInventario, f"detalle:{id_detalle}")
        if op_det is not None:
            db.delete(op_det)
        db.delete(det)
        db.flush()

        if id_prod and cant_det > 0:
            from app.modules.inventario.movimientos import bloquear_producto, mover, consumo_neto, devoluciones_orden
            if not reg:
                mover(
                    db,
                    bloquear_producto(db, id_prod),
                    cant_det,
                    "ANULACION_FACTURA",
                    actor_id,
                    motivo=f"Anulación detalle #{id_detalle} de factura #{id_factura}",
                )
            else:
                # Reversión exacta y segura en factura vinculada a orden:
                # calcular consumo justificado remanente = max(detalles restantes, retirado_vigente)
                restante_detalles = int(
                    db.query(func.coalesce(func.sum(DetalleFactura.cantidad), 0))
                    .filter_by(id_factura=id_factura, id_producto=id_prod)
                    .scalar()
                    or 0
                )
                retirado_reservas = int(
                    db.query(func.coalesce(func.sum(ReservaRepuesto.cantidad), 0))
                    .filter(
                        ReservaRepuesto.id_registro == reg.id_registro,
                        ReservaRepuesto.id_producto == id_prod,
                        ReservaRepuesto.estado == "RETIRADO",
                    )
                    .scalar()
                    or 0
                )
                retirado_vigente = max(0, retirado_reservas - devoluciones_orden(db, reg.id_registro, id_prod))
                justificado = max(restante_detalles, retirado_vigente)
                consumido_actual = consumo_neto(db, reg.id_registro, id_prod)
                exceso = consumido_actual - justificado
                if exceso > 0:
                    mover(
                        db,
                        bloquear_producto(db, id_prod),
                        exceso,
                        "ANULACION_DETALLE_ORDEN",
                        actor_id,
                        orden=reg.id_registro,
                        motivo=f"Reversión por eliminación de detalle #{id_detalle} en orden #{reg.id_registro}",
                    )

        factura.costo_total = round(
            max(0.0, float(db.query(func.coalesce(func.sum(DetalleFactura.subtotal), 0)).filter_by(id_factura=id_factura).scalar())),
            2,
        )
        if reg:
            from app.modules.taller.repuestos_orden import total_adicionales_cobro_orden
            reg.costo_total = round(float(factura.costo_total or 0.0) + total_adicionales_cobro_orden(db, reg.id_registro), 2)
        elif (
            str(factura.origen_venta or "").upper() == "INVENTARIO"
            and str(factura.metodo_pago or "").upper() == "EFECTIVO"
            and monto_eliminado > 0
        ):
            from app.modules.finanzas.service import CajaService
            CajaService.revertir_venta_mostrador_efectivo_si_abierta(
                db,
                id_factura=id_factura,
                monto=monto_eliminado,
                actor_id=actor_id or 0,
            )
        db.commit()


class NotaDeVentaService:
    """
    Gestión de Cobro, Emisión de Nota de Venta interna y Cierre Financiero (Procesos 10, 11, 11.1, 12, 13, 13.1 y 14).
    """

    @staticmethod
    def generar_numero_nota_venta(db: Session) -> str:
        from app.core.documentos import siguiente_numero
        return siguiente_numero(db, NotaDeVenta, "numero_nota_venta", "NV")

    @staticmethod
    def preparar_cobro(db: Session, payload: Any, *, commit: bool = True) -> Dict[str, Any]:
        """
        Proceso 10: Preparar el cobro desglosando repuestos usados, mano de obra, horas del mecánico y cálculo de ganancia.
        """
        reg = scoped_query(db, Registro).filter(Registro.id_registro == payload.id_registro).with_for_update(of=Registro).first()
        if not reg:
            raise EntityNotFoundError("Registro / Orden de taller", payload.id_registro)

        from app.modules.taller.flujo import validar_etapa
        validar_etapa(db, reg, "cobro")
        # Si ya existe una nota de venta pagada y la orden sigue pagada, la reutilizamos tal cual
        nota_existente = (
            scoped_query(db, NotaDeVenta)
            .filter(NotaDeVenta.id_registro == payload.id_registro)
            .order_by(NotaDeVenta.id_nota_venta.desc())
            .with_for_update(of=NotaDeVenta)
            .first()
        )
        if nota_existente and nota_existente.estado_pago == "PAGADO" and reg.estado_pago == "PAGADO":
            return nota_existente.to_dict()

        from app.modules.taller.models import CargoCobroOrden
        cargos = scoped_query(db, CargoCobroOrden).filter_by(id_registro=reg.id_registro).order_by(CargoCobroOrden.id_cargo).all()
        cargos_cobro = [
            {"tipo_item": "CARGO_ADICIONAL", "id_producto": None, "descripcion": c.descripcion,
             "cantidad": 1.0, "precio_unitario": float(c.monto), "subtotal": float(c.monto), "costo_unitario": 0.0}
            for c in cargos
        ]

        # Datos del cliente y vehículo
        vehiculo = scoped_query(db, Vehiculo).filter(Vehiculo.id_vehiculo == reg.id_vehiculo).first()
        cliente = vehiculo.usuario if vehiculo else None

        cliente_nombre = cliente.nombre_completo if cliente else (reg.descripcion or "Cliente Taller")
        cliente_cedula = cliente.cedula if cliente else None
        cliente_telefono = cliente.telefono if cliente else None
        cliente_correo = cliente.correo if cliente else None
        vehiculo_placa = vehiculo.placa if vehiculo else "S/P"
        vehiculo_desc = f"{vehiculo.marca} {vehiculo.modelo} ({vehiculo.anio})" if vehiculo else "Vehículo"

        # Calcular horas registradas en bitácora (sin tarifa interna por hora en cobro)
        bitacoras = scoped_query(db, BitacoraReparacion).filter(BitacoraReparacion.id_registro == reg.id_registro).all()
        horas_mec = sum(float(b.horas_trabajadas or 0.0) for b in bitacoras)
        tarifa_hora = 0.0
        pago_mec = 0.0

        # Buscar repuestos y mano de obra del presupuesto aprobado
        presupuesto = (
            scoped_query(db, Presupuesto)
            .filter(Presupuesto.id_registro == reg.id_registro)
            .order_by(Presupuesto.id_presupuesto.desc())
            .first()
        )

        subtotal_rep = 0.0
        subtotal_mo = 0.0
        costo_rep_taller = 0.0
        items_a_cobrar = []

        presupuesto_rechazado = bool(presupuesto and str(presupuesto.estado or "").upper() == "RECHAZADO")
        if presupuesto_rechazado:
            diag_total = round(float(presupuesto.total_aprobado or 0.0), 2)
            if diag_total > 0:
                subtotal_mo += diag_total
                items_a_cobrar.append({
                    "tipo_item": "MANO_OBRA",
                    "id_producto": None,
                    "descripcion": "Diagnóstico técnico / revisión (presupuesto rechazado)",
                    "cantidad": 1.0,
                    "precio_unitario": diag_total,
                    "subtotal": diag_total,
                    "costo_unitario": 0.0,
                })
        elif presupuesto and presupuesto.items:
            for item in presupuesto.items:
                if str(item.estado_aprobacion).upper() == "APROBADO":
                    cant = float(item.cantidad or 1.0)
                    pu = float(item.precio_unitario or 0.0)
                    subt = round(cant * pu, 2)
                    tipo_it = str(item.tipo_item).upper()

                    costo_u = 0.0
                    if tipo_it == "REPUESTO" and item.id_producto:
                        prod = db.query(Producto).filter(Producto.id_producto == item.id_producto).first()
                        if prod:
                            costo_u = float(prod.costo or 0.0)
                            costo_rep_taller += round(cant * costo_u, 2)
                        subtotal_rep += subt
                    else:
                        subtotal_mo += subt

                    items_a_cobrar.append({
                        "tipo_item": tipo_it,
                        "id_producto": item.id_producto,
                        "descripcion": item.descripcion,
                        "cantidad": cant,
                        "precio_unitario": pu,
                        "subtotal": subt,
                        "costo_unitario": costo_u,
                    })

        # Sumar daños adicionales aprobados (Proceso 7.1)
        danos_aprobados = (
            scoped_query(db, DanoAdicional)
            .filter(DanoAdicional.id_registro == reg.id_registro, DanoAdicional.estado == "APROBADO")
            .all()
        )
        if (not presupuesto or (not presupuesto.items and not presupuesto_rechazado)) and danos_aprobados:
            if nota_existente:
                for it_prev in nota_existente.items:
                    if it_prev.tipo_item == "CARGO_ADICIONAL":
                        continue
                    if not str(it_prev.descripcion or "").startswith("[Adicional aprobado]: "):
                        subt_prev = round(float(it_prev.subtotal or 0.0), 2)
                        tipo_prev = str(it_prev.tipo_item or "MANO_OBRA").upper()
                        costo_u_prev = float(it_prev.costo_unitario or 0.0)
                        if tipo_prev == "REPUESTO":
                            subtotal_rep += subt_prev
                            costo_rep_taller += round(float(it_prev.cantidad or 1.0) * costo_u_prev, 2)
                        else:
                            subtotal_mo += subt_prev
                        items_a_cobrar.append({
                            "tipo_item": tipo_prev,
                            "id_producto": it_prev.id_producto,
                            "descripcion": it_prev.descripcion,
                            "cantidad": float(it_prev.cantidad or 1.0),
                            "precio_unitario": float(it_prev.precio_unitario or 0.0),
                            "subtotal": subt_prev,
                            "costo_unitario": costo_u_prev,
                        })
            else:
                total_danos = round(sum(float(d.costo_estimado or 0.0) for d in danos_aprobados), 2)
                base_sin_danos = round(float(reg.costo_total or 0.0) - total_danos, 2)
                if base_sin_danos > 0:
                    subtotal_mo += base_sin_danos
                    items_a_cobrar.append({
                        "tipo_item": "MANO_OBRA",
                        "id_producto": None,
                        "descripcion": reg.descripcion or "Servicio de reparación automotriz",
                        "cantidad": 1.0,
                        "precio_unitario": base_sin_danos,
                        "subtotal": base_sin_danos,
                        "costo_unitario": 0.0,
                    })

        for da in danos_aprobados:
            c = float(da.costo_estimado or 0.0)
            costo_u = 0.0
            if da.id_producto:
                prod = db.query(Producto).filter(Producto.id_producto == da.id_producto).first()
                if prod:
                    costo_u = float(prod.costo or 0.0)
                    costo_rep_taller += costo_u
                subtotal_rep += c
                tipo_it = "REPUESTO"
            else:
                subtotal_mo += c
                tipo_it = "MANO_OBRA"

            items_a_cobrar.append({
                "tipo_item": tipo_it,
                "id_producto": da.id_producto,
                "descripcion": f"[Adicional aprobado]: {da.descripcion}",
                "cantidad": 1.0,
                "precio_unitario": c,
                "subtotal": c,
                "costo_unitario": costo_u,
            })

        # Si no hubo items detallados, cobrar el costo_total registrado en la orden
        if not items_a_cobrar:
            # El total de la orden ya puede tener descuento. Reutilizar el bruto
            # original evita descontar otra vez en cada preparación/reintento.
            costo_base = (sum(float(it.subtotal or 0) for it in nota_existente.items if it.tipo_item != "CARGO_ADICIONAL")
                          if nota_existente else max(0.0, float(reg.costo_total or 0.0) - sum(float(c.monto) for c in cargos)))
            subtotal_mo = costo_base
            items_a_cobrar.append({
                "tipo_item": "MANO_OBRA",
                "id_producto": None,
                "descripcion": reg.descripcion or "Servicio de reparación automotriz",
                "cantidad": 1.0,
                "precio_unitario": costo_base,
                "subtotal": costo_base,
                "costo_unitario": 0.0,
            })

        # Los cargos de cobro permanecen al recalcular, sin contarse dos veces.
        items_a_cobrar.extend(cargos_cobro)
        subtotal_mo += sum(it["subtotal"] for it in cargos_cobro)

        descuento_presupuesto = 0.0 if presupuesto_rechazado else (presupuesto.descuento if presupuesto else 0.0)
        descuento = float(payload.descuento if payload.descuento is not None else
                          (nota_existente.descuento if nota_existente else descuento_presupuesto) or 0.0)
        total_cobro = max(0.0, round(subtotal_rep + subtotal_mo - descuento, 2))
        ganancia_neta = round(total_cobro - costo_rep_taller, 2)

        # Crear o actualizar nota de venta
        if nota_existente and (nota_existente.estado_pago in ("PENDIENTE", "PARCIAL") or reg.estado_pago != "PAGADO"):
            nota = nota_existente
            # Limpiar items anteriores para recalcular
            nota.items.clear()
        else:
            numero_nv = NotaDeVentaService.generar_numero_nota_venta(db)
            nota = NotaDeVenta(
                numero_nota_venta=numero_nv,
                id_registro=reg.id_registro,
                cliente_nombre=cliente_nombre,
                fecha_emision=datetime.now(),
                estado_pago="PENDIENTE",
            )
            db.add(nota)

        if float(reg.monto_pagado or 0) > total_cobro:
            raise BusinessValidationError("El total no puede ser menor a los pagos registrados")
        reg.costo_total = total_cobro
        nota.cliente_nombre = cliente_nombre
        nota.cliente_cedula = cliente_cedula
        nota.cliente_telefono = cliente_telefono
        nota.cliente_correo = cliente_correo
        nota.vehiculo_placa = vehiculo_placa
        nota.vehiculo_descripcion = vehiculo_desc
        nota.subtotal_repuestos = round(subtotal_rep, 2)
        nota.subtotal_mano_obra = round(subtotal_mo, 2)
        nota.descuento = round(descuento, 2)
        nota.total = total_cobro
        nota.costo_repuestos_taller = round(costo_rep_taller, 2)
        nota.horas_mecanico = round(horas_mec, 2)
        nota.tarifa_hora_mecanico = round(tarifa_hora, 2)
        nota.pago_mecanico = round(pago_mec, 2)
        nota.ganancia_neta_taller = round(ganancia_neta, 2)
        nota.observaciones = payload.observaciones

        amount = float(reg.monto_pagado or 0)
        reg.estado_pago = "PAGADO" if amount > 0 and amount == nota.total else "PARCIAL" if amount else "PENDIENTE"
        nota.estado_pago = reg.estado_pago
        nota.fecha_pago = reg.fecha_facturado if reg.estado_pago == "PAGADO" else None
        db.flush()

        for it in items_a_cobrar:
            item_db = ItemNotaDeVenta(
                id_nota_venta=nota.id_nota_venta,
                tipo_item=it["tipo_item"],
                id_producto=it["id_producto"],
                descripcion=it["descripcion"],
                cantidad=it["cantidad"],
                precio_unitario=it["precio_unitario"],
                subtotal=it["subtotal"],
                costo_unitario=it["costo_unitario"],
            )
            db.add(item_db)

        if commit:
            db.commit()
        else:
            db.flush()
        db.refresh(nota)
        return nota.to_dict()

    @staticmethod
    def confirmar_pago(db: Session, id_nota_venta: int, payload: Any) -> Dict[str, Any]:
        """
        Procesos 11, 11.1, 12, 13, 13.1 y 14:
        - Confirma el pago (Efectivo, Transferencia o Tarjeta).
        - Si está incompleto, retiene la orden (Proceso 11.1).
        - Emite Nota de Venta formal (Proceso 12: pago confirmado).
        - Descuenta repuestos de bodega y Kardex (Proceso 13 y 13.1).
        - Cierra finanzas y calcula la ganancia (Proceso 14).
        """
        metodo_norm = (payload.metodo_pago or "").strip().upper()
        if metodo_norm == "EFECTIVO":
            from app.modules.finanzas.service import CajaService
            CajaService.bloquear_operacion(db)

        nota = scoped_query(db, NotaDeVenta).filter(NotaDeVenta.id_nota_venta == id_nota_venta).first()
        if not nota:
            raise EntityNotFoundError("Nota de Venta", id_nota_venta)

        from app.modules.taller.pagos import registrar_abono, PagoOrden
        reg = scoped_query(db, Registro).filter(Registro.id_registro == nota.id_registro).with_for_update(of=Registro).first()
        if not reg:
            raise EntityNotFoundError("Orden", nota.id_registro)
        db.refresh(nota)

        # P1-06: Verificar idempotencia ANTES de rechazar estado PAGADO
        if payload.id_operacion:
            prev_pago = (
                scoped_query(db, PagoOrden)
                .filter_by(id_registro=reg.id_registro, id_operacion=payload.id_operacion)
                .first()
            )
            if prev_pago:
                ref_norm = (payload.numero_referencia or "").strip() or None
                if (
                    float(prev_pago.monto) != float(payload.monto_recibido or 0.0)
                    or prev_pago.metodo != metodo_norm
                    or prev_pago.referencia != ref_norm
                ):
                    raise BusinessValidationError("La operación ya existe con otros datos de pago")
                return {
                    "exito": True,
                    "idempotente": True,
                    "mensaje": f"Pago ya procesado previamente para Nota de Venta #{nota.numero_nota_venta}.",
                    "estado_pago": nota.estado_pago,
                    "estado_orden": reg.estado,
                    "monto_pagado": round(float(reg.monto_pagado or 0.0), 2),
                    "saldo_pendiente": round(max(0.0, float(nota.total or 0.0) - float(reg.monto_pagado or 0.0)), 2),
                    "nota_de_venta": nota.to_dict(),
                    "resumen_financiero": {
                        "total_ingreso": nota.total,
                        "costo_repuestos": nota.costo_repuestos_taller,
                        "pago_mecanico": nota.pago_mecanico,
                        "ganancia_neta": nota.ganancia_neta_taller,
                    },
                    "alertas_stock_minimo": [],
                }

        if nota.estado_pago == "PAGADO":
            raise BusinessValidationError("La nota de venta ya fue pagada")
        reg.costo_total = nota.total
        monto = float(payload.monto_recibido or 0.0)
        if not metodo_norm:
            raise BusinessValidationError("El método de pago es obligatorio")

        registrar_abono(db, reg, monto, metodo_norm, payload.id_usuario_cajero, payload.numero_referencia, payload.id_operacion)
        if reg.estado_pago == "PARCIAL":
            nota.estado_pago = "PARCIAL"
            db.commit()
            return {"exito": True, "estado_pago": "PARCIAL", "estado_orden": reg.estado,
                    "monto_pagado": reg.monto_pagado, "saldo_pendiente": round(nota.total - reg.monto_pagado, 2),
                    "nota_de_venta": nota.to_dict(), "mensaje": "Abono registrado; queda saldo pendiente"}

        ahora = datetime.now()
        nota.estado_pago = "PAGADO"
        nota.metodo_pago = metodo_norm
        nota.numero_referencia_pago = (payload.numero_referencia or "").strip() or None
        nota.comprobante_url = payload.comprobante_url
        nota.fecha_pago = ahora
        nota.id_usuario_cajero = payload.id_usuario_cajero

        from app.modules.inventario.movimientos import asegurar_consumo
        required = {}
        for item in nota.items:
            if item.tipo_item == "REPUESTO" and item.id_producto:
                required[item.id_producto] = required.get(item.id_producto, 0) + float(item.cantidad)
        alertas_reposicion = []
        for product_id, qty in sorted(required.items()):
            asegurar_consumo(
                db,
                nota.id_registro,
                product_id,
                qty,
                "COBRO_NOTA_VENTA",
                payload.id_usuario_cajero,
                cerrar_reservas=True,
                permitir_en_cobro=True,
            )
            prod = db.query(Producto).filter_by(id_producto=product_id).first()
            if prod.alerta_stock_minimo:
                alertas_reposicion.append({"id_producto": product_id, "nombre": prod.nombre, "stock_actual": prod.stock, "stock_minimo": prod.stock_minimo})

        # Actualizar el importe y fecha de cobro sin cambiar el trabajo.
        reg = scoped_query(db, Registro).filter(Registro.id_registro == nota.id_registro).first()
        if reg:
            # El cobro no modifica el estado del trabajo.
            reg.fecha_facturado = ahora
            reg.costo_total = nota.total

        db.commit()
        db.refresh(nota)
        if reg:
            db.refresh(reg)

        return {
            "exito": True,
            "mensaje": f"Pago confirmado exitosamente. Nota de Venta #{nota.numero_nota_venta} emitida.",
            "estado_pago": "PAGADO",
            "estado_orden": reg.estado,
            "nota_de_venta": nota.to_dict(),
            "resumen_financiero": {
                "total_ingreso": nota.total,
                "costo_repuestos": nota.costo_repuestos_taller,
                "pago_mecanico": nota.pago_mecanico,
                "ganancia_neta": nota.ganancia_neta_taller,
            },
            "alertas_stock_minimo": alertas_reposicion,
        }

    @staticmethod
    def obtener_por_id(db: Session, id_nota_venta: int) -> Dict[str, Any]:
        nv = scoped_query(db, NotaDeVenta).filter(NotaDeVenta.id_nota_venta == id_nota_venta).first()
        if not nv:
            raise EntityNotFoundError("Nota de Venta", id_nota_venta)
        return nv.to_dict()

    @staticmethod
    def obtener_por_registro(db: Session, id_registro: int) -> Optional[Dict[str, Any]]:
        nv = (
            scoped_query(db, NotaDeVenta)
            .filter(NotaDeVenta.id_registro == id_registro)
            .order_by(NotaDeVenta.id_nota_venta.desc())
            .first()
        )
        return nv.to_dict() if nv else None

    @staticmethod
    def listar_todas(db: Session, estado_pago: Optional[str] = None) -> List[Dict[str, Any]]:
        query = scoped_query(db, NotaDeVenta)
        if estado_pago:
            query = query.filter(func.upper(NotaDeVenta.estado_pago) == estado_pago.strip().upper())
        notas = query.order_by(NotaDeVenta.fecha_emision.desc()).all()
        return [n.to_dict() for n in notas]

    @staticmethod
    def reporte_financiero_global(
        db: Session,
        fecha_inicio: Optional[str] = None,
        fecha_fin: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Proceso 14 / Proceso Fin-8: Reporte de ingresos, costos de repuestos, pagos a mecánicos y utilidades netas.
        Soporta filtro opcional por rango de fechas (fecha_inicio, fecha_fin).
        """
        from datetime import date
        fi = ff = None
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

        from app.modules.finanzas.service import FinanzasService
        resumen_fin = FinanzasService.resumen_financiero_periodo(
            db, fecha_inicio=fecha_inicio, fecha_fin=fecha_fin
        )

        q = scoped_query(db, NotaDeVenta).filter(NotaDeVenta.estado_pago == "PAGADO")
        if fi:
            q = q.filter(NotaDeVenta.fecha_pago >= datetime.combine(fi, datetime.min.time()))
        if ff:
            q = q.filter(NotaDeVenta.fecha_pago <= datetime.combine(ff, datetime.max.time()))
        notas_pagadas = q.all()
        ingresos_notas_pagadas = sum(float(n.total or 0.0) for n in notas_pagadas)
        total_costo_repuestos = sum(float(n.costo_repuestos_taller or 0.0) for n in notas_pagadas)
        total_pago_mecanicos = sum(float(n.pago_mecanico or 0.0) for n in notas_pagadas)
        ganancia_neta_notas = sum(float(n.ganancia_neta_taller or 0.0) for n in notas_pagadas)

        # P1-07: Fuente única reconciliada con /api/finanzas/resumen-periodo
        return {
            "fecha_inicio": fi.isoformat() if fi else None,
            "fecha_fin": ff.isoformat() if ff else None,
            "total_notas_cobradas": len(notas_pagadas),
            "ingresos_notas_pagadas": round(ingresos_notas_pagadas, 2),
            "ingresos_servicios": resumen_fin["ingresos_servicios"],
            "ingresos_mostrador": resumen_fin["ingresos_mostrador"],
            "ingresos_totales": resumen_fin["total_ingresos"],
            "total_ingresos": resumen_fin["total_ingresos"],
            "total_egresos": resumen_fin["total_egresos"],
            "egresos_totales": resumen_fin["total_egresos"],
            "balance_neto": resumen_fin["balance_neto"],
            "saldo_neto": resumen_fin["balance_neto"],
            "desglose_metodos": resumen_fin["desglose_metodos"],
            "ingresos_sin_metodo_clasificado": resumen_fin.get("ingresos_sin_metodo_clasificado", 0.0),
            "nota_conciliacion": resumen_fin.get("nota_conciliacion"),
            "costo_total_repuestos": round(total_costo_repuestos, 2),
            "pago_total_mecanicos": round(total_pago_mecanicos, 2),
            "ganancia_neta_taller": round(ganancia_neta_notas, 2),
        }


