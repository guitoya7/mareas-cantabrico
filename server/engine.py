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
from server.verification import get_dynamic_weight_multipliers, run_verification_cycle

logger = logging.getLogger("mareas.engine")

TOTAL_SLOTS = 128  # 16 días * 8 tramos de 3h (índices 0..127)
SLOT_STEP_HOURS = 3

HORIZON_SHORT_MAX_HOURS = 48.0
HORIZON_MEDIUM_MAX_HOURS = 120.0
DEFAULT_CONNECTOR_WEIGHT = 0.5

NOWCAST_WINDOW_HOURS = 12.0
NOWCAST_MAX_WAVE_BIAS_M = 0.8
NOWCAST_MAX_PERIOD_BIAS_S = 3.0
NOWCAST_MIN_WAVE_HEIGHT_M = 0.1
NOWCAST_MIN_WAVE_PERIOD_S = 3.0

WIND_SPREAD_MIN_TOLERANCE_KMH = 10.0
WIND_SPREAD_RELATIVE_TOLERANCE = 0.30
WAVE_SPREAD_MIN_TOLERANCE_M = 0.5
WAVE_SPREAD_RELATIVE_TOLERANCE = 0.25
SPREAD_FREE_RATIO = 0.30
WIND_SPREAD_PENALTY_SCALE = 30.0
WAVE_SPREAD_PENALTY_SCALE = 20.0
SPREAD_MAX_PENALTY = 55.0

GLOBAL_CONNECTORS = frozenset({"ecmwf_opendata", "noaa_gfs"})
WIND_CONSENSUS_CONNECTORS = frozenset(
    {"meteogalicia", "aemet", "dwd_icon_eu", "meteofrance", "ecmwf_opendata", "noaa_gfs"}
)
PRESSURE_CONSENSUS_CONNECTORS = frozenset(
    {"meteogalicia", "aemet", "dwd_icon_eu", "meteofrance", "ecmwf_opendata", "noaa_gfs"}
)
# Puertos SIMAR solo aporta viento como fallback (su racha es sintética 1.25x)
WIND_FALLBACK_ONLY_CONNECTORS = frozenset({"puertos_estado"})
PRESSURE_FALLBACK_ONLY_CONNECTORS = frozenset({"puertos_estado"})

ENSEMBLE_WEIGHTS_BY_HORIZON: dict[str, dict[str, float]] = {
    "short": {  # 0–48 h (corto plazo)
        "meteogalicia": 1.0,
        "aemet": 1.0,
        "copernicus_ibi": 1.0,
        "meteofrance": 1.0,
        "puertos_estado": 1.0,
        "dwd_icon_eu": 0.6,
        "ecmwf_opendata": 0.2,
        "noaa_gfs": 0.15,
    },
    "medium": {  # 48–120 h (medio plazo)
        "dwd_icon_eu": 1.0,
        "ecmwf_opendata": 1.0,
        "copernicus_ibi": 1.0,
        "meteofrance": 1.0,
        "meteogalicia": 0.75,
        "puertos_estado": 0.7,
        "aemet": 0.6,
        "noaa_gfs": 0.35,
    },
    "long": {  # 120–384 h (días 6–16)
        "ecmwf_opendata": 0.75,
        "noaa_gfs": 0.25,
        "dwd_icon_eu": 0.4,
        "meteofrance": 0.4,
        "copernicus_ibi": 0.4,
        "meteogalicia": 0.3,
        "puertos_estado": 0.3,
        "aemet": 0.3,
    },
}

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


def get_horizon_band(hours_from_start: float) -> str:
    """Clasifica el horizonte temporal en corto (0-48h), medio (48-120h) o largo (>120h)."""
    if hours_from_start <= HORIZON_SHORT_MAX_HOURS:
        return "short"
    if hours_from_start <= HORIZON_MEDIUM_MAX_HOURS:
        return "medium"
    return "long"


def get_connector_weight(connector_name: str, hours_from_start: float) -> float:
    """Devuelve el peso relativo base de un conector según el horizonte temporal."""
    band = get_horizon_band(hours_from_start)
    return float(ENSEMBLE_WEIGHTS_BY_HORIZON[band].get(connector_name, DEFAULT_CONNECTOR_WEIGHT))


_CONNECTOR_METRIC_TO_MODEL_SOURCES: dict[tuple[str, str], tuple[str, ...]] = {
    ("copernicus_ibi", "wave_height"): ("copernicus_ibi_wav",),
    ("copernicus_ibi", "wave_period"): ("copernicus_ibi_wav",),
    ("puertos_estado", "wave_height"): ("puertos_simar",),
    ("puertos_estado", "wave_period"): ("puertos_simar",),
    ("puertos_estado", "wind_speed"): ("puertos_simar",),
    ("ecmwf_opendata", "wave_height"): ("ecmwf_wam",),
    ("ecmwf_opendata", "wave_period"): ("ecmwf_wam",),
    ("ecmwf_opendata", "wind_speed"): ("ecmwf_ifs",),
    ("noaa_gfs", "wave_height"): ("noaa_gfs_wave",),
    ("noaa_gfs", "wave_period"): ("noaa_gfs_wave",),
    ("noaa_gfs", "wind_speed"): ("noaa_gfs",),
    ("meteogalicia", "wave_height"): ("meteogalicia_ww3", "meteogalicia_wrf"),
    ("meteogalicia", "wave_period"): ("meteogalicia_ww3", "meteogalicia_wrf"),
    ("meteogalicia", "wind_speed"): ("meteogalicia_wrf",),
    ("dwd_icon_eu", "wind_speed"): ("dwd_icon_eu",),
    ("meteofrance", "wind_speed"): ("meteofrance",),
    ("aemet", "wind_speed"): ("aemet_horaria",),
}


def get_dynamic_connector_multiplier(
    connector_name: str,
    metric: str,
    dynamic_multipliers: Optional[dict[str, dict[str, float]]] = None,
) -> float:
    """Resuelve el multiplicador dinámico de un conector para una métrica dada (default 1.0)."""
    if not dynamic_multipliers:
        return 1.0
    candidates = _CONNECTOR_METRIC_TO_MODEL_SOURCES.get(
        (connector_name, metric),
        (connector_name,),
    )
    for model_source in candidates:
        metric_map = dynamic_multipliers.get(model_source)
        if isinstance(metric_map, dict) and metric in metric_map:
            mult = metric_map[metric]
            if isinstance(mult, (int, float)) and math.isfinite(mult) and mult > 0.0:
                return float(mult)
    direct_map = dynamic_multipliers.get(connector_name)
    if isinstance(direct_map, dict) and metric in direct_map:
        mult = direct_map[metric]
        if isinstance(mult, (int, float)) and math.isfinite(mult) and mult > 0.0:
            return float(mult)
    return 1.0


def weighted_average(values: list[float], weights: list[float]) -> Optional[float]:
    """Calcula una media ponderada con normalización dinámica y guarda contra división por cero."""
    if len(values) != len(weights):
        raise ValueError("values and weights must have the same length")
    valid: list[tuple[float, float]] = [
        (v, w)
        for v, w in zip(values, weights)
        if math.isfinite(v) and math.isfinite(w) and w > 0.0
    ]
    if not valid:
        finite_vals = [v for v in values if math.isfinite(v)]
        if not finite_vals:
            return None
        return sum(finite_vals) / len(finite_vals)
    if len(valid) == 1:
        return valid[0][0]
    total_weight = sum(w for _, w in valid)
    if total_weight <= 0.0:
        return sum(v for v, _ in valid) / len(valid)
    return sum(v * w for v, w in valid) / total_weight


def weighted_spread(values: list[float], weights: list[float]) -> float:
    """Calcula la dispersión ponderada (2 * MAD ponderada) usando los pesos del ensemble.

    Con dos modelos de igual peso coincide con ``|a - b|``, mientras que en 0–48 h los
    modelos costeros/europeos de mayor peso dominan la dispersión frente a globales.
    """
    if len(values) != len(weights):
        raise ValueError("values and weights must have the same length")
    valid: list[tuple[float, float]] = [
        (v, w)
        for v, w in zip(values, weights)
        if math.isfinite(v) and math.isfinite(w) and w > 0.0
    ]
    if len(valid) < 2:
        finite_vals = [v for v in values if math.isfinite(v)]
        if len(finite_vals) < 2:
            return 0.0
        valid = [(v, 1.0) for v in finite_vals]

    total_weight = sum(w for _, w in valid)
    if total_weight <= 0.0:
        mean_val = sum(v for v, _ in valid) / len(valid)
        return 2.0 * (sum(abs(v - mean_val) for v, _ in valid) / len(valid))

    mean_val = sum(v * w for v, w in valid) / total_weight
    mad = sum(w * abs(v - mean_val) for v, w in valid) / total_weight
    return 2.0 * mad


def calculate_wave_power(wave_height_m: float, wave_period_s: float) -> int:
    """Potencia de ola en aguas profundas (kW/m): round(0.49 * H^2 * T)."""
    return max(0, int(round(0.49 * (wave_height_m ** 2) * wave_period_s)))


def circular_mean_degrees(
    angles: list[float],
    weights: Optional[list[float]] = None,
) -> float:
    """Media circular ponderada en grados [0, 360) usando atan2(sum(w*sin), sum(w*cos))."""
    if weights is None:
        valid = [(a, 1.0) for a in angles if math.isfinite(a)]
    else:
        if len(weights) != len(angles):
            raise ValueError("angles and weights must have the same length")
        valid = [
            (a, w)
            for a, w in zip(angles, weights)
            if math.isfinite(a) and math.isfinite(w) and w > 0.0
        ]
        if not valid:
            valid = [(a, 1.0) for a in angles if math.isfinite(a)]
    if not valid:
        return 0.0

    sum_sin = sum(w * math.sin(math.radians(a)) for a, w in valid)
    sum_cos = sum(w * math.cos(math.radians(a)) for a, w in valid)
    if abs(sum_sin) < 1e-12 and abs(sum_cos) < 1e-12:
        dominant_angle = max(valid, key=lambda pair: pair[1])[0]
        rounded = round(((dominant_angle % 360.0) + 360.0) % 360.0, 1)
        return 0.0 if rounded >= 360.0 else rounded

    mean_deg = math.degrees(math.atan2(sum_sin, sum_cos))
    rounded = round(((mean_deg % 360.0) + 360.0) % 360.0, 1)
    return 0.0 if rounded >= 360.0 else rounded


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


_WEATHER_SEVERITY: dict[str, int] = {
    "clear": 0,
    "partly-cloudy": 1,
    "cloudy": 2,
    "rain": 3,
    "heavy-rain": 4,
    "storm": 5,
}


def kelvin_to_celsius(value: Any) -> Optional[float]:
    """Convierte temperatura a °C (si el valor es > 150 se interpreta en Kelvin: K - 273.15)."""
    if value is None:
        return None
    try:
        fval = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(fval):
        return None
    temp_c = fval - 273.15 if fval > 150.0 else fval
    if not (-50.0 <= temp_c <= 60.0):
        return None
    return round(temp_c, 1)


def derive_weather_code(
    precipitation_mm: Optional[float],
    cloud_cover: Optional[float | int],
    wind_gust: Optional[float] = None,
) -> Optional[str]:
    """Deriva el estado del cielo por tramo de 3h a partir de lluvia, nubosidad y rachas.

    Devuelve ``None`` si no hay datos ni de precipitación ni de nubosidad.
    """
    precip: Optional[float] = None
    if precipitation_mm is not None:
        try:
            p_f = float(precipitation_mm)
            if math.isfinite(p_f):
                precip = max(0.0, p_f)
        except (TypeError, ValueError):
            precip = None

    clouds: Optional[float] = None
    if cloud_cover is not None:
        try:
            c_f = float(cloud_cover)
            if math.isfinite(c_f):
                clouds = max(0.0, min(100.0, c_f))
        except (TypeError, ValueError):
            clouds = None

    if precip is None and clouds is None:
        return None

    gust = 0.0
    if wind_gust is not None:
        try:
            g_f = float(wind_gust)
            if math.isfinite(g_f):
                gust = g_f
        except (TypeError, ValueError):
            gust = 0.0

    eff_precip = precip if precip is not None else 0.0
    if eff_precip >= 6.0 or (eff_precip >= 2.0 and gust >= 65.0):
        return "storm"
    if eff_precip >= 3.0:
        return "heavy-rain"
    if eff_precip >= 0.3:
        return "rain"
    if clouds is not None:
        if clouds >= 75.0:
            return "cloudy"
        if clouds >= 30.0:
            return "partly-cloudy"
    return "clear"


def derive_daily_weather_code(day_slots: list[dict[str, Any]]) -> Optional[str]:
    """Determina el estado del cielo dominante del día.

    Prioriza lluvia/tormenta si existe precipitación relevante en horario diurno
    (o en el conjunto del día si solo hay tramos nocturnos). En ausencia de lluvia
    diurna selecciona el estado más frecuente desempatando por mayor nubosidad.
    """
    coded_slots = [s for s in day_slots if s.get("weatherCode") in _WEATHER_SEVERITY]
    if not coded_slots:
        return None

    daytime_slots = [s for s in coded_slots if not bool(s.get("isNight", False))]
    ref_slots = daytime_slots if daytime_slots else coded_slots

    ref_codes = [str(s["weatherCode"]) for s in ref_slots]
    for precip_code in ("storm", "heavy-rain", "rain"):
        if precip_code in ref_codes:
            return precip_code

    counts: dict[str, int] = {}
    for code in ref_codes:
        counts[code] = counts.get(code, 0) + 1
    return max(counts.keys(), key=lambda c: (counts[c], _WEATHER_SEVERITY.get(c, 0)))


def apply_buoy_nowcasting(
    slots: list[dict[str, Any]],
    realtime_buoy: Optional[dict[str, Any]],
    spot: Spot,
) -> bool:
    """Calibra el tramo 0-12h con el sesgo real de boya fresca y decaimiento lineal."""
    if not slots or not isinstance(realtime_buoy, dict):
        return False
    if bool(realtime_buoy.get("isStale", False)):
        return False

    ref_slot = next((s for s in slots if float(s["hoursFromStart"]) == 0.0), None)
    if ref_slot is None:
        candidates = [
            s for s in slots if 0.0 <= float(s["hoursFromStart"]) < NOWCAST_WINDOW_HOURS
        ]
        if not candidates:
            return False
        ref_slot = min(candidates, key=lambda s: float(s["hoursFromStart"]))

    buoy_wave = _opt_float(realtime_buoy.get("waveHeight"), 4)
    buoy_period = _opt_float(realtime_buoy.get("wavePeriod"), 4)
    model_wave_now = float(ref_slot.get("waveHeight", 0.0))
    model_period_now = float(ref_slot.get("wavePeriod", 0.0))

    has_wave_buoy = buoy_wave is not None and buoy_wave > 0.0 and model_wave_now > 0.0
    if has_wave_buoy:
        raw_wave_bias = max(
            -NOWCAST_MAX_WAVE_BIAS_M,
            min(NOWCAST_MAX_WAVE_BIAS_M, buoy_wave - model_wave_now),
        )
        wave_bias = raw_wave_bias * float(spot.swellExposure)
    else:
        wave_bias = 0.0

    has_period_buoy = buoy_period is not None and buoy_period > 0.0 and model_period_now > 0.0
    if has_period_buoy:
        period_bias = max(
            -NOWCAST_MAX_PERIOD_BIAS_S,
            min(NOWCAST_MAX_PERIOD_BIAS_S, buoy_period - model_period_now),
        )
    else:
        period_bias = 0.0

    if not has_wave_buoy and not has_period_buoy:
        return False

    for slot in slots:
        h = float(slot["hoursFromStart"])
        if 0.0 <= h < NOWCAST_WINDOW_HOURS:
            decay = max(0.0, 1.0 - (h / NOWCAST_WINDOW_HOURS))
            if has_wave_buoy:
                slot["waveHeight"] = round(
                    max(NOWCAST_MIN_WAVE_HEIGHT_M, float(slot["waveHeight"]) + wave_bias * decay),
                    2,
                )
            if has_period_buoy:
                slot["wavePeriod"] = round(
                    max(NOWCAST_MIN_WAVE_PERIOD_S, float(slot["wavePeriod"]) + period_bias * decay),
                    1,
                )
            slot["wavePower"] = float(
                calculate_wave_power(float(slot["waveHeight"]), float(slot["wavePeriod"]))
            )

    return True


def compute_day_reliability(
    day_index: int,
    wind_spread_kmh: float,
    wave_spread_m: float,
    models_count: int,
    wind_models_count: Optional[int] = None,
    wave_models_count: Optional[int] = None,
    mean_wind_kmh: Optional[float] = None,
    mean_wave_m: Optional[float] = None,
) -> tuple[int, str]:
    """Calcula confidenceScore (0-100) y reliability combinando horizonte, modelos y dispersión.

    La dispersión se normaliza frente a una tolerancia híbrida (mínimo base en calma +
    porcentaje del valor medio en temporal) para evitar desplomes artificiales durante
    temporales fuertes con modelos costeros alineados.
    """
    if day_index <= 1:
        base_score = 95.0
    elif day_index == 2:
        base_score = 90.0
    elif day_index <= 4:
        base_score = 84.0
    elif day_index <= 6:
        base_score = 76.0
    elif day_index <= 9:
        base_score = 68.0
    else:
        base_score = max(30.0, 50.0 - (day_index - 10) * 3.0)

    if models_count <= 0:
        return (10, "low")

    eff_mean_wind = max(0.0, float(mean_wind_kmh)) if mean_wind_kmh is not None and math.isfinite(mean_wind_kmh) else 0.0
    eff_mean_wave = max(0.0, float(mean_wave_m)) if mean_wave_m is not None and math.isfinite(mean_wave_m) else 0.0
    wind_tol = max(WIND_SPREAD_MIN_TOLERANCE_KMH, WIND_SPREAD_RELATIVE_TOLERANCE * eff_mean_wind)
    wave_tol = max(WAVE_SPREAD_MIN_TOLERANCE_M, WAVE_SPREAD_RELATIVE_TOLERANCE * eff_mean_wave)

    wind_norm = max(0.0, (max(0.0, wind_spread_kmh) / wind_tol) - SPREAD_FREE_RATIO)
    wave_norm = max(0.0, (max(0.0, wave_spread_m) / wave_tol) - SPREAD_FREE_RATIO)
    wind_penalty = min(SPREAD_MAX_PENALTY, wind_norm * WIND_SPREAD_PENALTY_SCALE)
    wave_penalty = min(SPREAD_MAX_PENALTY, wave_norm * WAVE_SPREAD_PENALTY_SCALE)

    eff_wind_models = models_count if wind_models_count is None else wind_models_count
    eff_wave_models = models_count if wave_models_count is None else wave_models_count

    if models_count == 1:
        model_penalty = 28.0
    elif max(eff_wind_models, eff_wave_models) <= 1:
        model_penalty = 15.0
    elif models_count == 2:
        model_penalty = 4.0
    else:
        model_penalty = 0.0

    score = int(round(max(5.0, min(100.0, base_score - wind_penalty - wave_penalty - model_penalty))))

    if day_index >= 10:
        score = min(score, 64)
    if models_count <= 1:
        score = min(score, 69)
    if max(eff_wind_models, eff_wave_models) <= 1:
        score = min(score, 74)

    if score >= 75:
        reliability = "high"
    elif score >= 45:
        reliability = "medium"
    else:
        reliability = "low"

    return (score, reliability)


def _build_day_summaries(
    slots: list[dict[str, Any]],
    tide_samples: list[dict[str, Any]],
    tide_extremes: Optional[list[dict[str, Any]]] = None,
    day_spread_by_day: Optional[dict[int, dict[str, Any]]] = None,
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
        avg_wind = sum(float(s["windSpeed"]) for s in day_slots) / len(day_slots)
        avg_wave = sum(float(s["waveHeight"]) for s in day_slots) / len(day_slots)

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

        spread_info = (day_spread_by_day or {}).get(day_index)
        wind_spread_kmh = round(float(spread_info.get("windSpreadKmh", 0.0)), 1) if spread_info else 0.0
        wave_spread_m = round(float(spread_info.get("waveSpreadM", 0.0)), 2) if spread_info else 0.0
        models_count = int(spread_info.get("modelsCount", 1)) if spread_info else 1
        wind_models_count = spread_info.get("windModelsCount") if spread_info else None
        wave_models_count = spread_info.get("waveModelsCount") if spread_info else None
        mean_wind_kmh = (
            float(spread_info["meanWindKmh"])
            if spread_info and spread_info.get("meanWindKmh") is not None
            else avg_wind
        )
        mean_wave_m = (
            float(spread_info["meanWaveM"])
            if spread_info and spread_info.get("meanWaveM") is not None
            else avg_wave
        )

        confidence_score, reliability = compute_day_reliability(
            day_index=day_index,
            wind_spread_kmh=wind_spread_kmh,
            wave_spread_m=wave_spread_m,
            models_count=models_count,
            wind_models_count=wind_models_count,
            wave_models_count=wave_models_count,
            mean_wind_kmh=mean_wind_kmh,
            mean_wave_m=mean_wave_m,
        )

        air_temps = [float(s["airTemp"]) for s in day_slots if s.get("airTemp") is not None]
        temp_min = round(min(air_temps), 1) if air_temps else None
        temp_max = round(max(air_temps), 1) if air_temps else None

        precip_vals = [
            max(0.0, float(s["precipitationMm"]))
            for s in day_slots
            if s.get("precipitationMm") is not None
        ]
        precipitation_sum_mm = round(sum(precip_vals), 2) if precip_vals else None
        daily_weather_code = derive_daily_weather_code(day_slots)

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
                "confidenceScore": confidence_score,
                "modelSpread": {
                    "windSpreadKmh": wind_spread_kmh,
                    "waveSpreadM": wave_spread_m,
                    "modelsCount": models_count,
                },
                "tempMin": temp_min,
                "tempMax": temp_max,
                "precipitationSumMm": precipitation_sum_mm,
                "weatherCode": daily_weather_code,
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
        dynamic_multipliers: Optional[dict[str, dict[str, float]]] = None,
    ) -> Optional[SpotForecast]:
        """Fusiona payloads de múltiples conectores con ensemble ponderado por horizonte temporal.

        Los conectores se evalúan de mayor a menor prioridad (menor `priority` primero) para
        metadatos y campos oceánicos opcionales (`swell*`, `secondarySwell*`, `windWave*`,
        `waterTemp`, `current*`). Para oleaje, viento/rachas y presión, todos los conectores
        activos dentro de su horizonte se combinan mediante media ponderada (y media circular
        ponderada para direcciones) usando pesos normalizados dinámicamente según el tramo:
        - 0–48 h: mayor peso a modelos locales/alta resolución (MeteoGalicia, AEMET,
          Copernicus IBI, Météo-France, Puertos SIMAR), medio a DWD ICON-EU, bajo a ECMWF/NOAA.
        - 48–120 h: mayor peso a DWD ICON-EU, ECMWF Open Data, Copernicus IBI y Météo-France.
        - 120–384 h: ECMWF Open Data (hasta día 10) + NOAA GFS/Wave (hasta día 16).
        Posteriormente se aplica calibración nowcasting (0–12 h) con boya real fresca si existe,
        y se calcula la fiabilidad conjunta (viento + oleaje) por día.
        """
        merged_slots_by_index: dict[int, dict[str, Any]] = {}
        wave_blend_by_index: dict[int, dict[str, list[tuple[str, float, float]]]] = {}
        wind_blend_by_index: dict[int, dict[str, list[tuple[str, float, float]]]] = {}
        pressure_blend_by_index: dict[int, list[tuple[str, float, float]]] = {}
        weather_blend_by_index: dict[int, dict[str, list[tuple[str, float, float]]]] = {}
        fallback_models_by_index: dict[int, set[str]] = {}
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
            contributed = False

            for slot_index in range(TOTAL_SLOTS):
                hours_from_start = slot_index * SLOT_STEP_HOURS
                if horizon_limit is not None and hours_from_start > horizon_limit:
                    continue

                slot_data = raw_slots.get(slot_index) or raw_slots.get(str(slot_index))
                if not isinstance(slot_data, dict):
                    continue

                raw_hours = slot_data.get("hoursFromStart", hours_from_start)
                try:
                    slot_hours = float(raw_hours)
                except (TypeError, ValueError):
                    slot_hours = float(hours_from_start)
                if not math.isfinite(slot_hours):
                    slot_hours = float(hours_from_start)
                weight = get_connector_weight(connector.name, slot_hours)

                existing_target = merged_slots_by_index.get(slot_index)
                target = existing_target if existing_target is not None else {}
                pending_meta: dict[str, Any] = {}
                slot_has_metric = False

                blend_bucket = wave_blend_by_index.setdefault(
                    slot_index,
                    {"waveHeight": [], "wavePeriod": [], "waveDirection": []},
                )
                wind_bucket = wind_blend_by_index.setdefault(
                    slot_index,
                    {"windSpeed": [], "windGust": [], "windDirection": []},
                )
                pressure_bucket = pressure_blend_by_index.setdefault(slot_index, [])
                weather_bucket = weather_blend_by_index.setdefault(
                    slot_index,
                    {"airTemp": [], "precipitationMm": [], "cloudCover": []},
                )

                for key, value in slot_data.items():
                    if value is None:
                        continue
                    if key in _SLOT_META_KEYS:
                        if key not in target:
                            pending_meta[key] = value
                        continue

                    if key in ("waveHeight", "wavePeriod", "waveDirection"):
                        try:
                            fval = float(value)
                        except (TypeError, ValueError):
                            continue
                        if math.isfinite(fval):
                            metric_name = "wave_period" if key == "wavePeriod" else "wave_height"
                            eff_weight = weight * get_dynamic_connector_multiplier(
                                connector.name,
                                metric_name,
                                dynamic_multipliers,
                            )
                            blend_bucket[key].append((connector.name, fval, eff_weight))
                            contributed = True
                            slot_has_metric = True
                            target.setdefault(key, fval)
                    elif key in ("windSpeed", "windGust", "windDirection"):
                        try:
                            fval = float(value)
                        except (TypeError, ValueError):
                            continue
                        if math.isfinite(fval):
                            if connector.name not in WIND_FALLBACK_ONLY_CONNECTORS:
                                eff_weight = weight * get_dynamic_connector_multiplier(
                                    connector.name,
                                    "wind_speed",
                                    dynamic_multipliers,
                                )
                                wind_bucket[key].append((connector.name, fval, eff_weight))
                            else:
                                fallback_models_by_index.setdefault(slot_index, set()).add(connector.name)
                            contributed = True
                            slot_has_metric = True
                            target.setdefault(key, fval)
                    elif key == "pressure":
                        try:
                            fval = float(value)
                        except (TypeError, ValueError):
                            continue
                        if math.isfinite(fval) and 850.0 <= fval <= 1080.0:
                            if connector.name not in PRESSURE_FALLBACK_ONLY_CONNECTORS:
                                pressure_bucket.append((connector.name, fval, weight))
                            else:
                                fallback_models_by_index.setdefault(slot_index, set()).add(connector.name)
                            contributed = True
                            slot_has_metric = True
                            target.setdefault(key, fval)
                    elif key == "airTemp":
                        temp_c = kelvin_to_celsius(value)
                        if temp_c is not None:
                            weather_bucket["airTemp"].append((connector.name, temp_c, weight))
                            contributed = True
                            slot_has_metric = True
                            target.setdefault("airTemp", temp_c)
                    elif key == "precipitationMm":
                        try:
                            fval = float(value)
                        except (TypeError, ValueError):
                            continue
                        if math.isfinite(fval):
                            clamped_p = max(0.0, fval)
                            weather_bucket["precipitationMm"].append((connector.name, clamped_p, weight))
                            contributed = True
                            slot_has_metric = True
                            target.setdefault("precipitationMm", round(clamped_p, 2))
                    elif key == "cloudCover":
                        try:
                            fval = float(value)
                        except (TypeError, ValueError):
                            continue
                        if math.isfinite(fval):
                            clamped_c = max(0.0, min(100.0, fval))
                            weather_bucket["cloudCover"].append((connector.name, clamped_c, weight))
                            contributed = True
                            slot_has_metric = True
                            target.setdefault("cloudCover", int(round(clamped_c)))
                    elif key not in target:
                        target[key] = value
                        contributed = True
                        slot_has_metric = True

                if slot_has_metric:
                    for mk, mv in pending_meta.items():
                        target.setdefault(mk, mv)
                    merged_slots_by_index[slot_index] = target

            incoming_buoy = payload.get("realtimeBuoy")
            if isinstance(incoming_buoy, dict):
                if realtime_buoy is None or (
                    bool(realtime_buoy.get("isStale", False))
                    and not bool(incoming_buoy.get("isStale", False))
                ):
                    realtime_buoy = incoming_buoy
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

        # Aplicar combinación ponderada de oleaje (media ponderada altura/periodo, media circular dirección)
        for idx, bucket in wave_blend_by_index.items():
            target = merged_slots_by_index.get(idx)
            if target is None:
                continue
            if bucket["waveHeight"]:
                vals = [v for _, v, _ in bucket["waveHeight"]]
                wts = [w for _, _, w in bucket["waveHeight"]]
                avg = weighted_average(vals, wts)
                if avg is not None:
                    target["waveHeight"] = round(avg, 2)
            if bucket["wavePeriod"]:
                vals = [v for _, v, _ in bucket["wavePeriod"]]
                wts = [w for _, _, w in bucket["wavePeriod"]]
                avg = weighted_average(vals, wts)
                if avg is not None:
                    target["wavePeriod"] = round(avg, 1)
            if bucket["waveDirection"]:
                vals = [v for _, v, _ in bucket["waveDirection"]]
                wts = [w for _, _, w in bucket["waveDirection"]]
                target["waveDirection"] = circular_mean_degrees(vals, wts)

        # Aplicar combinación ponderada de viento/rachas (media ponderada velocidad/racha, media circular dirección)
        for idx, bucket in wind_blend_by_index.items():
            target = merged_slots_by_index.get(idx)
            if target is None:
                continue
            if bucket["windSpeed"]:
                vals = [v for _, v, _ in bucket["windSpeed"]]
                wts = [w for _, _, w in bucket["windSpeed"]]
                avg = weighted_average(vals, wts)
                if avg is not None:
                    target["windSpeed"] = round(avg, 1)
            if bucket["windGust"]:
                vals = [v for _, v, _ in bucket["windGust"]]
                wts = [w for _, _, w in bucket["windGust"]]
                avg = weighted_average(vals, wts)
                if avg is not None:
                    target["windGust"] = round(avg, 1)
            if bucket["windDirection"]:
                vals = [v for _, v, _ in bucket["windDirection"]]
                wts = [w for _, _, w in bucket["windDirection"]]
                target["windDirection"] = circular_mean_degrees(vals, wts)

        # Aplicar combinación ponderada de presión
        for idx, entries in pressure_blend_by_index.items():
            target = merged_slots_by_index.get(idx)
            if target is None:
                continue
            if entries:
                vals = [v for _, v, _ in entries]
                wts = [w for _, _, w in entries]
                avg = weighted_average(vals, wts)
                if avg is not None:
                    target["pressure"] = round(avg, 1)

        # Aplicar combinación ponderada de tiempo en costa (temperatura, precipitación, nubosidad)
        for idx, bucket in weather_blend_by_index.items():
            target = merged_slots_by_index.get(idx)
            if target is None:
                continue
            if bucket["airTemp"]:
                vals = [v for _, v, _ in bucket["airTemp"]]
                wts = [w for _, _, w in bucket["airTemp"]]
                avg = weighted_average(vals, wts)
                if avg is not None:
                    target["airTemp"] = round(avg, 1)
            if bucket["precipitationMm"]:
                vals = [v for _, v, _ in bucket["precipitationMm"]]
                wts = [w for _, _, w in bucket["precipitationMm"]]
                avg = weighted_average(vals, wts)
                if avg is not None:
                    target["precipitationMm"] = round(max(0.0, avg), 2)
            if bucket["cloudCover"]:
                vals = [v for _, v, _ in bucket["cloudCover"]]
                wts = [w for _, _, w in bucket["cloudCover"]]
                avg = weighted_average(vals, wts)
                if avg is not None:
                    target["cloudCover"] = int(round(max(0.0, min(100.0, avg))))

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

            wave_bucket_for_idx = wave_blend_by_index.get(idx)
            has_blended_wave = bool(wave_bucket_for_idx and wave_bucket_for_idx.get("waveHeight"))
            wave_power = (
                float(calculate_wave_power(wave_height, wave_period))
                if has_blended_wave or raw.get("wavePower") is None
                else float(raw["wavePower"])
            )

            tide_height = round(float(raw.get("tideHeight", 0.0)), 2)
            is_night = bool(raw["isNight"]) if "isNight" in raw else is_coastal_night(month_num, hour)

            air_temp = kelvin_to_celsius(raw.get("airTemp"))
            raw_precip = _opt_float(raw.get("precipitationMm"), 2)
            precipitation_mm = round(max(0.0, raw_precip), 2) if raw_precip is not None else None
            raw_cloud = _opt_float(raw.get("cloudCover"), 0)
            cloud_cover = int(round(max(0.0, min(100.0, raw_cloud)))) if raw_cloud is not None else None
            weather_code = derive_weather_code(precipitation_mm, cloud_cover, wind_gust)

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
                    "airTemp": air_temp,
                    "precipitationMm": precipitation_mm,
                    "cloudCover": cloud_cover,
                    "weatherCode": weather_code,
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

        # Aplicar calibración nowcasting (0–12 h) con boya real antes de construir resúmenes diarios
        nowcast_applied = apply_buoy_nowcasting(ordered_slots, realtime_buoy, spot)

        if ordered_slots:
            day_all_models: dict[int, set[str]] = {}
            day_wind_models: dict[int, set[str]] = {}
            day_wave_models: dict[int, set[str]] = {}
            day_wind_spreads: dict[int, list[float]] = {}
            day_wave_spreads: dict[int, list[float]] = {}
            day_wind_means: dict[int, list[float]] = {}
            day_wave_means: dict[int, list[float]] = {}

            for slot in ordered_slots:
                s_idx = int(slot["index"])
                d_idx = int(slot["dayIndex"])
                w_entries = (wave_blend_by_index.get(s_idx) or {}).get("waveHeight") or []
                v_entries = (wind_blend_by_index.get(s_idx) or {}).get("windSpeed") or []
                p_entries = pressure_blend_by_index.get(s_idx) or []
                fb_set = fallback_models_by_index.get(s_idx) or set()

                all_set = day_all_models.setdefault(d_idx, set())
                wind_set = day_wind_models.setdefault(d_idx, set())
                wave_set = day_wave_models.setdefault(d_idx, set())

                w_names = [name for name, _, _ in w_entries]
                v_names = [name for name, _, _ in v_entries]
                p_names = [name for name, _, _ in p_entries]

                wave_set.update(w_names)
                wind_set.update(v_names)
                all_set.update(w_names)
                all_set.update(v_names)
                all_set.update(p_names)
                if fb_set and not v_entries:
                    all_set.update(fb_set)

                if len(v_entries) >= 2:
                    v_vals = [val for _, val, _ in v_entries]
                    v_wts = [w for _, _, w in v_entries]
                    day_wind_spreads.setdefault(d_idx, []).append(weighted_spread(v_vals, v_wts))
                    v_mean = weighted_average(v_vals, v_wts)
                    if v_mean is not None:
                        day_wind_means.setdefault(d_idx, []).append(v_mean)
                if len(w_entries) >= 2:
                    w_vals = [val for _, val, _ in w_entries]
                    w_wts = [w for _, _, w in w_entries]
                    day_wave_spreads.setdefault(d_idx, []).append(weighted_spread(w_vals, w_wts))
                    w_mean = weighted_average(w_vals, w_wts)
                    if w_mean is not None:
                        day_wave_means.setdefault(d_idx, []).append(w_mean)

            day_spread_by_day: dict[int, dict[str, Any]] = {}
            for d_idx in sorted({int(s["dayIndex"]) for s in ordered_slots}):
                ws_list = day_wind_spreads.get(d_idx) or []
                wv_list = day_wave_spreads.get(d_idx) or []
                wm_list = day_wind_means.get(d_idx) or []
                wvm_list = day_wave_means.get(d_idx) or []
                day_spread_by_day[d_idx] = {
                    "windSpreadKmh": round(sum(ws_list) / len(ws_list), 1) if ws_list else 0.0,
                    "waveSpreadM": round(sum(wv_list) / len(wv_list), 2) if wv_list else 0.0,
                    "meanWindKmh": round(sum(wm_list) / len(wm_list), 1) if wm_list else None,
                    "meanWaveM": round(sum(wvm_list) / len(wvm_list), 2) if wvm_list else None,
                    "modelsCount": len(day_all_models.get(d_idx) or set()),
                    "windModelsCount": len(day_wind_models.get(d_idx) or set()),
                    "waveModelsCount": len(day_wave_models.get(d_idx) or set()),
                }

            days_summary = _build_day_summaries(
                ordered_slots,
                tide_samples,
                tide_extremes,
                day_spread_by_day=day_spread_by_day,
            )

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
                "nowcastApplied": nowcast_applied,
                "coastalAlerts": coastal_alerts,
            }
        )
        return forecast

    async def refresh_spot(
        self,
        spot: Spot,
        dynamic_multipliers: Optional[dict[str, dict[str, float]]] = None,
    ) -> Optional[SpotForecast]:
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

        effective_multipliers = dynamic_multipliers
        if effective_multipliers is None:
            try:
                effective_multipliers = get_dynamic_weight_multipliers()
            except Exception:
                logger.exception("Error cargando multiplicadores dinámicos; se usan pesos base")
                effective_multipliers = {}

        forecast = self._merge_payloads_by_horizon(
            spot,
            valid_results,
            now_ms,
            dynamic_multipliers=effective_multipliers,
        )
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
        """Actualiza todos los spots configurados, ejecuta verificación y purga registros antiguos."""
        updated_spots: list[str] = []
        skipped_spots: list[str] = []

        try:
            dynamic_multipliers = get_dynamic_weight_multipliers()
        except Exception:
            logger.exception("Error cargando multiplicadores dinámicos; se usan pesos base")
            dynamic_multipliers = {}

        for connector in self._connectors:
            begin_fn = getattr(connector, "begin_cycle", None)
            if callable(begin_fn):
                begin_fn()

        try:
            for spot in SPOTS:
                forecast = await self.refresh_spot(
                    spot,
                    dynamic_multipliers=dynamic_multipliers,
                )
                if forecast is not None:
                    updated_spots.append(spot.id)
                else:
                    skipped_spots.append(spot.id)
        finally:
            for connector in self._connectors:
                end_fn = getattr(connector, "end_cycle", None)
                if callable(end_fn):
                    end_fn()

        verification_result: dict[str, Any] = {"inserted": 0, "evaluated": 0}
        try:
            verification_result = run_verification_cycle()
        except Exception:
            logger.exception("Error ejecutando ciclo de verificación de modelos (no bloqueante)")

        purge_result = purge_old_data(days=purge_days)
        return {
            "status": "ok",
            "activeConnectors": self.active_connector_names,
            "updatedSpots": updated_spots,
            "skippedSpots": skipped_spots,
            "verification": verification_result,
            "purge": purge_result,
            "timestamp": int(time.time() * 1000),
        }

    def get_cached_forecast(self, spot_id: str) -> Optional[dict[str, Any]]:
        """Lee la previsión cacheada en SQLite para un spot."""
        return get_spot_forecast(spot_id)
