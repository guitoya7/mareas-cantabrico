"""Motor ensamblador multi-fuente preparado para fusionar conectores por horizonte temporal."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import datetime, timezone
from typing import Any, Optional

from server.connectors.aemet import AemetConnector
from server.connectors.base import BaseConnector, ConnectorPayload
from server.connectors.copernicus_ibi import CopernicusIbiConnector
from server.connectors.dwd_icon_eu import DwdIconEuConnector
from server.connectors.ecmwf_opendata import EcmwfOpenDataConnector
from server.connectors.ihm_tides import (
    IhmTidesConnector,
    apply_barometric_correction,
    evaluate_tide_height_at_hour,
)
from server.connectors.meteofrance import MeteoFranceConnector
from server.connectors.meteogalicia import MeteoGaliciaConnector
from server.connectors.noaa_gfs import NoaaGfsConnector
from server.connectors.puertos_estado import PuertosEstadoConnector
from server.db import (
    get_spot_forecast,
    purge_old_data,
    save_raw_observation,
    save_spot_forecast,
)
from server.models import Spot, SpotForecast
from server.spots import SPOTS

logger = logging.getLogger("mareas.engine")

TOTAL_SLOTS = 128  # 16 días * 8 tramos de 3h (índices 0..127)
SLOT_STEP_HOURS = 3

GLOBAL_CONNECTORS = frozenset({"ecmwf_opendata", "noaa_gfs"})
WIND_CONSENSUS_CONNECTORS = frozenset(
    {"meteogalicia", "aemet", "dwd_icon_eu", "meteofrance", "ecmwf_opendata", "noaa_gfs"}
)
PRESSURE_CONSENSUS_CONNECTORS = frozenset(
    {"meteogalicia", "aemet", "dwd_icon_eu", "meteofrance", "ecmwf_opendata", "noaa_gfs"}
)
_SLOT_META_KEYS = frozenset({"index", "dayIndex", "dateKey", "hour", "hoursFromStart", "isNight"})
_BLENDED_METRIC_KEYS = frozenset(
    {"waveHeight", "wavePeriod", "waveDirection", "windSpeed", "windGust", "windDirection", "pressure"}
)

WEEKDAYS_SHORT = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]
WEEKDAYS_FULL = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]
MONTHS_SHORT = ["Ene", "Feb", "Mar", "Abr", "May", "Jun", "Jul", "Ago", "Sep", "Oct", "Nov", "Dic"]

# Horas aproximadas de orto/ocaso en CET/CEST para 43.5° N (alineado con src/services/forecastApi.ts)
_SUNRISE_BY_MONTH = [8.9, 8.4, 7.6, 7.7, 7.1, 6.8, 7.0, 7.5, 8.1, 8.6, 8.2, 8.8]
_SUNSET_BY_MONTH = [18.3, 19.0, 19.6, 21.2, 21.8, 22.2, 22.1, 21.5, 20.6, 19.7, 18.1, 18.0]


def calculate_wave_power(wave_height_m: float, wave_period_s: float) -> int:
    """Potencia de ola en aguas profundas (kW/m): round(0.49 * H^2 * T)."""
    return max(0, int(round(0.49 * (wave_height_m ** 2) * wave_period_s)))


def circular_mean_degrees(angles: list[float]) -> float:
    """Media circular en grados [0, 360) usando atan2(sum(sin), sum(cos))."""
    valid = [a for a in angles if math.isfinite(a)]
    if not valid:
        return 0.0
    sum_sin = sum(math.sin(math.radians(a)) for a in valid)
    sum_cos = sum(math.cos(math.radians(a)) for a in valid)
    mean_deg = math.degrees(math.atan2(sum_sin, sum_cos))
    return round(((mean_deg % 360.0) + 360.0) % 360.0, 1)


def classify_pressure_trend(current_hpa: float, previous_hpa: float) -> str:
    """Tendencia barométrica en 3h (> +1 hPa up, < -1 hPa down, resto steady)."""
    delta = current_hpa - previous_hpa
    if delta > 1.0:
        return "up"
    if delta < -1.0:
        return "down"
    return "steady"


def is_coastal_night(month_num: int, hour: int) -> bool:
    """Estima noche astronómica para la costa cantábrica (~43.5° N)."""
    idx = max(0, min(11, month_num - 1))
    return hour < _SUNRISE_BY_MONTH[idx] or hour >= _SUNSET_BY_MONTH[idx]


def _opt_float(value: Any, decimals: int) -> Optional[float]:
    if value is None:
        return None
    try:
        fval = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(fval):
        return None
    return round(fval, decimals)


def _opt_deg_int(value: Any) -> Optional[int]:
    if value is None:
        return None
    try:
        fval = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(fval):
        return None
    return int(round(((fval % 360.0) + 360.0) % 360.0)) % 360


def _build_day_summaries(
    slots: list[dict[str, Any]],
    tide_samples: list[dict[str, Any]],
    tide_extremes: Optional[list[dict[str, Any]]] = None,
) -> list[dict[str, Any]]:
    """Agrupa los tramos de 3h en resúmenes diarios compatibles con ForecastDaySummary."""
    by_day: dict[int, list[dict[str, Any]]] = {}
    for slot in slots:
        by_day.setdefault(int(slot["dayIndex"]), []).append(slot)

    days: list[dict[str, Any]] = []
    for day_index in sorted(by_day.keys()):
        day_slots = by_day[day_index]
        date_key = str(day_slots[0]["dateKey"])
        day_dt = datetime.strptime(date_key, "%Y-%m-%d")

        weekday = WEEKDAYS_SHORT[day_dt.weekday()]
        weekday_full = WEEKDAYS_FULL[day_dt.weekday()]
        day_num = day_dt.day
        month_short = MONTHS_SHORT[day_dt.month - 1]

        max_wave = max(float(s["waveHeight"]) for s in day_slots)
        min_wave = min(float(s["waveHeight"]) for s in day_slots)
        max_wind = max(float(s["windSpeed"]) for s in day_slots)
        max_gust = max(float(s["windGust"]) for s in day_slots)
        max_power = max(float(s["wavePower"]) for s in day_slots)
        avg_period = round(
            sum(float(s["wavePeriod"]) for s in day_slots) / len(day_slots),
            1,
        )

        # Calcular coeficiente diario sobre altura astronómica pura (sin marea meteorológica)
        day_tides = [
            float(
                t["astronomicalHeight"]
                if t.get("astronomicalHeight") is not None
                else t["height"]
            )
            for t in tide_samples
            if day_index * 24 <= float(t.get("hoursFromStart", -1)) < (day_index + 1) * 24
        ]
        if tide_extremes:
            day_tides.extend(
                float(
                    t["astronomicalHeight"]
                    if t.get("astronomicalHeight") is not None
                    else t["height"]
                )
                for t in tide_extremes
                if int(t.get("dayIndex", -1)) == day_index
            )
        tide_range = (max(day_tides) - min(day_tides)) if day_tides else 2.8
        tide_coeff = int(round(max(34.0, min(108.0, (tide_range / 4.15) * 100.0))))

        # Alta resolución en corto plazo (<= 72h), media hasta 96h
        reliability = "high" if day_index <= 2 else ("medium" if day_index <= 4 else "low")

        days.append(
            {
                "dayIndex": day_index,
                "dateKey": date_key,
                "shortLabel": f"{weekday} {day_num}",
                "weekday": weekday,
                "dayNum": day_num,
                "fullLabel": f"{weekday_full} {day_num} {month_short}",
                "maxWave": round(max_wave, 2),
                "minWave": round(min_wave, 2),
                "maxWind": round(max_wind, 1),
                "maxGust": round(max_gust, 1),
                "avgPeriod": avg_period,
                "maxPower": round(max_power, 1),
                "tideCoeff": tide_coeff,
                "reliability": reliability,
                "slots": day_slots,
            }
        )

    return days


class ForecastEngine:
    """Orquesta la consulta de conectores y la fusión por horizonte temporal."""

    def __init__(self, connectors: Optional[list[BaseConnector]] = None) -> None:
        if connectors is None:
            connectors = [
                IhmTidesConnector(),
                MeteoGaliciaConnector(),
                AemetConnector(),
                PuertosEstadoConnector(),
                CopernicusIbiConnector(),
                DwdIconEuConnector(),
                MeteoFranceConnector(),
                EcmwfOpenDataConnector(),
                NoaaGfsConnector(),
            ]
        self._connectors: list[BaseConnector] = sorted(
            connectors,
            key=lambda c: c.priority,
        )

    @property
    def connectors(self) -> list[BaseConnector]:
        return list(self._connectors)

    @property
    def active_connector_names(self) -> list[str]:
        return [connector.name for connector in self._connectors]

    def register_connector(self, connector: BaseConnector) -> None:
        """Registra un conector nuevo manteniendo el orden por prioridad."""
        self._connectors.append(connector)
        self._connectors.sort(key=lambda c: c.priority)

    async def _fetch_from_connector(
        self,
        connector: BaseConnector,
        spot: Spot,
    ) -> tuple[BaseConnector, Optional[ConnectorPayload]]:
        try:
            payload = await connector.fetch_for_spot(spot)
            return connector, payload
        except Exception:
            logger.exception(
                "Error consultando conector '%s' para spot '%s'",
                connector.name,
                spot.id,
            )
            return connector, None

    def _merge_payloads_by_horizon(
        self,
        spot: Spot,
        results: list[tuple[BaseConnector, ConnectorPayload]],
        generated_at_ms: int,
    ) -> Optional[SpotForecast]:
        """Fusiona payloads de múltiples conectores priorizando por horizonte temporal.

        Los conectores se evalúan de mayor a menor prioridad (menor `priority` primero).
        Para cada tramo horario `0..127`, cada conector solo aporta datos si el tramo
        entra dentro de su `max_horizon_hours` y rellena los campos aún no cubiertos.
        En el oleaje (`waveHeight`, `wavePeriod`, `waveDirection`), cuando coinciden
        MeteoGalicia, Puertos del Estado (SIMAR/WANA) y/o Copernicus IBI en el mismo tramo,
        se combinan mediante media simple de altura/periodo y media circular de dirección.
        Los campos opcionales de oleaje desglosado y física oceánica (`swell*`,
        `secondarySwell*`, `windWave*`, `waterTemp`, `current*`) se rellenan desde el
        conector de mayor prioridad que los aporte.
        En el viento (`windSpeed`, `windGust`, `windDirection`) y la presión (`pressure`)
        de 0-120h, cuando coinciden MeteoGalicia, AEMET, DWD ICON-EU y/o Météo-France,
        se combinan mediante media aritmética para velocidad/racha/presión y media circular
        para dirección.
        """
        merged_slots_by_index: dict[int, dict[str, Any]] = {}
        regional_fields_by_index: dict[int, set[str]] = {}
        wave_blend_by_index: dict[int, dict[str, list[float]]] = {}
        wind_blend_by_index: dict[int, dict[str, list[float]]] = {}
        pressure_blend_by_index: dict[int, list[float]] = {}
        sources_used: list[str] = []
        tide_samples: list[dict[str, Any]] = []
        tide_extremes: list[dict[str, Any]] = []
        tide_source: Optional[str] = None
        barometric_adjusted: Optional[bool] = None
        days_summary: list[dict[str, Any]] = []
        realtime_buoy: Optional[dict[str, Any]] = None
        coastal_alerts: Optional[list[dict[str, Any]]] = None

        for connector, payload in results:
            raw_slots = payload.get("slots") or {}
            horizon_limit = payload.get("horizonHours", connector.max_horizon_hours)
            is_global = connector.name in GLOBAL_CONNECTORS
            contributed = False

            for slot_index in range(TOTAL_SLOTS):
                hours_from_start = slot_index * SLOT_STEP_HOURS
                if horizon_limit is not None and hours_from_start > horizon_limit:
                    continue

                slot_data = raw_slots.get(slot_index) or raw_slots.get(str(slot_index))
                if not isinstance(slot_data, dict):
                    continue

                existing_target = merged_slots_by_index.get(slot_index)
                target = existing_target if existing_target is not None else {}
                regional_keys = regional_fields_by_index.get(slot_index, set())
                pending_meta: dict[str, Any] = {}
                slot_has_global_metric = False

                blend_bucket = wave_blend_by_index.setdefault(
                    slot_index,
                    {"waveHeight": [], "wavePeriod": [], "waveDirection": []},
                )
                wind_bucket = wind_blend_by_index.setdefault(
                    slot_index,
                    {"windSpeed": [], "windGust": [], "windDirection": []},
                )
                pressure_bucket = pressure_blend_by_index.setdefault(slot_index, [])

                for key, value in slot_data.items():
                    if value is None:
                        continue
                    if is_global and key in _SLOT_META_KEYS:
                        if key not in target:
                            pending_meta[key] = value
                        continue
                    if is_global and key in _BLENDED_METRIC_KEYS and key in regional_keys:
                        continue

                    if key in ("waveHeight", "wavePeriod", "waveDirection"):
                        try:
                            fval = float(value)
                        except (TypeError, ValueError):
                            continue
                        if math.isfinite(fval):
                            blend_bucket[key].append(fval)
                            contributed = True
                            if is_global:
                                slot_has_global_metric = True
                            else:
                                regional_fields_by_index.setdefault(slot_index, set()).add(key)
                            if key not in target:
                                target[key] = fval
                    elif (
                        key in ("windSpeed", "windGust", "windDirection")
                        and connector.name in WIND_CONSENSUS_CONNECTORS
                    ):
                        try:
                            fval = float(value)
                        except (TypeError, ValueError):
                            continue
                        if math.isfinite(fval):
                            wind_bucket[key].append(fval)
                            contributed = True
                            if is_global:
                                slot_has_global_metric = True
                            else:
                                regional_fields_by_index.setdefault(slot_index, set()).add(key)
                            if key not in target:
                                target[key] = fval
                    elif key == "pressure" and connector.name in PRESSURE_CONSENSUS_CONNECTORS:
                        try:
                            fval = float(value)
                        except (TypeError, ValueError):
                            continue
                        if math.isfinite(fval) and 850.0 <= fval <= 1080.0:
                            pressure_bucket.append(fval)
                            contributed = True
                            if is_global:
                                slot_has_global_metric = True
                            else:
                                regional_fields_by_index.setdefault(slot_index, set()).add(key)
                            if key not in target:
                                target[key] = fval
                    elif key not in target:
                        target[key] = value
                        if is_global:
                            slot_has_global_metric = True
                        else:
                            contributed = True
                            if key in _BLENDED_METRIC_KEYS:
                                regional_fields_by_index.setdefault(slot_index, set()).add(key)

                if is_global:
                    if slot_has_global_metric:
                        for mk, mv in pending_meta.items():
                            target.setdefault(mk, mv)
                        merged_slots_by_index[slot_index] = target
                elif target:
                    merged_slots_by_index[slot_index] = target

            if realtime_buoy is None and isinstance(payload.get("realtimeBuoy"), dict):
                realtime_buoy = payload["realtimeBuoy"]
                contributed = True

            if isinstance(payload.get("coastalAlerts"), list):
                if coastal_alerts is None:
                    coastal_alerts = []
                coastal_alerts.extend(payload["coastalAlerts"])
                contributed = True

            if isinstance(payload.get("coastalObs"), dict):
                contributed = True

            if not tide_samples and payload.get("tideSamples"):
                tide_samples = payload["tideSamples"]
                contributed = True
                if tide_source is None and payload.get("tideSource") in ("ihm", "astronomical"):
                    tide_source = str(payload["tideSource"])

            if not tide_extremes and payload.get("tideExtremes"):
                tide_extremes = payload["tideExtremes"]
                contributed = True
                if tide_source is None and payload.get("tideSource") in ("ihm", "astronomical"):
                    tide_source = str(payload["tideSource"])

            if not days_summary and payload.get("days"):
                days_summary = payload["days"]

            source_label = str(
                payload.get("source")
                or getattr(connector, "display_name", None)
                or connector.name
            )
            if contributed and source_label not in sources_used:
                sources_used.append(source_label)

        if (
            not merged_slots_by_index
            and realtime_buoy is None
            and coastal_alerts is None
            and not tide_samples
            and not tide_extremes
        ):
            return None

        # Aplicar combinación de oleaje (media simple altura/periodo, media circular dirección)
        for idx, bucket in wave_blend_by_index.items():
            target = merged_slots_by_index.get(idx)
            if target is None:
                continue
            if len(bucket["waveHeight"]) > 1:
                target["waveHeight"] = round(sum(bucket["waveHeight"]) / len(bucket["waveHeight"]), 2)
            if len(bucket["wavePeriod"]) > 1:
                target["wavePeriod"] = round(sum(bucket["wavePeriod"]) / len(bucket["wavePeriod"]), 1)
            if len(bucket["waveDirection"]) > 1:
                target["waveDirection"] = circular_mean_degrees(bucket["waveDirection"])

        # Aplicar combinación de viento/rachas 0-120h (media aritmética velocidad/racha, media circular dirección)
        for idx, bucket in wind_blend_by_index.items():
            target = merged_slots_by_index.get(idx)
            if target is None:
                continue
            if len(bucket["windSpeed"]) > 1:
                target["windSpeed"] = round(sum(bucket["windSpeed"]) / len(bucket["windSpeed"]), 1)
            if len(bucket["windGust"]) > 1:
                target["windGust"] = round(sum(bucket["windGust"]) / len(bucket["windGust"]), 1)
            if len(bucket["windDirection"]) > 1:
                target["windDirection"] = circular_mean_degrees(bucket["windDirection"])

        # Aplicar combinación de presión 0-120h (media aritmética)
        for idx, vals in pressure_blend_by_index.items():
            target = merged_slots_by_index.get(idx)
            if target is None:
                continue
            if len(vals) > 1:
                target["pressure"] = round(sum(vals) / len(vals), 1)

        # Normalizar y completar campos derivados (wavePower, pressureTrend, isNight, etc.)
        last_wave_height = 0.0
        last_wave_period = 0.0
        last_wave_direction = 0.0
        last_wind_speed = 0.0
        last_wind_gust = 0.0
        last_wind_direction = 0.0
        last_pressure = 1013.0
        prev_pressure: Optional[float] = None

        ordered_slots: list[dict[str, Any]] = []
        slot_has_real_pressure: dict[int, bool] = {}
        fallback_date = datetime.fromtimestamp(generated_at_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")

        for idx in sorted(merged_slots_by_index.keys()):
            raw = merged_slots_by_index[idx]
            day_index = int(raw.get("dayIndex", idx // 8))
            hour = int(raw.get("hour", (idx % 8) * SLOT_STEP_HOURS))
            hours_from_start = float(raw.get("hoursFromStart", idx * SLOT_STEP_HOURS))
            date_key = str(raw.get("dateKey") or fallback_date)
            month_num = int(date_key.split("-")[1]) if "-" in date_key else 1

            wave_height = round(float(raw.get("waveHeight", last_wave_height)), 2)
            last_wave_height = wave_height

            wave_period = round(float(raw.get("wavePeriod", last_wave_period)), 1)
            last_wave_period = wave_period

            wave_direction = round(float(raw.get("waveDirection", last_wave_direction)) % 360.0, 1)
            last_wave_direction = wave_direction

            wind_speed = round(float(raw.get("windSpeed", last_wind_speed)), 1)
            last_wind_speed = wind_speed

            raw_gust = raw.get("windGust")
            wind_gust = round(
                max(wind_speed, float(raw_gust) if raw_gust is not None else max(last_wind_gust, wind_speed * 1.25)),
                1,
            )
            last_wind_gust = wind_gust

            wind_direction = round(float(raw.get("windDirection", last_wind_direction)) % 360.0, 1)
            last_wind_direction = wind_direction

            has_real_pressure = bool(pressure_blend_by_index.get(idx)) or (raw.get("pressure") is not None)
            slot_has_real_pressure[idx] = has_real_pressure
            pressure = round(float(raw.get("pressure", last_pressure)), 1)
            last_pressure = pressure

            pressure_trend = (
                str(raw["pressureTrend"])
                if raw.get("pressureTrend") in ("up", "down", "steady")
                else classify_pressure_trend(pressure, prev_pressure if prev_pressure is not None else pressure)
            )
            prev_pressure = pressure

            wave_power = (
                float(raw["wavePower"])
                if raw.get("wavePower") is not None
                else float(calculate_wave_power(wave_height, wave_period))
            )

            tide_height = round(float(raw.get("tideHeight", 0.0)), 2)
            is_night = bool(raw["isNight"]) if "isNight" in raw else is_coastal_night(month_num, hour)

            ordered_slots.append(
                {
                    "index": idx,
                    "dayIndex": day_index,
                    "dateKey": date_key,
                    "hour": hour,
                    "hoursFromStart": hours_from_start,
                    "isNight": is_night,
                    "waveHeight": wave_height,
                    "waveDirection": wave_direction,
                    "wavePeriod": wave_period,
                    "wavePower": wave_power,
                    "windSpeed": wind_speed,
                    "windGust": wind_gust,
                    "windDirection": wind_direction,
                    "pressure": pressure,
                    "pressureTrend": pressure_trend,
                    "tideHeight": tide_height,
                    "astronomicalTideHeight": _opt_float(raw.get("astronomicalTideHeight"), 2),
                    "swellHeight": _opt_float(raw.get("swellHeight"), 2),
                    "swellPeriod": _opt_float(raw.get("swellPeriod"), 1),
                    "swellDirection": _opt_deg_int(raw.get("swellDirection")),
                    "secondarySwellHeight": _opt_float(raw.get("secondarySwellHeight"), 2),
                    "secondarySwellPeriod": _opt_float(raw.get("secondarySwellPeriod"), 1),
                    "secondarySwellDirection": _opt_deg_int(raw.get("secondarySwellDirection")),
                    "windWaveHeight": _opt_float(raw.get("windWaveHeight"), 2),
                    "windWavePeriod": _opt_float(raw.get("windWavePeriod"), 1),
                    "waterTemp": _opt_float(raw.get("waterTemp"), 2),
                    "currentSpeed": _opt_float(raw.get("currentSpeed"), 2),
                    "currentDirection": _opt_deg_int(raw.get("currentDirection")),
                }
            )

        # Aplicar corrección barométrica (barómetro inverso) tras consolidar la presión del consenso
        if tide_samples and tide_extremes:
            pressure_series = [
                (float(s["hoursFromStart"]), float(s["pressure"]))
                for s in ordered_slots
                if slot_has_real_pressure.get(int(s["index"]), False)
            ]
            tide_samples, tide_extremes, barometric_adjusted = apply_barometric_correction(
                tide_samples,
                tide_extremes,
                pressure_series,
            )
            for slot in ordered_slots:
                tide_h, astro_h = evaluate_tide_height_at_hour(
                    tide_samples,
                    float(slot["hoursFromStart"]),
                )
                slot["tideHeight"] = tide_h
                slot["astronomicalTideHeight"] = astro_h
        else:
            tide_samples = []
            tide_extremes = []
            tide_source = None
            barometric_adjusted = None

        if ordered_slots and (
            not days_summary
            or len(days_summary) < len({int(s["dayIndex"]) for s in ordered_slots})
        ):
            days_summary = _build_day_summaries(ordered_slots, tide_samples, tide_extremes)

        generated_iso = datetime.fromtimestamp(
            generated_at_ms / 1000,
            tz=timezone.utc,
        ).isoformat()

        forecast = SpotForecast.model_validate(
            {
                "spot": spot.model_dump(),
                "generatedAt": generated_iso,
                "fetchedAt": generated_at_ms,
                "source": "live",
                "days": days_summary,
                "slots": ordered_slots,
                "tideSamples": tide_samples,
                "tideExtremes": tide_extremes,
                "tideSource": tide_source,
                "barometricAdjusted": barometric_adjusted,
                "sourcesUsed": sources_used,
                "serverGeneratedAt": generated_at_ms,
                "realtimeBuoy": realtime_buoy,
                "coastalAlerts": coastal_alerts,
            }
        )
        return forecast

    async def refresh_spot(self, spot: Spot) -> Optional[SpotForecast]:
        """Consulta todos los conectores activos para un spot y persiste el resultado."""
        if not self._connectors:
            return None

        now_ms = int(time.time() * 1000)
        valid_time_iso = datetime.fromtimestamp(
            now_ms / 1000,
            tz=timezone.utc,
        ).isoformat()

        fetched = await asyncio.gather(
            *(self._fetch_from_connector(connector, spot) for connector in self._connectors)
        )

        valid_results: list[tuple[BaseConnector, ConnectorPayload]] = []
        for connector, payload in fetched:
            if payload is None:
                continue

            if not payload.get("rawObservationsManaged"):
                sub_observations = payload.get("rawObservations")
                if isinstance(sub_observations, list) and sub_observations:
                    for obs in sub_observations:
                        if not isinstance(obs, dict) or not obs.get("source"):
                            continue
                        save_raw_observation(
                            source=str(obs["source"]),
                            spot_id=spot.id,
                            fetched_at=now_ms,
                            valid_time=str(obs.get("validTime") or payload.get("validTime") or valid_time_iso),
                            payload=obs.get("payload", obs),
                        )
                else:
                    save_raw_observation(
                        source=connector.name,
                        spot_id=spot.id,
                        fetched_at=now_ms,
                        valid_time=str(payload.get("validTime") or valid_time_iso),
                        payload=payload,
                    )

            valid_results.append((connector, payload))

        if not valid_results:
            return None

        forecast = self._merge_payloads_by_horizon(spot, valid_results, now_ms)
        if forecast is None:
            return None

        save_spot_forecast(
            spot_id=spot.id,
            generated_at=now_ms,
            sources=forecast.sourcesUsed or [],
            forecast_data=forecast.model_dump(),
        )
        return forecast

    async def refresh_all_spots(self, purge_days: int = 7) -> dict[str, Any]:
        """Actualiza todos los spots configurados y purga registros antiguos."""
        updated_spots: list[str] = []
        skipped_spots: list[str] = []

        for connector in self._connectors:
            begin_fn = getattr(connector, "begin_cycle", None)
            if callable(begin_fn):
                begin_fn()

        try:
            for spot in SPOTS:
                forecast = await self.refresh_spot(spot)
                if forecast is not None:
                    updated_spots.append(spot.id)
                else:
                    skipped_spots.append(spot.id)
        finally:
            for connector in self._connectors:
                end_fn = getattr(connector, "end_cycle", None)
                if callable(end_fn):
                    end_fn()

        purge_result = purge_old_data(days=purge_days)
        return {
            "status": "ok",
            "activeConnectors": self.active_connector_names,
            "updatedSpots": updated_spots,
            "skippedSpots": skipped_spots,
            "purge": purge_result,
            "timestamp": int(time.time() * 1000),
        }

    def get_cached_forecast(self, spot_id: str) -> Optional[dict[str, Any]]:
        """Lee la previsión cacheada en SQLite para un spot."""
        return get_spot_forecast(spot_id)
