"""
Storage de los archivos de audio en Cloudflare R2 (API compatible con S3).

Por qué R2 y no Supabase Storage: R2 no cobra por transferencia de salida
(egress), que es justo lo que más pesa acá (cada descarga de un DJ es
tráfico de salida). Supabase Storage queda solo para la DB y el Auth.

Portado de utils/storage.py del prototipo en Streamlit — misma lógica,
cambiando st.secrets/st.cache_resource por config.py/lru_cache.
"""

import io
import re
import uuid
from datetime import datetime
from functools import lru_cache
from pathlib import Path

import boto3
from botocore.client import Config
from botocore.exceptions import ClientError

from .config import settings


# Formatos exactos de las keys que genera este mismo backend. Sirven para
# no firmar ni borrar nunca una key que llegó desde la base de datos con
# otra forma (p.ej. un mensaje de chat cuyo "audio" apunta a un tema del
# catálogo, armado a mano llamando a Supabase sin pasar por la app).
_RE_AUDIO_CHAT = re.compile(r"^chat-audios/[0-9a-f-]{36}\.(mp3|wav|flac)$")


def es_audio_de_chat(key: str | None) -> bool:
    return bool(key) and bool(_RE_AUDIO_CHAT.match(key))


def es_portada_de(key: str | None, track_id: str) -> bool:
    return bool(key) and bool(re.match(rf"^portadas/{re.escape(str(track_id))}\.[a-z0-9]{{2,5}}$", key))


@lru_cache(maxsize=1)
def _cliente_r2():
    return boto3.client(
        "s3",
        endpoint_url=settings.R2_ENDPOINT_URL,
        aws_access_key_id=settings.R2_ACCESS_KEY_ID,
        aws_secret_access_key=settings.R2_SECRET_ACCESS_KEY,
        config=Config(signature_version="s3v4"),
        region_name="auto",
    )


def subir_archivo(contenido: bytes, nombre_original: str) -> str:
    """
    Sube un archivo de audio al bucket y devuelve el storage_path
    (la key del objeto) para guardar en la tabla tracks.
    """
    extension = nombre_original.rsplit(".", 1)[-1].lower() if "." in nombre_original else "mp3"
    key = f"tracks/{uuid.uuid4()}.{extension}"

    cliente = _cliente_r2()
    cliente.upload_fileobj(io.BytesIO(contenido), settings.R2_BUCKET_NAME, key)
    return key


def subir_archivo_desde_ruta(ruta: Path, nombre_original: str, carpeta: str = "tracks") -> str:
    """
    Como subir_archivo, pero leyendo directo desde disco (`upload_fileobj`
    sube en chunks desde el handle del archivo) en vez de cargar el audio
    entero como bytes de Python primero — para sesiones largas (~200MB)
    esa carga completa en memoria era justo lo que podía hacer caer el
    proceso en el plan gratuito de Render (ver nota en app/audio.py).
    Usar esta versión siempre que el MP3 ya esté en disco, como en
    /tracks/confirm.

    `carpeta` separa los audios "oficiales" del catálogo (tracks/, el
    default) de otros usos — p.ej. "chat-audios/" para lo que se
    comparte en el chat (ver app/routers/chat.py), que no pasa por
    transcodificación ni análisis.
    """
    extension = nombre_original.rsplit(".", 1)[-1].lower() if "." in nombre_original else "mp3"
    key = f"{carpeta}/{uuid.uuid4()}.{extension}"

    cliente = _cliente_r2()
    with open(ruta, "rb") as f:
        cliente.upload_fileobj(f, settings.R2_BUCKET_NAME, key)
    return key


def subir_archivo_desde_ruta_reemplazando(ruta: Path, key: str) -> None:
    """
    Como subir_archivo_desde_ruta, pero sobrescribiendo una key que YA
    existe en vez de generar una nueva — para reemplazar en el lugar el
    audio de un track que ya estaba en el catálogo (ver
    /tracks/{id}/fijar-portada-generica, backfill de carátula: baja el
    track, le graba la carátula genérica con audio.fijar_caratula_generica,
    y lo vuelve a subir acá, a la misma key, para que storage_path no
    cambie en la tabla tracks).
    """
    cliente = _cliente_r2()
    with open(ruta, "rb") as f:
        cliente.upload_fileobj(f, settings.R2_BUCKET_NAME, key)


def subir_bytes(contenido: bytes, key: str) -> str:
    """
    Como subir_archivo, pero con la key exacta que se le pida (en vez
    de generar un nombre random) — lo usan las portadas de tracks y
    las imágenes de herramientas DJ, que quieren una key predecible
    (p.ej. "portadas/{track_id}.jpg") para poder reemplazarla después.
    """
    cliente = _cliente_r2()
    cliente.upload_fileobj(io.BytesIO(contenido), settings.R2_BUCKET_NAME, key)
    return key


def generar_url_descarga(storage_path: str, nombre_descarga: str | None = None, expira_seg: int = 300) -> str:
    """
    Genera una URL firmada y temporal (default 5 min) para bajar o
    previsualizar un track. No requiere que el bucket sea público.
    """
    cliente = _cliente_r2()

    params = {"Bucket": settings.R2_BUCKET_NAME, "Key": storage_path}
    if nombre_descarga:
        params["ResponseContentDisposition"] = f'attachment; filename="{nombre_descarga}"'

    return cliente.generate_presigned_url(
        "get_object",
        Params=params,
        ExpiresIn=expira_seg,
    )


def descargar_bytes(storage_path: str) -> bytes:
    """
    Trae el contenido del archivo directo desde R2 (server-side).
    Se usa para armar ZIPs de varios tracks juntos — para un solo
    track conviene generar_url_descarga en vez de esto.
    """
    cliente = _cliente_r2()
    obj = cliente.get_object(Bucket=settings.R2_BUCKET_NAME, Key=storage_path)
    return obj["Body"].read()


def descargar_a_archivo(storage_path: str, ruta_destino: Path):
    """
    Como descargar_bytes, pero escribiendo directo a disco (`download_file`
    baja en chunks al archivo) en vez de juntar el audio entero como bytes
    de Python — mismo motivo que subir_archivo_desde_ruta. La usa el
    backfill de peaks (ver audio.calcular_peaks / routers/tracks.py), que
    puede correr sobre sesiones largas ya subidas al catálogo.
    """
    cliente = _cliente_r2()
    cliente.download_file(settings.R2_BUCKET_NAME, storage_path, str(ruta_destino))


def borrar_archivo(storage_path: str):
    cliente = _cliente_r2()
    cliente.delete_object(Bucket=settings.R2_BUCKET_NAME, Key=storage_path)


def subir_archivo_desde_ruta_con_metadata(ruta: Path, key: str, metadata: dict[str, str]) -> None:
    """
    Como subir_archivo_desde_ruta_reemplazando, pero adjuntando metadata
    custom (se guarda como headers x-amz-meta-* del objeto) — la usa
    app/staging.py para la zona de espera de subidas: ahí mismo, junto
    con el archivo, viajan los datos de quién lo subió y con qué nombre
    original, sin depender de nada en memoria ni en disco del proceso
    (ver la historia completa en el docstring de ese módulo).

    OJO: los valores de `metadata` tienen que ser ASCII — son headers
    HTTP. Si pueden traer tildes/ñ u otra cosa no-ASCII, quien llama los
    tiene que URL-encodear antes (ver staging.py).
    """
    cliente = _cliente_r2()
    with open(ruta, "rb") as f:
        cliente.upload_fileobj(f, settings.R2_BUCKET_NAME, key, ExtraArgs={"Metadata": metadata})


def obtener_metadata(key: str) -> tuple[dict[str, str], datetime] | None:
    """
    HEAD al objeto: trae su metadata custom y su fecha de modificación
    SIN bajar el contenido. None si la key no existe (p.ej. ya se
    confirmó, ya venció y se purgó, o nunca existió).
    """
    cliente = _cliente_r2()
    try:
        resp = cliente.head_object(Bucket=settings.R2_BUCKET_NAME, Key=key)
    except ClientError as e:
        codigo = e.response.get("Error", {}).get("Code")
        if codigo in ("404", "NoSuchKey", "NotFound"):
            return None
        raise
    return resp.get("Metadata", {}), resp["LastModified"]


def listar_con_fecha(prefijo: str) -> list[tuple[str, datetime]]:
    """
    Key y fecha de modificación de todos los objetos del bucket que
    empiecen con `prefijo` — la usa app/staging.py para purgar lo
    vencido de staging/ sin tener que pedirle la metadata a cada objeto
    uno por uno (la fecha ya viene en el listado).
    """
    cliente = _cliente_r2()
    paginador = cliente.get_paginator("list_objects_v2")
    resultado = []
    for pagina in paginador.paginate(Bucket=settings.R2_BUCKET_NAME, Prefix=prefijo):
        for obj in pagina.get("Contents", []):
            resultado.append((obj["Key"], obj["LastModified"]))
    return resultado
