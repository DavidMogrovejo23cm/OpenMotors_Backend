"""Cargos olvidados: saldo, comprobante, idempotencia y validaciones de cierre."""
import inspect
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.orm import Session

from tests.test_permisos import api  # noqa: F401
from tests.test_orden_sin_lista_tareas import preparar
from app.core.authorization import CurrentUser
from app.core.exceptions import BusinessValidationError, ConflictError
from app.modules.facturacion.models import NotaDeVenta, ItemNotaDeVenta, DetalleFactura
from app.modules.facturacion.service import NotaDeVentaService
from app.modules.inventario.models import Producto
from app.modules.taller.models import CargoCobroOrden
from app.modules.taller.cargos_cobro import agregar_cargo
from app.modules.taller.models import Registro, Presupuesto, ItemPresupuesto, ControlCalidad
from app.modules.taller.pagos import registrar_abono
from app.modules.taller.router import agregar_cargo_cobro
from app.modules.taller.schemas import CargoCobroCreate
from app.modules.taller.service import RegistroService


def preparar_cobro(db, *, legado=False, pagado=0):
    reg = preparar(db, not legado)
    db.info['actor'] = CurrentUser(1, frozenset({'ADMIN'}))
    reg.estado = 2
    p = db.get(Presupuesto, 1)
    if legado:
        db.delete(p)
        for nota in db.query(NotaDeVenta).filter_by(id_registro=1).all():
            db.delete(nota)
    else:
        p.total_presupuestado = p.total_aprobado = p.subtotal_mano_obra = 50
        p.items.append(ItemPresupuesto(tipo_item='MANO_OBRA', descripcion='Servicio base', cantidad=1,
                                       precio_unitario=50, subtotal=50, estado_aprobacion='APROBADO'))
        db.add(ControlCalidad(id_registro=1, paso_inspeccion=True, id_revisor=1))
    db.add(DetalleFactura(id_factura=1, descripcion='Servicio base', cantidad=1, precio_unitario=50, subtotal=50))
    reg.costo_total = 50
    if pagado:
        registrar_abono(db, reg, pagado, 'TRANSFERENCIA', 1, id_operacion='abono-inicial')
    db.commit()
    return reg


def cargo(monto='10.00', clave='cargo-primero'):
    return CargoCobroCreate(descripcion='Servicio olvidado', monto=Decimal(monto), id_operacion=clave)


def preparar_otra_vez(db):
    return NotaDeVentaService.preparar_cobro(db, SimpleNamespace(id_registro=1, descuento=None, observaciones=None))


@pytest.mark.parametrize('con_factura', [False, True])
@pytest.mark.parametrize('legado', [False, True])
@pytest.mark.parametrize('pagado', [0, 20, 50])
def test_cargo_actualiza_total_y_saldo_sin_perder_abonos(api, legado, pagado, con_factura):
    _, _, engine = api
    with Session(engine) as db:
        reg = preparar_cobro(db, legado=legado, pagado=pagado)
        if not con_factura:
            reg.id_factura = None
            db.commit()
        if pagado == 50:
            assert preparar_otra_vez(db)['estado_pago'] == 'PAGADO'
        result = agregar_cargo(db, 1, cargo(), 1)
        assert result['total'] == reg.costo_total == 60
        assert reg.monto_pagado == pagado
        assert result['saldo_pendiente'] == 60 - pagado
        assert reg.estado_pago == ('PARCIAL' if pagado else 'PENDIENTE')
        assert reg.estado == 2
        assert db.get(Producto, 1).stock == 10
        nota = db.query(NotaDeVenta).filter_by(id_registro=1).first()
        assert sum(i.subtotal for i in nota.items) == 60
        assert any(i.tipo_item == 'CARGO_ADICIONAL' and i.descripcion == 'Servicio olvidado' for i in nota.items)
        # Recalcular el comprobante no pierde ni multiplica los cargos.
        for _ in range(3):
            assert preparar_otra_vez(db)['total'] == 60
        assert reg.monto_pagado == pagado
        single = RegistroService.construir_listado_dto(db, reg)
        batch = RegistroService.construir_listados_batch(db, [reg])[0]
        for dto in (single, batch):
            assert dto['costo_total'] == 60
            assert dto['saldo_pendiente'] == 60 - pagado
            assert sum(d['subtotal'] for d in dto['detalles']) == 60
            assert sum(c['monto'] for c in dto['cargos_cobro']) == 10


def test_reintentos_y_cargos_sucesivos_no_duplican_importes(api):
    _, _, engine = api
    with Session(engine) as db:
        preparar_cobro(db, pagado=20)
        uno = agregar_cargo(db, 1, cargo(), 1)
        assert agregar_cargo(db, 1, cargo(), 1) == uno
        with pytest.raises(ConflictError):
            agregar_cargo(db, 1, cargo('12'), 1)
        agregar_cargo(db, 1, cargo('2.50', 'cargo-segundo'), 1)
        nota = preparar_otra_vez(db)
        assert nota['total'] == 62.5
        assert len([i for i in nota['items'] if i['tipo_item'] == 'CARGO_ADICIONAL']) == 2
        assert db.query(CargoCobroOrden).count() == 2
        assert db.get(Registro, 1).monto_pagado == 20


@pytest.mark.parametrize('estado', [0, 1, 3])
def test_no_agrega_cargos_a_orden_sin_calidad_o_entregada(api, estado):
    _, _, engine = api
    with Session(engine) as db:
        reg = preparar_cobro(db)
        reg.estado = estado
        db.commit()
        with pytest.raises(BusinessValidationError):
            agregar_cargo(db, 1, cargo(), 1)
        assert db.get(Registro, 1).costo_total == 50
        assert db.query(CargoCobroOrden).count() == 0


def test_descuento_historico_no_se_reaplica_a_cargos(api):
    _, _, engine = api
    with Session(engine) as db:
        reg = preparar_cobro(db)
        p = db.get(Presupuesto, 1)
        p.descuento = 10
        db.query(NotaDeVenta).filter_by(id_registro=1).one().descuento = 10
        p.total_presupuestado = p.total_aprobado = reg.costo_total = 40
        db.commit()
        result = agregar_cargo(db, 1, cargo(), 1)
        assert result['total'] == 50
        for _ in range(3):
            assert preparar_otra_vez(db)['total'] == 50
        assert db.get(Presupuesto, 1).descuento == 10


def test_cargo_en_presupuesto_rechazado_conserva_diagnostico_historico(api):
    _, _, engine = api
    with Session(engine) as db:
        reg = preparar_cobro(db)
        p = db.get(Presupuesto, 1)
        p.estado = 'RECHAZADO'
        p.costo_diagnostico = p.total_aprobado = reg.costo_total = 7
        db.commit()
        assert agregar_cargo(db, 1, cargo(), 1)['total'] == 17
        assert preparar_otra_vez(db)['total'] == 17
        assert p.costo_diagnostico == 7


def test_error_revierte_cargo_y_preparacion_del_comprobante(api, monkeypatch):
    from app.modules.taller import cargos_cobro
    _, _, engine = api
    with Session(engine) as db:
        preparar_cobro(db, legado=True)
        def fallar(*args, **kwargs):
            raise RuntimeError('Fallo controlado')
        monkeypatch.setattr(cargos_cobro, 'registrar_auditoria', fallar)
        with pytest.raises(RuntimeError):
            agregar_cargo(db, 1, cargo(), 1)
        db.rollback()
        assert db.get(Registro, 1).costo_total == 50
        assert db.query(NotaDeVenta).filter_by(id_registro=1).count() == 0
        assert db.query(CargoCobroOrden).count() == 0
        assert db.get(Producto, 1).stock == 10


@pytest.mark.parametrize('monto', [0, -1, 'NaN', 'Infinity', '0.001', True, '10000000000.00'])
def test_monto_invalido_no_pasa_la_validacion(monto):
    with pytest.raises(ValidationError):
        CargoCobroCreate(descripcion='Servicio extra', monto=monto, id_operacion='operacion-valida')


@pytest.mark.parametrize('rol', ['ADMIN', 'MECANICO', 'CLIENTE'])
def test_solo_administrador_puede_agregar_cargos(rol):
    guard = inspect.signature(agregar_cargo_cobro).parameters['actor'].default.dependency
    actor = CurrentUser(1, frozenset({rol}))
    if rol == 'ADMIN':
        assert guard(actor) == actor
    else:
        with pytest.raises(HTTPException) as exc:
            guard(actor)
        assert exc.value.status_code == 403


def test_cargo_persiste_tras_editar_presupuesto_y_recrear_nota(api):
    from app.modules.taller.schemas import PresupuestoUpdate
    from app.modules.taller.service import PresupuestoService, ReparacionService
    from app.modules.taller.schemas import ControlCalidadCreate
    _, _, engine = api
    with Session(engine) as db:
        preparar_cobro(db)
        agregar_cargo(db, 1, cargo(), 1)
        PresupuestoService.actualizar(db, 1, PresupuestoUpdate.model_validate({
            'aprobar_inmediatamente': True,
            'items': [{'tipo_item': 'MANO_OBRA', 'descripcion': 'Servicio actualizado', 'cantidad': 1, 'precio_unitario': 70}],
        }))
        assert db.get(Registro, 1).costo_total == 80
        assert db.query(CargoCobroOrden).filter_by(id_registro=1).count() == 1
        assert db.query(NotaDeVenta).filter_by(id_registro=1).count() == 0
        ReparacionService.registrar_control_calidad(db, ControlCalidadCreate(id_registro=1, paso_inspeccion=True, id_revisor=1))
        nota = preparar_otra_vez(db)
        assert nota['total'] == 80
        assert sum(d['subtotal'] for d in RegistroService.construir_listado_dto(db, db.get(Registro, 1))['detalles']) == 80
        assert len([i for i in nota['items'] if i['tipo_item'] == 'CARGO_ADICIONAL']) == 1


def test_cargo_se_cobra_y_concilia_finanzas_y_abonos(api):
    from app.modules.facturacion.schemas import ConfirmarPagoRequest
    from app.modules.finanzas.service import FinanzasService
    _, _, engine = api
    with Session(engine) as db:
        preparar_cobro(db, pagado=20)
        agregar_cargo(db, 1, cargo(), 1)
        nota = db.query(NotaDeVenta).filter_by(id_registro=1).one()
        NotaDeVentaService.confirmar_pago(db, nota.id_nota_venta, ConfirmarPagoRequest(
            metodo_pago='TRANSFERENCIA', monto_recibido=40, id_usuario_cajero=1, id_operacion='pago-con-cargo',
        ))
        reg = db.get(Registro, 1)
        assert reg.monto_pagado == reg.costo_total == 60
        assert reg.estado_pago == nota.estado_pago == 'PAGADO'
        assert preparar_otra_vez(db)['total'] == 60
        assert sum(p['monto'] for p in RegistroService.construir_listado_dto(db, reg)['pagos']) == 60
        assert FinanzasService.resumen_financiero_periodo(db)['ingresos_servicios'] == 60
        assert db.get(Producto, 1).stock == 10
