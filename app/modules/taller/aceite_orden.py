"""Detección del servicio seleccionado, sin confundir otros lubricantes con aceite de motor."""
import re
import unicodedata
from app.core.access_scope import scoped_query
from app.modules.taller.models import TrabajoSolicitado, Presupuesto


def es_cambio_aceite_motor(texto):
    texto = ''.join(c for c in unicodedata.normalize('NFD', texto or '') if not unicodedata.combining(c)).lower()
    # Excluir servicios de otros sistemas, incluso si incluyen la palabra cambio.
    if re.search(r'\baceite\s+(?:(?:de|para)\s+(?:la\s+)?)?(transmision|caja|direccion|frenos|diferencial)\b', texto):
        return False
    return bool(re.search(r'\bcambio\s+(?:de\s+)?aceite\b', texto))


def cambio_aceite_solicitado(db, reg):
    trabajos = scoped_query(db, TrabajoSolicitado).filter_by(id_registro=reg.id_registro).all()
    aceite = [t for t in trabajos if es_cambio_aceite_motor(t.titulo)]
    if aceite:
        # Una tarea cancelada explícitamente no se recupera desde la descripción original.
        return any(t.estado != 'CANCELADO' for t in aceite)
    if es_cambio_aceite_motor(reg.tipo.nombre if reg.tipo else '') or es_cambio_aceite_motor(reg.descripcion):
        return True
    p = scoped_query(db, Presupuesto).filter_by(id_registro=reg.id_registro).order_by(Presupuesto.id_presupuesto.desc()).first()
    return bool(p and p.estado in ('APROBADO_TOTAL', 'APROBADO_PARCIAL') and any(
        it.estado_aprobacion == 'APROBADO' and es_cambio_aceite_motor(it.descripcion) for it in p.items))
