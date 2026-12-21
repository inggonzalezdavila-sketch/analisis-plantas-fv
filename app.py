"""Servidor local para Análisis de Plantas FV.

Ejecutar: python app.py
Abrir: http://127.0.0.1:8000
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sqlite3
import ssl
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
import zipfile
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from email.utils import formatdate
from http import HTTPStatus
from http.cookiejar import CookieJar
from http.cookies import SimpleCookie
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlparse
from urllib.request import HTTPCookieProcessor, HTTPSHandler, Request, build_opener
from xml.etree import ElementTree as ET

import quotes as quote_store
import google_sheets
import gallery_store
import service_store

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
SIMULATION_DIR = ROOT / "simulation_data"
SIMULATION_INDEX = SIMULATION_DIR / "sources.json"
STATIC_DIR = ROOT / "static"
DATA_DIR.mkdir(exist_ok=True)
SIMULATION_DIR.mkdir(exist_ok=True)
NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
DATA_LOCK = threading.RLock()
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_MB", "50")) * 1024 * 1024
MAX_GALLERY_REQUEST_BYTES = 5 * 1024 * 1024
SESSION_COOKIE = "fv_session"
SESSION_TTL_SECONDS = 12 * 60 * 60
LOGIN_WINDOW_SECONDS = 15 * 60
MAX_LOGIN_ATTEMPTS = 5
LOGIN_ATTEMPTS: dict[str, list[float]] = defaultdict(list)
LOGIN_LOCK = threading.Lock()
# FusionSolar limita las cuentas Northbound a pocas llamadas por ventana de
# tiempo. Conservamos plantas y reportes durante 10 minutos para evitar que
# refrescos repetidos provoquen el failCode 407.
FUSIONSOLAR_CACHE_SECONDS = 10 * 60
FUSIONSOLAR_CACHE: dict[str, object] = {"expires": 0.0, "plants": None, "overviewExpires": 0.0, "overview": None, "reports": {}, "client": None, "clientExpires": 0.0}
FUSIONSOLAR_LOCK = threading.RLock()
FUSIONSOLAR_USER_AGENT = "Mozilla/5.0 (compatible; AnalisisPlantasFV/1.0; read-only)"
SOLISCLOUD_USER_AGENT = "MLY-SolarOps/1.0 (read-only)"
SOLISCLOUD_CACHE_SECONDS = 5 * 60
SOLISCLOUD_CACHE: dict[str, object] = {"expires": 0.0, "plants": None, "inverters": {}}
SOLISCLOUD_LOCK = threading.Lock()
SOLARMAN_CACHE_SECONDS = 5 * 60
SOLARMAN_CACHE: dict[str, object] = {"expires": 0.0, "plants": None, "devices": None, "token": None, "tokenExpires": 0.0}
SOLARMAN_LOCK = threading.Lock()


class FusionSolarError(Exception):
    """Error seguro: nunca devuelve credenciales, tokens ni respuestas externas."""


class SolisCloudError(Exception):
    """Error seguro de SolisCloud: nunca expone claves ni respuestas completas."""


class SolarManError(Exception):
    """Error seguro de SOLARMAN: nunca expone AppSecret, contraseña ni token."""


def soliscloud_configuration() -> tuple[str, str, str]:
    """Lee las credenciales SolisCloud solo desde secretos del servidor."""
    base_url = os.environ.get("SOLISCLOUD_BASE_URL", "https://www.soliscloud.com:13333").rstrip("/")
    # Admitimos los nombres del panel y los nombres API ID/API Secret usados
    # literalmente por la documentación de SolisCloud.
    key_id = (os.environ.get("SOLISCLOUD_KEY_ID") or os.environ.get("SOLISCLOUD_API_ID") or "").strip()
    key_secret = (os.environ.get("SOLISCLOUD_KEY_SECRET") or os.environ.get("SOLISCLOUD_API_SECRET") or "").strip()
    parsed = urlparse(base_url)
    trusted_host = parsed.hostname and (parsed.hostname == "soliscloud.com" or parsed.hostname.endswith(".soliscloud.com"))
    if parsed.scheme != "https" or not trusted_host or not key_id or not key_secret:
        raise SolisCloudError("La conexión SolisCloud aún no está configurada en el servidor.")
    return base_url, key_id, key_secret


def soliscloud_post(path: str, payload: dict) -> dict:
    """Ejecuta una llamada HMAC-SHA1 de solo lectura contra SolisCloud."""
    base_url, key_id, key_secret = soliscloud_configuration()
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    content_md5 = base64.b64encode(hashlib.md5(body).digest()).decode("ascii")
    # Hay dos variantes publicadas por SolisCloud: algunos ejemplos firman
    # application/json y otros application/json;charset=UTF-8. Probamos las
    # variantes documentadas solo cuando el servidor rechaza la autenticación.
    content_types = [
        ("application/json;charset=UTF-8", "application/json;charset=UTF-8"),
        ("application/json", "application/json"),
        # Compatibilidad con el ejemplo Python publicado por SolisCloud,
        # que muestra un espacio delante del tercer elemento firmado.
        ("application/json;charset=UTF-8", " application/json;charset=UTF-8"),
    ]
    last_auth_error = False
    for content_type, signed_content_type in content_types:
        date_header = formatdate(usegmt=True)
        sign_string = f"POST\n{content_md5}\n{signed_content_type}\n{date_header}\n{path}"
        signature = base64.b64encode(hmac.new(key_secret.encode("utf-8"), sign_string.encode("utf-8"), hashlib.sha1).digest()).decode("ascii")
        headers = {
            "Content-MD5": content_md5,
            "Content-Type": content_type,
            "Date": date_header,
            "Authorization": f"API {key_id}:{signature}",
            "Accept": "application/json",
            "User-Agent": SOLISCLOUD_USER_AGENT,
        }
        request = Request(base_url + path, data=body, headers=headers, method="POST")
        try:
            with build_opener().open(request, timeout=15) as response:
                raw = response.read(1_000_000)
                parsed = json.loads(raw.decode("utf-8"))
            break
        except HTTPError as error:
            if error.code in {401, 403}:
                last_auth_error = True
                continue
            if error.code == 429:
                raise SolisCloudError("SolisCloud limitó temporalmente las consultas. Espera unos minutos e intenta de nuevo.")
            raise SolisCloudError("SolisCloud no pudo completar la consulta en este momento.")
        except (URLError, TimeoutError, OSError):
            raise SolisCloudError("No fue posible comunicarse con SolisCloud. Intenta nuevamente en unos minutos.")
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise SolisCloudError("SolisCloud devolvió una respuesta no reconocida.")
    else:
        if last_auth_error:
            raise SolisCloudError("SolisCloud rechazó la autenticación. Verifica que la API esté activada y que la clave sea vigente.")
        raise SolisCloudError("SolisCloud no pudo completar la consulta en este momento.")
    if not isinstance(parsed, dict) or parsed.get("success") is False or str(parsed.get("code", "0")) not in {"0", "200"}:
        raise SolisCloudError("SolisCloud devolvió un error al consultar los datos.")
    return parsed


def soliscloud_records(response: dict) -> list[dict]:
    """Normaliza las respuestas paginadas del API sin exponer el payload original."""
    data = response.get("data") or {}
    page = data.get("page") if isinstance(data, dict) else None
    records = page.get("records", []) if isinstance(page, dict) else data
    return records if isinstance(records, list) else []


def soliscloud_plants() -> list[dict]:
    with SOLISCLOUD_LOCK:
        if SOLISCLOUD_CACHE["plants"] is not None and float(SOLISCLOUD_CACHE["expires"]) > time.time():
            return SOLISCLOUD_CACHE["plants"]
    records = soliscloud_records(soliscloud_post("/v1/api/userStationList", {"pageNo": 1, "pageSize": 100}))
    plants = [{
        "id": record.get("id"),
        "name": record.get("stationName") or "Planta sin nombre",
        "plantId": record.get("plantId"),
        "capacity": record.get("capacity"),
        "power": record.get("power"),
        "dayEnergy": record.get("dayEnergy"),
        "monthEnergy": record.get("monthEnergy"),
        "yearEnergy": record.get("yearEnergy"),
        "allEnergy": record.get("allEnergy"),
        "state": record.get("state"),
        "dataTimestamp": record.get("dataTimestamp"),
    } for record in records if isinstance(record, dict)]
    with SOLISCLOUD_LOCK:
        SOLISCLOUD_CACHE["plants"] = plants
        SOLISCLOUD_CACHE["expires"] = time.time() + SOLISCLOUD_CACHE_SECONDS
    return plants


def soliscloud_inverters(plant_id: str | None = None) -> list[dict]:
    key = plant_id or "__all__"
    with SOLISCLOUD_LOCK:
        cached = SOLISCLOUD_CACHE["inverters"].get(key)
        if cached and cached["expires"] > time.time():
            return cached["records"]
    payload = {"stationId": plant_id} if plant_id else {}
    payload.update({"pageNo": 1, "pageSize": 100})
    records = soliscloud_records(soliscloud_post("/v1/api/inverterList", payload))
    inverters = [{
        "id": record.get("id"),
        "sn": record.get("sn"),
        "plantId": record.get("stationId"),
        "plantName": record.get("stationName"),
        "capacity": record.get("power"),
        "todayEnergy": record.get("etoday"),
        "totalEnergy": record.get("etotal"),
        "power": record.get("pac"),
        "state": record.get("state"),
        "dataTimestamp": record.get("dataTimestamp"),
        "model": record.get("productModel"),
    } for record in records if isinstance(record, dict)]
    with SOLISCLOUD_LOCK:
        SOLISCLOUD_CACHE["inverters"][key] = {"expires": time.time() + SOLISCLOUD_CACHE_SECONDS, "records": inverters}
    return inverters


def solarman_configuration() -> tuple[str, str, str, str, str, str]:
    """Lee la configuración SOLARMAN solo desde secretos del servidor."""
    base_url = os.environ.get("SOLARMAN_BASE_URL", "https://globalapi.solarmanpv.com").rstrip("/")
    app_id = (os.environ.get("SOLARMAN_APP_ID") or "").strip()
    app_secret = (os.environ.get("SOLARMAN_APP_SECRET") or "").strip()
    email = (os.environ.get("SOLARMAN_EMAIL") or "").strip()
    password_sha256 = (os.environ.get("SOLARMAN_PASSWORD_SHA256") or "").strip().lower()
    org_id = (os.environ.get("SOLARMAN_ORG_ID") or "").strip()
    parsed = urlparse(base_url)
    trusted_host = parsed.hostname and (parsed.hostname == "solarmanpv.com" or parsed.hostname.endswith(".solarmanpv.com"))
    if parsed.scheme != "https" or not trusted_host or not app_id or not app_secret or not email or not re.fullmatch(r"[0-9a-f]{64}", password_sha256):
        raise SolarManError("La conexión SOLARMAN aún no está configurada en el servidor.")
    return base_url, app_id, app_secret, email, password_sha256, org_id


def solarman_post(path: str, payload: dict, token: str | None = None) -> dict:
    """Consulta SOLARMAN OpenAPI en modo lectura."""
    base_url, app_id, app_secret, email, password_sha256, org_id = solarman_configuration()
    headers = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "MLY-SolarOps/1.0 (read-only)"}
    query = "?language=en"
    if path == "/account/v1.0/token":
        query = f"?appId={quote(app_id)}&language=en"
        body = {"email": email, "appSecret": app_secret, "password": password_sha256}
        if org_id:
            body["orgId"] = int(org_id) if org_id.isdigit() else org_id
    else:
        if not token:
            raise SolarManError("SOLARMAN no entregó una sesión válida.")
        headers["Authorization"] = f"bearer {token}"
        body = payload
    request = Request(base_url + path + query, data=json.dumps(body, separators=(",", ":")).encode("utf-8"), headers=headers, method="POST")
    try:
        with build_opener().open(request, timeout=20) as response:
            parsed = json.loads(response.read(2_000_000).decode("utf-8"))
    except HTTPError as error:
        if error.code in {401, 403}:
            raise SolarManError("SOLARMAN rechazó la autenticación. Verifica AppId, AppSecret, correo y contraseña SHA-256.")
        if error.code == 429:
            raise SolarManError("SOLARMAN limitó temporalmente las consultas. Espera unos minutos e intenta de nuevo.")
        raise SolarManError("SOLARMAN no pudo completar la consulta.")
    except (URLError, TimeoutError, OSError):
        raise SolarManError("No fue posible comunicarse con SOLARMAN en este momento.")
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise SolarManError("SOLARMAN devolvió una respuesta no reconocida.")
    code_value = parsed.get("code", "10000") if isinstance(parsed, dict) else "-1"
    # SOLARMAN documenta respuestas exitosas con `success: true` y
    # `code: null`; por eso null no debe tratarse como error.
    success = parsed.get("success") if isinstance(parsed, dict) else False
    code = str(code_value)
    is_error = success is False or (code_value is not None and code not in {"0", "10000", "200"})
    if is_error:
        detail = ""
        if isinstance(parsed, dict):
            detail = parsed.get("msg") or parsed.get("message") or parsed.get("error") or ""
        known = {
            "2101022": "la cuenta requiere un orgId/empresa o el AppId no corresponde al tipo de cuenta",
            "2101023": "acceso denegado para este AppId o usuario",
            "2101025": "autenticación fallida; revisa AppId, AppSecret, correo y hash SHA-256",
        }
        detail = known.get(code, detail)
        suffix = f": {detail}" if detail else ""
        raise SolarManError(f"SOLARMAN devolvió un error de consulta (código {code}){suffix}.")
    return parsed


def solarman_token() -> str:
    now = time.time()
    with SOLARMAN_LOCK:
        token = SOLARMAN_CACHE.get("token")
        if token and float(SOLARMAN_CACHE.get("tokenExpires", 0)) > now + 60:
            return str(token)
    response = solarman_post("/account/v1.0/token", {})
    # El endpoint de token devuelve access_token en la respuesta raíz (no en
    # `data`), aunque algunas versiones lo anidan dentro de `data`.
    data = response.get("data") if isinstance(response, dict) else None
    token = response.get("access_token") if isinstance(response, dict) else None
    token = token or (response.get("accessToken") if isinstance(response, dict) else None)
    token = token or (data.get("access_token") if isinstance(data, dict) else None)
    token = token or (data.get("accessToken") if isinstance(data, dict) else None)
    if not token:
        raise SolarManError("SOLARMAN no entregó un token de acceso.")
    with SOLARMAN_LOCK:
        SOLARMAN_CACHE["token"] = token
        SOLARMAN_CACHE["tokenExpires"] = now + 3600
    return str(token)


def solarman_records(response: dict, keys: tuple[str, ...]) -> list[dict]:
    data = response.get("data") if isinstance(response, dict) else None
    # Las interfaces de estaciones devuelven stationList/deviceList en la
    # respuesta raíz (no dentro de data), según la documentación oficial.
    candidates = [response] if isinstance(response, dict) else []
    candidates += [data] if isinstance(data, dict) else []
    candidates += [data.get(key) for key in keys] if isinstance(data, dict) else []
    for candidate in candidates:
        if isinstance(candidate, list):
            return [item for item in candidate if isinstance(item, dict)]
        if isinstance(candidate, dict):
            for key in ("records", "list", "stationList", "deviceList"):
                value = candidate.get(key)
                if isinstance(value, list):
                    return [item for item in value if isinstance(item, dict)]
    return []


def solarman_plants() -> list[dict]:
    with SOLARMAN_LOCK:
        if SOLARMAN_CACHE["plants"] is not None and float(SOLARMAN_CACHE["expires"]) > time.time():
            return SOLARMAN_CACHE["plants"]
    token = solarman_token()
    response = solarman_post("/station/v1.0/list", {"page": 1, "size": 100}, token)
    records = solarman_records(response, ("stationList", "stations"))
    plants = [{"id": record.get("id") or record.get("stationId"), "name": record.get("name") or record.get("stationName") or "Planta sin nombre", "power": record.get("generationPower") or record.get("power"), "dayEnergy": record.get("generationToday") or record.get("dayEnergy"), "totalEnergy": record.get("generationTotal") or record.get("totalEnergy"), "state": record.get("state") or record.get("status")} for record in records]
    with SOLARMAN_LOCK:
        SOLARMAN_CACHE["plants"] = plants
        SOLARMAN_CACHE["expires"] = time.time() + SOLARMAN_CACHE_SECONDS
    return plants


def solarman_devices() -> list[dict]:
    with SOLARMAN_LOCK:
        if SOLARMAN_CACHE["devices"] is not None and float(SOLARMAN_CACHE["expires"]) > time.time():
            return SOLARMAN_CACHE["devices"]
    token = solarman_token()
    response = solarman_post("/station/v1.0/device", {"page": 1, "size": 100}, token)
    records = solarman_records(response, ("deviceList", "devices"))
    devices = [{"id": record.get("id") or record.get("deviceId"), "sn": record.get("deviceSn") or record.get("sn"), "plantId": record.get("stationId") or record.get("plantId"), "name": record.get("deviceName") or record.get("name"), "type": record.get("deviceType"), "state": record.get("deviceState") or record.get("state")} for record in records]
    with SOLARMAN_LOCK:
        SOLARMAN_CACHE["devices"] = devices
        SOLARMAN_CACHE["expires"] = time.time() + SOLARMAN_CACHE_SECONDS
    return devices


def fusionsolar_configuration() -> tuple[str, str, str]:
    """Obtiene la configuración exclusivamente desde secretos del servidor."""
    base_url = os.environ.get("FUSIONSOLAR_BASE_URL", "").rstrip("/")
    username = os.environ.get("FUSIONSOLAR_USERNAME", "")
    system_code = os.environ.get("FUSIONSOLAR_SYSTEM_CODE", "")
    parsed = urlparse(base_url)
    trusted_host = parsed.hostname and parsed.hostname.endswith(".fusionsolar.huawei.com")
    if parsed.scheme != "https" or not trusted_host or not username or not system_code:
        raise FusionSolarError("La conexión FusionSolar aún no está configurada de forma segura en Render.")
    return base_url, username, system_code


def fusionsolar_post(opener, url: str, payload: dict, token: str | None = None):
    headers = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": FUSIONSOLAR_USER_AGENT}
    if token:
        headers["XSRF-TOKEN"] = token
    request = Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    try:
        with opener.open(request, timeout=12) as response:
            raw = response.read(1_000_000)
            try:
                body = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise FusionSolarError("FusionSolar devolvió una respuesta no reconocida. Intenta nuevamente.")
            return body, response.headers
    except HTTPError as error:
        if error.code in {401, 402, 403}:
            raise FusionSolarError("FusionSolar rechazó el acceso. Verifica que la cuenta API esté activa y autorizada para las plantas.")
        if error.code == 407:
            raise FusionSolarError("FusionSolar limitó temporalmente las consultas. Espera unos minutos e intenta de nuevo.")
        raise FusionSolarError("FusionSolar no pudo completar la consulta en este momento.")
    except URLError as error:
        reason = str(error.reason).lower()
        if "certificate" in reason or "ssl" in reason:
            raise FusionSolarError("No se pudo establecer una conexión TLS válida con FusionSolar. Intenta de nuevo o revisa la región configurada.")
        if "timed out" in reason or "timeout" in reason:
            raise FusionSolarError("FusionSolar tardó demasiado en responder. Intenta de nuevo en unos minutos.")
        raise FusionSolarError("FusionSolar cerró la conexión. Verifica que la cuenta API esté activa y que se use la región correcta.")
    except (TimeoutError, OSError):
        raise FusionSolarError("No fue posible comunicarse con FusionSolar. Verifica la conexión e intenta nuevamente.")


def prepare_fusionsolar_session(opener, base_url: str) -> None:
    """Recoge las cookies públicas del portal antes del inicio de sesión de API."""
    request = Request(base_url + "/", headers={"User-Agent": FUSIONSOLAR_USER_AGENT, "Accept": "text/html"})
    try:
        with opener.open(request, timeout=12):
            pass
    except (HTTPError, URLError, TimeoutError, OSError):
        # El login de API sigue siendo la comprobación definitiva y entrega un error seguro.
        pass


def fusionsolar_authenticated_client():
    """Reutiliza una sesión temporal para no volver a iniciar sesión en cada consulta."""
    now = time.time()
    with FUSIONSOLAR_LOCK:
        cached_client = FUSIONSOLAR_CACHE.get("client")
        if cached_client is not None and now < float(FUSIONSOLAR_CACHE.get("clientExpires", 0.0)):
            return cached_client
    base_url, username, system_code = fusionsolar_configuration()
    cookies = CookieJar()
    tls_context = ssl.create_default_context()
    tls_context.minimum_version = ssl.TLSVersion.TLSv1_2
    tls_context.maximum_version = ssl.TLSVersion.TLSv1_2
    opener = build_opener(HTTPCookieProcessor(cookies), HTTPSHandler(context=tls_context))
    prepare_fusionsolar_session(opener, base_url)
    login, login_headers = fusionsolar_post(
        opener, f"{base_url}/thirdData/login", {"userName": username, "systemCode": system_code}
    )
    if not isinstance(login, dict) or not login.get("success"):
        code = login.get("failCode") or login.get("errorCode") or login.get("code") if isinstance(login, dict) else None
        if str(code) == "407":
            raise FusionSolarError("FusionSolar limitó temporalmente el inicio de sesión (código 407). Espera 10 minutos antes de reintentar.")
        suffix = f" Código reportado: {str(code)[:40]}." if code not in {None, ""} else ""
        raise FusionSolarError("FusionSolar no aceptó la cuenta API. Revisa usuario, contraseña, vigencia y permisos." + suffix)
    token = login_headers.get("XSRF-TOKEN")
    if not token:
        token = next((cookie.value for cookie in cookies if cookie.name.upper() == "XSRF-TOKEN"), None)
    if not token:
        raise FusionSolarError("FusionSolar no entregó una sesión válida. Revisa que las Interfaces API básicas sigan activas.")
    client = (base_url, opener, token)
    with FUSIONSOLAR_LOCK:
        # La sesión/cookie de FusionSolar suele ser válida más tiempo, pero
        # renovamos antes de 10 minutos para no usar una sesión vencida.
        FUSIONSOLAR_CACHE["client"] = client
        FUSIONSOLAR_CACHE["clientExpires"] = time.time() + FUSIONSOLAR_CACHE_SECONDS
    return client


def station_list(response: dict) -> list[dict]:
    raw_data = response.get("data")
    if isinstance(raw_data, dict):
        for key in ("list", "stations", "stationList"):
            if isinstance(raw_data.get(key), list):
                raw_data = raw_data[key]
                break
        else:
            # Algunas respuestas devuelven las estaciones indexadas por código
            # en vez de una lista. Conservamos ese código para que la selección
            # de varias plantas siga siendo determinista.
            raw_data = [dict(value, stationCode=key) for key, value in raw_data.items() if isinstance(value, dict)]
    if not isinstance(raw_data, list):
        return []
    plants = []
    for item in raw_data:
        if not isinstance(item, dict):
            continue
        name = item.get("stationName") or item.get("name")
        code = item.get("stationCode") or item.get("code")
        if isinstance(name, str) and name.strip():
            plants.append({"name": name.strip(), "code": str(code) if code is not None else ""})
    return plants


def fusionsolar_station_list_error(response: object) -> FusionSolarError:
    """Expone solo un código técnico seguro cuando FusionSolar rechaza el listado."""
    if not isinstance(response, dict):
        return FusionSolarError("FusionSolar respondió con un formato no válido al consultar las plantas.")
    code = response.get("failCode") or response.get("errorCode") or response.get("code")
    if str(code) == "407":
        return FusionSolarError("FusionSolar limitó temporalmente las consultas (código 407). Espera 10 minutos antes de volver a consultar.")
    suffix = f" Código reportado: {str(code)[:40]}." if code not in {None, ""} else ""
    return FusionSolarError("FusionSolar no autorizó el listado de plantas." + suffix)


def fusionsolar_plants() -> list[dict]:
    """Lista plantas autorizadas con la API básica, sin llamadas de control."""
    now = time.time()
    with FUSIONSOLAR_LOCK:
        cached = FUSIONSOLAR_CACHE.get("plants")
        if cached is not None and now < float(FUSIONSOLAR_CACHE["expires"]):
            return cached
        try:
            base_url, opener, token = fusionsolar_authenticated_client()
            response, _ = fusionsolar_post(opener, f"{base_url}/thirdData/getStationList", {}, token)
            if not isinstance(response, dict) or not response.get("success"):
                raise fusionsolar_station_list_error(response)
        except FusionSolarError as error:
            # Si el proveedor limita temporalmente el listado, una lista
            # autorizada previamente sigue siendo válida para reportes.
            stale = FUSIONSOLAR_CACHE.get("plants")
            if stale is not None and "407" in str(error):
                FUSIONSOLAR_CACHE["expires"] = now + FUSIONSOLAR_CACHE_SECONDS
                return stale
            raise
        plants = station_list(response)
        FUSIONSOLAR_CACHE["plants"] = plants
        FUSIONSOLAR_CACHE["expires"] = now + FUSIONSOLAR_CACHE_SECONDS
        return plants


def metric_number(value):
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str) and re.fullmatch(r"[+-]?\d+(?:\.\d+)?", value.strip()):
        return float(value)
    return None


def metric_value_and_key(item: dict, *keys: str):
    """Obtiene un KPI numérico y el nombre exacto con que FusionSolar lo entregó."""
    expected = {re.sub(r"[^a-z0-9]", "", key.lower()) for key in keys}
    sources = (item, item.get("dataItemMap", {}))
    for source in sources:
        if isinstance(source, dict):
            for key, value in source.items():
                normalized = re.sub(r"[^a-z0-9]", "", str(key).lower())
                if normalized in expected:
                    numeric = metric_number(value)
                    if numeric is not None:
                        return numeric, str(key)
    return None, None


def metric_value(item: dict, *keys: str):
    return metric_value_and_key(item, *keys)[0]


def metric_keys(item: dict) -> list[str]:
    """Expone únicamente nombres de indicadores para diagnóstico; nunca valores ni secretos."""
    keys = set()
    for source in (item, item.get("dataItemMap", {})):
        if isinstance(source, dict):
            keys.update(str(key) for key in source if key not in {"stationCode", "code"})
    return sorted(keys)


def fusionsolar_inverter_power(base_url: str, opener, token: str, plants: list[dict]) -> dict[str, float]:
    """Suma la potencia activa de inversores cuando el KPI de planta no la incluye."""
    codes = [plant["code"] for plant in plants if plant["code"]]
    if not codes:
        return {}
    try:
        devices_response, _ = fusionsolar_post(
            opener, f"{base_url}/thirdData/getDevList", {"stationCodes": ",".join(codes)}, token
        )
        if not isinstance(devices_response, dict) or not devices_response.get("success"):
            return {}
        raw_devices = devices_response.get("data")
        if isinstance(raw_devices, dict):
            raw_devices = raw_devices.get("list") or raw_devices.get("devices") or raw_devices.get("data") or []
        if not isinstance(raw_devices, list):
            return {}
        device_station: dict[str, str] = {}
        by_type: dict[int, list[str]] = defaultdict(list)
        inverter_words = ("inverter", "inversor", "sun2000")
        for device in raw_devices:
            if not isinstance(device, dict):
                continue
            device_id = device.get("devId") or device.get("deviceId") or device.get("id")
            raw_device_type = device.get("devTypeId") or device.get("deviceTypeId")
            try:
                device_type = int(raw_device_type)
            except (TypeError, ValueError):
                continue
            station_code = str(device.get("stationCode") or device.get("code") or "")
            label = " ".join(str(device.get(key) or "") for key in ("devName", "deviceName", "name", "model", "devTypeName")).lower()
            if not device_id or not station_code or not any(word in label for word in inverter_words):
                continue
            device_id = str(device_id)
            device_station[device_id] = station_code
            by_type[device_type].append(device_id)
        power_by_station: dict[str, float] = defaultdict(float)
        for device_type, device_ids in by_type.items():
            response, _ = fusionsolar_post(
                opener,
                f"{base_url}/thirdData/getDevRealKpi",
                {"devIds": ",".join(device_ids), "devTypeId": device_type},
                token,
            )
            if not isinstance(response, dict) or not response.get("success"):
                continue
            for item in report_records(response):
                device_id = str(item.get("devId") or item.get("deviceId") or item.get("id") or "")
                station_code = str(item.get("stationCode") or device_station.get(device_id) or "")
                power = metric_value(
                    item,
                    "active_power", "activePower", "active_power_kw", "activePowerKw",
                    "inverter_power", "inverterPower", "output_power", "outputPower", "power",
                )
                if station_code and power is not None:
                    power_by_station[station_code] += power
        return {code: round(power, 3) for code, power in power_by_station.items()}
    except FusionSolarError:
        return {}


def fusionsolar_overview() -> list[dict]:
    """Consulta KPI actuales de planta; no invoca control, escritura ni configuración."""
    now = time.time()
    with FUSIONSOLAR_LOCK:
        cached = FUSIONSOLAR_CACHE.get("overview")
        if cached is not None and now < float(FUSIONSOLAR_CACHE["overviewExpires"]):
            return cached
        plants = fusionsolar_plants()
        base_url, opener, token = fusionsolar_authenticated_client()
        codes = [plant["code"] for plant in plants if plant["code"]]
        if not codes:
            return plants
        kpi_response, _ = fusionsolar_post(
            opener, f"{base_url}/thirdData/getStationRealKpi", {"stationCodes": ",".join(codes)}, token
        )
        if not isinstance(kpi_response, dict) or not kpi_response.get("success"):
            raise FusionSolarError("La conexión funcionó, pero FusionSolar no entregó los indicadores en tiempo real.")
        raw_kpis = kpi_response.get("data")
        if isinstance(raw_kpis, dict):
            raw_kpis = raw_kpis.get("list") or raw_kpis.get("stations") or raw_kpis.get("data") or raw_kpis
        if isinstance(raw_kpis, dict):
            raw_kpis = [dict(value, stationCode=key) for key, value in raw_kpis.items() if isinstance(value, dict)]
        if not isinstance(raw_kpis, list):
            raw_kpis = []
        kpis_by_code = {str(item.get("stationCode") or item.get("code")): item for item in raw_kpis if isinstance(item, dict)}
        health_names = {1: "Desconectada", 2: "Con alerta", 3: "Normal"}
        active_power_by_code = {
            plant["code"]: metric_value(
                kpis_by_code.get(plant["code"], {}),
                "active_power", "activePower", "active_power_kw", "activePowerKw",
                "inverter_power", "inverterPower", "inverter_power_kw", "inverterPowerKw",
                "pv_power", "pvPower", "pv_power_kw", "pvPowerKw", "output_power", "outputPower", "power",
            )
            for plant in plants
        }
        if any(power is None for power in active_power_by_code.values()):
            device_power = fusionsolar_inverter_power(base_url, opener, token, plants)
            for code, power in device_power.items():
                if active_power_by_code.get(code) is None:
                    active_power_by_code[code] = power
        overview = []
        for plant in plants:
            kpi = kpis_by_code.get(plant["code"], {})
            health = metric_value(kpi, "real_health_state", "realHealthState")
            active_power = active_power_by_code.get(plant["code"])
            overview.append({
                **plant,
                "activePower": active_power,
                "availableKpis": metric_keys(kpi) if active_power is None else [],
                "dayGeneration": metric_value(kpi, "day_power", "dayPower"),
                "dayUseEnergy": metric_value(kpi, "day_use_energy", "dayUseEnergy"),
                "dayOnGridEnergy": metric_value(kpi, "day_on_grid_energy", "dayOnGridEnergy"),
                "monthGeneration": metric_value(kpi, "month_power", "monthPower"),
                "totalGeneration": metric_value(kpi, "total_power", "totalPower"),
                "health": health_names.get(health, "Sin estado reportado"),
            })
        FUSIONSOLAR_CACHE["plants"] = plants
        FUSIONSOLAR_CACHE["expires"] = now + FUSIONSOLAR_CACHE_SECONDS
        FUSIONSOLAR_CACHE["overview"] = overview
        FUSIONSOLAR_CACHE["overviewExpires"] = now + 60
        return overview


def report_records(response: dict) -> list[dict]:
    raw_data = response.get("data")
    if isinstance(raw_data, dict):
        if raw_data.get("stationCode") or raw_data.get("code"):
            raw_data = [raw_data]
        else:
            nested = raw_data.get("list") or raw_data.get("data")
            if isinstance(nested, list):
                raw_data = nested
            elif isinstance(nested, dict):
                raw_data = [dict(value, stationCode=key) for key, value in nested.items() if isinstance(value, dict)]
            else:
                # En consultas de más de una planta FusionSolar puede devolver
                # {"codigoPlanta": {...}} directamente. El formato de una sola
                # planta suele ser una lista, por eso ambos casos deben aceptarse.
                raw_data = [dict(value, stationCode=key) for key, value in raw_data.items() if isinstance(value, dict)]
    return [item for item in raw_data if isinstance(item, dict)] if isinstance(raw_data, list) else []


def selected_fusionsolar_plants(plants: list[dict], selected_codes: list[str] | None) -> list[dict]:
    """Limita la consulta a plantas que la cuenta API ya tiene autorizadas."""
    if not selected_codes:
        return plants
    requested = set(selected_codes)
    available = {plant["code"] for plant in plants if plant["code"]}
    if not requested <= available:
        raise FusionSolarError("Una de las plantas seleccionadas ya no está autorizada para esta cuenta API.")
    return [plant for plant in plants if plant["code"] in requested]


def fusionsolar_daily_report(report_date: date, selected_codes: list[str] | None = None) -> dict:
    """Obtiene KPI horarios de una fecha, sin pedir datos de control de equipos."""
    today_colombia = datetime.now(timezone(timedelta(hours=-5))).date()
    if report_date > today_colombia:
        raise FusionSolarError("Selecciona una fecha de hoy o anterior.")
    cache_key = f"hour:{report_date.isoformat()}:{','.join(sorted(selected_codes or []))}"
    now = time.time()
    with FUSIONSOLAR_LOCK:
        cached = FUSIONSOLAR_CACHE["reports"].get(cache_key)
        if cached and now < cached["expires"]:
            return cached["data"]
        plants = selected_fusionsolar_plants(fusionsolar_plants(), selected_codes)
        base_url, opener, token = fusionsolar_authenticated_client()
        codes = [plant["code"] for plant in plants if plant["code"]]
        if not codes:
            return {"date": cache_key, "plants": []}
        colombia_time = datetime.combine(report_date, datetime.min.time(), tzinfo=timezone(timedelta(hours=-5)))
        response, _ = fusionsolar_post(
            opener,
            f"{base_url}/thirdData/getKpiStationHour",
            {"stationCodes": ",".join(codes), "collectTime": int(colombia_time.timestamp() * 1000)},
            token,
        )
        if not isinstance(response, dict) or not response.get("success"):
            raise FusionSolarError("FusionSolar no entregó el reporte horario para esa fecha.")
        records_by_code = defaultdict(list)
        for item in report_records(response):
            code = str(item.get("stationCode") or item.get("code") or "")
            timestamp = item.get("collectTime")
            if not isinstance(timestamp, (int, float)):
                continue
            when = datetime.fromtimestamp(timestamp / 1000, tz=timezone.utc).astimezone(timezone(timedelta(hours=-5)))
            if when.date() != report_date:
                continue
            radiation, radiation_kpi = metric_value_and_key(
                item,
                "irradiance", "irradiance_wm2", "irradianceWm2",
                "solar_irradiance", "solarIrradiance", "radiation_intensity",
                "radiationIntensity", "solar_radiation", "solarRadiation",
            )
            records_by_code[code].append({
                "time": when.strftime("%H:%M"),
                "generation": metric_value(item, "inverter_power", "inverterPower", "pv_power", "pvPower"),
                "grid": metric_value(item, "ongrid_power", "ongridPower"),
                "theoretical": metric_value(item, "theory_power", "theoryPower"),
                "radiation": radiation,
                "radiationKpi": radiation_kpi,
            })
        report_plants = []
        for plant in plants:
            points = sorted(records_by_code[plant["code"]], key=lambda point: point["time"])
            generation_values = [point["generation"] for point in points if point["generation"] is not None]
            grid_values = [point["grid"] for point in points if point["grid"] is not None]
            peak_point = max(
                (point for point in points if point["generation"] is not None),
                key=lambda point: point["generation"],
                default=None,
            )
            report_plants.append({
                "name": plant["name"],
                "points": points,
                "intervals": len(points),
                "generation": round(sum(generation_values), 3) if generation_values else None,
                "grid": round(sum(grid_values), 3) if grid_values else None,
                "peak": round(peak_point["generation"], 3) if peak_point else None,
                "peakTime": peak_point["time"] if peak_point else None,
            })
        result = {"date": report_date.isoformat(), "plants": report_plants}
        FUSIONSOLAR_CACHE["reports"][cache_key] = {"expires": now + FUSIONSOLAR_CACHE_SECONDS, "data": result}
        return result


def month_start(value: date) -> date:
    return value.replace(day=1)


def next_month(value: date) -> date:
    return date(value.year + (value.month == 12), 1 if value.month == 12 else value.month + 1, 1)


def fusionsolar_range_report(start_date: date, end_date: date, selected_codes: list[str] | None = None) -> dict:
    """Obtiene producción diaria para un rango corto, usando solo consultas de lectura."""
    today_colombia = datetime.now(timezone(timedelta(hours=-5))).date()
    if start_date > end_date:
        raise FusionSolarError("La fecha inicial debe ser anterior o igual a la fecha final.")
    if end_date > today_colombia:
        raise FusionSolarError("Selecciona fechas de hoy o anteriores.")
    if (end_date - start_date).days + 1 > 31:
        raise FusionSolarError("El rango máximo es de 31 días para mantener el detalle diario y respetar FusionSolar.")
    cache_key = f"range:{start_date.isoformat()}:{end_date.isoformat()}:{','.join(sorted(selected_codes or []))}"
    now = time.time()
    with FUSIONSOLAR_LOCK:
        cached = FUSIONSOLAR_CACHE["reports"].get(cache_key)
        if cached and now < cached["expires"]:
            return cached["data"]
        plants = selected_fusionsolar_plants(fusionsolar_plants(), selected_codes)
        base_url, opener, token = fusionsolar_authenticated_client()
        codes = [plant["code"] for plant in plants if plant["code"]]
        if not codes:
            return {"startDate": start_date.isoformat(), "endDate": end_date.isoformat(), "plants": []}
        records_by_code: dict[str, list[dict]] = defaultdict(list)
        colombia = timezone(timedelta(hours=-5))
        cursor = month_start(start_date)
        while cursor <= end_date:
            collect_time = datetime.combine(cursor, datetime.min.time(), tzinfo=colombia)
            response, _ = fusionsolar_post(
                opener,
                f"{base_url}/thirdData/getKpiStationDay",
                {"stationCodes": ",".join(codes), "collectTime": int(collect_time.timestamp() * 1000)},
                token,
            )
            if not isinstance(response, dict) or not response.get("success"):
                raise FusionSolarError("FusionSolar no entregó producción diaria para el rango solicitado.")
            for item in report_records(response):
                code = str(item.get("stationCode") or item.get("code") or "")
                timestamp = item.get("collectTime")
                if not isinstance(timestamp, (int, float)):
                    continue
                when = datetime.fromtimestamp(timestamp / 1000, tz=timezone.utc).astimezone(colombia).date()
                if not start_date <= when <= end_date:
                    continue
                records_by_code[code].append({
                    "date": when.isoformat(),
                    "generation": metric_value(item, "inverter_power", "inverterPower", "pv_power", "pvPower"),
                    "grid": metric_value(item, "ongrid_power", "ongridPower"),
                })
            cursor = next_month(cursor)
        report_plants = []
        for plant in plants:
            points = sorted(records_by_code[plant["code"]], key=lambda point: point["date"])
            generation_values = [point["generation"] for point in points if point["generation"] is not None]
            grid_values = [point["grid"] for point in points if point["grid"] is not None]
            peak_point = max(
                (point for point in points if point["generation"] is not None),
                key=lambda point: point["generation"],
                default=None,
            )
            report_plants.append({
                "name": plant["name"],
                "days": len(points),
                "points": points,
                "generation": round(sum(generation_values), 3) if generation_values else None,
                "grid": round(sum(grid_values), 3) if grid_values else None,
                "peak": round(peak_point["generation"], 3) if peak_point else None,
                "peakDate": peak_point["date"] if peak_point else None,
            })
        result = {"startDate": start_date.isoformat(), "endDate": end_date.isoformat(), "plants": report_plants}
        FUSIONSOLAR_CACHE["reports"][cache_key] = {"expires": now + FUSIONSOLAR_CACHE_SECONDS, "data": result}
        return result


def auth_required() -> bool:
    """En Render se protege por defecto; localmente puede iniciarse sin usuarios."""
    default = "true" if os.environ.get("PORT") else "false"
    return os.environ.get("AUTH_REQUIRED", default).lower() in {"1", "true", "yes"}


def configured_users() -> dict[str, dict[str, str]]:
    """Usuarios declarados únicamente como secreto APP_USERS_JSON en Render."""
    try:
        raw_users = json.loads(os.environ.get("APP_USERS_JSON", "{}"))
    except json.JSONDecodeError:
        return {}
    if not isinstance(raw_users, dict):
        return {}
    users = {}
    for username, details in raw_users.items():
        if not isinstance(username, str) or not isinstance(details, dict):
            continue
        password = details.get("password")
        role = details.get("role", "viewer")
        if isinstance(password, str) and role in {"admin", "technician", "viewer"}:
            users[username] = {"password": password, "role": role}
    return users


def auth_is_configured() -> bool:
    return bool(os.environ.get("APP_SESSION_SECRET")) and bool(configured_users())


def column_index(cell_reference: str) -> int:
    letters = re.match(r"[A-Z]+", cell_reference).group(0)
    result = 0
    for letter in letters:
        result = result * 26 + ord(letter) - 64
    return result - 1


def cell_value(cell: ET.Element, shared_strings: list[str] | None = None) -> str:
    if cell.get("t") == "inlineStr":
        return "".join(cell.itertext()).strip()
    value = cell.findtext(NS + "v")
    value = (value or "").strip()
    if cell.get("t") == "s" and shared_strings:
        try:
            return shared_strings[int(value)]
        except (ValueError, IndexError):
            return ""
    return value


def workbook_shared_strings(book: zipfile.ZipFile) -> list[str]:
    """Lee los encabezados cuando el XLSX usa el formato sharedStrings de Excel."""
    try:
        with book.open("xl/sharedStrings.xml") as source:
            root = ET.parse(source).getroot()
        return ["".join(item.itertext()).strip() for item in root.findall(NS + "si")]
    except KeyError:
        return []


def number(value: str) -> float | None:
    value = value.strip()
    if not value or value in {"N/A", "-"}:
        return None
    try:
        return float(value.replace(".", "").replace(",", "."))
    except ValueError:
        return None


def normalise_header(value: str) -> str:
    """Compara encabezados aunque FusionSolar cambie tildes, espacios o unidades."""
    decomposed = unicodedata.normalize("NFKD", value)
    return "".join(character for character in decomposed.lower() if character.isalnum())


def recognised_column(header: str) -> str | None:
    key = normalise_header(header)
    aliases = {
        "hour": {"horadeinicio", "horainicio", "fechahorainicio"},
        "device": {"nombredeldispositivo", "nombrededispositivo", "nombredelinversor"},
        "plant": {"nombredelsitio", "nombredelaplanta", "nombredelplanta"},
        "power": {"potenciaactivakw", "potenciaactiva"},
        "yield": {"rendimientototalkwh", "rendimientokwh", "energiatotalkwh", "energiaacumuladakwh"},
        "temperature": {"temperaturainternac", "temperaturainterna"},
        "state": {"estadodelinversor", "estadoinversor", "estadodeldispositivo"},
    }
    return next((name for name, values in aliases.items() if key in values), None)


def parse_workbook(path: Path) -> dict:
    """Lee exportes XLSX aunque varíen la hoja o la ubicación de los encabezados."""
    rows: list[dict] = []
    with zipfile.ZipFile(path) as book:
        shared_strings = workbook_shared_strings(book)
        sheets = [name for name in book.namelist() if name.startswith("xl/worksheets/") and name.endswith(".xml")]
        for sheet_name in sheets:
            with book.open(sheet_name) as sheet:
                columns: dict[int, str] = {}
                string_columns: dict[int, str] = {}
                for _, element in ET.iterparse(sheet, events=("end",)):
                    if element.tag != NS + "row":
                        continue
                    cells = {column_index(cell.get("r")): cell_value(cell, shared_strings) for cell in element.findall(NS + "c")}
                    detected = {index: recognised_column(value) for index, value in cells.items()}
                    if "hour" in detected.values() and "device" in detected.values():
                        columns = {index: kind for index, kind in detected.items() if kind}
                        string_columns = {
                            index: f"Corriente de entrada {index + 1}"
                            for index, value in cells.items()
                            if normalise_header(value).startswith("corrientedeentrada")
                        }
                    elif columns:
                        row = {
                            "Hora de inicio": cells.get(next((index for index, kind in columns.items() if kind == "hour"), -1), ""),
                            "Nombre del dispositivo": cells.get(next((index for index, kind in columns.items() if kind == "device"), -1), ""),
                        }
                        optional_fields = {
                            "plant": "Nombre del sitio", "power": "Potencia activa(kW)",
                            "yield": "Rendimiento total(kWh)", "temperature": "Temperatura interna(℃)",
                            "state": "Estado del inversor",
                        }
                        for kind, output_name in optional_fields.items():
                            source = next((index for index, column_kind in columns.items() if column_kind == kind), None)
                            if source is not None:
                                row[output_name] = cells.get(source, "")
                        for index, output_name in string_columns.items():
                            row[output_name] = cells.get(index, "")
                        if row["Hora de inicio"] and row["Nombre del dispositivo"]:
                            rows.append(row)
                    element.clear()
    return {"file": path.name, "rows": rows}


def multipart_uploads(content_type: str, body: bytes) -> list[SimpleNamespace]:
    """Extrae archivos multipart sin transformar bytes binarios de XLSX."""
    boundary_match = re.search(r'boundary=(?:"([^"]+)"|([^;\s]+))', content_type, re.IGNORECASE)
    if not boundary_match:
        return []
    boundary = (boundary_match.group(1) or boundary_match.group(2)).encode("utf-8")
    uploads = []
    for section in body.split(b"--" + boundary):
        if b"Content-Disposition: form-data" not in section or b"\r\n\r\n" not in section:
            continue
        header_bytes, content = section.split(b"\r\n\r\n", 1)
        header_text = header_bytes.decode("utf-8", errors="replace")
        field_match = re.search(r'name="([^"]+)"', header_text, re.IGNORECASE)
        filename_match = re.search(r'filename="([^"]+)"', header_text, re.IGNORECASE)
        if not field_match or field_match.group(1) != "files" or not filename_match:
            continue
        if content.endswith(b"\r\n"):
            content = content[:-2]
        uploads.append(SimpleNamespace(filename=filename_match.group(1), file=BytesIO(content)))
    return uploads


MONTH_NAMES = {
    "enero": 1, "january": 1, "febrero": 2, "february": 2,
    "marzo": 3, "march": 3, "abril": 4, "april": 4,
    "mayo": 5, "may": 5, "junio": 6, "june": 6,
    "julio": 7, "july": 7, "agosto": 8, "august": 8,
    "septiembre": 9, "september": 9, "octubre": 10, "october": 10,
    "noviembre": 11, "november": 11, "diciembre": 12, "december": 12,
}


def xlsx_number(value: str) -> float | None:
    """Los valores XML de XLSX usan punto decimal, sin formato regional."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def xlsx_date(value: str) -> date | None:
    value = value.strip()
    for pattern in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(value[:10], pattern).date()
        except ValueError:
            continue
    serial = xlsx_number(value)
    if serial is not None and serial > 20_000:
        return (datetime(1899, 12, 30) + timedelta(days=serial)).date()
    return None


def workbook_rows(path: Path) -> list[list[dict[int, str]]]:
    """Lee hojas XLSX en bruto para fuentes de consumo y PVSyst, sin dependencias."""
    sheets = []
    with zipfile.ZipFile(path) as book:
        shared_strings = workbook_shared_strings(book)
        sheet_paths = [name for name in book.namelist() if name.startswith("xl/worksheets/") and name.endswith(".xml")]
        for sheet_path in sheet_paths:
            rows = []
            with book.open(sheet_path) as sheet:
                for _, element in ET.iterparse(sheet, events=("end",)):
                    if element.tag != NS + "row":
                        continue
                    rows.append({column_index(cell.get("r")): cell_value(cell, shared_strings) for cell in element.findall(NS + "c")})
                    element.clear()
            sheets.append(rows)
    return sheets


def row_month(cells: dict[int, str]) -> int | None:
    return next((MONTH_NAMES.get(normalise_header(value)) for value in cells.values() if MONTH_NAMES.get(normalise_header(value))), None)


def simulation_source(path: Path) -> dict:
    """Extrae la plantilla estándar o el libro histórico de consumo y PVSyst."""
    consumption: dict[date, list[float]] = {}
    monthly_generation: dict[int, float] = {}
    hourly_profiles: dict[int, list[float]] = {}
    hourly_profile_priority: dict[int, int] = {}
    configured_plant = ""
    configured_capacity = None
    grid_tariff = None
    export_tariff = None
    solar_resource: dict[int, float] = {}

    for rows in workbook_rows(path):
        for row_index, cells in enumerate(rows):
            headers = {column: normalise_header(value) for column, value in cells.items()}
            context = " ".join(
                normalise_header(value)
                for context_row in rows[max(0, row_index - 2):row_index + 1]
                for value in context_row.values()
            )
            # Evita confundir la carga activa con las pestañas de energía reactiva
            # que suelen traer las mismas columnas Hora 0 a Hora 23.
            active_energy_sheet = "kwh" in context and "kvarh" not in context
            date_column = next((column for column, value in headers.items() if value in {"fechahora", "fecha"}), None)
            hour_columns = {
                int(match.group(1)): column
                for column, value in headers.items()
                if (match := re.fullmatch(r"hora(\d{1,2})", value)) and int(match.group(1)) < 24
            }
            if active_energy_sheet and date_column is not None and len(hour_columns) == 24:
                for data_row in rows[row_index + 1:]:
                    day = xlsx_date(data_row.get(date_column, ""))
                    if not day:
                        continue
                    values = [xlsx_number(data_row.get(hour_columns[hour], "")) for hour in range(24)]
                    if all(value is not None for value in values):
                        consumption[day] = [float(value) for value in values]

            field_column = next((column for column, value in headers.items() if value == "campo"), None)
            value_column = next((column for column, value in headers.items() if value == "valor"), None)
            if field_column is not None and value_column is not None:
                for data_row in rows[row_index + 1:]:
                    field = normalise_header(data_row.get(field_column, ""))
                    value = data_row.get(value_column, "")
                    if field == "nombredelaplanta":
                        configured_plant = data_row.get(value_column, "").strip() or configured_plant
                    elif field == "capacidadfvinstaladakwp":
                        configured_capacity = xlsx_number(value) or configured_capacity
                    elif field in {"tarifadecompraderedcopkwh", "tarifadeenergiaevitadacopkwh"}:
                        grid_tariff = xlsx_number(value) or grid_tariff
                    elif field == "tarifadeexportacioncopkwh":
                        export_tariff = xlsx_number(value) or export_tariff

            generation_column = next((column for column, value in headers.items() if value == "egrid" or value.startswith("egrid")), None)
            if generation_column is not None:
                generation_header = headers[generation_column]
                generation_multiplier = 1 if "kwh" in generation_header else 1000
                radiation_column = next((column for column, value in headers.items() if value.startswith("globhor") or value.startswith("globinc") or value.startswith("globeff")), None)
                for data_row in rows[row_index + 1:]:
                    month = row_month(data_row)
                    generation = xlsx_number(data_row.get(generation_column, ""))
                    if month and generation is not None and generation > 0:
                        # El reporte PVSyst original usa MWh. La plantilla admite MWh o kWh.
                        monthly_generation[month] = generation * generation_multiplier
                    radiation = xlsx_number(data_row.get(radiation_column, "")) if radiation_column is not None else None
                    if month and radiation is not None and radiation >= 0:
                        solar_resource[month] = radiation

            profile_columns = {
                int(match.group(1)): column
                for column, value in headers.items()
                if (match := re.fullmatch(r"(\d{1,2})h", value)) and int(match.group(1)) < 24
            }
            if len(profile_columns) == 24:
                profile_priority = 2 if "promediosmensualesporhora" in context else 1 if "sumasmensualesporhora" in context else 0
                for data_row in rows[row_index + 1:]:
                    month = row_month(data_row)
                    values = [xlsx_number(data_row.get(profile_columns[hour], "")) for hour in range(24)]
                    if month and all(value is not None for value in values) and sum(values) > 0 and profile_priority >= hourly_profile_priority.get(month, -1):
                        hourly_profiles[month] = [float(value) for value in values]
                        hourly_profile_priority[month] = profile_priority

    if not consumption:
        raise ValueError("No se encontró consumo activo completo. Usa la plantilla: Fecha y Hora 0 a Hora 23, en kWh.")
    missing_months = [month for month in range(1, 13) if month not in monthly_generation or month not in hourly_profiles]
    if missing_months:
        raise ValueError("Falta la simulación FV completa: E_Grid y perfil horario para los 12 meses. Revisa la plantilla.")
    years = {day.year for day in consumption}
    if len(years) != 1:
        raise ValueError("El archivo debe contener un único año completo de consumo para esta simulación.")
    year = years.pop()
    if len(consumption) < 360:
        raise ValueError("El consumo horario no cubre un año completo; se requieren al menos 360 días.")
    return {
        "file": path.name,
        "year": year,
        "plant": configured_plant,
        "capacity": configured_capacity,
        "gridTariff": grid_tariff,
        "exportTariff": export_tariff,
        "solarResource": solar_resource,
        "consumption": consumption,
        "monthlyGeneration": monthly_generation,
        "hourlyProfiles": hourly_profiles,
    }


def easter_sunday(year: int) -> date:
    """Algoritmo gregoriano de Meeus/Jones/Butcher."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = (h + l - 7 * m + 114) % 31 + 1
    return date(year, month, day)


def next_monday(day: date) -> date:
    return day + timedelta(days=(7 - day.weekday()) % 7)


def colombian_holidays(year: int) -> set[date]:
    """Festivos nacionales de Colombia, incluidos los traslados de la Ley Emiliani."""
    easter = easter_sunday(year)
    moved = [date(year, 1, 6), date(year, 3, 19), easter + timedelta(days=39), easter + timedelta(days=60), easter + timedelta(days=68), date(year, 6, 29), date(year, 8, 15), date(year, 10, 12), date(year, 11, 1), date(year, 11, 11)]
    fixed = [date(year, 1, 1), easter - timedelta(days=3), easter - timedelta(days=2), date(year, 5, 1), date(year, 7, 20), date(year, 8, 7), date(year, 12, 8), date(year, 12, 25)]
    return set(fixed + [next_monday(day) for day in moved])


def simulation_report(path: Path, availability: float = 100.0) -> dict:
    source = simulation_source(path)
    availability = min(max(availability, 0), 100)
    holidays = colombian_holidays(source["year"])
    month_results = {month: {"generation": 0.0, "selfConsumption": 0.0, "exported": 0.0, "gridImport": 0.0} for month in range(1, 13)}
    shutdown_days = 0
    for day, demand in sorted(source["consumption"].items()):
        month = day.month
        profile = source["hourlyProfiles"][month]
        profile_total = sum(profile)
        days_in_month = (date(day.year + (month == 12), month % 12 + 1, 1) - date(day.year, month, 1)).days
        generation = [source["monthlyGeneration"][month] * availability / 100 * value / profile_total / days_in_month for value in profile]
        non_operating = day.weekday() >= 5 or day in holidays
        load = [0.0] * 24 if non_operating else demand
        if non_operating:
            shutdown_days += 1
        result = month_results[month]
        result["generation"] += sum(generation)
        result["selfConsumption"] += sum(min(production, use) for production, use in zip(generation, load))
        result["exported"] += sum(max(production - use, 0) for production, use in zip(generation, load))
        result["gridImport"] += sum(max(use - production, 0) for production, use in zip(generation, load))

    months = []
    for month, values in month_results.items():
        months.append({
            "month": month,
            "label": date(source["year"], month, 1).strftime("%B").capitalize(),
            **{key: round(value, 1) for key, value in values.items()},
            "solarResource": source["solarResource"].get(month),
        })
    totals = {key: round(sum(item[key] for item in months), 1) for key in ("generation", "selfConsumption", "exported", "gridImport")}
    totals["selfConsumptionPercent"] = round(totals["selfConsumption"] / totals["generation"] * 100, 1) if totals["generation"] else 0
    totals["exportedPercent"] = round(totals["exported"] / totals["generation"] * 100, 1) if totals["generation"] else 0
    grid_tariff = source["gridTariff"]
    export_tariff = source["exportTariff"]
    economics = {
        "available": grid_tariff is not None or export_tariff is not None,
        "gridTariff": grid_tariff,
        "exportTariff": export_tariff,
        "selfConsumptionValue": round(totals["selfConsumption"] * grid_tariff, 0) if grid_tariff is not None else None,
        "gridPurchaseCost": round(totals["gridImport"] * grid_tariff, 0) if grid_tariff is not None else None,
        "exportRevenue": round(totals["exported"] * export_tariff, 0) if export_tariff is not None else None,
        "solarResource": round(sum(source["solarResource"].values()), 1) if source["solarResource"] else None,
        "capacity": source["capacity"],
    }
    return {
        "sourceFile": source["file"], "year": source["year"], "availability": availability,
        "shutdownDays": shutdown_days, "months": months, "totals": totals, "economics": economics,
        "note": "Estimación basada en E_Grid de PVSyst y el perfil horario mensual. Los fines de semana y festivos nacionales se modelan con carga cero.",
    }


def device_name(value: str) -> str:
    match = re.search(r"(Inverter\d+)", value)
    return match.group(1) if match else value


def analyse(files: list[Path]) -> dict:
    parsed = [parse_workbook(file) for file in files]
    # La misma ventana de fechas puede volver a cargarse. Se conserva una sola
    # lectura por planta, inversor y marca de tiempo para no duplicar energía.
    records_by_key = {}
    for item in parsed:
        for row in item["rows"]:
            try:
                timestamp = datetime.strptime(row["Hora de inicio"], "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            record = {
                "plant": row.get("Nombre del sitio", "Sin planta"),
                "device": device_name(row.get("Nombre del dispositivo", "Sin inversor")),
                "timestamp": timestamp,
                "power": number(row.get("Potencia activa(kW)", "")),
                "yield": number(row.get("Rendimiento total(kWh)", "")),
                "temperature": number(row.get("Temperatura interna(℃)", "")),
                "state": row.get("Estado del inversor", "Sin estado"),
                "stringCurrents": {name: value for name, value in row.items() if name.startswith("Corriente de entrada")},
            }
            records_by_key[(record["plant"], record["device"], record["timestamp"])] = record
    records = list(records_by_key.values())

    by_plant_device = defaultdict(list)
    by_plant = defaultdict(list)
    for record in records:
        by_plant_device[(record["plant"], record["device"])].append(record)
        by_plant[record["plant"]].append(record)

    plants = []
    daily_series = defaultdict(lambda: defaultdict(float))
    alerts = []
    diagnostics = []
    for plant, plant_records in sorted(by_plant.items()):
        devices = []
        plant_generation = 0.0
        for (key_plant, device), values in sorted(by_plant_device.items()):
            if key_plant != plant:
                continue
            values.sort(key=lambda x: x["timestamp"])
            yields = [item["yield"] for item in values if item["yield"] is not None]
            powers = [item["power"] for item in values if item["power"] is not None]
            temperatures = [item["temperature"] for item in values if item["temperature"] is not None]
            string_inputs = {field for item in values for field, reading in item["stringCurrents"].items() if reading not in {"", "N/A", "-"}}
            solar_samples = [item for item in values if (item["power"] or 0) >= 5]
            active_string_inputs = {
                field for item in solar_samples for field, reading in item["stringCurrents"].items()
                if (number(reading) or 0) > 0.2
            }
            unexpected_shutdowns = sum(
                "apagado: apagado inesperado" in item["state"].lower() and 6 <= item["timestamp"].hour <= 18
                for item in values
            )
            daily_yield = defaultdict(list)
            for item in values:
                if item["yield"] is not None:
                    daily_yield[item["timestamp"].date().isoformat()].append(item["yield"])
            generation_by_day = {day: max(day_values) - min(day_values) for day, day_values in daily_yield.items() if len(day_values) > 1}
            generation = sum(generation_by_day.values())
            plant_generation += generation
            for day, total in generation_by_day.items():
                daily_series[plant][day] += total
            devices.append({
                "name": device,
                "records": len(values),
                "generation": round(generation, 1),
                "maxPower": round(max(powers), 1) if powers else None,
                "latestPower": round(next((item["power"] for item in reversed(values) if item["power"] is not None), 0), 1),
                "latestTimestamp": values[-1]["timestamp"].strftime("%Y-%m-%d %H:%M") if values else None,
                "maxTemperature": round(max(temperatures), 1) if temperatures else None,
                "stringInputs": len(string_inputs),
                "activeStringInputs": len(active_string_inputs),
                "unexpectedShutdowns": unexpected_shutdowns,
                "states": Counter(item["state"] for item in values).most_common(3),
            })

        best_generation = max((device["generation"] for device in devices), default=0)
        for device in devices:
            issues = []
            action = "Mantener seguimiento con la próxima carga de datos."
            level = "healthy"
            if device["maxTemperature"] and device["maxTemperature"] >= 65:
                issues.append(f"Temperatura interna máxima de {device['maxTemperature']} °C")
                action = "Revisar ventilación, ventiladores, filtros y acumulación de suciedad."
                level = "critical"
            if device["unexpectedShutdowns"]:
                issues.append(f"{device['unexpectedShutdowns']} lecturas de apagado inesperado en horario diurno")
                action = "Consultar el registro de alarmas y verificar protecciones, tensión y frecuencia de red."
                level = "critical"
            if device["stringInputs"] and device["activeStringInputs"] < device["stringInputs"]:
                inactive = device["stringInputs"] - device["activeStringInputs"]
                issues.append(f"{inactive} entrada(s) FV sin corriente durante operación")
                if level != "critical":
                    level = "warning"
                    action = "Comparar corrientes y tensiones de las entradas FV; revisar fusibles, conectores, strings y sombreado."
            loss = max(best_generation - device["generation"], 0)
            if best_generation and device["generation"] < best_generation * 0.90:
                issues.append(f"Generó {loss:.0f} kWh menos que el mejor inversor comparable")
                if level == "healthy":
                    level = "warning"
                    action = "Comparar MPPT, entradas FV y estado operativo con los inversores pares."
            if not issues:
                issues.append("Sin desviaciones detectadas con las reglas actuales")
            diagnostics.append({
                "plant": plant,
                "inverter": device["name"],
                "level": level,
                "issues": issues,
                "action": action,
                "estimatedLoss": round(loss, 1),
                "stringInputs": device["stringInputs"],
                "activeStringInputs": device["activeStringInputs"],
            })

        times = sorted({item["timestamp"] for item in plant_records})
        gaps = [(later - earlier).total_seconds() / 60 for earlier, later in zip(times, times[1:])]
        long_gaps = [gap for gap in gaps if gap > 15]
        plants.append({
            "name": plant,
            "records": len(plant_records),
            "generation": round(plant_generation, 1),
            "devices": devices,
            "latestPower": round(sum(device["latestPower"] for device in devices), 1),
            "peakPower": round(sum(device["maxPower"] or 0 for device in devices), 1),
            "latestTimestamp": max((device["latestTimestamp"] for device in devices if device["latestTimestamp"]), default=None),
            "dataGaps": len(long_gaps),
            "maxGapHours": round(max(long_gaps, default=0) / 60, 1),
        })
        if long_gaps:
            alerts.append({"level": "warning", "plant": plant, "title": "Huecos de telemetría", "detail": f"{len(long_gaps)} interrupciones mayores a 15 minutos; la mayor duró {max(long_gaps) / 60:.1f} horas.", "action": "Revisar conectividad, energía del logger y la disponibilidad de la plataforma."})
        for device in devices:
            if device["maxTemperature"] and device["maxTemperature"] >= 65:
                alerts.append({"level": "danger", "plant": plant, "title": f"Temperatura alta en {device['name']}", "detail": f"Máximo registrado: {device['maxTemperature']} °C.", "action": "Inspeccionar ventilación, ventiladores y acumulación de suciedad."})

    for plant in plants:
        powers = [device["maxPower"] for device in plant["devices"] if device["maxPower"]]
        if len(powers) > 1 and min(powers) < max(powers) * 0.85:
            low = next(device for device in plant["devices"] if device["maxPower"] == min(powers))
            alerts.append({"level": "warning", "plant": plant["name"], "title": f"Pico de potencia bajo en {low['name']}", "detail": f"Máximo: {low['maxPower']} kW frente a {max(powers)} kW en su par.", "action": "Comparar strings FV, MPPT, sombreado y restricciones de operación."})

    ranking = sorted(plants, key=lambda plant: plant["generation"], reverse=True)
    comparison = None
    if len(ranking) > 1:
        highest, lowest = ranking[0], ranking[-1]
        difference = highest["generation"] - lowest["generation"]
        comparison = {"highestPlant": highest["name"], "lowestPlant": lowest["name"], "difference": round(difference, 1), "percent": round((difference / lowest["generation"] * 100) if lowest["generation"] else 0, 1)}

    return {
        "updatedAt": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "sourceFiles": [item["file"] for item in parsed],
        "summary": {"plants": len(plants), "inverters": len(by_plant_device), "records": len(records), "generation": round(sum(plant["generation"] for plant in plants), 1)},
        "plants": plants,
        "dailySeries": [{"plant": plant, "date": day, "generation": round(value, 1)} for plant, days in sorted(daily_series.items()) for day, value in sorted(days.items())],
        "alerts": alerts,
        "comparison": comparison,
        "diagnostics": diagnostics,
    }


def available_files() -> list[Path]:
    return sorted(DATA_DIR.glob("*.xlsx"), key=lambda item: item.stat().st_mtime, reverse=True)


def available_simulation_files() -> list[Path]:
    return sorted(SIMULATION_DIR.glob("*.xlsx"), key=lambda item: item.stat().st_mtime, reverse=True)


def simulation_catalog() -> list[dict]:
    """Inventario persistente de fuentes, separado de los archivos XLSX."""
    try:
        entries = json.loads(SIMULATION_INDEX.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        entries = []
    valid = []
    for entry in entries if isinstance(entries, list) else []:
        filename = Path(str(entry.get("file", ""))).name
        if filename and (SIMULATION_DIR / filename).is_file():
            valid.append({**entry, "file": filename})
    return sorted(valid, key=lambda item: item.get("updatedAt", ""), reverse=True)


def save_simulation_catalog(entries: list[dict]) -> None:
    temporary = SIMULATION_INDEX.with_suffix(".tmp")
    temporary.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(SIMULATION_INDEX)


def simulation_entry(source_id: str) -> dict | None:
    return next((entry for entry in simulation_catalog() if entry.get("id") == source_id), None)


def encode_session(username: str, role: str) -> str:
    payload = json.dumps({"user": username, "role": role, "expires": int(time.time()) + SESSION_TTL_SECONDS}, separators=(",", ":")).encode("utf-8")
    encoded = base64.urlsafe_b64encode(payload).rstrip(b"=")
    secret = os.environ["APP_SESSION_SECRET"].encode("utf-8")
    signature = hmac.new(secret, encoded, hashlib.sha256).hexdigest().encode("ascii")
    return (encoded + b"." + signature).decode("ascii")


def decode_session(token: str | None) -> dict[str, str] | None:
    if not token or not auth_is_configured() or "." not in token:
        return None
    encoded, supplied_signature = token.encode("ascii", "ignore").rsplit(b".", 1)
    secret = os.environ["APP_SESSION_SECRET"].encode("utf-8")
    expected_signature = hmac.new(secret, encoded, hashlib.sha256).hexdigest().encode("ascii")
    if not hmac.compare_digest(supplied_signature, expected_signature):
        return None
    try:
        padding = b"=" * (-len(encoded) % 4)
        payload = json.loads(base64.urlsafe_b64decode(encoded + padding))
    except (ValueError, json.JSONDecodeError):
        return None
    username, role, expires = payload.get("user"), payload.get("role"), payload.get("expires")
    if not isinstance(username, str) or role not in {"admin", "technician", "viewer"} or not isinstance(expires, int) or expires <= time.time():
        return None
    # Revoca la sesión si el usuario fue retirado o su rol cambió en Render.
    user = configured_users().get(username)
    if not user or user["role"] != role:
        return None
    return {"username": username, "role": role}


def login_allowed(client: str) -> bool:
    now = time.time()
    with LOGIN_LOCK:
        attempts = [attempt for attempt in LOGIN_ATTEMPTS[client] if now - attempt < LOGIN_WINDOW_SECONDS]
        LOGIN_ATTEMPTS[client] = attempts
        return len(attempts) < MAX_LOGIN_ATTEMPTS


def record_failed_login(client: str) -> None:
    with LOGIN_LOCK:
        LOGIN_ATTEMPTS[client].append(time.time())


class Handler(SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Cache-Control", "no-store")
        if os.environ.get("PORT"):
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        super().end_headers()

    def client_identifier(self) -> str:
        forwarded = self.headers.get("X-Forwarded-For", "")
        return forwarded.split(",")[0].strip() or self.client_address[0]

    def current_user(self) -> dict[str, str] | None:
        if not auth_required():
            return {"username": "local", "role": "admin"}
        cookies = SimpleCookie()
        cookies.load(self.headers.get("Cookie", ""))
        session = cookies.get(SESSION_COOKIE)
        return decode_session(session.value if session else None)

    def send_login_redirect(self) -> None:
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", "/login")
        self.end_headers()

    def send_setup_required(self, api: bool) -> None:
        message = "La aplicación está protegida pero aún requiere la configuración segura de usuarios en Render."
        if api:
            self.send_json({"error": message}, HTTPStatus.SERVICE_UNAVAILABLE)
            return
        payload = f"<!doctype html><html lang='es'><meta charset='utf-8'><title>Configuración requerida</title><body><h1>Configuración de seguridad requerida</h1><p>{message}</p></body></html>".encode("utf-8")
        self.send_response(HTTPStatus.SERVICE_UNAVAILABLE)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def require_auth(self, allowed_roles: set[str] | None = None) -> dict[str, str] | None:
        is_api = urlparse(self.path).path.startswith("/api/")
        if auth_required() and not auth_is_configured():
            self.send_setup_required(is_api)
            return None
        user = self.current_user()
        if not user:
            if is_api:
                self.send_json({"error": "Inicia sesión para continuar."}, HTTPStatus.UNAUTHORIZED)
            else:
                self.send_login_redirect()
            return None
        if allowed_roles and user["role"] not in allowed_roles:
            self.send_json({"error": "Tu rol no tiene permiso para esta acción."}, HTTPStatus.FORBIDDEN)
            return None
        return user

    def session_cookie(self, token: str, max_age: int) -> str:
        secure = "; Secure" if os.environ.get("PORT") else ""
        return f"{SESSION_COOKIE}={token}; Max-Age={max_age}; Path=/; HttpOnly; SameSite=Strict{secure}"

    def handle_login(self) -> None:
        if not auth_required():
            self.send_json({"user": {"username": "local", "role": "admin"}})
            return
        if not auth_is_configured():
            self.send_setup_required(True)
            return
        client = self.client_identifier()
        if not login_allowed(client):
            self.send_json({"error": "Demasiados intentos. Intenta nuevamente en 15 minutos."}, HTTPStatus.TOO_MANY_REQUESTS)
            return
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
            if not 0 < content_length <= 8192:
                raise ValueError
            credentials = json.loads(self.rfile.read(content_length))
            username = credentials.get("username", "")
            password = credentials.get("password", "")
        except (ValueError, json.JSONDecodeError):
            self.send_json({"error": "Solicitud de inicio de sesión inválida."}, HTTPStatus.BAD_REQUEST)
            return
        user = configured_users().get(username) if isinstance(username, str) else None
        if not user or not isinstance(password, str) or not hmac.compare_digest(password, user["password"]):
            record_failed_login(client)
            self.send_json({"error": "Usuario o contraseña incorrectos."}, HTTPStatus.UNAUTHORIZED)
            return
        with LOGIN_LOCK:
            LOGIN_ATTEMPTS.pop(client, None)
        token = encode_session(username, user["role"])
        self.send_json({"user": {"username": username, "role": user["role"]}}, HTTPStatus.OK, [self.session_cookie(token, SESSION_TTL_SECONDS)])

    def do_GET(self):
        route = urlparse(self.path).path
        if route == "/admin/servicios":
            if not self.require_auth({"admin"}):
                return
            self.path = "/static/public.html"
            return super().do_GET()
        if route in {"/proyectos", "/proyectos/"}:
            self.path = "/static/public.html"
            return super().do_GET()
        if route in {"/static/public.css", "/static/public.js", "/static/styles.css", "/static/gallery.css", "/static/solarops-hero-v1.png"}:
            return super().do_GET()
        if route == "/api/public/gallery":
            try:
                items = gallery_store.list_items(include_hidden=False)
                public_fields = ("id", "title", "description", "location", "category", "isCover", "sortOrder", "thumbnailData")
                self.send_json({"items": [{key: item[key] for key in public_fields if key in item} for item in items if item.get("published", True)]})
            except google_sheets.GoogleSheetsError as error:
                self.send_json({"error": str(error)}, HTTPStatus.SERVICE_UNAVAILABLE)
            except (sqlite3.Error, OSError):
                self.send_json({"error": "No fue posible cargar la galería pública."}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        public_image_match = re.fullmatch(r"/api/public/gallery/([a-f0-9]{32})/image", route)
        if public_image_match:
            item_id = public_image_match.group(1)
            variant = parse_qs(urlparse(self.path).query).get("variant", ["original"])[0]
            try:
                image, mime_type = gallery_store.get_image(item_id, variant, include_hidden=False)
                self.send_bytes(image, mime_type)
            except ValueError as error:
                self.send_json({"error": str(error)}, HTTPStatus.NOT_FOUND)
            except google_sheets.GoogleSheetsError as error:
                self.send_json({"error": str(error)}, HTTPStatus.SERVICE_UNAVAILABLE)
            except (sqlite3.Error, OSError):
                self.send_json({"error": "No fue posible cargar la fotografía pública."}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        if route == "/api/public/services":
            try:
                items = service_store.list_services(include_hidden=False)
                public_fields = ("id", "name", "description", "services", "published", "sortOrder", "imageAvailable", "thumbnailData")
                contact_email = os.environ.get("PUBLIC_QUOTE_EMAIL", "").strip()
                if not re.fullmatch(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", contact_email):
                    contact_email = ""
                contact_phone = re.sub(r"\D", "", os.environ.get("PUBLIC_QUOTE_WHATSAPP_PHONE", ""))
                if not 8 <= len(contact_phone) <= 15:
                    contact_phone = ""
                legacy_contact = os.environ.get("PUBLIC_QUOTE_CONTACT_URL", "").strip()
                parsed_contact = urlparse(legacy_contact)
                if not contact_email and parsed_contact.scheme == "mailto" and re.fullmatch(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", parsed_contact.path):
                    contact_email = parsed_contact.path
                if not contact_phone and parsed_contact.scheme == "https" and parsed_contact.netloc.lower() in {"wa.me", "www.wa.me"}:
                    legacy_phone = re.sub(r"\D", "", parsed_contact.path)
                    if 8 <= len(legacy_phone) <= 15:
                        contact_phone = legacy_phone
                self.send_json({
                    "items": [{key: item[key] for key in public_fields if key in item} for item in items if item.get("published", True)],
                    "contactChannels": {"email": contact_email, "whatsappPhone": contact_phone},
                })
            except google_sheets.GoogleSheetsError as error:
                self.send_json({"error": str(error)}, HTTPStatus.SERVICE_UNAVAILABLE)
            except (sqlite3.Error, OSError):
                self.send_json({"error": "No fue posible cargar el portafolio de servicios."}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        public_service_image_match = re.fullmatch(r"/api/public/services/([a-f0-9]{32})/image", route)
        if public_service_image_match:
            service_id = public_service_image_match.group(1)
            variant = parse_qs(urlparse(self.path).query).get("variant", ["original"])[0]
            try:
                image, mime_type = service_store.get_image(service_id, variant, include_hidden=False)
                self.send_bytes(image, mime_type)
            except ValueError as error:
                self.send_json({"error": str(error)}, HTTPStatus.NOT_FOUND)
            except google_sheets.GoogleSheetsError as error:
                self.send_json({"error": str(error)}, HTTPStatus.SERVICE_UNAVAILABLE)
            except (sqlite3.Error, OSError):
                self.send_json({"error": "No fue posible cargar la fotografía del servicio."}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        if route in {"/login", "/static/login.css", "/static/login.js"}:
            if route == "/login":
                if auth_required() and not auth_is_configured():
                    self.send_setup_required(False)
                    return
                if self.current_user() and auth_required():
                    self.send_response(HTTPStatus.SEE_OTHER)
                    self.send_header("Location", "/")
                    self.end_headers()
                    return
                self.path = "/static/login.html"
            return super().do_GET()
        if route == "/api/me":
            user = self.require_auth()
            if user:
                self.send_json({"user": user})
            return
        if not self.require_auth():
            return
        if route == "/api/gallery":
            user = self.current_user()
            try:
                items = gallery_store.list_items(include_hidden=bool(user and user["role"] == "admin"))
                self.send_json({"items": items})
            except google_sheets.GoogleSheetsError as error:
                self.send_json({"error": str(error)}, HTTPStatus.SERVICE_UNAVAILABLE)
            except (sqlite3.Error, OSError):
                self.send_json({"error": "No fue posible cargar la galería."}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        if route == "/api/services":
            if not self.require_auth({"admin"}):
                return
            try:
                self.send_json({"items": service_store.list_services(include_hidden=True)})
            except google_sheets.GoogleSheetsError as error:
                self.send_json({"error": str(error)}, HTTPStatus.SERVICE_UNAVAILABLE)
            except (sqlite3.Error, OSError):
                self.send_json({"error": "No fue posible cargar los servicios."}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        service_image_match = re.fullmatch(r"/api/services/([a-f0-9]{32})/image", route)
        if service_image_match:
            if not self.require_auth({"admin"}):
                return
            variant = parse_qs(urlparse(self.path).query).get("variant", ["original"])[0]
            try:
                image, mime_type = service_store.get_image(service_image_match.group(1), variant, include_hidden=True)
                self.send_bytes(image, mime_type)
            except ValueError as error:
                self.send_json({"error": str(error)}, HTTPStatus.NOT_FOUND)
            except google_sheets.GoogleSheetsError as error:
                self.send_json({"error": str(error)}, HTTPStatus.SERVICE_UNAVAILABLE)
            except (sqlite3.Error, OSError):
                self.send_json({"error": "No fue posible cargar la imagen del servicio."}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        gallery_image_match = re.fullmatch(r"/api/gallery/([a-f0-9]{32})/image", route)
        if gallery_image_match:
            user = self.current_user()
            item_id = gallery_image_match.group(1)
            variant = parse_qs(urlparse(self.path).query).get("variant", ["original"])[0]
            try:
                image, mime_type = gallery_store.get_image(item_id, variant, include_hidden=bool(user and user["role"] == "admin"))
                self.send_bytes(image, mime_type)
            except ValueError as error:
                self.send_json({"error": str(error)}, HTTPStatus.NOT_FOUND)
            except google_sheets.GoogleSheetsError as error:
                self.send_json({"error": str(error)}, HTTPStatus.SERVICE_UNAVAILABLE)
            except (sqlite3.Error, OSError):
                self.send_json({"error": "No fue posible cargar la fotografía."}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        if route == "/api/quotes":
            if not self.require_auth({"admin"}):
                return
            try:
                self.send_json(quote_store.bootstrap())
            except google_sheets.GoogleSheetsError as error:
                self.send_json({"error": str(error)}, HTTPStatus.SERVICE_UNAVAILABLE)
            return
        if route.startswith("/api/quotes/"):
            if not self.require_auth({"admin"}):
                return
            quote_id = route.removeprefix("/api/quotes/")
            if not re.fullmatch(r"[a-f0-9]{32}", quote_id):
                self.send_json({"error": "La cotización solicitada no existe."}, HTTPStatus.NOT_FOUND)
                return
            try:
                quote = quote_store.get_quote(quote_id)
            except google_sheets.GoogleSheetsError as error:
                self.send_json({"error": str(error)}, HTTPStatus.SERVICE_UNAVAILABLE)
                return
            if quote is None:
                self.send_json({"error": "La cotización solicitada no existe."}, HTTPStatus.NOT_FOUND)
            else:
                self.send_json(quote)
            return
        if route == "/api/dashboard":
            # No analizar un listado mientras otra petición está sustituyendo los archivos.
            with DATA_LOCK:
                files = available_files()
                if not files:
                    self.send_json({"error": "Aún no hay archivos .xlsx cargados."}, HTTPStatus.NOT_FOUND)
                    return
                try:
                    result = analyse(files)
                    if not result["summary"]["records"]:
                        self.send_json({"error": "Los archivos cargados no contienen telemetría histórica de generación. Carga un reporte con Hora de inicio, Potencia activa y Energía/Rendimiento total."}, HTTPStatus.UNPROCESSABLE_ENTITY)
                        return
                    self.send_json(result)
                except Exception as error:
                    self.send_json({"error": f"No se pudieron analizar los archivos: {error}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        if route == "/api/soliscloud/plants":
            if not self.require_auth({"admin"}):
                return
            try:
                plants = soliscloud_plants()
                self.send_json({"provider": "SolisCloud", "plants": plants, "cachedForSeconds": SOLISCLOUD_CACHE_SECONDS})
            except SolisCloudError as error:
                self.send_json({"error": str(error)}, HTTPStatus.BAD_GATEWAY)
            return
        if route == "/api/soliscloud/inverters":
            if not self.require_auth({"admin"}):
                return
            plant_id = parse_qs(urlparse(self.path).query).get("plantId", [""])[0] or None
            try:
                inverters = soliscloud_inverters(plant_id)
                self.send_json({"provider": "SolisCloud", "inverters": inverters, "cachedForSeconds": SOLISCLOUD_CACHE_SECONDS})
            except SolisCloudError as error:
                self.send_json({"error": str(error)}, HTTPStatus.BAD_GATEWAY)
            return
        if route == "/api/solarman/plants":
            try:
                plants = solarman_plants()
                self.send_json({"provider": "SOLARMAN", "plants": plants, "cachedForSeconds": SOLARMAN_CACHE_SECONDS})
            except SolarManError as error:
                self.send_json({"error": str(error)}, HTTPStatus.BAD_GATEWAY)
            return
        if route == "/api/solarman/devices":
            try:
                devices = solarman_devices()
                self.send_json({"provider": "SOLARMAN", "devices": devices, "cachedForSeconds": SOLARMAN_CACHE_SECONDS})
            except SolarManError as error:
                self.send_json({"error": str(error)}, HTTPStatus.BAD_GATEWAY)
            return
        if route == "/api/fusionsolar/plants":
            if not self.require_auth({"admin"}):
                return
            try:
                plants = fusionsolar_plants()
                self.send_json({"provider": "FusionSolar", "plants": plants, "cachedForSeconds": FUSIONSOLAR_CACHE_SECONDS})
            except FusionSolarError as error:
                self.send_json({"error": str(error)}, HTTPStatus.BAD_GATEWAY)
            return
        if route == "/api/fusionsolar/overview":
            if not self.require_auth({"admin"}):
                return
            try:
                plants = fusionsolar_overview()
                self.send_json({"provider": "FusionSolar", "plants": plants, "cachedForSeconds": 60})
            except FusionSolarError as error:
                self.send_json({"error": str(error)}, HTTPStatus.BAD_GATEWAY)
            return
        if route == "/api/fusionsolar/daily-report":
            if not self.require_auth({"admin"}):
                return
            query = parse_qs(urlparse(self.path).query)
            selected_date = query.get("date", [""])[0]
            selected_codes = [code for code in query.get("plants", [""])[0].split(",") if code]
            try:
                report_date = date.fromisoformat(selected_date)
            except ValueError:
                self.send_json({"error": "Selecciona una fecha válida para el reporte."}, HTTPStatus.BAD_REQUEST)
                return
            try:
                self.send_json(fusionsolar_daily_report(report_date, selected_codes))
            except FusionSolarError as error:
                self.send_json({"error": str(error)}, HTTPStatus.BAD_GATEWAY)
            return
        if route == "/api/fusionsolar/range-report":
            if not self.require_auth({"admin"}):
                return
            query = parse_qs(urlparse(self.path).query)
            selected_codes = [code for code in query.get("plants", [""])[0].split(",") if code]
            try:
                start_date = date.fromisoformat(query.get("start", [""])[0])
                end_date = date.fromisoformat(query.get("end", [""])[0])
            except ValueError:
                self.send_json({"error": "Selecciona fechas válidas para el reporte de rango."}, HTTPStatus.BAD_REQUEST)
                return
            try:
                self.send_json(fusionsolar_range_report(start_date, end_date, selected_codes))
            except FusionSolarError as error:
                self.send_json({"error": str(error)}, HTTPStatus.BAD_GATEWAY)
            return
        if route == "/api/simulation/report":
            if not self.require_auth({"admin", "technician"}):
                return
            query = parse_qs(urlparse(self.path).query)
            try:
                availability = float(query.get("availability", ["100"])[0])
            except ValueError:
                self.send_json({"error": "La disponibilidad debe ser un porcentaje válido."}, HTTPStatus.BAD_REQUEST)
                return
            with DATA_LOCK:
                source_id = query.get("source", [""])[0]
                entry = simulation_entry(source_id) if source_id else None
                if entry is None and not source_id:
                    entries = simulation_catalog()
                    entry = entries[0] if len(entries) == 1 else None
                if entry is None:
                    self.send_json({"error": "Selecciona una planta con una fuente de consumo y PVSyst cargada."}, HTTPStatus.NOT_FOUND)
                    return
                try:
                    report = simulation_report(SIMULATION_DIR / entry["file"], availability)
                    report["source"] = {"id": entry["id"], "plant": entry["plant"], "year": entry["year"], "file": entry["sourceFile"]}
                    self.send_json(report)
                except (KeyError, OSError, ValueError, ET.ParseError, zipfile.BadZipFile) as error:
                    self.send_json({"error": f"No se pudo leer la fuente de simulación: {error}"}, HTTPStatus.UNPROCESSABLE_ENTITY)
            return
        if route == "/api/simulation/sources":
            if not self.require_auth({"admin", "technician"}):
                return
            self.send_json({"sources": [{key: entry[key] for key in ("id", "plant", "year", "sourceFile", "updatedAt")} for entry in simulation_catalog()]})
            return
        if route == "/":
            self.path = "/static/index.html"
        return super().do_GET()

    def do_POST(self):
        parsed_url = urlparse(self.path)
        route = parsed_url.path
        query = parse_qs(parsed_url.query)
        if route == "/api/login":
            self.handle_login()
            return
        if route == "/api/logout":
            if self.require_auth():
                self.send_json({"message": "Sesión cerrada"}, HTTPStatus.OK, [self.session_cookie("", 0)])
            return
        service_update_match = re.fullmatch(r"/api/services/([a-f0-9]{32})", route)
        if route in {"/api/services", "/api/services/reorder"} or service_update_match:
            if not self.require_auth({"admin"}):
                return
            content_length = int(self.headers.get("Content-Length", "0"))
            if not 0 < content_length <= MAX_GALLERY_REQUEST_BYTES:
                self.send_json({"error": "La solicitud del servicio está vacía o supera el límite permitido de 5 MB."}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                return
            try:
                payload = json.loads(self.rfile.read(content_length).decode("utf-8"))
                if route == "/api/services/reorder":
                    item_ids = payload.get("itemIds") if isinstance(payload, dict) else None
                    if not isinstance(item_ids, list) or any(not isinstance(item_id, str) or not re.fullmatch(r"[a-f0-9]{32}", item_id) for item_id in item_ids):
                        raise ValueError("La lista de orden de servicios no es válida.")
                    service_store.reorder_services(item_ids)
                    self.send_json({"saved": True})
                    return
                item = service_store.normalize_service(payload, new=not bool(service_update_match))
                if service_update_match:
                    self.send_json({"item": service_store.update_service(service_update_match.group(1), item)})
                else:
                    self.send_json({"item": service_store.create_service(item)}, HTTPStatus.CREATED)
            except (UnicodeDecodeError, json.JSONDecodeError):
                self.send_json({"error": "Los datos del servicio no tienen un formato válido."}, HTTPStatus.BAD_REQUEST)
            except ValueError as error:
                self.send_json({"error": str(error)}, HTTPStatus.UNPROCESSABLE_ENTITY)
            except google_sheets.GoogleSheetsError as error:
                self.send_json({"error": str(error)}, HTTPStatus.SERVICE_UNAVAILABLE)
            except (sqlite3.Error, OSError):
                self.send_json({"error": "No fue posible guardar el servicio."}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        gallery_update_match = re.fullmatch(r"/api/gallery/items/([a-f0-9]{32})", route)
        if route in {"/api/gallery/items", "/api/gallery/reorder"} or gallery_update_match:
            if not self.require_auth({"admin"}):
                return
            content_length = int(self.headers.get("Content-Length", "0"))
            if not 0 < content_length <= MAX_GALLERY_REQUEST_BYTES:
                self.send_json({"error": "La solicitud de galería está vacía o supera el límite permitido de 5 MB."}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                return
            try:
                payload = json.loads(self.rfile.read(content_length).decode("utf-8"))
                if route == "/api/gallery/reorder":
                    item_ids = payload.get("itemIds") if isinstance(payload, dict) else None
                    if not isinstance(item_ids, list) or any(not isinstance(item_id, str) or not re.fullmatch(r"[a-f0-9]{32}", item_id) for item_id in item_ids):
                        raise ValueError("La lista de orden de la galería no es válida.")
                    gallery_store.reorder_items(item_ids)
                    self.send_json({"saved": True})
                    return
                item = gallery_store.normalize_item(payload, new=not bool(gallery_update_match))
                if gallery_update_match:
                    saved = gallery_store.update_item(gallery_update_match.group(1), item)
                    self.send_json({"item": saved})
                else:
                    saved = gallery_store.create_item(item)
                    self.send_json({"item": saved}, HTTPStatus.CREATED)
            except (UnicodeDecodeError, json.JSONDecodeError):
                self.send_json({"error": "Los datos de la fotografía no tienen un formato válido."}, HTTPStatus.BAD_REQUEST)
            except ValueError as error:
                self.send_json({"error": str(error)}, HTTPStatus.UNPROCESSABLE_ENTITY)
            except google_sheets.GoogleSheetsError as error:
                self.send_json({"error": str(error)}, HTTPStatus.SERVICE_UNAVAILABLE)
            except (sqlite3.Error, OSError):
                self.send_json({"error": "No fue posible guardar la fotografía."}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        quote_update_match = re.fullmatch(r"/api/quotes/([a-f0-9]{32})/update", route)
        product_add = route == "/api/quotes/products"
        if route in {"/api/quotes", "/api/quotes/template"} or quote_update_match or product_add:
            if not self.require_auth({"admin"}):
                return
            content_length = int(self.headers.get("Content-Length", "0"))
            maximum = min(MAX_UPLOAD_BYTES, 15 * 1024 * 1024 + 1024 * 1024)
            if not 0 < content_length <= maximum:
                self.send_json({"error": "El contenido de la cotización está vacío o supera el límite permitido."}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                return
            raw_body = self.rfile.read(content_length)
            if route == "/api/quotes/template":
                content_type = self.headers.get("Content-Type", "")
                uploads = multipart_uploads(content_type, raw_body) if "multipart/form-data" in content_type else []
                if not uploads or not (uploads[0].filename or "").lower().endswith(".xlsx"):
                    self.send_json({"error": "Selecciona la plantilla de cotizaciones MLY en formato XLSX."}, HTTPStatus.BAD_REQUEST)
                    return
                try:
                    result = quote_store.import_template(uploads[0].file.read())
                except (ValueError, KeyError, OSError, ET.ParseError, zipfile.BadZipFile) as error:
                    self.send_json({"error": str(error) or "No se pudo leer la plantilla MLY."}, HTTPStatus.UNPROCESSABLE_ENTITY)
                    return
                except sqlite3.Error:
                    self.send_json({"error": "No se pudo guardar el catálogo de la plantilla. Verifica el almacenamiento de cotizaciones."}, HTTPStatus.INTERNAL_SERVER_ERROR)
                    return
                self.send_json({"message": "Plantilla cargada. Clientes y productos listos para cotizar.", **result}, HTTPStatus.CREATED)
                return
            try:
                payload = json.loads(raw_body.decode("utf-8"))
                if product_add:
                    result = quote_store.add_product(payload)
                elif quote_update_match:
                    result = quote_store.update_quote(quote_update_match.group(1), payload, self.current_user()["username"])
                else:
                    result = quote_store.create_quote(payload, self.current_user()["username"])
            except (UnicodeDecodeError, json.JSONDecodeError):
                self.send_json({"error": "Los datos de la cotización no tienen un formato válido."}, HTTPStatus.BAD_REQUEST)
                return
            except ValueError as error:
                self.send_json({"error": str(error)}, HTTPStatus.UNPROCESSABLE_ENTITY)
                return
            except google_sheets.GoogleSheetsError as error:
                self.send_json({"error": str(error)}, HTTPStatus.SERVICE_UNAVAILABLE)
                return
            except (sqlite3.Error, OSError) as error:
                self.send_json({"error": "No fue posible guardar la cotización. Revisa el almacenamiento de la aplicación."}, HTTPStatus.INTERNAL_SERVER_ERROR)
                return
            self.send_json(result, HTTPStatus.CREATED)
            return
        if route not in {"/api/upload", "/api/simulation/upload"}:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        if not self.require_auth({"admin", "technician"}):
            return
        content_type = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in content_type:
            self.send_json({"error": "Envía archivos usando multipart/form-data."}, HTTPStatus.BAD_REQUEST)
            return
        content_length = int(self.headers.get("Content-Length", "0"))
        if content_length > MAX_UPLOAD_BYTES:
            self.send_json({"error": f"El archivo excede el límite de {MAX_UPLOAD_BYTES // 1024 // 1024} MB."}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            return
        # cgi fue eliminado en Python 3.13. El lector conserva los bytes XLSX
        # tal como los envía el navegador, incluido Chrome para Android.
        raw_body = self.rfile.read(content_length)
        uploads = multipart_uploads(content_type, raw_body)
        valid_uploads = [(Path(upload.filename or "").name, upload) for upload in uploads]
        valid_uploads = [(filename, upload) for filename, upload in valid_uploads if filename.lower().endswith(".xlsx")]
        if not valid_uploads:
            self.send_json({"error": "Selecciona al menos un archivo XLSX válido."}, HTTPStatus.BAD_REQUEST)
            return
        if route == "/api/simulation/upload":
            with tempfile.TemporaryDirectory() as temporary_directory:
                if len(valid_uploads) != 1:
                    self.send_json({"error": "Carga un solo XLSX que contenga el consumo horario y las hojas PVSyst."}, HTTPStatus.BAD_REQUEST)
                    return
                filename, upload = valid_uploads[0]
                temporary_file = Path(temporary_directory) / f"{uuid.uuid4().hex}_{filename}"
                with temporary_file.open("wb") as output:
                    shutil.copyfileobj(upload.file, output)
                try:
                    source = simulation_source(temporary_file)
                except (KeyError, OSError, ValueError, ET.ParseError, zipfile.BadZipFile) as error:
                    self.send_json({"error": f"El archivo no contiene una fuente completa de simulación: {error}"}, HTTPStatus.UNPROCESSABLE_ENTITY)
                    return
                with DATA_LOCK:
                    plant = query.get("plant", [""])[0].strip() or source.get("plant", "")
                    if not plant or len(plant) > 80:
                        self.send_json({"error": "Indica el nombre de la planta en la plantilla o en la aplicación (máximo 80 caracteres)."}, HTTPStatus.BAD_REQUEST)
                        return
                    entries = simulation_catalog()
                    previous = [entry for entry in entries if entry.get("plant", "").casefold() == plant.casefold()]
                    for entry in previous:
                        previous_path = SIMULATION_DIR / Path(str(entry.get("file", ""))).name
                        if previous_path.is_file():
                            previous_path.unlink()
                    entries = [entry for entry in entries if entry not in previous]
                    source_id = uuid.uuid4().hex
                    destination = SIMULATION_DIR / f"{source_id[:8]}_{filename}"
                    shutil.copyfile(temporary_file, destination)
                    entries.append({"id": source_id, "plant": plant, "file": destination.name, "sourceFile": filename, "year": source["year"], "updatedAt": datetime.now(timezone.utc).isoformat()})
                    save_simulation_catalog(entries)
            self.send_json({"message": "Fuente de simulación cargada", "source": {"id": source_id, "plant": plant, "file": filename, "year": source["year"]}}, HTTPStatus.CREATED)
            return
        # Guardar primero en un área temporal y validar registros reales. Esto
        # admite variantes de encabezados de FusionSolar sin aceptar inventarios.
        with tempfile.TemporaryDirectory() as temporary_directory:
            candidates = []
            invalid_files = []
            for filename, upload in valid_uploads:
                temporary_file = Path(temporary_directory) / f"{uuid.uuid4().hex}_{filename}"
                with temporary_file.open("wb") as output:
                    shutil.copyfileobj(upload.file, output)
                try:
                    record_count = len(parse_workbook(temporary_file)["rows"])
                except (KeyError, OSError, ET.ParseError, zipfile.BadZipFile):
                    record_count = 0
                if record_count:
                    candidates.append((filename, temporary_file))
                else:
                    invalid_files.append(filename)
            if invalid_files:
                self.send_json({"error": f"No se reemplazaron los datos. {', '.join(invalid_files)} no contiene registros históricos de telemetría. Exporta desde FusionSolar un informe por intervalos con hora, potencia y energía."}, HTTPStatus.UNPROCESSABLE_ENTITY)
                return

            with DATA_LOCK:
                # Una carga representa el período que la persona desea analizar. Limpiar
                # el lote anterior evita sumar exportaciones repetidas o de otra planta.
                for previous_file in DATA_DIR.glob("*.xlsx"):
                    previous_file.unlink()

                saved = []
                for filename, temporary_file in candidates:
                    destination = DATA_DIR / f"{uuid.uuid4().hex[:8]}_{filename}"
                    shutil.copyfile(temporary_file, destination)
                    saved.append(filename)
        self.send_json({"message": "Datos reemplazados", "files": saved}, HTTPStatus.CREATED)

    def do_DELETE(self):
        route = urlparse(self.path).path
        gallery_delete_match = re.fullmatch(r"/api/gallery/items/([a-f0-9]{32})", route)
        service_delete_match = re.fullmatch(r"/api/services/([a-f0-9]{32})", route)
        if route not in {"/api/data", "/api/simulation/data"} and not gallery_delete_match and not service_delete_match:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        if not self.require_auth({"admin"}):
            return
        if service_delete_match:
            try:
                service_store.delete_service(service_delete_match.group(1))
                self.send_json({"deleted": True})
            except ValueError as error:
                self.send_json({"error": str(error)}, HTTPStatus.NOT_FOUND)
            except google_sheets.GoogleSheetsError as error:
                self.send_json({"error": str(error)}, HTTPStatus.SERVICE_UNAVAILABLE)
            except (sqlite3.Error, OSError):
                self.send_json({"error": "No fue posible eliminar el servicio."}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        if gallery_delete_match:
            try:
                gallery_store.delete_item(gallery_delete_match.group(1))
                self.send_json({"deleted": True})
            except ValueError as error:
                self.send_json({"error": str(error)}, HTTPStatus.NOT_FOUND)
            except google_sheets.GoogleSheetsError as error:
                self.send_json({"error": str(error)}, HTTPStatus.SERVICE_UNAVAILABLE)
            except (sqlite3.Error, OSError):
                self.send_json({"error": "No fue posible eliminar la fotografía."}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        with DATA_LOCK:
            deleted = 0
            if route == "/api/simulation/data":
                source_id = parse_qs(urlparse(self.path).query).get("source", [""])[0]
                entries = simulation_catalog()
                selected = [entry for entry in entries if entry.get("id") == source_id] if source_id else entries
                for entry in selected:
                    previous_file = SIMULATION_DIR / Path(str(entry.get("file", ""))).name
                    if previous_file.is_file():
                        previous_file.unlink()
                        deleted += 1
                save_simulation_catalog([entry for entry in entries if entry not in selected])
            else:
                for previous_file in DATA_DIR.glob("*.xlsx"):
                    previous_file.unlink()
                    deleted += 1
        self.send_json({"message": "Datos eliminados", "deleted": deleted})

    def send_json(self, data: dict, status: HTTPStatus = HTTPStatus.OK, cookies: list[str] | None = None):
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        for cookie in cookies or []:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(payload)

    def send_bytes(self, payload: bytes, content_type: str, status: HTTPStatus = HTTPStatus.OK):
        if content_type not in {"image/jpeg", "image/png", "image/webp"}:
            self.send_error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
            return
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):
        print(f"[{self.log_date_time_string()}] {format % args}")


if __name__ == "__main__":
    # Render entrega PORT; localmente se conserva el acceso solo desde este equipo.
    host = os.environ.get("HOST", "0.0.0.0" if "PORT" in os.environ else "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    print(f"Análisis de Plantas FV disponible en http://{host}:{port}")
    ThreadingHTTPServer((host, port), Handler).serve_forever()
