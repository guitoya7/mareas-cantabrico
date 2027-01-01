"""Tests unitarios e integración para el conector global ECMWF Open Data."""

from __future__ import annotations

import asyncio
import math
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pytest
import xarray as xr
from fastapi.testclient import TestClient

from server import main as server_main
from server.connectors import ecmwf_opendata as ecmwf_mod
from server.connectors.base import BaseConnector, ConnectorPayload
from server.connectors.ecmwf_opendata import (
    ECMWF_HORIZON_HOURS,
    EcmwfOpenDataConnector,
    build_ecmwf_three_hour_slots,
    estimate_gust_kmh,
    extract_grib_series_from_datasets,
    find_nearest_valid_cell,
    interpolate_series_to_3h,
    pressure_pa_to_hpa,
    slice_dataset_to_bbox,
    uv_to_wind_speed_direction,
)
from server.db import init_db
from server.engine import ForecastEngine
from server.models import Spot
from server.spots import SPOTS, get_spot_by_id

MADRID_TZ = ZoneInfo("Europe/Madrid")


def _ref_now_madrid() -> datetime:
    return datetime(2026, 12, 31, 10, 0, tzinfo=MADRID_TZ)


def _make_atmos_dataset(
    valid_dts: list[datetime],
    *,
    u_val: float = 5.0,
    v_val: float = -5.0,
    msl_val: float = 101500.0,
    gust_val: float | None = 11.0,
    descending_lat: bool = True,
    lon_0_360: bool = True,
) -> list[xr.Dataset]:
    lats = np.array([44.5, 44.25, 44.0, 43.75, 43.5, 43.25, 43.0], dtype=np.float64)
    if not descending_lat:
        lats = lats[::-1]
    lons = np.array([-8.25, -8.0, -7.75, -7.5, -7.25, -7.0, -6.75, -6.5, -6.25, -6.0, -5.75], dtype=np.float64)
    if lon_0_360:
        lons = np.mod(lons, 360.0)

    n_t, n_lat, n_lon = len(valid_dts), lats.size, lons.size
    steps = [np.timedelta64(int((dt - valid_dts[0]).total_seconds()), "s").astype("timedelta64[ns]") for dt in valid_dts]
    vt_arr = np.array([np.datetime64(dt.replace(tzinfo=None), "s") for dt in valid_dts], dtype="datetime64[ns]")

    u_data = np.full((n_t, n_lat, n_lon), u_val, dtype=np.float64)
    v_data = np.full((n_t, n_lat, n_lon), v_val, dtype=np.float64)
    msl_data = np.full((n_t, n_lat, n_lon), msl_val, dtype=np.float64)

    ds_uv = xr.Dataset(
        data_vars={
            "u10": (("step", "latitude", "longitude"), u_data, {"GRIB_shortName": "10u"}),
            "v10": (("step", "latitude", "longitude"), v_data, {"GRIB_shortName": "10v"}),
        },
        coords={
            "step": steps,
            "valid_time": ("step", vt_arr),
            "latitude": lats,
            "longitude": lons,
        },
    )
    ds_msl = xr.Dataset(
        data_vars={
            "msl": (("step", "latitude", "longitude"), msl_data, {"GRIB_shortName": "msl"}),
        },
        coords={
            "step": steps,
            "valid_time": ("step", vt_arr),
            "latitude": lats,
            "longitude": lons,
        },
    )
    out = [ds_uv, ds_msl]
    if gust_val is not None:
        g_data = np.full((n_t, n_lat, n_lon), gust_val, dtype=np.float64)
        out.append(
            xr.Dataset(
                data_vars={
                    "fg10": (("step", "latitude", "longitude"), g_data, {"GRIB_shortName": "10fg"}),
                },
                coords={
                    "step": steps,
                    "valid_time": ("step", vt_arr),
                    "latitude": lats,
                    "longitude": lons,
                },
            )
        )
    return out


def _make_wave_dataset(
    valid_dts: list[datetime],
    *,
    swh_val: float = 2.1,
    pp1d_val: float | None = 13.4,
    mwp_val: float = 11.2,
    mwd_val: float = 315.0,
) -> list[xr.Dataset]:
    lats = np.array([44.25, 44.0, 43.75, 43.5, 43.25], dtype=np.float64)
    lons = np.array([-8.0, -7.75, -7.5, -7.25, -7.0, -6.75, -6.5, -6.25, -6.0], dtype=np.float64)
    n_t, n_lat, n_lon = len(valid_dts), lats.size, lons.size
    steps = [np.timedelta64(int((dt - valid_dts[0]).total_seconds()), "s") for dt in valid_dts]
    vt_arr = np.array([np.datetime64(dt.replace(tzinfo=None), "s") for dt in valid_dts])

    swh = np.full((n_t, n_lat, n_lon), swh_val, dtype=np.float64)
    # 43.50°N y 43.25°N son tierra (NaN) en 0.25° para el Cantábrico
    swh[:, lats <= 43.5, :] = np.nan
    mwp = np.full((n_t, n_lat, n_lon), mwp_val, dtype=np.float64)
    mwp[:, lats <= 43.5, :] = np.nan
    mwd = np.full((n_t, n_lat, n_lon), mwd_val, dtype=np.float64)
    mwd[:, lats <= 43.5, :] = np.nan

    data_vars: dict[str, Any] = {
        "swh": (("step", "latitude", "longitude"), swh, {"GRIB_shortName": "swh"}),
        "mwp": (("step", "latitude", "longitude"), mwp, {"GRIB_shortName": "mwp"}),
        "mwd": (("step", "latitude", "longitude"), mwd, {"GRIB_shortName": "mwd"}),
    }
    if pp1d_val is not None:
        pp1d = np.full((n_t, n_lat, n_lon), pp1d_val, dtype=np.float64)
        pp1d[:, lats <= 43.5, :] = np.nan
        data_vars["pp1d"] = (("step", "latitude", "longitude"), pp1d, {"GRIB_shortName": "pp1d"})

    return [
        xr.Dataset(
            data_vars=data_vars,
            coords={
                "step": steps,
                "valid_time": ("step", vt_arr),
                "latitude": lats,
                "longitude": lons,
            },
        )
    ]


def test_engine_and_health_expose_global_connectors(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    engine = ForecastEngine()
    assert "ecmwf_opendata" in engine.active_connector_names
    assert "noaa_gfs" in engine.active_connector_names

    db_path = tmp_path / "health.db"
    monkeypatch.setenv("DB_PATH", str(db_path))
    init_db(db_path)

    with TestClient(server_main.app) as client:
        resp = client.get("/api/health")
    assert resp.status_code == 200
    body = resp.json()
    assert "ecmwf_opendata" in body["activeConnectors"]
    assert "noaa_gfs" in body["activeConnectors"]


def test_physics_conversions_and_gust_fallback() -> None:
    s = math.sqrt(0.5)
    cases = [
        (0.0, -10.0, 36.0, 0.0),
        (-10.0 * s, -10.0 * s, 36.0, 45.0),
        (-10.0, 0.0, 36.0, 90.0),
        (-10.0 * s, 10.0 * s, 36.0, 135.0),
        (0.0, 10.0, 36.0, 180.0),
        (10.0 * s, 10.0 * s, 36.0, 225.0),
        (10.0, 0.0, 36.0, 270.0),
        (10.0 * s, -10.0 * s, 36.0, 315.0),
        (0.0, 0.0, 0.0, 0.0),
    ]
    for u_ms, v_ms, exp_spd, exp_dir in cases:
        spd, deg = uv_to_wind_speed_direction(u_ms, v_ms)
        assert spd == exp_spd
        assert deg == exp_dir

    assert pressure_pa_to_hpa(101325.0) == 1013.2
    assert pressure_pa_to_hpa(1005.4) == 1005.4
    assert pressure_pa_to_hpa(70000.0) is None
    assert pressure_pa_to_hpa(115000.0) is None
    assert pressure_pa_to_hpa(float("nan")) is None

    # Racha real vs estimación conservadora (1.30x)
    assert estimate_gust_kmh(20.0, 8.0) == 28.8
    assert estimate_gust_kmh(20.0, 4.0) == 20.0
    assert estimate_gust_kmh(20.0, None) == 26.0
    assert estimate_gust_kmh(20.0, 0.0) == 26.0


def test_bbox_slicing_descending_lat_and_0_360_lon() -> None:
    dt = datetime(2026, 12, 31, 0, 0, tzinfo=timezone.utc)
    ds = _make_atmos_dataset([dt], descending_lat=True, lon_0_360=True)[0]
    sliced = slice_dataset_to_bbox(ds)
    assert sliced is not None
    _sub, _lat_n, _lon_n, sub_lats, sub_lons = sliced
    assert sub_lats.size > 0
    assert sub_lons.size > 0
    assert float(sub_lats.min()) >= 43.2
    assert float(sub_lats.max()) <= 44.2
    assert float(sub_lons.min()) >= -8.0
    assert float(sub_lons.max()) <= -6.0


def test_marine_cell_fallback_prioritizes_north_northwest() -> None:
    grid_lat = np.array([44.0, 43.75, 43.5, 43.25], dtype=np.float64)
    grid_lon = np.array([-7.25, -7.0, -6.75], dtype=np.float64)
    # Fila 43.5 y 43.25 son tierra (False); 43.75 y 44.0 son mar (True)
    valid = np.array(
        [
            [True, True, True],
            [True, True, True],
            [False, False, False],
            [False, False, False],
        ]
    )
    picked = find_nearest_valid_cell(valid, grid_lat, grid_lon, 43.576, -6.944)
    assert picked is not None
    _i, _j, rlat, rlon, shifted = picked
    assert shifted is True
    assert rlat == 43.75
    assert rlon == -7.0

    # Extracción wave real sobre todos los spots desde 0.25° con tierra en 43.50°N
    dt = datetime(2026, 12, 31, 3, 0, tzinfo=timezone.utc)
    ds_list = _make_wave_dataset([dt], swh_val=2.4, pp1d_val=None, mwp_val=12.3, mwd_val=320.0)
    per_spot, coords = extract_grib_series_from_datasets(ds_list, SPOTS, stream="wave")
    for spot in SPOTS:
        assert spot.id in per_spot
        point = per_spot[spot.id]["2026-12-31T03:00Z"]
        assert point["waveHeight"] == 2.4
        assert point["wavePeriod"] == 12.3  # fallback a mwp si falta pp1d
        assert point["waveDirection"] == 320.0
        assert coords[spot.id][0] >= 43.75


def test_atmos_marine_cell_avoids_land_for_tapia_and_luarca() -> None:
    dt = datetime(2026, 12, 31, 6, 0, tzinfo=timezone.utc)
    ds_list = _make_atmos_dataset([dt], u_val=10.0, v_val=0.0, msl_val=101200.0, gust_val=14.0)
    # Simular viento frenado por fricción terrestre en <= 43.50° N (3 m/s) frente a mar abierto (10 m/s en >= 43.75° N)
    ds_uv = ds_list[0]
    lats = ds_uv["latitude"].values
    land_mask = lats <= 43.50
    ds_uv["u10"].values[:, land_mask, :] = 3.0

    per_spot, coords = extract_grib_series_from_datasets(ds_list, SPOTS, stream="oper")
    for spot_id in ("tapia", "luarca"):
        assert coords[spot_id][0] >= 43.75
        assert per_spot[spot_id]["2026-12-31T06:00Z"]["windSpeed"] == pytest.approx(36.0, abs=0.1)

    for spot in SPOTS:
        assert coords[spot.id][0] >= 43.75
        assert per_spot[spot.id]["2026-12-31T06:00Z"]["windSpeed"] == pytest.approx(36.0, abs=0.1)


def test_interpolate_6h_to_3h_scalars_and_circular_angles() -> None:
    raw = {
        "2026-12-31T12:00Z": {
            "windSpeed": 10.0,
            "windGust": 14.0,
            "windDirection": 350.0,
            "pressure": 1010.0,
            "waveHeight": 1.0,
            "wavePeriod": 10.0,
            "waveDirection": 355.0,
        },
        "2026-12-31T18:00Z": {
            "windSpeed": 20.0,
            "windGust": 26.0,
            "windDirection": 10.0,
            "pressure": 1020.0,
            "waveHeight": 2.0,
            "wavePeriod": 14.0,
            "waveDirection": 15.0,
        },
    }
    interp = interpolate_series_to_3h(raw)
    mid = interp["2026-12-31T15:00Z"]
    assert mid["windSpeed"] == 15.0
    assert mid["windGust"] == 20.0
    assert mid["pressure"] == 1015.0
    assert mid["waveHeight"] == 1.5
    assert mid["wavePeriod"] == 12.0
    assert mid["windDirection"] == 0.0
    assert mid["waveDirection"] == 5.0


def test_temp_dir_cleanup_mirror_fallback_and_run_rollback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(ecmwf_mod, "is_ecmwf_stack_available", lambda: (True, None))
    audit_dir = tmp_path / "ecmwf_audit"
    audit_dir.mkdir()

    calls: list[dict[str, Any]] = []
    run_ok_dt = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
    run_latest_dt = datetime(2026, 12, 31, 0, 0, tzinfo=timezone.utc)

    def fake_extract(grib_path: Path, spots: list[Spot], *, stream: str) -> Any:
        tag = grib_path.read_text(encoding="utf-8")
        if tag == "FAIL_PARSE":
            idx_path = grib_path.with_name(grib_path.name + ".abc.idx")
            idx_path.write_text("idx", encoding="utf-8")
            raise RuntimeError("cfgrib boom")
        if stream == "oper":
            step_str = tag.split(":", 1)[1]
            steps = [int(s) for s in step_str.split(",")]
            dts = [run_ok_dt + timedelta(hours=h) for h in steps]
            ds_list = _make_atmos_dataset(dts, u_val=4.0, v_val=-3.0, msl_val=101800.0, gust_val=None)
            return extract_grib_series_from_datasets(ds_list, spots, stream="oper")
        step_str = tag.split(":", 1)[1]
        steps = [int(s) for s in step_str.split(",")]
        dts = [run_ok_dt + timedelta(hours=h) for h in steps]
        ds_list = _make_wave_dataset(dts, swh_val=1.8, pp1d_val=11.5, mwd_val=305.0)
        return extract_grib_series_from_datasets(ds_list, spots, stream="wave")

    monkeypatch.setattr(ecmwf_mod, "_extract_from_grib_file", fake_extract)

    class FakeClient:
        def __init__(self, mirror: str) -> None:
            self.mirror = mirror

        def latest(self, stream: str, type: str, step: int) -> datetime:
            return run_latest_dt

        def retrieve(self, **kwargs: Any) -> None:
            calls.append({"mirror": self.mirror, **kwargs})
            if self.mirror == "ecmwf":
                raise RuntimeError("ecmwf mirror down")
            target = Path(kwargs["target"])
            if self.mirror == "azure" and kwargs["date"] == "2026-12-31":
                target.write_text("FAIL_PARSE", encoding="utf-8")
                return
            step_arg = kwargs["step"]
            steps = step_arg if isinstance(step_arg, list) else [step_arg]
            target.write_text(f"{kwargs['stream']}:{','.join(map(str, steps))}", encoding="utf-8")

    connector = EcmwfOpenDataConnector(
        sources=("ecmwf", "azure", "aws"),
        temp_dir=audit_dir,
        client_factory=FakeClient,
        reference_now_madrid=_ref_now_madrid(),
        chunk_size=24,
    )
    tapia = get_spot_by_id("tapia")
    assert tapia is not None
    payload = asyncio.run(connector.fetch_for_spot(tapia))

    assert payload is not None
    assert payload["source"] == "ECMWF Open Data"
    assert payload["horizonHours"] == ECMWF_HORIZON_HOURS
    assert len(payload["slots"]) > 50
    assert {obs["source"] for obs in payload["rawObservations"]} == {"ecmwf_ifs", "ecmwf_wam"}
    assert any(c["mirror"] == "ecmwf" for c in calls)
    assert any(c["mirror"] == "azure" and c["date"] == "2026-12-30" for c in calls)
    # Verifica que NO quedó ningún temporal ni .idx tras éxito ni tras FAIL_PARSE
    assert list(audit_dir.iterdir()) == []


def test_ecmwf_stack_missing_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        ecmwf_mod,
        "is_ecmwf_stack_available",
        lambda: (False, "OSError: libeccodes missing"),
    )
    connector = EcmwfOpenDataConnector()
    tapia = get_spot_by_id("tapia")
    assert tapia is not None
    assert asyncio.run(connector.fetch_for_spot(tapia)) is None


def test_build_slots_aligns_cet_and_interpolates_150_240h() -> None:
    base = datetime(2026, 12, 31, 0, 0, tzinfo=timezone.utc)
    atmos = {
        (base + timedelta(hours=h)).strftime("%Y-%m-%dT%H:00Z"): {
            "windSpeed": 10.0 + h * 0.1,
            "windGust": 13.0 + h * 0.1,
            "windDirection": 280.0,
            "pressure": 1012.0 + (h % 24) * 0.1,
        }
        for h in (list(range(0, 145, 3)) + list(range(150, 241, 6)))
    }
    wave = {
        (base + timedelta(hours=h)).strftime("%Y-%m-%dT%H:00Z"): {
            "waveHeight": 1.5 + (h / 100.0),
            "wavePeriod": 11.0 + (h % 12) * 0.2,
            "waveDirection": 310.0,
        }
        for h in (list(range(0, 145, 3)) + list(range(150, 241, 6)))
    }
    slots, first_date = build_ecmwf_three_hour_slots(
        interpolate_series_to_3h(atmos),
        interpolate_series_to_3h(wave),
        reference_now_madrid=_ref_now_madrid(),
    )
    assert first_date == "2026-12-31"
    assert 0 in slots
    assert 80 in slots
    assert slots[80]["waveHeight"] > slots[0]["waveHeight"]
    assert slots[52]["windSpeed"] != slots[50]["windSpeed"]


class _StaticFakeConnector(BaseConnector):
    def __init__(self, name: str, display_name: str, priority: int, horizon: int, slots: dict[int, dict[str, Any]], raw_obs: list[dict[str, Any]] | None = None) -> None:
        self.name = name
        self.display_name = display_name
        self.priority = priority
        self.max_horizon_hours = horizon
        self._slots = slots
        self._raw_obs = raw_obs

    async def fetch_for_spot(self, spot: Spot) -> ConnectorPayload | None:
        out: ConnectorPayload = {
            "source": self.display_name,
            "fetchedAt": 1700000000000,
            "horizonHours": self.max_horizon_hours,
            "slots": self._slots,
        }
        if self._raw_obs is not None:
            out["rawObservations"] = self._raw_obs
        return out


def test_engine_tiered_16_day_merge_no_dilution_and_no_freeze(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "merge16.db"
    monkeypatch.setenv("DB_PATH", str(db_path))
    init_db(db_path)

    base_date = datetime(2026, 12, 31, 0, 0, tzinfo=MADRID_TZ)

    def mk_slot(idx: int, wh: float, wp: float, wd: float, ws: float, wg: float, wdir: float, pres: float) -> dict[str, Any]:
        dt = base_date + timedelta(hours=idx * 3)
        return {
            "index": idx,
            "dayIndex": idx // 8,
            "dateKey": dt.strftime("%Y-%m-%d"),
            "hour": dt.hour,
            "hoursFromStart": idx * 3,
            "waveHeight": wh,
            "wavePeriod": wp,
            "waveDirection": wd,
            "windSpeed": ws,
            "windGust": wg,
            "windDirection": wdir,
            "pressure": pres,
        }

    # Regional 0-96h (slots 0..32)
    mg_slots = {i: mk_slot(i, 2.0, 12.0, 310.0, 15.0, 22.0, 280.0, 1018.0) for i in range(33)}
    # ECMWF 0-240h (slots 0..80) con valores distintos en 0-96h para comprobar NO dilución
    ecmwf_slots = {i: mk_slot(i, 5.0, 16.0, 300.0, 40.0, 50.0, 200.0, 995.0) for i in range(33)}
    for i in range(33, 81):
        ecmwf_slots[i] = mk_slot(i, 1.0 + i * 0.02, 10.0, 300.0, 10.0 + i * 0.2, 14.0 + i * 0.2, 350.0, 1010.0)
    # NOAA 0-381h (slots 0..127)
    noaa_slots = {i: mk_slot(i, 6.0, 18.0, 290.0, 50.0, 60.0, 180.0, 990.0) for i in range(33)}
    for i in range(33, 128):
        noaa_slots[i] = mk_slot(i, 2.0 + i * 0.02, 14.0, 320.0, 20.0 + i * 0.2, 26.0 + i * 0.2, 10.0, 1020.0)

    engine = ForecastEngine(
        connectors=[
            _StaticFakeConnector("meteogalicia", "MeteoGalicia", 10, 96, mg_slots),
            _StaticFakeConnector(
                "ecmwf_opendata",
                "ECMWF Open Data",
                40,
                240,
                ecmwf_slots,
                raw_obs=[
                    {"source": "ecmwf_ifs", "validTime": "2026-12-31T00:00:00Z", "payload": {"ok": True}},
                    {"source": "ecmwf_wam", "validTime": "2026-12-31T00:00:00Z", "payload": {"ok": True}},
                ],
            ),
            _StaticFakeConnector(
                "noaa_gfs",
                "NOAA GFS",
                50,
                384,
                noaa_slots,
                raw_obs=[
                    {"source": "noaa_gfs", "validTime": "2026-12-31T00:00:00Z", "payload": {"ok": True}},
                    {"source": "noaa_gfs_wave", "validTime": "2026-12-31T00:00:00Z", "payload": {"ok": True}},
                ],
            ),
        ]
    )

    monkeypatch.setattr(server_main, "engine", engine)
    with TestClient(server_main.app) as client:
        r_ref = client.post("/api/refresh")
        assert r_ref.status_code == 200
        r_fc = client.get("/api/forecast/tapia")
        assert r_fc.status_code == 200
        data = r_fc.json()

    assert len(data["slots"]) == 128
    assert len(data["days"]) == 16
    assert "MeteoGalicia" in data["sourcesUsed"]
    assert "ECMWF Open Data" in data["sourcesUsed"]
    assert "NOAA GFS" in data["sourcesUsed"]

    # Slot 0 (0-48h): ponderado MeteoGalicia (w=1.0) > ECMWF (w=0.2) > NOAA (w=0.15)
    assert data["slots"][0]["waveHeight"] == 2.89
    assert data["slots"][0]["windSpeed"] == 22.6
    assert data["slots"][0]["pressure"] == 1011.5

    # Slot 48 (día 6, >120h): ponderado ECMWF (w=0.75) + NOAA (w=0.25)
    s48 = data["slots"][48]
    assert s48["waveHeight"] == pytest.approx(2.21)
    assert s48["windSpeed"] == pytest.approx(22.1)
    assert s48["windDirection"] == 355.0  # media circular ponderada (350° w=0.75, 10° w=0.25)
    assert s48["pressure"] == 1012.5

    # Días 11..16 (slots 81..127) cubiertos por NOAA con valores crecientes (sin congelar)
    late_waves = {s["waveHeight"] for s in data["slots"][81:128]}
    assert len(late_waves) > 20

    # raw_observations almacena los 4 orígenes esperados
    conn = sqlite3.connect(str(db_path))
    try:
        rows = {r[0] for r in conn.execute("SELECT DISTINCT source FROM raw_observations").fetchall()}
    finally:
        conn.close()
    assert {"ecmwf_ifs", "ecmwf_wam", "noaa_gfs", "noaa_gfs_wave"}.issubset(rows)
