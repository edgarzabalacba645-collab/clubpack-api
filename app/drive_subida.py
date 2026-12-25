"""
Subida automática desde Google Drive (20/12/2026, pedido de Edgar).

Una revisión:
  1. Pide a la base la config, la credencial de la cuenta de servicio, los
     géneros y el catálogo activo (sql/027_subida_drive.sql).
  2. Lista la carpeta de Drive: cada subcarpeta es un género. Antes de bajar
     NADA decide qué pasa con cada archivo:
       - nombre fuera de formato, género inexistente, no es audio o es
         demasiado grande -> "Por revisar"
       - mismo Remixer + Artista + Tema + Versión (app/claves.py) o mismo
         archivo (md5 de Drive) que algo del catálogo -> "Duplicados"
  3. Lo que pasa se procesa de a UNO (memoria del plan gratis de Render):
     baja, descarta si dura más de 20 min, nivela a -12 LUFS con la misma
     cadena que el nivelado (audio.transcodificar_a_mp3_320), analiza
     BPM/tonalidad, sube a R2, publica y mueve el archivo a "Subidos".
  4. Si se pasa del tiempo de la tanda, lo que queda sigue en la próxima.

Cada movimiento queda en drive_subida_log (Admin > Subida desde Drive) y el
motivo también se escribe en la descripción del archivo en Drive.
"""

import logging
import shutil
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import aislado, audio, claves, deps, storage
from .config import settings
from .drive import CARPETA_MIME, Drive

logger = logging.getLogger("clubpack.drive_subida")

# Todas las carpetas llevan "PLAYLIST - " adelante, para que Edgar las
# reconozca en su Drive. Al leer, el prefijo es opcional (ver claves.clave_genero).
CARPETA_SUBIDOS = "PLAYLIST - Subidos"
CARPETA_DUPLICADOS = "PLAYLIST - Duplicados"
CARPETA_REVISAR = "PLAYLIST - Por revisar"
# Lista de texto de lo publicado (pedido de Edgar 20/12/2026, para no
# depender de los MP3 en Drive). La crea Edgar (o Claude con su cuenta):
# la cuenta de servicio no tiene espacio propio y no puede crear archivos.
# Tampoco puede mandar a la papelera archivos de Edgar (Google solo deja al
# dueño), por eso el MP3 publicado se sigue moviendo a "PLAYLIST - Subidos".
LISTA_SUBIDOS = "PLAYLIST - Temas subidos.txt"
_ESPECIALES = {claves.clave_genero(n): n for n in (CARPETA_SUBIDOS, CARPETA_DUPLICADOS, CARPETA_REVISAR)}

# Mismo criterio que el nivelado automático: más de 20 min no entra.
DURACION_MAX_SEG = 20 * 60
# Una revisión no debería pasar mucho de 1 hora: lo que no entra queda
# para la siguiente.
TIEMPO_MAX_TANDA_SEG = 50 * 60
# Freno por memoria: el plan gratis de Render corta (y reinicia) el
# servidor en 512MB. Procesar un tema suma ~120MB por un rato (ffmpeg +
# BPM/tonalidad), así que antes de arrancar cada uno se mira la memoria
# que el servidor no puede soltar (audio.memoria_en_uso_mb: sin caché de
# archivos, que ocupa ~130MB más con las librerías y se suelta sola). Si
# pasa este número, se libera lo que se pueda y, si sigue alta, la tanda
# se corta ahí y el resto queda para la próxima revisión (cada 1 h).
# 22/12/2026: el servidor se reinició por memoria a mitad de una tanda de
# WAV grandes; la primera versión del freno (380MB contando la caché)
# frenaba tandas enteras sin necesidad.
# 25/12/2026: desde que cada tema va en un proceso aparte (app/aislado.py)
# un tema suma ~80MB sobre la base, que no crece. En Render la base en
# reposo quedó en ~300MB (librosa precalentada para que la compartan los
# procesos aparte) y con el límite en 300 la tanda frenaba antes del primer
# tema (59 temas trabados). 360 deja el pico en ~440MB, lejos de 512.
MEMORIA_MAX_PARA_ARRANCAR_MB = 360
ESPERA_MEMORIA_SEG = 20
# Carpeta de cada género: "PLAYLIST - <Género>" (el servidor ignora el
# prefijo al comparar). La propiedad interna guarda el id del género para
# reconocer la carpeta aunque el género cambie de nombre.
PREFIJO_CARPETA = "PLAYLIST - "
PROPIEDAD_GENERO = "playlist_genero_id"
EXTENSIONES_AUDIO = {"mp3", "wav", "flac", "aif", "aiff", "m4a", "aac", "ogg", "opus", "wma"}
FORMATO = "Remixer - Artista Original - Tema - Versión"

_AR = timezone(timedelta(hours=-3))


def _ahora_ar() -> str:
    return datetime.now(_AR).strftime("%d/%m/%Y %H:%M")


def _mb(valor: float | None) -> str:
    return "?" if valor is None else f"{valor:.0f}"


def _extension(nombre: str) -> str:
    return nombre.rsplit(".", 1)[-1].lower() if "." in nombre else ""


def _describir(t: dict) -> str:
    partes = [t.get("titulo") or "?"]
    if t.get("artista_original"):
        partes.append(t["artista_original"])
    if t.get("remixer"):
        partes.append(f"remix {t['remixer']}")
    return " · ".join(partes)


class Revision:
    def __init__(self, secreto: str):
        self.secreto = secreto
        self.cliente = deps.cliente_para_webhook()
        self.inicio = time.monotonic()
        self.cuenta = {"subido": 0, "duplicado": 0, "revisar": 0, "error": 0}
        self.quedan = 0
        self.corte_por_memoria = False
        self.memoria_max_vista: float | None = None
        self.avisos_carpetas: list[str] = []
        self.memoria_al_cortar: float | None = None

    def _rpc(self, fn: str, params: dict):
        return self.cliente.rpc(fn, {"p_secret": self.secreto, **params}).execute().data

    def _registrar(self, archivo: dict, genero: str | None, resultado: str, motivo: str | None, track_id=None):
        self.cuenta[resultado] += 1
        try:
            self._rpc("drive_subida_registrar", {
                "p_archivo": archivo.get("name"), "p_drive_id": archivo.get("id"), "p_genero": genero,
                "p_resultado": resultado, "p_motivo": motivo, "p_track_id": track_id,
            })
        except Exception:
            logger.exception("Drive: no se pudo registrar %s", archivo.get("name"))

    def _mover(self, archivo: dict, desde: str, hacia: str, motivo: str) -> str | None:
        try:
            self.drive.mover(archivo["id"], desde, hacia, f"PLAYLIST {_ahora_ar()}: {motivo}")
            return None
        except Exception as e:
            logger.exception("Drive: no se pudo mover %s", archivo.get("name"))
            return f" (No pude moverlo en Drive: {e})"

    def _apartar(self, archivo: dict, desde: str, genero: str | None, resultado: str, motivo: str):
        destino = self.carpetas[CARPETA_DUPLICADOS if resultado == "duplicado" else CARPETA_REVISAR]
        error_mover = self._mover(archivo, desde, destino, motivo)
        self._registrar(archivo, genero, resultado, motivo + (error_mover or ""))

    def _progreso(self, detectados=None, a_subir=None, procesados=None) -> None:
        """Avance de la tanda para Admin > Subida Drive (sql/028). Nunca corta nada."""
        try:
            self._rpc("drive_subida_progreso", {
                "p_detectados": detectados, "p_a_subir": a_subir, "p_procesados": procesados,
            })
        except Exception:
            logger.exception("Drive: no se pudo guardar el avance de la tanda")

    def _tema_actual(self, texto: str | None) -> None:
        """Anota en qué tema y paso va la tanda (sql/037), para saber dónde se
        cortó si el servidor se reinicia a mitad. Nunca corta nada."""
        try:
            self._rpc("drive_subida_tema_actual", {"p_texto": texto})
        except Exception:
            logger.debug("Drive: no se pudo anotar el tema actual", exc_info=True)

    def _anotar_en_lista(self, linea: str) -> None:
        """Agrega una línea a "PLAYLIST - Temas subidos.txt" (si existe). Nunca
        corta la publicación: si falla, queda en el log del servidor."""
        if not getattr(self, "lista_id", None):
            return
        try:
            actual = self.drive.leer_texto(self.lista_id)
            if actual and not actual.endswith("\n"):
                actual += "\n"
            self.drive.escribir_texto(self.lista_id, actual + linea + "\n")
        except Exception:
            logger.exception("Drive: no se pudo anotar en la lista de subidos")

    # ------------------------------------------------------------------
    def correr(self) -> None:
        datos = self._rpc("drive_subida_iniciar", {})
        if not datos or not datos.get("activo"):
            logger.info("Drive: subida automática apagada o sin configurar")
            return
        self.drive = Drive(datos["credencial"])
        try:
            self._revisar(datos)
        finally:
            self.drive.cerrar()
            resumen = (
                f"{_ahora_ar()}: {self.cuenta['subido']} subidos, {self.cuenta['duplicado']} duplicados, "
                f"{self.cuenta['revisar']} a revisar, {self.cuenta['error']} con error"
                + (f", {self.quedan} quedan para la próxima revisión" if self.quedan else "")
                + (f" (se cortó antes para no pasarse de memoria: {_mb(self.memoria_al_cortar)} MB en uso)"
                   if self.corte_por_memoria else "")
                + (f". Carpetas: {'; '.join(self.avisos_carpetas)}" if self.avisos_carpetas else "")
                + (f". Memoria antes de cada tema: hasta {_mb(self.memoria_max_vista)} MB"
                   if self.memoria_max_vista is not None and not self.corte_por_memoria else "")
            )
            try:
                self._rpc("drive_subida_terminar", {"p_resumen": resumen, "p_cuenta": self.drive.email})
            except Exception:
                logger.exception("Drive: no se pudo guardar el resumen")
            logger.info("Drive: %s", resumen)

    def _revisar(self, datos: dict) -> None:
        raiz_id = datos["carpeta_id"]
        generos = {claves.clave_genero(g["nombre"]): g for g in datos.get("generos") or []}

        contenido = self.drive.listar(raiz_id)
        carpetas_raiz = [c for c in contenido if c["mimeType"] == CARPETA_MIME]
        self.carpetas: dict[str, str] = {}
        for c in carpetas_raiz:
            nombre_especial = _ESPECIALES.get(claves.clave_genero(c["name"]))
            if nombre_especial and nombre_especial not in self.carpetas:
                self.carpetas[nombre_especial] = c["id"]
        for nombre in (CARPETA_SUBIDOS, CARPETA_DUPLICADOS, CARPETA_REVISAR):
            if nombre not in self.carpetas:
                self.carpetas[nombre] = self.drive.crear_carpeta(nombre, raiz_id)
        self._ordenar_carpetas_de_generos(raiz_id, carpetas_raiz, datos.get("generos") or [])
        self.lista_id = next(
            (a["id"] for a in contenido
             if a["mimeType"] != CARPETA_MIME and claves.clave_genero(a["name"]) == claves.clave_genero(LISTA_SUBIDOS)),
            None,
        )

        catalogo = self._rpc("drive_subida_catalogo", {}) or []
        por_clave = {claves.clave(t["titulo"], t["artista_original"], t["remixer"]): t for t in catalogo}
        por_md5 = {t["archivo_md5"]: t for t in catalogo if t.get("archivo_md5")}
        en_tanda_clave: dict[str, dict] = {}
        en_tanda_md5: dict[str, dict] = {}
        max_bytes = settings.MAX_UPLOAD_MB * 1024 * 1024

        cola: list[tuple[dict, str, dict, dict]] = []
        detectados = 0

        # Archivos sueltos en la carpeta principal: no tienen género.
        for archivo in contenido:
            if archivo["mimeType"] != CARPETA_MIME and archivo["id"] != self.lista_id:
                detectados += 1
                self._apartar(archivo, raiz_id, None, "revisar",
                              "Está suelto en la carpeta principal: ponelo dentro de la carpeta de su género.")

        for carpeta in carpetas_raiz:
            if _ESPECIALES.get(claves.clave_genero(carpeta["name"])):
                continue
            genero = generos.get(claves.clave_genero(carpeta["name"]))
            archivos = [a for a in self.drive.listar(carpeta["id"]) if a["mimeType"] != CARPETA_MIME]
            detectados += len(archivos)
            for archivo in archivos:
                nombre = archivo["name"]
                if genero is None:
                    self._apartar(archivo, carpeta["id"], carpeta["name"], "revisar",
                                  f'La carpeta "{carpeta["name"]}" no coincide con ningún género de PLAYLIST.')
                    continue
                if _extension(nombre) not in EXTENSIONES_AUDIO:
                    self._apartar(archivo, carpeta["id"], genero["nombre"], "revisar", "No es un archivo de audio.")
                    continue
                if int(archivo.get("size") or 0) > max_bytes:
                    self._apartar(archivo, carpeta["id"], genero["nombre"], "revisar",
                                  f"Pesa más de {settings.MAX_UPLOAD_MB} MB.")
                    continue
                datos_tema = claves.leer_nombre_archivo(nombre)
                if datos_tema is None:
                    self._apartar(archivo, carpeta["id"], genero["nombre"], "revisar",
                                  f'El nombre no sigue el formato "{FORMATO}".')
                    continue
                k = claves.clave(datos_tema["titulo"], datos_tema["artista_original"], datos_tema["remixer"])
                md5 = archivo.get("md5Checksum")
                repetido = por_clave.get(k)
                if repetido:
                    self._apartar(archivo, carpeta["id"], genero["nombre"], "duplicado",
                                  f"Ya está en PLAYLIST: {_describir(repetido)}.")
                    continue
                if md5 and md5 in por_md5:
                    self._apartar(archivo, carpeta["id"], genero["nombre"], "duplicado",
                                  f"Es el mismo archivo que ya está en PLAYLIST como: {_describir(por_md5[md5])}.")
                    continue
                otro = en_tanda_clave.get(k) or (en_tanda_md5.get(md5) if md5 else None)
                if otro:
                    self._apartar(archivo, carpeta["id"], genero["nombre"], "duplicado",
                                  f'Repetido con "{otro["name"]}", que está en esta misma tanda.')
                    continue
                en_tanda_clave[k] = archivo
                if md5:
                    en_tanda_md5[md5] = archivo
                cola.append((archivo, carpeta["id"], genero, datos_tema))

        self._progreso(detectados=detectados, a_subir=len(cola), procesados=0)

        for i, (archivo, carpeta_id, genero, datos_tema) in enumerate(cola):
            if time.monotonic() - self.inicio > TIEMPO_MAX_TANDA_SEG:
                self.quedan = len(cola) - i
                break
            if not self._hay_memoria_para_un_tema():
                self.quedan = len(cola) - i
                self.corte_por_memoria = True
                break
            try:
                self._subir_uno(archivo, carpeta_id, genero, datos_tema)
            except Exception as e:  # nunca cortar la tanda por un tema
                logger.exception("Drive: error inesperado con %s", archivo.get("name"))
                self._registrar(archivo, genero["nombre"], "error",
                                f"Error inesperado, se reintenta en la próxima revisión: {e}")
            finally:
                audio.liberar_memoria_al_sistema()
                self._progreso(procesados=i + 1)
            time.sleep(2)

    def _ordenar_carpetas_de_generos(self, raiz_id: str, carpetas_raiz: list[dict], generos: list[dict]) -> None:
        """
        Una carpeta "PLAYLIST - <Género>" por cada género de PLAYLIST:
        - Marca (con una propiedad interna, invisible en Drive) cada carpeta
          que ya coincide por nombre con un género, para reconocerla aunque
          el género cambie de nombre.
        - Si un género cambió de nombre en PLAYLIST, renombra su carpeta
          marcada (los temas que estén adentro siguen ahí).
        - Crea la carpeta de cada género que no tenga.
        Nunca borra ni mueve carpetas: una carpeta de un género que ya no
        existe queda como está (lo que se ponga ahí va a Por revisar, como
        siempre). Si algo falla en Drive, sigue con el resto de la revisión
        y lo cuenta en el resumen. `carpetas_raiz` se actualiza en el lugar.
        """
        por_id = {g["id"]: g for g in generos}
        por_clave = {claves.clave_genero(g["nombre"]): g for g in generos}
        claves_usadas = {claves.clave_genero(c["name"]) for c in carpetas_raiz}
        ids_con_carpeta: set[str] = set()

        def esperado(g: dict) -> str:
            return f"{PREFIJO_CARPETA}{g['nombre']}"

        # 1) Carpetas ya marcadas: renombrar si el género cambió de nombre.
        for c in carpetas_raiz:
            gid = (c.get("appProperties") or {}).get(PROPIEDAD_GENERO)
            if not gid or gid not in por_id or gid in ids_con_carpeta:
                continue
            ids_con_carpeta.add(gid)
            g = por_id[gid]
            nueva = claves.clave_genero(g["nombre"])
            if claves.clave_genero(c["name"]) == nueva:
                continue
            if nueva in claves_usadas:
                continue  # ya hay otra carpeta con el nombre nuevo: no se pisa
            try:
                self.drive.actualizar(c["id"], nombre=esperado(g))
                claves_usadas.add(nueva)
                self.avisos_carpetas.append(f'renombrada "{c["name"]}" a "{esperado(g)}"')
                c["name"] = esperado(g)
            except Exception as e:
                logger.warning("Drive: no se pudo renombrar la carpeta %s: %s", c["name"], e)
                self.avisos_carpetas.append(f'no se pudo renombrar "{c["name"]}"')

        # 2) Carpetas sin marca que coinciden por nombre: marcarlas.
        for c in carpetas_raiz:
            if (c.get("appProperties") or {}).get(PROPIEDAD_GENERO):
                continue
            g = por_clave.get(claves.clave_genero(c["name"]))
            if not g or g["id"] in ids_con_carpeta:
                continue
            ids_con_carpeta.add(g["id"])
            try:
                self.drive.actualizar(c["id"], app_properties={PROPIEDAD_GENERO: g["id"]})
            except Exception as e:
                logger.warning("Drive: no se pudo marcar la carpeta %s: %s", c["name"], e)

        # 3) Géneros sin carpeta: crearla.
        for g in generos:
            if g["id"] in ids_con_carpeta or claves.clave_genero(g["nombre"]) in claves_usadas:
                continue
            try:
                nuevo_id = self.drive.crear_carpeta(esperado(g), raiz_id, {PROPIEDAD_GENERO: g["id"]})
                carpetas_raiz.append({"id": nuevo_id, "name": esperado(g), "mimeType": CARPETA_MIME,
                                      "appProperties": {PROPIEDAD_GENERO: g["id"]}})
                claves_usadas.add(claves.clave_genero(g["nombre"]))
                self.avisos_carpetas.append(f'creada "{esperado(g)}"')
            except Exception as e:
                logger.warning("Drive: no se pudo crear la carpeta de %s: %s", g["nombre"], e)
                self.avisos_carpetas.append(f'no se pudo crear "{esperado(g)}"')

    def _hay_memoria_para_un_tema(self) -> bool:
        en_uso = audio.memoria_en_uso_mb()
        if en_uso is not None:
            self.memoria_max_vista = max(self.memoria_max_vista or 0, en_uso)
        if en_uso is None or en_uso < MEMORIA_MAX_PARA_ARRANCAR_MB:
            return True
        logger.warning("Drive: memoria alta antes de un tema (%.0fMB), se espera y se libera.", en_uso)
        audio.liberar_memoria_al_sistema()
        time.sleep(ESPERA_MEMORIA_SEG)
        en_uso = audio.memoria_en_uso_mb()
        if en_uso is None or en_uso < MEMORIA_MAX_PARA_ARRANCAR_MB:
            return True
        self.memoria_al_cortar = en_uso
        logger.warning("Drive: memoria sigue alta (%.0fMB): la tanda se corta acá, sigue en la próxima revisión.", en_uso)
        return False

    def _subir_uno(self, archivo: dict, carpeta_id: str, genero: dict, datos_tema: dict) -> None:
        nombre_genero = genero["nombre"]
        tmp_dir = Path(tempfile.mkdtemp(prefix="clubpack_drive_"))
        storage_path = None
        try:
            ruta_original = tmp_dir / f"original.{_extension(archivo['name'])}"
            tamano = f"{int(archivo.get('size') or 0) / (1024 * 1024):.0f} MB"
            self._tema_actual(f"\"{archivo['name']}\" ({tamano}, {nombre_genero}): bajando de Drive"
                              f" (memoria {_mb(audio.memoria_en_uso_mb())} MB)")
            try:
                self.drive.descargar(archivo["id"], ruta_original, settings.MAX_UPLOAD_MB * 1024 * 1024)
            except Exception as e:
                self._registrar(archivo, nombre_genero, "error",
                                f"No se pudo bajar de Drive, se reintenta en la próxima revisión: {e}")
                return

            audio.soltar_cache_de_archivo(ruta_original)
            logger.info("Drive: bajado %s (%.1fMB) — en uso %sMB", archivo["name"],
                        ruta_original.stat().st_size / (1024 * 1024), _mb(audio.memoria_en_uso_mb()))

            # Lo pesado (ffmpeg + librosa) va en un proceso aparte que se
            # cierra al terminar: ver app/aislado.py.
            self._tema_actual(f"\"{archivo['name']}\" ({tamano}, {nombre_genero}): convirtiendo y analizando"
                              f" (memoria {_mb(audio.memoria_en_uso_mb())} MB)")
            try:
                r = aislado.correr(_procesar_archivo, ruta_original, tmp_dir, nombre_genero)
            except aislado.TrabajoAisladoFallo as e:
                self._registrar(archivo, nombre_genero, "error", f"{e} Se reintenta en la próxima revisión.")
                return
            if r.get("revisar"):
                self._apartar(archivo, carpeta_id, nombre_genero, "revisar", r["revisar"])
                return
            ruta_mp3, duracion, analisis, peaks = r["ruta_mp3"], r["duracion"], r["analisis"], r["peaks"]
            logger.info("Drive: procesado %s — en uso %sMB", archivo["name"], _mb(audio.memoria_en_uso_mb()))

            self._tema_actual(f"\"{archivo['name']}\" ({tamano}, {nombre_genero}): subiendo y publicando"
                              f" (memoria {_mb(audio.memoria_en_uso_mb())} MB)")
            try:
                storage_path = storage.subir_archivo_desde_ruta(ruta_mp3, "tema.mp3")
            except Exception as e:
                self._registrar(archivo, nombre_genero, "error",
                                f"No se pudo subir a R2, se reintenta en la próxima revisión: {e}")
                return

            fila = {
                "titulo": datos_tema["titulo"],
                "artista_original": datos_tema["artista_original"],
                "remixer": datos_tema["remixer"],
                "genero_id": genero["id"],
                "bpm": analisis["bpm_detectado"],
                "key_armonica": analisis["key_detectada"],
                "storage_path": storage_path,
                "duracion_seg": analisis["duracion_seg"] or duracion,
                "tamano_mb": round(ruta_mp3.stat().st_size / (1024 * 1024), 2),
                "audio_fingerprint": analisis["fingerprint"],
                "peaks": peaks,
                "loudness_lufs": audio.LOUDNORM_I,
                "archivo_md5": archivo.get("md5Checksum"),
            }
            try:
                track_id = self._rpc("drive_subida_insertar_track", {"p_fila": fila})
            except Exception as e:
                storage.borrar_archivo(storage_path)
                self._registrar(archivo, nombre_genero, "error",
                                f"No se pudo publicar, se reintenta en la próxima revisión: {e}")
                return

            # Portada: igual que la subida clásica por defecto, se mantiene la
            # que trae el archivo (si trae una).
            try:
                if r.get("caratula"):
                    ruta_caratula, ext = r["caratula"]
                    imagen = Path(ruta_caratula).read_bytes()
                    key_portada = f"portadas/{track_id}.{ext}"
                    storage.subir_bytes(imagen, key_portada)
                    self._rpc("drive_subida_portada", {"p_track_id": track_id, "p_key": key_portada})
            except Exception:
                logger.exception("Drive: no se pudo guardar la portada de %s", track_id)

            motivo = f"Publicado como {_describir(datos_tema)} en {nombre_genero}."
            self._anotar_en_lista(f"{_ahora_ar()} | {nombre_genero} | {_describir(datos_tema)} | archivo: {archivo['name']}")
            error_mover = self._mover(archivo, carpeta_id, self.carpetas[CARPETA_SUBIDOS], motivo)
            self._registrar(archivo, nombre_genero, "subido", motivo + (error_mover or ""), track_id)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


def _procesar_archivo(ruta_original: Path, tmp_dir: Path, genero: str | None = None) -> dict:
    """
    Todo lo pesado de un tema, pensado para correr en el proceso aparte
    (aislado.correr): duración, conversión a MP3 320 nivelado a −12 LUFS
    (desde el archivo en disco, sea WAV, FLAC, AIFF, MP3...), BPM,
    tonalidad, onda y carátula. No toca Drive ni la base ni R2. Devuelve
    {"revisar": motivo} si el tema va a Por revisar, o los datos.
    """
    duracion = audio.obtener_duracion_seg(ruta_original)
    if duracion is None:
        return {"revisar": "No se pudo leer el audio."}
    if duracion > DURACION_MAX_SEG:
        return {"revisar": f"Dura más de {DURACION_MAX_SEG // 60} minutos ({duracion // 60} min)."}
    try:
        ruta_mp3, _aviso, nivelado = audio.transcodificar_a_mp3_320(ruta_original, tmp_dir / "convertido.mp3")
    except RuntimeError as e:
        return {"revisar": f"No se pudo convertir el audio: {e}"}
    if ruta_mp3 != ruta_original:
        ruta_original.unlink(missing_ok=True)
    if not nivelado:
        return {"revisar": "No se pudo nivelar el volumen (¿silencioso o dañado?)."}
    audio.soltar_cache_de_archivo(ruta_mp3)
    analisis = audio.analizar_track(ruta_mp3, genero=genero)
    peaks = audio.calcular_peaks(ruta_mp3)
    caratula = None
    try:
        extraida = audio.extraer_caratula(ruta_mp3)
        if extraida:
            imagen, ext = extraida
            ruta_caratula = tmp_dir / f"caratula.{ext}"
            ruta_caratula.write_bytes(imagen)
            caratula = (str(ruta_caratula), ext)
    except Exception:
        logger.exception("Drive: no se pudo leer la carátula embebida")
    return {"ruta_mp3": ruta_mp3, "duracion": duracion, "analisis": analisis, "peaks": peaks, "caratula": caratula}
