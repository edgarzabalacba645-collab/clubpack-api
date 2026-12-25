"""
Procesamiento de audio: transcodificación a MP3 320kbps, duración,
detección de BPM y fingerprint para duplicados.

Portado de utils/audio.py del prototipo en Streamlit — misma lógica,
sin las llamadas a `st.*` (acá las advertencias se devuelven como datos
para que el endpoint decida cómo mostrarlas).

Requiere en el sistema:
  - ffmpeg / ffprobe   → transcodificación y duración
  - fpcalc (paquete "chromaprint" / "libchromaprint-tools")
                       → fingerprint de audio para detectar duplicados
Si falta alguna, la función correspondiente degrada con gracia
(devuelve None o el archivo sin convertir) en vez de romper el flujo.

IMPORTANTE sobre memoria: todas las funciones de acá trabajan a partir de
una RUTA en disco (Path), no de los bytes del audio en memoria. Con
sesiones largas (~1 hora, ~200MB) cargar el archivo completo como bytes
de Python — más la copia transcodificada, más lo que usa cada subproceso
(ffmpeg/fpcalc) — podía superar fácil los 512MB de RAM del plan gratuito
de Render y tirar abajo el proceso a mitad de análisis (eso se veía como
"No se pudo conectar con el servidor" en el navegador, sin ningún error
claro de por medio). Pasando rutas en vez de bytes, el archivo vive en
disco todo el tiempo y cada herramienta externa lo lee directo — la
memoria de Python ya no crece con el tamaño del archivo.
"""

import io
import json
import logging
import math
import re
import os
import resource
import shutil
import subprocess
from pathlib import Path

logger = logging.getLogger("clubpack.audio")


def _hay_herramienta(nombre: str) -> bool:
    return shutil.which(nombre) is not None


def _memoria_mb() -> str:
    """
    Memoria residente PICO hasta este momento (nunca baja, aunque el uso
    real actual sea menor) — para loguear en cada paso de /tracks/analyze
    y así, si el proceso se cae por falta de memoria, los logs de Render
    ya muestren en qué paso venía creciendo en vez de tener que adivinar
    de nuevo (ver el megamix de 58MB/64min que se cayó acá sin que
    ninguno de los pasos de este archivo pareciera, por su cuenta, capaz
    de explicarlo — con esto, la próxima vez que pase se va a ver clarito
    cuál fue).

    RUSAGE_SELF: este proceso Python (ru_maxrss viene en KB en Linux).
    RUSAGE_CHILDREN: el subproceso con más memoria entre los que ya
    terminaron (ffmpeg, fpcalc) — Render mata el contenedor entero si la
    suma de TODOS los procesos supera el límite, no solo este proceso.
    """
    propio = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
    hijos = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024
    return f"proceso={propio:.0f}MB pico, subprocesos={hijos:.0f}MB pico"


def memoria_en_uso_mb() -> float | None:
    """
    Memoria que el servidor NO puede soltar ahora (la de los programas:
    Python, numpy/librosa, ffmpeg), en MB, para todo el contenedor. No
    cuenta la caché de archivos (ni la de las librerías cargadas ni la de
    los audios temporales), porque el sistema la suelta sola antes de
    quedarse sin memoria. Primera versión (22/12/2026) contaba también la
    caché "activa" y en Render daba alto aun con el servidor quieto: la
    tanda se frenaba sin necesidad.

    Se lee del cgroup (v2: anon + shmem de memory.stat; v1: total_rss +
    total_shmem). Si no hay cgroup (en una PC), suma la memoria anónima
    (RssAnon) de este proceso y sus subprocesos. None si no se pudo leer.
    """
    try:
        for archivo, claves in (
            (Path("/sys/fs/cgroup/memory.stat"), ("anon", "shmem")),
            (Path("/sys/fs/cgroup/memory/memory.stat"), ("total_rss", "total_shmem")),
        ):
            if archivo.exists():
                valores = dict(
                    linea.split(" ", 1) for linea in archivo.read_text().splitlines() if " " in linea
                )
                if all(c in valores for c in claves):
                    return sum(int(valores[c]) for c in claves) / (1024 * 1024)
    except Exception:
        pass
    try:
        total = 0
        pids = [os.getpid()]
        while pids:
            pid = pids.pop()
            with open(f"/proc/{pid}/status") as f:
                for linea in f:
                    if linea.startswith("RssAnon:"):
                        total += int(linea.split()[1]) * 1024
            hijos = Path(f"/proc/{pid}/task/{pid}/children")
            if hijos.exists():
                pids += [int(x) for x in hijos.read_text().split()]
        return total / (1024 * 1024)
    except Exception:
        return None


def soltar_cache_de_archivo(ruta: Path) -> None:
    """
    Pide al sistema que no guarde en memoria (caché) el contenido de un
    archivo temporal grande ya escrito, p.ej. un WAV de 90MB recién bajado
    de Drive. En algunos hostings esa caché cuenta para el límite de
    memoria del contenedor. No cambia el archivo; si no se puede, no pasa
    nada.
    """
    try:
        fd = os.open(ruta, os.O_RDONLY)
        try:
            os.fsync(fd)
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)
    except Exception:
        pass


def liberar_memoria_al_sistema() -> None:
    """
    Le pide a glibc (malloc_trim) que devuelva al sistema operativo la
    memoria que numpy/librosa/numba ya liberaron pero que, por cómo
    funciona el allocator de C, quedó reservada para este proceso en vez
    de volver de verdad al SO.

    Esto es harina de otro costal que `_memoria_mb()`: ru_maxrss es un
    PICO que nunca baja aunque se libere memoria de verdad, así que no
    sirve para medir si esto funcionó — para eso habría que mirar RSS
    actual (p.ej. /proc/self/status) en vez del pico. Lo que sí se vio en
    logs reales de Render es el síntoma que esto ataca: "proceso=" subía
    330MB (recién arrancado) -> 530MB después de apenas 2 temas de
    duración normal (ni siquiera largos) y JAMÁS bajaba entre un tema y
    el siguiente — ni durante los períodos sin ninguna subida recibida.
    Eso es consistente con fragmentación del heap de C (numpy/numba
    reservan y liberan bloques grandes todo el tiempo) más que con que
    Python esté reteniendo objetos de más a propósito.

    Se llama al final de cada request pesada (ver finally: en
    /tracks/analyze, /tracks/confirm y los endpoints de backfill en
    routers/tracks.py) para intentar frenar ese efecto "trinquete" antes
    de que el próximo archivo lo empuje por encima del límite del
    contenedor. No hay garantía de cuánto libera cada llamada — depende
    de qué tan fragmentado esté el heap en ese momento — y no inventa
    memoria si el proceso la necesita de verdad en el momento, pero no
    tiene ningún efecto secundario negativo, así que no hay motivo para
    no intentarlo siempre.
    """
    try:
        import ctypes

        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except OSError:
        # Entornos sin glibc (musl/Alpine, Windows, etc.) no tienen esta
        # función — no hay nada para liberar ahí con esta técnica, pero
        # tampoco es motivo para romper una request que ya terminó bien.
        logger.debug("liberar_memoria_al_sistema: malloc_trim no disponible en este sistema.")


# True una vez que precalentar_librosa() terminó bien: los procesos aparte
# (app/aislado.py) ya heredan librosa/numba listos y necesitan menos tope.
LIBROSA_PRECALENTADA = False


def precalentar_librosa() -> None:
    """
    Fuerza, con audio de mentira (2 segundos de silencio), los mismos dos
    caminos de librosa que usan detectar_bpm (beat_track) y detectar_key
    (chroma_cqt) — pensado para llamarse UNA vez al arrancar el server
    (ver app/main.py), antes de aceptar pedidos reales.

    Por qué existe esto: ninguna de las dos funciones tarda nada por sí
    misma con un clip de 2 segundos — lo que es lento (y pesado) es lo que
    pasa la PRIMERA vez que se llama a cualquiera de las dos en la vida del
    proceso: numba (que libROSA usa para acelerar beat_track/chroma_cqt)
    recién ahí importa y prepara su máquina de compilación JIT basada en
    LLVM (numba + llvmlite + su cache de compilación), y eso solo —
    medido en un entorno comparable — agrega entre 200 y 350MB a la
    memoria residente del proceso Python. Ese costo es FIJO (no depende
    del tamaño ni duración del audio real: pasa igual con un clip de 2
    segundos) y queda en memoria para siempre una vez pagado (los módulos
    de Python no se "desimportan").

    El problema no era entonces el tamaño del archivo subido en sí
    (eso ya se resolvió escribiéndolo a disco en vez de bytes en memoria,
    ver la nota al principio de este archivo) — era que ese golpe de
    ~300MB de numba pasaba recién la PRIMERA VEZ que alguien subía un
    track y llegaba a detectar_bpm/detectar_key, que en el plan gratuito
    de Render (512MB en total para TODO el proceso) coincidía justo con
    el peor momento posible: mientras el archivo transcodificado (hasta
    ~200MB) seguía en disco y el proceso ya venía de escribir/leer esa
    cantidad de datos. Haciendo este "precalentamiento" al arrancar el
    server — sin ningún archivo real en juego, con el proceso recién
    iniciado y memoria de sobra — ese costo fijo queda pagado de una vez,
    en un momento tranquilo, y cada subida real que llega después ya no
    tiene que pagarlo (solo le queda el costo chico y proporcional de
    analizar SU propio segmento de audio).

    Si algo falla acá (falta numpy/librosa, o lo que sea), no tiene que
    tirar abajo el arranque del server — en el peor caso, detectar_bpm/
    detectar_key van a pagar este mismo costo más tarde, en el primer
    pedido real, que es exactamente la situación que esto busca evitar,
    pero no es motivo para que el server ni arranque.
    """
    try:
        import warnings

        import numpy as np

        import librosa

        # 4 segundos de silencio: alcanza para que chroma_cqt no se queje
        # de que la ventana de FFT es más grande que la señal (eso sí
        # pasaba con menos). Los warnings que SÍ quedan (p.ej. "no se
        # puede estimar la afinación" — lógico, es silencio puro) no
        # importan para nada acá, así que se silencian para no ensuciar
        # los logs de arranque con ruido que no significa un problema.
        y = np.zeros(22050 * 4, dtype=np.float32)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            librosa.beat.beat_track(y=y, sr=22050)
            librosa.feature.chroma_cqt(y=y, sr=22050)
        global LIBROSA_PRECALENTADA
        LIBROSA_PRECALENTADA = True
        logger.info(
            "Precalentamiento de librosa/numba listo (beat_track + chroma_cqt) — %s",
            _memoria_mb(),
        )
    except Exception:
        logger.exception(
            "No se pudo precalentar librosa/numba al arrancar — "
            "el primer análisis real va a pagar ese costo en su lugar."
        )


# Nivelado de volumen (EBU R128 / loudnorm de ffmpeg), para que un tema
# grabado bajo y uno masterizado fuerte no suenen a volúmenes muy
# distintos uno atrás del otro en una sesión de DJ:
#   -12 LUFS integrado  → elegido por Edgar el 15/12/2026: a -8,8 (lo
#                         que mide su tema de referencia, "Bésame
#                         Despacio") los temas sonaban "inflados", y -14
#                         (estándar de Spotify/YouTube) le quedaba bajo.
#                         A -12 la mayoría de los temas se BAJAN, así que
#                         el limitador casi no recorta picos y conservan
#                         su golpe; queda 2 dB arriba de Spotify. Si un tema bajo no puede subir
#                         hasta acá sin pasar el pico de abajo, loudnorm
#                         pasa solo a modo dinámico (limita los picos).
#   -1.0 dBTP de pico    → deja margen para que la reencodeada a MP3 no
#                         termine generando picos por encima de 0dBFS
#                         (los "picos entre muestras" que puede sumar
#                         cualquier códec con pérdida).
#   11 LU de rango       → el valor por default recomendado en la norma
#                         EBU R128, no comprime la dinámica del tema.
LOUDNORM_I = -12.0
LOUDNORM_TP = -1.0
LOUDNORM_LRA = 11.0

# Cómo se aplica el nivelado (cambio del 15/12/2026, a pedido de Edgar:
# "da la sensación de que los temas se suben y se bajan"). Antes la
# segunda pasada era loudnorm con linear=true, pero cuando un tema no
# podía llegar al objetivo sin pasar el pico (casi siempre a -9 LUFS),
# loudnorm caía solo a modo DINÁMICO: un control automático de volumen
# que va subiendo y bajando la ganancia cada pocos segundos. Medido en
# "Nueve Y Media (En Vivo)": la ganancia variaba de +4,6 a +13,3 dB a lo
# largo del tema — eso es el "sube y baja" que se escuchaba.
#
# Ahora: UNA ganancia fija para todo el tema (la que hace falta para
# llegar al objetivo) + un limitador rápido que solo agarra los picos
# (milisegundos), así la forma del tema (intro más baja, subidas,
# final) queda igual que en el original. Para no aplastar temas con
# picos muy altos, el limitador trabaja como mucho LIMITE_MAX_DB; si
# hiciera falta más, el tema queda un poco por debajo del objetivo en
# vez de sonar aplastado.
# 15/12/2026: bajado de 6 a 2 dB y release de 50 a 20 ms. Edgar volvió a
# notar "sube y baja" en temas de cuarteto nivelados a -12: con temas
# dinámicos (en vivo) que necesitan subir, el limitador trabajaba varios
# dB en cada golpe de bombo y tardaba en soltar, así que el resto del tema
# bajaba y subía a cada golpe. Medido con bombo + colchón: 6 dB de
# limitado con release 50 ms movían el colchón 2,3 dB; 2 dB con release
# 20 ms lo mueven 0,1 dB (no se oye). Si un tema necesitaría más que eso
# para llegar al objetivo, queda un poco por debajo en vez de "respirar".
LIMITE_MAX_DB = 2.0
LIMITADOR_RELEASE_MS = 20
# Techo de muestras del limitador: un poco por debajo de LOUDNORM_TP
# porque alimiter mira muestras, no picos "entre muestras", y el MP3
# puede sumar algo al reencodear.
LIMITADOR_TECHO_DB = -2.0

# Ecualización automática leve (pedido de Edgar del 15/12/2026: "para los
# casos en que vienen pasados de graves, que lo bajen levemente, si
# faltan agudos que le sumen un poco"). Se mide cuánto pesan los graves
# (< 150 Hz) y los agudos (> 4 kHz) de cada tema RESPECTO de sus medios,
# y se compara con el tema de referencia que eligió Edgar ("Bésame
# Despacio" de Dale Q' Va): graves −3,3 dB y agudos −13,2 dB respecto de
# los medios. Si un tema se aleja más de EQ_TOLERANCIA_DB, se corrige la
# MITAD de la diferencia con un filtro de estante (bass / treble de
# ffmpeg), como mucho EQ_MAX_DB, así el cambio es leve: no todos los
# temas tienen que sonar igual a la referencia (un RKT o un tema en vivo
# pueden tener otro balance a propósito). Se aplica en la misma pasada
# del nivelado, ANTES del volumen, y el volumen se mide ya ecualizado.
EQ_REF_GRAVES_DB = -3.3
EQ_REF_AGUDOS_DB = -13.2
EQ_TOLERANCIA_DB = 1.5
EQ_MAX_DB = 2.0
EQ_FRECUENCIA_GRAVES = 120
EQ_FRECUENCIA_AGUDOS = 5000
# Medios (agregado el 15/12/2026, a pedido de Edgar): graves y agudos se
# miden respecto de los medios, así que cuando los DOS se desvían para el
# mismo lado, lo que en realidad está corrido son los medios. Esa parte
# común se corrige directo en los medios con un filtro amplio (2 octavas,
# ~350 a 2.800 Hz) centrado acá, en vez de mover los dos extremos; lo que
# sobra se corrige con los estantes como antes.
EQ_FRECUENCIA_MEDIOS = 1000
EQ_ANCHO_MEDIOS_OCTAVAS = 2


def _medir_bandas(ruta: Path, recorte_fin_seg: float | None = None) -> tuple[float, float] | None:
    """
    Mide el balance de un tema: (graves − medios, agudos − medios) en dB,
    con el nivel promedio (RMS) de cada banda. Una sola pasada de ffmpeg
    en mono, solo decodificando (unos segundos). None si no se pudo medir.
    """
    grafo = (
        "[0:a]aformat=channel_layouts=mono,asplit=3[a][b][c];"
        "[a]lowpass=f=150,lowpass=f=150,astats=measure_perchannel=none:measure_overall=RMS_level[oa];"
        "[b]highpass=f=150,highpass=f=150,lowpass=f=4000,lowpass=f=4000,"
        "astats=measure_perchannel=none:measure_overall=RMS_level[ob];"
        "[c]highpass=f=4000,highpass=f=4000,astats=measure_perchannel=none:measure_overall=RMS_level[oc]"
    )
    comando = ["ffmpeg", "-hide_banner", "-nostats", "-vn"]
    if recorte_fin_seg is not None:
        comando += ["-to", str(recorte_fin_seg)]
    comando += [
        "-i", str(ruta), "-filter_complex", grafo,
        "-map", "[oa]", "-f", "null", "-",
        "-map", "[ob]", "-f", "null", "-",
        "-map", "[oc]", "-f", "null", "-",
    ]
    resultado = subprocess.run(comando, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    salida = resultado.stderr.decode(errors="ignore")
    # Cada astats escribe su "RMS level dB" con su número de filtro en el
    # grafo; ordenados por ese número quedan graves, medios, agudos.
    niveles: dict[int, float] = {}
    for numero, valor in re.findall(r"Parsed_astats_(\d+) @ [^\]]*\] RMS level dB: (\S+)", salida):
        try:
            niveles[int(numero)] = float(valor)
        except ValueError:
            return None
    if len(niveles) != 3:
        logger.warning("No se pudo medir el balance de graves/agudos — %s", salida[-300:])
        return None
    graves, medios, agudos = (niveles[k] for k in sorted(niveles))
    if not all(math.isfinite(v) for v in (graves, medios, agudos)):
        return None
    return graves - medios, agudos - medios


def _correccion_eq(desvio: float) -> float:
    """Ganancia de estante para un desvío respecto de la referencia (ver EQ_*)."""
    if abs(desvio) <= EQ_TOLERANCIA_DB:
        return 0.0
    return round(max(-EQ_MAX_DB, min(EQ_MAX_DB, -desvio / 2)), 1)


def _filtro_ecualizacion(ruta: Path, recorte_fin_seg: float | None) -> tuple[str | None, str | None]:
    """
    Devuelve (filtro_ffmpeg_o_None, descripción_para_Admin_o_None). La
    descripción dice qué se tocó, p. ej. "graves −1,5 dB, agudos +1,0 dB"
    o "sin cambios", para que Edgar sepa qué escuchar al probar.
    """
    bandas = _medir_bandas(ruta, recorte_fin_seg)
    if bandas is None:
        return None, None
    desvio_graves = bandas[0] - EQ_REF_GRAVES_DB
    desvio_agudos = bandas[1] - EQ_REF_AGUDOS_DB
    # Parte común de los dos desvíos (mismo signo): medios corridos. Si
    # graves y agudos quedan los dos por debajo de la referencia respecto
    # de los medios, sobran medios (y al revés).
    comun = 0.0
    if desvio_graves * desvio_agudos > 0:
        comun = math.copysign(min(abs(desvio_graves), abs(desvio_agudos)), desvio_graves)
    m = _correccion_eq(-comun) if abs(comun) > EQ_TOLERANCIA_DB else 0.0
    if m:
        # La parte común ya quedó a cargo de los medios (con la misma
        # regla de corregir la mitad); los estantes solo ven lo que sobra.
        desvio_graves -= comun
        desvio_agudos -= comun
    g = _correccion_eq(desvio_graves)
    a = _correccion_eq(desvio_agudos)
    logger.info(
        "ecualización: graves %+.1f dB y agudos %+.1f dB respecto de la referencia → graves %+.1f, medios %+.1f, agudos %+.1f",
        bandas[0] - EQ_REF_GRAVES_DB, bandas[1] - EQ_REF_AGUDOS_DB, g, m, a,
    )
    partes = []
    filtros = []
    if g:
        filtros.append(f"bass=g={g}:f={EQ_FRECUENCIA_GRAVES}")
        partes.append(f"graves {g:+.1f} dB".replace(".", ",").replace("-", "−"))
    if m:
        filtros.append(
            f"equalizer=f={EQ_FRECUENCIA_MEDIOS}:t=o:w={EQ_ANCHO_MEDIOS_OCTAVAS}:g={m}"
        )
        partes.append(f"medios {m:+.1f} dB".replace(".", ",").replace("-", "−"))
    if a:
        filtros.append(f"treble=g={a}:f={EQ_FRECUENCIA_AGUDOS}")
        partes.append(f"agudos {a:+.1f} dB".replace(".", ",").replace("-", "−"))
    if not filtros:
        return None, "sin cambios"
    return ",".join(filtros), ", ".join(partes)


def _filtro_ganancia_fija(medicion: dict[str, float], extra_db: float = 0.0) -> tuple[str, float, float]:
    """
    Arma el filtro de ffmpeg de ganancia fija + limitador de picos (ver
    el comentario de LIMITE_MAX_DB). `extra_db` suma ganancia para
    compensar lo que baja el limitador (ver _compensar_limitador).
    Devuelve (filtro, ganancia_db, db_de_limitado_estimados).
    """
    ganancia = LOUDNORM_I - medicion["input_i"] + extra_db
    pico_resultante = medicion["input_tp"] + ganancia
    limitado = pico_resultante - LIMITADOR_TECHO_DB
    if limitado > LIMITE_MAX_DB:
        ganancia -= limitado - LIMITE_MAX_DB
    ganancia = round(ganancia, 2)
    techo = 10 ** (LIMITADOR_TECHO_DB / 20)
    filtro = (
        f"volume={ganancia}dB,"
        f"alimiter=limit={techo:.4f}:attack=5:release={LIMITADOR_RELEASE_MS}:level=false:latency=true"
    )
    return filtro, ganancia, max(0.0, medicion["input_tp"] + ganancia - LIMITADOR_TECHO_DB)


def _compensar_limitador(
    ruta: Path, medicion: dict[str, float], recorte_fin_seg: float | None, prefiltro: str | None = None
) -> tuple[str, float]:
    """
    El limitador, al aplastar picos, baja un poco el volumen total: en
    pruebas, temas que tenían que llegar al objetivo quedaban ~0,9 dB
    abajo. Si el tema va a pasar por el limitador, se mide (solo
    decodificando, sin codificar el MP3) cómo queda con el filtro y se
    corrige la ganancia, hasta 2 veces, siempre dentro del tope
    LIMITE_MAX_DB. Cada dB extra que se suma al limitador rinde menos de
    1 dB de volumen, por eso se corrige un 50% de más en cada vuelta.
    """
    filtro, ganancia, limitado = _filtro_ganancia_fija(medicion)
    if limitado < 0.5:
        return filtro, ganancia
    # Primera estimación (de las pruebas: ~0,3 dB de volumen perdido por
    # cada dB que trabaja el limitador), así casi siempre alcanza con
    # una o dos mediciones.
    extra = round(limitado * 0.3 * 1.5, 2)
    filtro, ganancia, _ = _filtro_ganancia_fija(medicion, extra_db=extra)
    for _ in range(2):
        filtros = ",".join(p for p in (prefiltro, filtro) if p)
        medicion_con_filtro = _medir_ebur128(ruta, recorte_fin_seg, filtros)
        medido = medicion_con_filtro[0] if medicion_con_filtro else None
        if medido is None or not math.isfinite(medido):
            break
        faltante = LOUDNORM_I - medido
        logger.info(
            "transcodificar_a_mp3_320: con ganancia %+.2f dB queda en %.1f LUFS (faltan %.2f dB)",
            ganancia, medido, faltante,
        )
        if abs(faltante) <= 0.25:
            break
        # Si se pasó (la estimación inicial sobró), se baja lo que sobra.
        extra += faltante * 1.5 if faltante > 0 else faltante
        filtro_nuevo, ganancia_nueva, _ = _filtro_ganancia_fija(medicion, extra_db=extra)
        if faltante > 0 and ganancia_nueva <= ganancia + 0.05:
            # Ya está en el tope de limitado: no se puede subir más sin
            # aplastar el tema, queda un poco por debajo del objetivo.
            break
        filtro, ganancia = filtro_nuevo, ganancia_nueva
    return filtro, ganancia


# Medición de volumen con el filtro ebur128 en vez de loudnorm: da los
# mismos dos números que se usan (volumen integrado y pico real) pero
# ffmpeg ocupa la mitad de memoria. loudnorm, aun cuando solo mide,
# remuestrea todo a 192 kHz y en pruebas llegaba a ~108 MB por pasada
# contra ~53 MB de ebur128 (decodificar solo ya son ~50 MB). En el plan
# gratis de Render (512 MB, con el proceso de Python ya ocupando buena
# parte) esa diferencia fue lo que reinició el servidor el 15/12/2026
# mientras se renivelaba el catálogo por tandas.
EBUR128_SIN_SONIDO = -69.9


def _medir_ebur128(
    ruta: Path, recorte_fin_seg: float | None = None, filtros: str | None = None
) -> tuple[float, float] | None:
    """Devuelve (volumen integrado en LUFS, pico real en dBTP), o None si
    no se pudo medir (archivo corrupto o silencioso)."""
    comando = ["ffmpeg", "-nostats", "-vn"]
    if recorte_fin_seg is not None:
        comando += ["-to", str(recorte_fin_seg)]
    comando += [
        "-i", str(ruta),
        "-af", (f"{filtros}," if filtros else "") + "ebur128=peak=true:framelog=quiet",
        "-f", "null", "-",
    ]
    resultado = subprocess.run(comando, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    salida = resultado.stderr.decode(errors="ignore")
    resumen = salida[salida.rfind("Summary:"):] if "Summary:" in salida else ""
    i = re.search(r"\bI:\s+(-?[\d.]+|-?inf)\s+LUFS", resumen)
    pico = re.search(r"\bPeak:\s+(-?[\d.]+|-?inf)\s+dBFS", resumen)
    if not i or not pico:
        logger.warning("No se pudo medir el volumen del audio (ebur128 sin resumen) — %s", salida[-300:])
        return None
    try:
        valor_i, valor_pico = float(i.group(1)), float(pico.group(1))
    except ValueError:
        return None
    if not (math.isfinite(valor_i) and math.isfinite(valor_pico)) or valor_i <= EBUR128_SIN_SONIDO:
        logger.warning("Medición de volumen no numérica (tema silencioso o muy corto) — I=%s pico=%s", valor_i, valor_pico)
        return None
    return valor_i, valor_pico


def _medir_loudness(
    ruta: Path, recorte_fin_seg: float | None = None, prefiltro: str | None = None
) -> dict[str, float] | None:
    """
    Primera pasada de ffmpeg (solo mide, no genera ningún archivo): mide
    con ebur128 (ver _medir_ebur128) la sonoridad real del tema
    (input_i) y su pico real (input_tp). Con esos datos, la
    segunda pasada (más abajo) puede aplicar un ajuste LINEAL de
    ganancia en vez de la compresión dinámica que aplicaría loudnorm a
    ciegas con una sola pasada — un solo corrimiento de volumen prolijo,
    sin tocarle la dinámica al tema.

    `recorte_fin_seg`, si viene, mide solo hasta ese punto (ver el mismo
    parámetro en transcodificar_a_mp3_320): así la medición no se ve
    afectada por el silencio final que se va a recortar en la segunda
    pasada — si se midiera el archivo ENTERO (silencio incluido) el
    volumen "medido" saldría levemente distinto al del audio que
    realmente va a quedar.

    Devuelve None si no se pudo medir (archivo corrupto, completamente
    silencioso, etc.) — quien llama debe degradar con gracia a "no
    normalizar" en vez de romper la subida por esto.
    """
    medicion = _medir_ebur128(ruta, recorte_fin_seg, prefiltro)
    if medicion is None:
        return None
    return {"input_i": medicion[0], "input_tp": medicion[1]}


# Por encima de esto (en la práctica, mezclas/megamixes) se EXCLUYE
# directamente el nivelado de volumen — ni se mide ni se aplica el
# filtro loudnorm, ver el porqué en el docstring de abajo. 25 min deja
# cómodo cualquier tema/remix normal (lo habitual son 3-10 min) y corta
# bien por debajo del megamix de 64 min que ya había tirado abajo este
# mismo proceso por memoria en el pasado (ver _memoria_mb).
NIVELADO_DURACION_MAX_SEG = 25 * 60


def transcodificar_a_mp3_320(
    ruta_entrada: Path, ruta_salida: Path, recorte_fin_seg: float | None = None, info: dict | None = None
) -> tuple[Path, str | None, bool]:
    """
    Convierte cualquier audio soportado por ffmpeg a MP3 CBR 320kbps,
    nivelando de paso el volumen a un estándar común (ver LOUDNORM_* acá
    arriba), leyendo desde `ruta_entrada` y escribiendo en `ruta_salida`
    (ambas ya en disco — nunca se cargan los bytes del audio en memoria
    de Python). Devuelve (ruta_resultante, advertencia_o_None, nivelado).

    `recorte_fin_seg`, si viene, descarta todo lo que esté DESPUÉS de ese
    punto (en segundos, sobre el audio original) — pensado para el
    recorte de silencio final que agrega Admin (ver EditorRecorteSilencio
    en el frontend y /tracks/{id}/recortar-silencio acá abajo): el
    recorte se aplica acá, en la MISMA pasada de ffmpeg que ya hacía la
    conversión, así que el resto del pipeline (duración, BPM, tonalidad,
    peaks) trabaja solo sobre el audio ya recortado sin ningún paso
    extra. Se pasa como "-to" ANTES de "-i" (opción de lectura: le dice a
    ffmpeg que deje de leer el archivo de entrada en ese punto) — mucho
    más rápido que recortar después de decodificar, y de sobra preciso
    para esto (no hace falta exactitud de muestra, es solo para sacar
    silencio).

    `nivelado` (bool) dice si el nivelado de volumen se pudo aplicar de
    verdad — lo usa /tracks/confirm para guardar tracks.loudness_lufs
    (ver sql/023_nivelado_volumen.sql) solo cuando corresponde.

    Si ffmpeg no está disponible, deja `ruta_entrada` tal cual (sin
    convertir, nivelar NI recortar) y avisa — para no romper el flujo en
    un entorno sin ffmpeg. Si ffmpeg sí está pero no se pudo medir el
    volumen (ver _medir_loudness: archivo corrupto o silencioso), se
    sigue convirtiendo a MP3 320 igual que antes, simplemente sin el
    nivelado — tampoco es motivo para romper la subida.

    Para archivos largos (> NIVELADO_DURACION_MAX_SEG DESPUÉS de aplicar
    el recorte, si lo hay — en la práctica mezclas/megamixes) se EXCLUYE
    directo el nivelado de volumen: ni se mide ni se aplica el filtro
    loudnorm, el archivo se transcodifica a MP3 320 tal cual viene (más
    el recorte, si se pidió uno). Antes (ver historial en git) estos
    archivos igual pasaban por loudnorm en modo "dinámico" de una sola
    pasada (sin medición previa) — pero esa pasada del filtro sobre el
    audio ENTERO de una mezcla larga era justo el tipo de trabajo que,
    sumado al resto del pipeline, mantenía inflada la memoria del
    proceso en producción (ver audio.liberar_memoria_al_sistema y los
    logs reales de Render que lo confirmaron). Para una mezcla de DJ de
    larga duración, que ya suele traer su propio volumen bastante parejo
    de principio a fin, no vale la pena ese costo — se devuelve
    nivelado=False (no se tocó el volumen) con un aviso explicando por
    qué, en vez de aplicar una corrección parcial.
    """
    if not _hay_herramienta("ffmpeg"):
        aviso = "ffmpeg no está instalado en este servidor — se subió el archivo sin convertir a MP3 320."
        logger.warning(aviso)
        return ruta_entrada, aviso, False

    duracion = obtener_duracion_seg(ruta_entrada)
    # La duración "efectiva" (post-recorte) es la que importa para decidir
    # si corresponde excluir el nivelado — si alguien recorta un archivo
    # de 26 minutos a 20, ya no tiene sentido tratarlo como "mezcla larga".
    duracion_efectiva = duracion
    if duracion_efectiva is not None and recorte_fin_seg is not None:
        duracion_efectiva = min(duracion_efectiva, recorte_fin_seg)
    excluir_nivelado = duracion_efectiva is not None and duracion_efectiva > NIVELADO_DURACION_MAX_SEG

    aviso = None
    medicion = None
    if excluir_nivelado:
        aviso = (
            f"Archivo de más de {NIVELADO_DURACION_MAX_SEG // 60} minutos (mezcla/megamix) — "
            "se subió sin nivelar el volumen a propósito, para no sumarle esa pasada extra al servidor."
        )
        logger.info("transcodificar_a_mp3_320: %s (%ss) — %s", aviso, duracion, _memoria_mb())
    filtro_eq = None
    if not excluir_nivelado:
        # Ecualización leve (ver EQ_*): se decide primero, así el volumen
        # se mide sobre el audio ya ecualizado. `info`, si viene, recibe la
        # descripción para mostrarla en Admin.
        filtro_eq, descripcion_eq = _filtro_ecualizacion(ruta_entrada, recorte_fin_seg)
        if info is not None:
            info["ecualizacion"] = descripcion_eq
        medicion = _medir_loudness(ruta_entrada, recorte_fin_seg=recorte_fin_seg, prefiltro=filtro_eq)
        logger.info("transcodificar_a_mp3_320: medición de volumen lista — %s", _memoria_mb())

    # Solo se toca el volumen con una medición válida: ganancia fija +
    # limitador de picos (ver _filtro_ganancia_fija). Sin medición
    # (silencioso/corrupto) se convierte tal cual, sin nivelar — antes
    # caía a loudnorm dinámico a ciegas, que es justo lo que hacía subir
    # y bajar el volumen dentro del tema.
    filtro_audio = None
    if not excluir_nivelado and medicion:
        filtro_audio, ganancia = _compensar_limitador(ruta_entrada, medicion, recorte_fin_seg, prefiltro=filtro_eq)
        if filtro_eq:
            filtro_audio = f"{filtro_eq},{filtro_audio}"
        logger.info(
            "transcodificar_a_mp3_320: volumen medido %.1f LUFS (pico %.1f dBTP) → ganancia fija %+.2f dB",
            medicion["input_i"], medicion["input_tp"], ganancia,
        )

    comando = ["ffmpeg", "-y"]
    if recorte_fin_seg is not None:
        comando += ["-to", str(recorte_fin_seg)]
    comando += ["-i", str(ruta_entrada)]
    if filtro_audio:
        comando += ["-af", filtro_audio]
    comando += [
        "-codec:a", "libmp3lame", "-b:a", "320k",
        # "-codec:v copy" conserva la carátula embebida (si el archivo
        # original trae una) como "attached_pic" en el MP3 de salida,
        # para poder extraerla después con extraer_caratula(). Si no hay
        # stream de video, ffmpeg simplemente ignora el flag — no rompe
        # nada.
        "-codec:v", "copy", "-id3v2_version", "3",
        str(ruta_salida),
    ]

    resultado = subprocess.run(
        comando,
        # El audio convertido va directo al archivo (ruta_salida) — ffmpeg
        # no escribe nada útil en stdout acá, así que no hace falta
        # bufferearlo (stdout=DEVNULL). stderr sí se guarda: es lo único
        # que tenemos para el mensaje de error si la conversión falla.
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    if resultado.returncode != 0 or not ruta_salida.exists():
        raise RuntimeError(
            f"No se pudo convertir el audio a MP3 320kbps: {resultado.stderr.decode(errors='ignore')[-500:]}"
        )
    # nivelado=True solo cuando el filtro loudnorm corrió de verdad con
    # una medición válida — False tanto cuando se excluyó a propósito
    # (archivo largo) como cuando _medir_loudness falló por el audio en
    # sí (silencioso/corrupto). Ver el docstring de `aviso` arriba para
    # distinguir ambos casos de False.
    nivelado = bool(medicion)
    logger.info("transcodificar_a_mp3_320: listo (nivelado=%s) — %s", nivelado, _memoria_mb())
    return ruta_salida, aviso, nivelado


def obtener_duracion_seg(ruta_mp3: Path) -> int | None:
    """Duración en segundos usando ffprobe. None si no se puede calcular."""
    if not _hay_herramienta("ffprobe"):
        return None

    resultado = subprocess.run(
        [
            "ffprobe", "-v", "quiet", "-print_format", "json",
            "-show_format", str(ruta_mp3),
        ],
        capture_output=True,
    )
    if resultado.returncode != 0:
        return None
    try:
        data = json.loads(resultado.stdout)
        return round(float(data["format"]["duration"]))
    except (KeyError, ValueError, json.JSONDecodeError):
        return None


BPM_SEGMENTO_SEG = 25  # cuánto audio se analiza en cada uno de los 3 puntos
BPM_TOLERANCIA = 3.0  # diferencia máxima entre dos lecturas para contarlas como "la misma"
BPM_DURACION_MINIMA_PARA_3_PUNTOS = 15  # por debajo de esto, un solo punto alcanza


def _extraer_segmento_wav(ruta_mp3: Path, offset_seg: float, duracion_seg: float) -> bytes | None:
    """
    Extrae un segmento de audio y lo devuelve ya decodificado como WAV
    (PCM), usando ffmpeg directo en vez de dejar que librosa/soundfile
    decodifiquen el MP3. En Windows, el build de libsndfile que usa
    `soundfile` es poco confiable con MP3 real (tira LibsndfileError
    "System error" incluso con archivos válidos); WAV en cambio no tiene
    ninguna ambigüedad de formato y siempre se puede leer.
    """
    resultado = subprocess.run(
        [
            "ffmpeg", "-y",
            "-ss", str(max(offset_seg, 0.0)), "-t", str(duracion_seg),
            "-i", str(ruta_mp3),
            "-ar", "22050", "-ac", "1", "-f", "wav", "pipe:1",
        ],
        capture_output=True,
    )
    if resultado.returncode != 0 or not resultado.stdout:
        logger.warning(
            "ffmpeg no pudo extraer el segmento en offset %.1fs: %s",
            offset_seg, resultado.stderr.decode(errors="ignore")[-300:],
        )
        return None
    return resultado.stdout


def _tempo_en(
    ruta: Path,
    offset_seg: float,
    rango: tuple[float, float] | None = None,
    razones: tuple[float, ...] | None = None,
) -> float | None:
    """
    Una sola lectura de tempo, arrancando en offset_seg. Con `rango`
    (bpm mínimo, máximo) el tempo se busca solo dentro de ese rango, como
    el "BPM Range" de Serato (ver rango_bpm_de_genero).
    """
    import librosa

    try:
        wav_bytes = _extraer_segmento_wav(ruta, offset_seg, BPM_SEGMENTO_SEG)
        if not wav_bytes:
            return None
        y, sr = librosa.load(io.BytesIO(wav_bytes), sr=22050, mono=True)
        if y.size == 0:
            return None
        prior = None
        if rango and not razones:
            from scipy import stats

            prior = stats.uniform(rango[0], rango[1] - rango[0])
        tempo, golpes = librosa.beat.beat_track(y=y, sr=sr, units="time", prior=prior)
        bpm = float(tempo[0]) if hasattr(tempo, "__len__") else float(tempo)
        # El tempo que devuelve librosa sale de una grilla fija (con 22050 Hz
        # y saltos de 512 muestras solo puede dar 99,4 / 103,4 / 129,2...,
        # nunca 100 ni 128). Se afina con los tiempos reales de los golpes,
        # que ya vienen calculados: no cuesta memoria ni tiempo extra.
        afinado = _afinar_tempo(golpes, bpm)
        bpm = afinado if afinado is not None else bpm
        if rango and razones and not (rango[0] <= bpm <= rango[1]):
            razon = next((r for r in razones if rango[0] <= bpm * r <= rango[1]), None)
            if razon is not None:
                objetivo = bpm * razon
                _, golpes2 = librosa.beat.beat_track(y=y, sr=sr, units="time", bpm=objetivo)
                afinado2 = _afinar_tempo(golpes2, objetivo)
                bpm = afinado2 if afinado2 is not None else objetivo
        return round(bpm, 2)
    except Exception:
        logger.exception("Falló la detección de BPM en offset %.1fs", offset_seg)
        return None


def _afinar_tempo(golpes_seg, tempo_grueso: float) -> float | None:
    """
    Tempo preciso a partir de los tiempos de los golpes (en segundos):
    recta de "número de golpe" contra "tiempo" (regresión lineal), cuya
    pendiente es la duración exacta de un golpe. Tolera golpes salteados
    y descarta los que se corren más de 10% del intervalo típico.
    Devuelve None si hay pocos golpes o si el resultado se aleja más de
    6% del tempo de librosa (así nunca cambia la "octava": un tema que
    librosa lee a la mitad o al doble sigue igual que antes).
    """
    import numpy as np

    golpes = np.asarray(golpes_seg, dtype=float)
    if golpes.size < 8:
        return None
    intervalos = np.diff(golpes)
    tipico = float(np.median(intervalos))
    if tipico <= 0:
        return None
    pasos = np.maximum(1, np.round(intervalos / tipico)).astype(int)
    indices = np.concatenate([[0], np.cumsum(pasos)])
    validos = np.concatenate([[True], np.abs(intervalos / pasos - tipico) < 0.1 * tipico])
    if validos.sum() < 8:
        return None
    pendiente, _ = np.polyfit(indices[validos], golpes[validos], 1)
    if pendiente <= 0:
        return None
    bpm = 60.0 / float(pendiente)
    if abs(bpm - tempo_grueso) > 0.06 * tempo_grueso:
        return None
    return bpm


# Rango de BPM por género, igual que el "BPM Range" de Serato: en el
# cuarteto el acento 3+3+2 (tresillo) hace que el medidor lea 2/3 del
# tempo real (150 → 100) o la mitad (158 → 79). Edgar (23/12/2026): los
# cuartetos van de 130 a 160. Con el rango, el tempo se busca solo ahí.
# En el Rkt pasa algo parecido con el dembow (caja en 3+3+2 semicorcheas):
# se lee 4/3 del tempo (92 → 123, 102 → 136). Edgar (24/12/2026): el Rkt va
# de 85 a 105 (lo corrigió él mismo).
#
# Dos formas de usar el rango:
#  - cuarteto: el tempo se busca solo dentro del rango (prior de librosa).
#  - rkt: con el rango solo, el dembow igual engañaba al medidor (100 → 81
#    en las pruebas). Se mide libre y, si cae afuera, se prueba la lectura
#    por las razones típicas del error en ese orden (3/4 primero: 134 →
#    100) y se vuelve a marcar el pulso con ese tempo para afinarlo.
RANGOS_BPM_GENERO = {"cuarteto": (120.0, 180.0), "rkt": (85.0, 105.0)}
RAZONES_BPM_GENERO = {"rkt": (0.75, 0.5, 2.0 / 3.0, 1.5, 2.0)}


def bpm_fuera_de_rango(bpm: float | None, genero: str | None) -> bool:
    """True si el género tiene rango y este BPM cae afuera (hay que volver a medir)."""
    rango = rango_bpm_de_genero(genero)
    return bool(rango and bpm and not (rango[0] <= bpm <= rango[1]))


def _razones_de_genero(genero: str | None) -> tuple[float, ...] | None:
    if not genero:
        return None
    nombre = genero.lower()
    for clave, razones in RAZONES_BPM_GENERO.items():
        if clave in nombre:
            return razones
    return None


def rango_bpm_de_genero(genero: str | None) -> tuple[float, float] | None:
    """Cuarteto, Cuarteto Clásico, Cuarteto Remix... → rango del cuarteto."""
    if not genero:
        return None
    nombre = genero.lower()
    for clave, rango in RANGOS_BPM_GENERO.items():
        if clave in nombre:
            return rango
    return None


def detectar_bpm(
    ruta_mp3: Path, duracion_seg: int | None = None, genero: str | None = None
) -> float | None:
    """
    Estima el BPM tomando 3 lecturas — a los 25%, 50% y 75% de la duración
    del tema — y se queda con la que se repite entre las tres. Una sola
    lectura (sobre todo si es solo del intro) es propensa al "error de
    octava": confundir el doble o la mitad del tempo real, algo muy común
    en géneros con acento marcado en el contratiempo (cuarteto, por
    ejemplo, suele leerse a la mitad). Si las tres lecturas no coinciden,
    devuelve la mediana como mejor estimación disponible.

    `duracion_seg` es opcional — si ya se calculó antes (ver analizar_track),
    pasarlo evita correr ffprobe dos veces. Devuelve None si librosa o
    ffmpeg no están disponibles, o no se pudo leer nada del archivo.
    """
    try:
        import librosa  # noqa: F401  (solo para el ImportError temprano)
    except ImportError:
        return None

    if not _hay_herramienta("ffmpeg"):
        return None

    total = duracion_seg if duracion_seg is not None else obtener_duracion_seg(ruta_mp3)
    if not total or total < BPM_DURACION_MINIMA_PARA_3_PUNTOS:
        puntos = [0.0]
    else:
        puntos = [total * 0.25, total * 0.50, total * 0.75]

    rango = rango_bpm_de_genero(genero)
    razones = _razones_de_genero(genero)
    lecturas = [b for b in (_tempo_en(ruta_mp3, p, rango, razones) for p in puntos) if b is not None]

    if not lecturas:
        return None
    bpm = lecturas[0] if len(lecturas) == 1 else _mejor_lectura(lecturas)
    return redondear_bpm(bpm)


BPM_AJUSTE_A_ENTERO = 0.2  # a menos de esto de un entero, se toma el entero


def redondear_bpm(bpm: float) -> float:
    """
    Como lo muestran Serato y Virtual DJ: miden el tempo fino con la grilla
    de golpes y muestran un decimal. Los temas hechos en computadora tienen
    BPM entero (100,0), así que si la medición cae muy cerca de un entero
    (99,9 / 100,1) se guarda el entero; si no (temas en vivo, que se
    aceleran o frenan), queda con un decimal (99,7).
    """
    entero = round(bpm)
    if abs(bpm - entero) <= BPM_AJUSTE_A_ENTERO:
        return float(entero)
    return round(bpm, 1)


def _mejor_lectura(lecturas: list[float]) -> float:
    grupos: list[list[float]] = []
    for valor in lecturas:
        grupo = next((g for g in grupos if abs(g[0] - valor) <= BPM_TOLERANCIA), None)
        if grupo is not None:
            grupo.append(valor)
        else:
            grupos.append([valor])

    mas_repetido = max(grupos, key=len)
    if len(mas_repetido) >= 2:
        return round(sum(mas_repetido) / len(mas_repetido), 2)

    # Las 3 lecturas difieren entre sí (no hay mayoría): la mediana es la
    # mejor estimación disponible sin inclinarse a ningún lado.
    ordenadas = sorted(lecturas)
    return ordenadas[len(ordenadas) // 2]


KEY_SEGMENTO_SEG = 90  # cuánto del medio del tema se analiza para la tonalidad

# Perfiles de Krumhansl-Schmuckler: fuerza típica de cada nota de la
# escala (empezando en la tónica) para mayor y para menor. Método
# clásico de detección de tonalidad por correlación de cromas.
_PERFIL_MAYOR = [6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88]
_PERFIL_MENOR = [6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17]

# Nota tónica (0=Do, 1=Do#, 2=Re, ... 11=Si) -> código Camelot, según la
# rueda estándar (Mixed In Key / Rekordbox / Serato).
_CAMELOT_MAYOR = {
    0: "8B", 1: "3B", 2: "10B", 3: "5B", 4: "12B", 5: "7B",
    6: "2B", 7: "9B", 8: "4B", 9: "11B", 10: "6B", 11: "1B",
}
_CAMELOT_MENOR = {
    9: "8A", 4: "9A", 11: "10A", 6: "11A", 1: "12A", 8: "1A",
    3: "2A", 10: "3A", 5: "4A", 0: "5A", 7: "6A", 2: "7A",
}


def detectar_key(ruta_mp3: Path, duracion_seg: int | None = None) -> str | None:
    """
    Estima la tonalidad en notación Camelot (p.ej. "8A", "5B") con el
    método de Krumhansl-Schmuckler: promedia la energía de cada nota
    (croma) en un segmento del medio del tema — evita el principio/final,
    más propensos a silencios o intros sin tonalidad clara — y la
    correlaciona contra los 24 perfiles posibles (12 tónicas x
    mayor/menor), quedándose con el que mejor correlaciona.

    A diferencia del BPM, acá no hace falta votación por puntos: con un
    segmento largo del medio del tema alcanza para una estimación
    estable. No es infalible — mayor y su relativo menor comparten las
    mismas notas, así que a veces puede confundir uno con el otro — pero
    da un punto de partida razonable, siempre editable a mano.

    `duracion_seg` es opcional (evita correr ffprobe de nuevo si ya se
    calculó antes). Devuelve None si falta librosa/ffmpeg o no se pudo
    leer nada del archivo.
    """
    try:
        import librosa
        import numpy as np
    except ImportError:
        return None

    if not _hay_herramienta("ffmpeg"):
        return None

    total = duracion_seg if duracion_seg is not None else obtener_duracion_seg(ruta_mp3)
    duracion_analisis = min(KEY_SEGMENTO_SEG, total) if total else KEY_SEGMENTO_SEG
    offset = max(0.0, (total - duracion_analisis) / 2) if total else 0.0

    wav_bytes = _extraer_segmento_wav(ruta_mp3, offset, duracion_analisis)
    if not wav_bytes:
        return None

    try:
        y, sr = librosa.load(io.BytesIO(wav_bytes), sr=22050, mono=True)
        if y.size == 0:
            return None
        chroma = librosa.feature.chroma_cqt(y=y, sr=sr)
        perfil_detectado = chroma.mean(axis=1)
    except Exception:
        logger.exception("Falló la detección de tonalidad")
        return None

    perfil_mayor = np.array(_PERFIL_MAYOR)
    perfil_menor = np.array(_PERFIL_MENOR)

    mejor_corr = -2.0
    mejor_camelot: str | None = None
    for tonica in range(12):
        corr_mayor = float(np.corrcoef(perfil_detectado, np.roll(perfil_mayor, tonica))[0, 1])
        corr_menor = float(np.corrcoef(perfil_detectado, np.roll(perfil_menor, tonica))[0, 1])
        if corr_mayor > mejor_corr:
            mejor_corr = corr_mayor
            mejor_camelot = _CAMELOT_MAYOR[tonica]
        if corr_menor > mejor_corr:
            mejor_corr = corr_menor
            mejor_camelot = _CAMELOT_MENOR[tonica]

    return mejor_camelot


PEAKS_CANTIDAD_PUNTOS = 1200  # fijo sin importar la duración — alcanza para que se vea prolijo en cualquier ancho
PEAKS_SAMPLE_RATE = 4000  # bajísimo a propósito: solo hace falta la ENVOLVENTE de volumen, no la señal real


def calcular_peaks(ruta_mp3: Path) -> list[float] | None:
    """
    Calcula una "huella" simplificada del volumen de TODO el tema — el
    pico de amplitud en cada uno de PEAKS_CANTIDAD_PUNTOS tramos iguales
    — para que el player pueda dibujar la onda y arrancar a reproducir
    SIN tener que bajar y decodificar el archivo entero primero (eso es
    lo que hace wavesurfer.js por su cuenta si no le pasamos esto — ver
    Fetcher.fetchBlob/Decoder.decode en loadAudio(), en su código fuente:
    solo se saltea ese paso si se le pasa channelData ya calculado).

    A diferencia de detectar_bpm/detectar_key (que miran nada más un
    segmento corto), ACÁ sí hace falta recorrer el tema entero — es la
    envolvente de TODO el audio. Para no repetir el golpe de memoria de
    decodificar el archivo completo (ver nota de memoria al principio de
    este archivo), NO se usa librosa.load (decodifica a float32 a
    22050Hz — pesado para sesiones largas, y encima dispara el import
    pesado de numba) sino ffmpeg derecho a una resolución bajísima
    (4000Hz, mono, 16 bits): alcanza de sobra para una envolvente de
    volumen, no hace falta fidelidad de audio real. Una sesión de 1 hora
    a esa resolución pesa ~29MB mientras se calcula esto — bien lejos
    del límite de 512MB del plan gratis de Render.

    Devuelve una lista de ~1200 floats entre 0 y 1 (redondeados a 3
    decimales, para no inflar de más el JSON que se guarda — con esto
    cada track pesa unos 4-10KB en la columna `peaks` de la tabla
    tracks), o None si falta ffmpeg/numpy o no se pudo leer nada.
    """
    try:
        import numpy as np
    except ImportError:
        return None
    if not _hay_herramienta("ffmpeg"):
        return None

    resultado = subprocess.run(
        [
            "ffmpeg", "-y", "-i", str(ruta_mp3),
            "-ar", str(PEAKS_SAMPLE_RATE), "-ac", "1", "-f", "s16le", "pipe:1",
        ],
        capture_output=True,
    )
    if resultado.returncode != 0 or not resultado.stdout:
        logger.warning(
            "ffmpeg no pudo decodificar el audio para calcular los peaks: %s",
            resultado.stderr.decode(errors="ignore")[-300:],
        )
        return None

    try:
        # Antes esto hacía .astype(np.float32) sobre el array ENTERO antes
        # de recortarlo en tramos — para una sesión larga eso duplicaba en
        # memoria el buffer completo (int16 + la copia float32 del mismo
        # tamaño), encima de todo lo demás que ya está en juego en esta
        # misma request (ver /tracks/confirm). Dejando `muestras` como
        # vista int16 (sin copiar) y convirtiendo recién cada tramo chico
        # al sacarle el máximo, el costo extra queda acotado al tamaño de
        # UN tramo (acá, ~1/1200 del archivo) en vez de al archivo entero.
        muestras = np.frombuffer(resultado.stdout, dtype="<i2")
        if muestras.size == 0:
            return None

        cantidad = min(PEAKS_CANTIDAD_PUNTOS, muestras.size)
        bordes = np.linspace(0, muestras.size, cantidad + 1, dtype=np.int64)
        picos = [
            float(np.abs(muestras[bordes[i]:bordes[i + 1]]).max()) / 32768.0
            if bordes[i + 1] > bordes[i]
            else 0.0
            for i in range(cantidad)
        ]
        return [round(p, 3) for p in picos]
    except Exception:
        logger.exception("Falló el cálculo de peaks del waveform")
        return None


def calcular_fingerprint(ruta_mp3: Path) -> str | None:
    """
    Fingerprint de Chromaprint (fpcalc) para detectar el mismo audio
    subido con otro nombre/metadata. None si fpcalc no está disponible.
    """
    if not _hay_herramienta("fpcalc"):
        return None

    resultado = subprocess.run(
        ["fpcalc", "-json", str(ruta_mp3)],
        capture_output=True,
    )
    if resultado.returncode != 0:
        return None
    try:
        data = json.loads(resultado.stdout)
        return data.get("fingerprint")
    except json.JSONDecodeError:
        return None


def extraer_caratula(ruta_mp3: Path) -> tuple[bytes, str] | None:
    """
    Extrae la carátula embebida (tag ID3 APIC) del MP3, si el archivo
    original traía una. Devuelve (bytes_de_la_imagen, extension) o
    None si no hay carátula, o si falta la librería mutagen.
    """
    try:
        from mutagen.id3 import APIC
        from mutagen.mp3 import MP3
    except ImportError:
        logger.warning("mutagen no está instalado — no se puede extraer la carátula embebida.")
        return None

    try:
        tags = MP3(ruta_mp3).tags
    except Exception:
        return None
    if not tags:
        return None
    for tag in tags.values():
        if isinstance(tag, APIC):
            mime = (tag.mime or "").lower()
            extension = "png" if "png" in mime else "jpg"
            return bytes(tag.data), extension
    return None


# Ruta fija dentro de la imagen de Docker — ver app/assets/portada_generica.png
# (renderizada desde public/portada-generica.svg del frontend; si ese SVG
# cambia de diseño, hay que volver a renderizar y pisar este PNG a mano,
# no se regeneran solos porque viven en repos separados).
_RUTA_CARATULA_GENERICA = Path(__file__).parent / "assets" / "portada_generica.png"


def fijar_caratula_generica(ruta_mp3: Path) -> None:
    """
    Reemplaza (o agrega) la carátula embebida (tag ID3 APIC) de un MP3
    por la portada genérica de PLAYLIST, sacando cualquier carátula que
    trajera el archivo original.

    Se usa en /tracks/confirm cuando el usuario elige NO mantener la
    carátula original (usar_caratula_original=False) — antes esa
    elección solo cambiaba lo que se ve en el catálogo web
    (tracks.portada_url), pero el archivo que se descarga seguía
    trayendo tal cual la carátula vieja (a veces de otro servicio, mala
    calidad), lo cual no coincidía con lo elegido al subir. Se hace
    UNA sola vez acá, antes de subir el archivo a R2 — no en cada
    descarga — para no sumarle trabajo al servidor gratuito de Render
    por cada bajada (mismo motivo que zip_utils ya no arma ZIPs en el
    backend, ver el comentario grande ahí).

    Si algo falla (mutagen ausente, archivo raro) no tira excepción:
    loguea y deja el archivo tal cual estaba — quien llama decide si
    eso alcanza para no romper la subida (ver tracks.py, mismo patrón
    que duplicados/carátula más arriba).
    """
    try:
        from mutagen.id3 import APIC, ID3
        from mutagen.mp3 import MP3
    except ImportError:
        logger.warning("mutagen no está instalado — no se puede fijar la carátula genérica.")
        return

    try:
        imagen_bytes = _RUTA_CARATULA_GENERICA.read_bytes()
    except OSError:
        logger.exception("No se encontró %s — no se pudo fijar la carátula genérica.", _RUTA_CARATULA_GENERICA)
        return

    try:
        audio_tags = MP3(ruta_mp3, ID3=ID3)
        if audio_tags.tags is None:
            audio_tags.add_tags()
        audio_tags.tags.delall("APIC")  # saca cualquier carátula vieja (puede haber más de una)
        audio_tags.tags.add(
            APIC(
                encoding=3,  # UTF-8
                mime="image/png",
                type=3,  # "Cover (front)"
                desc="Cover",
                data=imagen_bytes,
            )
        )
        audio_tags.save(ruta_mp3, v2_version=3)
    except Exception:
        logger.exception("No se pudo fijar la carátula genérica en %s", ruta_mp3)


def analizar_track(ruta_mp3: Path, genero: str | None = None) -> dict:
    """
    Corre duración + BPM + tonalidad + fingerprint de una. Pensado para
    /tracks/analyze. Logueado paso a paso a propósito: con el plan
    gratuito de Render (512MB) un megamix grande (58MB/64min) tiró abajo
    el proceso justo durante este análisis sin que ninguno de estos pasos
    pareciera, por su cuenta, capaz de explicarlo del todo — con el pico
    de memoria logueado en cada paso, si se repite va a quedar clarísimo
    cuál fue en vez de tener que adivinar de nuevo.
    """
    logger.info("analizar_track: inicio — %s", _memoria_mb())
    duracion = obtener_duracion_seg(ruta_mp3)
    logger.info("analizar_track: duración=%ss — %s", duracion, _memoria_mb())
    bpm = detectar_bpm(ruta_mp3, duracion_seg=duracion, genero=genero)
    logger.info("analizar_track: bpm=%s — %s", bpm, _memoria_mb())
    key = detectar_key(ruta_mp3, duracion_seg=duracion)
    logger.info("analizar_track: key=%s — %s", key, _memoria_mb())
    fingerprint = calcular_fingerprint(ruta_mp3)
    logger.info("analizar_track: fingerprint listo — %s", _memoria_mb())
    return {
        "duracion_seg": duracion,
        "bpm_detectado": bpm,
        "key_detectada": key,
        "fingerprint": fingerprint,
    }
