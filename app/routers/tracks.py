import base64
import hashlib
import logging
import shutil
import tempfile
from pathlib import Path

from fastapi import APIRouter, Depends, Form, Header, HTTPException, UploadFile
from postgrest.exceptions import APIError

from .. import aislado, audio, duplicados, staging, storage, zip_utils
from ..config import settings
from ..deps import (
    UsuarioAutenticado,
    cliente_con_token,
    get_usuario_actual,
    token_del_header,
    requiere_admin,
    requiere_puede_descargar,
    requiere_puede_subir,
)
from ..schemas import (
    AnalisisTrackResponse,
    ArchivoDescarga,
    ChequearRepetidoRequest,
    ChequearRepetidoResponse,
    ConfirmarSubidaRequest,
    DescargaMultipleResponse,
    DescargaUrlResponse,
    UrlEscucha,
    UrlsEscuchaRequest,
    UrlsEscuchaResponse,
    DuplicadoCandidato,
    NivelarVolumenResponse,
    PendientesPeaksResponse,
    PendientesPortadaResponse,
    PendientesVolumenResponse,
    RecortarSilencioRequest,
    TrackOut,
    ZipRequest,
)

router = APIRouter(prefix="/tracks", tags=["tracks"])
logger = logging.getLogger("clubpack.tracks")

# Tope para mandar la carátula embebida como miniatura (base64) en la
# respuesta de /analyze. Por arriba de esto, igual se informa que el
# archivo SÍ tiene carátula (tiene_caratula_original) para que el usuario
# pueda elegir mantenerla o no — simplemente no se manda la miniatura, para
# no inflar la respuesta (y la memoria del request) con una imagen pesada.
MAX_CARATULA_PREVIEW_BYTES = 800 * 1024  # 800KB

# Se escribe el upload a disco en pedazos de este tamaño — nunca se junta
# el archivo entero (sesiones largas ≈200MB) en un solo bytes de Python.
# Ver la nota de memoria al principio de app/audio.py.
CHUNK_SIZE = 1024 * 1024  # 1MB


def _registrar_descarga(usuario: UsuarioAutenticado, track_id: str):
    try:
        usuario.client.table("descargas").insert(
            {"usuario_id": usuario.user_id, "track_id": track_id}
        ).execute()
    except Exception:
        # No queremos que falle la descarga en sí por un problema al loguearla.
        logger.exception("No se pudo registrar la descarga del track %s", track_id)


def _convertir_y_analizar(ruta_subida: Path, ruta_salida: Path, recorte_fin_seg: float | None):
    """Corre en el proceso aparte (aislado.correr) para procesar_y_dejar_en_espera."""
    ruta_mp3, aviso, nivelado = audio.transcodificar_a_mp3_320(
        ruta_subida, ruta_salida, recorte_fin_seg=recorte_fin_seg
    )
    # Ya no hace falta el archivo crudo subido una vez transcodificado
    # (si ffmpeg no estaba disponible, ruta_mp3 ES ruta_subida — no
    # hay nada que borrar en ese caso).
    if ruta_mp3 != ruta_subida:
        ruta_subida.unlink(missing_ok=True)
    return ruta_mp3, aviso, nivelado, audio.analizar_track(ruta_mp3)


def _bpm_key_y_peaks(ruta_mp3: Path, bpm: float | None, key: str | None, genero: str | None = None):
    """Corre en el proceso aparte (aislado.correr) para confirmar_subida."""
    duracion_seg = audio.obtener_duracion_seg(ruta_mp3)
    # El análisis (/tracks/analyze) se hace antes de elegir el género. Si
    # el género tiene rango (cuarteto) y el BPM quedó afuera, se vuelve a
    # medir dentro del rango (ver audio.rango_bpm_de_genero).
    if bpm is None or audio.bpm_fuera_de_rango(bpm, genero):
        bpm_final = audio.detectar_bpm(ruta_mp3, duracion_seg=duracion_seg, genero=genero) or bpm
    else:
        bpm_final = bpm
    key_final = key if key is not None else audio.detectar_key(ruta_mp3, duracion_seg=duracion_seg)
    return duracion_seg, bpm_final, key_final, audio.calcular_peaks(ruta_mp3)


def procesar_y_dejar_en_espera(
    ruta_subida: Path,
    nombre_original: str,
    usuario: UsuarioAutenticado,
    tmp_dir: Path,
    titulo: str | None = None,
    remixer: str | None = None,
    recorte_fin_seg: float | None = None,
    artista_original: str | None = None,
    md5: str | None = None,
) -> AnalisisTrackResponse:
    """
    Parte común entre /tracks/analyze (archivo recién subido por el
    usuario) y el puente desde el chat (POST /chat/mensajes/{id}/analizar
    en app/routers/chat.py — deja catalogar directo un audio que alguien
    ya compartió por el chat, sin bajarlo a mano a la computadora del
    admin y volver a subirlo): transcodifica, analiza, chequea
    duplicados y deja el archivo en espera de confirmación
    (/tracks/confirm, igual que cualquier otra subida).

    `titulo`/`remixer` son opcionales: el puente del chat todavía no los
    tiene (el admin los completa recién en la pantalla de revisión) —
    en ese caso se saltea el chequeo de duplicados por TEXTO (el de
    fingerprint, que no depende de esto, corre siempre).

    `recorte_fin_seg` (solo lo manda /tracks/analyze, ver
    EditorRecorteSilencio en el frontend) descarta el silencio final que
    el usuario haya elegido recortar ANTES de analizar — se aplica en la
    misma pasada de transcodificación (ver audio.transcodificar_a_mp3_320),
    así que la duración/BPM/tonalidad/fingerprint que siguen ya trabajan
    sobre el audio recortado, sin ningún paso extra.

    Recibe `tmp_dir` ya creado (y lo deja para que el que llama lo borre
    en su propio `finally`) porque quien llama es quien sabe cómo llegó
    `ruta_subida` ahí (upload en chunks vs. descarga de R2) y por lo
    tanto quién más puede haber quedado suelto en ese directorio.
    """
    advertencias: list[str] = []
    # Convertir + analizar en un proceso aparte que se cierra al terminar
    # (ver app/aislado.py): así la memoria del servidor vuelve a su base.
    try:
        ruta_mp3, aviso, nivelado, analisis = aislado.correr(
            _convertir_y_analizar, ruta_subida, tmp_dir / "convertido.mp3", recorte_fin_seg
        )
    except RuntimeError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if aviso:
        advertencias.append(aviso)

    # Fingerprint primero (es el mismo audio posta, no solo texto parecido)
    # y de ahí se completa con los parecidos por texto, sin repetir ids.
    # Envuelto en try/except: esto es un AVISO (ver si ya existe algo
    # parecido), no el propósito central de este endpoint — si algo
    # inesperado falla acá (como el bug de tipos que rompía TODA subida
    # real hasta ahora, ver chequear_fingerprint_similar), degrada con
    # gracia a "no se encontraron duplicados" en vez de tirar abajo la
    # subida entera, igual que ya se hace unas líneas más abajo con la
    # carátula embebida.
    try:
        dup_fingerprint = duplicados.chequear_fingerprint_similar(
            usuario.client, analisis["fingerprint"], analisis["duracion_seg"]
        )
    except Exception:
        dup_fingerprint = []
    try:
        dup_texto = duplicados.chequear_antes_de_subir(usuario.client, titulo, remixer) if titulo is not None else []
    except Exception:
        dup_texto = []
    # Repetidos SEGUROS primero (mismo remixer + artista + tema + versión, o
    # mismo archivo por md5 — ver duplicados.buscar_repetidos), después los
    # parecidos por audio y por texto, sin repetir ids.
    try:
        repetidos = (
            duplicados.buscar_repetidos(usuario.client, titulo, artista_original, remixer, md5)
            if titulo is not None or md5
            else []
        )
    except Exception:
        repetidos = []
    vistos = {d["id"] for d in repetidos}
    duplicados_sospechosos = list(repetidos)
    for d in dup_fingerprint + dup_texto:
        if d["id"] not in vistos:
            vistos.add(d["id"])
            duplicados_sospechosos.append(d)

    # Solo lee tags ID3, no vuelve a transcodificar. Si el archivo trae
    # carátula embebida, se manda como preview en base64 — sin poder
    # verla, es muy difícil decidir si conviene mantenerla o usar la de
    # ClubPack (el usuario tendría que ir a buscarla por otro lado y
    # volver).
    tiene_caratula = False
    caratula_preview: str | None = None
    try:
        caratula = audio.extraer_caratula(ruta_mp3)
        if caratula:
            imagen_bytes, extension_caratula = caratula
            tiene_caratula = True
            # La elección de mantenerla o no se ofrece igual aunque sea
            # pesada — lo único que se omite es la miniatura en sí (en
            # base64 pesa ~33% más que el original).
            if len(imagen_bytes) <= MAX_CARATULA_PREVIEW_BYTES:
                mime = "image/png" if extension_caratula == "png" else "image/jpeg"
                caratula_preview = f"data:{mime};base64,{base64.b64encode(imagen_bytes).decode('ascii')}"
    except Exception:
        tiene_caratula = False
        caratula_preview = None

    tamano_mb = round(ruta_mp3.stat().st_size / (1024 * 1024), 2)
    staging_id = staging.guardar(
        ruta_mp3, nombre_original, usuario.user_id, fingerprint=analisis["fingerprint"], nivelado=nivelado, md5=md5
    )

    return AnalisisTrackResponse(
        staging_id=staging_id,
        nombre_original=nombre_original,
        tamano_mb=tamano_mb,
        duracion_seg=analisis["duracion_seg"],
        bpm_detectado=analisis["bpm_detectado"],
        key_detectada=analisis["key_detectada"],
        fingerprint=analisis["fingerprint"],
        advertencias=advertencias,
        duplicados_sospechosos=[DuplicadoCandidato(**d) for d in duplicados_sospechosos],
        tiene_caratula_original=tiene_caratula,
        caratula_original_preview=caratula_preview,
    )


@router.post("/chequear-repetido", response_model=ChequearRepetidoResponse)
def chequear_repetido(
    body: ChequearRepetidoRequest,
    usuario: UsuarioAutenticado = Depends(requiere_puede_subir),
):
    """
    Antes de mandar el archivo: ¿ya está este mismo tema y versión en
    PLAYLIST? (mismo remixer + artista + tema + versión, ver app/claves.py).
    Así no se sube ni se analiza un repetido.
    """
    repetidos = duplicados.buscar_repetidos(usuario.client, body.titulo, body.artista_original, body.remixer)
    return ChequearRepetidoResponse(repetidos=[DuplicadoCandidato(**d) for d in repetidos])


@router.post("/analyze", response_model=AnalisisTrackResponse)
def analizar_track(
    file: UploadFile,
    titulo: str = Form(...),
    remixer: str = Form(""),
    # Recorte de silencio final elegido en EditorRecorteSilencio (frontend,
    # ver SubirTrackPage/subida.tsx) ANTES de analizar — opcional, en
    # segundos sobre el archivo original. None (lo de siempre: no viene
    # este campo, o el usuario no tocó el recorte) = no se recorta nada.
    recorte_fin_seg: float | None = Form(None),
    # Para el control de repetidos (mismo remixer + artista + tema +
    # versión). Opcional: un frontend viejo no lo manda.
    artista_original: str = Form(""),
    usuario: UsuarioAutenticado = Depends(requiere_puede_subir),
):
    """
    Paso 1 de la subida: transcodifica a MP3 320, detecta duración/BPM/
    fingerprint, chequea duplicados por texto, y deja el archivo listo
    en espera de confirmación (ver /tracks/confirm).

    A propósito es un `def` normal (no `async def`): FastAPI corre los
    endpoints sync en un thread pool solo, así el trabajo pesado de acá
    (ffmpeg, librosa, fpcalc — todo bloqueante) no congela el event loop
    para el resto de los DJs mientras alguien sube una sesión larga.

    Y a propósito el archivo NUNCA se junta entero como bytes de Python
    (ver nota de memoria en app/audio.py) — se escribe a disco en pedazos
    de a `CHUNK_SIZE`, y de ahí en más todo el pipeline (transcodificar,
    analizar, dejar en espera) trabaja sobre esa ruta en disco.
    """
    nombre_original = file.filename or "audio.mp3"
    extension = nombre_original.rsplit(".", 1)[-1].lower() if "." in nombre_original else "bin"
    max_bytes = settings.MAX_UPLOAD_MB * 1024 * 1024

    tmp_dir = Path(tempfile.mkdtemp(prefix="clubpack_analyze_"))
    try:
        ruta_subida = tmp_dir / f"original.{extension}"
        total = 0
        hash_md5 = hashlib.md5()
        with open(ruta_subida, "wb") as destino:
            while True:
                pedazo = file.file.read(CHUNK_SIZE)
                if not pedazo:
                    break
                total += len(pedazo)
                if total > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"El archivo supera el máximo permitido de {settings.MAX_UPLOAD_MB}MB.",
                    )
                destino.write(pedazo)
                hash_md5.update(pedazo)

        if total == 0:
            raise HTTPException(status_code=400, detail="El archivo llegó vacío.")

        logger.info(
            "/tracks/analyze: subida recibida (%.1fMB) — %s",
            total / (1024 * 1024),
            audio._memoria_mb(),
        )

        return procesar_y_dejar_en_espera(
            ruta_subida,
            nombre_original,
            usuario,
            tmp_dir,
            titulo=titulo,
            remixer=remixer,
            recorte_fin_seg=recorte_fin_seg,
            artista_original=artista_original or None,
            md5=hash_md5.hexdigest(),
        )
    finally:
        # Todo lo que haya en tmp_dir — el original, el convertido — se
        # borra acá: staging.guardar ya subió el convertido a R2 (ver
        # app/staging.py), así que el archivo local ya cumplió su función
        # tanto en el camino feliz como si algo falló a mitad de camino.
        shutil.rmtree(tmp_dir, ignore_errors=True)
        # Este es el paso más pesado de todos (transcodificación +
        # medición de loudness + BPM/key con librosa) — el primer
        # candidato para intentar devolverle memoria al SO antes de que
        # llegue el próximo archivo (ver audio.liberar_memoria_al_sistema).
        audio.liberar_memoria_al_sistema()


@router.post("/confirm", response_model=TrackOut)
def confirmar_subida(
    body: ConfirmarSubidaRequest,
    usuario: UsuarioAutenticado = Depends(requiere_puede_subir),
):
    """
    Paso 2: baja de R2 (staging/, ver app/staging.py) el archivo que
    /tracks/analyze dejó en espera, termina de procesarlo acá (recalcula
    BPM/key si no se pasaron, peaks, carátula) y lo sube a su key
    definitiva en el catálogo.
    """
    tmp_dir = Path(tempfile.mkdtemp(prefix="clubpack_confirm_"))
    try:
        entrada = staging.retirar(body.staging_id, usuario.user_id, tmp_dir)
        if entrada is None:
            # El "30 min" venía HARDCODEADO acá como texto — quedó mintiendo
            # cuando STAGING_TTL_SEG se estiró a 90 min (ver app/config.py):
            # el vencimiento real ya era de 90 min, pero el mensaje seguía
            # diciendo 30. Ahora sale del mismo valor que usa app/staging.py,
            # para que no vuelvan a desincronizarse.
            minutos = settings.STAGING_TTL_SEG // 60
            raise HTTPException(
                status_code=404,
                detail=f"No se encontró el análisis — puede haber vencido ({minutos} min). Volvé a subir el archivo.",
            )

        # Todo lo de acá trabaja sobre entrada.ruta_mp3 (el archivo recién
        # bajado de R2 a tmp_dir), nunca sobre sus bytes completos en
        # memoria de Python — con sesiones largas (~200MB) esa carga
        # completa era justo lo que podía hacer caer el proceso en el plan
        # gratuito de Render (ver nota en app/audio.py). tmp_dir se borra
        # al final, en el finally de afuera, una vez que ya no hace falta
        # para nada más (ni siquiera para la carátula).
        # Si el usuario elige NO mantener la carátula original, se
        # reemplaza acá, en el archivo en disco, ANTES de subirlo a R2 —
        # así la descarga de verdad queda coherente con lo que el
        # catálogo muestra (la portada genérica de PLAYLIST), en vez de
        # arrastrar para siempre la carátula vieja del archivo original.
        # Si algo sale mal acá no se corta la subida: el track se crea
        # igual, solo que con la carátula que ya traía (ver
        # audio.fijar_caratula_generica, que loguea y no tira excepción).
        if not body.usar_caratula_original:
            audio.fijar_caratula_generica(entrada.ruta_mp3)

        storage_path = storage.subir_archivo_desde_ruta(entrada.ruta_mp3, entrada.nombre_original)

        # Reusa el fingerprint que /tracks/analyze ya calculó para este
        # mismo archivo (viaja en el staging) — evita correr fpcalc una
        # segunda vez acá. Con sesiones largas, cada paso pesado de más
        # en esta misma request es memoria/CPU que no sobra en el plan
        # gratis de Render (justo donde parecía estar cayendo el proceso).
        fingerprint = entrada.fingerprint
        # BPM/tonalidad (si faltan) y onda en un proceso aparte (ver
        # app/aislado.py). Si calcular_peaks falla no bloquea la subida:
        # el track queda creado igual, solo que sin peaks.
        nombre_genero = None
        if body.genero_id:
            try:
                g = usuario.client.table("generos").select("nombre").eq("id", body.genero_id).limit(1).execute()
                nombre_genero = (g.data or [{}])[0].get("nombre")
            except Exception:
                logger.exception("confirmar_subida: no se pudo leer el género")
        try:
            duracion_seg, bpm_final, key_final, peaks = aislado.correr(
                _bpm_key_y_peaks, entrada.ruta_mp3, body.bpm, body.key_armonica, nombre_genero
            )
        except aislado.TrabajoAisladoFallo:
            logger.exception("confirmar_subida: falló el proceso aparte, se calcula en el mismo proceso")
            duracion_seg, bpm_final, key_final, peaks = _bpm_key_y_peaks(
                entrada.ruta_mp3, body.bpm, body.key_armonica, nombre_genero
            )

        fila = {
            "titulo": body.titulo,
            "artista_original": body.artista_original,
            "remixer": body.remixer,
            "genero_id": body.genero_id,
            "bpm": bpm_final,
            "key_armonica": key_final,
            "tags": body.tags,
            "storage_path": storage_path,
            "duracion_seg": duracion_seg,
            "tamano_mb": round(entrada.ruta_mp3.stat().st_size / (1024 * 1024), 2),
            "subido_por": usuario.user_id,
            "audio_fingerprint": fingerprint,
            "peaks": peaks,
            # Ver sql/023_nivelado_volumen.sql — NULL si por algo no se
            # pudo nivelar el volumen de este archivo en particular
            # (entrada.nivelado en False: ver audio.transcodificar_a_mp3_320),
            # para que quede como candidato al backfill de admin en vez
            # de mentir que ya está nivelado.
            "loudness_lufs": audio.LOUDNORM_I if entrada.nivelado else None,
            # md5 del archivo tal cual lo eligió el usuario (antes de
            # convertir): sirve para reconocer el mismo archivo con otro
            # nombre, también contra la subida automática desde Drive.
            "archivo_md5": entrada.md5,
        }

        try:
            resp = usuario.client.table("tracks").insert(fila).execute()
        except Exception as e:
            # Si falla el insert, no dejamos el archivo huérfano en R2.
            storage.borrar_archivo(storage_path)
            raise HTTPException(status_code=400, detail=f"No se pudo crear el track: {e}")

        if not resp.data:
            storage.borrar_archivo(storage_path)
            raise HTTPException(status_code=400, detail="No se pudo crear el track.")

        track_creado = resp.data[0]

        # Si el archivo original traía una carátula embebida Y el usuario
        # eligió mantenerla (ver tiene_caratula_original/usar_caratula_original
        # en schemas.py), se guarda sola como portada. Si no, queda sin
        # portada propia y el catálogo muestra la genérica de ClubPack — a
        # veces la carátula embebida es de otro servicio pago y no queda bien,
        # por eso esto es una elección y no algo automático. Si algo falla acá
        # no se cae la subida: el track ya quedó creado, la portada se puede
        # agregar después a mano.
        if body.usar_caratula_original:
            try:
                caratula = audio.extraer_caratula(entrada.ruta_mp3)
                if caratula:
                    imagen_bytes, extension = caratula
                    key_portada = f"portadas/{track_creado['id']}.{extension}"
                    storage.subir_bytes(imagen_bytes, key_portada)
                    usuario.client.table("tracks").update({"portada_url": key_portada}).eq(
                        "id", track_creado["id"]
                    ).execute()
                    track_creado["portada_url"] = key_portada
            except Exception:
                logger.exception("No se pudo extraer/guardar la carátula embebida del track %s", track_creado["id"])

        return TrackOut(**track_creado)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        audio.liberar_memoria_al_sistema()


# Vigencia de la URL para escuchar/descargar — ver el comentario en
# obtener_url_descarga.
EXPIRA_URL_SEG = 1800


def _url_para_escuchar(track_id: str, token: str) -> DescargaUrlResponse | None:
    """
    Camino rápido del reproductor (registrar=false), 23/12/2026: Edgar
    notaba ~2 s entre elegir un tema y que arranque. El camino de siempre
    hace 3 viajes seguidos de Render a Supabase (auth/v1/user, la fila del
    tema y puede_escuchar_track); acá es uno solo, datos_escucha_track
    (sql/032), y el token lo valida PostgREST en esa misma llamada.

    Devuelve None si la función todavía no existe en la base (sql/032 sin
    correr): ahí sigue el camino de siempre.
    """
    cliente = cliente_con_token(token)
    try:
        resp = cliente.rpc("datos_escucha_track", {"p_track_id": track_id}).execute()
    except APIError as e:
        codigo = str(getattr(e, "code", "") or "")
        if codigo == "PGRST202":  # la función no existe todavía
            return None
        if codigo.startswith("PGRST30") or codigo == "401":
            raise HTTPException(status_code=401, detail="Token inválido o vencido")
        if codigo == "22P02":  # id que no es un uuid
            raise HTTPException(status_code=404, detail="Track no encontrado.")
        raise

    datos = resp.data or {}
    if not datos.get("existe"):
        raise HTTPException(status_code=404, detail="Track no encontrado.")
    if not datos.get("puede"):
        raise HTTPException(
            status_code=403,
            detail=(
                "Necesitás una suscripción activa para escuchar esto. "
                "Mientras tanto podés escuchar gratis los últimos 10 temas de Cachengue."
            ),
        )
    track = datos["track"]
    nombre = f"{zip_utils.nombre_descarga(track)}.mp3"
    url = storage.generar_url_descarga(track["storage_path"], nombre_descarga=nombre, expira_seg=EXPIRA_URL_SEG)
    return DescargaUrlResponse(
        url=url,
        expira_seg=EXPIRA_URL_SEG,
        duracion_seg=track.get("duracion_seg"),
        peaks=track.get("peaks"),
    )


@router.post("/urls-escucha", response_model=UrlsEscuchaResponse)
def urls_escucha(body: UrlsEscuchaRequest, authorization: str | None = Header(default=None)):
    """
    URLs para escuchar de varios temas en un solo pedido (24/12/2026): la
    web las pide de antemano para los temas que hay en pantalla, así al
    tocar uno no espera al servidor (ver sql/033). Sin peaks: esos la web
    los trae directo de la base al tocar el tema. Mismo permiso que
    /download-url?registrar=false; los que no se pueden escuchar no vienen.
    """
    cliente = cliente_con_token(token_del_header(authorization))
    ids = list(dict.fromkeys(body.track_ids))[:60]
    try:
        resp = cliente.rpc("datos_escucha_tracks", {"p_ids": ids}).execute()
    except APIError as e:
        codigo = str(getattr(e, "code", "") or "")
        if codigo.startswith("PGRST30") or codigo == "401":
            raise HTTPException(status_code=401, detail="Token inválido o vencido")
        if codigo == "22P02":
            raise HTTPException(status_code=400, detail="Algún id no es válido.")
        raise
    urls: dict[str, UrlEscucha] = {}
    for track in resp.data or []:
        nombre = f"{zip_utils.nombre_descarga(track)}.mp3"
        urls[str(track["id"])] = UrlEscucha(
            url=storage.generar_url_descarga(track["storage_path"], nombre_descarga=nombre, expira_seg=EXPIRA_URL_SEG),
            duracion_seg=track.get("duracion_seg"),
        )
    return UrlsEscuchaResponse(urls=urls, expira_seg=EXPIRA_URL_SEG)


@router.get("/{track_id}/download-url", response_model=DescargaUrlResponse)
def obtener_url_descarga(
    track_id: str,
    registrar: bool = True,
    authorization: str | None = Header(default=None),
):
    """
    URL firmada para bajar (o previsualizar) un track.
    `registrar=false` la pide el player de preview del catálogo, para no
    contar una escucha como una descarga en el Top 50. El botón de
    descarga de verdad deja `registrar` en True (default).

    Desde sql/012_freemium_v2_vidriera.sql, el catálogo entero (metadata)
    es visible por RLS para cualquier cuenta logueada — es la "vidriera"
    para que un DJ nuevo vea qué hay antes de sumarse. Eso significa que
    "¿se puede ver la fila?" YA NO alcanza como chequeo de "¿se puede
    escuchar?" (como pasaba con Cuarteto/Cachengue hasta la v1 del
    freemium): ahora toda fila activa se puede ver. Por eso el chequeo de
    escucha (`registrar=false`) queda explícito acá, llamando a la
    función puede_escuchar_track (acceso activo, o está en la muestra
    gratuita de los últimos 10 de Cachengue — ver esa función). La
    descarga real (`registrar=true`) sigue exigiendo suscripción activa
    siempre, sea cual sea el track — nunca entra la muestra gratuita.

    Desde sql/019_tipo_licencia.sql, la descarga real además exige
    licencia DJ (no alcanza con acceso activo a secas) — un usuario
    Simple puede escuchar cualquier track con acceso activo, pero no
    descargarlo. Por eso el chequeo de abajo pasó de tiene_acceso_activo
    a puede_descargar, que es además la misma función que de verdad
    protege el insert en `descargas` por RLS.
    """
    if not registrar:
        rapida = _url_para_escuchar(track_id, token_del_header(authorization))
        if rapida is not None:
            return rapida
    usuario = get_usuario_actual(authorization)

    resp = (
        usuario.client.table("tracks")
        .select("id, titulo, artista_original, remixer, bpm, storage_path, duracion_seg, peaks")
        .eq("id", track_id)
        .maybe_single()
        .execute()
    )
    track = resp.data
    if not track:
        raise HTTPException(status_code=404, detail="Track no encontrado.")

    if registrar:
        puede_descargar = usuario.client.rpc("puede_descargar").execute()
        if not puede_descargar.data:
            raise HTTPException(
                status_code=403,
                detail=(
                    "Tu licencia es Simple (solo escucha) o tu suscripción no está activa. "
                    "Mientras tanto podés escuchar gratis los últimos 10 temas de Cachengue."
                ),
            )
    else:
        puede_escuchar = usuario.client.rpc("puede_escuchar_track", {"p_track_id": track_id}).execute()
        if not puede_escuchar.data:
            raise HTTPException(
                status_code=403,
                detail=(
                    "Necesitás una suscripción activa para escuchar esto. "
                    "Mientras tanto podés escuchar gratis los últimos 10 temas de Cachengue."
                ),
            )

    nombre = f"{zip_utils.nombre_descarga(track)}.mp3"
    # Antes eran 300 (5 min) — muy justo para el player con reproducción
    # continua, que ahora pide la URL del PRÓXIMO tema apenas arranca el
    # actual (no cuando termina), para no depender de un pedido de red
    # nuevo con la pantalla recién bloqueada (ver player.tsx). Si el tema
    # actual dura más de 5 minutos, esa URL precargada llegaba vencida al
    # momento de usarla. 30 minutos da margen de sobra incluso para temas
    # largos, sin ser un riesgo real en un catálogo privado.
    expira = EXPIRA_URL_SEG
    url = storage.generar_url_descarga(track["storage_path"], nombre_descarga=nombre, expira_seg=expira)

    if registrar:
        _registrar_descarga(usuario, track_id)

    return DescargaUrlResponse(
        url=url,
        expira_seg=expira,
        duracion_seg=track.get("duracion_seg"),
        peaks=track.get("peaks"),
    )


@router.post("/zip", response_model=DescargaMultipleResponse)
def descargar_zip(
    body: ZipRequest,
    usuario: UsuarioAutenticado = Depends(requiere_puede_descargar),
):
    """
    El nombre de la ruta (y de la función) quedó de cuando esto armaba un
    ZIP de verdad — ver zip_utils.armar_zip, ya eliminada. Ahora devuelve
    una URL firmada por track (igual que /tracks/{id}/download-url), para
    que el navegador baje cada archivo directo de R2. Así ni un byte de
    audio pasa por este servidor: antes, varias selecciones grandes
    pedidas en simultáneo podían sumar más memoria de la que hay
    disponible en el plan gratis de Render (el mismo tipo de problema que
    las subidas de archivos largos — ver audio.precalentar_librosa).

    Pasó de requiere_acceso_activo a requiere_puede_descargar
    (sql/019_tipo_licencia.sql) — descarga masiva exige licencia DJ,
    igual que la descarga de a uno.
    """
    resp = (
        usuario.client.table("tracks")
        .select("id, titulo, artista_original, remixer, bpm, storage_path")
        .in_("id", body.track_ids)
        .execute()
    )
    tracks = resp.data or []
    if not tracks:
        raise HTTPException(status_code=404, detail="No se encontró ninguno de esos tracks.")

    expira = 300
    archivos: list[ArchivoDescarga] = []
    nombres_usados: set[str] = set()
    for t in tracks:
        base = zip_utils.nombre_descarga(t)
        nombre = f"{base}.mp3"
        sufijo = 2
        while nombre in nombres_usados:
            nombre = f"{base} ({sufijo}).mp3"
            sufijo += 1
        nombres_usados.add(nombre)

        url = storage.generar_url_descarga(t["storage_path"], nombre_descarga=nombre, expira_seg=expira)
        archivos.append(ArchivoDescarga(nombre=nombre, url=url))
        _registrar_descarga(usuario, t["id"])

    return DescargaMultipleResponse(archivos=archivos, expira_seg=expira)


@router.get("/admin/pendientes-peaks", response_model=PendientesPeaksResponse)
def listar_pendientes_peaks(usuario: UsuarioAutenticado = Depends(requiere_admin)):
    """
    Temas activos que todavía no tienen la envolvente de volumen
    calculada (ver audio.py::calcular_peaks) — los que ya estaban en el
    catálogo antes de que existiera esta función. AdminPage los lista y
    llama a /tracks/{id}/calcular-peaks uno por vez para ir resolviendo
    el backfill (de a uno, no en paralelo, para no competir por memoria
    en el plan gratis de Render con ffmpeg corriendo varias veces junto).
    """
    resp = (
        usuario.client.table("tracks")
        .select("id, titulo")
        .is_("peaks", "null")
        .eq("estado", "activo")
        .order("fecha_subida", desc=False)
        .execute()
    )
    return PendientesPeaksResponse(tracks=resp.data or [])


@router.post("/{track_id}/calcular-peaks", response_model=TrackOut)
def calcular_peaks_track(
    track_id: str,
    usuario: UsuarioAutenticado = Depends(requiere_admin),
):
    """
    Backfill de UN track ya subido a R2 antes de que existiera el cálculo
    de peaks: lo baja a disco (nunca a memoria completa — ver
    storage.descargar_a_archivo), calcula la envolvente y la guarda.
    Pensado para los ~180 temas del catálogo que había al momento de
    agregar esto; los temas nuevos ya la calculan solos en /tracks/confirm.
    """
    resp = (
        usuario.client.table("tracks")
        .select("id, storage_path")
        .eq("id", track_id)
        .maybe_single()
        .execute()
    )
    track = resp.data
    if not track:
        raise HTTPException(status_code=404, detail="Track no encontrado.")

    tmp_dir = Path(tempfile.mkdtemp(prefix="clubpack_peaks_"))
    try:
        ruta = tmp_dir / "audio.mp3"
        try:
            storage.descargar_a_archivo(track["storage_path"], ruta)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"No se pudo bajar el audio de R2: {e}")

        peaks = audio.calcular_peaks(ruta)
        if peaks is None:
            raise HTTPException(
                status_code=422,
                detail="No se pudieron calcular los peaks de este track (¿ffmpeg o numpy ausentes en el servidor?).",
            )

        resp2 = usuario.client.table("tracks").update({"peaks": peaks}).eq("id", track_id).execute()
        if not resp2.data:
            raise HTTPException(status_code=400, detail="No se pudo guardar los peaks calculados.")

        return TrackOut(**resp2.data[0])
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        audio.liberar_memoria_al_sistema()


@router.get("/admin/pendientes-portada-generica", response_model=PendientesPortadaResponse)
def listar_pendientes_portada_generica(usuario: UsuarioAutenticado = Depends(requiere_admin)):
    """
    Temas activos que muestran la portada genérica en el catálogo
    (portada_url null — el usuario eligió NO mantener la carátula
    original al subir) y por lo tanto son candidatos al backfill que
    graba esa misma portada genérica DENTRO del archivo (ver
    audio.fijar_caratula_generica): antes de que existiera ese paso, el
    archivo real seguía trayendo la carátula vieja del origen aunque el
    catálogo ya mostrara la genérica. AdminPage los lista y llama a
    /tracks/{id}/fijar-portada-generica uno por vez — mismo patrón que
    el backfill de peaks de acá arriba.

    A propósito NO incluye temas con portada_url seteada — esos son
    justo los que el usuario eligió MANTENER con su carátula original,
    y no se tocan nunca (el endpoint de abajo repite este mismo chequeo
    como garantía del lado del servidor, no solo acá en el listado).
    """
    resp = (
        usuario.client.table("tracks")
        .select("id, titulo")
        .is_("portada_url", "null")
        .eq("estado", "activo")
        .order("fecha_subida", desc=False)
        .execute()
    )
    return PendientesPortadaResponse(tracks=resp.data or [])


@router.post("/{track_id}/fijar-portada-generica")
def fijar_portada_generica_track(
    track_id: str,
    usuario: UsuarioAutenticado = Depends(requiere_admin),
):
    """
    Backfill de UN track ya subido a R2 antes de que la elección "no
    mantener carátula original" también se grabara en el archivo físico
    (ver audio.fijar_caratula_generica y el comentario en
    /tracks/confirm): lo baja a disco (nunca a memoria completa — ver
    storage.descargar_a_archivo), le reemplaza el tag de carátula por la
    portada genérica de PLAYLIST, y lo vuelve a subir a la MISMA key en
    R2 (storage.subir_archivo_desde_ruta_reemplazando — el storage_path
    guardado en la tabla no cambia).

    Nunca toca un track con portada_url seteada — ese es justo el caso
    en que el usuario eligió mantener su carátula original, y tocar el
    archivo ahí sería justo lo que no hay que hacer. Este chequeo es la
    garantía real (ya se filtran afuera en el listado de arriba, pero
    acá se repite para que este endpoint sea seguro de llamar aunque
    alguien lo apunte a un track fuera de esa lista).
    """
    resp = (
        usuario.client.table("tracks")
        .select("id, storage_path, portada_url")
        .eq("id", track_id)
        .maybe_single()
        .execute()
    )
    track = resp.data
    if not track:
        raise HTTPException(status_code=404, detail="Track no encontrado.")
    if track.get("portada_url"):
        raise HTTPException(
            status_code=400,
            detail="Este track tiene una carátula original guardada — no se toca.",
        )

    tmp_dir = Path(tempfile.mkdtemp(prefix="clubpack_portada_"))
    try:
        ruta = tmp_dir / "audio.mp3"
        try:
            storage.descargar_a_archivo(track["storage_path"], ruta)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"No se pudo bajar el audio de R2: {e}")

        audio.fijar_caratula_generica(ruta)

        try:
            storage.subir_archivo_desde_ruta_reemplazando(ruta, track["storage_path"])
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"No se pudo volver a subir el audio a R2: {e}")

        return {"ok": True}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        audio.liberar_memoria_al_sistema()


@router.get("/admin/pendientes-volumen", response_model=PendientesVolumenResponse)
def listar_pendientes_volumen(usuario: UsuarioAutenticado = Depends(requiere_admin)):
    """
    Temas activos que no están al objetivo de volumen actual
    (audio.LOUDNORM_I): los subidos antes de que existiera el nivelado
    (loudness_lufs null, ver sql/023_nivelado_volumen.sql) y los
    nivelados a un objetivo anterior (-14 LUFS hasta el 15/12/2026). AdminPage los lista y llama a
    /tracks/{id}/nivelar-volumen uno por vez para ir resolviendo el
    backfill, mismo patrón que los pendientes de peaks/portada de más
    arriba (de a uno, no en paralelo, para no competir por memoria en el
    plan gratis de Render con ffmpeg corriendo varias veces junto).
    """
    # De a 1000: Supabase corta cada respuesta en 1000 filas sin avisar,
    # y con el cambio de objetivo pasan a ser pendientes todos los temas.
    filas: list[dict] = []
    desde = 0
    while True:
        resp = (
            usuario.client.table("tracks")
            .select("id, titulo, artista_original, remixer, generos(nombre)")
            .or_(f"loudness_lufs.is.null,loudness_lufs.neq.{audio.LOUDNORM_I}")
            .eq("estado", "activo")
            .order("fecha_subida", desc=False)
            .order("id", desc=False)
            .range(desde, desde + 999)
            .execute()
        )
        lote = resp.data or []
        filas.extend(lote)
        if len(lote) < 1000:
            break
        desde += 1000
    return PendientesVolumenResponse(
        tracks=[
            {
                "id": f["id"],
                "titulo": f["titulo"],
                "artista_original": f.get("artista_original"),
                "remixer": f.get("remixer"),
                "genero": (f.get("generos") or {}).get("nombre"),
            }
            for f in filas
        ]
    )


@router.post("/{track_id}/nivelar-volumen", response_model=NivelarVolumenResponse)
def nivelar_volumen_track(
    track_id: str,
    usuario: UsuarioAutenticado = Depends(requiere_admin),
):
    """
    Backfill de UN track ya subido a R2 antes de que existiera el
    nivelado de volumen: lo baja a disco (nunca a memoria completa — ver
    storage.descargar_a_archivo), lo vuelve a pasar por el mismo
    pipeline de conversión+nivelado que usan los temas nuevos
    (audio.transcodificar_a_mp3_320), y lo vuelve a subir a la MISMA key
    en R2 (storage.subir_archivo_desde_ruta_reemplazando — el
    storage_path guardado en la tabla no cambia).

    A diferencia de los backfills de peaks/portada de más arriba, acá SÍ
    hay una pérdida de calidad chica e inevitable: nivelar el volumen
    implica reencodear el audio entero (MP3 320 → PCM → MP3 320 de
    nuevo), no es un cambio de metadata nada más. Para MP3, una segunda
    pasada de lossy a 320kbps es una pérdida muy menor, normalmente
    inaudible — el mismo costo que ya se paga siempre que alguien sube
    un archivo que no es MP3 (se transcodifica al menos una vez).

    Si no se pudo medir el volumen del archivo (silencioso o corrupto),
    no se toca ni se sube nada — se avisa en vez de dejar el track con
    un loudness_lufs que no corresponde a la realidad.
    """
    resp = (
        usuario.client.table("tracks")
        .select("id, storage_path")
        .eq("id", track_id)
        .maybe_single()
        .execute()
    )
    track = resp.data
    if not track:
        raise HTTPException(status_code=404, detail="Track no encontrado.")

    tmp_dir = Path(tempfile.mkdtemp(prefix="clubpack_volumen_"))
    try:
        ruta_original = tmp_dir / "original.mp3"
        ruta_nivelada = tmp_dir / "nivelado.mp3"
        try:
            storage.descargar_a_archivo(track["storage_path"], ruta_original)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"No se pudo bajar el audio de R2: {e}")

        try:
            info: dict = {}
            ruta_final, aviso, nivelado = audio.transcodificar_a_mp3_320(ruta_original, ruta_nivelada, info=info)
        except RuntimeError as e:
            raise HTTPException(status_code=422, detail=f"No se pudo nivelar el volumen: {e}")

        if not nivelado:
            # `aviso` ya trae el motivo exacto cuando lo hay (p.ej. "es una
            # mezcla de más de 25 min, se excluye a propósito") — ver
            # audio.transcodificar_a_mp3_320. Si vino vacío es porque la
            # medición se intentó y falló por el audio en sí.
            detail = aviso or "No se pudo medir el volumen de este track (¿archivo silencioso o corrupto?) — no se tocó."
            raise HTTPException(status_code=422, detail=detail)

        try:
            storage.subir_archivo_desde_ruta_reemplazando(ruta_final, track["storage_path"])
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"No se pudo volver a subir el audio nivelado a R2: {e}")

        resp2 = (
            usuario.client.table("tracks")
            .update({"loudness_lufs": audio.LOUDNORM_I})
            .eq("id", track_id)
            .execute()
        )
        if not resp2.data:
            raise HTTPException(status_code=400, detail="No se pudo guardar el volumen nivelado.")

        return NivelarVolumenResponse(**resp2.data[0], ecualizacion=info.get("ecualizacion"))
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        audio.liberar_memoria_al_sistema()


@router.post("/{track_id}/recortar-silencio", response_model=TrackOut)
def recortar_silencio_track(
    track_id: str,
    body: RecortarSilencioRequest,
    usuario: UsuarioAutenticado = Depends(requiere_admin),
):
    """
    Recorta el silencio final de UN track que YA está en el catálogo
    (a pedido de Edgar: hay temas grabados con 1-2 minutos de silencio
    pegados al final, como parte del mismo archivo — ver
    EditorRecorteSilencio en el frontend, que detecta el punto
    automáticamente y deja ajustarlo a mano antes de confirmar).

    Lo baja a disco (nunca a memoria completa — ver
    storage.descargar_a_archivo), lo vuelve a pasar por el mismo
    pipeline de conversión que usan los temas nuevos
    (audio.transcodificar_a_mp3_320, pasándole `recorte_fin_seg` — de
    paso se reaplica el nivelado de volumen si corresponde, igual que en
    /tracks/{id}/nivelar-volumen), y lo vuelve a subir a la MISMA key en
    R2 (storage_path no cambia).

    A diferencia del backfill de nivelado de volumen de más arriba, acá
    SÍ cambia la duración real del archivo — por eso se recalculan y
    guardan tanto duracion_seg como peaks (la envolvente que usa el
    player para dibujar la onda) sobre el audio YA recortado. BPM y
    tonalidad NO se vuelven a calcular a propósito: el recorte solo saca
    silencio del final, no toca el contenido musical que ya se había
    analizado, así que ese valor sigue siendo válido — recalcularlo
    implicaría correr de nuevo librosa (el paso más pesado de todos) sin
    necesidad real.
    """
    resp = (
        usuario.client.table("tracks")
        .select("id, storage_path, duracion_seg")
        .eq("id", track_id)
        .maybe_single()
        .execute()
    )
    track = resp.data
    if not track:
        raise HTTPException(status_code=404, detail="Track no encontrado.")

    duracion_actual = track.get("duracion_seg")
    if duracion_actual is not None and body.fin_seg >= duracion_actual - 0.5:
        raise HTTPException(
            status_code=400,
            detail="El punto de corte está al final del tema — no hay nada para recortar.",
        )
    if body.fin_seg < 10:
        raise HTTPException(
            status_code=400,
            detail="El punto de corte es demasiado chico — recortaría casi todo el tema.",
        )

    tmp_dir = Path(tempfile.mkdtemp(prefix="clubpack_recorte_"))
    try:
        ruta_original = tmp_dir / "original.mp3"
        ruta_recortada = tmp_dir / "recortado.mp3"
        try:
            storage.descargar_a_archivo(track["storage_path"], ruta_original)
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"No se pudo bajar el audio de R2: {e}")

        try:
            ruta_final, _aviso, nivelado = audio.transcodificar_a_mp3_320(
                ruta_original, ruta_recortada, recorte_fin_seg=body.fin_seg
            )
        except RuntimeError as e:
            raise HTTPException(status_code=422, detail=f"No se pudo recortar el audio: {e}")

        nueva_duracion = audio.obtener_duracion_seg(ruta_final)
        nuevos_peaks = audio.calcular_peaks(ruta_final)

        try:
            storage.subir_archivo_desde_ruta_reemplazando(ruta_final, track["storage_path"])
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"No se pudo volver a subir el audio recortado a R2: {e}")

        actualizacion: dict = {"duracion_seg": nueva_duracion}
        if nuevos_peaks is not None:
            actualizacion["peaks"] = nuevos_peaks
        if nivelado:
            actualizacion["loudness_lufs"] = audio.LOUDNORM_I

        resp2 = usuario.client.table("tracks").update(actualizacion).eq("id", track_id).execute()
        if not resp2.data:
            raise HTTPException(status_code=400, detail="No se pudo guardar el track recortado.")

        return TrackOut(**resp2.data[0])
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        audio.liberar_memoria_al_sistema()


@router.delete("/{track_id}")
def borrar_track(
    track_id: str,
    usuario: UsuarioAutenticado = Depends(requiere_admin),
):
    """
    Borrado de un track desde Admin (p.ej. al resolver un duplicado).
    Pasa por acá y no directo contra Supabase porque borrar el archivo de
    R2 necesita las credenciales del bucket, que el frontend nunca tiene.
    Deja el registro en la tabla (estado='eliminado') en vez de un delete
    duro, para no perder el historial de descargas/duplicados asociado.

    Borra de R2 tanto el audio como, si tenía, la portada propia (key
    "portadas/{id}.ext" — ver /tracks POST) — antes solo se borraba el
    audio y la portada quedaba huérfana en el bucket ocupando lugar para
    siempre, sin ningún track que la referenciara.
    """
    resp = (
        usuario.client.table("tracks")
        .select("id, storage_path, portada_url")
        .eq("id", track_id)
        .maybe_single()
        .execute()
    )
    track = resp.data
    if not track:
        raise HTTPException(status_code=404, detail="Track no encontrado.")

    try:
        storage.borrar_archivo(track["storage_path"])
    except Exception:
        # Si el archivo ya no estaba en R2 (o el bucket falla transitoriamente),
        # igual queremos sacar el track del catálogo — no bloqueamos por esto.
        logger.exception("No se pudo borrar de R2 el archivo del track %s", track_id)

    if track.get("portada_url"):
        try:
            storage.borrar_archivo(track["portada_url"])
        except Exception:
            logger.exception("No se pudo borrar de R2 la portada del track %s", track_id)

    usuario.client.table("tracks").update({"estado": "eliminado"}).eq("id", track_id).execute()
    return {"ok": True}
