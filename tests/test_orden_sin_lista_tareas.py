"""Regresiones de cierre con datos históricos de la lista de tareas retirada."""
import pytest
from sqlalchemy.orm import Session

from tests.test_permisos import api  # noqa: F401
from app.core.exceptions import BusinessValidationError
from app.modules.inventario.models import Producto
from app.modules.taller.aceite_orden import cambio_aceite_solicitado
from app.modules.taller.flujo import validar_etapa
from app.modules.taller.models import (
    BitacoraReparacion, DanoAdicional, ItemPresupuesto, Presupuesto,
    RecepcionVehiculo, Registro, TrabajoSolicitado,
)
from app.modules.taller.schemas import ControlCalidadCreate
from app.modules.taller.service import RegistroService, ReparacionService


def preparar(db, integrada, estado_tarea='PENDIENTE'):
    reg = db.get(Registro, 1)
    reg.flujo_integrado = integrada
    reg.estado = 1
    presupuesto = db.get(Presupuesto, 1)
    presupuesto.estado = 'APROBADO_TOTAL'
    db.add(RecepcionVehiculo(
        id_registro=1, id_vehiculo=1, kilometraje=15000,
        foto_frente='frente', foto_posterior='posterior',
        foto_lateral_izq='izquierda', foto_lateral_der='derecha', firma_cliente='firma',
    ))
    db.add(BitacoraReparacion(
        id_registro=1, id_mecanico=2, descripcion_trabajo='Revisión realizada', horas_trabajadas=1,
    ))
    db.add(TrabajoSolicitado(id_registro=1, titulo='Tarea histórica', estado=estado_tarea))
    db.commit()
    return reg


@pytest.mark.parametrize('integrada', [False, True])
@pytest.mark.parametrize('estado_tarea', ['PENDIENTE', 'EN_PROCESO'])
def test_tareas_historicas_no_bloquean_calidad_ni_se_borran(api, integrada, estado_tarea):
    _, _, engine = api
    with Session(engine) as db:
        preparar(db, integrada, estado_tarea)
        resultado = ReparacionService.registrar_control_calidad(db, ControlCalidadCreate(
            id_registro=1, id_revisor=1, paso_inspeccion=True,
        ))
        assert resultado['estado_orden'] == 2
        assert db.get(Registro, 1).fecha_completado is not None
        assert db.query(TrabajoSolicitado).filter_by(id_registro=1, estado=estado_tarea).count() == 1
        assert db.get(Producto, 1).stock == 10
        if not integrada:
            RegistroService.cambiar_estado(db, 1, 2)
            assert db.get(Registro, 1).estado == 2


@pytest.mark.parametrize('faltante', ['avances', 'danos', 'repuestos'])
def test_calidad_conserva_validaciones_del_trabajo_y_el_inventario(api, faltante):
    _, _, engine = api
    with Session(engine) as db:
        reg = preparar(db, True)
        if faltante == 'avances':
            db.query(BitacoraReparacion).filter_by(id_registro=1).delete()
        elif faltante == 'danos':
            db.add(DanoAdicional(id_registro=1, id_mecanico=2, descripcion='Daño sin respuesta', estado='PENDIENTE'))
        else:
            db.add(ItemPresupuesto(
                id_presupuesto=1, id_producto=1, tipo_item='REPUESTO', descripcion='Filtro',
                cantidad=1, precio_unitario=10, subtotal=10, estado_aprobacion='APROBADO',
            ))
        db.commit()
        with pytest.raises(BusinessValidationError):
            validar_etapa(db, reg, 'calidad')
        assert db.get(Registro, 1).estado == 1
        assert db.get(Producto, 1).stock == 10


def test_cambio_aceite_depende_del_servicio_y_no_de_tareas_retiradas(api):
    _, _, engine = api
    with Session(engine) as db:
        reg = preparar(db, False, 'CANCELADO')
        reg.descripcion = 'Cambio de aceite'
        db.commit()
        assert cambio_aceite_solicitado(db, reg) is True
        reg.descripcion = 'Revisar frenos'
        reg.tipo = None
        tarea = db.query(TrabajoSolicitado).filter_by(id_registro=1).one()
        tarea.titulo = 'Cambio de aceite'
        tarea.estado = 'PENDIENTE'
        db.commit()
        assert cambio_aceite_solicitado(db, reg) is False
