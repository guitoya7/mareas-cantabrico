"""Conector global directo ECMWF Open Data (IFS 0.25° viento/presión + WAM 0.25° oleaje, 0-240h)."""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

import numpy as np

from server.connectors.base import BaseConnector, ConnectorPayload
from server.models import Spot
from server.spots import SPOTS

logger = logging.getLogger("mareas.connectors.ecmwf_opendata")

MADRID_TZ = ZoneInfo("Europe/Madrid")
ECMWF_HORIZON_HOURS = 240
SLOT_STEP_HOURS = 3

# Bounding box del Cantábrico solicitado para recorte local tras leer GRIB2
BBOX_MIN_LAT = 43.2
BBOX_MAX_LAT = 44.2
BBOX_MIN_LON = -8.0
BBOX_MAX_LON = -6.0

# En malla atmosférica 0.25°, <= 43.50° N cae en tierra firme en la costa cantábrica
ATMOS_GRID_STEP_DEG = 0.25
ATMOS_MARINE_MIN_LAT = 43.75

DEFAULT_SOURCES: tuple[str, ...] = ("azure", "ecmwf", "aws")
DEFAULT_CHUNK_SIZE = 12
CONSERVATIVE_GUST_FACTOR = 1.30

# Pasos oficiales IFS 0.25°: 3h hasta 144h y 6h de 150h a 240h
STEPS_0_144_3H: list[int] = list(range(0, 145, 3))
STEPS_3_144_3H: list[int] = list(range(3, 145, 3))
STEPS_150_240_6H: list[int] = list(range(150, 241, 6))
ALL_WAVE_STEPS: list[int] = list(range(0, 145, 3)) + list(range(150, 241, 6))

_SCALAR_INTERP_KEYS = (
    "windSpeed",
    "windGust",
    "pressure",
    "waveHeight",
    "wavePeriod",
    "airTemp",
    "precipitationMm",
    "cloudCover",
)
_ANGLE_INTERP_KEYS = ("windDirection", "waveDirection")
_METRIC_KEYS = _SCALAR_INTERP_KEYS + _ANGLE_INTERP_KEYS

_ATMOS_VAR_ALIASES: dict[str, tuple[str, ...]] = {
    "u10": ("10u", "u10", "ugrd"),
    "v10": ("10v", "v10", "vgrd"),
    "msl": ("msl", "prmsl", "mslet"),
    "gust": ("10fg", "10fg3", "10fg6", "fg10", "p10fg", "i10fg", "gust"),
    "t2m": ("2t", "t2m", "tmp"),
    "tp": ("tp", "apcp"),
    "tcc": ("tcc", "tcdc", "clct"),
}
_WAVE_VAR_ALIASES: dict[str, tuple[str, ...]] = {
    "swh": ("swh", "htsgw", "hs"),
    "pp1d": ("pp1d", "perpw", "pwper", "tp"),
    "mwp": ("mwp", "mp2", "mper"),
    "mwd": ("mwd", "dirpw", "pwdir", "dir"),
}
_VAR_ALIASES: dict[str, tuple[str, ...]] = {**_ATMOS_VAR_ALIASES, **_WAVE_VAR_ALIASES}

_STACK_INSTALL_HINT = (
    "Instale la librería nativa ecCodes y dependencias Python:\n"
    "  - Debian/Ubuntu: sudo apt-get update && sudo apt-get install -y libeccodes0\n"
    "  - Python: pip install ecmwf-opendata cfgrib eccodes xarray"
)


def is_ecmwf_stack_available() -> tuple[bool, Optional[str]]:
    """Comprueba que ecCodes, cfgrib, xarray y ecmwf-opendata están operativos."""
    try:
        import eccodes  # type: ignore[import-untyped]

        api_fn = getattr(eccodes, "codes_get_api_version", None)
        if callable(api_fn):
            api_fn()
        import cfgrib  # noqa: F401
        import xarray  # noqa: F401
        import ecmwf.opendata  # noqa: F401

        return True, None
    except (ImportError, ModuleNotFoundError, OSError, RuntimeError) as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _safe_float(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or abs(val) > 1e15:
        return None
    return val


def _normalize_degrees(deg: float) -> float:
    norm = round(((deg % 360.0) + 360.0) % 360.0, 1)
    return 0.0 if norm >= 360.0 else norm


def uv_to_wind_speed_direction(u_ms: float, v_ms: float) -> tuple[float, float]:
    """Convierte componentes (u hacia E, v hacia N) en m/s a (km/h, dirección meteorológica °)."""
    speed_kmh = round(math.hypot(u_ms, v_ms) * 3.6, 1)
    if speed_kmh == 0.0:
        return 0.0, 0.0
    deg = math.degrees(math.atan2(-u_ms, -v_ms))
    return speed_kmh, _normalize_degrees(deg)


def pressure_pa_to_hpa(raw_val: float) -> Optional[float]:
    """Convierte presión en Pa (o hPa si ya viene escalada) a hPa validando rango físico."""
    val = _safe_float(raw_val)
    if val is None:
        return None
    hpa = val / 100.0 if val > 2000.0 else val
    if not (850.0 <= hpa <= 1080.0):
        return None
    return round(hpa, 1)


def kelvin_to_celsius(raw_val: float) -> Optional[float]:
    """Convierte temperatura en Kelvin (> 150) o °C a °C redondeado a 1 decimal."""
    val = _safe_float(raw_val)
    if val is None:
        return None
    temp_c = val - 273.15 if val > 150.0 else val
    if not (-50.0 <= temp_c <= 60.0):
        return None
    return round(temp_c, 1)


def _precip_to_mm(raw_val: float, unit: str) -> Optional[float]:
    val = _safe_float(raw_val)
    if val is None:
        return None
    u = (unit or "").strip().lower()
    mm = val * 1000.0 if u in {"m", "meter", "meters"} else val
    return max(0.0, mm)


def _cloud_to_pct(raw_val: float, unit: str) -> Optional[int]:
    val = _safe_float(raw_val)
    if val is None:
        return None
    u = (unit or "").strip().lower()
    pct = val
    if "%" not in u and (u in {"(0 - 1)", "1", "fraction", "0-1"} or (not u and 0.0 <= val <= 1.0)):
        pct = val * 100.0
    return int(round(max(0.0, min(100.0, pct))))


def estimate_gust_kmh(wind_speed_kmh: float, raw_gust_ms: Optional[float] = None) -> float:
    """Convierte racha en m/s a km/h o estima con factor conservador si falta o es <= 0."""
    gust_val = _safe_float(raw_gust_ms)
    if gust_val is not None and gust_val > 0.0:
        return round(max(wind_speed_kmh, gust_val * 3.6), 1)
    return round(max(wind_speed_kmh, wind_speed_kmh * CONSERVATIVE_GUST_FACTOR), 1)


def _normalize_lon_array(lons: np.ndarray) -> np.ndarray:
    arr = np.asarray(lons, dtype=np.float64)
    return ((arr + 180.0) % 360.0) - 180.0


def _detect_lat_lon_names(ds: Any) -> tuple[Optional[str], Optional[str]]:
    lat_name = next((c for c in ("latitude", "lat") if c in ds.coords or c in ds.dims), None)
    lon_name = next((c for c in ("longitude", "lon") if c in ds.coords or c in ds.dims), None)
    return lat_name, lon_name


def _canonical_param_key(var_name: str, da: Any, *, stream: str = "oper") -> Optional[str]:
    attrs = getattr(da, "attrs", None) or {}
    candidates = (
        str(var_name).strip().lower(),
        str(attrs.get("GRIB_shortName") or "").strip().lower(),
        str(attrs.get("GRIB_cfVarName") or "").strip().lower(),
    )
    aliases_map = _WAVE_VAR_ALIASES if stream == "wave" else _ATMOS_VAR_ALIASES
    for canonical, aliases in aliases_map.items():
        if any(cand and cand in aliases for cand in candidates):
            return canonical
    return None


def slice_dataset_to_bbox(
    ds: Any,
    *,
    min_lat: float = BBOX_MIN_LAT,
    max_lat: float = BBOX_MAX_LAT,
    min_lon: float = BBOX_MIN_LON,
    max_lon: float = BBOX_MAX_LON,
) -> Optional[tuple[Any, str, str, np.ndarray, np.ndarray]]:
    """Recorta un Dataset xarray al bounding box normalizando longitudes a [-180, 180).

    Usa máscaras booleanas con ``isel`` para soportar latitudes ascendentes o descendentes.
    """
    lat_name, lon_name = _detect_lat_lon_names(ds)
    if lat_name is None or lon_name is None:
        return None
    if lat_name not in ds.dims or lon_name not in ds.dims:
        return None

    lat_vals = np.asarray(ds[lat_name].values, dtype=np.float64)
    lon_vals = _normalize_lon_array(np.asarray(ds[lon_name].values, dtype=np.float64))
    if lat_vals.ndim != 1 or lon_vals.ndim != 1 or lat_vals.size == 0 or lon_vals.size == 0:
        return None

    lat_mask = (lat_vals >= min_lat - 1e-6) & (lat_vals <= max_lat + 1e-6)
    lon_mask = (lon_vals >= min_lon - 1e-6) & (lon_vals <= max_lon + 1e-6)
    lat_idx = np.where(lat_mask)[0]
    lon_idx = np.where(lon_mask)[0]
    if lat_idx.size == 0 or lon_idx.size == 0:
        return None

    sub = ds.isel({lat_name: lat_idx, lon_name: lon_idx})
    return sub, lat_name, lon_name, lat_vals[lat_idx], lon_vals[lon_idx]


def _resolve_atmos_marine_lat(spot_lat: float) -> float:
    """Desplaza spots costeros hacia la celda marina 0.25° al norte (>= 43.75° N)."""
    if spot_lat < ATMOS_MARINE_MIN_LAT:
        north_grid_lat = math.ceil(spot_lat / ATMOS_GRID_STEP_DEG) * ATMOS_GRID_STEP_DEG
        return max(north_grid_lat, ATMOS_MARINE_MIN_LAT)
    return spot_lat


def find_nearest_valid_cell(
    valid_mask: np.ndarray,
    grid_lat: np.ndarray,
    grid_lon: np.ndarray,
    spot_lat: float,
    spot_lon: float,
    *,
    preferred_mask: Optional[np.ndarray] = None,
) -> Optional[tuple[int, int, float, float, bool]]:
    """Localiza la celda válida más cercana al spot dentro del bounding box.

    Si la celda más cercana es ``NaN`` (tierra en malla 0.25°), prioriza mar abierto al
    norte/noroeste (``dlat >= -1e-6`` y ``dlon <= 0.15``), luego norte y finalmente
    cualquier celda válida del bounding box.
    """
    if valid_mask.ndim != 2 or not np.any(valid_mask):
        return None

    cos_lat = math.cos(math.radians(spot_lat))
    dlat = grid_lat[:, None] - spot_lat
    dlon = (grid_lon[None, :] - spot_lon) * cos_lat
    raw_dlon = grid_lon[None, :] - spot_lon
    dist = np.hypot(dlat, dlon)

    effective_mask = (
        valid_mask & preferred_mask
        if preferred_mask is not None and np.any(valid_mask & preferred_mask)
        else valid_mask
    )

    nearest_i, nearest_j = np.unravel_index(int(np.argmin(dist)), dist.shape)
    if bool(effective_mask[nearest_i, nearest_j]):
        return (
            int(nearest_i),
            int(nearest_j),
            round(float(grid_lat[nearest_i]), 4),
            round(float(grid_lon[nearest_j]), 4),
            False,
        )

    # Prioridad: N/NW -> N/NE -> cualquier celda válida del bbox
    tiers = (
        effective_mask & (dlat >= -1e-6) & (raw_dlon <= 0.15),
        effective_mask & (dlat >= -1e-6),
        effective_mask,
        valid_mask & (dlat >= -1e-6) & (raw_dlon <= 0.15),
        valid_mask & (dlat >= -1e-6),
        valid_mask,
    )
    for tier_mask in tiers:
        ys, xs = np.where(tier_mask)
        if ys.size == 0:
            continue
        best_k = min(
            range(int(ys.size)),
            key=lambda k: (
                float(dist[ys[k], xs[k]]),
                -float(dlat[ys[k], 0]),
                float(raw_dlon[0, xs[k]]),
            ),
        )
        bi, bj = int(ys[best_k]), int(xs[best_k])
        return (
            bi,
            bj,
            round(float(grid_lat[bi]), 4),
            round(float(grid_lon[bj]), 4),
            True,
        )
    return None


def _to_utc_datetime(raw: Any) -> Optional[datetime]:
    if raw is None:
        return None
    if isinstance(raw, np.datetime64):
        if np.isnat(raw):
            return None
        epoch_s = int(np.datetime64(raw, "s").astype(np.int64))
        return datetime.fromtimestamp(epoch_s, tz=timezone.utc)
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc) if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    if hasattr(raw, "year") and hasattr(raw, "month") and hasattr(raw, "day"):
        return datetime(
            int(raw.year),
            int(raw.month),
            int(raw.day),
            int(getattr(raw, "hour", 0) or 0),
            int(getattr(raw, "minute", 0) or 0),
            int(getattr(raw, "second", 0) or 0),
            tzinfo=timezone.utc,
        )
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
        return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _to_timedelta(raw: Any) -> Optional[timedelta]:
    if raw is None:
        return None
    if isinstance(raw, np.timedelta64):
        if np.isnat(raw):
            return None
        secs = int(np.timedelta64(raw, "s").astype(np.int64))
        return timedelta(seconds=secs)
    if isinstance(raw, timedelta):
        return raw
    val = _safe_float(raw)
    if val is not None:
        return timedelta(hours=val)
    return None


def _iter_time_slices(
    da: Any,
    lat_name: str,
    lon_name: str,
) -> list[tuple[datetime, np.ndarray]]:
    """Extrae pares ``(valid_dt_utc, array_2d)`` para cada instante contenido en un DataArray."""
    extra_dims = [dim for dim in da.dims if dim not in (lat_name, lon_name)]
    time_dim = next((d for d in ("valid_time", "step", "time") if d in extra_dims), None)

    def _squeeze_other_dims(sub_da: Any) -> Any:
        others = {dim: 0 for dim in sub_da.dims if dim not in (lat_name, lon_name)}
        return sub_da.isel(others) if others else sub_da

    def _extract_valid_dt(obj: Any, idx_val: Any = None) -> Optional[datetime]:
        if "valid_time" in obj.coords:
            vt_vals = obj["valid_time"].values
            if np.ndim(vt_vals) == 0:
                vt_raw = vt_vals if isinstance(vt_vals, np.datetime64) or getattr(np.asarray(vt_vals), "dtype", None) and np.issubdtype(np.asarray(vt_vals).dtype, np.datetime64) else (vt_vals.item() if hasattr(vt_vals, "item") else vt_vals)
                dt = _to_utc_datetime(vt_raw)
                if dt is not None:
                    return dt
        base_dt: Optional[datetime] = None
        if "time" in obj.coords:
            t_vals = obj["time"].values
            if np.ndim(t_vals) == 0:
                t_raw = t_vals if isinstance(t_vals, np.datetime64) or np.issubdtype(np.asarray(t_vals).dtype, np.datetime64) else (t_vals.item() if hasattr(t_vals, "item") else t_vals)
                base_dt = _to_utc_datetime(t_raw)
        step_td: Optional[timedelta] = None
        if "step" in obj.coords:
            s_vals = obj["step"].values
            if np.ndim(s_vals) == 0:
                s_raw = s_vals if isinstance(s_vals, np.timedelta64) or np.issubdtype(np.asarray(s_vals).dtype, np.timedelta64) else (s_vals.item() if hasattr(s_vals, "item") else s_vals)
                step_td = _to_timedelta(s_raw)
        if base_dt is not None and step_td is not None:
            return base_dt + step_td
        if base_dt is not None:
            return base_dt
        return _to_utc_datetime(idx_val)

    slices: list[tuple[datetime, np.ndarray]] = []
    if time_dim is None:
        sub_da = _squeeze_other_dims(da).transpose(lat_name, lon_name)
        dt = _extract_valid_dt(sub_da)
        if dt is not None:
            slices.append((dt, np.asarray(sub_da.values, dtype=np.float64)))
        return slices

    coord_vals = da[time_dim].values if time_dim in da.coords else range(da.sizes[time_dim])
    for idx in range(da.sizes[time_dim]):
        sub_da = da.isel({time_dim: idx})
        sub_da = _squeeze_other_dims(sub_da).transpose(lat_name, lon_name)
        raw_coord = coord_vals[idx] if idx < len(coord_vals) else None
        dt = _extract_valid_dt(sub_da, idx_val=raw_coord)
        if dt is None:
            continue
        slices.append((dt, np.asarray(sub_da.values, dtype=np.float64)))
    return slices


def extract_grib_series_from_datasets(
    datasets: list[Any],
    spots: list[Spot],
    *,
    stream: str,
    min_lat: float = BBOX_MIN_LAT,
    max_lat: float = BBOX_MAX_LAT,
    min_lon: float = BBOX_MIN_LON,
    max_lon: float = BBOX_MAX_LON,
) -> tuple[dict[str, dict[str, dict[str, float]]], dict[str, tuple[float, float]]]:
    """Extrae series UTC ``{spot_id: {iso_utc: {...}}}`` desde datasets cfgrib/xarray."""
    # Agrupamos campos 2D por instante UTC
    fields_by_time: dict[str, dict[str, np.ndarray]] = {}
    units_by_param: dict[str, str] = {}
    grid_lat: Optional[np.ndarray] = None
    grid_lon: Optional[np.ndarray] = None

    for ds in datasets:
        sliced = slice_dataset_to_bbox(
            ds,
            min_lat=min_lat,
            max_lat=max_lat,
            min_lon=min_lon,
            max_lon=max_lon,
        )
        if sliced is None:
            continue
        sub_ds, lat_name, lon_name, sub_lats, sub_lons = sliced
        if grid_lat is None or grid_lon is None:
            grid_lat = sub_lats
            grid_lon = sub_lons

        for var_name in sub_ds.data_vars:
            da = sub_ds[var_name]
            canonical = _canonical_param_key(str(var_name), da, stream=stream)
            if canonical is None:
                continue
            if lat_name not in da.dims or lon_name not in da.dims:
                continue
            attrs = getattr(da, "attrs", None) or {}
            unit_str = str(attrs.get("GRIB_units") or attrs.get("units") or "").strip()
            if unit_str and canonical not in units_by_param:
                units_by_param[canonical] = unit_str
            for valid_dt, arr_2d in _iter_time_slices(da, lat_name, lon_name):
                if arr_2d.shape != (sub_lats.size, sub_lons.size):
                    continue
                if grid_lat is not None and arr_2d.shape != (grid_lat.size, grid_lon.size):
                    continue
                utc_key = valid_dt.strftime("%Y-%m-%dT%H:00Z")
                bucket = fields_by_time.setdefault(utc_key, {})
                if canonical not in bucket:
                    bucket[canonical] = arr_2d

    per_spot: dict[str, dict[str, dict[str, float]]] = {s.id: {} for s in spots}
    resolved_coords: dict[str, tuple[float, float]] = {}

    if not fields_by_time or grid_lat is None or grid_lon is None:
        return per_spot, resolved_coords

    if stream == "wave":
        valid_mask = np.zeros((grid_lat.size, grid_lon.size), dtype=bool)
        preferred_mask = np.zeros((grid_lat.size, grid_lon.size), dtype=bool)
        for bucket in fields_by_time.values():
            swh_arr = bucket.get("swh")
            if swh_arr is None:
                continue
            swh_ok = np.isfinite(swh_arr) & (swh_arr >= 0.0) & (swh_arr < 30.0)
            valid_mask |= swh_ok
            per_arr = bucket.get("pp1d") if "pp1d" in bucket else bucket.get("mwp")
            dir_arr = bucket.get("mwd")
            if per_arr is not None and dir_arr is not None:
                per_ok = np.isfinite(per_arr) & (per_arr > 0.0) & (per_arr < 40.0)
                dir_ok = np.isfinite(dir_arr)
                preferred_mask |= swh_ok & per_ok & dir_ok
            else:
                preferred_mask |= swh_ok

        spot_cells: dict[str, tuple[int, int]] = {}
        for spot in spots:
            picked = find_nearest_valid_cell(
                valid_mask,
                grid_lat,
                grid_lon,
                spot.lat,
                spot.lon,
                preferred_mask=preferred_mask,
            )
            if picked is None:
                continue
            bi, bj, rlat, rlon, _shifted = picked
            spot_cells[spot.id] = (bi, bj)
            resolved_coords[spot.id] = (rlat, rlon)

        for utc_key in sorted(fields_by_time.keys()):
            bucket = fields_by_time[utc_key]
            swh_arr = bucket.get("swh")
            pp1d_arr = bucket.get("pp1d")
            mwp_arr = bucket.get("mwp")
            mwd_arr = bucket.get("mwd")
            for spot in spots:
                cell = spot_cells.get(spot.id)
                if cell is None:
                    continue
                bi, bj = cell
                entry: dict[str, float] = {}
                if swh_arr is not None:
                    hs = _safe_float(swh_arr[bi, bj])
                    if hs is not None and 0.0 <= hs < 30.0:
                        entry["waveHeight"] = round(hs, 2)
                period_val: Optional[float] = None
                if pp1d_arr is not None:
                    cand = _safe_float(pp1d_arr[bi, bj])
                    if cand is not None and 0.0 < cand < 40.0:
                        period_val = cand
                if period_val is None and mwp_arr is not None:
                    cand = _safe_float(mwp_arr[bi, bj])
                    if cand is not None and 0.0 < cand < 40.0:
                        period_val = cand
                if period_val is not None:
                    entry["wavePeriod"] = round(period_val, 1)
                if mwd_arr is not None:
                    wd = _safe_float(mwd_arr[bi, bj])
                    if wd is not None:
                        entry["waveDirection"] = _normalize_degrees(wd)
                if entry:
                    per_spot[spot.id][utc_key] = entry
        return per_spot, resolved_coords

    # Stream atmosférico (oper): evitar celdas terrestres costeras (<= 43.50° N) en malla 0.25°
    valid_mask = np.zeros((grid_lat.size, grid_lon.size), dtype=bool)
    for bucket in fields_by_time.values():
        u_arr = bucket.get("u10")
        v_arr = bucket.get("v10")
        msl_arr = bucket.get("msl")
        if u_arr is not None and v_arr is not None:
            valid_mask |= np.isfinite(u_arr) & np.isfinite(v_arr)
        elif msl_arr is not None:
            valid_mask |= np.isfinite(msl_arr)

    marine_lat_mask = np.broadcast_to(
        (grid_lat >= ATMOS_MARINE_MIN_LAT - 1e-6)[:, None],
        valid_mask.shape,
    )
    spot_cells = {}
    for spot in spots:
        target_lat = _resolve_atmos_marine_lat(spot.lat)
        picked = find_nearest_valid_cell(
            valid_mask,
            grid_lat,
            grid_lon,
            target_lat,
            spot.lon,
            preferred_mask=marine_lat_mask,
        )
        if picked is None:
            continue
        bi, bj, rlat, rlon, _shifted = picked
        spot_cells[spot.id] = (bi, bj)
        resolved_coords[spot.id] = (rlat, rlon)

    tp_unit = units_by_param.get("tp", "m")
    tcc_unit = units_by_param.get("tcc", "")

    for utc_key in sorted(fields_by_time.keys()):
        bucket = fields_by_time[utc_key]
        u_arr = bucket.get("u10")
        v_arr = bucket.get("v10")
        gust_arr = bucket.get("gust")
        msl_arr = bucket.get("msl")
        t2m_arr = bucket.get("t2m")
        tp_arr = bucket.get("tp")
        tcc_arr = bucket.get("tcc")
        for spot in spots:
            cell = spot_cells.get(spot.id)
            if cell is None:
                continue
            bi, bj = cell
            entry = {}
            u_val = _safe_float(u_arr[bi, bj]) if u_arr is not None else None
            v_val = _safe_float(v_arr[bi, bj]) if v_arr is not None else None
            if u_val is not None and v_val is not None:
                ws, wd = uv_to_wind_speed_direction(u_val, v_val)
                entry["windSpeed"] = ws
                entry["windDirection"] = wd
                raw_gust = _safe_float(gust_arr[bi, bj]) if gust_arr is not None else None
                entry["windGust"] = estimate_gust_kmh(ws, raw_gust)
            elif gust_arr is not None:
                raw_gust = _safe_float(gust_arr[bi, bj])
                if raw_gust is not None and raw_gust > 0.0:
                    entry["windGust"] = round(raw_gust * 3.6, 1)

            if msl_arr is not None:
                hpa = pressure_pa_to_hpa(msl_arr[bi, bj])
                if hpa is not None:
                    entry["pressure"] = hpa

            if t2m_arr is not None:
                temp_c = kelvin_to_celsius(t2m_arr[bi, bj])
                if temp_c is not None:
                    entry["airTemp"] = temp_c

            if tp_arr is not None:
                tp_mm = _precip_to_mm(tp_arr[bi, bj], tp_unit)
                if tp_mm is not None:
                    entry["tpAccumMm"] = tp_mm

            if tcc_arr is not None:
                cloud_pct = _cloud_to_pct(tcc_arr[bi, bj], tcc_unit)
                if cloud_pct is not None:
                    entry["cloudCover"] = float(cloud_pct)

            if entry:
                per_spot[spot.id][utc_key] = entry

    return per_spot, resolved_coords


def deaccumulate_ecmwf_precip(
    utc_series: dict[str, dict[str, float]],
    *,
    run_dt: Optional[datetime] = None,
) -> dict[str, dict[str, float]]:
    """Convierte ``tpAccumMm`` (acumulado desde paso 0) en ``precipitationMm`` por tramo 3h."""
    if not utc_series:
        return {}
    parsed: list[tuple[datetime, str, dict[str, float]]] = []
    for key, entry in utc_series.items():
        dt = _to_utc_datetime(key)
        if dt is not None and entry:
            parsed.append((dt, key, dict(entry)))
    parsed.sort(key=lambda item: item[0])

    prev_dt: Optional[datetime] = None
    prev_acc: Optional[float] = None
    out: dict[str, dict[str, float]] = {}

    for dt, key, entry in parsed:
        acc = entry.pop("tpAccumMm", None)
        if acc is not None:
            acc_val = max(0.0, float(acc))
            if prev_dt is None or prev_acc is None:
                if run_dt is not None:
                    step_h = (dt - run_dt).total_seconds() / 3600.0
                    if abs(step_h) < 0.5:
                        entry["precipitationMm"] = 0.0
                    elif 0.5 <= step_h <= 3.5:
                        entry["precipitationMm"] = round(acc_val, 2)
                elif acc_val == 0.0:
                    entry["precipitationMm"] = 0.0
            else:
                gap_h = (dt - prev_dt).total_seconds() / 3600.0
                if 0.0 < gap_h <= 6.5:
                    delta = max(0.0, acc_val - prev_acc)
                    precip_3h = delta if gap_h <= 3.5 else delta * (SLOT_STEP_HOURS / gap_h)
                    entry["precipitationMm"] = round(max(0.0, precip_3h), 2)
            prev_dt = dt
            prev_acc = acc_val
        out[key] = entry

    return out


def _extract_from_grib_file(
    grib_path: Path,
    spots: list[Spot],
    *,
    stream: str,
) -> tuple[dict[str, dict[str, dict[str, float]]], dict[str, tuple[float, float]]]:
    import cfgrib  # type: ignore[import-untyped]

    datasets = cfgrib.open_datasets(
        str(grib_path),
        backend_kwargs={"indexpath": ""},
    )
    try:
        return extract_grib_series_from_datasets(datasets, spots, stream=stream)
    finally:
        for ds in datasets:
            try:
                ds.close()
            except Exception:
                pass


def _lerp_angle_deg(a0: float, a1: float, frac: float) -> float:
    delta = ((a1 - a0 + 180.0) % 360.0) - 180.0
    return _normalize_degrees(a0 + delta * frac)


def _format_scalar_metric(key: str, val: float) -> float | int:
    if key == "cloudCover":
        return int(round(max(0.0, min(100.0, val))))
    if key == "precipitationMm":
        return round(max(0.0, val), 2)
    if key == "waveHeight":
        return round(val, 2)
    return round(val, 1)


def _interpolate_entry_pair(
    left: dict[str, float],
    right: dict[str, float],
    frac: float,
) -> dict[str, float]:
    out: dict[str, float] = {}
    for key in _SCALAR_INTERP_KEYS:
        if key in left and key in right:
            val = left[key] + (right[key] - left[key]) * frac
            out[key] = _format_scalar_metric(key, val)
    for key in _ANGLE_INTERP_KEYS:
        if key in left and key in right:
            out[key] = _lerp_angle_deg(left[key], right[key], frac)
    if "windSpeed" in out and "windGust" in out and out["windGust"] < out["windSpeed"]:
        out["windGust"] = out["windSpeed"]
    return out


def interpolate_series_to_3h(
    utc_series: dict[str, dict[str, float]],
    *,
    max_gap_hours: int = 6,
) -> dict[str, dict[str, float]]:
    """Interpola linealmente (y circularmente para direcciones) huecos de hasta 6h a pasos de 3h."""
    if not utc_series:
        return {}

    parsed: list[tuple[datetime, dict[str, float]]] = []
    for key, entry in utc_series.items():
        dt = _to_utc_datetime(key)
        if dt is not None and entry:
            parsed.append((dt, dict(entry)))
    parsed.sort(key=lambda item: item[0])

    out: dict[str, dict[str, float]] = {}
    for idx, (dt, entry) in enumerate(parsed):
        out[dt.strftime("%Y-%m-%dT%H:00Z")] = dict(entry)
        if idx + 1 >= len(parsed):
            continue
        next_dt, next_entry = parsed[idx + 1]
        gap_hours = (next_dt - dt).total_seconds() / 3600.0
        if gap_hours <= 3.0 or gap_hours > float(max_gap_hours):
            continue
        step_dt = dt + timedelta(hours=3)
        while step_dt < next_dt - timedelta(minutes=1):
            frac = (step_dt - dt).total_seconds() / (next_dt - dt).total_seconds()
            interp = _interpolate_entry_pair(entry, next_entry, frac)
            step_key = step_dt.strftime("%Y-%m-%dT%H:00Z")
            if interp and step_key not in out:
                out[step_key] = interp
            step_dt += timedelta(hours=3)
    return dict(sorted(out.items()))


def _sample_utc_series_at(
    sorted_points: list[tuple[datetime, dict[str, float]]],
    target_utc: datetime,
    *,
    max_gap_hours: float = 6.0,
    edge_snap_hours: float = 1.0,
) -> dict[str, float]:
    """Obtiene valores en ``target_utc`` interpolando por campo entre vecinos o ajustando en borde."""
    if not sorted_points:
        return {}

    target_ts = target_utc.timestamp()
    timestamps = [dt.timestamp() for dt, _ in sorted_points]
    result: dict[str, float] = {}

    for key in _METRIC_KEYS:
        left: Optional[tuple[float, float]] = None
        right: Optional[tuple[float, float]] = None
        exact: Optional[float] = None
        for ts, (_dt, entry) in zip(timestamps, sorted_points):
            if key not in entry:
                continue
            val = float(entry[key])
            if abs(ts - target_ts) < 60.0:
                exact = val
                break
            if ts < target_ts:
                left = (ts, val)
            elif ts > target_ts and right is None:
                right = (ts, val)
                break

        if exact is not None:
            result[key] = _format_scalar_metric(key, exact)
            continue

        if left is not None and right is not None:
            gap_h = (right[0] - left[0]) / 3600.0
            if gap_h <= max_gap_hours + 1e-6:
                frac = (target_ts - left[0]) / (right[0] - left[0])
                if key in _ANGLE_INTERP_KEYS:
                    result[key] = _lerp_angle_deg(left[1], right[1], frac)
                else:
                    result[key] = _format_scalar_metric(key, left[1] + (right[1] - left[1]) * frac)
                continue

        # Borde inicial/final: tolerancia breve para alinear 00Z con 01:00 CET / 02:00 CEST
        if right is not None and (right[0] - target_ts) / 3600.0 <= edge_snap_hours + 1e-6:
            result[key] = _format_scalar_metric(key, right[1])
        elif left is not None and (target_ts - left[0]) / 3600.0 <= edge_snap_hours + 1e-6:
            result[key] = _format_scalar_metric(key, left[1])

    if "windSpeed" in result and "windGust" in result and result["windGust"] < result["windSpeed"]:
        result["windGust"] = result["windSpeed"]
    return result


def build_ecmwf_three_hour_slots(
    atmos_utc: dict[str, dict[str, float]],
    wave_utc: dict[str, dict[str, float]],
    *,
    reference_now_madrid: Optional[datetime] = None,
    horizon_hours: int = ECMWF_HORIZON_HOURS,
) -> tuple[dict[int, dict[str, Any]], Optional[str]]:
    """Convierte las series UTC de IFS/WAM en slots de 3h alineados a ``Europe/Madrid``."""
    if not atmos_utc and not wave_utc:
        return {}, None

    atmos_points = sorted(
        ((dt, entry) for k, entry in atmos_utc.items() if (dt := _to_utc_datetime(k)) is not None),
        key=lambda item: item[0],
    )
    wave_points = sorted(
        ((dt, entry) for k, entry in wave_utc.items() if (dt := _to_utc_datetime(k)) is not None),
        key=lambda item: item[0],
    )
    all_dts = [dt for dt, _ in atmos_points] + [dt for dt, _ in wave_points]
    if not all_dts:
        return {}, None

    now_local = reference_now_madrid or datetime.now(MADRID_TZ)
    today_date = now_local.date()
    today_00_utc = datetime(today_date.year, today_date.month, today_date.day, 0, 0, tzinfo=MADRID_TZ).astimezone(
        timezone.utc
    )
    window_end_utc = today_00_utc + timedelta(hours=horizon_hours + 2)
    has_today = any((today_00_utc - timedelta(hours=2)) <= dt <= window_end_utc for dt in all_dts)

    if has_today:
        start_date = today_date
    else:
        earliest_local = min(all_dts).astimezone(MADRID_TZ)
        start_date = earliest_local.date()

    first_date_key = start_date.strftime("%Y-%m-%d")
    max_slot_index = horizon_hours // SLOT_STEP_HOURS
    slots: dict[int, dict[str, Any]] = {}

    for slot_index in range(max_slot_index + 1):
        day_index = slot_index // 8
        hour = (slot_index % 8) * SLOT_STEP_HOURS
        slot_date = start_date + timedelta(days=day_index)
        target_local = datetime(slot_date.year, slot_date.month, slot_date.day, hour, 0, tzinfo=MADRID_TZ)
        target_utc = target_local.astimezone(timezone.utc)

        atmos_vals = _sample_utc_series_at(atmos_points, target_utc)
        wave_vals = _sample_utc_series_at(wave_points, target_utc)
        merged_vals = {**atmos_vals, **wave_vals}
        if not merged_vals:
            continue

        slot_data: dict[str, Any] = {
            "index": slot_index,
            "dayIndex": day_index,
            "dateKey": slot_date.strftime("%Y-%m-%d"),
            "hour": hour,
            "hoursFromStart": slot_index * SLOT_STEP_HOURS,
        }
        slot_data.update(merged_vals)
        slots[slot_index] = slot_data

    return slots, first_date_key


def _parse_sources(explicit: Optional[tuple[str, ...] | list[str]]) -> tuple[str, ...]:
    if explicit is not None:
        cleaned = tuple(s.strip().lower() for s in explicit if s and s.strip())
        return cleaned or DEFAULT_SOURCES
    raw_env = os.getenv("ECMWF_OPENDATA_SOURCE", "").strip()
    if not raw_env:
        return DEFAULT_SOURCES
    if "," in raw_env:
        parsed = tuple(s.strip().lower() for s in raw_env.split(",") if s.strip())
        return parsed or DEFAULT_SOURCES
    primary = raw_env.lower()
    ordered = [primary] + [m for m in DEFAULT_SOURCES if m != primary]
    return tuple(ordered)


def _chunk_list(items: list[int], size: int) -> list[list[int]]:
    step = max(1, size)
    return [items[i : i + step] for i in range(0, len(items), step)]


def _normalize_run_datetime(raw: Any) -> Optional[datetime]:
    dt = _to_utc_datetime(raw)
    if dt is None:
        return None
    snapped_hour = 12 if dt.hour >= 12 else 0
    return dt.replace(hour=snapped_hour, minute=0, second=0, microsecond=0)


def _candidate_runs(latest_hint: Optional[datetime], now_utc: datetime) -> list[datetime]:
    if latest_hint is not None:
        base = latest_hint
    else:
        snapped_hour = 12 if now_utc.hour >= 12 else 0
        base = now_utc.replace(hour=snapped_hour, minute=0, second=0, microsecond=0)
    runs: list[datetime] = []
    for hours_back in (0, 12, 24):
        cand = base - timedelta(hours=hours_back)
        if cand not in runs:
            runs.append(cand)
    return runs


def _merge_spot_series(
    target: dict[str, dict[str, dict[str, float]]],
    incoming: dict[str, dict[str, dict[str, float]]],
    coords_target: dict[str, tuple[float, float]],
    coords_incoming: dict[str, tuple[float, float]],
) -> None:
    for sid, series in incoming.items():
        if not series:
            continue
        dest = target.setdefault(sid, {})
        for utc_key, vals in series.items():
            if not vals:
                continue
            existing = dest.setdefault(utc_key, {})
            for k, v in vals.items():
                existing.setdefault(k, v)
    for sid, pair in coords_incoming.items():
        coords_target.setdefault(sid, pair)


class EcmwfOpenDataConnector(BaseConnector):
    """Conector global ECMWF Open Data (IFS 0.25° + WAM 0.25°, 1 pasada compartida por ciclo)."""

    name: str = "ecmwf_opendata"
    display_name: str = "ECMWF Open Data"
    priority: int = 40
    max_horizon_hours: Optional[int] = ECMWF_HORIZON_HOURS

    def __init__(
        self,
        *,
        sources: Optional[tuple[str, ...] | list[str]] = None,
        timeout_seconds: float = 30.0,
        cache_ttl_s: float = 10 * 60,
        temp_dir: Optional[str | Path] = None,
        client_factory: Optional[Callable[[str], Any]] = None,
        reference_now_madrid: Optional[datetime] = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
    ) -> None:
        self.sources = _parse_sources(sources)
        self.timeout_seconds = timeout_seconds
        self._cache_ttl_s = cache_ttl_s
        env_temp = os.getenv("ECMWF_TEMP_DIR", "").strip()
        resolved_temp = temp_dir if temp_dir is not None else (env_temp or None)
        self.temp_dir: Optional[Path] = Path(resolved_temp) if resolved_temp else None
        self._client_factory = client_factory
        self._reference_now_madrid = reference_now_madrid
        self.chunk_size = max(1, chunk_size)

        self._cycle_lock = asyncio.Lock()
        self._cycle_cache: Optional[tuple[float, dict[str, dict[str, Any]]]] = None
        self._stack_missing_logged = False

    def _now_madrid(self) -> datetime:
        return self._reference_now_madrid or datetime.now(MADRID_TZ)

    def begin_cycle(self) -> None:
        """Limpia la caché del ciclo para forzar una única descarga fresca en refresh_all_spots."""
        self._cycle_cache = None
        self._stack_missing_logged = False

    def end_cycle(self) -> None:
        """Libera la caché en memoria al finalizar refresh_all_spots."""
        self._cycle_cache = None

    def _create_client(self, mirror: str) -> Any:
        if self._client_factory is not None:
            return self._client_factory(mirror)
        from ecmwf.opendata import Client  # type: ignore[import-untyped]

        kwargs: dict[str, Any] = {
            "source": mirror,
            "model": "ifs",
            "resol": "0p25",
        }
        try:
            sig = inspect.signature(Client.__init__)
            if "timeout" in sig.parameters:
                kwargs["timeout"] = self.timeout_seconds
            if "maximum_retries" in sig.parameters:
                kwargs["maximum_retries"] = 2
            if "retry_after" in sig.parameters:
                kwargs["retry_after"] = 5
        except (TypeError, ValueError):
            pass
        return Client(**kwargs)

    def _retrieve_chunk_sync(
        self,
        client: Any,
        *,
        run_dt: datetime,
        stream: str,
        steps: list[int],
        param_options: list[list[str]],
        target_spots: list[Spot],
    ) -> tuple[dict[str, dict[str, dict[str, float]]], dict[str, tuple[float, float]]]:
        if self.temp_dir is not None:
            self.temp_dir.mkdir(parents=True, exist_ok=True)

        last_err: Optional[Exception] = None
        for params in param_options:
            with tempfile.TemporaryDirectory(
                prefix="mareas_ecmwf_",
                dir=str(self.temp_dir) if self.temp_dir is not None else None,
            ) as tmp_dir:
                grib_path = Path(tmp_dir) / f"ecmwf_{stream}_{steps[0]}_{steps[-1]}.grib2"
                request: dict[str, Any] = {
                    "date": run_dt.strftime("%Y-%m-%d"),
                    "time": run_dt.hour,
                    "type": "fc",
                    "stream": stream,
                    "step": steps if len(steps) > 1 else steps[0],
                    "param": params,
                    "target": str(grib_path),
                }
                try:
                    client.retrieve(**request)
                    if not grib_path.exists() or grib_path.stat().st_size == 0:
                        raise RuntimeError(f"ECMWF generó fichero vacío para {stream} pasos {steps}")
                    return _extract_from_grib_file(grib_path, target_spots, stream=stream)
                except Exception as exc:
                    last_err = exc
                    logger.debug(
                        "ECMWF retrieve falló (stream=%s run=%s steps=%s..%s params=%s): %s",
                        stream,
                        run_dt.strftime("%Y-%m-%dT%HZ"),
                        steps[0],
                        steps[-1],
                        params,
                        exc,
                    )
        if last_err is not None:
            raise last_err
        return {}, {}

    def _fetch_stream_with_fallback_sync(
        self,
        *,
        stream: str,
        step_groups: list[tuple[list[int], list[list[str]]]],
        target_spots: list[Spot],
        preferred_mirror: Optional[str] = None,
        preferred_run: Optional[datetime] = None,
    ) -> tuple[Optional[str], Optional[datetime], dict[str, dict[str, dict[str, float]]], dict[str, tuple[float, float]]]:
        now_utc = self._now_madrid().astimezone(timezone.utc)
        mirrors = list(self.sources)
        if preferred_mirror and preferred_mirror in mirrors:
            mirrors.remove(preferred_mirror)
            mirrors.insert(0, preferred_mirror)

        for mirror in mirrors:
            try:
                client = self._create_client(mirror)
            except Exception as exc:
                logger.warning("No se pudo inicializar cliente ECMWF mirror='%s': %s", mirror, exc)
                continue

            latest_hint = preferred_run
            if latest_hint is None:
                try:
                    raw_latest = client.latest(stream=stream, type="fc", step=ECMWF_HORIZON_HOURS)
                    latest_hint = _normalize_run_datetime(raw_latest)
                except Exception as exc:
                    logger.debug("ECMWF latest() falló en mirror='%s' stream='%s': %s", mirror, stream, exc)

            runs = _candidate_runs(latest_hint, now_utc)
            if preferred_run is not None and preferred_run in runs:
                runs.remove(preferred_run)
                runs.insert(0, preferred_run)

            for run_dt in runs:
                series_all: dict[str, dict[str, dict[str, float]]] = {s.id: {} for s in target_spots}
                coords_all: dict[str, tuple[float, float]] = {}
                chunks_ok = 0

                for idx, (steps, param_options) in enumerate(step_groups):
                    try:
                        chunk_series, chunk_coords = self._retrieve_chunk_sync(
                            client,
                            run_dt=run_dt,
                            stream=stream,
                            steps=steps,
                            param_options=param_options,
                            target_spots=target_spots,
                        )
                    except Exception as exc:
                        if idx == 0:
                            logger.info(
                                "ECMWF mirror='%s' stream='%s' run=%s no disponible (%s); probando respaldo.",
                                mirror,
                                stream,
                                run_dt.strftime("%Y-%m-%dT%HZ"),
                                exc,
                            )
                            break
                        logger.warning(
                            "ECMWF chunk %s..%s falló (mirror=%s stream=%s run=%s): %s",
                            steps[0],
                            steps[-1],
                            mirror,
                            stream,
                            run_dt.strftime("%Y-%m-%dT%HZ"),
                            exc,
                        )
                        continue

                    if any(chunk_series.values()):
                        _merge_spot_series(series_all, chunk_series, coords_all, chunk_coords)
                        chunks_ok += 1

                if chunks_ok > 0 and any(series_all.values()):
                    logger.info(
                        "ECMWF Open Data (%s): mirror='%s' run=%s chunks_ok=%d/%d",
                        stream,
                        mirror,
                        run_dt.strftime("%Y-%m-%dT%HZ"),
                        chunks_ok,
                        len(step_groups),
                    )
                    return mirror, run_dt, series_all, coords_all

        return None, None, {}, {}

    def _load_cycle_data_sync(self, extra_spot: Optional[Spot] = None) -> dict[str, dict[str, Any]]:
        target_spots = list(SPOTS)
        if extra_spot is not None and all(s.id != extra_spot.id for s in target_spots):
            target_spots.append(extra_spot)

        # Grupos separados para evitar conflictos de stepType/stepRange en cfgrib (especialmente 10fg)
        oper_groups: list[tuple[list[int], list[list[str]]]] = [
            (
                [0],
                [
                    ["10u", "10v", "msl", "2t", "tcc"],
                    ["10u", "10v", "msl", "2t"],
                    ["10u", "10v", "msl"],
                ],
            ),
        ]
        for chunk in _chunk_list(STEPS_3_144_3H, self.chunk_size):
            oper_groups.append(
                (
                    chunk,
                    [
                        ["10u", "10v", "msl", "10fg", "2t", "tp", "tcc"],
                        ["10u", "10v", "msl", "10fg", "2t", "tp"],
                        ["10u", "10v", "msl", "10fg"],
                        ["10u", "10v", "msl", "10fg3"],
                        ["10u", "10v", "msl"],
                    ],
                )
            )
        for chunk in _chunk_list(STEPS_150_240_6H, self.chunk_size):
            oper_groups.append(
                (
                    chunk,
                    [
                        ["10u", "10v", "msl", "10fg", "2t", "tp", "tcc"],
                        ["10u", "10v", "msl", "10fg", "2t", "tp"],
                        ["10u", "10v", "msl", "10fg"],
                        ["10u", "10v", "msl", "10fg6"],
                        ["10u", "10v", "msl"],
                    ],
                )
            )

        wave_groups: list[tuple[list[int], list[list[str]]]] = []
        for chunk in _chunk_list(ALL_WAVE_STEPS, self.chunk_size):
            wave_groups.append(
                (
                    chunk,
                    [
                        ["swh", "pp1d", "mwp", "mwd"],
                        ["swh", "mwp", "mwd"],
                    ],
                )
            )

        oper_mirror, oper_run, oper_series, oper_coords = self._fetch_stream_with_fallback_sync(
            stream="oper",
            step_groups=oper_groups,
            target_spots=target_spots,
        )
        wave_mirror, wave_run, wave_series, wave_coords = self._fetch_stream_with_fallback_sync(
            stream="wave",
            step_groups=wave_groups,
            target_spots=target_spots,
            preferred_mirror=oper_mirror,
            preferred_run=oper_run,
        )

        per_spot: dict[str, dict[str, Any]] = {}
        for spot in target_spots:
            sid = spot.id
            raw_atmos = deaccumulate_ecmwf_precip(oper_series.get(sid) or {}, run_dt=oper_run)
            atmos_interp = interpolate_series_to_3h(raw_atmos)
            wave_interp = interpolate_series_to_3h(wave_series.get(sid) or {})
            per_spot[sid] = {
                "atmosMirror": oper_mirror,
                "atmosRun": oper_run.strftime("%Y-%m-%dT%H:00:00Z") if oper_run else None,
                "atmosCoords": oper_coords.get(sid),
                "atmosUtc": atmos_interp,
                "waveMirror": wave_mirror,
                "waveRun": wave_run.strftime("%Y-%m-%dT%H:00:00Z") if wave_run else None,
                "waveCoords": wave_coords.get(sid),
                "waveUtc": wave_interp,
            }
        return per_spot

    async def fetch_for_spot(self, spot: Spot) -> Optional[ConnectorPayload]:
        """Devuelve la previsión normalizada ECMWF Open Data (0-240h) para un spot."""
        ok, err_detail = is_ecmwf_stack_available()
        if not ok:
            if not self._stack_missing_logged:
                logger.warning(
                    "Stack ECMWF/cfgrib no disponible (%s). Se omite ECMWF Open Data. %s",
                    err_detail,
                    _STACK_INSTALL_HINT,
                )
                self._stack_missing_logged = True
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
                    per_spot = await asyncio.to_thread(self._load_cycle_data_sync, spot)
                    self._cycle_cache = (time.monotonic(), per_spot)
                spot_bundle = self._cycle_cache[1].get(spot.id) if self._cycle_cache else None
        except Exception:
            logger.exception("Error inesperado en EcmwfOpenDataConnector para spot '%s'", spot.id)
            return None

        if not spot_bundle:
            return None

        atmos_utc: dict[str, dict[str, float]] = spot_bundle.get("atmosUtc") or {}
        wave_utc: dict[str, dict[str, float]] = spot_bundle.get("waveUtc") or {}
        if not atmos_utc and not wave_utc:
            return None

        slots, first_date_key = build_ecmwf_three_hour_slots(
            atmos_utc,
            wave_utc,
            reference_now_madrid=self._reference_now_madrid,
            horizon_hours=ECMWF_HORIZON_HOURS,
        )
        if not slots:
            logger.warning("ECMWF Open Data no produjo tramos de 3h válidos para '%s'", spot.id)
            return None

        valid_time_iso = (
            spot_bundle.get("atmosRun")
            or spot_bundle.get("waveRun")
            or (f"{first_date_key}T00:00:00Z" if first_date_key else now_utc.isoformat())
        )

        raw_observations: list[dict[str, Any]] = []
        if atmos_utc:
            coords = spot_bundle.get("atmosCoords")
            raw_observations.append(
                {
                    "source": "ecmwf_ifs",
                    "validTime": str(spot_bundle.get("atmosRun") or valid_time_iso),
                    "payload": {
                        "model": "ifs-0p25-oper",
                        "mirror": spot_bundle.get("atmosMirror"),
                        "run": spot_bundle.get("atmosRun"),
                        "spotId": spot.id,
                        "requestedLat": spot.lat,
                        "requestedLon": spot.lon,
                        "resolvedLat": coords[0] if coords else None,
                        "resolvedLon": coords[1] if coords else None,
                        "seriesUtc": atmos_utc,
                    },
                }
            )
        if wave_utc:
            coords = spot_bundle.get("waveCoords")
            raw_observations.append(
                {
                    "source": "ecmwf_wam",
                    "validTime": str(spot_bundle.get("waveRun") or valid_time_iso),
                    "payload": {
                        "model": "ifs-0p25-wave",
                        "mirror": spot_bundle.get("waveMirror"),
                        "run": spot_bundle.get("waveRun"),
                        "spotId": spot.id,
                        "requestedLat": spot.lat,
                        "requestedLon": spot.lon,
                        "resolvedLat": coords[0] if coords else None,
                        "resolvedLon": coords[1] if coords else None,
                        "seriesUtc": wave_utc,
                    },
                }
            )

        return {
            "source": self.display_name,
            "fetchedAt": fetched_at_ms,
            "validTime": str(valid_time_iso),
            "horizonHours": self.max_horizon_hours,
            "slots": slots,
            "rawObservations": raw_observations,
        }
