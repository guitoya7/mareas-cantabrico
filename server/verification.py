"""Sistema permanente de verificación de modelos contra observaciones reales (boyas y mareógrafos)."""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional, Union
from zoneinfo import ZoneInfo

from server.db import get_connection

logger = logging.getLogger("mareas.verification")

MADRID_TZ = ZoneInfo("Europe/Madrid")

VERIFICATION_HORIZONS: tuple[int, ...] = (6, 24, 48)
HORIZON_TOLERANCE_HOURS: float = 2.0
MIN_SAMPLES_FOR_CALIBRATION: int = 20
MIN_WEIGHT_MULTIPLIER: float = 0.60
MAX_WEIGHT_MULTIPLIER: float = 1.40
MAE_EPSILON: float = 1e-4

SCORE_METRICS: tuple[str, ...] = ("wave_height", "wave_period", "wind_speed")
ALL_VERIFICATION_METRICS: tuple[str, ...] = (
    "wave_height",
    "wave_period",
    "wind_speed",
    "sea_level",
)

# Nombres reales usados en raw_observations -> etiqueta legible para UI/API
MODEL_LABELS: dict[str, str] = {
    "copernicus_ibi_wav": "Copernicus IBI",
    "puertos_simar": "Puertos SIMAR",
    "ecmwf_wam": "ECMWF WAM",
    "noaa_gfs_wave": "NOAA GFS Wave",
    "meteogalicia_wrf": "MeteoGalicia WRF",
    "meteogalicia_ww3": "MeteoGalicia WW3",
    "dwd_icon_eu": "DWD ICON-EU",
    "meteofrance": "Météo-France",
    "ecmwf_ifs": "ECMWF IFS",
    "noaa_gfs": "NOAA GFS",
    "aemet_horaria": "AEMET Horaria",
}

MODEL_SOURCES: tuple[str, ...] = tuple(MODEL_LABELS.keys())

_METRIC_PAYLOAD_KEYS: dict[str, tuple[str, ...]] = {
    "wave_height": ("waveHeight", "wave_height"),
    "wave_period": ("wavePeriod", "wave_period"),
    "wind_speed": ("windSpeed", "wind_speed"),
    "sea_level": ("seaLevel", "sea_level", "seaLevelRedmarM", "tideHeight"),
}

DbInput = Optional[Union[sqlite3.Connection, Path, str]]


def _resolve_connection(db: DbInput = None) -> tuple[sqlite3.Connection, bool]:
    """Acepta None, Path/str o sqlite3.Connection y devuelve (conn, should_close)."""
    if isinstance(db, sqlite3.Connection):
        if db.row_factory is None:
            db.row_factory = sqlite3.Row
        return db, False
    db_path = Path(db) if isinstance(db, (str, Path)) else None
    return get_connection(db_path), True


def _safe_float(raw: Any) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val):
        return None
    return val


def _parse_iso_utc(raw: Any) -> Optional[datetime]:
    """Parsea un timestamp ISO-8601 a datetime aware en UTC."""
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_metric_from_point(point: Any, metric: str) -> Optional[float]:
    if not isinstance(point, dict):
        return None
    for key in _METRIC_PAYLOAD_KEYS.get(metric, ()):
        if key in point:
            val = _safe_float(point.get(key))
            if val is not None:
                return val
    return None


def _lookup_series_point(
    series: dict[str, Any],
    obs_dt_utc: datetime,
    *,
    is_utc: bool,
) -> Optional[dict[str, Any]]:
    """Busca el punto horario más cercano (exacto o ±1h) en un mapa horario o UTC."""
    if not isinstance(series, dict) or not series:
        return None

    # Redondear al inicio de hora más cercano
    base_utc = obs_dt_utc.replace(minute=0, second=0, microsecond=0)
    if obs_dt_utc.minute >= 30:
        base_utc = base_utc + timedelta(hours=1)

    for delta_h in (0, -1, 1):
        cand_utc = base_utc + timedelta(hours=delta_h)
        if is_utc:
            candidates = (
                cand_utc.strftime("%Y-%m-%dT%H:00Z"),
                cand_utc.strftime("%Y-%m-%dT%H:00:00Z"),
                cand_utc.strftime("%Y-%m-%dT%H:00:00+00:00"),
                cand_utc.strftime("%Y-%m-%dT%H:00"),
            )
        else:
            cand_local = cand_utc.astimezone(MADRID_TZ)
            candidates = (
                cand_local.strftime("%Y-%m-%dT%H:00"),
                cand_local.strftime("%Y-%m-%dT%H:00:00"),
                cand_utc.strftime("%Y-%m-%dT%H:00Z"),
            )
        for key in candidates:
            point = series.get(key)
            if isinstance(point, dict):
                return point
    return None


def _extract_predicted_value(
    payload: Any,
    obs_dt_utc: datetime,
    metric: str,
) -> Optional[float]:
    """Extrae el valor predicho para `metric` en `obs_dt_utc` desde un payload de raw_observations."""
    if not isinstance(payload, dict):
        return None

    series_utc = payload.get("seriesUtc")
    if isinstance(series_utc, dict):
        point = _lookup_series_point(series_utc, obs_dt_utc, is_utc=True)
        val = _extract_metric_from_point(point, metric)
        if val is not None:
            return val

    hourly = payload.get("hourly")
    if isinstance(hourly, dict):
        point = _lookup_series_point(hourly, obs_dt_utc, is_utc=False)
        val = _extract_metric_from_point(point, metric)
        if val is not None:
            return val

    slots = payload.get("slots")
    if isinstance(slots, dict):
        obs_local = obs_dt_utc.astimezone(MADRID_TZ)
        target_date = obs_local.strftime("%Y-%m-%d")
        target_hour = obs_local.hour
        best_point: Optional[dict[str, Any]] = None
        best_diff = 999
        for slot in slots.values():
            if not isinstance(slot, dict):
                continue
            if slot.get("dateKey") != target_date:
                continue
            slot_hour = slot.get("hour")
            if slot_hour is None:
                continue
            try:
                diff = abs(int(slot_hour) - target_hour)
            except (TypeError, ValueError):
                continue
            if diff <= 1 and diff < best_diff:
                best_diff = diff
                best_point = slot
        val = _extract_metric_from_point(best_point, metric)
        if val is not None:
            return val

    return None


def _collect_latest_real_observations(
    conn: sqlite3.Connection,
) -> list[tuple[str, datetime, dict[str, float]]]:
    """Recopila lecturas reales más recientes y no obsoletas de boyas y mareógrafos por spot."""
    observed: list[tuple[str, datetime, dict[str, float]]] = []

    # 1) Boyas REDEXT (`puertos_boya`): altura de ola, periodo y viento si existe
    boya_spots = conn.execute(
        "SELECT DISTINCT spot_id FROM raw_observations WHERE source = 'puertos_boya'"
    ).fetchall()
    for spot_row in boya_spots:
        spot_id = str(spot_row["spot_id"])
        latest = conn.execute(
            """
            SELECT valid_time, payload_json
            FROM raw_observations
            WHERE source = 'puertos_boya' AND spot_id = ?
            ORDER BY fetched_at DESC, id DESC
            LIMIT 1
            """,
            (spot_id,),
        ).fetchone()
        if latest is None:
            continue
        try:
            payload = json.loads(latest["payload_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict) or bool(payload.get("isStale", False)):
            continue

        readings = payload.get("readings")
        if not isinstance(readings, list) or not readings:
            readings = [payload]

        for rec in readings:
            if not isinstance(rec, dict):
                continue
            obs_dt = _parse_iso_utc(rec.get("timestamp") or latest["valid_time"])
            if obs_dt is None:
                continue
            metrics: dict[str, float] = {}
            wh = _safe_float(rec.get("waveHeight"))
            if wh is not None and 0.0 <= wh < 30.0:
                metrics["wave_height"] = wh
            wp = _safe_float(rec.get("wavePeriod"))
            if wp is not None and 1.0 <= wp <= 30.0:
                metrics["wave_period"] = wp
            ws = _safe_float(rec.get("windSpeed"))
            if ws is not None and 0.0 <= ws <= 250.0:
                metrics["wind_speed"] = ws
            if metrics:
                observed.append((spot_id, obs_dt, metrics))

    # 2) Mareógrafos REDMAR (`puertos_mareografo`): nivel del mar
    gauge_spots = conn.execute(
        "SELECT DISTINCT spot_id FROM raw_observations WHERE source = 'puertos_mareografo'"
    ).fetchall()
    for spot_row in gauge_spots:
        spot_id = str(spot_row["spot_id"])
        latest = conn.execute(
            """
            SELECT valid_time, payload_json
            FROM raw_observations
            WHERE source = 'puertos_mareografo' AND spot_id = ?
            ORDER BY fetched_at DESC, id DESC
            LIMIT 1
            """,
            (spot_id,),
        ).fetchone()
        if latest is None:
            continue
        try:
            payload = json.loads(latest["payload_json"])
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict) or bool(payload.get("isStale", False)):
            continue

        readings = payload.get("readings")
        latest_reading = readings[0] if isinstance(readings, list) and readings else payload
        if not isinstance(latest_reading, dict):
            continue
        obs_dt = _parse_iso_utc(latest_reading.get("timestamp") or latest["valid_time"])
        if obs_dt is None:
            continue
        sea_level = _safe_float(latest_reading.get("seaLevelRedmarM"))
        if sea_level is None:
            sea_level = _safe_float(latest_reading.get("seaLevelHydroZeroM"))
        if sea_level is not None:
            observed.append((spot_id, obs_dt, {"sea_level": sea_level}))

    return observed


def run_verification_cycle(db: DbInput = None) -> dict[str, int]:
    """Compara observaciones reales recientes contra corridas pasadas (6h, 24h, 48h ±2h).

    Inserta parejas válidas en `model_verification` con `INSERT OR IGNORE` para evitar
    duplicados al re-ejecutar `/api/refresh`.
    """
    conn, should_close = _resolve_connection(db)
    inserted = 0
    evaluated = 0
    tol_ms = int(HORIZON_TOLERANCE_HOURS * 3600 * 1000)

    try:
        observations = _collect_latest_real_observations(conn)
        if not observations:
            return {"inserted": 0, "evaluated": 0}

        for spot_id, obs_dt_utc, obs_metrics in observations:
            obs_ms = int(obs_dt_utc.timestamp() * 1000)
            verified_at = _format_iso_utc(obs_dt_utc)

            for horizon_hours in VERIFICATION_HORIZONS:
                target_fetched_ms = obs_ms - horizon_hours * 3600 * 1000
                window_start_ms = target_fetched_ms - tol_ms
                window_end_ms = target_fetched_ms + tol_ms

                for model_source in MODEL_SOURCES:
                    row = conn.execute(
                        """
                        SELECT payload_json
                        FROM raw_observations
                        WHERE source = ?
                          AND spot_id = ?
                          AND fetched_at BETWEEN ? AND ?
                        ORDER BY ABS(fetched_at - ?) ASC, id DESC
                        LIMIT 1
                        """,
                        (
                            model_source,
                            spot_id,
                            window_start_ms,
                            window_end_ms,
                            target_fetched_ms,
                        ),
                    ).fetchone()
                    if row is None:
                        continue

                    try:
                        model_payload = json.loads(row["payload_json"])
                    except (TypeError, ValueError):
                        continue

                    for metric, observed_val in obs_metrics.items():
                        predicted_val = _extract_predicted_value(model_payload, obs_dt_utc, metric)
                        if predicted_val is None:
                            continue
                        evaluated += 1
                        error_signed = round(predicted_val - observed_val, 4)
                        error_abs = round(abs(error_signed), 4)
                        cur = conn.execute(
                            """
                            INSERT OR IGNORE INTO model_verification (
                                verified_at,
                                spot_id,
                                model_source,
                                horizon_hours,
                                metric,
                                predicted_value,
                                observed_value,
                                error_signed,
                                error_abs
                            )
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                verified_at,
                                spot_id,
                                model_source,
                                horizon_hours,
                                metric,
                                round(predicted_val, 4),
                                round(observed_val, 4),
                                error_signed,
                                error_abs,
                            ),
                        )
                        if cur.rowcount > 0:
                            inserted += 1

        conn.commit()
        return {"inserted": inserted, "evaluated": evaluated}
    finally:
        if should_close:
            conn.close()


def _aggregate_verification_stats(
    conn: sqlite3.Connection,
    days: int,
) -> tuple[dict[tuple[str, str], dict[str, Any]], int]:
    """Agrega samples, MAE y bias por (model_source, metric) en los últimos `days` días."""
    cutoff_iso = _format_iso_utc(datetime.now(timezone.utc) - timedelta(days=days))
    rows = conn.execute(
        """
        SELECT
            model_source,
            metric,
            COUNT(*) AS samples,
            AVG(error_abs) AS mae,
            AVG(error_signed) AS bias
        FROM model_verification
        WHERE verified_at >= ?
        GROUP BY model_source, metric
        """,
        (cutoff_iso,),
    ).fetchall()

    stats: dict[tuple[str, str], dict[str, Any]] = {}
    total_samples = 0
    for row in rows:
        source = str(row["model_source"])
        metric = str(row["metric"])
        samples = int(row["samples"])
        mae = float(row["mae"]) if row["mae"] is not None else 0.0
        bias = float(row["bias"]) if row["bias"] is not None else 0.0
        stats[(source, metric)] = {
            "samples": samples,
            "mae": mae,
            "bias": bias,
        }
        total_samples += samples

    return stats, total_samples


def _compute_multipliers_from_stats(
    stats: dict[tuple[str, str], dict[str, Any]],
) -> dict[str, dict[str, float]]:
    """Calcula multiplicadores [0.60, 1.40] usando inverso relativo del MAE con cold-start >= 20."""
    by_metric: dict[str, list[tuple[str, int, float]]] = {}
    for (source, metric), info in stats.items():
        by_metric.setdefault(metric, []).append(
            (source, int(info["samples"]), float(info["mae"]))
        )

    multipliers: dict[str, dict[str, float]] = {}

    for metric, entries in by_metric.items():
        eligible = [
            (source, max(MAE_EPSILON, mae))
            for source, samples, mae in entries
            if samples >= MIN_SAMPLES_FOR_CALIBRATION
        ]

        inv_by_source: dict[str, float] = {}
        if eligible:
            inv_values = [(source, 1.0 / eff_mae) for source, eff_mae in eligible]
            mean_inv = sum(inv for _, inv in inv_values) / len(inv_values)
            if mean_inv > 0.0:
                for source, inv in inv_values:
                    raw_mult = inv / mean_inv
                    clamped = max(
                        MIN_WEIGHT_MULTIPLIER,
                        min(MAX_WEIGHT_MULTIPLIER, raw_mult),
                    )
                    inv_by_source[source] = round(clamped, 3)

        for source, samples, _ in entries:
            if samples < MIN_SAMPLES_FOR_CALIBRATION:
                mult = 1.0
            else:
                mult = inv_by_source.get(source, 1.0)
            multipliers.setdefault(source, {})[metric] = mult

    return multipliers


def get_dynamic_weight_multipliers(
    db: DbInput = None,
    days: int = 14,
) -> dict[str, dict[str, float]]:
    """Devuelve multiplicadores dinámicos por modelo y métrica (1.0 si < 20 muestras, acotado [0.60, 1.40])."""
    conn, should_close = _resolve_connection(db)
    try:
        stats, _ = _aggregate_verification_stats(conn, days=days)
        return _compute_multipliers_from_stats(stats)
    finally:
        if should_close:
            conn.close()


def get_model_scores(
    db: DbInput = None,
    days: int = 14,
) -> dict[str, Any]:
    """Devuelve el histórico de precisión (MAE, bias, samples, multiplicadores y ranking) de los últimos `days` días."""
    conn, should_close = _resolve_connection(db)
    try:
        stats, total_samples = _aggregate_verification_stats(conn, days=days)
        multipliers = _compute_multipliers_from_stats(stats)

        any_calibrated = any(
            int(info["samples"]) >= MIN_SAMPLES_FOR_CALIBRATION
            for info in stats.values()
        )
        status = "active" if (total_samples >= MIN_SAMPLES_FOR_CALIBRATION and any_calibrated) else "collecting"

        # Incluir todos los modelos conocidos + cualquiera presente en BD
        ordered_sources: list[str] = list(MODEL_SOURCES)
        for source, _ in stats.keys():
            if source not in ordered_sources:
                ordered_sources.append(source)

        models_list: list[dict[str, Any]] = []
        ranking: dict[str, list[dict[str, Any]]] = {m: [] for m in SCORE_METRICS}

        for source in ordered_sources:
            label = MODEL_LABELS.get(source, source)
            metrics_out: dict[str, dict[str, Any]] = {}

            for metric in SCORE_METRICS:
                info = stats.get((source, metric))
                if info is not None and int(info["samples"]) > 0:
                    samples = int(info["samples"])
                    mae_val = round(float(info["mae"]), 3)
                    bias_val = round(float(info["bias"]), 3)
                    mult = float(multipliers.get(source, {}).get(metric, 1.0))
                    entry = {
                        "mae": mae_val,
                        "bias": bias_val,
                        "samples": samples,
                        "weightMultiplier": mult,
                        "dynamicMultiplier": mult,
                    }
                    metrics_out[metric] = entry
                    ranking[metric].append(
                        {
                            "source": source,
                            "label": label,
                            "mae": mae_val,
                            "bias": bias_val,
                            "samples": samples,
                            "weightMultiplier": mult,
                            "dynamicMultiplier": mult,
                        }
                    )
                else:
                    metrics_out[metric] = {
                        "mae": None,
                        "bias": None,
                        "samples": 0,
                        "weightMultiplier": 1.0,
                        "dynamicMultiplier": 1.0,
                    }

            # Incluir sea_level si existen muestras registradas para este modelo
            sea_info = stats.get((source, "sea_level"))
            if sea_info is not None and int(sea_info["samples"]) > 0:
                sea_mult = float(multipliers.get(source, {}).get("sea_level", 1.0))
                metrics_out["sea_level"] = {
                    "mae": round(float(sea_info["mae"]), 3),
                    "bias": round(float(sea_info["bias"]), 3),
                    "samples": int(sea_info["samples"]),
                    "weightMultiplier": sea_mult,
                    "dynamicMultiplier": sea_mult,
                }

            models_list.append(
                {
                    "source": source,
                    "label": label,
                    "metrics": metrics_out,
                }
            )

        for metric in SCORE_METRICS:
            ranking[metric].sort(key=lambda item: (item["mae"], -item["samples"], item["source"]))

        return {
            "status": status,
            "windowDays": int(days),
            "totalSamples": total_samples,
            "updatedAt": int(time.time() * 1000),
            "models": models_list,
            "ranking": ranking,
        }
    finally:
        if should_close:
            conn.close()
