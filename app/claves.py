"""
Clave de duplicado de un tema y lectura del nombre de archivo de la
subida automática desde Google Drive (20/12/2026, pedido de Edgar).

Duplicado = mismo Remixer + Artista original + Tema + Versión. En PLAYLIST
la versión vive en el título entre paréntesis ("Tema (Versión)"); la
original no lleva nada al lado. Otra versión u otro remixer = tema
distinto. Antes de comparar, cada parte se limpia: sin tildes, sin
mayúsculas, sin signos ni espacios dobles, y feat./ft./featuring igualados.

Nombre de archivo en Drive (sin la extensión), partes separadas por " - ":
  - 4 partes: Remixer - Artista - Tema - Versión
  - 3 partes: Artista - Tema - Versión   (sin remixer, ej. "En Vivo")
  - 3 partes con la versión entre paréntesis al final: Remixer - Artista - Tema (Versión)
  - 2 partes: Artista - Tema             (la original)
En cualquiera de los casos la versión también puede venir ya entre
paréntesis dentro del tema ("Artista - Tema (En Vivo)"). Otro número de
partes = fuera de formato.
"""

import re
import unicodedata

_FEAT = re.compile(r"\b(featuring|feat|ft)\b\.?", re.IGNORECASE)
_NO_ALFANUM = re.compile(r"[^0-9a-z]+")
# Separadores entre artistas: "A, B", "A & B", "A feat. B". El orden no
# importa ("Beele, Quevedo" = "Quevedo, Beele").
_SEP_ARTISTAS = re.compile(r"\s*(?:,|&|\bfeat\b)\s*")


def _limpiar(texto: str | None) -> str:
    if not texto:
        return ""
    t = unicodedata.normalize("NFKD", texto)
    t = "".join(c for c in t if not unicodedata.combining(c)).lower()
    t = _FEAT.sub(" feat ", t)
    t = _NO_ALFANUM.sub(" ", t)
    return " ".join(t.split())


def _limpiar_artistas(texto: str | None) -> str:
    t = _limpiar(texto)
    if not t:
        return ""
    # _limpiar ya sacó comas y &: se vuelven a separar desde el original.
    crudo = unicodedata.normalize("NFKD", texto or "")
    crudo = "".join(c for c in crudo if not unicodedata.combining(c)).lower()
    crudo = _FEAT.sub(" feat ", crudo)
    partes = [_limpiar(p) for p in _SEP_ARTISTAS.split(crudo)]
    return " | ".join(sorted(p for p in partes if p))


def clave(titulo: str | None, artista: str | None, remixer: str | None) -> str:
    """Clave normalizada. `titulo` es el título de PLAYLIST: "Tema (Versión)"."""
    return f"{_limpiar_artistas(remixer)}#{_limpiar_artistas(artista)}#{_limpiar(titulo)}"


def armar_titulo(tema: str, version: str | None) -> str:
    tema = " ".join(tema.split())
    v = " ".join((version or "").split()).strip()
    if v.startswith("(") and v.endswith(")"):
        v = v[1:-1].strip()
    return f"{tema} ({v})" if v else tema


_EXTENSION = re.compile(r"\.[A-Za-z0-9]{2,5}$")
_SEPARADOR = re.compile(r"\s+[-–—]\s+")
# Tema que termina con la versión entre paréntesis: "Herederos (Remix)"
_VERSION_FINAL = re.compile(r"^(.*\S)\s*\(([^()]+)\)\s*$")


def leer_nombre_archivo(nombre: str) -> dict | None:
    """
    De "Remixer - Artista - Tema - Versión.mp3" devuelve
    {"remixer", "artista_original", "titulo"} (titulo ya como "Tema (Versión)").
    None si el nombre no sigue el formato.
    """
    base = _EXTENSION.sub("", nombre or "").strip()
    partes = [p.strip() for p in _SEPARADOR.split(base)]
    if any(not p for p in partes):
        return None
    remixer = None
    version = None
    if len(partes) == 4:
        remixer, artista, tema, version = partes
    elif len(partes) == 3:
        m = _VERSION_FINAL.match(partes[2])
        if m:
            # "Remixer - Artista - Tema (Versión)": la versión ya viene en el tema
            remixer, artista, tema = partes
        else:
            artista, tema, version = partes
    elif len(partes) == 2:
        artista, tema = partes
    else:
        return None
    if not _limpiar(artista) or not _limpiar(tema):
        return None
    return {
        "remixer": " ".join(remixer.split()) if remixer else None,
        "artista_original": " ".join(artista.split()),
        "titulo": armar_titulo(tema, version),
    }


_PREFIJO_CARPETA = re.compile(r"^playlist\s+")


def clave_genero(nombre: str | None) -> str:
    """Nombre de carpeta de Drive o de género, comparable. Las carpetas de
    Drive llevan "PLAYLIST - " adelante (pedido de Edgar, para reconocerlas
    en su Drive): se saca al comparar."""
    return _PREFIJO_CARPETA.sub("", _limpiar(nombre))
