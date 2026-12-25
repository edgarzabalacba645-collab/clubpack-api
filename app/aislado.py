"""
Correr trabajo pesado de audio (ffmpeg + librosa: convertir, nivelar,
BPM/tonalidad, onda) en un PROCESO APARTE que se cierra al terminar.

Por qué (22/12/2026): en el plan gratis de Render (512MB) el servidor se
reinició por memoria a mitad de una tanda de WAV grandes desde Drive. No
hay una fuga que crezca con cada tema: con el PRIMER tema después de cada
arranque la memoria del proceso sube ~60MB (cachés de librosa/numba y la
"arena" de memoria del hilo) y ya no baja nunca, y lo que sí se suelta
queda fragmentado. Haciendo el trabajo en un proceso hijo creado con fork
(arranca al instante con librosa ya cargada, compartiendo la memoria del
padre sin copiarla), todo lo que el hijo reserva se devuelve entero al
sistema cuando termina: el servidor vuelve siempre a su memoria base.
Bonus: si algún tema raro igual se pasa de memoria, el sistema mata al
hijo (el proceso más grande) y no al servidor.

Uso: aislado.correr(funcion, *args, **kwargs) → lo que devuelva funcion.
Las excepciones del hijo se vuelven a lanzar en el padre con el mismo
tipo cuando se puede (RuntimeError, ValueError...). Si el hijo muere sin
contestar (memoria, señal) o tarda más de `timeout_seg`, lanza
TrabajoAisladoFallo. Si este sistema no permite fork (Windows, macOS en
algunos casos), corre la función en el mismo proceso, como antes.

Lo que devuelve la función tiene que poder "picklearse" (dicts, listas,
números, strings, Path, bytes) y conviene que sea chico: bytes grandes
(p.ej. una carátula) mejor escribirlos a un archivo en el tmp y devolver
la ruta.
"""
from __future__ import annotations

import logging
import multiprocessing
import os
import pickle
import sys
import traceback

logger = logging.getLogger(__name__)

TIMEOUT_DEFAULT_SEG = 20 * 60
# Tope de memoria del proceso aparte (25/12/2026): cuánto más que el padre
# puede reservar. Si un tema raro pide más, falla con MemoryError ADENTRO
# del proceso aparte (el tema queda con error y la tanda sigue) en vez de
# que Render reinicie el servidor entero por pasarse de 512MB. Probado:
# temas de 20 minutos y WAV de 100MB entran con 160MB de margen.
TOPE_MB_DEFAULT = int(os.environ.get("AISLADO_TOPE_MB", "180"))


class TrabajoAisladoFallo(RuntimeError):
    """El proceso aparte murió sin terminar o se pasó de tiempo."""


def _puede_fork() -> bool:
    return os.name == "posix" and "fork" in multiprocessing.get_all_start_methods()


def _poner_tope(tope_mb: int | None) -> None:
    """Limita la memoria de datos (RLIMIT_DATA) de este proceso a la que ya
    tiene más `tope_mb`. ffmpeg, que arranca de este proceso, hereda el
    mismo tope (le sobra: usa ~60MB). Si no se puede, sigue sin tope."""
    if not tope_mb:
        return
    if not getattr(sys.modules.get("app.audio"), "LIBROSA_PRECALENTADA", False):
        # El padre no precalentó librosa (p.ej. si falló al arrancar): el
        # proceso aparte la tiene que cargar y compilar entera y el tope
        # haría fallar temas normales. Sin tope, como antes.
        return
    try:
        import resource
        with open("/proc/self/status") as f:
            datos = next(int(l.split()[1]) * 1024 for l in f if l.startswith("VmData:"))
        _, maximo = resource.getrlimit(resource.RLIMIT_DATA)
        tope = datos + tope_mb * 1024 * 1024
        if maximo != resource.RLIM_INFINITY:
            tope = min(tope, maximo)
        resource.setrlimit(resource.RLIMIT_DATA, (tope, maximo))
    except Exception:
        pass


def _hijo(conexion, funcion, args, kwargs, tope_mb=None):
    _poner_tope(tope_mb)
    try:
        resultado = ("ok", funcion(*args, **kwargs))
    except BaseException as e:  # noqa: BLE001 — se devuelve al padre
        resultado = ("error", (type(e), str(e), traceback.format_exc()))
    try:
        conexion.send_bytes(pickle.dumps(resultado))
    except Exception as e:
        conexion.send_bytes(pickle.dumps(("error", (RuntimeError, f"No se pudo devolver el resultado: {e}", ""))))
    finally:
        conexion.close()


def correr(funcion, *args, timeout_seg: float = TIMEOUT_DEFAULT_SEG, tope_mb: int | None = TOPE_MB_DEFAULT, **kwargs):
    if not _puede_fork():
        return funcion(*args, **kwargs)

    ctx = multiprocessing.get_context("fork")
    lectura, escritura = ctx.Pipe(duplex=False)
    proceso = ctx.Process(target=_hijo, args=(escritura, funcion, args, kwargs, tope_mb), daemon=True)
    proceso.start()
    escritura.close()
    try:
        if not lectura.poll(timeout_seg):
            proceso.kill()
            raise TrabajoAisladoFallo(f"El procesamiento tardó más de {int(timeout_seg // 60)} minutos.")
        try:
            estado, valor = pickle.loads(lectura.recv_bytes())
        except EOFError:
            proceso.join(10)
            raise TrabajoAisladoFallo(
                f"El procesamiento se cortó (código {proceso.exitcode}); "
                "puede ser falta de memoria con este archivo."
            ) from None
    finally:
        lectura.close()
        proceso.join(30)
        if proceso.is_alive():
            proceso.kill()
            proceso.join(5)

    if estado == "ok":
        return valor
    tipo, mensaje, detalle = valor
    logger.warning("aislado.correr: %s en el proceso aparte:\n%s", tipo.__name__, detalle)
    if isinstance(tipo, type) and issubclass(tipo, MemoryError):
        raise TrabajoAisladoFallo(
            "El procesamiento necesitó más memoria de la permitida con este archivo."
        )
    if isinstance(tipo, type) and issubclass(tipo, Exception):
        try:
            raise tipo(mensaje)
        except TypeError:
            pass
    raise RuntimeError(mensaje)
