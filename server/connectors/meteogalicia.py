"""Conector de MeteoGalicia (THREDDS NCSS WRF + WW3 y soporte opcional MeteoSIX v5)."""

from __future__ import annotations

import asyncio
import csv
import io
import logging
import math
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

import httpx

from server.connectors.base import BaseConnector, ConnectorPayload
from server.models import Spot

logger = logging.getLogger("mareas.connectors.meteogalicia")

MADRID_TZ = ZoneInfo("Europe/Madrid")
DEFAULT_THREDDS_BASE_URL = "https://thredds.meteogalicia.gal/thredds"
METEOSIX_V5_URL = "https://servizos.meteogalicia.gal/apiv5/getNumericForecastInfo"

# Mallas WRF ordenadas de mayor a menor resolución (d03=4km, d02=12km)
WRF_GRIDS: list[tuple[str, str]] = [
    ("04km", "d03"),
    ("12km", "d02"),
]

# Mallas WW3 ordenadas de mayor a menor resolución (galicia 0.05°, iberico 0.25°, atn 0.5°)
WW3_GRIDS: list[str] = ["galicia", "iberico", "atn"]

# Desplazamientos hacia mar abierto (+latitud norte) para evitar celdas terrestres en WW3
SEA_LAT_OFFSETS: tuple[float, ...] = (0.0, 0.03, 0.04, 0.05, 0.08)

# Conjuntos candidatos de variables WW3 en THREDDS NCSS
WW3_VAR_CANDIDATES: tuple[tuple[str, str, str], ...] = (
    ("hs", "tp", "dir"),
    ("hs", "tp", "dirp"),
    ("hs", "tm02", "dirm"),
    ("hs", "tp", "dp"),
)

# Horizon máximo cubierto por WRF/WW3 de MeteoGalicia (0..96h)
METEOGALICIA_HORIZON_HOURS = 96
SLOT_STEP_HOURS = 3

# Valores centinela usados por MeteoGalicia para ausencia de dato
_MISSING_SENTINELS = {-9999.0, -999.0, 9999.0, 9.96921e36}


def _parse_float(raw: Any) -> Optional[float]:
    """Convierte un valor de CSV/JSON a float finito descartando NaN y centinelas."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
    else:
        text = str(raw).strip()
        if not text or text.lower() in {"nan", "null", "none", "n/a", "--"}:
            return None
        try:
            val = float(text)
        except ValueError:
            return None
    if not math.isfinite(val):
        return None
    if val in _MISSING_SENTINELS or abs(val) > 1e15:
        return None
    return val


def _normalize_col_name(col: str) -> tuple[str, str]:
    """Extrae el nombre base y unidad opcional de una cabecera CSV de THREDDS NCSS.

    Ejemplo: ``mod[unit="m s-1"]`` -> ``("mod", "m s-1")``.
    """
    clean = col.strip()
    match = re.match(r'^([^\[\s]+)(?:\[unit="([^"]+)"\])?', clean)
    if not match:
        return clean.lower(), ""
    return match.group(1).strip().lower(), (match.group(2) or "").strip().lower()


def _parse_iso_to_madrid(raw_ts: str) -> Optional[datetime]:
    """Convierte un timestamp ISO (UTC o con offset) a ``Europe/Madrid``."""
    text = raw_ts.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # MeteoSIX v5 devuelve offsets cortos como +01 o +02 sin :00
    if re.search(r"[+-]\d{2}$", text):
        text = f"{text}:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(MADRID_TZ)


def _wind_to_kmh(val: float, unit: str) -> float:
    """Convierte velocidad de viento a km/h según la unidad declarada."""
    if "km" in unit:
        return val
    if "kt" in unit or "knot" in unit:
        return val * 1.852
    # WRF THREDDS entrega m/s por defecto
    return val * 3.6


def _pressure_to_hpa(val: float, unit: str) -> float:
    """Convierte presión atmosférica a hPa."""
    if "hpa" in unit or "mb" in unit:
        return val
    # Si viene en Pascales (p.ej. 101325 Pa) convertimos a hPa
    if "pa" in unit or val > 2000.0:
        return val / 100.0
    return val


def _normalize_degrees(deg: float) -> float:
    return round(((deg % 360.0) + 360.0) % 360.0, 1)


def _kelvin_to_celsius(val: float) -> Optional[float]:
    """Convierte temperatura a °C (si > 150 se interpreta como Kelvin: K - 273.15)."""
    temp_c = val - 273.15 if val > 150.0 else val
    if not (-50.0 <= temp_c <= 60.0):
        return None
    return round(temp_c, 1)


def _precip_to_mm(val: float, unit: str) -> Optional[float]:
    """Normaliza precipitación a mm (>= 0.0)."""
    mm = val * 1000.0 if unit in {"m", "meter", "meters"} else val
    if mm < 0.0:
        mm = 0.0
    if mm > 500.0:
        return None
    return round(mm, 2)


def _cloud_to_pct(val: float, unit: str) -> int:
    """Normaliza nubosidad total a porcentaje entero [0, 100]."""
    pct = val
    if "%" not in unit and (unit in {"1", "fraction", "(0 - 1)", "0-1"} or (not unit and 0.0 <= val <= 1.0)):
        pct = val * 100.0
    return int(round(max(0.0, min(100.0, pct))))


def _is_valid_pressure(hpa: Optional[float]) -> bool:
    return hpa is not None and 850.0 <= hpa <= 1080.0


def _is_valid_wave_height(hs: Optional[float]) -> bool:
    return hs is not None and 0.0 < hs < 30.0


def _build_candidate_run_stamps(now_utc: Optional[datetime] = None) -> list[tuple[str, str]]:
    """Genera los pares ``(YYYYMMDD, HH00)`` candidatos más recientes (00Z y 12Z)."""
    ref = now_utc or datetime.now(timezone.utc)
    candidates: list[tuple[str, str]] = []
    # Probamos hasta 4 corridas hacia atrás (hoy 12Z/00Z, ayer 12Z/00Z)
    for days_back in (0, 1, 2):
        day = ref - timedelta(days=days_back)
        date_str = day.strftime("%Y%m%d")
        if days_back == 0:
            hours = ("1200", "0000") if ref.hour >= 14 else ("0000",)
        else:
            hours = ("1200", "0000")
        for hh in hours:
            candidates.append((date_str, hh))
    return candidates


def parse_wrf_ncss_csv(csv_text: str) -> dict[str, dict[str, float]]:
    """Parsea una respuesta CSV de THREDDS NCSS para WRF (viento, presión y tiempo costero).

    Devuelve un diccionario ``iso_madrid_hour -> {windSpeed, windGust?, windDirection, pressure, airTemp?, precipitationMm?, cloudCover?}``.
    """
    rows_out: dict[str, dict[str, float]] = {}
    reader = csv.DictReader(io.StringIO(csv_text.strip()))
    if not reader.fieldnames:
        return rows_out

    col_map: dict[str, tuple[str, str]] = {}
    for raw_col in reader.fieldnames:
        base, unit = _normalize_col_name(raw_col)
        col_map[base] = (raw_col, unit)

    time_col = None
    for candidate in ("time", "date", "datetime"):
        if candidate in col_map:
            time_col = col_map[candidate][0]
            break
    if time_col is None:
        return rows_out

    temp_key = next((k for k in ("temp", "t2m", "2t", "t2", "temperature") if k in col_map), None)
    prec_key = next((k for k in ("prec", "tp", "precipitation", "precipitation_amount", "rain") if k in col_map), None)
    cloud_key = next((k for k in ("cft", "clct", "tcc", "cloud_area_fraction", "cloud_cover", "cloudcover") if k in col_map), None)

    for row in reader:
        dt_local = _parse_iso_to_madrid(row.get(time_col, ""))
        if dt_local is None:
            continue

        entry: dict[str, float] = {}

        if "mod" in col_map:
            raw_col, unit = col_map["mod"]
            val = _parse_float(row.get(raw_col))
            if val is not None and val >= 0.0:
                entry["windSpeed"] = round(_wind_to_kmh(val, unit), 1)
        elif "u" in col_map and "v" in col_map:
            u_val = _parse_float(row.get(col_map["u"][0]))
            v_val = _parse_float(row.get(col_map["v"][0]))
            if u_val is not None and v_val is not None:
                speed_ms = math.hypot(u_val, v_val)
                entry["windSpeed"] = round(_wind_to_kmh(speed_ms, col_map["u"][1]), 1)
                # Dirección meteorológica (de dónde viene el viento)
                entry["windDirection"] = _normalize_degrees(
                    (math.degrees(math.atan2(-u_val, -v_val)) + 360.0) % 360.0
                )

        if "wind_gust" in col_map:
            raw_col, unit = col_map["wind_gust"]
            val = _parse_float(row.get(raw_col))
            if val is not None and val >= 0.0:
                entry["windGust"] = round(_wind_to_kmh(val, unit), 1)

        if "dir" in col_map:
            raw_col, _ = col_map["dir"]
            val = _parse_float(row.get(raw_col))
            if val is not None:
                entry["windDirection"] = _normalize_degrees(val)

        if "mslp" in col_map:
            raw_col, unit = col_map["mslp"]
            val = _parse_float(row.get(raw_col))
            if val is not None:
                hpa = round(_pressure_to_hpa(val, unit), 1)
                if _is_valid_pressure(hpa):
                    entry["pressure"] = hpa

        if temp_key is not None:
            raw_col, _unit = col_map[temp_key]
            val = _parse_float(row.get(raw_col))
            if val is not None:
                temp_c = _kelvin_to_celsius(val)
                if temp_c is not None:
                    entry["airTemp"] = temp_c

        if prec_key is not None:
            raw_col, unit = col_map[prec_key]
            val = _parse_float(row.get(raw_col))
            if val is not None:
                mm = _precip_to_mm(val, unit)
                if mm is not None:
                    entry["precipitationMm"] = mm

        if cloud_key is not None:
            raw_col, unit = col_map[cloud_key]
            val = _parse_float(row.get(raw_col))
            if val is not None:
                entry["cloudCover"] = float(_cloud_to_pct(val, unit))

        if entry:
            key = dt_local.strftime("%Y-%m-%dT%H:00")
            rows_out[key] = entry

    return rows_out


def parse_ww3_ncss_csv(csv_text: str) -> dict[str, dict[str, float]]:
    """Parsea una respuesta CSV de THREDDS NCSS para WW3/SWAN (oleaje).

    Devuelve ``iso_madrid_hour -> {waveHeight, wavePeriod, waveDirection}``.
    """
    rows_out: dict[str, dict[str, float]] = {}
    reader = csv.DictReader(io.StringIO(csv_text.strip()))
    if not reader.fieldnames:
        return rows_out

    col_map: dict[str, tuple[str, str]] = {}
    for raw_col in reader.fieldnames:
        base, unit = _normalize_col_name(raw_col)
        col_map[base] = (raw_col, unit)

    time_col = None
    for candidate in ("time", "date", "datetime"):
        if candidate in col_map:
            time_col = col_map[candidate][0]
            break
    if time_col is None:
        return rows_out

    hs_col = next((col_map[k][0] for k in ("hs", "swh", "significative_wave_height") if k in col_map), None)
    tp_col = next((col_map[k][0] for k in ("tp", "tm02", "tm01", "peak_wave_period", "mean_wave_period") if k in col_map), None)
    dir_col = next((col_map[k][0] for k in ("dir", "dirp", "dirm", "dp", "mean_wave_direction", "peak_wave_direction") if k in col_map), None)

    for row in reader:
        dt_local = _parse_iso_to_madrid(row.get(time_col, ""))
        if dt_local is None:
            continue

        entry: dict[str, float] = {}
        if hs_col:
            hs = _parse_float(row.get(hs_col))
            if _is_valid_wave_height(hs):
                entry["waveHeight"] = round(float(hs), 2)

        if tp_col:
            tp = _parse_float(row.get(tp_col))
            if tp is not None and 1.0 <= tp <= 30.0:
                entry["wavePeriod"] = round(tp, 1)

        if dir_col:
            wdir = _parse_float(row.get(dir_col))
            if wdir is not None:
                entry["waveDirection"] = _normalize_degrees(wdir)

        if "waveHeight" in entry:
            key = dt_local.strftime("%Y-%m-%dT%H:00")
            rows_out[key] = entry

    return rows_out


def parse_meteosix_v5_json(payload: dict[str, Any]) -> tuple[dict[str, dict[str, float]], dict[str, dict[str, float]]]:
    """Parsea la respuesta GeoJSON de MeteoSIX v5 separando variables WRF y WW3."""
    wrf_map: dict[str, dict[str, float]] = {}
    ww3_map: dict[str, dict[str, float]] = {}

    features = payload.get("features")
    if not isinstance(features, list) or not features:
        return wrf_map, ww3_map

    feature = features[0]
    if not isinstance(feature, dict) or feature.get("exception"):
        return wrf_map, ww3_map

    props = feature.get("properties") or {}
    days = props.get("days") or []

    for day in days:
        for var in day.get("variables") or []:
            var_name = str(var.get("name", "")).strip().lower()
            units = str(var.get("units", "")).strip().lower()
            for item in var.get("values") or []:
                dt_local = _parse_iso_to_madrid(str(item.get("timeInstant", "")))
                if dt_local is None:
                    continue
                key = dt_local.strftime("%Y-%m-%dT%H:00")

                if var_name == "wind":
                    speed = _parse_float(item.get("moduleValue"))
                    angle = _parse_float(item.get("directionValue"))
                    if speed is not None and speed >= 0.0:
                        wrf_map.setdefault(key, {})["windSpeed"] = round(_wind_to_kmh(speed, units or "km/h"), 1)
                    if angle is not None:
                        wrf_map.setdefault(key, {})["windDirection"] = _normalize_degrees(angle)
                elif var_name == "wind_gust":
                    gust = _parse_float(item.get("value"))
                    if gust is not None and gust >= 0.0:
                        wrf_map.setdefault(key, {})["windGust"] = round(_wind_to_kmh(gust, units or "km/h"), 1)
                elif var_name in {"mslp", "pressure"}:
                    pres = _parse_float(item.get("value"))
                    if pres is not None:
                        hpa = round(_pressure_to_hpa(pres, units), 1)
                        if _is_valid_pressure(hpa):
                            wrf_map.setdefault(key, {})["pressure"] = hpa
                elif var_name in {"temperature", "temp", "t2m"}:
                    temp_raw = _parse_float(item.get("value"))
                    if temp_raw is not None:
                        temp_c = _kelvin_to_celsius(temp_raw)
                        if temp_c is not None:
                            wrf_map.setdefault(key, {})["airTemp"] = temp_c
                elif var_name in {"precipitation_amount", "prec", "precipitation", "rain"}:
                    prec_raw = _parse_float(item.get("value"))
                    if prec_raw is not None:
                        mm = _precip_to_mm(prec_raw, units)
                        if mm is not None:
                            wrf_map.setdefault(key, {})["precipitationMm"] = mm
                elif var_name in {"cloud_area_fraction", "cft", "cloud_cover", "clct", "tcc"}:
                    cloud_raw = _parse_float(item.get("value"))
                    if cloud_raw is not None:
                        wrf_map.setdefault(key, {})["cloudCover"] = float(_cloud_to_pct(cloud_raw, units))
                elif var_name in {"significative_wave_height", "significant_wave_height"}:
                    hs = _parse_float(item.get("value"))
                    if _is_valid_wave_height(hs):
                        ww3_map.setdefault(key, {})["waveHeight"] = round(float(hs), 2)
                elif var_name in {"peak_wave_period", "mean_wave_period"}:
                    tp = _parse_float(item.get("value"))
                    if tp is not None and 1.0 <= tp <= 30.0:
                        ww3_map.setdefault(key, {})["wavePeriod"] = round(tp, 1)
                elif var_name in {"mean_wave_direction", "peak_wave_direction"}:
                    wdir = _parse_float(item.get("value"))
                    if wdir is not None:
                        ww3_map.setdefault(key, {})["waveDirection"] = _normalize_degrees(wdir)

    return wrf_map, ww3_map


def build_three_hour_slots(
    wrf_hourly: dict[str, dict[str, float]],
    ww3_hourly: dict[str, dict[str, float]],
    horizon_hours: int = METEOGALICIA_HORIZON_HOURS,
) -> tuple[dict[int, dict[str, Any]], Optional[str]]:
    """Agrupa las series horarias WRF + WW3 en bloques de 3 horas (00, 03, ..., 21).

    Devuelve ``(slots_by_index, start_date_key)`` donde ``index=0`` corresponde a
    las 00:00 locales del primer día disponible en los datos.
    """
    all_keys = sorted(set(wrf_hourly.keys()) | set(ww3_hourly.keys()))
    if not all_keys:
        return {}, None

    first_date_key = all_keys[0][:10]
    start_dt = datetime.strptime(first_date_key, "%Y-%m-%d").replace(tzinfo=MADRID_TZ)

    max_slot_index = horizon_hours // SLOT_STEP_HOURS
    slots: dict[int, dict[str, Any]] = {}

    for slot_index in range(max_slot_index + 1):
        hours_from_start = slot_index * SLOT_STEP_HOURS
        target_dt = start_dt + timedelta(hours=hours_from_start)
        iso_key = target_dt.strftime("%Y-%m-%dT%H:00")

        # Si falta la hora exacta, buscamos +/- 1h como respaldo cercano
        wrf_point = wrf_hourly.get(iso_key)
        if wrf_point is None:
            for delta_h in (-1, 1):
                alt_key = (target_dt + timedelta(hours=delta_h)).strftime("%Y-%m-%dT%H:00")
                if alt_key in wrf_hourly:
                    wrf_point = wrf_hourly[alt_key]
                    break

        ww3_point = ww3_hourly.get(iso_key)
        if ww3_point is None:
            for delta_h in (-1, 1):
                alt_key = (target_dt + timedelta(hours=delta_h)).strftime("%Y-%m-%dT%H:00")
                if alt_key in ww3_hourly:
                    ww3_point = ww3_hourly[alt_key]
                    break

        if not wrf_point and not ww3_point:
            continue

        slot_data: dict[str, Any] = {
            "index": slot_index,
            "dayIndex": slot_index // 8,
            "dateKey": target_dt.strftime("%Y-%m-%d"),
            "hour": target_dt.hour,
            "hoursFromStart": hours_from_start,
        }

        if wrf_point:
            if "windSpeed" in wrf_point:
                slot_data["windSpeed"] = wrf_point["windSpeed"]
            if "windGust" in wrf_point:
                slot_data["windGust"] = max(
                    wrf_point.get("windSpeed", 0.0),
                    wrf_point["windGust"],
                )
            elif "windSpeed" in wrf_point:
                slot_data["windGust"] = round(wrf_point["windSpeed"] * 1.25, 1)
            if "windDirection" in wrf_point:
                slot_data["windDirection"] = wrf_point["windDirection"]
            if "pressure" in wrf_point:
                slot_data["pressure"] = wrf_point["pressure"]
            if "airTemp" in wrf_point:
                slot_data["airTemp"] = round(float(wrf_point["airTemp"]), 1)
            if "cloudCover" in wrf_point:
                slot_data["cloudCover"] = int(round(max(0.0, min(100.0, float(wrf_point["cloudCover"])))))

            # Precipitación acumulada en el tramo de 3h sumando las horas [H, H+1, H+2] disponibles
            precip_vals: list[float] = []
            for dh in range(SLOT_STEP_HOURS):
                h_key = (target_dt + timedelta(hours=dh)).strftime("%Y-%m-%dT%H:00")
                h_entry = wrf_hourly.get(h_key)
                if h_entry is not None and "precipitationMm" in h_entry:
                    precip_vals.append(max(0.0, float(h_entry["precipitationMm"])))
            if precip_vals:
                slot_data["precipitationMm"] = round(max(0.0, sum(precip_vals)), 2)
            elif "precipitationMm" in wrf_point:
                slot_data["precipitationMm"] = round(max(0.0, float(wrf_point["precipitationMm"])), 2)

        if ww3_point:
            if "waveHeight" in ww3_point:
                slot_data["waveHeight"] = ww3_point["waveHeight"]
            if "wavePeriod" in ww3_point:
                slot_data["wavePeriod"] = ww3_point["wavePeriod"]
            if "waveDirection" in ww3_point:
                slot_data["waveDirection"] = ww3_point["waveDirection"]

        slots[slot_index] = slot_data

    return slots, first_date_key


class MeteoGaliciaConnector(BaseConnector):
    """Conector de alta resolución para MeteoGalicia (WRF 4km/12km + WW3).

    Prioriza los servicios públicos abiertos de THREDDS NCSS sin API key.
    Si ``METEOGALICIA_API_KEY`` está definida en el entorno, la utiliza como
    respaldo opcional (o fuente directa si THREDDS no responde).
    """

    name: str = "meteogalicia"
    display_name: str = "MeteoGalicia"
    priority: int = 10
    max_horizon_hours: Optional[int] = METEOGALICIA_HORIZON_HOURS

    def __init__(
        self,
        thredds_base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout_seconds: float = 15.0,
        client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.thredds_base_url = (
            thredds_base_url
            or os.getenv("METEOGALICIA_THREDDS_BASE_URL")
            or DEFAULT_THREDDS_BASE_URL
        ).rstrip("/")
        self.api_key = (api_key if api_key is not None else os.getenv("METEOGALICIA_API_KEY", "")).strip()
        self.timeout_seconds = timeout_seconds
        self._external_client = client
        # Caché en memoria de la última corrida descubierta por dataset (TTL 20 min)
        self._run_cache: dict[str, tuple[float, str]] = {}
        self._run_cache_ttl_s = 20 * 60

    async def _discover_latest_dataset_path(
        self,
        client: httpx.AsyncClient,
        cache_key: str,
        catalog_rel_path: str,
        filename_regex: str,
        fallback_paths: list[str],
    ) -> list[str]:
        """Devuelve una lista ordenada de rutas candidatas de dataset NCSS.

        Primero consulta el catálogo XML de THREDDS para localizar la corrida más
        reciente; si el catálogo falla o está vacío, usa las rutas candidatas por fecha.
        """
        now = time.monotonic()
        cached = self._run_cache.get(cache_key)
        if cached and (now - cached[0]) < self._run_cache_ttl_s:
            return [cached[1]] + [p for p in fallback_paths if p != cached[1]]

        discovered: list[str] = []
        catalog_url = f"{self.thredds_base_url}/catalog/{catalog_rel_path.lstrip('/')}"
        try:
            resp = await client.get(catalog_url)
            if resp.status_code == 200 and resp.text:
                root = ET.fromstring(resp.text)
                pattern = re.compile(filename_regex)
                matches: list[str] = []
                for elem in root.iter():
                    url_path = elem.attrib.get("urlPath") or ""
                    if url_path and pattern.search(url_path):
                        matches.append(url_path.lstrip("/"))
                if matches:
                    matches.sort(reverse=True)
                    discovered = matches[:2]
                    self._run_cache[cache_key] = (now, discovered[0])
        except (httpx.HTTPError, ET.ParseError) as exc:
            logger.debug("No se pudo leer catálogo THREDDS %s: %s", catalog_url, exc)

        combined = list(discovered)
        for p in fallback_paths:
            if p not in combined:
                combined.append(p)
        return combined

    async def _fetch_wrf_thredds(
        self,
        client: httpx.AsyncClient,
        spot: Spot,
    ) -> tuple[dict[str, dict[str, float]], Optional[str]]:
        """Descarga serie horaria WRF (4km -> fallback 12km) para un spot."""
        stamps = _build_candidate_run_stamps()
        var_candidates = (
            "wind_gust,mod,dir,mslp,temp,prec,cft",
            "wind_gust,mod,dir,mslp",
        )

        for scale, domain in WRF_GRIDS:
            fallback_paths = [
                f"wrf_2d_{scale}/fmrc/files/{date_str}/wrf_arw_det_history_{domain}_{date_str}_{hh}.nc4"
                for date_str, hh in stamps
            ]
            dataset_paths = await self._discover_latest_dataset_path(
                client=client,
                cache_key=f"wrf_{scale}",
                catalog_rel_path=f"wrf_2d_{scale}/fmrc/files/catalog.xml",
                filename_regex=rf"wrf_arw_det_history_{domain}_\d{{8}}_\d{{4}}\.nc4$",
                fallback_paths=fallback_paths,
            )

            for dataset_path in dataset_paths[:3]:
                url = f"{self.thredds_base_url}/ncss/grid/{dataset_path}"
                out_of_domain = False
                run_not_found = False

                for var_expr in var_candidates:
                    params = {
                        "var": var_expr,
                        "latitude": f"{spot.lat:.4f}",
                        "longitude": f"{spot.lon:.4f}",
                        "temporal": "all",
                        "accept": "csv",
                    }
                    try:
                        resp = await client.get(url, params=params)
                    except httpx.HTTPError as exc:
                        logger.warning(
                            "Error de red consultando WRF (%s) para %s: %s",
                            scale,
                            spot.id,
                            exc,
                        )
                        # Si hay timeout/conexión caída en THREDDS, no insistimos en más mallas
                        return {}, None

                    if resp.status_code == 200 and resp.text:
                        parsed = parse_wrf_ncss_csv(resp.text)
                        if parsed:
                            self._run_cache[f"wrf_{scale}"] = (time.monotonic(), dataset_path)
                            return parsed, f"wrf_{scale}:{dataset_path}"
                    elif resp.status_code == 400:
                        body_lower = (resp.text or "").lower()
                        if any(tok in body_lower for tok in ("outside", "bound", "bbox", "not contained")):
                            out_of_domain = True
                            break
                        # Si faltara alguna variable opcional (temp/prec/cft), reintentar solo núcleo viento/presión
                        if var_expr != var_candidates[-1]:
                            logger.debug(
                                "WRF (%s) devolvió HTTP 400 con '%s' para %s; reintentando variables base",
                                scale,
                                var_expr,
                                spot.id,
                            )
                            continue
                        out_of_domain = True
                        break
                    elif resp.status_code == 404:
                        # Corrida aún no publicada -> probar corrida anterior
                        logger.debug("Corrida WRF no publicada aún: %s", dataset_path)
                        run_not_found = True
                        break
                    else:
                        logger.warning(
                            "Respuesta inesperada WRF (%s) HTTP %d para %s",
                            scale,
                            resp.status_code,
                            spot.id,
                        )
                        break

                if out_of_domain:
                    logger.debug(
                        "Spot %s fuera de dominio WRF %s (HTTP 400), probando siguiente malla",
                        spot.id,
                        scale,
                    )
                    break
                if run_not_found:
                    continue

        return {}, None

    async def _fetch_ww3_thredds(
        self,
        client: httpx.AsyncClient,
        spot: Spot,
    ) -> tuple[dict[str, dict[str, float]], Optional[str], Optional[float]]:
        """Descarga serie horaria WW3 (galicia -> iberico -> atn) con desplazamiento mar adentro."""
        stamps = _build_candidate_run_stamps()

        for grid in WW3_GRIDS:
            fallback_paths = [
                f"ww3_{grid}/fmrc/files/{date_str}/ww3_{grid}_{date_str}_{hh}.nc"
                for date_str, hh in stamps
            ]
            dataset_paths = await self._discover_latest_dataset_path(
                client=client,
                cache_key=f"ww3_{grid}",
                catalog_rel_path=f"ww3_{grid}/fmrc/files/catalog.xml",
                filename_regex=rf"ww3_{grid}_\d{{8}}_\d{{4}}\.nc4?$",
                fallback_paths=fallback_paths,
            )

            for dataset_path in dataset_paths[:3]:
                url = f"{self.thredds_base_url}/ncss/grid/{dataset_path}"
                run_not_found = False
                out_of_domain = False

                for lat_offset in SEA_LAT_OFFSETS:
                    query_lat = spot.lat + lat_offset
                    var_matched = False

                    for var_tuple in WW3_VAR_CANDIDATES:
                        params = {
                            "var": ",".join(var_tuple),
                            "latitude": f"{query_lat:.4f}",
                            "longitude": f"{spot.lon:.4f}",
                            "temporal": "all",
                            "accept": "csv",
                        }
                        try:
                            resp = await client.get(url, params=params)
                        except httpx.HTTPError as exc:
                            logger.warning(
                                "Error de red consultando WW3 (%s) para %s: %s",
                                grid,
                                spot.id,
                                exc,
                            )
                            return {}, None, None

                        if resp.status_code == 404:
                            run_not_found = True
                            break

                        if resp.status_code == 400:
                            body_lower = resp.text.lower()
                            if "outside" in body_lower or "bound" in body_lower or "bbox" in body_lower:
                                out_of_domain = True
                                break
                            # Puede ser nombre de variable distinto; probamos siguiente combinación
                            continue

                        if resp.status_code == 200 and resp.text:
                            var_matched = True
                            parsed = parse_ww3_ncss_csv(resp.text)
                            if parsed:
                                self._run_cache[f"ww3_{grid}"] = (time.monotonic(), dataset_path)
                                if lat_offset > 0:
                                    logger.info(
                                        "Spot %s resuelto en celda marina WW3 (%s) con desplazamiento +%.2f° N",
                                        spot.id,
                                        grid,
                                        lat_offset,
                                    )
                                return parsed, f"ww3_{grid}:{dataset_path}", lat_offset
                            # Celda terrestre (todos NaN) -> probar siguiente desplazamiento norte
                            break

                    if run_not_found or out_of_domain:
                        break
                    if not var_matched:
                        # Ninguna combinación de variables válida para este archivo
                        break

                if out_of_domain:
                    logger.debug(
                        "Spot %s fuera de dominio WW3 %s, probando malla más amplia",
                        spot.id,
                        grid,
                    )
                    break
                if run_not_found:
                    continue

        return {}, None, None

    async def _fetch_meteosix_v5(
        self,
        client: httpx.AsyncClient,
        spot: Spot,
    ) -> tuple[dict[str, dict[str, float]], dict[str, dict[str, float]]]:
        """Consulta opcional a MeteoSIX v5 cuando ``METEOGALICIA_API_KEY`` está definida."""
        if not self.api_key:
            return {}, {}

        wrf_data: dict[str, dict[str, float]] = {}
        ww3_data: dict[str, dict[str, float]] = {}

        for lat_offset in SEA_LAT_OFFSETS[:4]:
            query_lat = spot.lat + lat_offset
            params = {
                "coords": f"{spot.lon:.4f},{query_lat:.4f}",
                "variables": (
                    "wind,wind_gust,mslp,"
                    "significative_wave_height,peak_wave_period,mean_wave_direction"
                ),
                "models": "WRF,WW3",
                "tz": "Europe/Madrid",
                "format": "application/json",
                "API_KEY": self.api_key,
            }
            try:
                resp = await client.get(METEOSIX_V5_URL, params=params)
                if resp.status_code != 200:
                    logger.warning(
                        "MeteoSIX v5 devolvió HTTP %d para %s",
                        resp.status_code,
                        spot.id,
                    )
                    return wrf_data, ww3_data
                data = resp.json()
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning("Error consultando MeteoSIX v5 para %s: %s", spot.id, exc)
                return wrf_data, ww3_data

            if isinstance(data, dict) and data.get("exception"):
                code = data["exception"].get("code")
                logger.warning("Excepción MeteoSIX v5 (código=%s) para %s", code, spot.id)
                return wrf_data, ww3_data

            w_part, m_part = parse_meteosix_v5_json(data)
            if not wrf_data and w_part:
                wrf_data = w_part
            if not ww3_data and m_part:
                ww3_data = m_part
            if wrf_data and ww3_data:
                break

        return wrf_data, ww3_data

    async def fetch_for_spot(self, spot: Spot) -> Optional[ConnectorPayload]:
        """Descarga WRF + WW3 de MeteoGalicia para un spot y normaliza a bloques de 3h."""
        fetched_at_ms = int(time.time() * 1000)

        async def _run(client: httpx.AsyncClient) -> Optional[ConnectorPayload]:
            (wrf_hourly, wrf_dataset), (ww3_hourly, ww3_dataset, sea_offset) = await asyncio.gather(
                self._fetch_wrf_thredds(client, spot),
                self._fetch_ww3_thredds(client, spot),
            )

            # Respaldo opcional con MeteoSIX v5 si hay API key configurada y falta WRF o WW3
            if self.api_key and (not wrf_hourly or not ww3_hourly):
                api_wrf, api_ww3 = await self._fetch_meteosix_v5(client, spot)
                if not wrf_hourly and api_wrf:
                    wrf_hourly = api_wrf
                    wrf_dataset = "meteosix_v5:WRF"
                if not ww3_hourly and api_ww3:
                    ww3_hourly = api_ww3
                    ww3_dataset = "meteosix_v5:WW3"

            if not wrf_hourly and not ww3_hourly:
                logger.warning(
                    "MeteoGalicia sin datos disponibles para spot '%s' (WRF y WW3 vacíos)",
                    spot.id,
                )
                return None

            if not wrf_hourly:
                logger.warning("MeteoGalicia sin datos WRF para spot '%s'", spot.id)
            if not ww3_hourly:
                logger.warning("MeteoGalicia sin datos WW3 para spot '%s'", spot.id)

            slots, first_date_key = build_three_hour_slots(
                wrf_hourly=wrf_hourly,
                ww3_hourly=ww3_hourly,
                horizon_hours=METEOGALICIA_HORIZON_HOURS,
            )
            if not slots:
                logger.warning("MeteoGalicia no produjo tramos de 3h válidos para '%s'", spot.id)
                return None

            valid_time_iso = (
                f"{first_date_key}T00:00:00"
                if first_date_key
                else datetime.fromtimestamp(fetched_at_ms / 1000, tz=timezone.utc).isoformat()
            )

            raw_observations: list[dict[str, Any]] = []
            if wrf_hourly:
                raw_observations.append(
                    {
                        "source": "meteogalicia_wrf",
                        "validTime": valid_time_iso,
                        "payload": {
                            "dataset": wrf_dataset,
                            "spotId": spot.id,
                            "lat": spot.lat,
                            "lon": spot.lon,
                            "hourly": wrf_hourly,
                        },
                    }
                )
            if ww3_hourly:
                raw_observations.append(
                    {
                        "source": "meteogalicia_ww3",
                        "validTime": valid_time_iso,
                        "payload": {
                            "dataset": ww3_dataset,
                            "spotId": spot.id,
                            "lat": spot.lat + (sea_offset or 0.0),
                            "lon": spot.lon,
                            "seaLatOffset": sea_offset or 0.0,
                            "hourly": ww3_hourly,
                        },
                    }
                )

            return {
                "source": self.display_name,
                "fetchedAt": fetched_at_ms,
                "validTime": valid_time_iso,
                "horizonHours": self.max_horizon_hours,
                "slots": slots,
                "rawObservations": raw_observations,
            }

        try:
            if self._external_client is not None:
                return await _run(self._external_client)
            timeout = httpx.Timeout(self.timeout_seconds, connect=min(8.0, self.timeout_seconds))
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
                return await _run(client)
        except Exception:
            logger.exception("Error inesperado en MeteoGaliciaConnector para spot '%s'", spot.id)
            return None
