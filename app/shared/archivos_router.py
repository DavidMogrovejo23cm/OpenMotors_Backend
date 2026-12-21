"""Router protegido para acceso privado a evidencias, firmas y comprobantes (P0-06)."""
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.core.access_scope import scoped_query
from app.core.authorization import current_user
from app.core.database import get_db
from app.core.security import decode_access_token
from app.shared.storage_service import storage_service

archivos_router = APIRouter(tags=["Archivos Privados"])


def _verificar_acceso_recurso(db: Session, ruta_relativa: str) -> None:
    """Si el usuario no es ADMIN y el archivo está ligado a una evidencia privada de taller, verifica alcance."""
    actor = db.info.get("actor")
    if not actor or "ADMIN" in actor.roles:
        return

    carpeta = ruta_relativa.split("/", 1)[0].lower()
    if carpeta in ("productos", "perfiles", "usuarios"):
        return

    if carpeta == "herramientas":
        if "MECANICO" in actor.roles:
            return
        raise HTTPException(status_code=403, detail="No tiene permisos para acceder a imágenes de herramientas")

    # Evidencias privadas de taller / comprobantes / facturas de proveedor
    if carpeta in ("facturas_proveedores", "compras_proveedores"):
        if "MECANICO" in actor.roles and "inventario_entradas" in actor.permisos:
            return
        raise HTTPException(status_code=403, detail="No tiene permisos para ver comprobantes de proveedor")

    candidatos = (f"/api/archivos/{ruta_relativa}", f"/static/uploads/{ruta_relativa}")

    if carpeta == "recepciones":
        from app.modules.taller.models import RecepcionVehiculo
        rec = (
            db.query(RecepcionVehiculo)
            .filter(
                (RecepcionVehiculo.foto_frente.in_(candidatos))
                | (RecepcionVehiculo.foto_posterior.in_(candidatos))
                | (RecepcionVehiculo.foto_lateral_izq.in_(candidatos))
                | (RecepcionVehiculo.foto_lateral_der.in_(candidatos))
                | (RecepcionVehiculo.firma_cliente.in_(candidatos))
            )
            .first()
        )
        if rec:
            visible = scoped_query(db, RecepcionVehiculo).filter(RecepcionVehiculo.id_recepcion == rec.id_recepcion).first()
            if not visible:
                raise HTTPException(status_code=403, detail="No tiene permisos para acceder a esta evidencia de recepción")
        elif "MECANICO" not in actor.roles:
            raise HTTPException(status_code=403, detail="Evidencia de recepción restringida")
        return

    if carpeta == "diagnosticos":
        from app.modules.taller.models import DiagnosticoVehiculo, DetalleDiagnostico
        diag = (
            db.query(DiagnosticoVehiculo)
            .filter(DiagnosticoVehiculo.fotos_problemas.contains(ruta_relativa))
            .first()
        )
        if diag:
            visible = scoped_query(db, DiagnosticoVehiculo).filter(DiagnosticoVehiculo.id_diagnostico == diag.id_diagnostico).first()
            if not visible:
                raise HTTPException(status_code=403, detail="No tiene permisos para acceder a esta evidencia de diagnóstico")
            return
        det = (
            db.query(DetalleDiagnostico)
            .filter(DetalleDiagnostico.foto_evidencia.in_(candidatos))
            .first()
        )
        if det:
            visible = scoped_query(db, DetalleDiagnostico).filter(DetalleDiagnostico.id_detalle == det.id_detalle).first()
            if not visible:
                raise HTTPException(status_code=403, detail="No tiene permisos para acceder a esta evidencia de diagnóstico")
            return
        if "MECANICO" not in actor.roles:
            raise HTTPException(status_code=403, detail="Evidencia de diagnóstico restringida")
        return

    if carpeta == "reparaciones":
        from app.modules.taller.models import BitacoraReparacion, DanoAdicional
        bit = db.query(BitacoraReparacion).filter(BitacoraReparacion.fotos_evidencia.contains(ruta_relativa)).first()
        if bit:
            visible = scoped_query(db, BitacoraReparacion).filter(BitacoraReparacion.id_bitacora == bit.id_bitacora).first()
            if not visible:
                raise HTTPException(status_code=403, detail="No tiene permisos para acceder a esta evidencia de reparación")
            return
        dano = db.query(DanoAdicional).filter(DanoAdicional.fotos_evidencia.contains(ruta_relativa)).first()
        if dano:
            visible = scoped_query(db, DanoAdicional).filter(DanoAdicional.id_dano == dano.id_dano).first()
            if not visible:
                raise HTTPException(status_code=403, detail="No tiene permisos para acceder a esta evidencia de daño adicional")
            return
        if "MECANICO" not in actor.roles:
            raise HTTPException(status_code=403, detail="Evidencia de reparación restringida")
        return

    if carpeta == "vehiculos":
        from app.modules.vehiculos.models import Vehiculo
        veh = db.query(Vehiculo).filter(Vehiculo.ruta_imagen_vehiculo.in_(candidatos)).first()
        if veh:
            visible = scoped_query(db, Vehiculo).filter(Vehiculo.id_vehiculo == veh.id_vehiculo).first()
            if not visible:
                raise HTTPException(status_code=403, detail="No tiene permisos para acceder a la imagen de este vehículo")
            return
        if "MECANICO" not in actor.roles:
            raise HTTPException(status_code=403, detail="Imagen de vehículo restringida")
        return

    # Principio de denegación por defecto para carpetas no públicas cuando el actor es CLIENTE
    if "MECANICO" not in actor.roles:
        raise HTTPException(status_code=403, detail="No tiene permisos para acceder a este archivo privado")


def _servir_privado(
    ruta: str,
    request: Request,
    db: Session,
    exp: Optional[int],
    sig: Optional[str],
    token: Optional[str],
    download: bool = False,
):
    limpia = storage_service.normalizar_ruta_relativa(ruta)
    if not limpia:
        raise HTTPException(status_code=404, detail="Archivo no encontrado")

    firma_valida = storage_service.verificar_firma(limpia, exp, sig)
    if not firma_valida:
        # Permitir JWT vía header Authorization (ya validado por middleware) o query param ?token= para <img>
        if not getattr(request.state, "user", None):
            if token:
                payload = decode_access_token(token.strip())
                if payload:
                    request.state.user = payload
        if not getattr(request.state, "user", None):
            raise HTTPException(status_code=401, detail="No autorizado para acceder al archivo")
        current_user(request, db)
        _verificar_acceso_recurso(db, limpia)

    archivo_local = storage_service.resolver_archivo_local(limpia)
    if archivo_local:
        headers = {
            "Cache-Control": "private, max-age=300",
            "X-Content-Type-Options": "nosniff",
        }
        if download:
            nombre_seguro = archivo_local.name.replace('"', "")
            headers["Content-Disposition"] = f'attachment; filename="{nombre_seguro}"'
        return FileResponse(
            path=str(archivo_local),
            media_type=storage_service.media_type(limpia),
            headers=headers,
        )

    url_supabase = storage_service.obtener_url_firmada_supabase(limpia)
    if url_supabase:
        return RedirectResponse(url=url_supabase, status_code=307)

    raise HTTPException(status_code=404, detail="Archivo no encontrado")


@archivos_router.get("/api/archivos/firmar")
def firmar_archivo_privado(
    ruta: str = Query(..., min_length=1),
    request: Request = None,
    db: Session = Depends(get_db),
):
    """Emite una URL firmada de corta duración para renderizar evidencias privadas en <img>/<a> sin exponer JWT."""
    current_user(request, db)
    limpia = storage_service.normalizar_ruta_relativa(ruta)
    if not limpia:
        raise HTTPException(status_code=404, detail="Archivo no encontrado")
    _verificar_acceso_recurso(db, limpia)
    url_firmada = storage_service.firmar_ruta(limpia)
    return {
        "url": url_firmada,
        "url_descarga": f"{url_firmada}&download=1",
        "ruta": limpia,
    }


@archivos_router.get("/api/archivos/{ruta:path}")
def servir_archivo_privado(
    ruta: str,
    request: Request,
    exp: Optional[int] = Query(default=None),
    sig: Optional[str] = Query(default=None),
    token: Optional[str] = Query(default=None),
    download: bool = Query(default=False),
    db: Session = Depends(get_db),
):
    return _servir_privado(ruta, request, db, exp, sig, token, download=download)


@archivos_router.get("/static/uploads/{ruta:path}", include_in_schema=False)
def servir_upload_legacy_privado(
    ruta: str,
    request: Request,
    exp: Optional[int] = Query(default=None),
    sig: Optional[str] = Query(default=None),
    token: Optional[str] = Query(default=None),
    download: bool = Query(default=False),
    db: Session = Depends(get_db),
):
    """Mantiene compatibilidad con URLs históricas /static/uploads/* exigiendo la misma autenticación."""
    return _servir_privado(ruta, request, db, exp, sig, token, download=download)
