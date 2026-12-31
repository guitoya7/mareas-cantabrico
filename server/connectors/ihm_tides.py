"""Conector oficial de mareas del Instituto Hidrográfico de la Marina (IHM)."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import httpx

from server.connectors.base import BaseConnector, ConnectorPayload
from server.db import get_latest_raw_observation, save_raw_observation
from server.models import Spot

logger = logging.getLogger("mareas.connectors.ihm_tides")

MADRID_TZ = ZoneInfo("Europe/Madrid")
IHM_API_BASE_URL = "https://ideihm.covam.es/api-ihm/getmarea"
IHM_TOTAL_DAYS = 16
IHM_SAMPLE_STEP_HOURS = 0.5
IHM_HORIZON_HOURS = IHM_TOTAL_DAYS * 24  # 384 h
IHM_CACHE_TTL_SECONDS = 24 * 60 * 60  # 24 h
IHM_CACHE_TTL_MS = IHM_CACHE_TTL_SECONDS * 1000
DEFAULT_REQUEST_DELAY_SECONDS = 0.1
DEFAULT_TIMEOUT_SECONDS = 12.0
MAX_CONSECUTIVE_PORT_ERRORS = 3

STANDARD_PRESSURE_HPA = 1013.0
BAROMETRIC_DELTA_MIN_M = -0.35
BAROMETRIC_DELTA_MAX_M = 0.35
HALF_M2_PERIOD_SECONDS = 6.2103 * 3600.0
EVENT_DEDUP_SECONDS = 5 * 60.0

_DEFAULT_HEADERS: dict[str, str] = {
    "Accept": "application/json",
    "User-Agent": "MareasCantabrico/1.0 (+https://github.com/guitoya7/mareas-cantabrico)",
}


def _parse_safe_float(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    text = str(raw).strip().replace(",", ".")
    if not text:
        return None
    try:
        val = float(text)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def parse_ihm_day_payload(
    payload: dict[str, Any],
    fallback_date: date,
) -> list[dict[str, Any]]:
    """Parsea la respuesta diaria JSON del IHM en eventos extremos UTC."""
    if not isinstance(payload, dict):
        return []
    mareas = payload.get("mareas")
    if not isinstance(mareas, dict):
        return []

    raw_fecha = str(mareas.get("fecha") or "").strip()
    event_date = fallback_date
    if raw_fecha:
        try:
            event_date = datetime.strptime(raw_fecha[:10], "%Y-%m-%d").date()
        except ValueError:
            event_date = fallback_date

    datos = mareas.get("datos")
    if not isinstance(datos, dict):
        return []
    raw_items = datos.get("marea")
    if isinstance(raw_items, dict):
        items: list[Any] = [raw_items]
    elif isinstance(raw_items, list):
        items = raw_items
    else:
        return []

    events: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue

        raw_type = str(item.get("tipo") or "").strip().lower()
        if raw_type in ("pleamar", "high"):
            tide_type = "high"
        elif raw_type in ("bajamar", "low"):
            tide_type = "low"
        else:
            continue

        height = _parse_safe_float(item.get("altura"))
        if height is None or not (-2.0 <= height <= 10.0):
            continue

        raw_time = str(item.get("hora") or "").strip()
        match = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$", raw_time)
        if not match:
            continue
        hour = int(match.group(1))
        minute = int(match.group(2))
        second = int(match.group(3) or "0")

        item_date = event_date
        if hour == 24 and minute == 0 and second == 0:
            item_date = event_date + timedelta(days=1)
            hour = 0
        elif not (0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59):
            continue

        dt_utc = datetime(
            item_date.year,
            item_date.month,
            item_date.day,
            hour,
            minute,
            second,
            tzinfo=timezone.utc,
        )
        events.append(
            {
                "dtUtc": dt_utc,
                "height": height,
                "type": tide_type,
            }
        )

    events.sort(key=lambda e: e["dtUtc"])
    return events


def local_wall_hour_to_utc_ts(start_date: date, hours_from_start: float) -> float:
    """Convierte horas locales desde `start_date` 00:00 Europe/Madrid a epoch UTC monotónico.

    Durante el salto de primavera DST (02:00..02:59 inexistente en Europe/Madrid),
    ajusta al instante exacto de transición (03:00 CEST = 01:00 UTC) para evitar
    retrocesos en el tiempo UTC al muestrear la curva de mareas.
    """
    total_seconds = int(round(hours_from_start * 3600.0))
    day_offset, rem_seconds = divmod(total_seconds, 86400)
    target_date = start_date + timedelta(days=day_offset)
    hour, rem = divmod(rem_seconds, 3600)
    minute, second = divmod(rem, 60)

    naive = datetime(target_date.year, target_date.month, target_date.day, hour, minute, second)
    dt_local = naive.replace(tzinfo=MADRID_TZ, fold=0)
    dt_utc = dt_local.astimezone(timezone.utc)
    roundtrip = dt_utc.astimezone(MADRID_TZ)

    if (
        roundtrip.date(),
        roundtrip.hour,
        roundtrip.minute,
        roundtrip.second,
    ) != (naive.date(), naive.hour, naive.minute, naive.second):
        # Hueco inexistente en cambio de hora de primavera: fijar al inicio de la transición
        gap_anchor = naive.replace(minute=0, second=0, microsecond=0, tzinfo=MADRID_TZ, fold=0)
        return gap_anchor.astimezone(timezone.utc).timestamp()

    return dt_utc.timestamp()


def interpolate_tide_cosine(
    sorted_utc_extremes: list[tuple[float, float]],
    target_utc_ts: float,
) -> float:
    """Interpolación cosenoidal entre extremos consecutivos en marcas UTC reales."""
    if not sorted_utc_extremes:
        return 0.0
    if len(sorted_utc_extremes) == 1:
        return sorted_utc_extremes[0][1]

    first_t, first_h = sorted_utc_extremes[0]
    if target_utc_ts <= first_t:
        second_t, second_h = sorted_utc_extremes[1]
        half_period = max(3600.0, second_t - first_t) if second_t > first_t else HALF_M2_PERIOD_SECONDS
        t_prev = first_t - half_period
        h_prev = second_h
        if target_utc_ts <= t_prev:
            return h_prev
        u = (target_utc_ts - t_prev) / (first_t - t_prev)
        return h_prev + (first_h - h_prev) * (1.0 - math.cos(math.pi * u)) / 2.0

    last_t, last_h = sorted_utc_extremes[-1]
    if target_utc_ts >= last_t:
        prev_t, prev_h = sorted_utc_extremes[-2]
        half_period = max(3600.0, last_t - prev_t) if last_t > prev_t else HALF_M2_PERIOD_SECONDS
        t_next = last_t + half_period
        h_next = prev_h
        if target_utc_ts >= t_next:
            return h_next
        u = (target_utc_ts - last_t) / (t_next - last_t)
        return last_h + (h_next - last_h) * (1.0 - math.cos(math.pi * u)) / 2.0

    for idx in range(len(sorted_utc_extremes) - 1):
        t0, h0 = sorted_utc_extremes[idx]
        t1, h1 = sorted_utc_extremes[idx + 1]
        if t0 <= target_utc_ts <= t1:
            span = t1 - t0
            if span <= 0.0:
                return h0
            u = (target_utc_ts - t0) / span
            return h0 + (h1 - h0) * (1.0 - math.cos(math.pi * u)) / 2.0

    return last_h


def build_ihm_tide_series(
    utc_events: list[dict[str, Any]],
    start_date: date,
    *,
    total_days: int = IHM_TOTAL_DAYS,
    offset_minutes: int = 0,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Convierte extremos UTC del IHM a `tideSamples` (cada 30 min) y `tideExtremes` en Europe/Madrid."""
    shifted: list[tuple[datetime, float, str]] = []
    offset_delta = timedelta(minutes=offset_minutes)

    for ev in utc_events:
        dt_utc = ev.get("dtUtc")
        height = _parse_safe_float(ev.get("height"))
        tide_type = str(ev.get("type") or "")
        if not isinstance(dt_utc, datetime) or height is None or tide_type not in ("high", "low"):
            continue
        if dt_utc.tzinfo is None:
            dt_utc = dt_utc.replace(tzinfo=timezone.utc)
        else:
            dt_utc = dt_utc.astimezone(timezone.utc)
        shifted.append((dt_utc + offset_delta, height, tide_type))

    shifted.sort(key=lambda item: item[0])

    # Deduplicar extremos repetidos separados por menos de 5 minutos
    deduped: list[tuple[datetime, float, str]] = []
    for dt_utc, height, tide_type in shifted:
        if deduped and abs((dt_utc - deduped[-1][0]).total_seconds()) < EVENT_DEDUP_SECONDS:
            continue
        deduped.append((dt_utc, height, tide_type))

    if len(deduped) < 2:
        return [], []

    utc_points: list[tuple[float, float]] = [(dt.timestamp(), h) for dt, h, _ in deduped]

    tide_extremes: list[dict[str, Any]] = []
    for dt_utc, height, tide_type in deduped:
        dt_local = dt_utc.astimezone(MADRID_TZ)
        day_index = (dt_local.date() - start_date).days
        if not (0 <= day_index < total_days):
            continue
        local_hour = dt_local.hour + dt_local.minute / 60.0 + dt_local.second / 3600.0
        hours_from_start = round(day_index * 24.0 + local_hour, 2)
        astro_h = round(height, 2)
        tide_extremes.append(
            {
                "type": tide_type,
                "hoursFromStart": hours_from_start,
                "timeLabel": dt_local.strftime("%H:%M"),
                "height": astro_h,
                "astronomicalHeight": astro_h,
                "dayIndex": day_index,
            }
        )

    tide_samples: list[dict[str, Any]] = []
    for step_idx in range(-3, total_days * 48 - 2):
        h_offset = step_idx * IHM_SAMPLE_STEP_HOURS
        sample_utc_ts = local_wall_hour_to_utc_ts(start_date, h_offset)
        astro_h = round(interpolate_tide_cosine(utc_points, sample_utc_ts), 2)
        tide_samples.append(
            {
                "hoursFromStart": h_offset,
                "height": astro_h,
                "astronomicalHeight": astro_h,
            }
        )

    return tide_samples, tide_extremes


def calculate_barometric_delta_m(pressure_hpa: float) -> float:
    """Efecto barómetro inverso (m): clamp((1013.0 - P_hPa) * 0.01, -0.35, 0.35)."""
    delta = (STANDARD_PRESSURE_HPA - pressure_hpa) * 0.01
    return max(BAROMETRIC_DELTA_MIN_M, min(BAROMETRIC_DELTA_MAX_M, delta))


def interpolate_pressure_at_hour(
    pressure_series: list[tuple[float, float]],
    hours_from_start: float,
    *,
    max_extrapolation_hours: float = 3.0,
) -> Optional[float]:
    """Interpola linealmente la presión (hPa) acotando la extrapolación en los bordes."""
    if not pressure_series:
        return None

    first_h, first_p = pressure_series[0]
    if hours_from_start <= first_h:
        return first_p if (first_h - hours_from_start) <= max_extrapolation_hours else None

    last_h, last_p = pressure_series[-1]
    if hours_from_start >= last_h:
        return last_p if (hours_from_start - last_h) <= max_extrapolation_hours else None

    for idx in range(len(pressure_series) - 1):
        h0, p0 = pressure_series[idx]
        h1, p1 = pressure_series[idx + 1]
        if h0 <= hours_from_start <= h1:
            span = h1 - h0
            if span <= 0.0:
                return p0
            frac = (hours_from_start - h0) / span
            return p0 + (p1 - p0) * frac

    return None


def apply_barometric_correction(
    tide_samples: list[dict[str, Any]],
    tide_extremes: list[dict[str, Any]],
    pressure_series: list[tuple[float, float]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """Aplica marea meteorológica (barómetro inverso) conservando `astronomicalHeight`."""
    sorted_pressure = sorted(
        (float(h), float(p))
        for h, p in pressure_series
        if math.isfinite(float(h)) and math.isfinite(float(p)) and 850.0 <= float(p) <= 1080.0
    )

    any_adjusted = False

    def _adjust_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        nonlocal any_adjusted
        out: list[dict[str, Any]] = []
        for item in items:
            updated = dict(item)
            raw_astro = updated.get("astronomicalHeight")
            astro_h = round(float(raw_astro if raw_astro is not None else updated["height"]), 2)
            h_offset = float(updated["hoursFromStart"])
            pressure = interpolate_pressure_at_hour(sorted_pressure, h_offset)
            if pressure is not None:
                delta_m = calculate_barometric_delta_m(pressure)
                updated["height"] = round(astro_h + delta_m, 2)
                updated["astronomicalHeight"] = astro_h
                updated["barometricAdjusted"] = True
                any_adjusted = True
            else:
                updated["height"] = astro_h
                updated["astronomicalHeight"] = astro_h
                updated["barometricAdjusted"] = False
            out.append(updated)
        return out

    adj_samples = _adjust_items(tide_samples)
    adj_extremes = _adjust_items(tide_extremes)
    return adj_samples, adj_extremes, any_adjusted


def evaluate_tide_height_at_hour(
    tide_samples: list[dict[str, Any]],
    hours_from_start: float,
) -> tuple[float, float]:
    """Obtiene `(height, astronomicalHeight)` en `hours_from_start` desde muestras cada 30 min."""
    if not tide_samples:
        return 0.0, 0.0

    def _pair(sample: dict[str, Any]) -> tuple[float, float]:
        h = float(sample["height"])
        raw_astro = sample.get("astronomicalHeight")
        astro = float(raw_astro if raw_astro is not None else h)
        return round(h, 2), round(astro, 2)

    first = tide_samples[0]
    if hours_from_start <= float(first["hoursFromStart"]):
        return _pair(first)

    last = tide_samples[-1]
    if hours_from_start >= float(last["hoursFromStart"]):
        return _pair(last)

    for idx in range(len(tide_samples) - 1):
        s0 = tide_samples[idx]
        s1 = tide_samples[idx + 1]
        h0_t = float(s0["hoursFromStart"])
        h1_t = float(s1["hoursFromStart"])
        if abs(hours_from_start - h0_t) < 1e-6:
            return _pair(s0)
        if abs(hours_from_start - h1_t) < 1e-6:
            return _pair(s1)
        if h0_t <= hours_from_start <= h1_t:
            span = h1_t - h0_t
            if span <= 0.0:
                return _pair(s0)
            frac = (hours_from_start - h0_t) / span
            y0, a0 = _pair(s0)
            y1, a1 = _pair(s1)
            return round(y0 + (y1 - y0) * frac, 2), round(a0 + (a1 - a0) * frac, 2)

    return _pair(last)


class IhmTidesConnector(BaseConnector):
    """Conector de mareas oficiales del IHM con caché diaria de 24 h por puerto."""

    name: str = "ihm_tides"
    display_name: str = "IHM"
    priority: int = 5
    max_horizon_hours: Optional[int] = IHM_HORIZON_HOURS

    def __init__(
        self,
        *,
        api_base_url: str = IHM_API_BASE_URL,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        request_delay_seconds: Optional[float] = None,
        cache_ttl_seconds: int = IHM_CACHE_TTL_SECONDS,
        total_days: int = IHM_TOTAL_DAYS,
        client: Optional[httpx.AsyncClient] = None,
        db_path: Optional[Path] = None,
        reference_now_madrid: Optional[datetime] = None,
    ) -> None:
        self.api_base_url = api_base_url
        self.timeout_seconds = timeout_seconds
        if request_delay_seconds is None:
            env_delay = os.getenv("IHM_REQUEST_DELAY_SECONDS")
            try:
                self.request_delay_seconds = (
                    max(0.0, float(env_delay)) if env_delay is not None else DEFAULT_REQUEST_DELAY_SECONDS
                )
            except ValueError:
                self.request_delay_seconds = DEFAULT_REQUEST_DELAY_SECONDS
        else:
            self.request_delay_seconds = max(0.0, request_delay_seconds)
        self.cache_ttl_seconds = cache_ttl_seconds
        self.total_days = total_days
        self._external_client = client
        self._db_path = db_path
        self._reference_now_madrid = reference_now_madrid

        self._port_locks: dict[str, asyncio.Lock] = {}
        self._cycle_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._cycle_failed_ports: set[str] = set()
        self._in_cycle: bool = False

    def begin_cycle(self) -> None:
        self._cycle_cache.clear()
        self._cycle_failed_ports.clear()
        self._in_cycle = True

    def end_cycle(self) -> None:
        self._cycle_cache.clear()
        self._cycle_failed_ports.clear()
        self._in_cycle = False

    def _get_port_lock(self, port_id: str) -> asyncio.Lock:
        lock = self._port_locks.get(port_id)
        if lock is None:
            lock = asyncio.Lock()
            self._port_locks[port_id] = lock
        return lock

    def _resolve_start_date(self) -> date:
        ref = self._reference_now_madrid or datetime.now(MADRID_TZ)
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=MADRID_TZ)
        else:
            ref = ref.astimezone(MADRID_TZ)
        return ref.date()

    async def _fetch_port_events_for_window(
        self,
        client: httpx.AsyncClient,
        port_id: str,
        start_date: date,
    ) -> tuple[list[dict[str, Any]], int]:
        """Obtiene eventos UTC para `[start_date - 1, start_date + total_days]` agrupados por puerto."""
        lock = self._get_port_lock(port_id)
        ttl_ms = self.cache_ttl_seconds * 1000
        spot_cache_key = f"ihm_port:{port_id}"
        target_dates = [start_date + timedelta(days=d) for d in range(-1, self.total_days + 1)]
        core_date_set = {start_date + timedelta(days=d) for d in range(self.total_days)}

        async with lock:
            if self._in_cycle and port_id in self._cycle_failed_ports:
                return [], 0

            all_events: list[dict[str, Any]] = []
            core_days_ok = 0
            consecutive_errors = 0
            made_live_request = False

            for target_date in target_dates:
                date_iso = target_date.strftime("%Y-%m-%d")
                date_param = target_date.strftime("%Y%m%d")
                mem_key = (port_id, date_iso)
                raw_payload: Optional[dict[str, Any]] = None

                # 1. Caché en memoria dentro del ciclo actual
                if mem_key in self._cycle_cache:
                    raw_payload = self._cycle_cache[mem_key]
                else:
                    # 2. Caché persistente SQLite (TTL 24 h)
                    cached = get_latest_raw_observation(
                        source=self.name,
                        spot_id=spot_cache_key,
                        valid_time=date_iso,
                        max_age_ms=ttl_ms,
                        db_path=self._db_path,
                    )
                    if cached and isinstance(cached.get("payload"), dict):
                        raw_payload = cached["payload"]
                        if self._in_cycle:
                            self._cycle_cache[mem_key] = raw_payload

                # 3. Petición HTTP en vivo al IHM si no está en caché
                if raw_payload is None:
                    if consecutive_errors >= MAX_CONSECUTIVE_PORT_ERRORS:
                        if self._in_cycle:
                            self._cycle_failed_ports.add(port_id)
                        logger.warning(
                            "IHM puerto %s abortado tras %d errores consecutivos.",
                            port_id,
                            consecutive_errors,
                        )
                        break

                    if made_live_request and self.request_delay_seconds > 0:
                        await asyncio.sleep(self.request_delay_seconds)
                    made_live_request = True

                    try:
                        resp = await client.get(
                            self.api_base_url,
                            params={
                                "request": "gettide",
                                "id": port_id,
                                "format": "json",
                                "date": date_param,
                            },
                        )
                        if resp.status_code != 200:
                            consecutive_errors += 1
                            logger.warning(
                                "IHM devolvió HTTP %d para puerto %s (%s)",
                                resp.status_code,
                                port_id,
                                date_iso,
                            )
                            continue
                        parsed_json = resp.json()
                        day_events = parse_ihm_day_payload(parsed_json, target_date)
                        if not day_events:
                            consecutive_errors += 1
                            logger.warning(
                                "IHM sin datos válidos para puerto %s (%s)",
                                port_id,
                                date_iso,
                            )
                            continue
                        raw_payload = parsed_json
                        consecutive_errors = 0
                        now_ms = int(time.time() * 1000)
                        if self._in_cycle:
                            self._cycle_cache[mem_key] = raw_payload
                        try:
                            save_raw_observation(
                                source=self.name,
                                spot_id=spot_cache_key,
                                fetched_at=now_ms,
                                valid_time=date_iso,
                                payload=raw_payload,
                                db_path=self._db_path,
                            )
                        except sqlite3.Error as exc:
                            logger.debug("No se pudo cachear respuesta IHM en SQLite: %s", exc)
                    except (httpx.HTTPError, ValueError) as exc:
                        consecutive_errors += 1
                        logger.warning(
                            "Error consultando IHM puerto %s (%s): %s",
                            port_id,
                            date_iso,
                            exc,
                        )
                        continue
                else:
                    consecutive_errors = 0

                day_events = parse_ihm_day_payload(raw_payload, target_date)
                if day_events:
                    all_events.extend(day_events)
                    if target_date in core_date_set:
                        core_days_ok += 1

            return all_events, core_days_ok

    async def fetch_for_spot(self, spot: Spot) -> Optional[ConnectorPayload]:
        """Obtiene mareas astronómicas oficiales del IHM para el puerto asignado al spot."""
        port_id = (spot.ihm_port_id or "").strip()
        if not port_id:
            logger.warning("Spot '%s' sin ihm_port_id configurado; se omite IHM.", spot.id)
            return None

        start_date = self._resolve_start_date()
        now_ms = int(time.time() * 1000)
        min_core_days = max(1, self.total_days // 2)

        async def _run(client: httpx.AsyncClient) -> Optional[ConnectorPayload]:
            events, core_days_ok = await self._fetch_port_events_for_window(
                client,
                port_id,
                start_date,
            )
            if core_days_ok < min_core_days or len(events) < 2:
                logger.warning(
                    "IHM insuficiente para spot '%s' (puerto %s): días=%d/%d, eventos=%d",
                    spot.id,
                    port_id,
                    core_days_ok,
                    self.total_days,
                    len(events),
                )
                return None

            tide_samples, tide_extremes = build_ihm_tide_series(
                events,
                start_date,
                total_days=self.total_days,
                offset_minutes=spot.ihm_offset_min,
            )
            if not tide_samples or not tide_extremes:
                logger.warning("No se pudo construir serie IHM para spot '%s'", spot.id)
                return None

            return {
                "source": self.display_name,
                "fetchedAt": now_ms,
                "validTime": f"{start_date.strftime('%Y-%m-%d')}T00:00:00",
                "horizonHours": self.max_horizon_hours,
                "slots": {},
                "tideSamples": tide_samples,
                "tideExtremes": tide_extremes,
                "tideSource": "ihm",
                "tidePortId": port_id,
                "tidePortName": spot.ihm_port_name,
                "rawObservationsManaged": True,
            }

        try:
            if self._external_client is not None:
                return await _run(self._external_client)
            timeout = httpx.Timeout(self.timeout_seconds, connect=min(6.0, self.timeout_seconds))
            async with httpx.AsyncClient(
                timeout=timeout,
                headers=_DEFAULT_HEADERS,
                follow_redirects=True,
            ) as client:
                return await _run(client)
        except Exception:
            logger.exception("Error inesperado en IhmTidesConnector para spot '%s'", spot.id)
            return None
