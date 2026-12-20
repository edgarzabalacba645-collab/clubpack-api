"""
Zona de espera para archivos ya transcodificados/analizados que todavía
no se confirmaron para subir.

Refleja el flujo de 2 pasos que ya tenía la página "Subir Track" en
Streamlit (analizar → mostrar métricas y avisos de duplicado → confirmar),
adaptado a una API sin estado entre requests: /tracks/analyze deja el
MP3 ya convertido acá, /tracks/confirm lo retira y lo sube a su key
definitiva en el catálogo.

Historia de este archivo (importa para no volver a los mismos problemas):

1) Al principio esto vivía en un dict en memoria del proceso (los bytes
   del MP3 adentro). Con la carga masiva de discos completos, tener
   varios temas en espera al mismo tiempo — cada uno ya transcodificado
   a 320kbps, varios MB — podía sumar memoria rápido en el plan gratis de
   Render. Se cambió a guardar el archivo en el disco temporal del
   proceso, con solo la ruta en el dict.

2) Eso resolvía la memoria, pero no sobrevivía a un reinicio: si el
   proceso se caía o se reiniciaba entre /tracks/analyze y
   /tracks/confirm, el dict (y el directorio en disco, que se borraba a
   propósito al arrancar) desaparecían enteros, y /tracks/confirm
   respondía "no se encontró el análisis" como si hubiesen pasado los 90
   minutos del TTL, aunque el reinicio pasara segundos después de
   analizar. Un primer intento de arreglarlo fue agregar un sidecar
   .json al lado de cada .mp3 y reconstruir el dict a partir de esos
   sidecars al arrancar — eso aguanta un reinicio del PROCESO dentro del
   mismo contenedor (p.ej. una caída por falta de memoria), pero NO
   aguanta que Render recree el CONTENEDOR entero, que es exactamente lo
   que pasa en el ciclo de dormir/despertar del plan gratuito cuando no
   hay tráfico por un rato — el disco temporal se borra con el
   contenedor viejo. Edgar reportó justo eso: "funcionó un rato y dejó
   de funcionar".

3) Por eso ahora la espera vive directo en R2 (el mismo bucket del
   catálogo, ver app/storage.py), bajo el prefijo `staging/`, con los
   datos del upload (usuario, nombre original, fingerprint, nivelado)
   guardados como metadata custom del objeto, y el vencimiento (90 min)
   calculado contra la fecha de modificación del objeto en sí (gratis en
   cualquier listado/HEAD a R2, no hace falta guardarla aparte). Nada
   vive en memoria ni en disco del proceso entre /tracks/analyze y
   /tracks/confirm — R2 es el único lugar de este stack que no depende
   para nada del ciclo de vida del contenedor de Render. El archivo sí
   vuelve a bajar a disco LOCAL, pero recién dentro de /tracks/confirm
   (que lo necesita para los pasos finales: recalcular BPM/key si no se
   pasaron, peaks, carátula) y en un directorio temporal de esa request
   que se borra siempre al terminar, con o sin error.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, unquote
from uuid import uuid4

from . import storage
from .config import settings

logger = logging.getLogger("clubpack.staging")

_PREFIJO = "staging/"


def _key(staging_id: str) -> str:
    return f"{_PREFIJO}{staging_id}.mp3"


@dataclass
class ArchivoEnEspera:
    ruta_mp3: Path
    nombre_original: str
    usuario_id: str
    fingerprint: str | None = None
    nivelado: bool = False
    md5: str | None = None


def _purgar_vencidos() -> None:
    """
    Barre staging/ en R2 y borra lo que ya venció. Usa LastModified
    (viene gratis en el listado, sin pedir la metadata custom de cada
    objeto uno por uno) en vez de guardar un "expira_en" aparte — alcanza
    porque cada objeto de staging se escribe una sola vez y nunca se
    actualiza, así que su fecha de modificación ES su fecha de creación.

    Envuelto en try/except a propósito: si R2 tarda o falla acá, no por
    eso tiene que fallar la subida real que disparó este chequeo (ver
    `guardar`, que es quien la llama) — en el peor caso, algún objeto
    vencido queda un rato más de lo debido en el bucket.
    """
    try:
        limite = datetime.now(timezone.utc) - timedelta(seconds=settings.STAGING_TTL_SEG)
        for key, modificado in storage.listar_con_fecha(_PREFIJO):
            if modificado < limite:
                storage.borrar_archivo(key)
    except Exception:
        logger.exception("No se pudo purgar staging/ vencido en R2 (no bloquea la subida en curso).")


def guardar(
    ruta_mp3_origen: Path,
    nombre_original: str,
    usuario_id: str,
    fingerprint: str | None = None,
    nivelado: bool = False,
    md5: str | None = None,
) -> str:
    """
    Sube el MP3 ya transcodificado a R2 (staging/{staging_id}.mp3), con
    sus datos como metadata del objeto. Quien llama sigue siendo dueño
    de `ruta_mp3_origen` — ya no hace falta moverlo a ningún lado, una
    vez subido a R2 el archivo local lo puede borrar tranquilo quien lo
    creó (hoy eso ya pasa solo: vive en el tmp_dir de la request de
    /tracks/analyze, que se borra en su propio finally).

    `nombre_original`, `usuario_id` y `fingerprint` se guardan con
    URL-encoding: los headers de metadata de S3/R2 tienen que ser ASCII
    (boto3 lo valida y tira error si no), y un nombre de archivo real
    casi seguro trae tildes o ñ. `usuario_id` en la práctica siempre es
    un UUID de Supabase Auth (ya ASCII), pero encodearlo también no
    cuesta nada y evita depender de ese supuesto.
    """
    _purgar_vencidos()
    staging_id = str(uuid4())
    metadata = {
        "usuario_id": quote(usuario_id, safe=""),
        "nombre_original": quote(nombre_original, safe=""),
        "fingerprint": quote(fingerprint, safe="") if fingerprint else "",
        "nivelado": "1" if nivelado else "0",
        "md5": md5 or "",
    }
    storage.subir_archivo_desde_ruta_con_metadata(ruta_mp3_origen, _key(staging_id), metadata)
    return staging_id


def retirar(staging_id: str, usuario_id: str, tmp_dir: Path) -> ArchivoEnEspera | None:
    """
    Si la key de R2 existe, pertenece a `usuario_id` y no venció: la baja
    a `tmp_dir` (que crea y limpia quien llama — ver /tracks/confirm) y
    borra el objeto de R2. A partir de acá esta entrada queda "gastada":
    si algo falla más adelante en /tracks/confirm, la recuperación es
    volver a subir el archivo, exactamente igual que con el diseño
    anterior (esto no es un cambio de comportamiento, solo de dónde vive
    el archivo mientras tanto).

    None si la key no existe, es de otro usuario, o venció — en este
    último caso de paso borra el objeto vencido, no lo deja fantasma en
    el bucket hasta la próxima purga.
    """
    key = _key(staging_id)
    resultado = storage.obtener_metadata(key)
    if resultado is None:
        return None
    metadata, modificado = resultado
    usuario_dueño = unquote(metadata.get("usuario_id") or "")

    if usuario_dueño != usuario_id:
        return None

    limite = datetime.now(timezone.utc) - timedelta(seconds=settings.STAGING_TTL_SEG)
    if modificado < limite:
        storage.borrar_archivo(key)
        return None

    ruta_local = tmp_dir / f"{staging_id}.mp3"
    storage.descargar_a_archivo(key, ruta_local)
    storage.borrar_archivo(key)

    fingerprint_crudo = metadata.get("fingerprint") or ""
    return ArchivoEnEspera(
        ruta_mp3=ruta_local,
        nombre_original=unquote(metadata.get("nombre_original") or "") or "audio.mp3",
        usuario_id=usuario_dueño,
        fingerprint=unquote(fingerprint_crudo) if fingerprint_crudo else None,
        nivelado=metadata.get("nivelado") == "1",
        md5=metadata.get("md5") or None,
    )
