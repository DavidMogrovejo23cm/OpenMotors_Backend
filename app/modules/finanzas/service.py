"""Servicios de gestión financiera, catálogo de movimientos, cuentas por cobrar y caja."""
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional
from sqlalchemy import func, text, update
from sqlalchemy.orm import Session

from app.core.exceptions import BusinessValidationError, ConflictError, EntityNotFoundError
from app.modules.finanzas.models import (
    CategoriaMovimiento,
    PagoEmpleado,
    MovimientoCaja,
    CierreCaja,
)
from app.modules.sistema.auditoria import registrar_auditoria
from app.modules.taller.models import Registro
from app.modules.taller.pagos import PagoOrden
from app.modules.taller.service import RegistroService
from app.modules.facturacion.models import Factura
from app.modules.vehiculos.models import Vehiculo


DEFAULT_CATEGORIAS = [
    ("Compra inventario", "EGRESO", "Reposición de repuestos y materiales", False),
    ("Sueldo", "EGRESO", "Pago de remuneración fija o periódica a personal", True),
    ("Bono", "EGRESO", "Bonificación o incentivo al personal", True),
    ("Comisión", "EGRESO", "Comisión por órdenes o trabajos ejecutados", True),
    ("Anticipo", "EGRESO", "Adelanto de pago al personal", True),
    ("Servicio externo", "EGRESO", "Servicios tercerizados (rectificadora, grúa, etc.)", False),
    ("Alquiler", "EGRESO", "Arriendo del local del taller", False),
    ("Servicios básicos", "EGRESO", "Agua, luz, internet y telefonía", False),
    ("Herramientas", "EGRESO", "Adquisición o mantenimiento de herramientas", False),
    ("Otro", "EGRESO", "Otros gastos operativos", False),
    ("Servicio de taller", "INGRESO", "Ingresos por órdenes de trabajo y reparaciones", False),
    ("Venta mostrador", "INGRESO", "Venta directa de repuestos desde inventario", False),
    ("Ingreso a caja", "INGRESO", "Ingreso manual de efectivo a caja", False),
]


def _parse_money(val: Any, allow_zero: bool = False) -> float:
    try:
        dec = Decimal(str(val))
    except (InvalidOperation, ValueError):
        raise BusinessValidationError("El monto ingresado es inválido")
    if not dec.is_finite():
        raise BusinessValidationError("El monto ingresado es inválido")
    if allow_zero:
        if dec < 0:
            raise BusinessValidationError("El monto no puede ser negativo")
    else:
        if dec <= 0:
            raise BusinessValidationError("El monto debe ser mayor a cero")
    if dec > Decimal("9999999999.99"):
        raise BusinessValidationError("El monto supera el máximo permitido")
    if dec != dec.quantize(Decimal("0.01")):
        raise BusinessValidationError("El monto debe tener máximo dos decimales")
    return float(dec)


def _parse_date_range(fecha_inicio: Optional[str], fecha_fin: Optional[str]) -> tuple[Optional[date], Optional[date]]:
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
    return fi, ff


class FinanzasService:
    @staticmethod
    def asegurar_categorias(db: Session) -> None:
        if db.query(CategoriaMovimiento).count() > 0:
            return
        for nombre, tipo, desc, es_personal in DEFAULT_CATEGORIAS:
            db.add(
                CategoriaMovimiento(
                    nombre=nombre,
                    tipo=tipo,
                    descripcion=desc,
                    es_personal=es_personal,
                    activa=True,
                )
            )
        db.commit()

    @staticmethod
    def listar_categorias(
        db: Session,
        tipo: Optional[str] = None,
        incluir_inactivas: bool = False,
    ) -> List[Dict[str, Any]]:
        FinanzasService.asegurar_categorias(db)
        query = db.query(CategoriaMovimiento)
        if not incluir_inactivas:
            query = query.filter(CategoriaMovimiento.activa == True)  # noqa: E712
        if tipo is not None:
            t = tipo.strip().upper()
            if t not in ("INGRESO", "EGRESO", "AMBOS"):
                raise BusinessValidationError("El tipo debe ser INGRESO, EGRESO o AMBOS")
            query = query.filter((CategoriaMovimiento.tipo == t) | (CategoriaMovimiento.tipo == "AMBOS"))
        return [c.to_dict() for c in query.order_by(CategoriaMovimiento.tipo.asc(), CategoriaMovimiento.nombre.asc()).all()]

    @staticmethod
    def crear_categoria(
        db: Session,
        nombre: str,
        tipo: str,
        descripcion: Optional[str],
        es_personal: bool,
        actor_id: int,
    ) -> Dict[str, Any]:
        FinanzasService.asegurar_categorias(db)
        nombre_limpio = (nombre or "").strip()
        if len(nombre_limpio) < 2:
            raise BusinessValidationError("El nombre de la categoría es obligatorio")
        tipo_norm = (tipo or "EGRESO").strip().upper()
        if tipo_norm not in ("INGRESO", "EGRESO", "AMBOS"):
            raise BusinessValidationError("El tipo debe ser INGRESO, EGRESO o AMBOS")
        existente = (
            db.query(CategoriaMovimiento)
            .filter(func.lower(CategoriaMovimiento.nombre) == nombre_limpio.lower())
            .first()
        )
        if existente:
            raise ConflictError("Ya existe una categoría financiera con ese nombre")
        cat = CategoriaMovimiento(
            nombre=nombre_limpio,
            tipo=tipo_norm,
            descripcion=descripcion.strip() if descripcion else None,
            es_personal=bool(es_personal),
            activa=True,
        )
        db.add(cat)
        db.flush()
        registrar_auditoria(
            db,
            actor_id,
            "FINANZAS_CATEGORIA_CREADA",
            "CategoriaMovimiento",
            cat.id_categoria,
            f"Categoría financiera creada: {cat.nombre} ({cat.tipo})",
        )
        db.commit()
        db.refresh(cat)
        return cat.to_dict()

    @staticmethod
    def actualizar_categoria(
        db: Session,
        id_categoria: int,
        nombre: Optional[str],
        tipo: Optional[str],
        descripcion: Optional[str],
        es_personal: Optional[bool],
        actor_id: int,
        fields_set: Optional[set] = None,
    ) -> Dict[str, Any]:
        FinanzasService.asegurar_categorias(db)
        cat = db.get(CategoriaMovimiento, id_categoria)
        if not cat:
            raise EntityNotFoundError("Categoría financiera", id_categoria)

        if nombre is not None:
            nombre_limpio = nombre.strip()
            if len(nombre_limpio) < 2:
                raise BusinessValidationError("El nombre de la categoría es obligatorio")
            existente = (
                db.query(CategoriaMovimiento)
                .filter(
                    func.lower(CategoriaMovimiento.nombre) == nombre_limpio.lower(),
                    CategoriaMovimiento.id_categoria != id_categoria,
                )
                .first()
            )
            if existente:
                raise ConflictError("Ya existe una categoría financiera con ese nombre")
            cat.nombre = nombre_limpio

        if tipo is not None:
            tipo_norm = tipo.strip().upper()
            if tipo_norm not in ("INGRESO", "EGRESO", "AMBOS"):
                raise BusinessValidationError("El tipo debe ser INGRESO, EGRESO o AMBOS")
            cat.tipo = tipo_norm

        if fields_set is None or "descripcion" in fields_set or descripcion is not None:
            cat.descripcion = descripcion.strip() if descripcion else None

        if es_personal is not None:
            cat.es_personal = bool(es_personal)

        db.flush()
        registrar_auditoria(
            db,
            actor_id,
            "FINANZAS_CATEGORIA_ACTUALIZADA",
            "CategoriaMovimiento",
            cat.id_categoria,
            f"Categoría financiera actualizada: {cat.nombre} ({cat.tipo})",
        )
        db.commit()
        db.refresh(cat)
        return cat.to_dict()

    @staticmethod
    def cambiar_estado_categoria(
        db: Session,
        id_categoria: int,
        activa: Optional[bool],
        actor_id: int,
    ) -> Dict[str, Any]:
        FinanzasService.asegurar_categorias(db)
        cat = db.get(CategoriaMovimiento, id_categoria)
        if not cat:
            raise EntityNotFoundError("Categoría financiera", id_categoria)

        nuevo_estado = (not bool(cat.activa)) if activa is None else bool(activa)
        cat.activa = nuevo_estado
        estado_txt = "activada" if nuevo_estado else "desactivada"

        db.flush()
        registrar_auditoria(
            db,
            actor_id,
            "FINANZAS_CATEGORIA_ESTADO",
            "CategoriaMovimiento",
            cat.id_categoria,
            f"Categoría financiera {estado_txt}: {cat.nombre}",
        )
        db.commit()
        db.refresh(cat)
        return cat.to_dict()

    @staticmethod
    def validar_categoria_egreso(db: Session, categoria: Optional[str], concepto: str) -> str:
        """Valida que una categoría explícita exista en el catálogo activo; si se omite, infiere o conserva compatibilidad."""
        FinanzasService.asegurar_categorias(db)
        if categoria and categoria.strip():
            cat = (
                db.query(CategoriaMovimiento)
                .filter(
                    func.lower(CategoriaMovimiento.nombre) == categoria.strip().lower(),
                    CategoriaMovimiento.activa == True,  # noqa: E712
                    CategoriaMovimiento.tipo.in_(["EGRESO", "AMBOS"]),
                )
                .first()
            )
            if not cat:
                raise BusinessValidationError(f"Categoría de egreso inválida o no registrada en el catálogo: {categoria}")
            return cat.nombre
        match_concepto = (
            db.query(CategoriaMovimiento)
            .filter(
                func.lower(CategoriaMovimiento.nombre) == concepto.strip().lower(),
                CategoriaMovimiento.activa == True,  # noqa: E712
                CategoriaMovimiento.tipo.in_(["EGRESO", "AMBOS"]),
            )
            .first()
        )
        return match_concepto.nombre if match_concepto else "Otro"

    @staticmethod
    def consultar_deudas_clientes(
        db: Session,
        id_cliente: Optional[int] = None,
        q: Optional[str] = None,
    ) -> Dict[str, Any]:
        """RF-36 / HU-46: Consolidado de cuentas por cobrar agrupado por cliente."""
        query = db.query(Registro).filter(
            func.coalesce(Registro.costo_total, 0.0) > func.coalesce(Registro.monto_pagado, 0.0)
        )
        if id_cliente is not None:
            query = query.join(Vehiculo, Registro.id_vehiculo == Vehiculo.id_vehiculo).filter(
                Vehiculo.id_usuario == id_cliente
            )
        registros = query.order_by(Registro.fecha.desc(), Registro.id_registro.desc()).all()
        dtos = RegistroService.construir_listados_batch(db, registros)
        por_cliente: Dict[int, Dict[str, Any]] = {}
        busqueda = (q or "").strip().lower()

        for dto in dtos:
            saldo = float(dto.get("saldo_pendiente") or 0.0)
            if saldo <= 0.009:
                continue
            cid = int(dto.get("id_cliente") or 0)
            if id_cliente is not None and cid != id_cliente:
                continue
            if busqueda:
                haystack = " ".join([
                    str(dto.get("nombre_cliente") or ""),
                    str(dto.get("cliente_cedula") or ""),
                    str(dto.get("placa") or ""),
                ]).lower()
                if busqueda not in haystack:
                    continue

            if cid not in por_cliente:
                por_cliente[cid] = {
                    "id_cliente": cid,
                    "nombre_cliente": dto.get("nombre_cliente") or "Cliente General",
                    "cedula": dto.get("cliente_cedula"),
                    "telefono": dto.get("cliente_telefono"),
                    "correo": dto.get("cliente_correo"),
                    "total_facturado": 0.0,
                    "total_abonado": 0.0,
                    "saldo_total_pendiente": 0.0,
                    "cantidad_ordenes": 0,
                    "ordenes": [],
                }
            bucket = por_cliente[cid]
            costo = float(dto.get("costo_total") or 0.0)
            pagado = float(dto.get("monto_pagado") or 0.0)
            bucket["total_facturado"] = round(bucket["total_facturado"] + costo, 2)
            bucket["total_abonado"] = round(bucket["total_abonado"] + pagado, 2)
            bucket["saldo_total_pendiente"] = round(bucket["saldo_total_pendiente"] + saldo, 2)
            bucket["cantidad_ordenes"] += 1
            bucket["ordenes"].append({
                "id_registro": dto["id_registro"],
                "fecha": dto["fecha"],
                "placa": dto["placa"],
                "marca_vehiculo": dto["marca_vehiculo"],
                "modelo_vehiculo": dto["modelo_vehiculo"],
                "tipo_servicio": dto["tipo_servicio"],
                "estado": dto["estado"],
                "estado_pago": dto["estado_pago"],
                "costo_total": costo,
                "monto_pagado": pagado,
                "saldo_pendiente": saldo,
                "pagos": dto.get("pagos", []),
            })

        clientes_lista = sorted(
            por_cliente.values(),
            key=lambda item: item["saldo_total_pendiente"],
            reverse=True,
        )
        total_cartera = round(sum(c["saldo_total_pendiente"] for c in clientes_lista), 2)
        return {
            "total_clientes_con_deuda": len(clientes_lista),
            "total_cartera_pendiente": total_cartera,
            "clientes": clientes_lista,
        }

    @staticmethod
    def resumen_financiero_periodo(
        db: Session,
        fecha_inicio: Optional[str] = None,
        fecha_fin: Optional[str] = None,
    ) -> Dict[str, Any]:
        """RF-38 / HU-48: Resumen financiero calculado en servidor por rango de fechas."""
        fi, ff = _parse_date_range(fecha_inicio, fecha_fin)

        pagos_q = db.query(PagoOrden)
        if fi:
            pagos_q = pagos_q.filter(PagoOrden.fecha >= datetime.combine(fi, datetime.min.time()))
        if ff:
            pagos_q = pagos_q.filter(PagoOrden.fecha <= datetime.combine(ff, datetime.max.time()))
        pagos = pagos_q.all()

        desglose_metodos = {
            "EFECTIVO": 0.0,
            "TRANSFERENCIA": 0.0,
            "TARJETA": 0.0,
            "OTRO": 0.0,
            "SIN_CLASIFICAR": 0.0,
        }
        ingresos_servicios = 0.0
        for p in pagos:
            m = float(p.monto or 0.0)
            ingresos_servicios += m
            met_raw = (p.metodo or "").strip().upper()
            met = met_raw if met_raw in ("EFECTIVO", "TRANSFERENCIA", "TARJETA", "OTRO") else "SIN_CLASIFICAR"
            desglose_metodos[met] = round(desglose_metodos.get(met, 0.0) + m, 2)

        # El acumulado puede incluir abonos anteriores al historial de pagos.
        # Conciliar contra TODOS los pagos, incluso al consultar solo un período.
        pagos_por_orden = dict(db.query(PagoOrden.id_registro, func.sum(PagoOrden.monto))
                              .group_by(PagoOrden.id_registro).all())
        for reg in db.query(Registro).filter(Registro.monto_pagado > 0).all():
            monto_hist = round(float(reg.monto_pagado or 0) - float(pagos_por_orden.get(reg.id_registro, 0)), 2)
            if monto_hist <= 0:
                continue
            # Con pagos posteriores, fecha_facturado corresponde al último cobro;
            # la fecha de la orden es la única referencia histórica conservada.
            ref_date = reg.fecha if reg.id_registro in pagos_por_orden else (reg.fecha_facturado.date() if reg.fecha_facturado else reg.fecha)
            if fi and ref_date < fi:
                continue
            if ff and ref_date > ff:
                continue
            ingresos_servicios += monto_hist
            desglose_metodos["SIN_CLASIFICAR"] = round(desglose_metodos["SIN_CLASIFICAR"] + monto_hist, 2)

        # Ventas directas de inventario (origen_venta == 'INVENTARIO' no asociadas a orden)
        ordenes_facturas = {
            r.id_factura for r in db.query(Registro.id_factura).filter(Registro.id_factura.isnot(None)).all()
        }
        fac_q = db.query(Factura).filter(Factura.origen_venta == "INVENTARIO")
        if fi:
            fac_q = fac_q.filter(Factura.fecha_emision >= datetime.combine(fi, datetime.min.time()))
        if ff:
            fac_q = fac_q.filter(Factura.fecha_emision <= datetime.combine(ff, datetime.max.time()))
        ingresos_mostrador = 0.0
        cantidad_ventas_mostrador = 0
        for f in fac_q.all():
            if f.id_factura in ordenes_facturas:
                continue
            monto_fac = float(f.costo_total or 0.0)
            ingresos_mostrador += monto_fac
            cantidad_ventas_mostrador += 1
            met_fac_raw = (getattr(f, "metodo_pago", None) or "").strip().upper()
            met_fac = met_fac_raw if met_fac_raw in ("EFECTIVO", "TRANSFERENCIA", "TARJETA", "OTRO") else "SIN_CLASIFICAR"
            desglose_metodos[met_fac] = round(desglose_metodos.get(met_fac, 0.0) + monto_fac, 2)

        # Egresos y pagos a empleados (excluir anulados)
        gastos_q = db.query(PagoEmpleado).filter(PagoEmpleado.anulado.is_not(True))
        if fi:
            gastos_q = gastos_q.filter(PagoEmpleado.fecha >= fi)
        if ff:
            gastos_q = gastos_q.filter(PagoEmpleado.fecha <= ff)
        gastos = gastos_q.all()

        egresos_empleados = sum(float(g.monto or 0.0) for g in gastos if g.id_empleado and g.id_empleado > 0)
        egresos_operativos = sum(float(g.monto or 0.0) for g in gastos if not g.id_empleado or g.id_empleado == 0)
        egresos_por_categoria: Dict[str, float] = {}
        for g in gastos:
            cat_nombre = (g.categoria or g.concepto or "Otro").strip()
            egresos_por_categoria[cat_nombre] = round(
                egresos_por_categoria.get(cat_nombre, 0.0) + float(g.monto or 0.0), 2
            )

        total_ingresos = round(ingresos_servicios + ingresos_mostrador, 2)
        total_egresos = round(egresos_empleados + egresos_operativos, 2)
        balance_neto = round(total_ingresos - total_egresos, 2)
        sin_clasificar = round(desglose_metodos.get("SIN_CLASIFICAR", 0.0), 2)
        nota_conciliacion = (
            f"Existen ${sin_clasificar:.2f} de cobros o ventas históricas sin método de pago registrado, "
            "agrupados en SIN_CLASIFICAR sin asignarse automáticamente a EFECTIVO."
            if sin_clasificar > 0
            else "Todos los ingresos del período tienen método de pago clasificado y concilian con el total."
        )

        return {
            "fecha_inicio": fi.isoformat() if fi else None,
            "fecha_fin": ff.isoformat() if ff else None,
            "ingresos_servicios": round(ingresos_servicios, 2),
            "ingresos_mostrador": round(ingresos_mostrador, 2),
            "total_ingresos": total_ingresos,
            "desglose_metodos": desglose_metodos,
            "ingresos_sin_metodo_clasificado": sin_clasificar,
            "nota_conciliacion": nota_conciliacion,
            "egresos_empleados": round(egresos_empleados, 2),
            "egresos_operativos": round(egresos_operativos, 2),
            "egresos_por_categoria": egresos_por_categoria,
            "total_egresos": total_egresos,
            "balance_neto": balance_neto,
            "cantidad_cobros": len(pagos),
            "cantidad_ventas_mostrador": cantidad_ventas_mostrador,
            "cantidad_egresos": len(gastos),
        }


class CajaService:
    @staticmethod
    def bloquear_operacion(db: Session) -> None:
        """Serializa el saldo global hasta commit/rollback, incluso sin caja abierta."""
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("SELECT pg_advisory_xact_lock(674201, 1)"))
        elif db.get_bind().dialect.name == "sqlite":
            # Una escritura sin filas toma el bloqueo de escritura sin alterar datos.
            db.execute(update(CierreCaja).where(CierreCaja.id_cierre == -1)
                       .values(estado=CierreCaja.estado)
                       .execution_options(synchronize_session=False))

    @staticmethod
    def saldo_actual(db: Session) -> float:
        ultimo = (
            db.query(MovimientoCaja)
            .order_by(MovimientoCaja.id_movimiento.desc())
            .first()
        )
        return round(float(ultimo.saldo_resultante), 2) if ultimo else 0.0

    @staticmethod
    def sesion_abierta(db: Session) -> Optional[CierreCaja]:
        return (
            db.query(CierreCaja)
            .filter(CierreCaja.estado == "ABIERTA")
            .order_by(CierreCaja.id_cierre.desc())
            .populate_existing()
            .first()
        )

    @staticmethod
    def resumen(db: Session) -> Dict[str, Any]:
        abierta = CajaService.sesion_abierta(db)
        saldo = CajaService.saldo_actual(db)
        hoy_inicio = datetime.combine(date.today(), datetime.min.time())
        movs_hoy = (
            db.query(MovimientoCaja)
            .filter(MovimientoCaja.fecha >= hoy_inicio)
            .order_by(MovimientoCaja.id_movimiento.asc())
            .all()
        )
        aperturas_hoy = [m for m in movs_hoy if m.tipo == "APERTURA"]
        fondo_apertura_hoy = float(aperturas_hoy[-1].monto or 0.0) if aperturas_hoy else 0.0
        ingresos_hoy = sum(float(m.monto or 0.0) for m in movs_hoy if m.tipo == "INGRESO")
        retiros_hoy = sum(float(m.monto or 0.0) for m in movs_hoy if m.tipo == "RETIRO")
        return {
            "saldo_actual": saldo,
            "caja_abierta": abierta is not None,
            "sesion_actual": abierta.to_dict() if abierta else None,
            "fondo_apertura_hoy": round(fondo_apertura_hoy, 2),
            "ingresos_hoy": round(ingresos_hoy, 2),
            "retiros_hoy": round(retiros_hoy, 2),
        }

    @staticmethod
    def listar_movimientos(
        db: Session,
        fecha_inicio: Optional[str] = None,
        fecha_fin: Optional[str] = None,
        tipo: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        fi, ff = _parse_date_range(fecha_inicio, fecha_fin)
        q = db.query(MovimientoCaja)
        if fi:
            q = q.filter(MovimientoCaja.fecha >= datetime.combine(fi, datetime.min.time()))
        if ff:
            q = q.filter(MovimientoCaja.fecha <= datetime.combine(ff, datetime.max.time()))
        if tipo:
            q = q.filter(func.upper(MovimientoCaja.tipo) == tipo.strip().upper())
        movs = q.order_by(MovimientoCaja.fecha.desc(), MovimientoCaja.id_movimiento.desc()).all()
        return [m.to_dict() for m in movs]

    @staticmethod
    def listar_cierres(db: Session) -> List[Dict[str, Any]]:
        cierres = db.query(CierreCaja).order_by(CierreCaja.id_cierre.desc()).limit(100).all()
        return [c.to_dict() for c in cierres]

    @staticmethod
    def abrir_caja(
        db: Session,
        monto_inicial: Any,
        observaciones: Optional[str],
        actor_id: int,
        es_aporte_adicional: bool = False,
    ) -> Dict[str, Any]:
        CajaService.bloquear_operacion(db)
        if CajaService.sesion_abierta(db):
            raise BusinessValidationError("Ya existe una caja abierta. Ciérrala antes de abrir una nueva.")
        monto = _parse_money(monto_inicial, allow_zero=True)
        ahora = datetime.now()
        saldo_ant = CajaService.saldo_actual(db)
        obs_limpia = observaciones.strip() if observaciones else None

        if saldo_ant == 0:
            nuevo_saldo = monto
            saldo_para_apertura = saldo_ant
            motivo_apertura = "Apertura de caja"
            detalle_ajuste = ""
        elif es_aporte_adicional:
            nuevo_saldo = round(saldo_ant + monto, 2)
            saldo_para_apertura = saldo_ant
            motivo_apertura = "Apertura de caja (aporte adicional)"
            detalle_ajuste = f" (aporte adicional sobre saldo previo ${saldo_ant:.2f})"
        else:
            nuevo_saldo = monto
            diferencia = round(monto - saldo_ant, 2)
            motivo_apertura = "Apertura de caja"
            if abs(diferencia) >= 0.01:
                tipo_aj = "INGRESO" if diferencia > 0 else "RETIRO"
                monto_aj = round(abs(diferencia), 2)
                motivo_aj = (
                    f"Ajuste cambio de turno en apertura "
                    f"({'ingreso' if diferencia > 0 else 'retiro'} respecto a saldo previo ${saldo_ant:.2f})"
                )
                db.add(
                    MovimientoCaja(
                        fecha=ahora,
                        tipo=tipo_aj,
                        monto=monto_aj,
                        motivo=motivo_aj,
                        id_usuario=actor_id,
                        saldo_anterior=saldo_ant,
                        saldo_resultante=nuevo_saldo,
                        observaciones=obs_limpia,
                    )
                )
                saldo_para_apertura = nuevo_saldo
                detalle_ajuste = f" (ajuste de turno {diferencia:+.2f} desde saldo previo ${saldo_ant:.2f})"
            else:
                saldo_para_apertura = saldo_ant
                detalle_ajuste = ""

        sesion = CierreCaja(
            fecha_apertura=ahora,
            monto_inicial=monto,
            total_ingresos=0.0,
            total_retiros=0.0,
            saldo_esperado=nuevo_saldo,
            estado="ABIERTA",
            id_usuario_apertura=actor_id,
            observaciones=obs_limpia,
        )
        db.add(sesion)
        db.add(
            MovimientoCaja(
                fecha=ahora,
                tipo="APERTURA",
                monto=monto,
                motivo=motivo_apertura,
                id_usuario=actor_id,
                saldo_anterior=saldo_para_apertura,
                saldo_resultante=nuevo_saldo,
                observaciones=obs_limpia,
            )
        )
        db.flush()
        registrar_auditoria(
            db,
            actor_id,
            "CAJA_APERTURA",
            "CierreCaja",
            sesion.id_cierre,
            f"Apertura de caja con monto inicial ${monto:.2f}{detalle_ajuste}. Saldo: ${nuevo_saldo:.2f}",
        )
        db.commit()
        db.refresh(sesion)
        return sesion.to_dict()

    @staticmethod
    def registrar_movimiento(
        db: Session,
        tipo: str,
        monto_raw: Any,
        motivo: str,
        referencia: Optional[str],
        observaciones: Optional[str],
        actor_id: int,
        id_registro: Optional[int] = None,
    ) -> Dict[str, Any]:
        CajaService.bloquear_operacion(db)
        abierta = CajaService.sesion_abierta(db)
        if not abierta:
            raise BusinessValidationError("Debes abrir la caja antes de registrar movimientos manuales")
        tipo_norm = (tipo or "").strip().upper()
        if tipo_norm not in ("INGRESO", "RETIRO"):
            raise BusinessValidationError("El tipo de movimiento debe ser INGRESO o RETIRO")
        monto = _parse_money(monto_raw, allow_zero=False)
        motivo_limpio = (motivo or "").strip()
        if len(motivo_limpio) < 3:
            raise BusinessValidationError("El motivo del movimiento de caja es obligatorio")

        saldo_ant = CajaService.saldo_actual(db)
        if tipo_norm == "RETIRO" and monto > saldo_ant:
            raise BusinessValidationError(
                f"Saldo insuficiente en caja para retirar ${monto:.2f} (disponible: ${saldo_ant:.2f})"
            )

        nuevo_saldo = round(saldo_ant + monto if tipo_norm == "INGRESO" else saldo_ant - monto, 2)
        mov = MovimientoCaja(
            fecha=datetime.now(),
            tipo=tipo_norm,
            monto=monto,
            motivo=motivo_limpio,
            referencia=referencia.strip() if referencia else None,
            id_registro=id_registro,
            id_usuario=actor_id,
            saldo_anterior=saldo_ant,
            saldo_resultante=nuevo_saldo,
            observaciones=observaciones.strip() if observaciones else None,
        )
        db.add(mov)

        if tipo_norm == "INGRESO":
            abierta.total_ingresos = round(float(abierta.total_ingresos or 0.0) + monto, 2)
        else:
            abierta.total_retiros = round(float(abierta.total_retiros or 0.0) + monto, 2)
        abierta.saldo_esperado = nuevo_saldo

        db.flush()
        registrar_auditoria(
            db,
            actor_id,
            f"CAJA_{tipo_norm}",
            "MovimientoCaja",
            mov.id_movimiento,
            f"{tipo_norm} en caja por ${monto:.2f}. Motivo: {motivo_limpio}. Saldo: ${nuevo_saldo:.2f}",
        )
        db.commit()
        db.refresh(mov)
        return mov.to_dict()

    @staticmethod
    def cerrar_caja(
        db: Session,
        monto_fisico_raw: Any,
        observaciones: Optional[str],
        actor_id: int,
    ) -> Dict[str, Any]:
        CajaService.bloquear_operacion(db)
        abierta = CajaService.sesion_abierta(db)
        if not abierta:
            raise BusinessValidationError("No hay una sesión de caja abierta para cerrar")
        monto_fisico = _parse_money(monto_fisico_raw, allow_zero=True)
        saldo_esperado = CajaService.saldo_actual(db)
        diferencia = round(monto_fisico - saldo_esperado, 2)
        ahora = datetime.now()

        abierta.fecha_cierre = ahora
        abierta.saldo_esperado = saldo_esperado
        abierta.monto_fisico_contado = monto_fisico
        abierta.diferencia = diferencia
        abierta.estado = "CERRADA"
        abierta.id_usuario_cierre = actor_id
        if observaciones:
            abierta.observaciones = observaciones.strip()

        db.add(
            MovimientoCaja(
                fecha=ahora,
                tipo="CIERRE",
                monto=monto_fisico,
                motivo=f"Cierre / Arqueo de caja (Diferencia: ${diferencia:+.2f})",
                id_usuario=actor_id,
                saldo_anterior=saldo_esperado,
                saldo_resultante=saldo_esperado,
                observaciones=observaciones.strip() if observaciones else None,
            )
        )
        registrar_auditoria(
            db,
            actor_id,
            "CAJA_CIERRE",
            "CierreCaja",
            abierta.id_cierre,
            f"Arqueo/Cierre de caja. Esperado: ${saldo_esperado:.2f}, Físico: ${monto_fisico:.2f}, Dif: ${diferencia:+.2f}",
        )
        db.commit()
        db.refresh(abierta)
        return abierta.to_dict()

    @staticmethod
    def _asegurar_sesion_abierta_automatica(db: Session, actor_id: Optional[int]) -> CierreCaja:
        """Si no existe una sesión de caja abierta, inicia una automáticamente preservando el saldo previo."""
        abierta = CajaService.sesion_abierta(db)
        if abierta:
            return abierta
        ahora = datetime.now()
        saldo_ant = CajaService.saldo_actual(db)
        usuario_id = actor_id if actor_id else None
        sesion = CierreCaja(
            fecha_apertura=ahora,
            monto_inicial=saldo_ant,
            total_ingresos=0.0,
            total_retiros=0.0,
            saldo_esperado=saldo_ant,
            estado="ABIERTA",
            id_usuario_apertura=usuario_id,
            observaciones="Apertura automática por cobro en efectivo",
        )
        db.add(sesion)
        db.add(
            MovimientoCaja(
                fecha=ahora,
                tipo="APERTURA",
                monto=saldo_ant,
                motivo="Apertura automática de caja por cobro en efectivo",
                id_usuario=usuario_id,
                saldo_anterior=saldo_ant,
                saldo_resultante=saldo_ant,
                observaciones="Sesión iniciada automáticamente al registrar cobro en efectivo",
            )
        )
        db.flush()
        registrar_auditoria(
            db,
            usuario_id,
            "CAJA_APERTURA_AUTOMATICA",
            "CierreCaja",
            sesion.id_cierre,
            f"Apertura automática de caja al registrar cobro en efectivo. Saldo previo: ${saldo_ant:.2f}",
        )
        return sesion

    @staticmethod
    def registrar_cobro_efectivo_si_abierta(db: Session, id_registro: int, monto: float, actor_id: Optional[int]) -> None:
        """Refleja el abono en efectivo de una orden en caja; si no había sesión abierta, inicia una automáticamente."""
        monto_r = round(float(monto), 2)
        if monto_r <= 0:
            return
        CajaService.bloquear_operacion(db)
        abierta = CajaService._asegurar_sesion_abierta_automatica(db, actor_id)
        saldo_ant = CajaService.saldo_actual(db)
        nuevo_saldo = round(saldo_ant + monto_r, 2)
        mov = MovimientoCaja(
            fecha=datetime.now(),
            tipo="INGRESO",
            monto=monto_r,
            motivo=f"Cobro en efectivo Orden #{id_registro}",
            referencia=f"ORD-{id_registro:06d}",
            id_registro=id_registro,
            id_usuario=actor_id if actor_id else None,
            saldo_anterior=saldo_ant,
            saldo_resultante=nuevo_saldo,
        )
        db.add(mov)
        abierta.total_ingresos = round(float(abierta.total_ingresos or 0.0) + monto_r, 2)
        abierta.saldo_esperado = nuevo_saldo
        db.flush()

    @staticmethod
    def registrar_venta_mostrador_efectivo_si_abierta(
        db: Session,
        *,
        id_factura: int,
        monto: float,
        actor_id: int,
    ) -> None:
        """Si hay caja abierta, registra la venta de mostrador en efectivo en la misma transacción."""
        CajaService.bloquear_operacion(db)
        abierta = CajaService.sesion_abierta(db)
        if not abierta or float(monto) <= 0:
            return
        saldo_ant = CajaService.saldo_actual(db)
        monto_r = round(float(monto), 2)
        nuevo_saldo = round(saldo_ant + monto_r, 2)
        db.add(
            MovimientoCaja(
                fecha=datetime.now(),
                tipo="INGRESO",
                monto=monto_r,
                motivo=f"Venta mostrador en efectivo Factura #{id_factura}",
                referencia=f"FAC-{id_factura:06d}",
                id_usuario=actor_id,
                saldo_anterior=saldo_ant,
                saldo_resultante=nuevo_saldo,
            )
        )
        abierta.total_ingresos = round(float(abierta.total_ingresos or 0.0) + monto_r, 2)
        abierta.saldo_esperado = nuevo_saldo

    @staticmethod
    def revertir_venta_mostrador_efectivo_si_abierta(
        db: Session,
        *,
        id_factura: int,
        monto: float,
        actor_id: int,
    ) -> None:
        """Si hay caja abierta y la venta anulada entró originalmente a caja, registra la reversión (total o parcial)."""
        CajaService.bloquear_operacion(db)
        abierta = CajaService.sesion_abierta(db)
        if not abierta or float(monto) <= 0:
            return
        ref = f"FAC-{id_factura:06d}"
        total_ingresado = float(
            db.query(func.coalesce(func.sum(MovimientoCaja.monto), 0.0))
            .filter(MovimientoCaja.referencia == ref, MovimientoCaja.tipo == "INGRESO")
            .scalar()
            or 0.0
        )
        total_revertido = float(
            db.query(func.coalesce(func.sum(MovimientoCaja.monto), 0.0))
            .filter(MovimientoCaja.referencia == ref, MovimientoCaja.tipo == "RETIRO")
            .scalar()
            or 0.0
        )
        pendiente_revertir = round(total_ingresado - total_revertido, 2)
        if total_ingresado <= 0 or pendiente_revertir <= 0:
            return
        monto_r = min(round(float(monto), 2), pendiente_revertir)
        if monto_r <= 0:
            return
        saldo_ant = CajaService.saldo_actual(db)
        if monto_r > saldo_ant:
            raise BusinessValidationError(
                f"No se puede anular la venta en efectivo #{id_factura}: saldo insuficiente en caja "
                f"(disponible: ${saldo_ant:.2f}, requerido: ${monto_r:.2f})"
            )
        nuevo_saldo = round(saldo_ant - monto_r, 2)
        db.add(
            MovimientoCaja(
                fecha=datetime.now(),
                tipo="RETIRO",
                monto=monto_r,
                motivo=f"Anulación venta mostrador en efectivo Factura #{id_factura}",
                referencia=ref,
                id_usuario=actor_id,
                saldo_anterior=saldo_ant,
                saldo_resultante=nuevo_saldo,
            )
        )
        abierta.total_retiros = round(float(abierta.total_retiros or 0.0) + monto_r, 2)
        abierta.saldo_esperado = nuevo_saldo

    @staticmethod
    def registrar_egreso_efectivo_si_abierta(
        db: Session,
        *,
        id_pago: int,
        monto: float,
        concepto: str,
        actor_id: int,
    ) -> bool:
        """Si hay caja abierta, descuenta el egreso en efectivo de caja en la misma transacción."""
        CajaService.bloquear_operacion(db)
        abierta = CajaService.sesion_abierta(db)
        if not abierta:
            return False
        monto_r = round(float(monto), 2)
        saldo_ant = CajaService.saldo_actual(db)
        if monto_r > saldo_ant:
            raise BusinessValidationError(
                f"Saldo insuficiente en caja para pagar egreso en efectivo #{id_pago} "
                f"(disponible: ${saldo_ant:.2f}, requerido: ${monto_r:.2f})"
            )
        nuevo_saldo = round(saldo_ant - monto_r, 2)
        db.add(
            MovimientoCaja(
                fecha=datetime.now(),
                tipo="RETIRO",
                monto=monto_r,
                motivo=f"Egreso en efectivo #{id_pago}: {concepto[:180]}",
                referencia=f"EGRESO-{id_pago}",
                id_usuario=actor_id,
                saldo_anterior=saldo_ant,
                saldo_resultante=nuevo_saldo,
            )
        )
        abierta.total_retiros = round(float(abierta.total_retiros or 0.0) + monto_r, 2)
        abierta.saldo_esperado = nuevo_saldo
        return True

    @staticmethod
    def revertir_egreso_efectivo_si_corresponde(
        db: Session,
        *,
        id_pago: int,
        monto: float,
        concepto: str,
        actor_id: int,
    ) -> bool:
        """Si el egreso tuvo retiro en caja (EGRESO-{id_pago}) y su sesión sigue abierta, registra INGRESO compensatorio."""
        CajaService.bloquear_operacion(db)
        ref = f"EGRESO-{id_pago}"
        tuvo_retiro = (
            db.query(MovimientoCaja)
            .filter(MovimientoCaja.referencia == ref, MovimientoCaja.tipo == "RETIRO")
            .first()
        )
        ya_revertido = (
            db.query(MovimientoCaja)
            .filter(MovimientoCaja.referencia == ref, MovimientoCaja.tipo == "INGRESO")
            .first()
        )
        if not tuvo_retiro or ya_revertido:
            return False
        abierta = CajaService.sesion_abierta(db)
        cierre_posterior = (
            db.query(MovimientoCaja)
            .filter(
                MovimientoCaja.tipo == "CIERRE",
                MovimientoCaja.id_movimiento > tuvo_retiro.id_movimiento,
            )
            .first()
        )
        if not abierta or cierre_posterior is not None:
            raise BusinessValidationError(
                "No se puede anular un egreso descontado de una sesión de caja ya cerrada, "
                "ya que alteraría el arqueo cerrado."
            )
        monto_r = round(float(monto), 2)
        if monto_r <= 0:
            return False
        saldo_ant = CajaService.saldo_actual(db)
        nuevo_saldo = round(saldo_ant + monto_r, 2)
        db.add(
            MovimientoCaja(
                fecha=datetime.now(),
                tipo="INGRESO",
                monto=monto_r,
                motivo=f"Reversión por anulación de egreso #{id_pago}: {concepto[:170]}",
                referencia=ref,
                id_usuario=actor_id,
                saldo_anterior=saldo_ant,
                saldo_resultante=nuevo_saldo,
            )
        )
        abierta.total_ingresos = round(float(abierta.total_ingresos or 0.0) + monto_r, 2)
        abierta.saldo_esperado = nuevo_saldo
        return True
