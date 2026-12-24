"""
Acceso mínimo a Google Drive con una cuenta de servicio (20/12/2026).

Sin librerías de Google: el token se pide firmando un JWT con la clave de
la cuenta de servicio (cryptography, que ya viene con pywebpush) y el resto
son llamadas REST con httpx. La cuenta de servicio solo ve lo que Edgar le
compartió (la carpeta de subidas), nada más de su Drive.
"""

import base64
import json
import logging
import time
from pathlib import Path

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

logger = logging.getLogger("clubpack.drive")

API = "https://www.googleapis.com/drive/v3"
CARPETA_MIME = "application/vnd.google-apps.folder"
_SCOPE = "https://www.googleapis.com/auth/drive"


def _b64(datos: bytes) -> str:
    return base64.urlsafe_b64encode(datos).rstrip(b"=").decode("ascii")


class Drive:
    def __init__(self, credencial_json: str):
        cred = json.loads(credencial_json)
        self.email = cred["client_email"]
        self._clave = serialization.load_pem_private_key(cred["private_key"].encode(), password=None)
        self._token_uri = cred.get("token_uri") or "https://oauth2.googleapis.com/token"
        self._token: str | None = None
        self._vence = 0.0
        self._http = httpx.Client(timeout=httpx.Timeout(60.0, connect=20.0))

    def cerrar(self):
        self._http.close()

    # --- token ---
    def _token_valido(self) -> str:
        if self._token and time.time() < self._vence - 120:
            return self._token
        ahora = int(time.time())
        cabecera = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
        cuerpo = _b64(json.dumps({
            "iss": self.email, "scope": _SCOPE, "aud": self._token_uri,
            "iat": ahora, "exp": ahora + 3600,
        }).encode())
        firma = self._clave.sign(f"{cabecera}.{cuerpo}".encode(), padding.PKCS1v15(), hashes.SHA256())
        resp = self._http.post(self._token_uri, data={
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": f"{cabecera}.{cuerpo}.{_b64(firma)}",
        })
        if resp.status_code != 200:
            raise RuntimeError(f"Google no aceptó la cuenta de servicio ({resp.status_code}): {resp.text[:300]}")
        datos = resp.json()
        self._token = datos["access_token"]
        self._vence = time.time() + int(datos.get("expires_in", 3600))
        return self._token

    def _h(self) -> dict:
        return {"Authorization": f"Bearer {self._token_valido()}"}

    def _check(self, resp: httpx.Response, que: str):
        if resp.status_code >= 400:
            raise RuntimeError(f"Drive: no se pudo {que} ({resp.status_code}): {resp.text[:300]}")

    # --- lectura ---
    def ver(self, file_id: str) -> dict:
        resp = self._http.get(
            f"{API}/files/{file_id}", headers=self._h(),
            params={"fields": "id,name,mimeType", "supportsAllDrives": "true"},
        )
        self._check(resp, "abrir la carpeta")
        return resp.json()

    def listar(self, carpeta_id: str) -> list[dict]:
        archivos: list[dict] = []
        token_pagina = None
        while True:
            params = {
                "q": f"'{carpeta_id}' in parents and trashed = false",
                "fields": "nextPageToken,files(id,name,mimeType,md5Checksum,size,appProperties)",
                "pageSize": "1000",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if token_pagina:
                params["pageToken"] = token_pagina
            resp = self._http.get(f"{API}/files", headers=self._h(), params=params)
            self._check(resp, "listar la carpeta")
            datos = resp.json()
            archivos += datos.get("files", [])
            token_pagina = datos.get("nextPageToken")
            if not token_pagina:
                return archivos

    def descargar(self, file_id: str, destino: Path, max_bytes: int) -> int:
        total = 0
        with self._http.stream(
            "GET", f"{API}/files/{file_id}", headers=self._h(),
            params={"alt": "media", "supportsAllDrives": "true", "acknowledgeAbuse": "true"},
            timeout=httpx.Timeout(600.0, connect=20.0),
        ) as resp:
            if resp.status_code >= 400:
                resp.read()
                self._check(resp, "bajar el archivo")
            with open(destino, "wb") as f:
                for pedazo in resp.iter_bytes(1024 * 1024):
                    total += len(pedazo)
                    if total > max_bytes:
                        raise RuntimeError("El archivo supera el tamaño máximo permitido.")
                    f.write(pedazo)
        return total

    def leer_texto(self, file_id: str) -> str:
        resp = self._http.get(
            f"{API}/files/{file_id}", headers=self._h(), params={"alt": "media", "supportsAllDrives": "true"},
        )
        self._check(resp, "leer el archivo de texto")
        return resp.content.decode("utf-8", errors="replace")

    # --- escritura ---
    def escribir_texto(self, file_id: str, texto: str):
        """Reemplaza el contenido de un archivo de texto que ya existe (la
        cuenta de servicio no tiene espacio propio en Drive: no puede crear
        archivos, sí editar los de Edgar que le compartió)."""
        resp = self._http.patch(
            f"https://www.googleapis.com/upload/drive/v3/files/{file_id}",
            headers={**self._h(), "Content-Type": "text/plain; charset=utf-8"},
            params={"uploadType": "media", "supportsAllDrives": "true", "fields": "id"},
            content=texto.encode("utf-8"),
        )
        self._check(resp, "escribir el archivo de texto")

    def crear_carpeta(self, nombre: str, padre_id: str, app_properties: dict | None = None) -> str:
        cuerpo = {"name": nombre, "mimeType": CARPETA_MIME, "parents": [padre_id]}
        if app_properties:
            cuerpo["appProperties"] = app_properties
        resp = self._http.post(
            f"{API}/files", headers=self._h(), params={"supportsAllDrives": "true", "fields": "id"},
            json=cuerpo,
        )
        self._check(resp, f"crear la carpeta {nombre}")
        return resp.json()["id"]

    def actualizar(self, file_id: str, nombre: str | None = None, app_properties: dict | None = None):
        """Cambia el nombre y/o marcas internas (appProperties, invisibles en
        Drive para Edgar) de un archivo o carpeta. No lo mueve ni lo borra."""
        cuerpo: dict = {}
        if nombre:
            cuerpo["name"] = nombre
        if app_properties:
            cuerpo["appProperties"] = app_properties
        resp = self._http.patch(
            f"{API}/files/{file_id}", headers=self._h(), params={"supportsAllDrives": "true", "fields": "id"},
            json=cuerpo,
        )
        self._check(resp, "actualizar la carpeta")

    def mover(self, file_id: str, desde_id: str, hacia_id: str, descripcion: str | None = None):
        cuerpo = {"description": descripcion[:2000]} if descripcion else {}
        resp = self._http.patch(
            f"{API}/files/{file_id}", headers=self._h(),
            params={"addParents": hacia_id, "removeParents": desde_id, "supportsAllDrives": "true", "fields": "id"},
            json=cuerpo,
        )
        self._check(resp, "mover el archivo")
