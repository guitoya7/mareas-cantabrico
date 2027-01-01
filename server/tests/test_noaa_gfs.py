"""Tests unitarios e integración para el conector global NOAA GFS / GFS-Wave."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import httpx
import numpy as np
import pytest
import xarray as xr
from fastapi.testclient import TestClient

from server import main as server_main
from server.connectors import noaa_gfs as noaa_mod
from server.connectors.base import BaseConnector, ConnectorPayload
from server.connectors.noaa_gfs import (
    NOAA_FORECAST_STEPS,
    NOAA_HORIZON_HOURS,
    NoaaGfsConnector,
    build_gfs_atmos_url,
    build_gfswave_url,
    decode_nomads_grib_bytes,
    extract_nomads_points_from_datasets,
    interpolate_series_to_3h,
)
from server.db import init_db
from server.engine import ForecastEngine
from server.models import Spot
from server.spots import SPOTS, get_spot_by_id

MADRID_TZ = ZoneInfo("Europe/Madrid")


def _ref_now_madrid() -> datetime:
    return datetime(2026, 12, 31, 10, 0, tzinfo=MADRID_TZ)


def _fake_gfs_atmos_datasets(step_h: int) -> list[xr.Dataset]:
    lats = np.array([44.25, 44.0, 43.75, 43.5, 43.25], dtype=np.float64)
    lons = np.array([-8.0, -7.75, -7.5, -7.25, -7.0, -6.75, -6.5, -6.25, -6.0], dtype=np.float64)
    shape = (lats.size, lons.size)
    u = np.full(shape, 3.0 + (step_h % 24) * 0.2, dtype=np.float64)
    v = np.full(shape, -4.0 - (step_h // 48) * 0.3, dtype=np.float64)
    gust = np.full(shape, 9.0 + (step_h % 36) * 0.1, dtype=np.float64)
    prmsl = np.full(shape, 101200.0 + (step_h % 72) * 15.0, dtype=np.float64)

    return [
        xr.Dataset(
            data_vars={
                "u10": (("latitude", "longitude"), u, {"GRIB_shortName": "10u", "GRIB_typeOfLevel": "heightAboveGround"}),
                "v10": (("latitude", "longitude"), v, {"GRIB_shortName": "10v", "GRIB_typeOfLevel": "heightAboveGround"}),
            },
            coords={"latitude": lats, "longitude": lons},
        ),
        xr.Dataset(
            data_vars={
                "gust": (("latitude", "longitude"), gust, {"GRIB_shortName": "gust", "GRIB_typeOfLevel": "surface"}),
            },
            coords={"latitude": lats, "longitude": lons},
        ),
        xr.Dataset(
            data_vars={
                "prmsl": (("latitude", "longitude"), prmsl, {"GRIB_shortName": "prmsl", "GRIB_typeOfLevel": "meanSea"}),
            },
            coords={"latitude": lats, "longitude": lons},
        ),
    ]


def _fake_gfswave_datasets(step_h: int) -> list[xr.Dataset]:
    lats = np.array([44.2, 43.9, 43.68, 43.5, 43.2], dtype=np.float64)
    lons = np.array([-8.1, -7.7, -7.3, -6.9, -6.5, -6.1], dtype=np.float64)
    shape = (lats.size, lons.size)
    swh = np.full(shape, 1.4 + (step_h / 200.0), dtype=np.float64)
    per = np.full(shape, 10.5 + (step_h % 24) * 0.1, dtype=np.float64)
    wdir = np.full(shape, (300.0 + step_h * 0.2) % 360.0, dtype=np.float64)
    # Tierra en <= 43.5
    swh[lats <= 43.5, :] = np.nan
    per[lats <= 43.5, :] = np.nan
    wdir[lats <= 43.5, :] = np.nan
    return [
        xr.Dataset(
            data_vars={
                "swh": (("latitude", "longitude"), swh, {"GRIB_shortName": "swh"}),
                "perpw": (("latitude", "longitude"), per, {"GRIB_shortName": "perpw"}),
                "dirpw": (("latitude", "longitude"), wdir, {"GRIB_shortName": "dirpw"}),
            },
            coords={"latitude": lats, "longitude": lons},
        )
    ]


def test_nomads_urls_always_crop_cantabrico() -> None:
    run_dt = datetime(2026, 12, 31, 0, 0, tzinfo=timezone.utc)
    gfs_url = build_gfs_atmos_url(noaa_mod.DEFAULT_GFS_FILTER_URL, run_dt, 240)
    q = parse_qs(urlparse(gfs_url).query, keep_blank_values=True)
    assert "subregion" in q
    assert q["leftlon"] == ["-8.2"]
    assert q["rightlon"] == ["-5.8"]
    assert q["toplat"] == ["44.3"]
    assert q["bottomlat"] == ["43.1"]
    assert q["var_UGRD"] == ["on"]
    assert q["var_VGRD"] == ["on"]
    assert q["var_GUST"] == ["on"]
    assert q["var_PRMSL"] == ["on"]
    assert q["file"] == ["gfs.t00z.pgrb2.0p25.f240"]

    wav_url = build_gfswave_url(noaa_mod.DEFAULT_GFSWAVE_FILTER_URL, run_dt, 384, "global.0p16")
    qw = parse_qs(urlparse(wav_url).query, keep_blank_values=True)
    assert "subregion" in qw
    assert qw["leftlon"] == ["-8.2"]
    assert qw["rightlon"] == ["-5.8"]
    assert qw["toplat"] == ["44.3"]
    assert qw["bottomlat"] == ["43.1"]
    assert qw["var_HTSGW"] == ["on"]
    assert qw["var_PERPW"] == ["on"]
    assert qw["var_DIRPW"] == ["on"]
    assert qw["file"] == ["gfswave.t00z.global.0p16.f384.grib2"]


def test_nomads_extract_and_cleanup_on_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    audit_dir = tmp_path / "noaa_audit"
    audit_dir.mkdir()
    spot = get_spot_by_id("tapia")
    assert spot is not None

    vals, coords = extract_nomads_points_from_datasets(_fake_gfswave_datasets(12), [spot], kind="wave")
    assert vals["tapia"]["waveHeight"] == pytest.approx(1.46, abs=0.01)
    assert coords["tapia"][0] >= 43.68

    import cfgrib

    def failing_open(*args: Any, **kwargs: Any) -> Any:
        grib_p = Path(args[0])
        grib_p.with_name(grib_p.name + ".idx").write_bytes(b"idx")
        raise RuntimeError("cfgrib read error")

    monkeypatch.setattr(cfgrib, "open_datasets", failing_open)
    with pytest.raises(RuntimeError, match="cfgrib read error"):
        decode_nomads_grib_bytes(b"GRIB0000000000000000", [spot], kind="atmos", temp_dir=audit_dir)
    assert list(audit_dir.iterdir()) == []


def test_noaa_atmos_marine_cell_avoids_land_for_tapia_and_luarca() -> None:
    ds_list = _fake_gfs_atmos_datasets(0)
    ds_uv = ds_list[0]
    lats = ds_uv["latitude"].values
    # Mar abierto (>= 43.75° N): u=10 m/s, v=0 (36 km/h); tierra (<= 43.50° N): u=2 m/s, v=0 (7.2 km/h)
    ds_uv["u10"].values[:, :] = 10.0
    ds_uv["v10"].values[:, :] = 0.0
    ds_uv["u10"].values[lats <= 43.50, :] = 2.0

    vals, coords = extract_nomads_points_from_datasets(ds_list, SPOTS, kind="atmos")
    for spot_id in ("tapia", "luarca"):
        assert coords[spot_id][0] >= 43.75
        assert vals[spot_id]["windSpeed"] == pytest.approx(36.0, abs=0.1)

    for spot in SPOTS:
        assert coords[spot.id][0] >= 43.75
        assert vals[spot.id]["windSpeed"] == pytest.approx(36.0, abs=0.1)


def test_nomads_rollback_6h_grid_fallback_and_full_384h(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(noaa_mod, "is_eccodes_cfgrib_available", lambda: (True, None))
    audit_dir = tmp_path / "noaa_cycle"
    audit_dir.mkdir()

    requested_urls: list[str] = []
    request_times: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        request_times.append(time.monotonic())
        q = parse_qs(urlparse(url).query, keep_blank_values=True)
        assert "subregion" in q
        assert q["leftlon"] == ["-8.2"] and q["rightlon"] == ["-5.8"]
        assert q["toplat"] == ["44.3"] and q["bottomlat"] == ["43.1"]

        dir_val = q["dir"][0]
        fname = q["file"][0]

        # La corrida más reciente (20261231/06) devuelve HTML / 404 para probar retroceso -6h
        if "20261231/06" in dir_val:
            return httpx.Response(200, content=b"<html>still publishing</html>")

        # Forzar fallback global.0p16 -> global.0p25 en wave
        if "global.0p16" in fname:
            return httpx.Response(404, content=b"not found")

        if "gfs.t00z.pgrb2.0p25.f" in fname:
            step_h = int(fname.split(".f")[1])
            return httpx.Response(200, content=f"GRIB_ATMOS_{step_h:03d}_PAD".encode("ascii"))

        if "gfswave.t00z.global.0p25.f" in fname:
            step_h = int(fname.split(".f")[1].split(".")[0])
            return httpx.Response(200, content=f"GRIB_WAVE_{step_h:03d}_PAD".encode("ascii"))

        return httpx.Response(404)

    def fake_decode(raw_bytes: bytes, spots: list[Spot], *, kind: str, temp_dir: Any = None) -> Any:
        text = raw_bytes.decode("ascii")
        step_h = int(text.split("_")[2])
        if kind == "atmos":
            return extract_nomads_points_from_datasets(_fake_gfs_atmos_datasets(step_h), spots, kind="atmos")
        return extract_nomads_points_from_datasets(_fake_gfswave_datasets(step_h), spots, kind="wave")

    monkeypatch.setattr(noaa_mod, "decode_nomads_grib_bytes", fake_decode)

    async def _run() -> ConnectorPayload | None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            connector = NoaaGfsConnector(
                client=client,
                temp_dir=audit_dir,
                timeout_seconds=15.0,
                request_delay_seconds=0.0,
                reference_now_madrid=_ref_now_madrid(),
            )
            tapia = get_spot_by_id("tapia")
            assert tapia is not None
            return await connector.fetch_for_spot(tapia)

    payload = asyncio.run(_run())
    assert payload is not None
    assert payload["source"] == "NOAA GFS"
    assert payload["horizonHours"] == NOAA_HORIZON_HOURS
    assert len(payload["slots"]) == 128
    assert {obs["source"] for obs in payload["rawObservations"]} == {"noaa_gfs", "noaa_gfs_wave"}
    # Días 6..16 deben variar realmente (no congelados)
    late_waves = {payload["slots"][i]["waveHeight"] for i in range(40, 128)}
    assert len(late_waves) > 30
    decoded_dirs = [parse_qs(urlparse(u).query)["dir"][0] for u in requested_urls]
    assert any("20261231/06" in d for d in decoded_dirs)
    assert any("20261231/00" in d for d in decoded_dirs)
    assert any("global.0p25" in u for u in requested_urls)
    assert list(audit_dir.iterdir()) == []


def test_noaa_rate_limit_delay_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(noaa_mod, "is_eccodes_cfgrib_available", lambda: (True, None))
    timestamps: list[float] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        timestamps.append(time.monotonic())
        return httpx.Response(404)

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            connector = NoaaGfsConnector(
                client=client,
                timeout_seconds=15.0,
                request_delay_seconds=0.05,
                reference_now_madrid=_ref_now_madrid(),
            )
            # Dos llamadas directas a _rate_limited_get
            await connector._rate_limited_get(client, "https://example.invalid/1")
            await connector._rate_limited_get(client, "https://example.invalid/2")

    asyncio.run(_run())
    assert len(timestamps) == 2
    assert (timestamps[1] - timestamps[0]) >= 0.04


def test_noaa_steps_and_resilience_in_refresh(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    assert 0 in NOAA_FORECAST_STEPS
    assert 240 in NOAA_FORECAST_STEPS
    assert 243 not in NOAA_FORECAST_STEPS
    assert 246 in NOAA_FORECAST_STEPS
    assert 384 in NOAA_FORECAST_STEPS

    # Interpolación 6h->3h en bloque final 378..384
    raw = {
        "2027-01-15T18:00Z": {"waveHeight": 2.0, "wavePeriod": 12.0, "waveDirection": 350.0},
        "2027-01-16T00:00Z": {"waveHeight": 3.0, "wavePeriod": 14.0, "waveDirection": 10.0},
    }
    interp = interpolate_series_to_3h(raw)
    assert interp["2027-01-15T21:00Z"]["waveHeight"] == 2.5
    assert interp["2027-01-15T21:00Z"]["waveDirection"] == 0.0

    # Si un conector falla en /api/refresh, el otro sigue aportando datos sin tumbar la respuesta
    class FailingConnector(BaseConnector):
        name = "ecmwf_opendata"
        display_name = "ECMWF Open Data"
        priority = 40
        max_horizon_hours = 240

        async def fetch_for_spot(self, spot: Spot) -> ConnectorPayload | None:
            raise RuntimeError("eccodes crash")

    class HealthyNoaa(BaseConnector):
        name = "noaa_gfs"
        display_name = "NOAA GFS"
        priority = 50
        max_horizon_hours = 384

        async def fetch_for_spot(self, spot: Spot) -> ConnectorPayload | None:
            base_date = datetime(2026, 12, 31, 0, 0, tzinfo=MADRID_TZ)
            slots = {
                i: {
                    "index": i,
                    "dayIndex": i // 8,
                    "dateKey": (base_date + timedelta(hours=i * 3)).strftime("%Y-%m-%d"),
                    "hour": (base_date + timedelta(hours=i * 3)).hour,
                    "hoursFromStart": i * 3,
                    "waveHeight": round(1.2 + i * 0.01, 2),
                    "wavePeriod": 11.0,
                    "waveDirection": 310.0,
                    "windSpeed": round(12.0 + i * 0.1, 1),
                    "windGust": round(16.0 + i * 0.1, 1),
                    "windDirection": 280.0,
                    "pressure": 1015.0,
                }
                for i in range(128)
            }
            return {
                "source": "NOAA GFS",
                "fetchedAt": 1700000000000,
                "horizonHours": 384,
                "slots": slots,
                "rawObservations": [
                    {"source": "noaa_gfs", "validTime": "2026-12-31T00:00:00Z", "payload": {"ok": True}},
                    {"source": "noaa_gfs_wave", "validTime": "2026-12-31T00:00:00Z", "payload": {"ok": True}},
                ],
            }

    db_path = tmp_path / "resilience.db"
    monkeypatch.setenv("DB_PATH", str(db_path))
    init_db(db_path)
    monkeypatch.setattr(server_main, "engine", ForecastEngine(connectors=[FailingConnector(), HealthyNoaa()]))

    with TestClient(server_main.app) as client:
        r_ref = client.post("/api/refresh")
        assert r_ref.status_code == 200
        assert len(r_ref.json()["updatedSpots"]) == len(SPOTS)
        r_fc = client.get("/api/forecast/tapia")
        assert r_fc.status_code == 200
        data = r_fc.json()

    assert "NOAA GFS" in data["sourcesUsed"]
    assert "ECMWF Open Data" not in data["sourcesUsed"]
    assert len(data["days"]) == 16

    conn = sqlite3.connect(str(db_path))
    try:
        rows = {r[0] for r in conn.execute("SELECT DISTINCT source FROM raw_observations").fetchall()}
    finally:
        conn.close()
    assert {"noaa_gfs", "noaa_gfs_wave"}.issubset(rows)
