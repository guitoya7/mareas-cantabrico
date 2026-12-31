"""Conector de Copernicus Marine Service (IBI-MFC): oleaje espectral y física oceánica superficial."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

import numpy as np

from server.connectors.base import BaseConnector, ConnectorPayload
from server.models import Spot
from server.spots import SPOTS

logger = logging.getLogger("mareas.connectors.copernicus_ibi")

MADRID_TZ = ZoneInfo("Europe/Madrid")
COPERNICUS_HORIZON_HOURS = 120  # 5 días
SLOT_STEP_HOURS = 3

# Recorte regional único para el Cantábrico occidental (cubre los 8 spots)
BBOX_MIN_LAT = 43.45
BBOX_MAX_LAT = 43.85
BBOX_MIN_LON = -7.80
BBOX_MAX_LON = -6.30
DEFAULT_SEARCH_RADIUS_DEG = 0.08

# Datasets IBI-MFC (0.027° ~ 2.5-3 km)
IBI_WAV_DATASET_ID = "cmems_mod_ibi_wav_anfc_0.027deg_PT1H-i"
IBI_WAV_VARIABLES: list[str] = [
    "VHM0",
    "VTPK",
    "VTM02",
    "VMDR",
    "VHM0_SW1",
    "VTM01_SW1",
    "VMDR_SW1",
    "VHM0_SW2",
    "VTM01_SW2",
    "VMDR_SW2",
    "VHM0_WW",
    "VTM01_WW",
]

IBI_PHY_DATASET_ID = "cmems_mod_ibi_phy_anfc_0.027deg-2D_PT1H-m"
IBI_PHY_FALLBACK_DATASET_ID = "cmems_mod_ibi_phy_anfc_0.027deg-3D_PT1H-m"
IBI_PHY_VARIABLES: list[str] = ["thetao", "uo", "vo"]


def _safe_float(raw: Any) -> Optional[float]:
    """Convierte un escalar Python/NumPy a float finito descartando NaN y centinelas."""
    if raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or abs(val) > 1e15:
        return None
    return val


def _normalize_degrees_float(deg: float) -> float:
    return round(((deg % 360.0) + 360.0) % 360.0, 1)


def _normalize_degrees_int(deg: float) -> int:
    return int(round(((deg % 360.0) + 360.0) % 360.0)) % 360


def uv_to_speed_direction(uo: float, vo: float) -> tuple[float, int]:
    """Convierte componentes (uo hacia E, vo hacia N) en m/s a (km/h, dirección hacia °)."""
    speed_kmh = round(math.hypot(uo, vo) * 3.6, 2)
    direction_deg = _normalize_degrees_int(math.degrees(math.atan2(uo, vo)))
    return speed_kmh, direction_deg


def _detect_coord_name(ds: Any, candidates: tuple[str, ...]) -> Optional[str]:
    for name in candidates:
        if name in ds.coords or name in ds.dims:
            return name
    return None


def _select_surface_layer(ds: Any, max_depth_m: float = 1.0) -> Any:
    """Selecciona la capa superficial (`|depth| <= max_depth_m`) si el dataset es 3D."""
    depth_dim = _detect_coord_name(ds, ("depth", "elevation"))
    if depth_dim is None or depth_dim not in ds.dims:
        return ds

    depth_vals = np.asarray(ds[depth_dim].values, dtype=float)
    if depth_vals.size == 0:
        return None
    valid_indices = [
        idx
        for idx, val in enumerate(depth_vals.tolist())
        if math.isfinite(val) and abs(val) <= max_depth_m
    ]
    if not valid_indices:
        return None
    best_idx = min(valid_indices, key=lambda idx: abs(float(depth_vals[idx])))
    return ds.isel({depth_dim: best_idx})


def _to_madrid_hour_key(raw_time: Any) -> Optional[str]:
    """Normaliza timestamps de xarray (`datetime64`, `datetime`, `cftime`, ISO) a `YYYY-MM-DDTHH:00` local."""
    if raw_time is None:
        return None

    dt_utc: Optional[datetime] = None
    if isinstance(raw_time, np.datetime64):
        if np.isnat(raw_time):
            return None
        epoch_s = int(np.datetime64(raw_time, "s").astype(np.int64))
        dt_utc = datetime.fromtimestamp(epoch_s, tz=timezone.utc)
    elif isinstance(raw_time, datetime):
        dt_utc = raw_time if raw_time.tzinfo is not None else raw_time.replace(tzinfo=timezone.utc)
    elif hasattr(raw_time, "year") and hasattr(raw_time, "month") and hasattr(raw_time, "day") and hasattr(raw_time, "hour"):
        minute = int(getattr(raw_time, "minute", 0) or 0)
        second = int(getattr(raw_time, "second", 0) or 0)
        dt_utc = datetime(
            int(raw_time.year),
            int(raw_time.month),
            int(raw_time.day),
            int(raw_time.hour),
            minute,
            second,
            tzinfo=timezone.utc,
        )
    else:
        text = str(raw_time).strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        if re.search(r"[+-]\d{4}$", text):
            text = f"{text[:-2]}:{text[-2:]}"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        dt_utc = parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)

    return dt_utc.astimezone(MADRID_TZ).strftime("%Y-%m-%dT%H:00")


def _var_valid_mask_2d(ds: Any, var_name: str, lat_dim: str, lon_dim: str) -> Optional[np.ndarray]:
    """Devuelve máscara booleana `(n_lat, n_lon)` de celdas con al menos un valor finito."""
    if var_name not in ds.data_vars:
        return None
    da = ds[var_name]
    if lat_dim not in da.dims or lon_dim not in da.dims:
        return None
    extra_dims = [dim for dim in da.dims if dim not in (lat_dim, lon_dim)]
    arr = np.asarray(da.transpose(*(extra_dims + [lat_dim, lon_dim])).values, dtype=float)
    finite = np.isfinite(arr) & (np.abs(arr) <= 1e15)
    if finite.ndim > 2:
        finite = np.any(finite, axis=tuple(range(finite.ndim - 2)))
    return finite


def _pick_cell_from_mask(
    valid_mask: np.ndarray,
    grid_lat: np.ndarray,
    grid_lon: np.ndarray,
    lat: float,
    lon: float,
    max_radius_deg: float,
) -> Optional[dict[str, Any]]:
    dlat = grid_lat[:, None] - lat
    dlon = grid_lon[None, :] - lon
    dist = np.hypot(dlat, dlon)

    nearest_i, nearest_j = np.unravel_index(int(np.argmin(dist)), dist.shape)
    nearest_dist = float(dist[nearest_i, nearest_j])
    if bool(valid_mask[nearest_i, nearest_j]) and nearest_dist <= max_radius_deg + 1e-6:
        return {
            "latIndex": int(nearest_i),
            "lonIndex": int(nearest_j),
            "lat": round(float(grid_lat[nearest_i]), 5),
            "lon": round(float(grid_lon[nearest_j]), 5),
            "distanceDeg": round(nearest_dist, 4),
            "shifted": False,
        }

    in_radius = valid_mask & (dist <= max_radius_deg + 1e-6)
    if not np.any(in_radius):
        return None

    tiers = (
        in_radius & (dlat >= -1e-6) & (dlon <= 0.015),  # N / NW prioritario
        in_radius & (dlat >= -1e-6),                     # N / NE
        in_radius,                                       # cualquier dirección dentro del radio
    )
    for tier_mask in tiers:
        ys, xs = np.where(tier_mask)
        if ys.size == 0:
            continue
        best_pos = min(
            range(int(ys.size)),
            key=lambda k: (
                float(dist[ys[k], xs[k]]),
                -float(dlat[ys[k], 0]),
                float(dlon[0, xs[k]]),
            ),
        )
        bi = int(ys[best_pos])
        bj = int(xs[best_pos])
        return {
            "latIndex": bi,
            "lonIndex": bj,
            "lat": round(float(grid_lat[bi]), 5),
            "lon": round(float(grid_lon[bj]), 5),
            "distanceDeg": round(float(dist[bi, bj]), 4),
            "shifted": True,
        }
    return None


def find_nearest_marine_cell(
    ds: Any,
    lat: float,
    lon: float,
    reference_vars: list[str],
    max_radius_deg: float = DEFAULT_SEARCH_RADIUS_DEG,
) -> Optional[dict[str, Any]]:
    """Localiza la celda marina válida (no NaN) más cercana dentro de `max_radius_deg`.

    Si la celda más cercana cae en máscara terrestre (habitual en rías como Eo, Viveiro o Foz),
    prioriza puntos marinos válidos al norte/noroeste.
    """
    lat_dim = _detect_coord_name(ds, ("latitude", "lat"))
    lon_dim = _detect_coord_name(ds, ("longitude", "lon"))
    if lat_dim is None or lon_dim is None:
        return None

    grid_lat = np.asarray(ds[lat_dim].values, dtype=float)
    grid_lon = np.asarray(ds[lon_dim].values, dtype=float)
    if grid_lat.ndim != 1 or grid_lon.ndim != 1 or grid_lat.size == 0 or grid_lon.size == 0:
        return None

    masks: dict[str, np.ndarray] = {}
    for var_name in reference_vars:
        mask = _var_valid_mask_2d(ds, var_name, lat_dim, lon_dim)
        if mask is not None:
            masks[var_name] = mask

    if not masks:
        return None

    candidate_masks: list[np.ndarray] = []
    if set(reference_vars) >= {"thetao", "uo", "vo"}:
        if {"thetao", "uo", "vo"}.issubset(masks.keys()):
            candidate_masks.append(masks["thetao"] & masks["uo"] & masks["vo"])
        if {"uo", "vo"}.issubset(masks.keys()):
            candidate_masks.append(masks["uo"] & masks["vo"])
        any_mask = np.zeros_like(next(iter(masks.values())), dtype=bool)
        for mask in masks.values():
            any_mask |= mask
        candidate_masks.append(any_mask)
    else:
        primary_var = next((v for v in reference_vars if v in masks), None)
        if primary_var is not None:
            candidate_masks.append(masks[primary_var])
        any_mask = np.zeros_like(next(iter(masks.values())), dtype=bool)
        for mask in masks.values():
            any_mask |= mask
        candidate_masks.append(any_mask)

    for mask in candidate_masks:
        if not np.any(mask):
            continue
        chosen = _pick_cell_from_mask(mask, grid_lat, grid_lon, lat, lon, max_radius_deg)
        if chosen is not None:
            return chosen

    return None


def _extract_1d_series(ds_point: Any, var_name: str, time_dim: str) -> Optional[np.ndarray]:
    if var_name not in ds_point.data_vars:
        return None
    da = ds_point[var_name]
    if time_dim not in da.dims:
        return None
    values = np.asarray(da.transpose(time_dim).values, dtype=float)
    return values if values.ndim == 1 else None


def extract_wav_hourly_for_spot(
    ds: Any,
    spot: Spot,
    max_radius_deg: float = DEFAULT_SEARCH_RADIUS_DEG,
) -> tuple[dict[str, dict[str, Any]], Optional[dict[str, Any]]]:
    """Extrae la serie horaria de oleaje desglosado IBI para un spot desde el dataset recortado."""
    time_dim = _detect_coord_name(ds, ("time",))
    lat_dim = _detect_coord_name(ds, ("latitude", "lat"))
    lon_dim = _detect_coord_name(ds, ("longitude", "lon"))
    if time_dim is None or lat_dim is None or lon_dim is None:
        return {}, None

    cell = find_nearest_marine_cell(
        ds,
        spot.lat,
        spot.lon,
        ["VHM0", "VHM0_SW1", "VHM0_WW"],
        max_radius_deg=max_radius_deg,
    )
    if cell is None:
        logger.warning(
            "Copernicus IBI WAV sin celda marina válida en radio %.2f° para '%s'",
            max_radius_deg,
            spot.id,
        )
        return {}, None

    if cell["shifted"]:
        logger.info(
            "Spot %s desplazado en malla Copernicus WAV a celda marina (%.4f, %.4f, dist=%.4f°)",
            spot.id,
            cell["lat"],
            cell["lon"],
            cell["distanceDeg"],
        )

    ds_point = ds.isel({lat_dim: cell["latIndex"], lon_dim: cell["lonIndex"]})
    raw_times = ds_point[time_dim].values
    series = {var: _extract_1d_series(ds_point, var, time_dim) for var in IBI_WAV_VARIABLES}

    hourly: dict[str, dict[str, Any]] = {}
    for idx in range(len(raw_times)):
        hour_key = _to_madrid_hour_key(raw_times[idx])
        if hour_key is None:
            continue

        def _val(name: str) -> Optional[float]:
            arr = series.get(name)
            if arr is None or idx >= arr.size:
                return None
            return _safe_float(arr[idx])

        entry: dict[str, Any] = {}

        vhm0 = _val("VHM0")
        if vhm0 is not None and 0.0 < vhm0 < 30.0:
            entry["waveHeight"] = round(vhm0, 2)

        vtpk = _val("VTPK")
        vtm02 = _val("VTM02")
        period = vtpk if (vtpk is not None and 0.5 <= vtpk <= 35.0) else vtm02
        if period is not None and 0.5 <= period <= 35.0:
            entry["wavePeriod"] = round(period, 1)

        vmdr = _val("VMDR")
        if vmdr is not None:
            entry["waveDirection"] = _normalize_degrees_float(vmdr)

        sw1_h = _val("VHM0_SW1")
        if sw1_h is not None and 0.0 <= sw1_h < 30.0:
            entry["swellHeight"] = round(sw1_h, 2)
        sw1_p = _val("VTM01_SW1")
        if sw1_p is not None and 0.5 <= sw1_p <= 35.0:
            entry["swellPeriod"] = round(sw1_p, 1)
        sw1_d = _val("VMDR_SW1")
        if sw1_d is not None:
            entry["swellDirection"] = _normalize_degrees_int(sw1_d)

        sw2_h = _val("VHM0_SW2")
        if sw2_h is not None and 0.0 <= sw2_h < 30.0:
            entry["secondarySwellHeight"] = round(sw2_h, 2)
        sw2_p = _val("VTM01_SW2")
        if sw2_p is not None and 0.5 <= sw2_p <= 35.0:
            entry["secondarySwellPeriod"] = round(sw2_p, 1)
        sw2_d = _val("VMDR_SW2")
        if sw2_d is not None:
            entry["secondarySwellDirection"] = _normalize_degrees_int(sw2_d)

        ww_h = _val("VHM0_WW")
        if ww_h is not None and 0.0 <= ww_h < 30.0:
            entry["windWaveHeight"] = round(ww_h, 2)
        ww_p = _val("VTM01_WW")
        if ww_p is not None and 0.5 <= ww_p <= 35.0:
            entry["windWavePeriod"] = round(ww_p, 1)

        if entry:
            hourly[hour_key] = entry

    return hourly, cell


def extract_phy_hourly_for_spot(
    ds: Any,
    spot: Spot,
    max_radius_deg: float = DEFAULT_SEARCH_RADIUS_DEG,
) -> tuple[dict[str, dict[str, Any]], Optional[dict[str, Any]]]:
    """Extrae temperatura superficial y corrientes (km/h, °) de la capa superficial IBI."""
    surface_ds = _select_surface_layer(ds, max_depth_m=1.0)
    if surface_ds is None:
        logger.warning("Copernicus IBI PHY sin niveles superficiales (depth <= 1m)")
        return {}, None

    time_dim = _detect_coord_name(surface_ds, ("time",))
    lat_dim = _detect_coord_name(surface_ds, ("latitude", "lat"))
    lon_dim = _detect_coord_name(surface_ds, ("longitude", "lon"))
    if time_dim is None or lat_dim is None or lon_dim is None:
        return {}, None

    cell = find_nearest_marine_cell(
        surface_ds,
        spot.lat,
        spot.lon,
        IBI_PHY_VARIABLES,
        max_radius_deg=max_radius_deg,
    )
    if cell is None:
        logger.warning(
            "Copernicus IBI PHY sin celda marina válida en radio %.2f° para '%s'",
            max_radius_deg,
            spot.id,
        )
        return {}, None

    if cell["shifted"]:
        logger.info(
            "Spot %s desplazado en malla Copernicus PHY a celda marina (%.4f, %.4f, dist=%.4f°)",
            spot.id,
            cell["lat"],
            cell["lon"],
            cell["distanceDeg"],
        )

    ds_point = surface_ds.isel({lat_dim: cell["latIndex"], lon_dim: cell["lonIndex"]})
    raw_times = ds_point[time_dim].values
    series = {var: _extract_1d_series(ds_point, var, time_dim) for var in IBI_PHY_VARIABLES}

    hourly: dict[str, dict[str, Any]] = {}
    for idx in range(len(raw_times)):
        hour_key = _to_madrid_hour_key(raw_times[idx])
        if hour_key is None:
            continue

        def _val(name: str) -> Optional[float]:
            arr = series.get(name)
            if arr is None or idx >= arr.size:
                return None
            return _safe_float(arr[idx])

        entry: dict[str, Any] = {}

        thetao = _val("thetao")
        if thetao is not None:
            temp_c = thetao - 273.15 if 250.0 <= thetao <= 320.0 else thetao
            if -2.0 <= temp_c <= 40.0:
                entry["waterTemp"] = round(temp_c, 2)

        uo = _val("uo")
        vo = _val("vo")
        if uo is not None and vo is not None and abs(uo) <= 20.0 and abs(vo) <= 20.0:
            speed_kmh, direction_deg = uv_to_speed_direction(uo, vo)
            entry["currentSpeed"] = speed_kmh
            entry["currentDirection"] = direction_deg

        if entry:
            hourly[hour_key] = entry

    return hourly, cell


def build_copernicus_three_hour_slots(
    wav_hourly: dict[str, dict[str, Any]],
    phy_hourly: dict[str, dict[str, Any]],
    horizon_hours: int = COPERNICUS_HORIZON_HOURS,
) -> tuple[dict[int, dict[str, Any]], Optional[str]]:
    """Muestrea series horarias WAV + PHY de Copernicus IBI en bloques de 3h (0..120h)."""
    all_keys = sorted(set(wav_hourly.keys()) | set(phy_hourly.keys()))
    if not all_keys:
        return {}, None

    first_date_key = all_keys[0][:10]
    start_dt = datetime.strptime(first_date_key, "%Y-%m-%d").replace(tzinfo=MADRID_TZ)

    max_slot_index = horizon_hours // SLOT_STEP_HOURS
    slots: dict[int, dict[str, Any]] = {}

    def _lookup_with_tolerance(series_map: dict[str, dict[str, Any]], target_dt: datetime) -> Optional[dict[str, Any]]:
        iso_key = target_dt.strftime("%Y-%m-%dT%H:00")
        point = series_map.get(iso_key)
        if point is not None:
            return point
        for delta_h in (-1, 1):
            alt_key = (target_dt + timedelta(hours=delta_h)).strftime("%Y-%m-%dT%H:00")
            if alt_key in series_map:
                return series_map[alt_key]
        return None

    for slot_index in range(max_slot_index + 1):
        hours_from_start = slot_index * SLOT_STEP_HOURS
        target_dt = start_dt + timedelta(hours=hours_from_start)

        wav_point = _lookup_with_tolerance(wav_hourly, target_dt)
        phy_point = _lookup_with_tolerance(phy_hourly, target_dt)
        if not wav_point and not phy_point:
            continue

        slot_data: dict[str, Any] = {
            "index": slot_index,
            "dayIndex": slot_index // 8,
            "dateKey": target_dt.strftime("%Y-%m-%d"),
            "hour": target_dt.hour,
            "hoursFromStart": hours_from_start,
        }
        if wav_point:
            slot_data.update(wav_point)
        if phy_point:
            slot_data.update(phy_point)

        slots[slot_index] = slot_data

    return slots, first_date_key


def _is_auth_error(exc: Exception) -> bool:
    message = f"{type(exc).__name__}: {exc}".lower()
    auth_tokens = (
        "401",
        "403",
        "unauthorized",
        "forbidden",
        "invalidcredentials",
        "invalid credentials",
        "authentication",
        "bad credentials",
        "wrong username",
        "wrong password",
        "login failed",
    )
    if any(token in message for token in auth_tokens):
        return True
    return "credential" in message and any(w in message for w in ("invalid", "wrong", "fail", "missing"))


class CopernicusIbiConnector(BaseConnector):
    """Conector regional IBI-MFC de Copernicus Marine Service (1 descarga por ciclo)."""

    name: str = "copernicus_ibi"
    display_name: str = "Copernicus IBI"
    priority: int = 25
    max_horizon_hours: Optional[int] = COPERNICUS_HORIZON_HOURS

    def __init__(
        self,
        username: Optional[str] = None,
        password: Optional[str] = None,
        wav_dataset_id: str = IBI_WAV_DATASET_ID,
        phy_dataset_id: str = IBI_PHY_DATASET_ID,
        phy_fallback_dataset_id: Optional[str] = IBI_PHY_FALLBACK_DATASET_ID,
        search_radius_deg: float = DEFAULT_SEARCH_RADIUS_DEG,
        cache_ttl_s: float = 10 * 60,
        dataset_opener: Optional[Callable[..., Any]] = None,
    ) -> None:
        self._explicit_username = username
        self._explicit_password = password
        self.wav_dataset_id = wav_dataset_id
        self.phy_dataset_id = phy_dataset_id
        self.phy_fallback_dataset_id = phy_fallback_dataset_id
        self.search_radius_deg = search_radius_deg
        self._cache_ttl_s = cache_ttl_s
        self._dataset_opener = dataset_opener

        self._cycle_lock = asyncio.Lock()
        self._cycle_cache: Optional[tuple[float, dict[str, dict[str, Any]]]] = None
        self._missing_creds_logged = False

    def _get_credentials(self) -> tuple[str, str]:
        username = (
            self._explicit_username.strip()
            if self._explicit_username is not None
            else os.getenv("COPERNICUS_USERNAME", "").strip()
        )
        password = (
            self._explicit_password.strip()
            if self._explicit_password is not None
            else os.getenv("COPERNICUS_PASSWORD", "").strip()
        )
        return username, password

    def begin_cycle(self) -> None:
        """Limpia la caché del ciclo para forzar una única descarga fresca al inicio de refresh_all_spots."""
        self._cycle_cache = None
        self._missing_creds_logged = False

    def end_cycle(self) -> None:
        """Libera la caché regional al terminar refresh_all_spots."""
        self._cycle_cache = None

    def _open_dataset_sync(self, **kwargs: Any) -> Any:
        if self._dataset_opener is not None:
            return self._dataset_opener(**kwargs)
        import copernicusmarine

        return copernicusmarine.open_dataset(**kwargs)

    def _load_regional_cycle_sync(
        self,
        username: str,
        password: str,
        extra_spot: Optional[Spot] = None,
    ) -> dict[str, dict[str, Any]]:
        today_madrid_00 = datetime.now(MADRID_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
        start_dt_utc = today_madrid_00.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        end_dt_utc = (
            today_madrid_00 + timedelta(hours=COPERNICUS_HORIZON_HOURS + SLOT_STEP_HOURS)
        ).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")

        target_spots = list(SPOTS)
        if extra_spot is not None and all(s.id != extra_spot.id for s in target_spots):
            target_spots.append(extra_spot)

        per_spot: dict[str, dict[str, Any]] = {
            spot.id: {
                "wavHourly": {},
                "wavCell": None,
                "wavDataset": self.wav_dataset_id,
                "phyHourly": {},
                "phyCell": None,
                "phyDataset": self.phy_dataset_id,
            }
            for spot in target_spots
        }

        common_kwargs: dict[str, Any] = {
            "minimum_longitude": BBOX_MIN_LON,
            "maximum_longitude": BBOX_MAX_LON,
            "minimum_latitude": BBOX_MIN_LAT,
            "maximum_latitude": BBOX_MAX_LAT,
            "start_datetime": start_dt_utc,
            "end_datetime": end_dt_utc,
            "username": username,
            "password": password,
        }

        auth_failed = False

        # 1) Oleaje espectral IBI (1 única descarga regional por ciclo)
        wav_ds = None
        try:
            wav_ds = self._open_dataset_sync(
                dataset_id=self.wav_dataset_id,
                variables=IBI_WAV_VARIABLES,
                **common_kwargs,
            )
            if hasattr(wav_ds, "load"):
                wav_ds = wav_ds.load()
            for spot in target_spots:
                wav_hourly, wav_cell = extract_wav_hourly_for_spot(
                    wav_ds,
                    spot,
                    max_radius_deg=self.search_radius_deg,
                )
                per_spot[spot.id]["wavHourly"] = wav_hourly
                per_spot[spot.id]["wavCell"] = wav_cell
        except Exception as exc:
            logger.warning(
                "Error abriendo dataset Copernicus IBI WAV (%s): %s",
                self.wav_dataset_id,
                exc,
            )
            if _is_auth_error(exc):
                auth_failed = True
        finally:
            if wav_ds is not None and callable(getattr(wav_ds, "close", None)):
                try:
                    wav_ds.close()
                except Exception:
                    pass

        if auth_failed:
            return per_spot

        # 2) Física superficial IBI opcional (temperatura del agua + corrientes)
        phy_attempts: list[tuple[str, dict[str, Any]]] = [(self.phy_dataset_id, {})]
        if self.phy_fallback_dataset_id and self.phy_fallback_dataset_id != self.phy_dataset_id:
            phy_attempts.append(
                (self.phy_fallback_dataset_id, {"minimum_depth": 0.0, "maximum_depth": 1.0})
            )

        for dataset_id, depth_kwargs in phy_attempts:
            phy_ds = None
            try:
                phy_ds = self._open_dataset_sync(
                    dataset_id=dataset_id,
                    variables=IBI_PHY_VARIABLES,
                    **common_kwargs,
                    **depth_kwargs,
                )
                if hasattr(phy_ds, "load"):
                    phy_ds = phy_ds.load()
                extracted_any = False
                for spot in target_spots:
                    phy_hourly, phy_cell = extract_phy_hourly_for_spot(
                        phy_ds,
                        spot,
                        max_radius_deg=self.search_radius_deg,
                    )
                    per_spot[spot.id]["phyHourly"] = phy_hourly
                    per_spot[spot.id]["phyCell"] = phy_cell
                    per_spot[spot.id]["phyDataset"] = dataset_id
                    if phy_hourly:
                        extracted_any = True
                if extracted_any:
                    break
            except Exception as exc:
                logger.warning(
                    "Error abriendo dataset opcional Copernicus IBI PHY (%s); se conservan datos de oleaje: %s",
                    dataset_id,
                    exc,
                )
                if _is_auth_error(exc):
                    break
            finally:
                if phy_ds is not None and callable(getattr(phy_ds, "close", None)):
                    try:
                        phy_ds.close()
                    except Exception:
                        pass

        return per_spot

    async def fetch_for_spot(self, spot: Spot) -> Optional[ConnectorPayload]:
        """Devuelve el recorte regional IBI normalizado para un spot sin repetir descargas."""
        username, password = self._get_credentials()
        if not username or not password:
            if not self._missing_creds_logged:
                logger.info(
                    "COPERNICUS_USERNAME o COPERNICUS_PASSWORD no configurados; se omite el conector Copernicus IBI."
                )
                self._missing_creds_logged = True
            return None

        now_utc = datetime.now(timezone.utc)
        fetched_at_ms = int(now_utc.timestamp() * 1000)

        async with self._cycle_lock:
            now_mono = time.monotonic()
            cache_valid = (
                self._cycle_cache is not None
                and (now_mono - self._cycle_cache[0]) < self._cache_ttl_s
                and spot.id in self._cycle_cache[1]
            )
            if not cache_valid:
                per_spot = await asyncio.to_thread(
                    self._load_regional_cycle_sync,
                    username,
                    password,
                    spot,
                )
                self._cycle_cache = (time.monotonic(), per_spot)
            spot_bundle = self._cycle_cache[1].get(spot.id) if self._cycle_cache else None

        if not spot_bundle:
            return None

        wav_hourly: dict[str, dict[str, Any]] = spot_bundle.get("wavHourly") or {}
        phy_hourly: dict[str, dict[str, Any]] = spot_bundle.get("phyHourly") or {}
        if not wav_hourly and not phy_hourly:
            return None

        slots, first_date_key = build_copernicus_three_hour_slots(
            wav_hourly=wav_hourly,
            phy_hourly=phy_hourly,
            horizon_hours=COPERNICUS_HORIZON_HOURS,
        )
        if not slots:
            logger.warning("Copernicus IBI no produjo tramos de 3h válidos para '%s'", spot.id)
            return None

        valid_time_iso = f"{first_date_key}T00:00:00" if first_date_key else now_utc.isoformat()

        raw_observations: list[dict[str, Any]] = []
        if wav_hourly:
            wav_cell = spot_bundle.get("wavCell") or {}
            raw_observations.append(
                {
                    "source": "copernicus_ibi_wav",
                    "validTime": valid_time_iso,
                    "payload": {
                        "dataset": spot_bundle.get("wavDataset") or self.wav_dataset_id,
                        "spotId": spot.id,
                        "requestedLat": spot.lat,
                        "requestedLon": spot.lon,
                        "resolvedLat": wav_cell.get("lat"),
                        "resolvedLon": wav_cell.get("lon"),
                        "cellDistanceDeg": wav_cell.get("distanceDeg"),
                        "hourly": wav_hourly,
                    },
                }
            )
        if phy_hourly:
            phy_cell = spot_bundle.get("phyCell") or {}
            raw_observations.append(
                {
                    "source": "copernicus_ibi_phy",
                    "validTime": valid_time_iso,
                    "payload": {
                        "dataset": spot_bundle.get("phyDataset") or self.phy_dataset_id,
                        "spotId": spot.id,
                        "requestedLat": spot.lat,
                        "requestedLon": spot.lon,
                        "resolvedLat": phy_cell.get("lat"),
                        "resolvedLon": phy_cell.get("lon"),
                        "cellDistanceDeg": phy_cell.get("distanceDeg"),
                        "hourly": phy_hourly,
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
