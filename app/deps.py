"""
Dependencias de autenticación/autorización para los endpoints.

Cómo funciona: el frontend (React) hace login directo contra Supabase Auth
y manda el access_token del usuario en cada llamada a esta API
(`Authorization: Bearer <token>`). Acá creamos un cliente de Supabase con
la anon key y le aplicamos ese token al cliente de PostgREST — así todas
las consultas corren autenticadas COMO ESE USUARIO, y las políticas RLS
de sql/schema.sql siguen siendo la única fuente de verdad de qué puede
ver o modificar cada quien. Este backend nunca usa la service_role key.
"""

from dataclasses import dataclass
from functools import lru_cache

import httpx
from fastapi import Header, HTTPException, Depends
from postgrest import SyncPostgrestClient
from supabase import create_client, Client

from .config import settings


class ClienteBase:
    """Lo único que el backend usa del cliente de Supabase: .table() y
    .rpc(), con la misma forma que supabase.Client (rpc con params
    opcional), corriendo como el usuario del token (RLS)."""

    def __init__(self, postgrest: SyncPostgrestClient):
        self._postgrest = postgrest

    def table(self, nombre: str):
        return self._postgrest.from_(nombre)

    def rpc(self, fn: str, params: dict | None = None, **kwargs):
        return self._postgrest.rpc(fn, params or {}, **kwargs)


@dataclass
class UsuarioAutenticado:
    # Ver ClienteBase y _cliente_del_usuario.
    client: ClienteBase
    user_id: str
    access_token: str


# MEMORIA (13/12/2026, aviso de Render "exceeded its memory limit"
# escuchando, sin subir nada): antes cada pedido creaba un cliente de
# Supabase completo (create_client: auth + base + storage + funciones,
# cada uno con su propia conexión HTTPS y sus certificados). Escuchar
# dispara muchos pedidos juntos (la URL del tema y una por cada portada
# que aparece en pantalla), y medido con 40 pedidos a la vez el proceso
# pasaba de ~50MB a ~720MB solo por eso, sin bajar después. Sumado a los
# ~300MB fijos de librosa (ver audio.precalentar_librosa) superaba los
# 512MB del plan gratis. Ahora hay UNA conexión compartida para todo el
# server y cada pedido solo arma un objeto liviano con sus propios
# encabezados (el token del usuario), así que RLS sigue funcionando
# igual: cada consulta sale con el token de quien la pidió.


@lru_cache(maxsize=1)
def _cliente_base() -> Client:
    """Cliente único, solo para validar tokens (auth.get_user(token) no
    guarda nada del usuario en el cliente, así que se puede compartir)."""
    return create_client(settings.SUPABASE_URL, settings.SUPABASE_KEY)


@lru_cache(maxsize=1)
def _sesion_http() -> httpx.Client:
    """Conexión HTTPS compartida para las consultas a la base. httpx.Client
    se puede usar desde varios hilos a la vez."""
    return httpx.Client(
        timeout=httpx.Timeout(120.0),
        follow_redirects=True,
        http2=True,
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
    )


def _cliente_del_usuario(token: str) -> ClienteBase:
    return ClienteBase(SyncPostgrestClient(
        f"{settings.SUPABASE_URL.rstrip('/')}/rest/v1",
        headers={
            "apikey": settings.SUPABASE_KEY,
            "Authorization": f"Bearer {token}",
        },
        http_client=_sesion_http(),
    ))


def token_del_header(authorization: str | None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Falta el header Authorization: Bearer <token>")

    token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Token vacío")
    return token


def cliente_con_token(token: str) -> ClienteBase:
    """Cliente que corre como el dueño del token SIN validarlo antes contra
    Supabase Auth (ahorra el viaje a auth/v1/user). Solo sirve si TODO lo
    que se haga con él pasa por PostgREST, que valida la firma y el
    vencimiento del token en cada llamada y la rechaza (401) si no sirve.
    Lo usa el reproductor (ver datos_escucha_track en tracks.py)."""
    return _cliente_del_usuario(token)


def get_usuario_actual(authorization: str | None = Header(default=None)) -> UsuarioAutenticado:
    token = token_del_header(authorization)

    # Valida el token contra Supabase Auth y de paso obtiene el user id.
    try:
        respuesta = _cliente_base().auth.get_user(token)
    except Exception:
        raise HTTPException(status_code=401, detail="Token inválido o vencido")

    if respuesta is None or respuesta.user is None:
        raise HTTPException(status_code=401, detail="Token inválido o vencido")

    # Toda consulta por este client corre como este usuario (RLS).
    return UsuarioAutenticado(client=_cliente_del_usuario(token), user_id=respuesta.user.id, access_token=token)


def requiere_acceso_activo(
    usuario: UsuarioAutenticado = Depends(get_usuario_actual),
) -> UsuarioAutenticado:
    """Exige suscripción activa (o rol admin) — mismo criterio que tiene_acceso_activo() en SQL."""
    resp = usuario.client.rpc("tiene_acceso_activo").execute()
    if not resp.data:
        raise HTTPException(status_code=403, detail="Tu suscripción no está activa. Hablá con un admin del grupo.")
    return usuario


def requiere_puede_subir(
    usuario: UsuarioAutenticado = Depends(get_usuario_actual),
) -> UsuarioAutenticado:
    """
    Exige que el usuario pueda subir temas — admin siempre puede; un
    suscriptor con acceso activo puede solo si el admin lo tiene
    habilitado (ver sql/010_control_subidas.sql, tabla
    configuracion_catalogo). Mismo criterio que puede_subir_temas() en
    SQL, que es además la que de verdad protege el insert en `tracks`
    por RLS — este chequeo acá es solo para frenar temprano, en
    /tracks/analyze, ANTES de gastar CPU/memoria transcodificando un
    archivo que después /tracks/confirm igual iba a rechazar.
    """
    resp = usuario.client.rpc("puede_subir_temas").execute()
    if not resp.data:
        raise HTTPException(
            status_code=403,
            detail=(
                "Por ahora las subidas las gestiona el administrador del grupo. "
                "Mandale el tema por el chat de la comunidad y lo sube él."
            ),
        )
    return usuario


def requiere_puede_descargar(
    usuario: UsuarioAutenticado = Depends(get_usuario_actual),
) -> UsuarioAutenticado:
    """
    Exige que el usuario pueda DESCARGAR (no solo escuchar) — admin
    siempre puede; un suscriptor con acceso activo puede solo si además
    es licencia DJ (ver sql/019_tipo_licencia.sql). Mismo criterio que
    puede_descargar() en SQL, que es además la que de verdad protege el
    insert en `descargas` por RLS — este chequeo acá es solo para
    devolver un 403 con mensaje claro antes de armar la URL firmada de
    R2, en vez de un error genérico.
    """
    resp = usuario.client.rpc("puede_descargar").execute()
    if not resp.data:
        raise HTTPException(
            status_code=403,
            detail="Tu licencia es Simple (solo escucha). Para descargar necesitás licencia DJ — consultá con un admin del grupo.",
        )
    return usuario


def requiere_admin(
    usuario: UsuarioAutenticado = Depends(get_usuario_actual),
) -> UsuarioAutenticado:
    resp = usuario.client.rpc("es_admin").execute()
    if not resp.data:
        raise HTTPException(status_code=403, detail="Esta acción es solo para administradores.")
    return usuario


def cliente_para_webhook() -> Client:
    """
    Cliente de Supabase SIN JWT de usuario — lo usa el webhook de Mercado
    Pago, que no tiene ninguna sesión de la app (MP no es un usuario
    logueado). Con la anon key sola, este cliente no puede leer ni escribir
    nada protegido por RLS; lo único que puede hacer es llamar a la función
    `procesar_notificacion_mp` (sql/003_pagos.sql), que exige su propio
    secreto interno (BACKEND_INTERNAL_SECRET) antes de escribir algo — ese
    secreto, no este cliente, es lo que realmente protege la operación.
    """
    return create_client(settings.SUPABASE_URL, settings.SUPABASE_KEY)
