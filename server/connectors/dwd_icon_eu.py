"""Conector europeo de medio plazo DWD ICON-EU (0-120h, sin API key).

Soporta de forma primaria el árbol público activo DWD v1
(``https://opendata.dwd.de/weather/nwp/v1/m/icon-eu/p`` — GRIB2 CCSDS sobre malla
nativa no estructurada con coordenadas ``CLAT``/``CLON``) y mantiene compatibilidad
con el árbol clásico ``/weather/nwp/icon-eu/grib/{run}/`` (``.grib2.bz2`` en malla
``regular-lat-lon``) como respaldo o si se configura explícitamente por ``base_url``.
"""

from __future__ import annotations

import asyncio
import bz2
import logging
import math
import os
import re
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, unquote
from zoneinfo import ZoneInfo

import httpx
import numpy as np

from server.connectors.base import BaseConnector, ConnectorPayload
from server.models import Spot
from server.spots import SPOTS

logger = logging.getLogger("mareas.connectors.dwd_icon_eu")

MADRID_TZ = ZoneInfo("Europe/Madrid")
DWD_HORIZON_HOURS = 120
SLOT_STEP_HOURS = 3

# Árbol público activo DWD v1 (tras la retirada de /weather/nwp/icon-eu/grib/ en nov 2026)
DEFAULT_V1_BASE_URL = "https://opendata.dwd.de/weather/nwp/v1/m/icon-eu/p"
# Árbol clásico mantenido como compatibilidad/respaldo
LEGACY_GRIB_BASE_URL = "https://opendata.dwd.de/weather/nwp/icon-eu/grib"

VALID_SYNOPTIC_HOURS = ("00", "06", "12", "18")

# Mapeo de parámetros internos -> nombre de directorio en DWD v1 y en árbol clásico
_V1_PARAMS: dict[str, str] = {
    "u": "U_10M",
    "v": "V_10M",
    "gust": "VMAX_10M",
    "pmsl": "PMSL",
}
_V1_WEATHER_PARAMS: dict[str, str] = {
    "t2m": "T_2M",
    "precip": "TOT_PREC",
    "cloud": "CLCT",
}
_LEGACY_PARAMS: dict[str, str] = {
    "u": "u_10m",
    "v": "v_10m",
    "gust": "vmax_10m",
    "pmsl": "pmsl",
}
_LEGACY_WEATHER_PARAMS: dict[str, str] = {
    "t2m": "t_2m",
    "precip": "tot_prec",
    "cloud": "clct",
}

ECCODES_INSTALL_HINT = (
    "Instale la librería nativa ecCodes y dependencias Python:\n"
    "  - Debian/Ubuntu: sudo apt-get update && sudo apt-get install -y libeccodes0\n"
    "  - macOS: brew install eccodes\n"
    "  - Python: pip install cfgrib eccodes"
)

_HREF_RE = re.compile(r'href="([^"]+)"', re.IGNORECASE)
_V1_RUN_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T(\d{2}):00)/?$")
_V1_STEP_RE = re.compile(r"^PT(\d{3})H00M\.grib2$")
_LEGACY_FILE_RE = re.compile(
    r"^icon-eu_europe_regular-lat-lon_single-level_(\d{10})_(\d{3})_([A-Za-z0-9_]+)\.grib2\.bz2$"
)


def is_eccodes_available() -> tuple[bool, Optional[str]]:
    """Comprueba si el binding Python ``eccodes`` y su librería nativa están operativos."""
    try:
        import eccodes  # type: ignore[import-untyped]

        api_fn = getattr(eccodes, "codes_get_api_version", None)
        if callable(api_fn):
            api_fn()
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


def uv_to_wind_speed_direction(u_ms: float, v_ms: float) -> tuple[float, float]:
    """Convierte componentes (u hacia E, v hacia N) en m/s a (km/h, dirección meteorológica °).

    Usa ``atan2(-u, -v)`` para seguir la convención meteorológica (de dónde viene el viento):
    0° = Norte, 90° = Este, 180° = Sur, 270° = Oeste.
    """
    speed_kmh = round(math.hypot(u_ms, v_ms) * 3.6, 1)
    if speed_kmh == 0.0:
        return 0.0, 0.0
    deg = math.degrees(math.atan2(-u_ms, -v_ms))
    norm = round(((deg % 360.0) + 360.0) % 360.0, 1)
    if norm >= 360.0:
        norm = 0.0
    return speed_kmh, norm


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


def normalize_cloud_cover_pct(raw_val: float) -> Optional[int]:
    """Normaliza nubosidad DWD CLCT (%) al rango entero [0, 100]."""
    val = _safe_float(raw_val)
    if val is None:
        return None
    return int(round(max(0.0, min(100.0, val))))


def _decompress_if_bz2(raw_bytes: bytes) -> bytes:
    if raw_bytes[:3] == b"BZh":
        return bz2.decompress(raw_bytes)
    return raw_bytes


def _cleanup_temp_grib(tmp_path: Path) -> None:
    """Elimina inmediatamente el fichero temporal GRIB2 y cualquier índice ``.idx`` asociado."""
    try:
        if tmp_path.exists():
            tmp_path.unlink()
    except OSError as exc:
        logger.warning("No se pudo borrar el temporal GRIB2 '%s': %s", tmp_path, exc)

    parent = tmp_path.parent
    prefix = tmp_path.name
    try:
        for candidate in parent.glob(f"{prefix}*.idx"):
            try:
                candidate.unlink()
            except OSError as exc:
                logger.warning("No se pudo borrar índice temporal '%s': %s", candidate, exc)
    except OSError:
        pass


def _read_eccodes_values(tmp_path: Path) -> tuple[np.ndarray, Optional[float]]:
    import eccodes  # type: ignore[import-untyped]

    with open(tmp_path, "rb") as fh:
        gid = eccodes.codes_new_from_file(fh, eccodes.CODES_PRODUCT_GRIB)
        if gid is None:
            raise ValueError(f"El fichero GRIB2 '{tmp_path.name}' no contiene mensajes válidos.")
        try:
            values = np.asarray(eccodes.codes_get_values(gid), dtype=np.float64)
            missing_val: Optional[float] = None
            try:
                mv = eccodes.codes_get_double(gid, "missingValue")
                if math.isfinite(mv):
                    missing_val = float(mv)
            except Exception:
                missing_val = None
            return values, missing_val
        finally:
            eccodes.codes_release(gid)


def decode_grib_1d_values(raw_bytes: bytes, *, temp_dir: Optional[Path] = None) -> np.ndarray:
    """Descomprime (si es ``.bz2``), lee un array 1D GRIB2 vía ``eccodes`` y borra el temporal."""
    payload = _decompress_if_bz2(raw_bytes)
    if temp_dir is not None:
        Path(temp_dir).mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(
        prefix="mareas_grib_",
        suffix=".grib2",
        dir=str(temp_dir) if temp_dir is not None else None,
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(payload)
        values, _ = _read_eccodes_values(tmp_path)
        return values.reshape(-1)
    finally:
        _cleanup_temp_grib(tmp_path)


def resolve_unstructured_spot_indices(
    clat: np.ndarray,
    clon: np.ndarray,
    spots: list[Spot],
) -> tuple[dict[str, int], dict[str, tuple[float, float]]]:
    """Resuelve el índice de celda más cercano en una malla no estructurada ICON-EU."""
    lat_arr = np.asarray(clat, dtype=np.float64).reshape(-1)
    lon_arr = np.asarray(clon, dtype=np.float64).reshape(-1)
    if lat_arr.size == 0 or lat_arr.size != lon_arr.size:
        raise ValueError(
            f"Coordenadas CLAT/CLON incompatibles: lat={lat_arr.size}, lon={lon_arr.size}"
        )

    valid = np.isfinite(lat_arr) & np.isfinite(lon_arr)
    if not np.any(valid):
        raise ValueError("CLAT/CLON no contienen coordenadas finitas.")

    # ICON entrega ocasionalmente CLAT/CLON en radianes en algunos flujos nativos
    if float(np.nanmax(np.abs(lat_arr[valid]))) <= 2.0 and float(np.nanmax(np.abs(lon_arr[valid]))) <= 4.0:
        lat_arr = np.degrees(lat_arr)
        lon_arr = np.degrees(lon_arr)

    if float(np.nanmax(lon_arr[valid])) > 180.0:
        lon_arr = ((lon_arr + 180.0) % 360.0) - 180.0

    indices: dict[str, int] = {}
    resolved_coords: dict[str, tuple[float, float]] = {}

    for spot in spots:
        cos_lat = math.cos(math.radians(spot.lat))
        dlat = lat_arr - spot.lat
        dlon = (lon_arr - spot.lon) * cos_lat
        dist2 = np.where(valid, dlat * dlat + dlon * dlon, np.inf)
        best_idx = int(np.argmin(dist2))
        indices[spot.id] = best_idx
        resolved_coords[spot.id] = (
            round(float(lat_arr[best_idx]), 4),
            round(float(lon_arr[best_idx]), 4),
        )

    return indices, resolved_coords


def _detect_lat_lon_names(ds: Any) -> tuple[Optional[str], Optional[str]]:
    lat_name = next((c for c in ("latitude", "lat") if c in ds.coords or c in ds.dims), None)
    lon_name = next((c for c in ("longitude", "lon") if c in ds.coords or c in ds.dims), None)
    return lat_name, lon_name


def _extract_points_with_xarray(
    tmp_path: Path,
    spots: list[Spot],
    spot_cell_indices: Optional[dict[str, int]] = None,
) -> Optional[tuple[dict[str, float], dict[str, tuple[float, float]]]]:
    import xarray as xr

    ds = None
    try:
        ds = xr.open_dataset(
            tmp_path,
            engine="cfgrib",
            backend_kwargs={"indexpath": ""},
        )
        if not ds.data_vars:
            return None
        var_name = next(iter(ds.data_vars))
        da = ds[var_name]
        lat_name, lon_name = _detect_lat_lon_names(ds)

        if lat_name is not None and lon_name is not None and lat_name in da.dims and lon_name in da.dims:
            lat_vals = np.asarray(ds[lat_name].values, dtype=np.float64)
            lon_vals = np.asarray(ds[lon_name].values, dtype=np.float64)
            if lat_vals.ndim == 1 and lon_vals.ndim == 1 and lat_vals.size > 0 and lon_vals.size > 0:
                grid_0_360 = float(np.nanmax(lon_vals)) > 180.0
                extra_isel = {dim: 0 for dim in da.dims if dim not in (lat_name, lon_name)}
                if extra_isel:
                    da = da.isel(extra_isel)

                values_by_spot: dict[str, float] = {}
                coords_by_spot: dict[str, tuple[float, float]] = {}

                for spot in spots:
                    target_lon = (spot.lon % 360.0) if grid_0_360 else spot.lon
                    sel = da.sel({lat_name: spot.lat, lon_name: target_lon}, method="nearest")
                    val = _safe_float(sel.values.item() if hasattr(sel.values, "item") else sel.values)
                    if val is None:
                        continue
                    resolved_lat = float(sel[lat_name].values.item())
                    resolved_lon = float(sel[lon_name].values.item())
                    if grid_0_360 and resolved_lon > 180.0:
                        resolved_lon = ((resolved_lon + 180.0) % 360.0) - 180.0
                    values_by_spot[spot.id] = val
                    coords_by_spot[spot.id] = (round(resolved_lat, 4), round(resolved_lon, 4))

                return values_by_spot, coords_by_spot

        if spot_cell_indices and "values" in da.dims:
            extra_isel = {dim: 0 for dim in da.dims if dim != "values"}
            if extra_isel:
                da = da.isel(extra_isel)
            arr = np.asarray(da.values, dtype=np.float64).reshape(-1)
            out: dict[str, float] = {}
            for spot in spots:
                idx = spot_cell_indices.get(spot.id)
                if idx is None or not (0 <= idx < arr.size):
                    continue
                val = _safe_float(arr[idx])
                if val is not None:
                    out[spot.id] = val
            return out, {}

        return None
    finally:
        if ds is not None:
            try:
                ds.close()
            except Exception:
                pass


def extract_points_from_grib_bytes(
    raw_bytes: bytes,
    spots: list[Spot],
    *,
    spot_cell_indices: Optional[dict[str, int]] = None,
    temp_dir: Optional[Path] = None,
) -> tuple[dict[str, float], dict[str, tuple[float, float]]]:
    """Descomprime (si aplica), extrae los puntos más cercanos a ``spots`` y borra temporales.

    Soporta tanto mallas regulares 2D (``latitude``/``longitude`` con ``xarray``+``cfgrib``)
    como mallas nativas no estructuradas 1D (``cfgrib`` o respaldo directo con ``eccodes``).
    Siempre usa ``indexpath=""`` y elimina el ``.grib2`` temporal en ``finally``.
    """
    payload = _decompress_if_bz2(raw_bytes)
    if temp_dir is not None:
        Path(temp_dir).mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(
        prefix="mareas_grib_",
        suffix=".grib2",
        dir=str(temp_dir) if temp_dir is not None else None,
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(payload)

        cfgrib_error: Optional[Exception] = None
        try:
            extracted = _extract_points_with_xarray(tmp_path, spots, spot_cell_indices=spot_cell_indices)
            if extracted is not None:
                return extracted
        except Exception as exc:
            cfgrib_error = exc
            logger.debug("cfgrib no pudo leer '%s': %s", tmp_path.name, exc)

        if spot_cell_indices:
            # Respaldo directo con eccodes (p. ej. si cfgrib no soporta alguna plantilla local)
            arr, missing_val = _read_eccodes_values(tmp_path)
            arr = arr.reshape(-1)
            values_by_spot: dict[str, float] = {}
            for spot in spots:
                idx = spot_cell_indices.get(spot.id)
                if idx is None or not (0 <= idx < arr.size):
                    continue
                raw_val = _safe_float(arr[idx])
                if raw_val is None:
                    continue
                if missing_val is not None and math.isclose(raw_val, missing_val, rel_tol=1e-6, abs_tol=1e-6):
                    continue
                values_by_spot[spot.id] = raw_val
            return values_by_spot, {}

        if cfgrib_error is not None:
            raise cfgrib_error
        raise ValueError(f"No se pudo interpretar la malla del fichero GRIB2 '{tmp_path.name}'.")
    finally:
        _cleanup_temp_grib(tmp_path)


def _extract_hrefs(html_text: str) -> list[str]:
    return [href for href in _HREF_RE.findall(html_text or "") if href and href != "../"]


def parse_v1_runs(html_text: str) -> list[tuple[datetime, str, str]]:
    """Extrae corridas sinópticas (00/06/12/18 UTC) del índice HTML ``.../r/`` de DWD v1.

    Devuelve lista ordenada de más reciente a más antigua: ``(run_dt_utc, run_iso, href_token)``.
    """
    runs: list[tuple[datetime, str, str]] = []
    seen: set[str] = set()
    for raw_href in _extract_hrefs(html_text):
        decoded = unquote(raw_href)
        match = _V1_RUN_RE.match(decoded)
        if not match:
            continue
        run_iso, hh = match.group(1), match.group(2)
        if hh not in VALID_SYNOPTIC_HOURS or run_iso in seen:
            continue
        try:
            run_dt = datetime.strptime(run_iso, "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        seen.add(run_iso)
        runs.append((run_dt, run_iso, raw_href.rstrip("/")))
    runs.sort(key=lambda item: item[0], reverse=True)
    return runs


def parse_v1_steps(html_text: str, *, max_horizon_hours: int = DWD_HORIZON_HOURS) -> dict[int, str]:
    """Extrae pasos múltiplos de 3h (0..max_horizon_hours) del índice HTML ``.../s/`` de DWD v1."""
    steps: dict[int, str] = {}
    for raw_href in _extract_hrefs(html_text):
        filename = unquote(raw_href)
        match = _V1_STEP_RE.match(filename)
        if not match:
            continue
        step_h = int(match.group(1))
        if step_h % SLOT_STEP_HOURS != 0 or step_h > max_horizon_hours:
            continue
        steps[step_h] = filename
    return steps


def parse_legacy_files(
    html_text: str,
    *,
    max_horizon_hours: int = DWD_HORIZON_HOURS,
) -> dict[str, dict[int, str]]:
    """Agrupa ficheros clásicos ``.grib2.bz2`` por corrida ``YYYYMMDDHH`` y paso múltiplo de 3h."""
    by_run: dict[str, dict[int, str]] = {}
    for raw_href in _extract_hrefs(html_text):
        filename = unquote(raw_href)
        match = _LEGACY_FILE_RE.match(filename)
        if not match:
            continue
        stamp, step_str, _param = match.group(1), match.group(2), match.group(3)
        step_h = int(step_str)
        if step_h % SLOT_STEP_HOURS != 0 or step_h > max_horizon_hours:
            continue
        by_run.setdefault(stamp, {})[step_h] = filename
    return by_run


def _to_madrid_hour_key(dt_utc: datetime) -> str:
    return dt_utc.astimezone(MADRID_TZ).strftime("%Y-%m-%dT%H:00")


def build_dwd_three_hour_slots(
    hourly_map: dict[str, dict[str, float]],
    *,
    reference_now_madrid: Optional[datetime] = None,
    horizon_hours: int = DWD_HORIZON_HOURS,
) -> tuple[dict[int, dict[str, Any]], Optional[str]]:
    """Alinea la serie de DWD ICON-EU (en hora local ``Europe/Madrid``) a slots de 3h (0..120h)."""
    if not hourly_map:
        return {}, None

    all_keys = sorted(hourly_map.keys())
    now_local = reference_now_madrid or datetime.now(MADRID_TZ)
    today_00 = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    window_end = today_00 + timedelta(hours=horizon_hours + 2)

    # Anclar a las 00:00 locales de hoy si hay datos en la ventana; si no, al primer día disponible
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
            # Tolerancia +/-1h porque los pasos UTC múltiplos de 3 caen a +1h (CET) o -1h (CEST)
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
        if "airTemp" in point:
            temp_c = kelvin_to_celsius(point["airTemp"])
            if temp_c is not None:
                slot_data["airTemp"] = temp_c
        if "precipitationMm" in point:
            p_val = _safe_float(point["precipitationMm"])
            if p_val is not None:
                slot_data["precipitationMm"] = round(max(0.0, p_val), 2)
        if "cloudCover" in point:
            c_val = normalize_cloud_cover_pct(point["cloudCover"])
            if c_val is not None:
                slot_data["cloudCover"] = c_val

        if any(
            k in slot_data
            for k in (
                "windSpeed",
                "windGust",
                "windDirection",
                "pressure",
                "airTemp",
                "precipitationMm",
                "cloudCover",
            )
        ):
            slots[slot_index] = slot_data

    return slots, first_date_key


def _apply_accumulated_precip_3h(
    per_spot: dict[str, dict[str, Any]],
    precip_accum_by_spot: dict[str, dict[int, tuple[str, float]]],
) -> None:
    """Convierte TOT_PREC acumulado desde inicio de corrida en mm por tramo de 3h (>= 0)."""
    for sid, step_map in precip_accum_by_spot.items():
        if not step_map:
            continue
        hourly = per_spot.get(sid, {}).get("hourly")
        if not isinstance(hourly, dict):
            continue
        sorted_steps = sorted(step_map.keys())
        prev_step: Optional[int] = None
        prev_val: Optional[float] = None
        for step_h in sorted_steps:
            hour_key, acc_val = step_map[step_h]
            entry = hourly.get(hour_key)
            if step_h == 0:
                if entry is not None:
                    entry["precipitationMm"] = 0.0
            elif prev_step is not None and prev_val is not None:
                gap_h = step_h - prev_step
                if 0 < gap_h <= 6 and entry is not None:
                    delta = max(0.0, acc_val - prev_val)
                    precip_3h = delta if gap_h == SLOT_STEP_HOURS else delta * (SLOT_STEP_HOURS / gap_h)
                    entry["precipitationMm"] = round(max(0.0, precip_3h), 2)
            prev_step = step_h
            prev_val = acc_val


class DwdIconEuConnector(BaseConnector):
    """Conector europeo DWD ICON-EU (1 sola pasada compartida por ciclo para los 8 spots)."""

    name: str = "dwd_icon_eu"
    display_name: str = "DWD ICON-EU"
    priority: int = 30
    max_horizon_hours: Optional[int] = DWD_HORIZON_HOURS

    def __init__(
        self,
        base_url: Optional[str] = None,
        *,
        timeout_seconds: float = 30.0,
        max_concurrency: int = 6,
        cache_ttl_s: float = 10 * 60,
        temp_dir: Optional[str | Path] = None,
        client: Optional[httpx.AsyncClient] = None,
        reference_now_madrid: Optional[datetime] = None,
    ) -> None:
        raw_base = base_url if base_url is not None else os.getenv("DWD_ICON_EU_BASE_URL", DEFAULT_V1_BASE_URL)
        self.base_url = raw_base.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_concurrency = max(1, max_concurrency)
        self._cache_ttl_s = cache_ttl_s
        env_temp = os.getenv("DWD_TEMP_DIR", "").strip()
        resolved_temp = temp_dir if temp_dir is not None else (env_temp or None)
        self.temp_dir: Optional[Path] = Path(resolved_temp) if resolved_temp else None
        self._external_client = client
        self._reference_now_madrid = reference_now_madrid

        self._cycle_lock = asyncio.Lock()
        self._cycle_cache: Optional[tuple[float, dict[str, dict[str, Any]]]] = None
        self._grid_index_cache: Optional[tuple[int, dict[str, int], dict[str, tuple[float, float]]]] = None
        self._eccodes_missing_logged = False

    def _is_legacy_url(self, url: str) -> bool:
        return url.endswith("/grib") or "/icon-eu/grib" in url

    def _now_madrid(self) -> datetime:
        return self._reference_now_madrid or datetime.now(MADRID_TZ)

    def begin_cycle(self) -> None:
        """Limpia la caché del ciclo para forzar una única descarga compartida por refresh."""
        self._cycle_cache = None
        self._eccodes_missing_logged = False

    def end_cycle(self) -> None:
        """Libera la caché en memoria al finalizar refresh_all_spots."""
        self._cycle_cache = None

    def _compute_target_steps(
        self,
        run_dt_utc: datetime,
        common_steps: list[int],
    ) -> list[int]:
        today_00_utc = self._now_madrid().replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        win_start = today_00_utc - timedelta(hours=2)
        win_end = today_00_utc + timedelta(hours=DWD_HORIZON_HOURS + 2)
        filtered = [s for s in common_steps if win_start <= (run_dt_utc + timedelta(hours=s)) <= win_end]
        return filtered if filtered else list(common_steps)

    async def _fetch_text(self, client: httpx.AsyncClient, url: str) -> tuple[int, str]:
        try:
            resp = await client.get(url)
            return resp.status_code, resp.text if resp.status_code == 200 else ""
        except httpx.HTTPError as exc:
            logger.warning("Error HTTP consultando '%s': %s", url, exc)
            return 0, ""

    async def _fetch_bytes(
        self,
        client: httpx.AsyncClient,
        sem: asyncio.Semaphore,
        url: str,
    ) -> Optional[bytes]:
        async with sem:
            try:
                resp = await client.get(url)
                if resp.status_code != 200:
                    logger.debug("DWD devolvió HTTP %d para '%s'", resp.status_code, url)
                    return None
                return resp.content
            except httpx.HTTPError as exc:
                logger.warning("Error descargando '%s': %s", url, exc)
                return None

    async def _ensure_v1_grid_indices(
        self,
        client: httpx.AsyncClient,
        sem: asyncio.Semaphore,
        base_url: str,
        preferred_run_encoded: str,
        target_spots: list[Spot],
    ) -> Optional[tuple[dict[str, int], dict[str, tuple[float, float]]]]:
        if self._grid_index_cache is not None:
            _npts, cached_indices, cached_coords = self._grid_index_cache
            if all(spot.id in cached_indices for spot in target_spots):
                return cached_indices, cached_coords

        run_candidates = [preferred_run_encoded]
        status, clat_runs_html = await self._fetch_text(client, f"{base_url}/CLAT/r/")
        if status == 200 and clat_runs_html:
            for _dt, _iso, token in parse_v1_runs(clat_runs_html)[:3]:
                if token not in run_candidates:
                    run_candidates.append(token)

        for run_token in run_candidates:
            clat_url = f"{base_url}/CLAT/r/{run_token}/s/PT000H00M.grib2"
            clon_url = f"{base_url}/CLON/r/{run_token}/s/PT000H00M.grib2"
            clat_bytes, clon_bytes = await asyncio.gather(
                self._fetch_bytes(client, sem, clat_url),
                self._fetch_bytes(client, sem, clon_url),
            )
            if not clat_bytes or not clon_bytes:
                continue

            try:
                clat = await asyncio.to_thread(decode_grib_1d_values, clat_bytes, temp_dir=self.temp_dir)
                clon = await asyncio.to_thread(decode_grib_1d_values, clon_bytes, temp_dir=self.temp_dir)
                indices, coords = resolve_unstructured_spot_indices(clat, clon, target_spots)
                self._grid_index_cache = (int(clat.size), indices, coords)
                return indices, coords
            except Exception as exc:
                logger.warning("Error decodificando CLAT/CLON de DWD v1 (run=%s): %s", unquote(run_token), exc)
                continue

        return None

    async def _download_and_extract_step(
        self,
        client: httpx.AsyncClient,
        sem: asyncio.Semaphore,
        url: str,
        target_spots: list[Spot],
        spot_cell_indices: Optional[dict[str, int]] = None,
    ) -> tuple[dict[str, float], dict[str, tuple[float, float]]]:
        raw = await self._fetch_bytes(client, sem, url)
        if not raw:
            return {}, {}
        try:
            return await asyncio.to_thread(
                extract_points_from_grib_bytes,
                raw,
                target_spots,
                spot_cell_indices=spot_cell_indices,
                temp_dir=self.temp_dir,
            )
        except Exception as exc:
            logger.warning("Error decodificando GRIB2 '%s': %s", url, exc)
            return {}, {}

    async def _select_v1_run(
        self,
        client: httpx.AsyncClient,
        base_url: str,
    ) -> tuple[int, Optional[dict[str, Any]]]:
        status, runs_html = await self._fetch_text(client, f"{base_url}/{_V1_PARAMS['u']}/r/")
        if status == 404:
            return 404, None
        if status != 200 or not runs_html:
            return status, None

        candidates = parse_v1_runs(runs_html)[:6]
        if not candidates:
            return status, None

        expected_full_steps = (DWD_HORIZON_HOURS // SLOT_STEP_HOURS) + 1  # 41 pasos (0..120h)
        min_complete_steps = math.ceil(0.9 * expected_full_steps)  # 37 pasos
        best_partial: Optional[dict[str, Any]] = None
        all_v1_params = {**_V1_PARAMS, **_V1_WEATHER_PARAMS}

        for idx, (run_dt, run_iso, run_token) in enumerate(candidates):
            html_results = await asyncio.gather(
                *(
                    self._fetch_text(client, f"{base_url}/{param_dir}/r/{run_token}/s/")
                    for param_dir in all_v1_params.values()
                )
            )
            steps_by_key: dict[str, dict[int, str]] = {}
            for key, (_st, html) in zip(all_v1_params.keys(), html_results):
                steps_by_key[key] = parse_v1_steps(html) if html else {}

            common_core = sorted(
                set(steps_by_key["u"]) & set(steps_by_key["v"]) & set(steps_by_key["pmsl"])
            )
            if not common_core:
                continue

            entry = {
                "runDt": run_dt,
                "runIso": run_iso,
                "runToken": run_token,
                "stepsByKey": steps_by_key,
                "commonSteps": common_core,
            }

            is_complete = (DWD_HORIZON_HOURS in common_core) and (len(common_core) >= min_complete_steps)
            if is_complete:
                if idx > 0:
                    logger.info(
                        "DWD ICON-EU v1: corrida más reciente incompleta; usando corrida completa anterior %sZ",
                        run_iso,
                    )
                return 200, entry

            if idx == 0:
                logger.info(
                    "DWD ICON-EU v1: corrida %sZ incompleta (%d/%d pasos 3h); comprobando corrida anterior.",
                    run_iso,
                    len(common_core),
                    expected_full_steps,
                )

            if best_partial is None or len(common_core) > len(best_partial["commonSteps"]):
                best_partial = entry

        if best_partial is not None and len(best_partial["commonSteps"]) >= 8:
            logger.warning(
                "DWD ICON-EU v1: ninguna corrida 100%% completa; usando mejor parcial %sZ (%d pasos 3h).",
                best_partial["runIso"],
                len(best_partial["commonSteps"]),
            )
            return 200, best_partial

        return 200, None

    async def _fetch_cycle_v1(
        self,
        client: httpx.AsyncClient,
        base_url: str,
        target_spots: list[Spot],
    ) -> tuple[int, dict[str, dict[str, Any]]]:
        status, selected = await self._select_v1_run(client, base_url)
        if status == 404 or selected is None:
            return status, {}

        sem = asyncio.Semaphore(self.max_concurrency)
        grid_info = await self._ensure_v1_grid_indices(
            client,
            sem,
            base_url,
            selected["runToken"],
            target_spots,
        )
        if grid_info is None:
            logger.warning("DWD ICON-EU v1: no se pudieron resolver las coordenadas CLAT/CLON.")
            return status, {}

        spot_cell_indices, resolved_coords = grid_info
        run_dt: datetime = selected["runDt"]
        run_iso: str = selected["runIso"]
        run_token: str = selected["runToken"]
        steps_by_key: dict[str, dict[int, str]] = selected["stepsByKey"]
        target_steps = self._compute_target_steps(run_dt, selected["commonSteps"])
        all_v1_params = {**_V1_PARAMS, **_V1_WEATHER_PARAMS}

        per_spot: dict[str, dict[str, Any]] = {
            spot.id: {
                "run": f"{run_iso}:00Z",
                "model": "icon-eu-v1-native",
                "gridType": "unstructured-gdt101",
                "resolvedLat": resolved_coords.get(spot.id, (spot.lat, spot.lon))[0],
                "resolvedLon": resolved_coords.get(spot.id, (spot.lat, spot.lon))[1],
                "hourly": {},
            }
            for spot in target_spots
        }
        precip_accum_by_spot: dict[str, dict[int, tuple[str, float]]] = {
            spot.id: {} for spot in target_spots
        }

        async def _process_step(step_h: int) -> None:
            step_valid_dt_utc = run_dt + timedelta(hours=step_h)
            hour_key = _to_madrid_hour_key(step_valid_dt_utc)

            param_keys = ["u", "v", "pmsl"]
            for opt_key in ("gust", "t2m", "precip", "cloud"):
                if step_h in steps_by_key.get(opt_key, {}):
                    param_keys.append(opt_key)

            results = await asyncio.gather(
                *(
                    self._download_and_extract_step(
                        client,
                        sem,
                        f"{base_url}/{all_v1_params[k]}/r/{run_token}/s/{quote(steps_by_key[k][step_h])}",
                        target_spots,
                        spot_cell_indices=spot_cell_indices,
                    )
                    for k in param_keys
                )
            )
            extracted: dict[str, dict[str, float]] = {
                k: res[0] for k, res in zip(param_keys, results)
            }

            for spot in target_spots:
                sid = spot.id
                entry: dict[str, float] = {}
                u_val = extracted.get("u", {}).get(sid)
                v_val = extracted.get("v", {}).get(sid)
                if u_val is not None and v_val is not None:
                    ws, wd = uv_to_wind_speed_direction(u_val, v_val)
                    entry["windSpeed"] = ws
                    entry["windDirection"] = wd

                gust_val = extracted.get("gust", {}).get(sid)
                if gust_val is not None and gust_val >= 0.0:
                    entry["windGust"] = round(gust_val * 3.6, 1)

                pmsl_val = extracted.get("pmsl", {}).get(sid)
                if pmsl_val is not None:
                    hpa = pressure_pa_to_hpa(pmsl_val)
                    if hpa is not None:
                        entry["pressure"] = hpa

                t2m_val = extracted.get("t2m", {}).get(sid)
                if t2m_val is not None:
                    temp_c = kelvin_to_celsius(t2m_val)
                    if temp_c is not None:
                        entry["airTemp"] = temp_c

                cloud_val = extracted.get("cloud", {}).get(sid)
                if cloud_val is not None:
                    cloud_pct = normalize_cloud_cover_pct(cloud_val)
                    if cloud_pct is not None:
                        entry["cloudCover"] = float(cloud_pct)

                precip_val = extracted.get("precip", {}).get(sid)
                if precip_val is not None and math.isfinite(precip_val):
                    precip_accum_by_spot[sid][step_h] = (hour_key, max(0.0, float(precip_val)))

                if entry:
                    per_spot[sid]["hourly"][hour_key] = entry

        await asyncio.gather(*(_process_step(step_h) for step_h in target_steps))
        _apply_accumulated_precip_3h(per_spot, precip_accum_by_spot)
        return 200, per_spot

    async def _fetch_cycle_legacy(
        self,
        client: httpx.AsyncClient,
        base_url: str,
        target_spots: list[Spot],
    ) -> dict[str, dict[str, Any]]:
        """Compatibilidad con árbol clásico ``/weather/nwp/icon-eu/grib/{run}/`` (``.grib2.bz2``)."""
        now_utc = self._now_madrid().astimezone(timezone.utc)
        # Ordenar las 4 corridas sinópticas de más reciente a más antigua según la hora actual
        candidate_runs: list[tuple[datetime, str]] = []
        for hour_back in range(0, 30, 6):
            ref = now_utc - timedelta(hours=hour_back)
            snapped_hour = (ref.hour // 6) * 6
            run_dt = ref.replace(hour=snapped_hour, minute=0, second=0, microsecond=0)
            hh = f"{snapped_hour:02d}"
            if hh not in VALID_SYNOPTIC_HOURS:
                continue
            if all(existing_hh != hh for _dt, existing_hh in candidate_runs):
                candidate_runs.append((run_dt, hh))
        candidate_runs.sort(key=lambda item: item[0], reverse=True)

        expected_full_steps = (DWD_HORIZON_HOURS // SLOT_STEP_HOURS) + 1
        min_complete_steps = math.ceil(0.9 * expected_full_steps)
        selected: Optional[dict[str, Any]] = None
        best_partial: Optional[dict[str, Any]] = None
        all_legacy_params = {**_LEGACY_PARAMS, **_LEGACY_WEATHER_PARAMS}

        for idx, (_approx_dt, hh) in enumerate(candidate_runs):
            html_results = await asyncio.gather(
                *(
                    self._fetch_text(client, f"{base_url}/{hh}/{param_dir}/")
                    for param_dir in all_legacy_params.values()
                )
            )
            by_param_runs: dict[str, dict[int, str]] = {}
            latest_stamp: Optional[str] = None
            parsed_per_param = {
                key: parse_legacy_files(html) if html else {}
                for key, (_st, html) in zip(all_legacy_params.keys(), html_results)
            }
            all_stamps = sorted(
                set(parsed_per_param["u"])
                & set(parsed_per_param["v"])
                & set(parsed_per_param["pmsl"]),
                reverse=True,
            )
            if not all_stamps:
                continue

            latest_stamp = all_stamps[0]
            for key in all_legacy_params:
                by_param_runs[key] = parsed_per_param[key].get(latest_stamp, {})

            common_core = sorted(
                set(by_param_runs["u"]) & set(by_param_runs["v"]) & set(by_param_runs["pmsl"])
            )
            if not common_core:
                continue

            run_dt = datetime.strptime(latest_stamp, "%Y%m%d%H").replace(tzinfo=timezone.utc)
            entry = {
                "runDt": run_dt,
                "runStamp": latest_stamp,
                "runDir": hh,
                "stepsByKey": by_param_runs,
                "commonSteps": common_core,
            }

            if (DWD_HORIZON_HOURS in common_core) and (len(common_core) >= min_complete_steps):
                if idx > 0:
                    logger.info(
                        "DWD ICON-EU legacy: corrida anterior completa seleccionada (%sZ).",
                        latest_stamp,
                    )
                selected = entry
                break

            if best_partial is None or len(common_core) > len(best_partial["commonSteps"]):
                best_partial = entry

        if selected is None:
            if best_partial is not None and len(best_partial["commonSteps"]) >= 8:
                selected = best_partial
            else:
                return {}

        sem = asyncio.Semaphore(self.max_concurrency)
        run_dt = selected["runDt"]
        run_dir = selected["runDir"]
        run_iso = run_dt.strftime("%Y-%m-%dT%H:%M:00Z")
        steps_by_key = selected["stepsByKey"]
        target_steps = self._compute_target_steps(run_dt, selected["commonSteps"])

        per_spot: dict[str, dict[str, Any]] = {
            spot.id: {
                "run": run_iso,
                "model": "icon-eu-regular-lat-lon",
                "gridType": "regular-lat-lon",
                "resolvedLat": spot.lat,
                "resolvedLon": spot.lon,
                "hourly": {},
            }
            for spot in target_spots
        }
        precip_accum_by_spot: dict[str, dict[int, tuple[str, float]]] = {
            spot.id: {} for spot in target_spots
        }

        async def _process_step(step_h: int) -> None:
            hour_key = _to_madrid_hour_key(run_dt + timedelta(hours=step_h))
            param_keys = ["u", "v", "pmsl"]
            for opt_key in ("gust", "t2m", "precip", "cloud"):
                if step_h in steps_by_key.get(opt_key, {}):
                    param_keys.append(opt_key)

            results = await asyncio.gather(
                *(
                    self._download_and_extract_step(
                        client,
                        sem,
                        f"{base_url}/{run_dir}/{all_legacy_params[k]}/{steps_by_key[k][step_h]}",
                        target_spots,
                    )
                    for k in param_keys
                )
            )
            extracted: dict[str, dict[str, float]] = {}
            for k, (vals, coords) in zip(param_keys, results):
                extracted[k] = vals
                for sid, (rlat, rlon) in coords.items():
                    per_spot[sid]["resolvedLat"] = rlat
                    per_spot[sid]["resolvedLon"] = rlon

            for spot in target_spots:
                sid = spot.id
                entry: dict[str, float] = {}
                u_val = extracted.get("u", {}).get(sid)
                v_val = extracted.get("v", {}).get(sid)
                if u_val is not None and v_val is not None:
                    ws, wd = uv_to_wind_speed_direction(u_val, v_val)
                    entry["windSpeed"] = ws
                    entry["windDirection"] = wd

                gust_val = extracted.get("gust", {}).get(sid)
                if gust_val is not None and gust_val >= 0.0:
                    entry["windGust"] = round(gust_val * 3.6, 1)

                pmsl_val = extracted.get("pmsl", {}).get(sid)
                if pmsl_val is not None:
                    hpa = pressure_pa_to_hpa(pmsl_val)
                    if hpa is not None:
                        entry["pressure"] = hpa

                t2m_val = extracted.get("t2m", {}).get(sid)
                if t2m_val is not None:
                    temp_c = kelvin_to_celsius(t2m_val)
                    if temp_c is not None:
                        entry["airTemp"] = temp_c

                cloud_val = extracted.get("cloud", {}).get(sid)
                if cloud_val is not None:
                    cloud_pct = normalize_cloud_cover_pct(cloud_val)
                    if cloud_pct is not None:
                        entry["cloudCover"] = float(cloud_pct)

                precip_val = extracted.get("precip", {}).get(sid)
                if precip_val is not None and math.isfinite(precip_val):
                    precip_accum_by_spot[sid][step_h] = (hour_key, max(0.0, float(precip_val)))

                if entry:
                    per_spot[sid]["hourly"][hour_key] = entry

        await asyncio.gather(*(_process_step(step_h) for step_h in target_steps))
        _apply_accumulated_precip_3h(per_spot, precip_accum_by_spot)
        return per_spot

    async def _load_cycle_data(self, extra_spot: Optional[Spot] = None) -> dict[str, dict[str, Any]]:
        target_spots = list(SPOTS)
        if extra_spot is not None and all(s.id != extra_spot.id for s in target_spots):
            target_spots.append(extra_spot)

        async def _run(client: httpx.AsyncClient) -> dict[str, dict[str, Any]]:
            if self._is_legacy_url(self.base_url):
                return await self._fetch_cycle_legacy(client, self.base_url, target_spots)

            status, v1_data = await self._fetch_cycle_v1(client, self.base_url, target_spots)
            if v1_data and any(bundle.get("hourly") for bundle in v1_data.values()):
                return v1_data

            if status == 404:
                logger.info(
                    "DWD ICON-EU v1 devolvió 404 en '%s'; intentando respaldo clásico '%s'.",
                    self.base_url,
                    LEGACY_GRIB_BASE_URL,
                )
                return await self._fetch_cycle_legacy(client, LEGACY_GRIB_BASE_URL, target_spots)

            return v1_data

        if self._external_client is not None:
            return await _run(self._external_client)

        timeout = httpx.Timeout(self.timeout_seconds, connect=min(10.0, self.timeout_seconds))
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            return await _run(client)

    async def fetch_for_spot(self, spot: Spot) -> Optional[ConnectorPayload]:
        """Devuelve la previsión normalizada de viento, rachas y presión ICON-EU para un spot."""
        ok, err_detail = is_eccodes_available()
        if not ok:
            if not self._eccodes_missing_logged:
                logger.warning(
                    "Dependencia nativa ecCodes no disponible (%s). Se omite DWD ICON-EU. %s",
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
                    per_spot = await self._load_cycle_data(extra_spot=spot)
                    self._cycle_cache = (time.monotonic(), per_spot)
                spot_bundle = self._cycle_cache[1].get(spot.id) if self._cycle_cache else None
        except Exception:
            logger.exception("Error inesperado en DwdIconEuConnector para spot '%s'", spot.id)
            return None

        if not spot_bundle or not spot_bundle.get("hourly"):
            return None

        hourly_map: dict[str, dict[str, float]] = spot_bundle["hourly"]
        slots, first_date_key = build_dwd_three_hour_slots(
            hourly_map,
            reference_now_madrid=self._reference_now_madrid,
            horizon_hours=DWD_HORIZON_HOURS,
        )
        if not slots:
            logger.warning("DWD ICON-EU no produjo tramos de 3h válidos para '%s'", spot.id)
            return None

        valid_time_iso = spot_bundle.get("run") or (
            f"{first_date_key}T00:00:00" if first_date_key else now_utc.isoformat()
        )

        raw_observations = [
            {
                "source": self.name,
                "validTime": str(valid_time_iso),
                "payload": {
                    "model": spot_bundle.get("model"),
                    "gridType": spot_bundle.get("gridType"),
                    "run": spot_bundle.get("run"),
                    "spotId": spot.id,
                    "requestedLat": spot.lat,
                    "requestedLon": spot.lon,
                    "resolvedLat": spot_bundle.get("resolvedLat"),
                    "resolvedLon": spot_bundle.get("resolvedLon"),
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
