"""
Configuración del backend, leída de variables de entorno (.env en local,
variables de entorno reales en el servidor de producción).

Importante: acá SÍ viven las claves sensibles (R2 secret, Supabase anon key
para validar tokens). Este proceso corre en un servidor propio, nunca en
el navegador — por eso puede tener estas claves que el frontend no debe
tener jamás (la service_role key de Supabase tampoco se usa acá: cada
operación de base de datos corre con el token del usuario que llama, para
que las políticas RLS sigan siendo la única fuente de verdad de permisos).
"""

import os

from dotenv import load_dotenv

load_dotenv()


def _env(nombre: str, default: str | None = None, requerido: bool = False) -> str:
    valor = os.environ.get(nombre, default)
    if requerido and not valor:
        raise RuntimeError(f"Falta la variable de entorno {nombre} (ver .env.example)")
    return valor or ""


class Settings:
    SUPABASE_URL = _env("SUPABASE_URL", requerido=True)
    # Clave pública de Supabase. Supabase retira las claves "legacy" (anon
    # / service_role, en formato JWT) a principios de 2027 y las reemplaza
    # por las nuevas: la "publishable key" (sb_publishable_...) hace
    # exactamente el mismo papel que la anon key. Se usa la nueva si está
    # (SUPABASE_PUBLISHABLE_KEY, o la constante de abajo), y la anon key
    # vieja solo como respaldo mientras siga existiendo. La publishable key
    # NO es secreta (es la misma que viaja al navegador en el frontend),
    # por eso puede ir escrita en el código.
    SUPABASE_PUBLISHABLE_KEY_POR_DEFECTO = "sb_publishable_rOmf9d8RGfABs76-BhyZUQ_Ev7njWW4"
    SUPABASE_KEY = (
        _env("SUPABASE_PUBLISHABLE_KEY")
        or SUPABASE_PUBLISHABLE_KEY_POR_DEFECTO
        or _env("SUPABASE_ANON_KEY")
    )
    if not SUPABASE_KEY:
        raise RuntimeError(
            "Falta la clave pública de Supabase: SUPABASE_PUBLISHABLE_KEY (o la vieja SUPABASE_ANON_KEY). Ver .env.example"
        )

    R2_ENDPOINT_URL = _env("R2_ENDPOINT_URL", requerido=True)
    R2_ACCESS_KEY_ID = _env("R2_ACCESS_KEY_ID", requerido=True)
    R2_SECRET_ACCESS_KEY = _env("R2_SECRET_ACCESS_KEY", requerido=True)
    R2_BUCKET_NAME = _env("R2_BUCKET_NAME", requerido=True)

    # Orígenes del frontend que pueden llamar a esta API (separados por coma).
    ALLOWED_ORIGINS = [
        o.strip() for o in _env("ALLOWED_ORIGINS", "http://localhost:5173").split(",") if o.strip()
    ]

    # Cuánto tiempo queda disponible un archivo ya analizado/transcodificado
    # esperando la confirmación de subida, antes de descartarse (ver
    # app/staging.py — el archivo en sí vive en disco, no en RAM, así que
    # extender esto no vuelve a traer el problema de memoria de sesiones
    # largas; solo ocupa disco un rato más).
    STAGING_TTL_SEG = int(_env("STAGING_TTL_SEG", "5400"))  # 90 min

    # Tamaño máximo de archivo de audio aceptado en /tracks/analyze.
    MAX_UPLOAD_MB = int(_env("MAX_UPLOAD_MB", "200"))

    # --- Mercado Pago (suscripción mensual) ---
    # Todas opcionales: si no están configuradas, /suscripcion/mercadopago/*
    # devuelve un error claro en vez de romper el resto de la API. El grupo
    # puede arrancar solo con transferencia manual y activar Mercado Pago
    # después sin tocar código.
    MP_ACCESS_TOKEN = _env("MP_ACCESS_TOKEN")  # Access Token de PRODUCCIÓN o de TEST, según el momento
    MP_WEBHOOK_SECRET = _env("MP_WEBHOOK_SECRET")  # "Clave secreta" del panel Webhooks de Mercado Pago

    # Secreto compartido solo con la función SQL procesar_notificacion_mp
    # (ver sql/003_pagos.sql) — generado con `openssl rand -hex 32`, NO es
    # ninguna clave de Mercado Pago ni de Supabase.
    BACKEND_INTERNAL_SECRET = _env("BACKEND_INTERNAL_SECRET")

    # Adónde vuelve el usuario en el frontend después de autorizar el pago.
    FRONTEND_URL = _env("FRONTEND_URL", "http://localhost:5173")

    # --- Telegram: alerta instantánea de nuevo registro ---
    # Opcionales: si faltan, el endpoint de webhook responde ok pero no
    # manda nada (no rompe el registro de nadie por esto).
    TELEGRAM_BOT_TOKEN = _env("TELEGRAM_BOT_TOKEN")  # el que da @BotFather
    TELEGRAM_CHAT_ID = _env("TELEGRAM_CHAT_ID")  # el que da @userinfobot

    # Secreto compartido solo con el Database Webhook de Supabase que
    # dispara /webhooks/nuevo-registro en cada alta de perfil — generado
    # con `openssl rand -hex 32`, no es ninguna clave de Supabase.
    REGISTRO_WEBHOOK_SECRET = _env("REGISTRO_WEBHOOK_SECRET")

    # Tamaño máximo de imagen aceptada (portadas de track, herramientas DJ).
    MAX_IMAGEN_MB = int(_env("MAX_IMAGEN_MB", "8"))

    # --- Web Push: notificación real al celular cuando te arroban (@) en el chat ---
    # VAPID_PRIVATE_KEY / VAPID_PUBLIC_KEY: par de claves EC P-256 en
    # formato "raw" base64url (no PEM) — se generan UNA sola vez con
    # Python (py_vapid) y no tienen que volver a cambiar; si cambian,
    # todas las suscripciones ya guardadas quedan inválidas. La pública
    # también la necesita el frontend (VITE_VAPID_PUBLIC_KEY, mismo
    # valor exacto) para pedir la suscripción del navegador.
    VAPID_PRIVATE_KEY = _env("VAPID_PRIVATE_KEY")
    VAPID_PUBLIC_KEY = _env("VAPID_PUBLIC_KEY")
    # "sub" del JWT de VAPID — identifica quién manda la notificación
    # ante el servicio de push (Google/Mozilla/etc). Puede ser un
    # mailto: o, como acá, la URL del sitio.
    VAPID_SUBJECT = _env("VAPID_SUBJECT", "https://clubpack-web.edgarzabalacba645.workers.dev")

    # Secreto compartido solo con el trigger notificar_mencion_chat()
    # (ver sql/021_notificaciones_push.sql, guardado ahí en Vault) —
    # generado con `openssl rand -hex 32`. A diferencia de
    # BACKEND_INTERNAL_SECRET (que viaja Backend -> Postgres), este va
    # en sentido contrario: Postgres llama a ESTE backend, por eso acá
    # sí hace falta el valor en texto plano en vez de un hash.
    # YA NO SE USA (12/12/2026): el secreto se valida contra Vault desde la
    # base (sql/024). Queda leída solo para no romper un .env viejo.
    MENCION_WEBHOOK_SECRET = _env("MENCION_WEBHOOK_SECRET")

    # --- Balance de uso de Cloudflare R2 (panel de Admin) ---
    # Token de Cloudflare APARTE de las credenciales de R2 de arriba — esas
    # son para subir/bajar archivos (API compatible con S3), esta es para
    # leer estadísticas de uso vía la GraphQL Analytics API de Cloudflare.
    # Se genera a mano en dash.cloudflare.com > Mi perfil > API Tokens, con
    # el permiso de cuenta "Account Analytics" en modo "Read" — nada más
    # (no puede escribir ni borrar nada). Opcional: si falta, el endpoint
    # de uso responde con un aviso claro en vez de romper el resto de la
    # API (ver app/cloudflare_uso.py).
    CLOUDFLARE_API_TOKEN = _env("CLOUDFLARE_API_TOKEN")

    # --- Balance de ancho de banda de Render (panel de Admin) ---
    # Token de cuenta de Render (se genera en Render > Account Settings >
    # API Keys) — con esto alcanza, la API de métricas de bandwidth no
    # pide ningún scope especial aparte de estar autenticado. Opcional:
    # si falta, el endpoint de uso responde con un aviso claro en vez de
    # romper el resto de la API (ver app/render_uso.py).
    RENDER_API_KEY = _env("RENDER_API_KEY")
    # El Service ID de este mismo backend en Render (se ve en la URL del
    # servicio en el dashboard, ej. srv-xxxxxxxxxxxx) — así la consulta
    # de bandwidth apunta puntualmente a clubpack-api.
    RENDER_SERVICE_ID = _env("RENDER_SERVICE_ID")


settings = Settings()
