"""Conector oficial de AEMET OpenData: previsión horaria (0-48h), observación costera y avisos CAP."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import math
import os
import re
import tarfile
import time
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

import httpx

from server.connectors.base import BaseConnector, ConnectorPayload
from server.models import Spot

logger = logging.getLogger("mareas.connectors.aemet")

MADRID_TZ = ZoneInfo("Europe/Madrid")
AEMET_API_BASE = "https://opendata.aemet.es/opendata"
AEMET_HORIZON_HOURS = 48
SLOT_STEP_HOURS = 3
MAX_OBS_DISTANCE_KM = 45.0

# Conversión de siglas cardinales en español (e inglés como respaldo) a grados [0, 360)
CARDINAL_TO_DEGREES: dict[str, float] = {
    "N": 0.0,
    "NNE": 22.5,
    "NE": 45.0,
    "ENE": 67.5,
    "E": 90.0,
    "ESE": 112.5,
    "SE": 135.0,
    "SSE": 157.5,
    "S": 180.0,
    "SSO": 202.5,
    "SSW": 202.5,
    "SO": 225.0,
    "SW": 225.0,
    "OSO": 247.5,
    "WSW": 247.5,
    "O": 270.0,
    "W": 270.0,
    "ONO": 292.5,
    "WNW": 292.5,
    "NO": 315.0,
    "NW": 315.0,
    "NNO": 337.5,
    "NNW": 337.5,
}

# Códigos de zona Meteoalerta (CAP) relevantes para nuestros 8 spots
_ASTURIAS_WEST_COAST_GEOCODES = {"633301", "633302", "3301", "3302"}
_LUGO_MARINA_GEOCODES = {"712701", "2701"}

_RELEVANT_PHENOMENON_KEYWORDS = (
    "costero",
    "costeros",
    "coastal",
    "oleaje",
    "mar",
    "viento",
    "vientos",
    "racha",
    "wind",
)


def _strip_accents(text: str) -> str:
    """Elimina tildes y pasa a minúsculas para comparaciones tolerantes."""
    normalized = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in normalized if not unicodedata.combining(ch)).lower()


def decode_aemet_bytes(raw: bytes, content_type: str = "") -> str:
    """Decodifica respuestas de AEMET OpenData soportando ISO-8859-15 y UTF-8."""
    if not raw:
        return ""
    match = re.search(r"charset=([^\s;]+)", content_type or "", flags=re.IGNORECASE)
    if match:
        declared = match.group(1).strip().strip('"').lower()
        if declared in ("iso-8859-15", "latin-9", "latin9", "iso-8859-1", "latin-1"):
            try:
                return raw.decode(declared)
            except UnicodeDecodeError:
                pass
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return raw.decode("iso-8859-15")
        except UnicodeDecodeError:
            return raw.decode("latin-1", errors="replace")


def cardinal_to_degrees(direction: Any) -> Optional[float]:
    """Convierte dirección cardinal de AEMET (N, NO, O, SO...) a grados [0, 360).

    Devuelve ``None`` para ``C`` (calma) o valores no reconocidos sin lanzar error.
    """
    if direction is None:
        return None
    if isinstance(direction, (int, float)):
        val = float(direction)
        if math.isfinite(val):
            return round(((val % 360.0) + 360.0) % 360.0, 1)
        return None
    token = str(direction).strip().upper()
    if not token or token == "C" or token == "CALMA":
        return None
    if token in CARDINAL_TO_DEGREES:
        return CARDINAL_TO_DEGREES[token]
    try:
        val = float(token)
        if math.isfinite(val):
            return round(((val % 360.0) + 360.0) % 360.0, 1)
    except ValueError:
        pass
    return None


def _safe_float(raw: Any) -> Optional[float]:
    if raw is None or raw == "":
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    return val


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Distancia ortodrómica en kilómetros entre dos coordenadas WGS84."""
    r_km = 6371.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lam = math.radians(lon2 - lon1)
    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * (math.sin(d_lam / 2.0) ** 2)
    )
    return 2.0 * r_km * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def _parse_iso_utc(raw: Any) -> Optional[datetime]:
    """Parsea timestamps ISO (con o sin offset / Z) a datetime UTC."""
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # AEMET a veces devuelve offsets como +0000 o +0100 sin dos puntos
    if re.search(r"[+-]\d{4}$", text):
        text = f"{text[:-2]}:{text[-2:]}"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _first_scalar(value: Any) -> Any:
    if isinstance(value, list):
        return value[0] if value else None
    return value


def parse_aemet_hourly_wind(
    payload: Any,
) -> tuple[dict[str, dict[str, float]], Optional[str]]:
    """Extrae viento horario y rachas de `/prediccion/especifica/municipio/horaria/{ine}`.

    Devuelve ``(hourly_map, first_date_key)`` indexado por ``YYYY-MM-DDTHH:00`` en hora local
    (``Europe/Madrid``) con ``windSpeed`` (km/h), ``windGust`` (km/h) y ``windDirection`` (grados).
    """
    entry: Optional[dict[str, Any]] = None
    if isinstance(payload, list) and payload and isinstance(payload[0], dict):
        entry = payload[0]
    elif isinstance(payload, dict):
        entry = payload

    if not entry:
        return {}, None

    pred = entry.get("prediccion")
    if not isinstance(pred, dict):
        return {}, None
    dias = pred.get("dia")
    if not isinstance(dias, list):
        return {}, None

    hourly: dict[str, dict[str, float]] = {}
    first_date_key: Optional[str] = None

    for dia in dias:
        if not isinstance(dia, dict):
            continue
        raw_fecha = str(dia.get("fecha") or "").strip()
        if len(raw_fecha) < 10:
            continue
        date_key = raw_fecha[:10]
        if first_date_key is None:
            first_date_key = date_key

        items = dia.get("vientoAndRachaMax")
        if not isinstance(items, list):
            items = []

        for item in items:
            if not isinstance(item, dict):
                continue
            periodo = str(item.get("periodo") or "").strip()
            if not re.fullmatch(r"\d{1,2}", periodo):
                continue
            hour = int(periodo)
            if not (0 <= hour <= 23):
                continue
            iso_key = f"{date_key}T{hour:02d}:00"
            bucket = hourly.setdefault(iso_key, {})

            # Entrada de viento medio (direccion + velocidad)
            if "direccion" in item or "velocidad" in item:
                raw_dir = _first_scalar(item.get("direccion"))
                raw_vel = _first_scalar(item.get("velocidad"))
                dir_token = str(raw_dir).strip().upper() if raw_dir is not None else ""
                vel = _safe_float(raw_vel)

                if dir_token in ("C", "CALMA"):
                    bucket["windSpeed"] = round(max(0.0, vel if vel is not None else 0.0), 1)
                else:
                    if vel is not None and vel >= 0.0:
                        bucket["windSpeed"] = round(vel, 1)
                    deg = cardinal_to_degrees(raw_dir)
                    if deg is not None:
                        bucket["windDirection"] = deg

            # Entrada de racha máxima (AEMET usa el campo "value" en vientoAndRachaMax)
            if "value" in item:
                gust = _safe_float(_first_scalar(item.get("value")))
                if gust is not None and gust >= 0.0:
                    bucket["windGust"] = round(gust, 1)

        # Respaldo por si algún payload entrega listas separadas "viento" y "rachaMax"
        for item in dia.get("viento") or []:
            if not isinstance(item, dict):
                continue
            periodo = str(item.get("periodo") or "").strip()
            if not re.fullmatch(r"\d{1,2}", periodo):
                continue
            hour = int(periodo)
            if not (0 <= hour <= 23):
                continue
            iso_key = f"{date_key}T{hour:02d}:00"
            bucket = hourly.setdefault(iso_key, {})
            raw_dir = _first_scalar(item.get("direccion"))
            raw_vel = _first_scalar(item.get("velocidad"))
            dir_token = str(raw_dir).strip().upper() if raw_dir is not None else ""
            vel = _safe_float(raw_vel)
            if dir_token in ("C", "CALMA"):
                bucket.setdefault("windSpeed", round(max(0.0, vel if vel is not None else 0.0), 1))
            else:
                if vel is not None and vel >= 0.0:
                    bucket.setdefault("windSpeed", round(vel, 1))
                deg = cardinal_to_degrees(raw_dir)
                if deg is not None:
                    bucket.setdefault("windDirection", deg)

        for item in dia.get("rachaMax") or []:
            if not isinstance(item, dict):
                continue
            periodo = str(item.get("periodo") or "").strip()
            if not re.fullmatch(r"\d{1,2}", periodo):
                continue
            hour = int(periodo)
            if not (0 <= hour <= 23):
                continue
            gust = _safe_float(_first_scalar(item.get("value")))
            if gust is not None and gust >= 0.0:
                iso_key = f"{date_key}T{hour:02d}:00"
                hourly.setdefault(iso_key, {}).setdefault("windGust", round(gust, 1))

    # Eliminar buckets vacíos
    cleaned = {k: v for k, v in hourly.items() if v}
    return cleaned, first_date_key


def build_aemet_three_hour_slots(
    hourly: dict[str, dict[str, float]],
    first_date_key: Optional[str] = None,
    horizon_hours: int = AEMET_HORIZON_HOURS,
) -> tuple[dict[int, dict[str, Any]], Optional[str]]:
    """Alinea la previsión horaria de AEMET a bloques de 3h (0..48h)."""
    if not hourly:
        return {}, first_date_key

    all_keys = sorted(hourly.keys())
    base_date_key = first_date_key or all_keys[0][:10]
    start_dt = datetime.strptime(base_date_key, "%Y-%m-%d").replace(tzinfo=MADRID_TZ)

    max_slot_index = horizon_hours // SLOT_STEP_HOURS
    slots: dict[int, dict[str, Any]] = {}

    for slot_index in range(max_slot_index + 1):
        hours_from_start = slot_index * SLOT_STEP_HOURS
        target_dt = start_dt + timedelta(hours=hours_from_start)
        iso_key = target_dt.strftime("%Y-%m-%dT%H:00")

        point = hourly.get(iso_key)
        if point is None:
            for delta_h in (-1, 1):
                alt_key = (target_dt + timedelta(hours=delta_h)).strftime("%Y-%m-%dT%H:00")
                if alt_key in hourly:
                    point = hourly[alt_key]
                    break
        if not point:
            continue

        slot_data: dict[str, Any] = {
            "index": slot_index,
            "dayIndex": slot_index // 8,
            "dateKey": target_dt.strftime("%Y-%m-%d"),
            "hour": target_dt.hour,
            "hoursFromStart": hours_from_start,
        }

        if "windSpeed" in point:
            slot_data["windSpeed"] = round(point["windSpeed"], 1)
        if "windGust" in point:
            gust_val = point["windGust"]
            if "windSpeed" in slot_data:
                gust_val = max(slot_data["windSpeed"], gust_val)
            slot_data["windGust"] = round(gust_val, 1)
        if "windDirection" in point:
            slot_data["windDirection"] = round(point["windDirection"] % 360.0, 1)

        if any(k in slot_data for k in ("windSpeed", "windGust", "windDirection")):
            slots[slot_index] = slot_data

    return slots, base_date_key


def select_nearest_station_obs(
    observations: list[dict[str, Any]],
    spot: Spot,
    max_distance_km: float = MAX_OBS_DISTANCE_KM,
) -> Optional[dict[str, Any]]:
    """Selecciona la estación convencional de AEMET válida más cercana (<= 45 km)."""
    if not observations:
        return None

    # Mantener la observación más reciente por estación (idema)
    latest_by_station: dict[str, tuple[Optional[datetime], dict[str, Any]]] = {}
    for row in observations:
        if not isinstance(row, dict):
            continue
        lat = _safe_float(row.get("lat"))
        lon = _safe_float(row.get("lon"))
        if lat is None or lon is None:
            continue

        vv = _safe_float(row.get("vv"))
        vmax = _safe_float(row.get("vmax"))
        pres_nmar = _safe_float(row.get("pres_nmar"))
        pres = _safe_float(row.get("pres"))
        if vv is None and vmax is None and pres_nmar is None and pres is None:
            continue

        station_id = str(row.get("idema") or f"{lat:.4f},{lon:.4f}")
        dt_utc = _parse_iso_utc(row.get("fint"))
        existing = latest_by_station.get(station_id)
        if existing is None or (
            dt_utc is not None and (existing[0] is None or dt_utc > existing[0])
        ):
            latest_by_station[station_id] = (dt_utc, row)

    best_distance: Optional[float] = None
    best_record: Optional[dict[str, Any]] = None

    for station_id, (dt_utc, row) in latest_by_station.items():
        lat = float(row["lat"])
        lon = float(row["lon"])
        dist = haversine_km(spot.lat, spot.lon, lat, lon)
        if dist > max_distance_km:
            continue
        if best_distance is not None and dist >= best_distance:
            continue

        vv = _safe_float(row.get("vv"))
        vmax = _safe_float(row.get("vmax"))
        dv = _safe_float(row.get("dv"))
        pres_nmar = _safe_float(row.get("pres_nmar"))
        pres = _safe_float(row.get("pres"))
        pressure = pres_nmar if pres_nmar is not None else pres

        best_distance = dist
        best_record = {
            "stationId": station_id,
            "stationName": str(row.get("ubi") or station_id).strip(),
            "distanceKm": round(dist, 2),
            "timestamp": dt_utc.isoformat() if dt_utc else str(row.get("fint") or ""),
            "windSpeed": round(vv * 3.6, 1) if vv is not None and vv >= 0.0 else None,
            "windGust": round(vmax * 3.6, 1) if vmax is not None and vmax >= 0.0 else None,
            "windDirection": round(dv % 360.0, 1) if dv is not None else None,
            "pressure": round(pressure, 1) if pressure is not None and 850.0 <= pressure <= 1080.0 else None,
        }

    return best_record


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _find_child_text(elem: ET.Element, child_name: str) -> str:
    for child in elem:
        if _local_tag(child.tag) == child_name and child.text:
            return child.text.strip()
    return ""


def _map_cap_level(info_elem: ET.Element) -> Optional[str]:
    """Mapea el nivel de aviso de AEMET CAP a 'yellow' | 'orange' | 'red'."""
    for child in info_elem:
        if _local_tag(child.tag) != "parameter":
            continue
        vname = _strip_accents(_find_child_text(child, "valueName"))
        val = _strip_accents(_find_child_text(child, "value"))
        if "nivel" in vname or "level" in vname or "awareness_level" in vname:
            if "rojo" in val or "red" in val or val.startswith("4"):
                return "red"
            if "naranja" in val or "orange" in val or val.startswith("3"):
                return "orange"
            if "amarillo" in val or "yellow" in val or val.startswith("2"):
                return "yellow"

    severity = _strip_accents(_find_child_text(info_elem, "severity"))
    if severity == "extreme":
        return "red"
    if severity == "severe":
        return "orange"
    if severity == "moderate":
        return "yellow"
    return None


def _is_relevant_coastal_or_wind_event(event: str, headline: str) -> bool:
    combined = _strip_accents(f"{event} {headline}")
    return any(keyword in combined for keyword in _RELEVANT_PHENOMENON_KEYWORDS)


def parse_cap_xml_alert(
    xml_bytes: bytes,
    now_utc: Optional[datetime] = None,
) -> Optional[dict[str, Any]]:
    """Parsea un fichero XML CAP 1.2 individual de AEMET Meteoalerta."""
    ref_now = now_utc or datetime.now(timezone.utc)
    xml_text = decode_aemet_bytes(xml_bytes)
    if not xml_text.strip():
        return None
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None

    msg_type = _strip_accents(_find_child_text(root, "msgType"))
    status = _strip_accents(_find_child_text(root, "status"))
    if msg_type == "cancel" or status == "test":
        return None

    infos = [child for child in root if _local_tag(child.tag) == "info"]
    if not infos:
        return None

    # Priorizar bloque en español (es-ES / es)
    selected_info = infos[0]
    for info in infos:
        lang = _strip_accents(_find_child_text(info, "language"))
        if lang.startswith("es"):
            selected_info = info
            break

    expires_raw = _find_child_text(selected_info, "expires")
    if expires_raw:
        expires_dt = _parse_iso_utc(expires_raw)
        if expires_dt is not None and expires_dt <= ref_now:
            return None

    event = _find_child_text(selected_info, "event")
    headline = _find_child_text(selected_info, "headline")
    if not _is_relevant_coastal_or_wind_event(event, headline):
        return None

    level = _map_cap_level(selected_info)
    if level is None:
        return None

    onset_raw = _find_child_text(selected_info, "onset") or _find_child_text(selected_info, "effective")

    area_descs: list[str] = []
    geocodes: list[str] = []
    for child in selected_info:
        if _local_tag(child.tag) != "area":
            continue
        desc = _find_child_text(child, "areaDesc")
        if desc:
            area_descs.append(desc)
        for sub in child:
            if _local_tag(sub.tag) == "geocode":
                gval = _find_child_text(sub, "value")
                if gval:
                    geocodes.append(gval)

    return {
        "level": level,
        "phenomenon": event or "Fenómenos costeros",
        "headline": headline or event or "Aviso meteorológico AEMET",
        "onset": onset_raw or None,
        "expires": expires_raw or None,
        "source": "AEMET",
        "_areaDescs": area_descs,
        "_geocodes": geocodes,
    }


def parse_cap_tar_alerts(
    raw_bytes: bytes,
    now_utc: Optional[datetime] = None,
) -> list[dict[str, Any]]:
    """Extrae y parsea todos los avisos CAP activos de un archivo `.tar`/`.tar.gz` de AEMET."""
    if not raw_bytes:
        return []

    alerts: list[dict[str, Any]] = []
    # Intentar primero como archivo tar/tar.gz
    try:
        with tarfile.open(fileobj=io.BytesIO(raw_bytes), mode="r:*") as tf:
            for member in tf.getmembers():
                if not member.isfile() or not member.name.lower().endswith(".xml"):
                    continue
                extracted = tf.extractfile(member)
                if extracted is None:
                    continue
                parsed = parse_cap_xml_alert(extracted.read(), now_utc=now_utc)
                if parsed is not None:
                    alerts.append(parsed)
        return alerts
    except tarfile.TarError:
        pass

    # Respaldo por si AEMET devuelve un XML directo
    parsed = parse_cap_xml_alert(raw_bytes, now_utc=now_utc)
    if parsed is not None:
        alerts.append(parsed)
    return alerts


def _alert_matches_zone(alert: dict[str, Any], coastal_zone: Optional[str]) -> bool:
    """Comprueba si un aviso CAP afecta al litoral occidental asturiano o a A Mariña (Lugo)."""
    area_descs = [_strip_accents(d) for d in (alert.get("_areaDescs") or [])]
    geocodes = {str(g).strip() for g in (alert.get("_geocodes") or [])}

    if coastal_zone == "litoral_occidental_asturiano":
        if geocodes & _ASTURIAS_WEST_COAST_GEOCODES:
            return True
        for desc in area_descs:
            if "litoral occidental" in desc or "occidental asturian" in desc:
                return True
            if (
                ("litoral" in desc or "costa" in desc)
                and "asturi" in desc
                and "oriental" not in desc
            ):
                return True
        return False

    if coastal_zone == "a_marina_lugo":
        if geocodes & _LUGO_MARINA_GEOCODES:
            return True
        for desc in area_descs:
            if "marina" in desc:
                return True
            if ("litoral" in desc or "costa" in desc) and "lugo" in desc:
                return True
        return False

    return False


def filter_alerts_for_spot(
    raw_alerts: list[dict[str, Any]],
    spot: Spot,
) -> list[dict[str, Any]]:
    """Filtra y deduplica avisos CAP aplicables a un spot devolviendo el formato público."""
    seen: set[tuple[Any, ...]] = set()
    public_alerts: list[dict[str, Any]] = []

    for alert in raw_alerts:
        if not _alert_matches_zone(alert, spot.aemet_coastal_zone):
            continue
        public_item = {
            "level": alert["level"],
            "phenomenon": alert["phenomenon"],
            "headline": alert["headline"],
            "onset": alert.get("onset"),
            "expires": alert.get("expires"),
            "source": "AEMET",
        }
        dedup_key = (
            public_item["level"],
            public_item["phenomenon"],
            public_item["headline"],
            public_item["onset"],
            public_item["expires"],
        )
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        public_alerts.append(public_item)

    return public_alerts


class AemetConnector(BaseConnector):
    """Conector oficial de AEMET OpenData (previsión horaria 0-48h, estaciones costeras y CAP)."""

    name: str = "aemet"
    display_name: str = "AEMET"
    priority: int = 15
    max_horizon_hours: Optional[int] = AEMET_HORIZON_HOURS

    def __init__(
        self,
        api_key: Optional[str] = None,
        api_base_url: str = AEMET_API_BASE,
        timeout_seconds: float = 15.0,
        municipal_delay_s: float = 0.5,
        rate_limit_backoff_s: float = 1.5,
        cache_ttl_s: float = 10 * 60,
        client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self._explicit_api_key = api_key
        self.api_base_url = api_base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.municipal_delay_s = municipal_delay_s
        self.rate_limit_backoff_s = rate_limit_backoff_s
        self._cache_ttl_s = cache_ttl_s
        self._external_client = client

        self._missing_key_logged = False
        self._obs_cache: Optional[tuple[float, list[dict[str, Any]]]] = None
        self._cap_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._obs_lock = asyncio.Lock()
        self._cap_lock = asyncio.Lock()
        self._municipal_lock = asyncio.Lock()
        self._last_municipal_req_mono: float = 0.0

    def _get_api_key(self) -> str:
        if self._explicit_api_key is not None:
            return self._explicit_api_key.strip()
        return os.getenv("AEMET_API_KEY", "").strip()

    async def _get_with_429_retry(
        self,
        client: httpx.AsyncClient,
        url: str,
        headers: Optional[dict[str, str]] = None,
    ) -> httpx.Response:
        resp = await client.get(url, headers=headers)
        if resp.status_code == 429:
            retry_after = _safe_float(resp.headers.get("Retry-After"))
            delay = min(5.0, retry_after) if retry_after and retry_after > 0 else self.rate_limit_backoff_s
            logger.warning("AEMET devolvió HTTP 429 en %s; reintentando en %.1fs", url, delay)
            await asyncio.sleep(delay)
            resp = await client.get(url, headers=headers)
        return resp

    async def _fetch_double_hop(
        self,
        client: httpx.AsyncClient,
        endpoint: str,
        api_key: str,
        *,
        expect_json: bool = True,
    ) -> tuple[int, Any]:
        """Ejecuta el doble salto obligatorio de AEMET OpenData.

        1) ``GET /opendata{endpoint}`` con cabecera ``api_key`` -> extrae URL ``datos``.
        2) ``GET <datos>`` -> decodifica ``ISO-8859-15`` / ``UTF-8`` (o devuelve ``bytes`` si CAP).
        """
        meta_url = f"{self.api_base_url}{endpoint}"
        headers = {"api_key": api_key, "Accept": "application/json"}

        try:
            meta_resp = await self._get_with_429_retry(client, meta_url, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("Error de red en primer salto AEMET (%s): %s", endpoint, exc)
            return 0, None

        if meta_resp.status_code == 404:
            return 404, None
        if meta_resp.status_code != 200:
            logger.warning("AEMET %s devolvió HTTP %d", endpoint, meta_resp.status_code)
            return meta_resp.status_code, None

        meta_text = decode_aemet_bytes(meta_resp.content, meta_resp.headers.get("content-type", ""))
        try:
            meta_json = json.loads(meta_text)
        except ValueError:
            logger.warning("Respuesta no JSON en primer salto AEMET (%s)", endpoint)
            return 502, None

        if not isinstance(meta_json, dict):
            return 502, None

        estado = int(meta_json.get("estado") or 0)
        if estado == 404:
            return 404, None
        if estado == 429:
            logger.warning("AEMET %s indicó estado=429; reintentando en %.1fs", endpoint, self.rate_limit_backoff_s)
            await asyncio.sleep(self.rate_limit_backoff_s)
            try:
                meta_resp = await client.get(meta_url, headers=headers)
                meta_text = decode_aemet_bytes(meta_resp.content, meta_resp.headers.get("content-type", ""))
                meta_json = json.loads(meta_text)
                estado = int(meta_json.get("estado") or 0)
            except (httpx.HTTPError, ValueError):
                return 429, None

        if estado != 200 or not meta_json.get("datos"):
            logger.warning(
                "AEMET %s devolvió estado=%s (%s)",
                endpoint,
                estado,
                meta_json.get("descripcion", "sin datos"),
            )
            return estado or 502, None

        datos_url = str(meta_json["datos"])
        try:
            data_resp = await self._get_with_429_retry(client, datos_url)
        except httpx.HTTPError as exc:
            logger.warning("Error de red en segundo salto AEMET (%s): %s", endpoint, exc)
            return 0, None

        if data_resp.status_code == 404:
            return 404, None
        if data_resp.status_code != 200:
            logger.warning("AEMET datos %s devolvió HTTP %d", endpoint, data_resp.status_code)
            return data_resp.status_code, None

        if not expect_json:
            return 200, data_resp.content

        data_text = decode_aemet_bytes(data_resp.content, data_resp.headers.get("content-type", ""))
        try:
            return 200, json.loads(data_text)
        except ValueError as exc:
            logger.warning("Error parseando JSON de AEMET (%s): %s", endpoint, exc)
            return 502, None

    async def _fetch_municipal_hourly(
        self,
        client: httpx.AsyncClient,
        spot: Spot,
        api_key: str,
    ) -> tuple[dict[str, dict[str, float]], Optional[str]]:
        if not spot.aemet_ine:
            return {}, None

        # Pausa breve entre llamadas municipales para respetar rate limit de AEMET
        async with self._municipal_lock:
            now_mono = time.monotonic()
            elapsed = now_mono - self._last_municipal_req_mono
            if self._last_municipal_req_mono > 0 and elapsed < self.municipal_delay_s:
                await asyncio.sleep(self.municipal_delay_s - elapsed)
            self._last_municipal_req_mono = time.monotonic()

            endpoint = f"/api/prediccion/especifica/municipio/horaria/{spot.aemet_ine}"
            status, data = await self._fetch_double_hop(client, endpoint, api_key, expect_json=True)

        if status != 200 or data is None:
            return {}, None
        return parse_aemet_hourly_wind(data)

    async def _fetch_all_observations_cached(
        self,
        client: httpx.AsyncClient,
        api_key: str,
    ) -> list[dict[str, Any]]:
        """Descarga `/api/observacion/convencional/todas` una sola vez por ciclo."""
        async with self._obs_lock:
            now_mono = time.monotonic()
            if self._obs_cache and (now_mono - self._obs_cache[0]) < self._cache_ttl_s:
                return self._obs_cache[1]

            status, data = await self._fetch_double_hop(
                client,
                "/api/observacion/convencional/todas",
                api_key,
                expect_json=True,
            )
            obs_list = data if (status == 200 and isinstance(data, list)) else []
            if status == 200:
                self._obs_cache = (time.monotonic(), obs_list)
            return obs_list

    async def _fetch_cap_area_cached(
        self,
        client: httpx.AsyncClient,
        area_code: str,
        api_key: str,
        now_utc: datetime,
    ) -> tuple[bool, list[dict[str, Any]]]:
        """Descarga avisos CAP de un área (`63` Asturias / `71` Galicia) 1 vez por ciclo.

        Devuelve ``(ok, alerts)``; un ``404`` (sin avisos vigentes) se trata como ``(True, [])``.
        """
        async with self._cap_lock:
            now_mono = time.monotonic()
            cached = self._cap_cache.get(area_code)
            if cached and (now_mono - cached[0]) < self._cache_ttl_s:
                return True, cached[1]

            endpoint = f"/api/avisos_cap/ultimoelaborado/area/{area_code}"
            status, raw_bytes = await self._fetch_double_hop(
                client,
                endpoint,
                api_key,
                expect_json=False,
            )
            if status == 404:
                self._cap_cache[area_code] = (time.monotonic(), [])
                return True, []
            if status != 200 or not isinstance(raw_bytes, (bytes, bytearray)):
                return False, []

            alerts = parse_cap_tar_alerts(bytes(raw_bytes), now_utc=now_utc)
            self._cap_cache[area_code] = (time.monotonic(), alerts)
            return True, alerts

    async def fetch_for_spot(self, spot: Spot) -> Optional[ConnectorPayload]:
        """Obtiene previsión horaria, observación costera y avisos CAP de AEMET para un spot."""
        api_key = self._get_api_key()
        if not api_key:
            if not self._missing_key_logged:
                logger.info(
                    "AEMET_API_KEY no configurada; se omite el conector AEMET limpiamente."
                )
                self._missing_key_logged = True
            return None

        now_utc = datetime.now(timezone.utc)
        fetched_at_ms = int(now_utc.timestamp() * 1000)

        async def _run(client: httpx.AsyncClient) -> Optional[ConnectorPayload]:
            area_code = spot.aemet_cap_area or ("63" if spot.region == "Asturias" else "71")

            hourly_res, all_obs, cap_res = await asyncio.gather(
                self._fetch_municipal_hourly(client, spot, api_key),
                self._fetch_all_observations_cached(client, api_key),
                self._fetch_cap_area_cached(client, area_code, api_key, now_utc),
            )

            hourly_map, first_date_key = hourly_res
            cap_ok, raw_area_alerts = cap_res

            slots, resolved_date_key = build_aemet_three_hour_slots(
                hourly=hourly_map,
                first_date_key=first_date_key,
                horizon_hours=AEMET_HORIZON_HOURS,
            )
            nearest_obs = select_nearest_station_obs(all_obs, spot, max_distance_km=MAX_OBS_DISTANCE_KM)
            spot_alerts = filter_alerts_for_spot(raw_area_alerts, spot) if cap_ok else []

            if not slots and nearest_obs is None and not cap_ok:
                logger.warning("AEMET sin datos válidos para '%s'", spot.id)
                return None

            valid_time_iso = (
                (f"{resolved_date_key}T00:00:00" if resolved_date_key else None)
                or (nearest_obs.get("timestamp") if nearest_obs else None)
                or now_utc.isoformat()
            )

            raw_observations: list[dict[str, Any]] = []
            if hourly_map:
                raw_observations.append(
                    {
                        "source": "aemet_horaria",
                        "validTime": f"{resolved_date_key}T00:00:00" if resolved_date_key else str(valid_time_iso),
                        "payload": {
                            "spotId": spot.id,
                            "aemetIne": spot.aemet_ine,
                            "hourly": hourly_map,
                        },
                    }
                )
            if nearest_obs is not None:
                raw_observations.append(
                    {
                        "source": "aemet_obs",
                        "validTime": str(nearest_obs.get("timestamp") or valid_time_iso),
                        "payload": {
                            "spotId": spot.id,
                            **nearest_obs,
                        },
                    }
                )
            if cap_ok:
                raw_observations.append(
                    {
                        "source": "aemet_avisos",
                        "validTime": now_utc.isoformat(),
                        "payload": {
                            "spotId": spot.id,
                            "areaCode": area_code,
                            "coastalZone": spot.aemet_coastal_zone,
                            "alerts": spot_alerts,
                        },
                    }
                )

            return {
                "source": self.display_name,
                "fetchedAt": fetched_at_ms,
                "validTime": str(valid_time_iso),
                "horizonHours": self.max_horizon_hours,
                "slots": slots,
                "coastalAlerts": spot_alerts,
                "coastalObs": nearest_obs,
                "rawObservations": raw_observations,
            }

        try:
            if self._external_client is not None:
                return await _run(self._external_client)
            timeout = httpx.Timeout(self.timeout_seconds, connect=min(6.0, self.timeout_seconds))
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
                return await _run(client)
        except Exception:
            logger.exception("Error inesperado en AemetConnector para spot '%s'", spot.id)
            return None
