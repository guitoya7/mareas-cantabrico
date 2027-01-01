"""Conector global directo NOAA GFS 0.25° + GFS-Wave (0-384h / 16 días) vía NOMADS GRIB Filter."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx
import numpy as np

from server.connectors.base import BaseConnector, ConnectorPayload
from server.models import Spot
from server.spots import SPOTS

logger = logging.getLogger("mareas.connectors.noaa_gfs")

MADRID_TZ = ZoneInfo("Europe/Madrid")
NOAA_HORIZON_HOURS = 384  # 16 días
SLOT_STEP_HOURS = 3

DEFAULT_GFS_FILTER_URL = "https://nomads.ncep.noaa.gov/cgi-bin/filter_gfs_0p25.pl"
DEFAULT_GFSWAVE_FILTER_URL = "https://nomads.ncep.noaa.gov/cgi-bin/filter_gfswave.pl"

# Recorte obligatorio en servidor (Cantábrico occidental) — NUNCA bajar ficheros globales
NOMADS_LEFT_LON = -8.2
NOMADS_RIGHT_LON = -5.8
NOMADS_TOP_LAT = 44.3
NOMADS_BOTTOM_LAT = 43.1

# En malla atmosférica 0.25°, <= 43.50° N cae en tierra firme en la costa cantábrica
ATMOS_GRID_STEP_DEG = 0.25
ATMOS_MARINE_MIN_LAT = 43.75

# Validación defensiva de tamaño para un recorte de 2.4° x 1.2° (habitualmente ~0.6-2 KB)
MAX_SUBREGION_BYTES = 250_000
VALID_POINT_BBOX = (42.5, 45.0, -9.0, -5.0)  # min_lat, max_lat, min_lon, max_lon

# Mallas globales GFS-Wave que cubren Cantábrico (atlocn.0p16 no cubre -8.2°..-5.8°)
DEFAULT_WAVE_GRIDS: tuple[str, ...] = ("global.0p16", "global.0p25")

# Pasos: 3h hasta 240h (f000..f240) + 6h de 246h a 384h (f246..f384)
NOAA_FORECAST_STEPS: list[int] = list(range(0, 241, 3)) + list(range(246, 385, 6))
CONSERVATIVE_GUST_FACTOR = 1.30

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
    "gust": ("gust", "10fg", "fg10", "i10fg"),
    "prmsl": ("prmsl", "msl", "mslet"),
    "t2m": ("2t", "t2m", "tmp"),
    "apcp": ("apcp", "tp"),
    "tcc": ("tcc", "tcdc", "clct"),
}
_WAVE_VAR_ALIASES: dict[str, tuple[str, ...]] = {
    "htsgw": ("htsgw", "swh", "hs"),
    "perpw": ("perpw", "pp1d", "pwper", "tp", "mwp"),
    "dirpw": ("dirpw", "pwdir", "mwd", "dir"),
}
_VAR_ALIASES: dict[str, tuple[str, ...]] = {**_ATMOS_VAR_ALIASES, **_WAVE_VAR_ALIASES}

_ECCODES_INSTALL_HINT = (
    "Instale la librería nativa ecCodes y dependencias Python:\n"
    "  - Debian/Ubuntu: sudo apt-get update && sudo apt-get install -y libeccodes0\n"
    "  - Python: pip install cfgrib eccodes xarray"
)


def is_eccodes_cfgrib_available() -> tuple[bool, Optional[str]]:
    """Comprueba que ecCodes, cfgrib y xarray están disponibles."""
    try:
        import eccodes  # type: ignore[import-untyped]

        api_fn = getattr(eccodes, "codes_get_api_version", None)
        if callable(api_fn):
            api_fn()
        import cfgrib  # noqa: F401
        import xarray  # noqa: F401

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
    pct = val * 100.0 if u in {"(0 - 1)", "1", "fraction", "0-1"} else val
    return int(round(max(0.0, min(100.0, pct))))


def _normalize_lon_array(lons: np.ndarray) -> np.ndarray:
    arr = np.asarray(lons, dtype=np.float64)
    return ((arr + 180.0) % 360.0) - 180.0


def _detect_lat_lon_names(ds: Any) -> tuple[Optional[str], Optional[str]]:
    lat_name = next((c for c in ("latitude", "lat") if c in ds.coords or c in ds.dims), None)
    lon_name = next((c for c in ("longitude", "lon") if c in ds.coords or c in ds.dims), None)
    return lat_name, lon_name


def _canonical_param_key(var_name: str, da: Any, *, kind: str = "atmos") -> Optional[str]:
    attrs = getattr(da, "attrs", None) or {}
    candidates = (
        str(var_name).strip().lower(),
        str(attrs.get("GRIB_shortName") or "").strip().lower(),
        str(attrs.get("GRIB_cfVarName") or "").strip().lower(),
    )
    level_type = str(attrs.get("GRIB_typeOfLevel") or "").strip().lower()
    aliases_map = _WAVE_VAR_ALIASES if kind == "wave" else _ATMOS_VAR_ALIASES
    for canonical, aliases in aliases_map.items():
        if any(cand and cand in aliases for cand in candidates):
            # Evitar confundir campos de nivel inesperado si se declara typeOfLevel
            if canonical in ("u10", "v10") and level_type and level_type not in ("heightaboveground", "surface"):
                continue
            if canonical == "prmsl" and level_type and level_type not in ("meansea", "meansealevel"):
                continue
            if canonical == "t2m" and level_type and level_type != "heightaboveground":
                continue
            if canonical == "apcp" and level_type and level_type != "surface":
                continue
            if canonical == "tcc" and level_type and level_type not in ("atmosphere", "entireatmosphere", "surface"):
                continue
            return canonical
    return None


def _is_valid_grib_subregion(raw_bytes: bytes) -> bool:
    return (
        len(raw_bytes) >= 16
        and raw_bytes[:4] == b"GRIB"
        and len(raw_bytes) <= MAX_SUBREGION_BYTES
    )


def build_gfs_atmos_url(
    base_url: str,
    run_dt: datetime,
    step_hour: int,
    *,
    left_lon: float = NOMADS_LEFT_LON,
    right_lon: float = NOMADS_RIGHT_LON,
    top_lat: float = NOMADS_TOP_LAT,
    bottom_lat: float = NOMADS_BOTTOM_LAT,
) -> str:
    """Construye la URL NOMADS GRIB Filter recortada para GFS 0.25° atmosférico."""
    date_str = run_dt.strftime("%Y%m%d")
    hh = f"{run_dt.hour:02d}"
    fff = f"{step_hour:03d}"
    params = [
        ("file", f"gfs.t{hh}z.pgrb2.0p25.f{fff}"),
        ("lev_10_m_above_ground", "on"),
        ("lev_2_m_above_ground", "on"),
        ("lev_surface", "on"),
        ("lev_mean_sea_level", "on"),
        ("lev_entire_atmosphere", "on"),
        ("var_UGRD", "on"),
        ("var_VGRD", "on"),
        ("var_GUST", "on"),
        ("var_PRMSL", "on"),
        ("var_TMP", "on"),
        ("var_APCP", "on"),
        ("var_TCDC", "on"),
        ("subregion", ""),
        ("leftlon", f"{left_lon}"),
        ("rightlon", f"{right_lon}"),
        ("toplat", f"{top_lat}"),
        ("bottomlat", f"{bottom_lat}"),
        ("dir", f"/gfs.{date_str}/{hh}/atmos"),
    ]
    return f"{base_url}?{urlencode(params)}"


def build_gfswave_url(
    base_url: str,
    run_dt: datetime,
    step_hour: int,
    grid: str,
    *,
    left_lon: float = NOMADS_LEFT_LON,
    right_lon: float = NOMADS_RIGHT_LON,
    top_lat: float = NOMADS_TOP_LAT,
    bottom_lat: float = NOMADS_BOTTOM_LAT,
) -> str:
    """Construye la URL NOMADS GRIB Filter recortada para GFS-Wave."""
    date_str = run_dt.strftime("%Y%m%d")
    hh = f"{run_dt.hour:02d}"
    fff = f"{step_hour:03d}"
    params = [
        ("file", f"gfswave.t{hh}z.{grid}.f{fff}.grib2"),
        ("lev_surface", "on"),
        ("var_HTSGW", "on"),
        ("var_PERPW", "on"),
        ("var_DIRPW", "on"),
        ("subregion", ""),
        ("leftlon", f"{left_lon}"),
        ("rightlon", f"{right_lon}"),
        ("toplat", f"{top_lat}"),
        ("bottomlat", f"{bottom_lat}"),
        ("dir", f"/gfs.{date_str}/{hh}/wave/gridded"),
    ]
    return f"{base_url}?{urlencode(params)}"


def _build_candidate_runs(now_utc: datetime, max_lookback_hours: int = 48) -> list[datetime]:
    snapped_hour = (now_utc.hour // 6) * 6
    base = now_utc.replace(hour=snapped_hour, minute=0, second=0, microsecond=0)
    return [base - timedelta(hours=h) for h in range(0, max_lookback_hours + 1, 6)]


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
    """Localiza la celda válida más cercana al spot dentro del recorte Cantábrico.

    Si la celda más cercana es ``NaN`` (tierra), prioriza celdas válidas al norte/noroeste.
    """
    if valid_mask.ndim != 2 or not np.any(valid_mask):
        return None

    cos_lat = math.cos(math.radians(spot_lat))
    dlat = grid_lat[:, None] - spot_lat
    raw_dlon = grid_lon[None, :] - spot_lon
    dlon = raw_dlon * cos_lat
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


def extract_nomads_points_from_datasets(
    datasets: list[Any],
    spots: list[Spot],
    *,
    kind: str,
) -> tuple[dict[str, dict[str, float]], dict[str, tuple[float, float]]]:
    """Extrae valores de un único paso GRIB2 recortado por NOMADS para todos los spots."""
    min_lat, max_lat, min_lon, max_lon = VALID_POINT_BBOX
    fields: dict[str, np.ndarray] = {}
    units_by_param: dict[str, str] = {}
    grid_lat: Optional[np.ndarray] = None
    grid_lon: Optional[np.ndarray] = None

    for ds in datasets:
        lat_name, lon_name = _detect_lat_lon_names(ds)
        if lat_name is None or lon_name is None:
            continue
        if lat_name not in ds.dims or lon_name not in ds.dims:
            continue

        lats = np.asarray(ds[lat_name].values, dtype=np.float64)
        lons = _normalize_lon_array(np.asarray(ds[lon_name].values, dtype=np.float64))
        if lats.ndim != 1 or lons.ndim != 1 or lats.size == 0 or lons.size == 0:
            continue

        lat_idx = np.where((lats >= min_lat - 1e-6) & (lats <= max_lat + 1e-6))[0]
        lon_idx = np.where((lons >= min_lon - 1e-6) & (lons <= max_lon + 1e-6))[0]
        if lat_idx.size == 0 or lon_idx.size == 0:
            continue

        sub_ds = ds.isel({lat_name: lat_idx, lon_name: lon_idx})
        sub_lats = lats[lat_idx]
        sub_lons = lons[lon_idx]
        if grid_lat is None or grid_lon is None:
            grid_lat = sub_lats
            grid_lon = sub_lons

        for var_name in sub_ds.data_vars:
            da = sub_ds[var_name]
            canonical = _canonical_param_key(str(var_name), da, kind=kind)
            if canonical is None or canonical in fields:
                continue
            if lat_name not in da.dims or lon_name not in da.dims:
                continue
            extra_isel = {d: 0 for d in da.dims if d not in (lat_name, lon_name)}
            da_2d = da.isel(extra_isel) if extra_isel else da
            arr = np.asarray(da_2d.transpose(lat_name, lon_name).values, dtype=np.float64)
            if arr.shape == (grid_lat.size, grid_lon.size):
                fields[canonical] = arr
                attrs = getattr(da, "attrs", None) or {}
                unit_str = str(attrs.get("GRIB_units") or attrs.get("units") or "").strip()
                if unit_str:
                    units_by_param[canonical] = unit_str

    values_by_spot: dict[str, dict[str, float]] = {}
    coords_by_spot: dict[str, tuple[float, float]] = {}
    if not fields or grid_lat is None or grid_lon is None:
        return values_by_spot, coords_by_spot

    if kind == "wave":
        swh_arr = fields.get("htsgw")
        per_arr = fields.get("perpw")
        dir_arr = fields.get("dirpw")
        if swh_arr is None:
            return values_by_spot, coords_by_spot

        valid_mask = np.isfinite(swh_arr) & (swh_arr >= 0.0) & (swh_arr < 30.0)
        if per_arr is not None and dir_arr is not None:
            preferred_mask = valid_mask & np.isfinite(per_arr) & (per_arr > 0.0) & (per_arr < 40.0) & np.isfinite(dir_arr)
        else:
            preferred_mask = valid_mask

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
            entry: dict[str, float] = {}
            hs = _safe_float(swh_arr[bi, bj])
            if hs is not None and 0.0 <= hs < 30.0:
                entry["waveHeight"] = round(hs, 2)
            if per_arr is not None:
                per = _safe_float(per_arr[bi, bj])
                if per is not None and 0.0 < per < 40.0:
                    entry["wavePeriod"] = round(per, 1)
            if dir_arr is not None:
                wd = _safe_float(dir_arr[bi, bj])
                if wd is not None:
                    entry["waveDirection"] = _normalize_degrees(wd)
            if entry:
                values_by_spot[spot.id] = entry
                coords_by_spot[spot.id] = (rlat, rlon)
        return values_by_spot, coords_by_spot

    # Atmosférico (GFS 0.25°): evitar celdas terrestres costeras (<= 43.50° N)
    u_arr = fields.get("u10")
    v_arr = fields.get("v10")
    gust_arr = fields.get("gust")
    prmsl_arr = fields.get("prmsl")
    t2m_arr = fields.get("t2m")
    apcp_arr = fields.get("apcp")
    tcc_arr = fields.get("tcc")

    apcp_unit = units_by_param.get("apcp", "")
    tcc_unit = units_by_param.get("tcc", "%")

    valid_mask = np.zeros((grid_lat.size, grid_lon.size), dtype=bool)
    if u_arr is not None and v_arr is not None:
        valid_mask |= np.isfinite(u_arr) & np.isfinite(v_arr)
    elif prmsl_arr is not None:
        valid_mask |= np.isfinite(prmsl_arr)
    elif t2m_arr is not None:
        valid_mask |= np.isfinite(t2m_arr)

    marine_lat_mask = np.broadcast_to(
        (grid_lat >= ATMOS_MARINE_MIN_LAT - 1e-6)[:, None],
        valid_mask.shape,
    )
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
        entry = {}
        u_val = _safe_float(u_arr[bi, bj]) if u_arr is not None else None
        v_val = _safe_float(v_arr[bi, bj]) if v_arr is not None else None
        if u_val is not None and v_val is not None:
            ws, wd = uv_to_wind_speed_direction(u_val, v_val)
            entry["windSpeed"] = ws
            entry["windDirection"] = wd
            raw_gust = _safe_float(gust_arr[bi, bj]) if gust_arr is not None else None
            if raw_gust is not None and raw_gust > 0.0:
                entry["windGust"] = round(max(ws, raw_gust * 3.6), 1)
            else:
                entry["windGust"] = round(max(ws, ws * CONSERVATIVE_GUST_FACTOR), 1)
        elif gust_arr is not None:
            raw_gust = _safe_float(gust_arr[bi, bj])
            if raw_gust is not None and raw_gust > 0.0:
                entry["windGust"] = round(raw_gust * 3.6, 1)

        if prmsl_arr is not None:
            hpa = pressure_pa_to_hpa(prmsl_arr[bi, bj])
            if hpa is not None:
                entry["pressure"] = hpa

        if t2m_arr is not None:
            temp_c = kelvin_to_celsius(t2m_arr[bi, bj])
            if temp_c is not None:
                entry["airTemp"] = temp_c

        if apcp_arr is not None:
            apcp_mm = _precip_to_mm(apcp_arr[bi, bj], apcp_unit)
            if apcp_mm is not None:
                entry["precipitationMm"] = round(max(0.0, apcp_mm), 2)

        if tcc_arr is not None:
            cloud_pct = _cloud_to_pct(tcc_arr[bi, bj], tcc_unit)
            if cloud_pct is not None:
                entry["cloudCover"] = float(cloud_pct)

        if entry:
            values_by_spot[spot.id] = entry
            coords_by_spot[spot.id] = (rlat, rlon)
    return values_by_spot, coords_by_spot


def decode_nomads_grib_bytes(
    raw_bytes: bytes,
    spots: list[Spot],
    *,
    kind: str,
    temp_dir: Optional[Path] = None,
) -> tuple[dict[str, dict[str, float]], dict[str, tuple[float, float]]]:
    """Escribe el sub-GRIB2 en un ``TemporaryDirectory``, lo decodifica con cfgrib y lo borra."""
    import cfgrib  # type: ignore[import-untyped]

    if temp_dir is not None:
        Path(temp_dir).mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(
        prefix="mareas_noaa_",
        dir=str(temp_dir) if temp_dir is not None else None,
    ) as tmp_dir:
        grib_path = Path(tmp_dir) / f"nomads_{kind}.grib2"
        grib_path.write_bytes(raw_bytes)
        datasets = cfgrib.open_datasets(
            str(grib_path),
            backend_kwargs={"indexpath": ""},
        )
        try:
            return extract_nomads_points_from_datasets(datasets, spots, kind=kind)
        finally:
            for ds in datasets:
                try:
                    ds.close()
                except Exception:
                    pass


def _to_utc_datetime(raw: Any) -> Optional[datetime]:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc) if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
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
    """Interpola linealmente (y circularmente en direcciones) huecos de 6h a pasos de 3h."""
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
    """Obtiene valores en ``target_utc`` interpolando por campo o ajustando hasta 1h en bordes."""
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

        if right is not None and (right[0] - target_ts) / 3600.0 <= edge_snap_hours + 1e-6:
            result[key] = _format_scalar_metric(key, right[1])
        elif left is not None and (target_ts - left[0]) / 3600.0 <= edge_snap_hours + 1e-6:
            result[key] = _format_scalar_metric(key, left[1])

    if "windSpeed" in result and "windGust" in result and result["windGust"] < result["windSpeed"]:
        result["windGust"] = result["windSpeed"]
    return result


def build_noaa_three_hour_slots(
    atmos_utc: dict[str, dict[str, float]],
    wave_utc: dict[str, dict[str, float]],
    *,
    reference_now_madrid: Optional[datetime] = None,
    horizon_hours: int = NOAA_HORIZON_HOURS,
) -> tuple[dict[int, dict[str, Any]], Optional[str]]:
    """Alinea las series UTC de GFS / GFS-Wave a 128 slots de 3h (0..381h, 16 días) en hora local."""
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

    start_date = today_date if has_today else min(all_dts).astimezone(MADRID_TZ).date()
    first_date_key = start_date.strftime("%Y-%m-%d")

    total_slots = horizon_hours // SLOT_STEP_HOURS  # 128 slots: índices 0..127
    slots: dict[int, dict[str, Any]] = {}

    for slot_index in range(total_slots):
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


class NoaaGfsConnector(BaseConnector):
    """Conector global NOAA GFS 0.25° + GFS-Wave hasta 384h con recorte en servidor NOMADS."""

    name: str = "noaa_gfs"
    display_name: str = "NOAA GFS"
    priority: int = 50
    max_horizon_hours: Optional[int] = NOAA_HORIZON_HOURS

    def __init__(
        self,
        *,
        gfs_filter_url: Optional[str] = None,
        wave_filter_url: Optional[str] = None,
        wave_grids: Optional[tuple[str, ...] | list[str]] = None,
        timeout_seconds: float = 15.0,
        request_delay_seconds: float = 0.25,
        cache_ttl_s: float = 10 * 60,
        temp_dir: Optional[str | Path] = None,
        client: Optional[httpx.AsyncClient] = None,
        reference_now_madrid: Optional[datetime] = None,
    ) -> None:
        self.gfs_filter_url = (
            gfs_filter_url
            if gfs_filter_url is not None
            else os.getenv("NOAA_GFS_FILTER_URL", DEFAULT_GFS_FILTER_URL)
        ).rstrip("?")
        self.wave_filter_url = (
            wave_filter_url
            if wave_filter_url is not None
            else os.getenv("NOAA_GFSWAVE_FILTER_URL", DEFAULT_GFSWAVE_FILTER_URL)
        ).rstrip("?")
        self.wave_grids = tuple(wave_grids) if wave_grids else DEFAULT_WAVE_GRIDS
        self.timeout_seconds = timeout_seconds
        self.request_delay_seconds = max(0.0, request_delay_seconds)
        self._cache_ttl_s = cache_ttl_s
        env_temp = os.getenv("NOAA_TEMP_DIR", "").strip()
        resolved_temp = temp_dir if temp_dir is not None else (env_temp or None)
        self.temp_dir: Optional[Path] = Path(resolved_temp) if resolved_temp else None
        self._external_client = client
        self._reference_now_madrid = reference_now_madrid

        self._rate_lock = asyncio.Lock()
        self._last_request_ts = 0.0
        self._cycle_lock = asyncio.Lock()
        self._cycle_cache: Optional[tuple[float, dict[str, dict[str, Any]]]] = None
        self._stack_missing_logged = False

    def _now_madrid(self) -> datetime:
        return self._reference_now_madrid or datetime.now(MADRID_TZ)

    def begin_cycle(self) -> None:
        """Limpia la caché del ciclo para compartir una única descarga NOMADS entre los 8 spots."""
        self._cycle_cache = None
        self._stack_missing_logged = False

    def end_cycle(self) -> None:
        """Libera la caché en memoria al finalizar refresh_all_spots."""
        self._cycle_cache = None

    async def _rate_limited_get(self, client: httpx.AsyncClient, url: str) -> tuple[int, bytes]:
        for attempt in range(2):
            async with self._rate_lock:
                if self.request_delay_seconds > 0.0:
                    elapsed = time.monotonic() - self._last_request_ts
                    wait_s = self.request_delay_seconds - elapsed
                    if wait_s > 0.0:
                        await asyncio.sleep(wait_s)
                self._last_request_ts = time.monotonic()

            try:
                resp = await client.get(url)
            except httpx.HTTPError as exc:
                logger.warning("Error HTTP consultando NOMADS (%s): %s", url[:120], exc)
                return 0, b""

            if resp.status_code in (429, 503) and attempt == 0:
                retry_wait = 1.5 if self.request_delay_seconds > 0.0 else 0.0
                logger.info("NOMADS devolvió HTTP %d; reintentando tras %.1fs.", resp.status_code, retry_wait)
                if retry_wait > 0.0:
                    await asyncio.sleep(retry_wait)
                continue

            if resp.status_code != 200:
                return resp.status_code, b""
            return 200, resp.content

        return 0, b""

    async def _select_atmos_run(
        self,
        client: httpx.AsyncClient,
        now_utc: datetime,
    ) -> tuple[Optional[datetime], dict[int, bytes]]:
        candidates = _build_candidate_runs(now_utc)
        partial_run: Optional[tuple[datetime, dict[int, bytes]]] = None

        for idx, run_dt in enumerate(candidates):
            url_384 = build_gfs_atmos_url(self.gfs_filter_url, run_dt, NOAA_HORIZON_HOURS)
            status, payload = await self._rate_limited_get(client, url_384)
            if status == 200 and _is_valid_grib_subregion(payload):
                if idx > 0:
                    logger.info(
                        "NOAA GFS atmos: corrida reciente incompleta; retroceso automático a %s.",
                        run_dt.strftime("%Y-%m-%dT%HZ"),
                    )
                return run_dt, {NOAA_HORIZON_HOURS: payload}

            if partial_run is None:
                url_240 = build_gfs_atmos_url(self.gfs_filter_url, run_dt, 240)
                st_240, pl_240 = await self._rate_limited_get(client, url_240)
                if st_240 == 200 and _is_valid_grib_subregion(pl_240):
                    partial_run = (run_dt, {240: pl_240})

        if partial_run is not None:
            logger.info(
                "NOAA GFS atmos: usando corrida parcial %s (>=240h).",
                partial_run[0].strftime("%Y-%m-%dT%HZ"),
            )
            return partial_run
        return None, {}

    async def _select_wave_run(
        self,
        client: httpx.AsyncClient,
        now_utc: datetime,
    ) -> tuple[Optional[datetime], Optional[str], dict[int, bytes]]:
        candidates = _build_candidate_runs(now_utc)
        for grid in self.wave_grids:
            partial_run: Optional[tuple[datetime, str, dict[int, bytes]]] = None
            for idx, run_dt in enumerate(candidates):
                url_384 = build_gfswave_url(self.wave_filter_url, run_dt, NOAA_HORIZON_HOURS, grid)
                status, payload = await self._rate_limited_get(client, url_384)
                if status == 200 and _is_valid_grib_subregion(payload):
                    if idx > 0:
                        logger.info(
                            "NOAA GFS-Wave (%s): retroceso automático a corrida %s.",
                            grid,
                            run_dt.strftime("%Y-%m-%dT%HZ"),
                        )
                    return run_dt, grid, {NOAA_HORIZON_HOURS: payload}

                if partial_run is None:
                    url_240 = build_gfswave_url(self.wave_filter_url, run_dt, 240, grid)
                    st_240, pl_240 = await self._rate_limited_get(client, url_240)
                    if st_240 == 200 and _is_valid_grib_subregion(pl_240):
                        partial_run = (run_dt, grid, {240: pl_240})

            if partial_run is not None:
                logger.info(
                    "NOAA GFS-Wave (%s): usando corrida parcial %s (>=240h).",
                    grid,
                    partial_run[0].strftime("%Y-%m-%dT%HZ"),
                )
                return partial_run
        return None, None, {}

    async def _fetch_cycle_atmos(
        self,
        client: httpx.AsyncClient,
        now_utc: datetime,
        target_spots: list[Spot],
    ) -> tuple[Optional[datetime], dict[str, dict[str, dict[str, float]]], dict[str, tuple[float, float]]]:
        run_dt, prefetched = await self._select_atmos_run(client, now_utc)
        if run_dt is None:
            logger.warning("NOAA GFS atmos: no se encontró corrida disponible en NOMADS.")
            return None, {}, {}

        per_spot_series: dict[str, dict[str, dict[str, float]]] = {s.id: {} for s in target_spots}
        resolved_coords: dict[str, tuple[float, float]] = {}
        prev_3h_apcp: dict[str, tuple[int, float]] = {}
        ok_steps = 0

        for step_h in NOAA_FORECAST_STEPS:
            raw_bytes = prefetched.get(step_h)
            if raw_bytes is None:
                url = build_gfs_atmos_url(self.gfs_filter_url, run_dt, step_h)
                status, payload = await self._rate_limited_get(client, url)
                if status != 200 or not _is_valid_grib_subregion(payload):
                    logger.debug("NOAA GFS atmos f%03d omitido (HTTP %d, %d bytes)", step_h, status, len(payload))
                    continue
                raw_bytes = payload

            try:
                vals_by_spot, coords = decode_nomads_grib_bytes(
                    raw_bytes,
                    target_spots,
                    kind="atmos",
                    temp_dir=self.temp_dir,
                )
            except Exception as exc:
                logger.warning("Error decodificando NOAA GFS atmos f%03d: %s", step_h, exc)
                continue

            if not vals_by_spot:
                continue
            ok_steps += 1
            valid_key = (run_dt + timedelta(hours=step_h)).strftime("%Y-%m-%dT%H:00Z")
            for sid, entry in vals_by_spot.items():
                if "precipitationMm" in entry:
                    raw_apcp = max(0.0, float(entry["precipitationMm"]))
                    if step_h == 0:
                        entry["precipitationMm"] = 0.0
                    elif step_h <= 240 and step_h % 6 == 3:
                        # GFS f003/f009/f015... ya son acumulados de 3h
                        entry["precipitationMm"] = round(raw_apcp, 2)
                        prev_3h_apcp[sid] = (step_h, raw_apcp)
                    elif step_h > 0 and step_h % 6 == 0:
                        # GFS f006/f012/... son acumulados de 6h: restar el bloque previo de 3h si existe
                        prev_info = prev_3h_apcp.get(sid)
                        if step_h <= 240 and prev_info is not None and prev_info[0] == step_h - 3:
                            entry["precipitationMm"] = round(max(0.0, raw_apcp - prev_info[1]), 2)
                        else:
                            entry["precipitationMm"] = round(max(0.0, raw_apcp / 2.0), 2)
                per_spot_series[sid][valid_key] = entry
            for sid, pair in coords.items():
                resolved_coords.setdefault(sid, pair)

        logger.info(
            "NOAA GFS atmos: run=%s pasos=%d/%d",
            run_dt.strftime("%Y-%m-%dT%HZ"),
            ok_steps,
            len(NOAA_FORECAST_STEPS),
        )
        return run_dt, per_spot_series, resolved_coords

    async def _fetch_cycle_wave(
        self,
        client: httpx.AsyncClient,
        now_utc: datetime,
        target_spots: list[Spot],
    ) -> tuple[Optional[datetime], Optional[str], dict[str, dict[str, dict[str, float]]], dict[str, tuple[float, float]]]:
        run_dt, grid, prefetched = await self._select_wave_run(client, now_utc)
        if run_dt is None or grid is None:
            logger.warning("NOAA GFS-Wave: no se encontró corrida disponible en NOMADS.")
            return None, None, {}, {}

        per_spot_series: dict[str, dict[str, dict[str, float]]] = {s.id: {} for s in target_spots}
        resolved_coords: dict[str, tuple[float, float]] = {}
        ok_steps = 0

        for step_h in NOAA_FORECAST_STEPS:
            raw_bytes = prefetched.get(step_h)
            if raw_bytes is None:
                url = build_gfswave_url(self.wave_filter_url, run_dt, step_h, grid)
                status, payload = await self._rate_limited_get(client, url)
                if status != 200 or not _is_valid_grib_subregion(payload):
                    logger.debug(
                        "NOAA GFS-Wave (%s) f%03d omitido (HTTP %d, %d bytes)",
                        grid,
                        step_h,
                        status,
                        len(payload),
                    )
                    continue
                raw_bytes = payload

            try:
                vals_by_spot, coords = decode_nomads_grib_bytes(
                    raw_bytes,
                    target_spots,
                    kind="wave",
                    temp_dir=self.temp_dir,
                )
            except Exception as exc:
                logger.warning("Error decodificando NOAA GFS-Wave (%s) f%03d: %s", grid, step_h, exc)
                continue

            if not vals_by_spot:
                continue
            ok_steps += 1
            valid_key = (run_dt + timedelta(hours=step_h)).strftime("%Y-%m-%dT%H:00Z")
            for sid, entry in vals_by_spot.items():
                per_spot_series[sid][valid_key] = entry
            for sid, pair in coords.items():
                resolved_coords.setdefault(sid, pair)

        logger.info(
            "NOAA GFS-Wave (%s): run=%s pasos=%d/%d",
            grid,
            run_dt.strftime("%Y-%m-%dT%HZ"),
            ok_steps,
            len(NOAA_FORECAST_STEPS),
        )
        return run_dt, grid, per_spot_series, resolved_coords

    async def _load_cycle_data(self, extra_spot: Optional[Spot] = None) -> dict[str, dict[str, Any]]:
        target_spots = list(SPOTS)
        if extra_spot is not None and all(s.id != extra_spot.id for s in target_spots):
            target_spots.append(extra_spot)
        now_utc = self._now_madrid().astimezone(timezone.utc)

        async def _run(client: httpx.AsyncClient) -> dict[str, dict[str, Any]]:
            atmos_run, atmos_series, atmos_coords = await self._fetch_cycle_atmos(
                client,
                now_utc,
                target_spots,
            )
            wave_run, wave_grid, wave_series, wave_coords = await self._fetch_cycle_wave(
                client,
                now_utc,
                target_spots,
            )
            per_spot: dict[str, dict[str, Any]] = {}
            for spot in target_spots:
                sid = spot.id
                per_spot[sid] = {
                    "atmosRun": atmos_run.strftime("%Y-%m-%dT%H:00:00Z") if atmos_run else None,
                    "atmosCoords": atmos_coords.get(sid),
                    "atmosUtc": interpolate_series_to_3h(atmos_series.get(sid) or {}),
                    "waveRun": wave_run.strftime("%Y-%m-%dT%H:00:00Z") if wave_run else None,
                    "waveGrid": wave_grid,
                    "waveCoords": wave_coords.get(sid),
                    "waveUtc": interpolate_series_to_3h(wave_series.get(sid) or {}),
                }
            return per_spot

        if self._external_client is not None:
            return await _run(self._external_client)

        timeout = httpx.Timeout(self.timeout_seconds, connect=min(10.0, self.timeout_seconds))
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            return await _run(client)

    async def fetch_for_spot(self, spot: Spot) -> Optional[ConnectorPayload]:
        """Devuelve la previsión normalizada NOAA GFS / GFS-Wave (0-384h) para un spot."""
        ok, err_detail = is_eccodes_cfgrib_available()
        if not ok:
            if not self._stack_missing_logged:
                logger.warning(
                    "Dependencias ecCodes/cfgrib no disponibles (%s). Se omite NOAA GFS. %s",
                    err_detail,
                    _ECCODES_INSTALL_HINT,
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
                    per_spot = await self._load_cycle_data(extra_spot=spot)
                    self._cycle_cache = (time.monotonic(), per_spot)
                spot_bundle = self._cycle_cache[1].get(spot.id) if self._cycle_cache else None
        except Exception:
            logger.exception("Error inesperado en NoaaGfsConnector para spot '%s'", spot.id)
            return None

        if not spot_bundle:
            return None

        atmos_utc: dict[str, dict[str, float]] = spot_bundle.get("atmosUtc") or {}
        wave_utc: dict[str, dict[str, float]] = spot_bundle.get("waveUtc") or {}
        if not atmos_utc and not wave_utc:
            return None

        slots, first_date_key = build_noaa_three_hour_slots(
            atmos_utc,
            wave_utc,
            reference_now_madrid=self._reference_now_madrid,
            horizon_hours=NOAA_HORIZON_HOURS,
        )
        if not slots:
            logger.warning("NOAA GFS no produjo tramos de 3h válidos para '%s'", spot.id)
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
                    "source": "noaa_gfs",
                    "validTime": str(spot_bundle.get("atmosRun") or valid_time_iso),
                    "payload": {
                        "model": "gfs-0p25",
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
                    "source": "noaa_gfs_wave",
                    "validTime": str(spot_bundle.get("waveRun") or valid_time_iso),
                    "payload": {
                        "model": f"gfswave-{spot_bundle.get('waveGrid') or 'global.0p16'}",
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
