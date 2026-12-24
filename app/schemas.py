from typing import Literal

from pydantic import BaseModel, Field


class DuplicadoCandidato(BaseModel):
    id: str
    titulo: str
    remixer: str | None = None
    # artista_original y genero: a pedido de Edgar, para juzgar mejor si
    # un candidato es un duplicado real o no (ver duplicados.py, que es
    # donde se arman estos dos campos a partir de artista_original y del
    # join con generos(nombre)).
    artista_original: str | None = None
    genero: str | None = None
    # También a pedido de Edgar: la duración es otro dato que ayuda a
    # confirmar si es el mismo tema real (ver duplicados.py).
    duracion_seg: int | None = None
    similitud: float
    # "repetido" = mismo Remixer + Artista + Tema + Versión (app/claves.py);
    # "mismo_archivo" = mismo md5 del archivo subido. None = solo parecido.
    motivo: str | None = None


class AnalisisTrackResponse(BaseModel):
    staging_id: str
    nombre_original: str
    tamano_mb: float
    duracion_seg: int | None = None
    bpm_detectado: float | None = None
    key_detectada: str | None = None
    fingerprint: str | None = None
    advertencias: list[str] = Field(default_factory=list)
    duplicados_sospechosos: list[DuplicadoCandidato] = Field(default_factory=list)
    # True si el archivo trae carátula embebida (tag ID3 APIC) — el
    # frontend solo necesita mostrar la elección "mantener original vs.
    # portada de ClubPack" cuando esto es True; si no hay carátula, va
    # derecho la de ClubPack sin preguntar nada.
    tiene_caratula_original: bool = False
    # La carátula embebida en sí, como data URI (ej. "data:image/jpeg;
    # base64,..."), para que el frontend la pueda mostrar antes de
    # confirmar — sin esto, elegir "mantener la original" a ciegas no
    # tiene sentido. None si no hay carátula.
    caratula_original_preview: str | None = None


class RecortarSilencioRequest(BaseModel):
    # Segundo absoluto (sobre el audio tal como está HOY en el catálogo)
    # donde cortar — todo lo que sigue se descarta. Lo arma
    # EditorRecorteSilencio en el frontend (detección automática +
    # ajuste manual del admin, ver AdminPage/CatalogoCompletoTab).
    fin_seg: float


class ConfirmarSubidaRequest(BaseModel):
    staging_id: str
    titulo: str
    artista_original: str | None = None
    remixer: str | None = None
    genero_id: str | None = None
    bpm: float | None = None
    key_armonica: str | None = None
    tags: list[str] = Field(default_factory=list)
    # Solo importa cuando el análisis reportó tiene_caratula_original=True.
    # Default True para no cambiar el comportamiento de ningún cliente
    # viejo que no mande este campo.
    usar_caratula_original: bool = True


class TrackOut(BaseModel):
    id: str
    titulo: str
    artista_original: str | None = None
    remixer: str | None = None
    genero: str | None = None
    genero_id: str | None = None
    bpm: float | None = None
    key_armonica: str | None = None
    tags: list[str] = Field(default_factory=list)
    storage_path: str
    duracion_seg: int | None = None
    tamano_mb: float | None = None
    subido_por: str | None = None
    fecha_subida: str
    estado: str
    portada_url: str | None = None
    loudness_lufs: float | None = None


class DescargaUrlResponse(BaseModel):
    url: str
    expira_seg: int
    duracion_seg: int | None = None
    # Envolvente de volumen precalculada (ver audio.py::calcular_peaks) —
    # None si este track todavía no la tiene (temas viejos sin backfill
    # todavía, o si el cálculo falló al subirlo). El player la usa para
    # arrancar a reproducir sin bajar+decodificar el archivo entero;
    # sin ella, simplemente usa el camino viejo para ESE tema puntual.
    peaks: list[float] | None = None


class TrackPendientePeaks(BaseModel):
    id: str
    titulo: str


class PendientesPeaksResponse(BaseModel):
    tracks: list[TrackPendientePeaks]


class TrackPendientePortada(BaseModel):
    id: str
    titulo: str


class PendientesPortadaResponse(BaseModel):
    tracks: list[TrackPendientePortada]


class TrackPendienteVolumen(BaseModel):
    id: str
    titulo: str
    # Nombre del género, para elegir tandas por género en Admin.
    genero: str | None = None
    artista_original: str | None = None
    remixer: str | None = None


class PendientesVolumenResponse(BaseModel):
    tracks: list[TrackPendienteVolumen]


class ArchivoDescarga(BaseModel):
    nombre: str
    url: str


class DescargaMultipleResponse(BaseModel):
    """
    Una URL firmada por cada track pedido (selección del catálogo o
    playlist completa) — ver tracks.py::descargar_zip. No arma ningún
    ZIP: cada archivo se baja directo de R2, el backend no maneja los
    bytes de audio en absoluto.
    """

    archivos: list[ArchivoDescarga]
    expira_seg: int


class ZipRequest(BaseModel):
    track_ids: list[str] = Field(min_length=1)


class UrlsEscuchaRequest(BaseModel):
    track_ids: list[str] = Field(min_length=1, max_length=60)


class UrlEscucha(BaseModel):
    url: str
    duracion_seg: int | None = None


class UrlsEscuchaResponse(BaseModel):
    # track_id -> URL firmada. Los que no se pueden escuchar no vienen.
    urls: dict[str, UrlEscucha]
    expira_seg: int


class EscaneoResponse(BaseModel):
    tracks_analizados: int
    nuevos_por_fingerprint: int
    nuevos_por_texto: int


class MarcarDuplicadoRequest(BaseModel):
    estado: Literal["descartado", "resuelto"]


class ImagenUrlResponse(BaseModel):
    url: str


class ImagenSubidaResponse(BaseModel):
    path: str


class CrearSuscripcionMPRequest(BaseModel):
    # Qué licencia quiere pagar (ver sql/022_precios_por_licencia.sql —
    # ahora hay un precio distinto para cada una). Default "dj" por
    # compatibilidad con un frontend viejo que todavía no mande este
    # campo, pero el frontend actual siempre lo manda explícito.
    tipo_licencia: Literal["simple", "dj"] = "dj"


class CrearSuscripcionMPResponse(BaseModel):
    preapproval_id: str
    init_point: str
    sandbox_init_point: str | None = None


class AvisoPagoManualRequest(BaseModel):
    comentario: str | None = None
    # Licencia que el usuario eligió en la página de Suscripción justo
    # antes de avisar la transferencia — se incluye en el texto de
    # Telegram para que el admin sepa qué activar sin tener que entrar
    # al panel primero. El valor real "pedido" ya quedó guardado en
    # perfiles.tipo_licencia_solicitada por el propio frontend (update
    # directo a Supabase); esto es solo para el texto del aviso.
    tipo_licencia: Literal["simple", "dj"] | None = None


class PedidoCambioLicenciaRequest(BaseModel):
    """Para un suscriptor YA activo que quiere pasar de licencia (Simple↔DJ)
    sin que medie un pago nuevo en el momento — ver /suscripcion/pedir-cambio-licencia.
    Igual que en AvisoPagoManualRequest, el valor pedido ya quedó guardado en
    perfiles.tipo_licencia_solicitada por el frontend; esto es solo el texto del aviso."""

    tipo_licencia: Literal["simple", "dj"]
    comentario: str | None = None


class NivelarVolumenResponse(TrackOut):
    # Qué corrigió la ecualización automática (ver audio.EQ_*), p. ej.
    # "graves −1,5 dB" o "sin cambios"; None si no se pudo medir.
    ecualizacion: str | None = None


class ChequearRepetidoRequest(BaseModel):
    titulo: str
    artista_original: str | None = None
    remixer: str | None = None


class ChequearRepetidoResponse(BaseModel):
    repetidos: list[DuplicadoCandidato]
