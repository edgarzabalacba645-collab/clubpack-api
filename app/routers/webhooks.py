"""
Endpoints llamados por servicios externos, SIN JWT de usuario (no hay
sesión de la app corriendo). Se protegen con un secreto compartido en
un header propio — nunca con la service_role key de Supabase.
"""

import logging
import shutil
import tempfile
import threading
import time
from pathlib import Path

from fastapi import APIRouter, Header, HTTPException, Request

from .. import audio, deps, push, storage, telegram
from ..config import settings

router = APIRouter(prefix="/webhooks", tags=["webhooks"])
logger = logging.getLogger("clubpack.webhooks")


@router.post("/nuevo-registro")
async def nuevo_registro(
    request: Request,
    x_webhook_secret: str | None = Header(default=None),
):
    """
    Lo llama un Database Webhook de Supabase (Database > Webhooks, en
    el dashboard) configurado sobre INSERT sobre public.perfiles — es
    decir, se dispara cada vez que alguien se registra (el trigger
    handle_new_user crea esa fila al instante). Manda un aviso a
    Telegram para que el admin lo pueda gestionar apenas entra.

    No usa Authorization: Bearer porque quien llama no es un usuario
    logueado de la app — por eso el secreto va en un header propio,
    que se configura al crear el webhook en Supabase.
    """
    if not settings.REGISTRO_WEBHOOK_SECRET or x_webhook_secret != settings.REGISTRO_WEBHOOK_SECRET:
        raise HTTPException(status_code=401, detail="Secreto inválido")

    try:
        body = await request.json()
    except Exception:
        body = {}

    fila = body.get("record") or {}
    email = fila.get("email") or "(sin email)"
    nombre_dj = fila.get("nombre_dj")

    quien = f"{nombre_dj} ({email})" if nombre_dj and nombre_dj != email else email
    texto = (
        f"🆕 <b>Nuevo registro en PLAYLIST</b>\n{quien}\n\n"
        "Entrá al panel de Admin para activarle la suscripción."
    )
    telegram.enviar_mensaje(texto)

    return {"ok": True}


def _secreto_mencion_valido(secreto: str) -> bool:
    try:
        resp = deps.cliente_para_webhook().rpc(
            "verificar_secreto_mencion", {"p_secret": secreto}
        ).execute()
    except Exception:
        logger.exception("No se pudo validar el secreto de menciones contra Supabase")
        return False
    return resp.data is True


@router.post("/mencion-chat")
async def mencion_chat(
    request: Request,
    x_webhook_secret: str | None = Header(default=None),
):
    """
    Lo llama el trigger notificar_mencion_chat() de Postgres (ver
    sql/021_notificaciones_push.sql), apenas se inserta un mensaje de
    chat con el array `menciones` no vacío — con el texto del mensaje
    y el nombre del autor ya resueltos ahí mismo, para no tener que
    leer nada más por acá.

    Igual que /webhooks/nuevo-registro: quien llama no es un usuario
    logueado de la app (es Postgres), así que no hay Authorization:
    Bearer — el secreto va en un header propio.
    """
    # El secreto ya no vive en Render: lo valida la propia base contra el
    # que guarda en Vault (ver sql/024_seguridad_chat_y_secreto.sql). Así
    # rotarlo es solo correr SQL, y el valor nunca sale de Supabase.
    if not x_webhook_secret or not _secreto_mencion_valido(x_webhook_secret):
        raise HTTPException(status_code=401, detail="Secreto inválido")

    try:
        body = await request.json()
    except Exception:
        body = {}

    menciones = body.get("menciones") or []
    if not menciones:
        return {"ok": True, "enviados": 0}

    autor_nombre = body.get("autor_nombre") or "Alguien"
    texto = (body.get("texto") or "").strip()
    preview = texto if len(texto) <= 120 else texto[:117] + "…"

    if not settings.BACKEND_INTERNAL_SECRET:
        logger.error("Falta BACKEND_INTERNAL_SECRET — no se pueden buscar las suscripciones push.")
        return {"ok": False, "enviados": 0}

    cliente = deps.cliente_para_webhook()
    try:
        resp = cliente.rpc(
            "obtener_suscripciones_push_de",
            {"p_secret": settings.BACKEND_INTERNAL_SECRET, "p_usuario_ids": menciones},
        ).execute()
    except Exception:
        logger.exception("No se pudieron buscar las suscripciones push de %s", menciones)
        return {"ok": False, "enviados": 0}

    enviados = 0
    for fila in resp.data or []:
        if push.enviar(
            fila,
            titulo=f"{autor_nombre} te mencionó en el chat",
            cuerpo=preview or "🎵 Audio compartido",
        ):
            enviados += 1

    return {"ok": True, "enviados": enviados}


# --- Nivelado automático (sql/026_nivelado_automatico.sql) ---------------
#
# Un solo hilo a la vez nivela de a un tema, igual que Admin > Nivelado
# pero sin nadie mirando. La ventana (hasta cuándo puede correr) y la
# lista de pendientes las decide la base: este proceso solo pregunta
# "¿cuál sigue?" y avisa cómo le fue.

_nivelado_auto_lock = threading.Lock()


def _nivelar_un_archivo(storage_path: str) -> tuple[bool, str | None]:
    """Mismo trabajo que /tracks/{id}/nivelar-volumen, sin tocar la base."""
    tmp_dir = Path(tempfile.mkdtemp(prefix="clubpack_auto_"))
    try:
        ruta_original = tmp_dir / "original.mp3"
        ruta_nivelada = tmp_dir / "nivelado.mp3"
        try:
            storage.descargar_a_archivo(storage_path, ruta_original)
        except Exception as e:
            return False, f"No se pudo bajar el audio de R2: {e}"
        try:
            ruta_final, aviso, nivelado = audio.transcodificar_a_mp3_320(ruta_original, ruta_nivelada, info={})
        except RuntimeError as e:
            return False, f"No se pudo nivelar el volumen: {e}"
        if not nivelado:
            return False, aviso or "No se pudo medir el volumen (¿silencioso o corrupto?)"
        try:
            storage.subir_archivo_desde_ruta_reemplazando(ruta_final, storage_path)
        except Exception as e:
            return False, f"No se pudo volver a subir el audio nivelado a R2: {e}"
        return True, None
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        audio.liberar_memoria_al_sistema()


def _bucle_nivelado_auto(secreto: str) -> None:
    try:
        cliente = deps.cliente_para_webhook()
        while True:
            resp = cliente.rpc(
                "nivelado_auto_siguiente", {"p_secret": secreto, "p_objetivo": audio.LOUDNORM_I}
            ).execute()
            filas = resp.data or []
            if not filas:
                logger.info("Nivelado automático: no quedan pendientes o terminó la ventana")
                return
            track = filas[0]
            try:
                ok, motivo = _nivelar_un_archivo(track["storage_path"])
            except Exception as e:  # nunca cortar el bucle por un tema
                logger.exception("Nivelado automático: error inesperado")
                ok, motivo = False, f"Error inesperado: {e}"
            cliente.rpc(
                "nivelado_auto_resultado",
                {
                    "p_secret": secreto,
                    "p_track_id": track["id"],
                    "p_ok": ok,
                    "p_objetivo": audio.LOUDNORM_I,
                    "p_motivo": motivo,
                },
            ).execute()
            logger.info("Nivelado automático: %s %s", track["id"], "ok" if ok else motivo)
            time.sleep(2)  # que ffmpeg suelte todo antes del próximo
    except Exception:
        logger.exception("Nivelado automático: se cortó el bucle")
    finally:
        _nivelado_auto_lock.release()


@router.post("/nivelar-siguiente")
def nivelar_siguiente(x_webhook_secret: str | None = Header(default=None)):
    """
    Lo llama cada minuto el job de pg_cron 'nivelado_automatico' (ver
    sql/026_nivelado_automatico.sql). Si no hay un nivelado automático
    corriendo, arranca uno en segundo plano y responde al instante.
    """
    if not x_webhook_secret:
        raise HTTPException(status_code=401, detail="Secreto inválido")
    if _drive_lock.locked():
        return {"estado": "esperando_drive"}
    if not _nivelado_auto_lock.acquire(blocking=False):
        return {"estado": "ya_corriendo"}
    try:
        # Valida el secreto (la función lo rechaza si no coincide) antes de
        # arrancar el hilo.
        deps.cliente_para_webhook().rpc(
            "nivelado_auto_siguiente", {"p_secret": x_webhook_secret, "p_objetivo": audio.LOUDNORM_I}
        ).execute()
    except Exception:
        _nivelado_auto_lock.release()
        raise HTTPException(status_code=401, detail="Secreto inválido")
    threading.Thread(target=_bucle_nivelado_auto, args=(x_webhook_secret,), daemon=True).start()
    return {"estado": "arrancado"}


# --- Recalcular el BPM del catálogo (sql/030_recalculo_bpm.sql) ----------
#
# Mismo esquema que el nivelado automático y con el MISMO candado: nunca
# corre a la vez que el nivelado ni que una tanda de Drive. Solo baja el
# MP3 y lo mide (no lo vuelve a subir); el número lo guarda la base.


def _medir_bpm_de_r2(storage_path: str, genero: str | None = None) -> float | None:
    tmp_dir = Path(tempfile.mkdtemp(prefix="clubpack_bpm_"))
    try:
        ruta = tmp_dir / "tema.mp3"
        storage.descargar_a_archivo(storage_path, ruta)
        return audio.detectar_bpm(ruta, genero=genero)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _bucle_recalculo_bpm(secreto: str) -> None:
    from .. import aislado

    try:
        cliente = deps.cliente_para_webhook()
        while True:
            filas = cliente.rpc("bpm_recalculo_siguiente", {"p_secret": secreto}).execute().data or []
            if not filas:
                logger.info("Recalculo de BPM: no quedan pendientes o terminó la ventana")
                return
            track = filas[0]
            bpm, motivo = None, None
            try:
                bpm = aislado.correr(_medir_bpm_de_r2, track["storage_path"], track.get("genero"))
                if bpm is None:
                    motivo = "No se pudo medir el BPM"
            except Exception as e:  # nunca cortar el bucle por un tema
                logger.exception("Recalculo de BPM: error con %s", track["id"])
                motivo = f"Error: {e}"
            cliente.rpc(
                "bpm_recalculo_resultado",
                {"p_secret": secreto, "p_track_id": track["id"], "p_bpm": bpm, "p_motivo": motivo},
            ).execute()
            logger.info("Recalculo de BPM: %s -> %s", track["id"], bpm if bpm is not None else motivo)
            audio.liberar_memoria_al_sistema()
            time.sleep(1)
    except Exception:
        logger.exception("Recalculo de BPM: se cortó el bucle")
    finally:
        _nivelado_auto_lock.release()


@router.post("/recalcular-bpm-siguiente")
def recalcular_bpm_siguiente(x_webhook_secret: str | None = Header(default=None)):
    """Lo llama cada minuto el job de pg_cron 'recalculo_bpm' mientras dure su ventana."""
    if not x_webhook_secret:
        raise HTTPException(status_code=401, detail="Secreto inválido")
    if _drive_lock.locked():
        return {"estado": "esperando_drive"}
    if not _nivelado_auto_lock.acquire(blocking=False):
        return {"estado": "ya_corriendo"}
    try:
        deps.cliente_para_webhook().rpc("bpm_recalculo_siguiente", {"p_secret": x_webhook_secret}).execute()
    except Exception:
        _nivelado_auto_lock.release()
        raise HTTPException(status_code=401, detail="Secreto inválido")
    threading.Thread(target=_bucle_recalculo_bpm, args=(x_webhook_secret,), daemon=True).start()
    return {"estado": "arrancado"}


# --- Subida automática desde Google Drive (sql/027_subida_drive.sql) -------
#
# El job de pg_cron 'drive_subida' llama acá como mucho una vez por hora (o
# cuando Edgar toca "Revisar ahora" en Admin). Una sola revisión a la vez, y
# nunca mientras corre el nivelado automático: los dos usan ffmpeg y la
# memoria del plan gratis de Render no da para ambos juntos.

_drive_lock = threading.Lock()


def _bucle_drive(secreto: str) -> None:
    from .. import drive_subida

    try:
        drive_subida.Revision(secreto).correr()
    except Exception:
        logger.exception("Subida desde Drive: se cortó la revisión")
    finally:
        _drive_lock.release()


@router.post("/drive-revisar")
def drive_revisar(x_webhook_secret: str | None = Header(default=None)):
    if not x_webhook_secret:
        raise HTTPException(status_code=401, detail="Secreto inválido")
    if _nivelado_auto_lock.locked():
        return {"estado": "esperando_nivelado"}
    if not _drive_lock.acquire(blocking=False):
        return {"estado": "ya_corriendo"}
    try:
        ok = deps.cliente_para_webhook().rpc("drive_subida_verificar", {"p_secret": x_webhook_secret}).execute().data
    except Exception:
        ok = False
    if ok is not True:
        _drive_lock.release()
        raise HTTPException(status_code=401, detail="Secreto inválido")
    threading.Thread(target=_bucle_drive, args=(x_webhook_secret,), daemon=True).start()
    return {"estado": "arrancado"}
