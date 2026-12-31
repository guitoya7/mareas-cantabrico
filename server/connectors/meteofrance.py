"""Conector opcional Météo-France (ARPEGE 0.1° / AROME 0.025°) vía API WCS pública.

Requiere la variable de entorno opcional ``METEOFRANCE_API_KEY`` (gratuita en
https://portail-api.meteofrance.fr). Si no está configurada, el conector se omite
limpiamente sin realizar llamadas HTTP ni lanzar errores.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import httpx

from server.connectors.base import BaseConnector, ConnectorPayload
from server.connectors.dwd_icon_eu import (
    ECCODES_INSTALL_HINT,
    extract_points_from_grib_bytes,
    is_eccodes_available,
    pressure_pa_to_hpa,
    uv_to_wind_speed_direction,
)
from server.models import Spot
from server.spots import SPOTS

logger = logging.getLogger("mareas.connectors.meteofrance")

MADRID_TZ = ZoneInfo("Europe/Madrid")
METEOFRANCE_MAX_HORIZON_HOURS = 120
ARPEGE_HORIZON_HOURS = 102
AROME_HORIZON_HOURS = 42
SLOT_STEP_HOURS = 3

# Bounding box del Cantábrico occidental (cubre los 8 spots)
BBOX_MIN_LAT = 43.45
BBOX_MAX_LAT = 43.85
BBOX_MIN_LON = -7.80
BBOX_MAX_LON = -6.30

ARPEGE_WCS_BASE = (
    "https://public-api.meteofrance.fr/public/arpege/1.0/wcs/MF-NWP-GLOBAL-ARPEGE-01-EUROPE-WCS"
)
AROME_WCS_BASE = (
    "https://public-api.meteofrance.fr/public/arome/1.0/wcs/MF-NWP-HIGHRES-AROME-0025-FRANCE-WCS"
)

_WIND_U_IDS = ("U_COMPONENT_OF_WIND__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND",)
_WIND_V_IDS = ("V_COMPONENT_OF_WIND__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND",)
_WIND_SPD_IDS = ("WIND_SPEED__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND",)
_WIND_DIR_IDS = ("WIND_DIRECTION__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND",)
_GUST_IDS = (
    "WIND_SPEED_GUST__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND",
    "WIND_SPEED_MAXIMUM_GUST__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND",
)
_PRESSURE_IDS = (
    "PRESSURE__MEAN_SEA_LEVEL",
    "MEAN_SEA_LEVEL_PRESSURE__MEAN_SEA_LEVEL",
    "REDUCED_PRESSURE__MEAN_SEA_LEVEL",
)

_COVERAGE_RUN_RE = re.compile(
    r"^(.+?)___(\d{4}-\d{2}-\d{2}T\d{2}[:.]\d{2}[:.]\d{2}Z)(?:_([A-Za-z0-9]+))?$"
)


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _parse_run_timestamp(raw_ts: str) -> Optional[datetime]:
    """Convierte ``YYYY-MM-DDTHH.MM.SSZ`` o ``YYYY-MM-DDTHH:MM:SSZ`` a ``datetime`` UTC."""
    head, sep, tail = raw_ts.partition("T")
    if not sep:
        return None
    time_part = tail.rstrip("Z").replace(".", ":")
    try:
        return datetime.fromisoformat(f"{head}T{time_part}+00:00").astimezone(timezone.utc)
    except ValueError:
        return None


def parse_wcs_capabilities_coverages(xml_text: str) -> dict[str, dict[str, str]]:
    """Parsea un documento ``GetCapabilities`` WCS 2.0.1 ignorando namespaces.

    Devuelve ``{base_var_id: {run_iso_z: coverage_id}}`` (excluyendo sufijos de acumulación
    cuando existe la versión instantánea o conservando ``_PT1H``/``_PT3H`` para rachas).
    """
    result: dict[str, dict[str, str]] = {}
    if not xml_text or not xml_text.strip():
        return result

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        logger.warning("XML inválido en GetCapabilities WCS de Météo-France: %s", exc)
        return result

    for elem in root.iter():
        if _local_tag(elem.tag) != "CoverageId":
            continue
        cov_id = (elem.text or "").strip()
        if not cov_id:
            continue
        match = _COVERAGE_RUN_RE.match(cov_id)
        if not match:
            continue
        base_id, raw_ts, suffix = match.group(1), match.group(2), match.group(3)
        dt = _parse_run_timestamp(raw_ts)
        if dt is None:
            continue
        run_iso = dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        # Para rachas preferimos el valor sin sufijo o PT1H/PT3H; descartamos sufijos exóticos
        if suffix and suffix not in ("PT1H", "PT3H"):
            continue
        bucket = result.setdefault(base_id, {})
        existing = bucket.get(run_iso)
        if existing is None or (suffix is None and existing.endswith(("_PT1H", "_PT3H"))):
            bucket[run_iso] = cov_id

    return result


def _pick_first_matching_id(
    coverages: dict[str, dict[str, str]],
    candidates: tuple[str, ...],
) -> Optional[str]:
    for cand in candidates:
        if cand in coverages and coverages[cand]:
            return cand
    return None


def _select_latest_run(
    coverages: dict[str, dict[str, str]],
) -> Optional[dict[str, Any]]:
    """Selecciona la corrida WCS más reciente con variables de viento o presión."""
    u_id = _pick_first_matching_id(coverages, _WIND_U_IDS)
    v_id = _pick_first_matching_id(coverages, _WIND_V_IDS)
    spd_id = _pick_first_matching_id(coverages, _WIND_SPD_IDS)
    dir_id = _pick_first_matching_id(coverages, _WIND_DIR_IDS)
    gust_id = _pick_first_matching_id(coverages, _GUST_IDS)
    pres_id = _pick_first_matching_id(coverages, _PRESSURE_IDS)

    if u_id and v_id:
        required_runs = set(coverages[u_id]) & set(coverages[v_id])
    elif spd_id:
        required_runs = set(coverages[spd_id])
    elif pres_id:
        required_runs = set(coverages[pres_id])
    else:
        return None

    if not required_runs:
        return None

    # Ordenar de más reciente a más antigua y preferir una corrida que también tenga presión
    sorted_runs = sorted(required_runs, reverse=True)
    chosen_run: Optional[str] = None
    if pres_id:
        for run_iso in sorted_runs:
            if run_iso in coverages[pres_id]:
                chosen_run = run_iso
                break
    if chosen_run is None:
        chosen_run = sorted_runs[0]

    selected_vars: dict[str, tuple[str, bool]] = {}
    if u_id and v_id and chosen_run in coverages[u_id] and chosen_run in coverages[v_id]:
        selected_vars["u"] = (coverages[u_id][chosen_run], True)
        selected_vars["v"] = (coverages[v_id][chosen_run], True)
    elif spd_id and chosen_run in coverages[spd_id]:
        selected_vars["spd"] = (coverages[spd_id][chosen_run], True)
        if dir_id and chosen_run in coverages[dir_id]:
            selected_vars["dir"] = (coverages[dir_id][chosen_run], True)

    if gust_id and chosen_run in coverages[gust_id]:
        selected_vars["gust"] = (coverages[gust_id][chosen_run], True)
    if pres_id and chosen_run in coverages[pres_id]:
        selected_vars["pmsl"] = (coverages[pres_id][chosen_run], False)

    if not selected_vars:
        return None

    run_dt = datetime.fromisoformat(chosen_run.replace("Z", "+00:00")).astimezone(timezone.utc)
    return {
        "runIso": chosen_run,
        "runDt": run_dt,
        "vars": selected_vars,
    }


def _to_madrid_hour_key(dt_utc: datetime) -> str:
    return dt_utc.astimezone(MADRID_TZ).strftime("%Y-%m-%dT%H:00")


def build_meteofrance_three_hour_slots(
    hourly_map: dict[str, dict[str, float]],
    *,
    reference_now_madrid: Optional[datetime] = None,
    horizon_hours: int = METEOFRANCE_MAX_HORIZON_HOURS,
) -> tuple[dict[int, dict[str, Any]], Optional[str]]:
    """Alinea la serie de Météo-France (hora local ``Europe/Madrid``) a slots de 3h."""
    if not hourly_map:
        return {}, None

    all_keys = sorted(hourly_map.keys())
    now_local = reference_now_madrid or datetime.now(MADRID_TZ)
    today_00 = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    window_end = today_00 + timedelta(hours=horizon_hours + 2)

    has_in_today_window = False
    for key in all_keys:
        try:
            key_dt = datetime.strptime(key, "%Y-%m-%dT%H:%M").replace(tzinfo=MADRID_TZ)
        except ValueError:
            continue
        if (today_00 - timedelta(hours=2)) <= key_dt <= window_end:
            has_in_today_window = True
            break

    if has_in_today_window:
        start_dt = today_00
        first_date_key = today_00.strftime("%Y-%m-%d")
    else:
        first_date_key = all_keys[0][:10]
        start_dt = datetime.strptime(first_date_key, "%Y-%m-%d").replace(tzinfo=MADRID_TZ)

    max_slot_index = horizon_hours // SLOT_STEP_HOURS
    slots: dict[int, dict[str, Any]] = {}

    for slot_index in range(max_slot_index + 1):
        hours_from_start = slot_index * SLOT_STEP_HOURS
        target_dt = start_dt + timedelta(hours=hours_from_start)
        iso_key = target_dt.strftime("%Y-%m-%dT%H:00")

        point = hourly_map.get(iso_key)
        if point is None:
            for delta_h in (-1, 1):
                alt_key = (target_dt + timedelta(hours=delta_h)).strftime("%Y-%m-%dT%H:00")
                if alt_key in hourly_map:
                    point = hourly_map[alt_key]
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
            slot_data["windSpeed"] = round(float(point["windSpeed"]), 1)
        if "windGust" in point:
            gust_val = float(point["windGust"])
            if "windSpeed" in slot_data:
                gust_val = max(slot_data["windSpeed"], gust_val)
            slot_data["windGust"] = round(gust_val, 1)
        if "windDirection" in point:
            slot_data["windDirection"] = round(float(point["windDirection"]) % 360.0, 1)
        if "pressure" in point:
            slot_data["pressure"] = round(float(point["pressure"]), 1)

        if any(k in slot_data for k in ("windSpeed", "windGust", "windDirection", "pressure")):
            slots[slot_index] = slot_data

    return slots, first_date_key


class MeteoFranceConnector(BaseConnector):
    """Conector WCS de Météo-France (AROME 0.025° 0-42h + ARPEGE 0.1° 0-102h)."""

    name: str = "meteofrance"
    display_name: str = "Météo-France"
    priority: int = 35
    max_horizon_hours: Optional[int] = METEOFRANCE_MAX_HORIZON_HOURS

    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        arpege_wcs_base: str = ARPEGE_WCS_BASE,
        arome_wcs_base: str = AROME_WCS_BASE,
        timeout_seconds: float = 25.0,
        max_concurrency: int = 3,
        rate_limit_backoff_s: float = 1.0,
        cache_ttl_s: float = 10 * 60,
        temp_dir: Optional[str | Path] = None,
        client: Optional[httpx.AsyncClient] = None,
        reference_now_madrid: Optional[datetime] = None,
    ) -> None:
        self._explicit_api_key = api_key
        self.arpege_wcs_base = arpege_wcs_base.rstrip("/")
        self.arome_wcs_base = arome_wcs_base.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_concurrency = max(1, max_concurrency)
        self.rate_limit_backoff_s = rate_limit_backoff_s
        self._cache_ttl_s = cache_ttl_s
        env_temp = os.getenv("DWD_TEMP_DIR", "").strip()
        resolved_temp = temp_dir if temp_dir is not None else (env_temp or None)
        self.temp_dir: Optional[Path] = Path(resolved_temp) if resolved_temp else None
        self._external_client = client
        self._reference_now_madrid = reference_now_madrid

        self._cycle_lock = asyncio.Lock()
        self._cycle_cache: Optional[tuple[float, dict[str, dict[str, Any]]]] = None
        self._missing_key_logged = False
        self._eccodes_missing_logged = False

    def _get_api_key(self) -> str:
        if self._explicit_api_key is not None:
            return self._explicit_api_key.strip()
        return os.getenv("METEOFRANCE_API_KEY", "").strip()

    def _auth_headers(self, api_key: str) -> dict[str, str]:
        if api_key.startswith("Bearer "):
            return {"Authorization": api_key}
        return {"apikey": api_key}

    def begin_cycle(self) -> None:
        """Limpia la caché del ciclo para forzar una única descarga compartida por refresh."""
        self._cycle_cache = None
        self._missing_key_logged = False
        self._eccodes_missing_logged = False

    def end_cycle(self) -> None:
        """Libera la caché regional al terminar refresh_all_spots."""
        self._cycle_cache = None

    async def _request_with_retry(
        self,
        client: httpx.AsyncClient,
        sem: asyncio.Semaphore,
        url: str,
        *,
        params: Optional[list[tuple[str, str]]] = None,
        headers: dict[str, str],
    ) -> Optional[httpx.Response]:
        async with sem:
            for attempt in range(2):
                try:
                    resp = await client.get(url, params=params, headers=headers)
                except httpx.HTTPError as exc:
                    logger.warning("Error HTTP en Météo-France '%s': %s", url, exc)
                    return None

                if resp.status_code == 429 and attempt == 0:
                    retry_after_raw = resp.headers.get("Retry-After", "").strip()
                    try:
                        wait_s = min(5.0, max(0.01, float(retry_after_raw)))
                    except ValueError:
                        wait_s = self.rate_limit_backoff_s
                    logger.info("Météo-France HTTP 429; reintentando en %.2fs", wait_s)
                    await asyncio.sleep(wait_s)
                    continue

                return resp
        return None

    async def _fetch_model_hourly(
        self,
        client: httpx.AsyncClient,
        sem: asyncio.Semaphore,
        *,
        model_label: str,
        wcs_base: str,
        max_horizon_hours: int,
        headers: dict[str, str],
        target_spots: list[Spot],
    ) -> tuple[dict[str, dict[str, dict[str, float]]], Optional[str], bool]:
        """Descarga un modelo WCS (AROME o ARPEGE) en el bbox del Cantábrico en pasos de 3h.

        Devuelve ``(per_spot_hourly, run_iso, auth_failed)``.
        """
        caps_params = [
            ("service", "WCS"),
            ("version", "2.0.1"),
            ("request", "GetCapabilities"),
        ]
        caps_resp = await self._request_with_retry(
            client,
            sem,
            f"{wcs_base}/GetCapabilities",
            params=caps_params,
            headers=headers,
        )
        if caps_resp is None:
            return {}, None, False

        if caps_resp.status_code in (401, 403):
            logger.warning(
                "Météo-France %s rechazó credenciales (HTTP %d); se omite este modelo en el ciclo.",
                model_label,
                caps_resp.status_code,
            )
            return {}, None, True

        if caps_resp.status_code != 200 or not caps_resp.text:
            logger.warning(
                "Météo-France %s GetCapabilities devolvió HTTP %d.",
                model_label,
                caps_resp.status_code,
            )
            return {}, None, False

        coverages = parse_wcs_capabilities_coverages(caps_resp.text)
        selected = _select_latest_run(coverages)
        if selected is None:
            logger.warning("Météo-France %s sin corridas válidas en GetCapabilities.", model_label)
            return {}, None, False

        run_dt: datetime = selected["runDt"]
        run_iso: str = selected["runIso"]
        selected_vars: dict[str, tuple[str, bool]] = selected["vars"]
        steps = list(range(0, max_horizon_hours + 1, SLOT_STEP_HOURS))

        per_spot_hourly: dict[str, dict[str, dict[str, float]]] = {spot.id: {} for spot in target_spots}
        auth_failed = False

        async def _fetch_var_step(
            var_key: str,
            cov_id: str,
            needs_height_10: bool,
            valid_dt_utc: datetime,
        ) -> tuple[str, dict[str, float]]:
            nonlocal auth_failed
            if auth_failed:
                return var_key, {}

            time_str = valid_dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
            query_params: list[tuple[str, str]] = [
                ("service", "WCS"),
                ("version", "2.0.1"),
                ("request", "GetCoverage"),
                ("coverageId", cov_id),
                ("format", "application/wmo-grib"),
                ("subset", f"lat({BBOX_MIN_LAT},{BBOX_MAX_LAT})"),
                ("subset", f"long({BBOX_MIN_LON},{BBOX_MAX_LON})"),
                ("subset", f"time({time_str})"),
            ]
            if needs_height_10:
                query_params.append(("subset", "height(10)"))

            resp = await self._request_with_retry(
                client,
                sem,
                f"{wcs_base}/GetCoverage",
                params=query_params,
                headers=headers,
            )
            if resp is None:
                return var_key, {}
            if resp.status_code in (401, 403):
                auth_failed = True
                logger.warning(
                    "Météo-France %s rechazó credenciales en GetCoverage (HTTP %d).",
                    model_label,
                    resp.status_code,
                )
                return var_key, {}
            if resp.status_code != 200 or not resp.content:
                logger.debug(
                    "Météo-France %s GetCoverage %s (%s) devolvió HTTP %d",
                    model_label,
                    var_key,
                    time_str,
                    resp.status_code,
                )
                return var_key, {}

            try:
                values_by_spot, _coords = await asyncio.to_thread(
                    extract_points_from_grib_bytes,
                    resp.content,
                    target_spots,
                    temp_dir=self.temp_dir,
                )
                return var_key, values_by_spot
            except Exception as exc:
                logger.warning(
                    "Error decodificando GRIB2 de Météo-France %s (%s, %s): %s",
                    model_label,
                    var_key,
                    time_str,
                    exc,
                )
                return var_key, {}

        for step_h in steps:
            if auth_failed:
                break
            valid_dt_utc = run_dt + timedelta(hours=step_h)
            hour_key = _to_madrid_hour_key(valid_dt_utc)

            var_results = await asyncio.gather(
                *(
                    _fetch_var_step(var_key, cov_id, needs_h10, valid_dt_utc)
                    for var_key, (cov_id, needs_h10) in selected_vars.items()
                )
            )
            extracted = {k: v for k, v in var_results}

            for spot in target_spots:
                sid = spot.id
                entry: dict[str, float] = {}

                u_val = extracted.get("u", {}).get(sid)
                v_val = extracted.get("v", {}).get(sid)
                if u_val is not None and v_val is not None:
                    ws, wd = uv_to_wind_speed_direction(u_val, v_val)
                    entry["windSpeed"] = ws
                    entry["windDirection"] = wd
                else:
                    spd_val = extracted.get("spd", {}).get(sid)
                    if spd_val is not None and spd_val >= 0.0:
                        entry["windSpeed"] = round(spd_val * 3.6, 1)
                    dir_val = extracted.get("dir", {}).get(sid)
                    if dir_val is not None:
                        entry["windDirection"] = round(((dir_val % 360.0) + 360.0) % 360.0, 1)

                gust_val = extracted.get("gust", {}).get(sid)
                if gust_val is not None and gust_val >= 0.0:
                    entry["windGust"] = round(gust_val * 3.6, 1)

                pmsl_val = extracted.get("pmsl", {}).get(sid)
                if pmsl_val is not None:
                    hpa = pressure_pa_to_hpa(pmsl_val)
                    if hpa is not None:
                        entry["pressure"] = hpa

                if entry:
                    per_spot_hourly[sid][hour_key] = entry

        return per_spot_hourly, run_iso, auth_failed

    async def _load_cycle_data(
        self,
        api_key: str,
        extra_spot: Optional[Spot] = None,
    ) -> dict[str, dict[str, Any]]:
        target_spots = list(SPOTS)
        if extra_spot is not None and all(s.id != extra_spot.id for s in target_spots):
            target_spots.append(extra_spot)

        headers = self._auth_headers(api_key)
        sem = asyncio.Semaphore(self.max_concurrency)

        async def _run(client: httpx.AsyncClient) -> dict[str, dict[str, Any]]:
            # AROME 0.025° (0-42h) tiene prioridad en corto plazo; ARPEGE 0.1° (0-102h) cubre medio plazo
            arome_hourly, arome_run, _arome_auth = await self._fetch_model_hourly(
                client,
                sem,
                model_label="AROME",
                wcs_base=self.arome_wcs_base,
                max_horizon_hours=AROME_HORIZON_HOURS,
                headers=headers,
                target_spots=target_spots,
            )
            arpege_hourly, arpege_run, _arpege_auth = await self._fetch_model_hourly(
                client,
                sem,
                model_label="ARPEGE",
                wcs_base=self.arpege_wcs_base,
                max_horizon_hours=ARPEGE_HORIZON_HOURS,
                headers=headers,
                target_spots=target_spots,
            )

            per_spot: dict[str, dict[str, Any]] = {}
            for spot in target_spots:
                sid = spot.id
                combined: dict[str, dict[str, float]] = {}

                # Base: ARPEGE 0-102h
                for hkey, vals in arpege_hourly.get(sid, {}).items():
                    combined[hkey] = dict(vals)

                # Sobrescribir/enriquecer corto plazo (0-42h) con AROME de mayor resolución
                for hkey, vals in arome_hourly.get(sid, {}).items():
                    bucket = combined.setdefault(hkey, {})
                    bucket.update(vals)

                if not combined:
                    continue

                models_used: list[str] = []
                if arome_hourly.get(sid):
                    models_used.append("arome_0.025")
                if arpege_hourly.get(sid):
                    models_used.append("arpege_0.1")

                per_spot[sid] = {
                    "models": models_used,
                    "aromeRun": arome_run,
                    "arpegeRun": arpege_run,
                    "run": arpege_run or arome_run,
                    "hourly": combined,
                }

            return per_spot

        if self._external_client is not None:
            return await _run(self._external_client)

        timeout = httpx.Timeout(self.timeout_seconds, connect=min(10.0, self.timeout_seconds))
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            return await _run(client)

    async def fetch_for_spot(self, spot: Spot) -> Optional[ConnectorPayload]:
        """Devuelve la previsión normalizada de viento, rachas y presión de Météo-France."""
        api_key = self._get_api_key()
        if not api_key:
            if not self._missing_key_logged:
                logger.info(
                    "METEOFRANCE_API_KEY no configurada; se omite el conector de Météo-France."
                )
                self._missing_key_logged = True
            return None

        ok, err_detail = is_eccodes_available()
        if not ok:
            if not self._eccodes_missing_logged:
                logger.warning(
                    "Dependencia nativa ecCodes no disponible (%s). Se omite Météo-France. %s",
                    err_detail,
                    ECCODES_INSTALL_HINT,
                )
                self._eccodes_missing_logged = True
            return None

        now_utc = datetime.now(timezone.utc)
        fetched_at_ms = int(now_utc.timestamp() * 1000)

        try:
            async with self._cycle_lock:
                now_mono = time.monotonic()
                cache_valid = (
                    self._cycle_cache is not None
                    and (now_mono - self._cycle_cache[0]) < self._cache_ttl_s
                    and spot.id in self._cycle_cache[1]
                )
                if not cache_valid:
                    per_spot = await self._load_cycle_data(api_key, extra_spot=spot)
                    self._cycle_cache = (time.monotonic(), per_spot)
                spot_bundle = self._cycle_cache[1].get(spot.id) if self._cycle_cache else None
        except Exception:
            logger.exception("Error inesperado en MeteoFranceConnector para spot '%s'", spot.id)
            return None

        if not spot_bundle or not spot_bundle.get("hourly"):
            return None

        hourly_map: dict[str, dict[str, float]] = spot_bundle["hourly"]
        slots, first_date_key = build_meteofrance_three_hour_slots(
            hourly_map,
            reference_now_madrid=self._reference_now_madrid,
            horizon_hours=METEOFRANCE_MAX_HORIZON_HOURS,
        )
        if not slots:
            logger.warning("Météo-France no produjo tramos de 3h válidos para '%s'", spot.id)
            return None

        valid_time_iso = spot_bundle.get("run") or (
            f"{first_date_key}T00:00:00" if first_date_key else now_utc.isoformat()
        )

        raw_observations = [
            {
                "source": self.name,
                "validTime": str(valid_time_iso),
                "payload": {
                    "models": spot_bundle.get("models"),
                    "aromeRun": spot_bundle.get("aromeRun"),
                    "arpegeRun": spot_bundle.get("arpegeRun"),
                    "bbox": {
                        "minLat": BBOX_MIN_LAT,
                        "maxLat": BBOX_MAX_LAT,
                        "minLon": BBOX_MIN_LON,
                        "maxLon": BBOX_MAX_LON,
                    },
                    "spotId": spot.id,
                    "lat": spot.lat,
                    "lon": spot.lon,
                    "hourly": hourly_map,
                },
            }
        ]

        return {
            "source": self.display_name,
            "fetchedAt": fetched_at_ms,
            "validTime": str(valid_time_iso),
            "horizonHours": self.max_horizon_hours,
            "slots": slots,
            "rawObservations": raw_observations,
        }
