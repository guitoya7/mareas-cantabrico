"""Conector de Puertos del Estado (Portus): boyas REDEXT, mareógrafos REDMAR y previsión SIMAR/WANA."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

import httpx

from server.connectors.base import BaseConnector, ConnectorPayload
from server.models import Spot
from server.spots import REDMAR_GAUGES, REDEXT_BUOYS, get_spot_puertos_refs

logger = logging.getLogger("mareas.connectors.puertos_estado")

MADRID_TZ = ZoneInfo("Europe/Madrid")
PORTUS_API_BASE = "https://portus.puertos.es/portussvr/api"

# IDs numéricos de parámetros en Portus RTData para boyas REDEXT:
# 13=Hm0, 17=Hmax, 34=Tp, 32=Tm02, 20=MeanDir, 21=MeanDirPeak,
# 38=WaterTemp, 42=WindSpeed(m/s), 40=WindDir
REDEXT_PARAM_IDS: list[int] = [13, 17, 34, 32, 20, 21, 38, 42, 40]
# ID numérico para nivel del mar en mareógrafos REDMAR
REDMAR_PARAM_IDS: list[int] = [27]

STALE_THRESHOLD_HOURS = 4.0
HISTORY_WINDOW_HOURS = 6.0
SIMAR_HORIZON_HOURS = 72
SLOT_STEP_HOURS = 3

DEFAULT_HEADERS: dict[str, str] = {
    "Accept": "application/json, text/plain, */*",
    "Content-Type": "application/json;charset=UTF-8",
    "Referer": "https://portus.puertos.es/",
    "User-Agent": "MareasCantabrico/1.0 (+https://github.com/guitoya7/mareas-cantabrico)",
}


def _parse_portus_timestamp(raw: Any) -> Optional[datetime]:
    """Parsea timestamps de Portus ('YYYY-MM-DD HH:MM:SS.0' en UTC) a datetime UTC."""
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    # Portus entrega fechas UTC en formato "2026-12-31 09:00:00.0"
    if text.endswith(".0"):
        text = text[:-2]
    text = text.replace(" ", "T")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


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


def _normalize_degrees(deg: float) -> float:
    return round(((deg % 360.0) + 360.0) % 360.0, 1)


def parse_redext_rows(
    rows: list[dict[str, Any]],
    now_utc: Optional[datetime] = None,
    window_hours: float = HISTORY_WINDOW_HOURS,
) -> list[dict[str, Any]]:
    """Normaliza lecturas horarias de una boya REDEXT (últimas 6 horas ordenadas de reciente a antigua)."""
    ref_now = now_utc or datetime.now(timezone.utc)
    cutoff = ref_now - timedelta(hours=window_hours)

    parsed_all: list[tuple[datetime, dict[str, Any]]] = []
    for entry in rows:
        if not isinstance(entry, dict):
            continue
        dt_utc = _parse_portus_timestamp(entry.get("fecha"))
        if dt_utc is None:
            continue

        values_by_id: dict[int, float] = {}
        for item in entry.get("datos") or []:
            if not isinstance(item, dict) or item.get("averia"):
                continue
            param_id = item.get("id")
            raw_val = _safe_float(item.get("valor"))
            if param_id is None or raw_val is None:
                continue
            factor = _safe_float(item.get("factor")) or 1.0
            if factor == 0.0:
                factor = 1.0
            values_by_id[int(param_id)] = raw_val / factor

        hm0 = values_by_id.get(13)
        tp = values_by_id.get(34) if 34 in values_by_id else values_by_id.get(32)
        wave_dir = values_by_id.get(20) if 20 in values_by_id else values_by_id.get(21)
        water_temp = values_by_id.get(38)
        wind_ms = values_by_id.get(42)
        wind_dir = values_by_id.get(40)

        if hm0 is None and tp is None and water_temp is None:
            continue

        record: dict[str, Any] = {
            "timestamp": dt_utc.isoformat(),
            "waveHeight": round(hm0, 2) if hm0 is not None and 0.0 <= hm0 < 30.0 else None,
            "wavePeriod": round(tp, 1) if tp is not None and 1.0 <= tp <= 30.0 else None,
            "waveDirection": _normalize_degrees(wave_dir) if wave_dir is not None else None,
            "waterTemp": round(water_temp, 2) if water_temp is not None and -2.0 <= water_temp <= 40.0 else None,
            "windSpeed": round(wind_ms * 3.6, 1) if wind_ms is not None and wind_ms >= 0.0 else None,
            "windDirection": _normalize_degrees(wind_dir) if wind_dir is not None else None,
        }
        parsed_all.append((dt_utc, record))

    parsed_all.sort(key=lambda pair: pair[0], reverse=True)
    recent = [rec for dt_utc, rec in parsed_all if dt_utc >= cutoff]
    # Si la boya tiene lecturas pero todas son antiguas (>6h), devolvemos la última para poder marcar isStale=True
    if not recent and parsed_all:
        return [parsed_all[0][1]]
    return recent


def parse_redmar_rows(
    rows: list[dict[str, Any]],
    now_utc: Optional[datetime] = None,
    window_hours: float = HISTORY_WINDOW_HOURS,
) -> list[dict[str, Any]]:
    """Normaliza lecturas de un mareógrafo REDMAR (muestreo horario de las últimas 6 horas)."""
    ref_now = now_utc or datetime.now(timezone.utc)
    cutoff = ref_now - timedelta(hours=window_hours)

    samples: list[tuple[datetime, dict[str, Any]]] = []
    seen_buckets: set[str] = set()

    for entry in rows:
        if not isinstance(entry, dict):
            continue
        dt_utc = _parse_portus_timestamp(entry.get("fecha"))
        if dt_utc is None or dt_utc < cutoff:
            continue

        # Muestreo cada 15 min como máximo para no inflar raw_observations con 360 filas por hora
        bucket = f"{dt_utc.strftime('%Y-%m-%dT%H')}:{dt_utc.minute // 15:02d}"
        if bucket in seen_buckets:
            continue

        sea_level_m: Optional[float] = None
        mean_level_m: Optional[float] = None
        hydro_zero_m: Optional[float] = None
        meteo_residual_m: Optional[float] = None

        for item in entry.get("datos") or []:
            if not isinstance(item, dict) or item.get("averia"):
                continue
            raw_val = _safe_float(item.get("valor"))
            if raw_val is None:
                continue
            factor = _safe_float(item.get("factor")) or 1.0
            val = raw_val / (factor if factor != 0.0 else 1.0)
            col = str(item.get("nombreColumna") or "").strip().lower()
            param_name = str(item.get("nombreParametro") or "").strip().lower()

            if item.get("id") == 27 or col == "nivel":
                sea_level_m = round(val, 3)
            elif col == "nivelmedio":
                mean_level_m = round(val, 3)
            elif col == "nivelcerohidrog":
                hydro_zero_m = round(val, 3)
            elif "residuo" in col or "residuo" in param_name or "surge" in col:
                meteo_residual_m = round(val, 3)

        if sea_level_m is None:
            continue

        seen_buckets.add(bucket)
        samples.append(
            (
                dt_utc,
                {
                    "timestamp": dt_utc.isoformat(),
                    "seaLevelRedmarM": sea_level_m,
                    "seaLevelMeanM": mean_level_m,
                    "seaLevelHydroZeroM": hydro_zero_m,
                    "meteoResidualM": meteo_residual_m,
                },
            )
        )

    samples.sort(key=lambda pair: pair[0], reverse=True)
    return [rec for _, rec in samples]


def parse_simar_wave_forecast(rows: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    """Parsea la serie horaria SIMAR/WANA (`predData/portus/WAVE/{id}`) a hora local Europe/Madrid.

    En Portus WANA, la dirección de oleaje (`Dir` de "Mar total") sigue la convención
    oceanográfica de propagación (*hacia dónde va*); se suma 180° para convertirla a
    dirección meteorológica de procedencia (0=N, 90=E, 180=S, 270=W), coherente con
    las boyas REDEXT y `ForecastSlot.waveDirection`.
    """
    hourly: dict[str, dict[str, float]] = {}

    for entry in rows:
        if not isinstance(entry, dict):
            continue
        dt_utc = _parse_portus_timestamp(entry.get("fecha"))
        if dt_utc is None:
            continue
        dt_local = dt_utc.astimezone(MADRID_TZ)

        hs: Optional[float] = None
        tp: Optional[float] = None
        tz: Optional[float] = None
        wave_dir_to: Optional[float] = None
        wind_ms: Optional[float] = None
        wind_dir_to: Optional[float] = None

        for item in entry.get("datos") or []:
            if not isinstance(item, dict):
                continue
            param = str(item.get("nombreParametro") or "").strip().lower()
            var = str(item.get("variableParametro") or "").strip().lower()
            val = _safe_float(item.get("valor"))
            if val is None:
                continue

            if var == "mar total":
                if param.startswith("hs"):
                    hs = val
                elif param.startswith("tp"):
                    tp = val
                elif param.startswith("tz"):
                    tz = val
                elif param == "dir":
                    wave_dir_to = val
            elif var == "viento":
                if param.startswith("vv"):
                    wind_ms = val
                elif param == "dir":
                    wind_dir_to = val

        if hs is None or not (0.0 < hs < 30.0):
            continue

        point: dict[str, float] = {
            "waveHeight": round(hs, 2),
        }
        period = tp if (tp is not None and 1.0 <= tp <= 30.0) else tz
        if period is not None and 1.0 <= period <= 30.0:
            point["wavePeriod"] = round(period, 1)
        if wave_dir_to is not None:
            # Conversión propagación -> procedencia
            point["waveDirection"] = _normalize_degrees(wave_dir_to + 180.0)
        if wind_ms is not None and wind_ms >= 0.0:
            point["windSpeed"] = round(wind_ms * 3.6, 1)
        if wind_dir_to is not None:
            point["windDirection"] = _normalize_degrees(wind_dir_to + 180.0)

        key = dt_local.strftime("%Y-%m-%dT%H:00")
        hourly[key] = point

    return hourly


def build_simar_three_hour_slots(
    simar_hourly: dict[str, dict[str, float]],
    horizon_hours: int = SIMAR_HORIZON_HOURS,
) -> tuple[dict[int, dict[str, Any]], Optional[str]]:
    """Convierte la serie horaria SIMAR/WANA a tramos de 3h (00, 03, ..., 21)."""
    if not simar_hourly:
        return {}, None

    all_keys = sorted(simar_hourly.keys())
    first_date_key = all_keys[0][:10]
    start_dt = datetime.strptime(first_date_key, "%Y-%m-%d").replace(tzinfo=MADRID_TZ)

    max_slot_index = horizon_hours // SLOT_STEP_HOURS
    slots: dict[int, dict[str, Any]] = {}

    for slot_index in range(max_slot_index + 1):
        hours_from_start = slot_index * SLOT_STEP_HOURS
        target_dt = start_dt + timedelta(hours=hours_from_start)
        iso_key = target_dt.strftime("%Y-%m-%dT%H:00")

        point = simar_hourly.get(iso_key)
        if point is None:
            for delta_h in (-1, 1):
                alt_key = (target_dt + timedelta(hours=delta_h)).strftime("%Y-%m-%dT%H:00")
                if alt_key in simar_hourly:
                    point = simar_hourly[alt_key]
                    break
        if not point:
            continue

        slot_data: dict[str, Any] = {
            "index": slot_index,
            "dayIndex": slot_index // 8,
            "dateKey": target_dt.strftime("%Y-%m-%d"),
            "hour": target_dt.hour,
            "hoursFromStart": hours_from_start,
            "waveHeight": point["waveHeight"],
        }
        if "wavePeriod" in point:
            slot_data["wavePeriod"] = point["wavePeriod"]
        if "waveDirection" in point:
            slot_data["waveDirection"] = point["waveDirection"]
        if "windSpeed" in point:
            slot_data["windSpeed"] = point["windSpeed"]
            slot_data["windGust"] = round(point["windSpeed"] * 1.25, 1)
        if "windDirection" in point:
            slot_data["windDirection"] = point["windDirection"]

        slots[slot_index] = slot_data

    return slots, first_date_key


def _reading_age_hours(reading: dict[str, Any], now_utc: datetime) -> Optional[float]:
    ts = reading.get("timestamp")
    if not ts:
        return None
    dt = _parse_portus_timestamp(ts)
    if dt is None:
        return None
    return max(0.0, (now_utc - dt).total_seconds() / 3600.0)


def select_realtime_buoy(
    primary_meta: dict[str, Any],
    primary_readings: list[dict[str, Any]],
    secondary_meta: dict[str, Any],
    secondary_readings: list[dict[str, Any]],
    now_utc: Optional[datetime] = None,
) -> tuple[Optional[dict[str, Any]], list[dict[str, Any]], str]:
    """Aplica la lógica de conmutación automática boya principal -> secundaria (> 4h o sin datos).

    Devuelve ``(realtime_buoy_dict_or_none, selected_readings_6h, selected_station_name)``.
    """
    ref_now = now_utc or datetime.now(timezone.utc)

    def _to_realtime(meta: dict[str, Any], latest: dict[str, Any], stale: bool) -> dict[str, Any]:
        return {
            "stationName": str(meta["name"]),
            "updatedAt": latest.get("timestamp"),
            "waveHeight": latest.get("waveHeight"),
            "wavePeriod": latest.get("wavePeriod"),
            "waveDirection": latest.get("waveDirection"),
            "waterTemp": latest.get("waterTemp"),
            "isStale": stale,
        }

    p_latest = primary_readings[0] if primary_readings else None
    p_age = _reading_age_hours(p_latest, ref_now) if p_latest else None
    p_fresh = p_latest is not None and p_age is not None and p_age <= STALE_THRESHOLD_HOURS

    if p_fresh and p_latest is not None:
        return _to_realtime(primary_meta, p_latest, stale=False), primary_readings, str(primary_meta["name"])

    s_latest = secondary_readings[0] if secondary_readings else None
    s_age = _reading_age_hours(s_latest, ref_now) if s_latest else None
    s_fresh = s_latest is not None and s_age is not None and s_age <= STALE_THRESHOLD_HOURS

    if s_fresh and s_latest is not None:
        logger.warning(
            "Boya principal '%s' sin datos recientes (edad=%s h); conmutando a secundaria '%s'",
            primary_meta["name"],
            f"{p_age:.1f}" if p_age is not None else "N/A",
            secondary_meta["name"],
        )
        return _to_realtime(secondary_meta, s_latest, stale=False), secondary_readings, str(secondary_meta["name"])

    # Ambas boyas sin lecturas frescas (< 4h): devolvemos la más reciente marcada isStale=True si existe
    if p_latest is not None and (s_latest is None or (p_age is not None and (s_age is None or p_age <= s_age))):
        logger.warning("Ambas boyas desactualizadas; devolviendo '%s' con isStale=True", primary_meta["name"])
        return _to_realtime(primary_meta, p_latest, stale=True), primary_readings, str(primary_meta["name"])

    if s_latest is not None:
        logger.warning("Ambas boyas desactualizadas; devolviendo '%s' con isStale=True", secondary_meta["name"])
        return _to_realtime(secondary_meta, s_latest, stale=True), secondary_readings, str(secondary_meta["name"])

    logger.warning(
        "Ni '%s' ni '%s' devolvieron lecturas válidas; realtimeBuoy=None",
        primary_meta["name"],
        secondary_meta["name"],
    )
    return None, [], str(primary_meta["name"])


class PuertosEstadoConnector(BaseConnector):
    """Conector de Puertos del Estado (Portus) para boyas REDEXT, mareógrafos REDMAR y SIMAR/WANA."""

    name: str = "puertos_estado"
    display_name: str = "Puertos del Estado"
    priority: int = 20
    max_horizon_hours: Optional[int] = SIMAR_HORIZON_HOURS

    def __init__(
        self,
        api_base_url: str = PORTUS_API_BASE,
        timeout_seconds: float = 10.0,
        client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.api_base_url = api_base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self._external_client = client
        # Caché corta (5 min) para no repetir descargas de las 2 boyas y 2 mareógrafos en los 8 spots
        self._station_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._station_cache_ttl_s = 5 * 60

    async def _fetch_redext_buoy(
        self,
        client: httpx.AsyncClient,
        buoy_key: str,
        now_utc: datetime,
    ) -> list[dict[str, Any]]:
        meta = REDEXT_BUOYS[buoy_key]
        station_id = int(meta["id"])
        cache_key = f"redext:{station_id}"

        now_mono = time.monotonic()
        cached = self._station_cache.get(cache_key)
        if cached and (now_mono - cached[0]) < self._station_cache_ttl_s:
            return cached[1]

        url = f"{self.api_base_url}/RTData/station/{station_id}?locale=es"
        try:
            resp = await client.post(url, json=REDEXT_PARAM_IDS)
            if resp.status_code != 200:
                logger.warning("Portus REDEXT %s (%d) devolvió HTTP %d", meta["name"], station_id, resp.status_code)
                return []
            raw_rows = resp.json()
            if not isinstance(raw_rows, list):
                return []
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Error descargando boya REDEXT %s (%d): %s", meta["name"], station_id, exc)
            return []

        readings = parse_redext_rows(raw_rows, now_utc=now_utc)
        self._station_cache[cache_key] = (now_mono, readings)
        if readings:
            latest = readings[0]
            logger.info(
                "Portus REDEXT %s (%d): Hm0=%sm, Tp=%ss, Dir=%s°, T_agua=%s°C (%s)",
                meta["name"],
                station_id,
                latest.get("waveHeight"),
                latest.get("wavePeriod"),
                latest.get("waveDirection"),
                latest.get("waterTemp"),
                latest.get("timestamp"),
            )
        return readings

    async def _fetch_redmar_gauge(
        self,
        client: httpx.AsyncClient,
        gauge_key: str,
        now_utc: datetime,
    ) -> list[dict[str, Any]]:
        meta = REDMAR_GAUGES[gauge_key]
        station_id = int(meta["id"])
        cache_key = f"redmar:{station_id}"

        now_mono = time.monotonic()
        cached = self._station_cache.get(cache_key)
        if cached and (now_mono - cached[0]) < self._station_cache_ttl_s:
            return cached[1]

        url = f"{self.api_base_url}/RTData/station/{station_id}?locale=es"
        try:
            resp = await client.post(url, json=REDMAR_PARAM_IDS)
            if resp.status_code != 200:
                logger.warning("Portus REDMAR %s (%d) devolvió HTTP %d", meta["name"], station_id, resp.status_code)
                return []
            raw_rows = resp.json()
            if not isinstance(raw_rows, list):
                return []
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Error descargando mareógrafo REDMAR %s (%d): %s", meta["name"], station_id, exc)
            return []

        readings = parse_redmar_rows(raw_rows, now_utc=now_utc)
        self._station_cache[cache_key] = (now_mono, readings)
        if readings:
            latest = readings[0]
            logger.info(
                "Portus REDMAR %s (%d): nivel=%sm, nivelMedio=%sm (%s)",
                meta["name"],
                station_id,
                latest.get("seaLevelRedmarM"),
                latest.get("seaLevelMeanM"),
                latest.get("timestamp"),
            )
        return readings

    async def _fetch_simar_point(
        self,
        client: httpx.AsyncClient,
        spot: Spot,
        simar_point_id: int,
    ) -> dict[str, dict[str, float]]:
        url = f"{self.api_base_url}/predData/portus/WAVE/{simar_point_id}?locale=es"
        try:
            resp = await client.get(url)
            if resp.status_code != 200:
                logger.warning(
                    "Portus SIMAR/WANA punto %d para %s devolvió HTTP %d (se continúa sin SIMAR)",
                    simar_point_id,
                    spot.id,
                    resp.status_code,
                )
                return {}
            raw_rows = resp.json()
            if not isinstance(raw_rows, list):
                return {}
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning(
                "Error descargando SIMAR/WANA punto %d para %s (se continúa sin SIMAR): %s",
                simar_point_id,
                spot.id,
                exc,
            )
            return {}

        return parse_simar_wave_forecast(raw_rows)

    async def fetch_for_spot(self, spot: Spot) -> Optional[ConnectorPayload]:
        """Obtiene lecturas REDEXT, REDMAR y previsión SIMAR/WANA para un spot."""
        refs = get_spot_puertos_refs(spot.id)
        if refs is None:
            logger.warning("Spot '%s' sin referencias de Puertos del Estado configuradas", spot.id)
            return None

        primary_key = str(refs["primaryBuoy"])
        secondary_key = str(refs["secondaryBuoy"])
        gauge_key = str(refs["tideGauge"])
        simar_point_id = int(refs["simarPointId"])

        now_utc = datetime.now(timezone.utc)
        fetched_at_ms = int(now_utc.timestamp() * 1000)

        async def _run(client: httpx.AsyncClient) -> Optional[ConnectorPayload]:
            primary_readings, secondary_readings, redmar_readings, simar_hourly = await asyncio.gather(
                self._fetch_redext_buoy(client, primary_key, now_utc),
                self._fetch_redext_buoy(client, secondary_key, now_utc),
                self._fetch_redmar_gauge(client, gauge_key, now_utc),
                self._fetch_simar_point(client, spot, simar_point_id),
            )

            realtime_buoy, selected_buoy_readings, selected_station_name = select_realtime_buoy(
                primary_meta=REDEXT_BUOYS[primary_key],
                primary_readings=primary_readings,
                secondary_meta=REDEXT_BUOYS[secondary_key],
                secondary_readings=secondary_readings,
                now_utc=now_utc,
            )

            slots, first_date_key = build_simar_three_hour_slots(
                simar_hourly=simar_hourly,
                horizon_hours=SIMAR_HORIZON_HOURS,
            )

            if realtime_buoy is None and not redmar_readings and not slots:
                logger.warning("Puertos del Estado sin datos válidos para '%s'", spot.id)
                return None

            valid_time_iso = (
                (realtime_buoy or {}).get("updatedAt")
                or (f"{first_date_key}T00:00:00" if first_date_key else now_utc.isoformat())
            )

            raw_observations: list[dict[str, Any]] = []
            if selected_buoy_readings:
                raw_observations.append(
                    {
                        "source": "puertos_boya",
                        "validTime": str((realtime_buoy or {}).get("updatedAt") or valid_time_iso),
                        "payload": {
                            "spotId": spot.id,
                            "stationName": selected_station_name,
                            "primaryBuoy": REDEXT_BUOYS[primary_key]["name"],
                            "secondaryBuoy": REDEXT_BUOYS[secondary_key]["name"],
                            "isStale": bool((realtime_buoy or {}).get("isStale", True)),
                            "readings": selected_buoy_readings,
                        },
                    }
                )
            if redmar_readings:
                raw_observations.append(
                    {
                        "source": "puertos_mareografo",
                        "validTime": str(redmar_readings[0].get("timestamp") or valid_time_iso),
                        "payload": {
                            "spotId": spot.id,
                            "stationId": REDMAR_GAUGES[gauge_key]["id"],
                            "stationName": REDMAR_GAUGES[gauge_key]["name"],
                            "readings": redmar_readings,
                        },
                    }
                )
            if simar_hourly:
                raw_observations.append(
                    {
                        "source": "puertos_simar",
                        "validTime": f"{first_date_key}T00:00:00" if first_date_key else valid_time_iso,
                        "payload": {
                            "spotId": spot.id,
                            "simarPointId": simar_point_id,
                            "hourly": simar_hourly,
                        },
                    }
                )

            return {
                "source": self.display_name,
                "fetchedAt": fetched_at_ms,
                "validTime": str(valid_time_iso),
                "horizonHours": self.max_horizon_hours,
                "slots": slots,
                "realtimeBuoy": realtime_buoy,
                "rawObservations": raw_observations,
            }

        try:
            if self._external_client is not None:
                return await _run(self._external_client)
            timeout = httpx.Timeout(self.timeout_seconds, connect=min(6.0, self.timeout_seconds))
            async with httpx.AsyncClient(
                timeout=timeout,
                headers=DEFAULT_HEADERS,
                follow_redirects=True,
            ) as client:
                return await _run(client)
        except Exception:
            logger.exception("Error inesperado en PuertosEstadoConnector para spot '%s'", spot.id)
            return None
