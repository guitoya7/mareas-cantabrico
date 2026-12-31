"""Tests unitarios e integración para el conector regional Copernicus Marine (IBI-MFC)."""

from __future__ import annotations

import logging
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
from server.connectors.base import BaseConnector, ConnectorPayload
from server.connectors.copernicus_ibi import (
    BBOX_MAX_LAT,
    BBOX_MAX_LON,
    BBOX_MIN_LAT,
    BBOX_MIN_LON,
    IBI_PHY_DATASET_ID,
    IBI_PHY_FALLBACK_DATASET_ID,
    IBI_WAV_DATASET_ID,
    CopernicusIbiConnector,
    extract_wav_hourly_for_spot,
    find_nearest_marine_cell,
    uv_to_speed_direction,
)
from server.db import init_db
from server.engine import ForecastEngine
from server.models import Spot
from server.spots import SPOTS, get_spot_by_id

MADRID_TZ = ZoneInfo("Europe/Madrid")


class _TrackedDataset:
    """Envuelve un xarray.Dataset para verificar llamadas a load() y close()."""

    def __init__(self, ds: xr.Dataset, label: str, closed_log: list[str]) -> None:
        self._ds = ds
        self._label = label
        self._closed_log = closed_log

    def load(self) -> "_TrackedDataset":
        self._ds = self._ds.load()
        return self

    def close(self) -> None:
        self._closed_log.append(self._label)
        self._ds.close()

    def __getitem__(self, key: Any) -> Any:
        return self._ds[key]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ds, name)


def _today_madrid_start() -> datetime:
    return datetime.now(MADRID_TZ).replace(hour=0, minute=0, second=0, microsecond=0)


def _build_grid() -> tuple[np.ndarray, np.ndarray]:
    lats = np.round(np.arange(BBOX_MIN_LAT, BBOX_MAX_LAT + 0.001, 0.027), 4)
    lons = np.round(np.arange(BBOX_MIN_LON, BBOX_MAX_LON + 0.001, 0.027), 4)
    return lats, lons


def _build_synthetic_wav_dataset(
    *,
    hours: int = 121,
    land_mask: np.ndarray | None = None,
    include_vtpk: bool = True,
    vtpk_nan: bool = False,
) -> xr.Dataset:
    lats, lons = _build_grid()
    start_utc = _today_madrid_start().astimezone(timezone.utc)
    times = np.array(
        [np.datetime64((start_utc + timedelta(hours=h)).replace(tzinfo=None), "s") for h in range(hours)]
    )
    shape = (len(times), len(lats), len(lons))

    def _fill(value: float) -> np.ndarray:
        arr = np.full(shape, value, dtype=float)
        if land_mask is not None:
            arr[:, land_mask] = np.nan
        return arr

    data_vars: dict[str, tuple[tuple[str, str, str], np.ndarray]] = {
        "VHM0": (("time", "latitude", "longitude"), _fill(2.2)),
        "VTM02": (("time", "latitude", "longitude"), _fill(10.5)),
        "VMDR": (("time", "latitude", "longitude"), _fill(320.0)),
        "VHM0_SW1": (("time", "latitude", "longitude"), _fill(1.7)),
        "VTM01_SW1": (("time", "latitude", "longitude"), _fill(14.2)),
        "VMDR_SW1": (("time", "latitude", "longitude"), _fill(312.4)),
        "VHM0_SW2": (("time", "latitude", "longitude"), _fill(0.6)),
        "VTM01_SW2": (("time", "latitude", "longitude"), _fill(8.5)),
        "VMDR_SW2": (("time", "latitude", "longitude"), _fill(285.6)),
        "VHM0_WW": (("time", "latitude", "longitude"), _fill(0.9)),
        "VTM01_WW": (("time", "latitude", "longitude"), _fill(5.4)),
    }
    if include_vtpk:
        data_vars["VTPK"] = (
            ("time", "latitude", "longitude"),
            _fill(np.nan if vtpk_nan else 13.0),
        )

    return xr.Dataset(
        data_vars=data_vars,
        coords={"time": times, "latitude": lats, "longitude": lons},
    )


def _build_synthetic_phy_dataset(
    *,
    hours: int = 121,
    with_depth: bool = False,
    land_mask: np.ndarray | None = None,
) -> xr.Dataset:
    lats, lons = _build_grid()
    start_utc = _today_madrid_start().astimezone(timezone.utc)
    times = np.array(
        [np.datetime64((start_utc + timedelta(hours=h)).replace(tzinfo=None), "s") for h in range(hours)]
    )

    if with_depth:
        depths = np.array([0.49, 5.0], dtype=float)
        shape = (len(times), len(depths), len(lats), len(lons))
        thetao = np.full(shape, 14.2, dtype=float)
        thetao[:, 1, :, :] = 9.9  # capa más profunda (> 1m) no debe seleccionarse
        uo = np.full(shape, 0.25, dtype=float)
        vo = np.full(shape, 0.0, dtype=float)
        uo[:, 1, :, :] = -2.0
        if land_mask is not None:
            thetao[:, :, land_mask] = np.nan
            uo[:, :, land_mask] = np.nan
            vo[:, :, land_mask] = np.nan
        return xr.Dataset(
            data_vars={
                "thetao": (("time", "depth", "latitude", "longitude"), thetao),
                "uo": (("time", "depth", "latitude", "longitude"), uo),
                "vo": (("time", "depth", "latitude", "longitude"), vo),
            },
            coords={"time": times, "depth": depths, "latitude": lats, "longitude": lons},
        )

    shape = (len(times), len(lats), len(lons))
    thetao = np.full(shape, 14.2, dtype=float)
    uo = np.full(shape, 0.25, dtype=float)
    vo = np.full(shape, 0.0, dtype=float)
    if land_mask is not None:
        thetao[:, land_mask] = np.nan
        uo[:, land_mask] = np.nan
        vo[:, land_mask] = np.nan
    return xr.Dataset(
        data_vars={
            "thetao": (("time", "latitude", "longitude"), thetao),
            "uo": (("time", "latitude", "longitude"), uo),
            "vo": (("time", "latitude", "longitude"), vo),
        },
        coords={"time": times, "latitude": lats, "longitude": lons},
    )


class _FakeMeteoGaliciaConnector(BaseConnector):
    name = "meteogalicia"
    display_name = "MeteoGalicia"
    priority = 10
    max_horizon_hours = 96

    async def fetch_for_spot(self, spot: Spot) -> ConnectorPayload:
        date_key = _today_madrid_start().strftime("%Y-%m-%d")
        return {
            "source": self.display_name,
            "fetchedAt": 1767171600000,
            "horizonHours": 96,
            "slots": {
                0: {
                    "index": 0,
                    "dayIndex": 0,
                    "dateKey": date_key,
                    "hour": 0,
                    "hoursFromStart": 0,
                    "waveHeight": 1.8,
                    "wavePeriod": 12.0,
                    "waveDirection": 315.0,
                    "windSpeed": 12.0,
                    "windGust": 20.0,
                    "windDirection": 300.0,
                    "pressure": 1016.0,
                }
            },
        }


class _FakePuertosConnector(BaseConnector):
    name = "puertos_estado"
    display_name = "Puertos del Estado"
    priority = 20
    max_horizon_hours = 72

    async def fetch_for_spot(self, spot: Spot) -> ConnectorPayload:
        date_key = _today_madrid_start().strftime("%Y-%m-%d")
        return {
            "source": self.display_name,
            "fetchedAt": 1767171600000,
            "horizonHours": 72,
            "slots": {
                0: {
                    "index": 0,
                    "dayIndex": 0,
                    "dateKey": date_key,
                    "hour": 0,
                    "hoursFromStart": 0,
                    "waveHeight": 2.0,
                    "wavePeriod": 11.0,
                    "waveDirection": 325.0,
                }
            },
        }


def test_default_engine_registers_copernicus_ibi() -> None:
    engine = ForecastEngine()
    assert "copernicus_ibi" in engine.active_connector_names


def test_uv_to_speed_direction_math() -> None:
    speed_e, dir_e = uv_to_speed_direction(1.0, 0.0)
    assert speed_e == 3.6
    assert dir_e == 90

    speed_s, dir_s = uv_to_speed_direction(0.0, -0.5)
    assert speed_s == 1.8
    assert dir_s == 180

    speed_nw, dir_nw = uv_to_speed_direction(-1.0 / math.sqrt(2.0), 1.0 / math.sqrt(2.0))
    assert speed_nw == 3.6
    assert dir_nw == 315


def test_vtm02_fallback_when_vtpk_missing_or_nan() -> None:
    tapia = get_spot_by_id("tapia")
    assert tapia is not None

    ds_missing = _build_synthetic_wav_dataset(hours=6, include_vtpk=False)
    hourly_missing, _ = extract_wav_hourly_for_spot(ds_missing, tapia)
    first_missing = next(iter(hourly_missing.values()))
    assert first_missing["wavePeriod"] == 10.5

    ds_nan = _build_synthetic_wav_dataset(hours=6, include_vtpk=True, vtpk_nan=True)
    hourly_nan, _ = extract_wav_hourly_for_spot(ds_nan, tapia)
    first_nan = next(iter(hourly_nan.values()))
    assert first_nan["wavePeriod"] == 10.5


def test_coastal_nan_mask_selects_nearest_north_northwest_cell() -> None:
    lats, lons = _build_grid()
    ria_spots = ["ria-eo-castropol", "viveiro-covas", "foz"]

    for spot_id in ria_spots:
        spot = get_spot_by_id(spot_id)
        assert spot is not None
        # Máscara terrestre en la latitud del spot y al sur -> obliga a buscar al N/NW
        land_mask = lats[:, None] <= (spot.lat + 0.015)
        land_mask = np.broadcast_to(land_mask, (len(lats), len(lons))).copy()
        ds = _build_synthetic_wav_dataset(hours=4, land_mask=land_mask)

        cell = find_nearest_marine_cell(ds, spot.lat, spot.lon, ["VHM0"], max_radius_deg=0.08)
        assert cell is not None
        assert cell["shifted"] is True
        assert cell["lat"] >= spot.lat
        assert cell["lon"] <= spot.lon + 0.015
        assert cell["distanceDeg"] <= 0.08

    # Cuando todas las celdas dentro de 0.08° son NaN, debe devolver None
    tapia = get_spot_by_id("tapia")
    assert tapia is not None
    dlat = lats[:, None] - tapia.lat
    dlon = lons[None, :] - tapia.lon
    all_land_near_tapia = np.hypot(dlat, dlon) <= 0.09
    ds_all_land = _build_synthetic_wav_dataset(hours=4, land_mask=all_land_near_tapia)
    assert find_nearest_marine_cell(ds_all_land, tapia.lat, tapia.lon, ["VHM0"], max_radius_deg=0.08) is None


def test_without_credentials_skips_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db_file = tmp_path / "test_no_creds.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    monkeypatch.delenv("COPERNICUS_USERNAME", raising=False)
    monkeypatch.delenv("COPERNICUS_PASSWORD", raising=False)
    init_db(db_file)

    called = {"count": 0}

    def fail_if_called(**_kwargs: Any) -> Any:
        called["count"] += 1
        raise AssertionError("open_dataset no debe llamarse sin credenciales")

    engine = ForecastEngine(
        connectors=[
            _FakeMeteoGaliciaConnector(),
            _FakePuertosConnector(),
            CopernicusIbiConnector(username="", password="", dataset_opener=fail_if_called),
        ]
    )
    monkeypatch.setattr(server_main, "engine", engine)

    with caplog.at_level(logging.INFO, logger="mareas.connectors.copernicus_ibi"):
        with TestClient(server_main.app) as client:
            health = client.get("/api/health")
            assert health.status_code == 200
            assert "copernicus_ibi" in health.json()["activeConnectors"]

            refresh = client.post("/api/refresh")
            assert refresh.status_code == 200
            assert len(refresh.json()["updatedSpots"]) == len(SPOTS)

            tapia = client.get("/api/forecast/tapia")
            assert tapia.status_code == 200
            data = tapia.json()
            assert "Copernicus IBI" not in data["sourcesUsed"]
            assert "MeteoGalicia" in data["sourcesUsed"]
            assert "Puertos del Estado" in data["sourcesUsed"]

    assert called["count"] == 0
    assert any("se omite el conector Copernicus IBI" in rec.message for rec in caplog.records)


def test_full_cycle_single_download_blend_and_sqlite_persistence(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "test_full_cycle.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    init_db(db_file)

    open_calls: list[dict[str, Any]] = []
    closed_log: list[str] = []

    def fake_opener(**kwargs: Any) -> _TrackedDataset:
        open_calls.append(kwargs)
        dataset_id = kwargs["dataset_id"]
        if dataset_id == IBI_WAV_DATASET_ID:
            return _TrackedDataset(_build_synthetic_wav_dataset(hours=121), "wav", closed_log)
        if dataset_id == IBI_PHY_DATASET_ID:
            return _TrackedDataset(_build_synthetic_phy_dataset(hours=121, with_depth=True), "phy", closed_log)
        raise AssertionError(f"Dataset inesperado: {dataset_id}")

    engine = ForecastEngine(
        connectors=[
            _FakeMeteoGaliciaConnector(),
            _FakePuertosConnector(),
            CopernicusIbiConnector(
                username="demo-user",
                password="demo-password",
                dataset_opener=fake_opener,
            ),
        ]
    )
    monkeypatch.setattr(server_main, "engine", engine)

    with TestClient(server_main.app) as client:
        health = client.get("/api/health")
        assert health.status_code == 200
        assert "copernicus_ibi" in health.json()["activeConnectors"]

        refresh = client.post("/api/refresh")
        assert refresh.status_code == 200
        assert len(refresh.json()["updatedSpots"]) == len(SPOTS)

        assert len(open_calls) == 2
        assert open_calls[0]["dataset_id"] == IBI_WAV_DATASET_ID
        assert open_calls[1]["dataset_id"] == IBI_PHY_DATASET_ID
        for call in open_calls:
            assert call["minimum_latitude"] == BBOX_MIN_LAT
            assert call["maximum_latitude"] == BBOX_MAX_LAT
            assert call["minimum_longitude"] == BBOX_MIN_LON
            assert call["maximum_longitude"] == BBOX_MAX_LON
        assert closed_log == ["wav", "phy"]

        tapia_resp = client.get("/api/forecast/tapia")
        assert tapia_resp.status_code == 200
        tapia_data = tapia_resp.json()
        assert "Copernicus IBI" in tapia_data["sourcesUsed"]

        # Slot 0: media oleaje entre MeteoGalicia (1.8/12/315), Puertos (2.0/11/325) e IBI (2.2/13/320)
        slot0 = tapia_data["slots"][0]
        assert slot0["waveHeight"] == 2.0
        assert slot0["wavePeriod"] == 12.0
        assert slot0["waveDirection"] == 320.0
        assert slot0["swellHeight"] == 1.7
        assert slot0["swellPeriod"] == 14.2
        assert slot0["swellDirection"] == 312
        assert isinstance(slot0["swellDirection"], int)
        assert slot0["secondarySwellHeight"] == 0.6
        assert slot0["secondarySwellPeriod"] == 8.5
        assert slot0["secondarySwellDirection"] == 286
        assert isinstance(slot0["secondarySwellDirection"], int)
        assert slot0["windWaveHeight"] == 0.9
        assert slot0["windWavePeriod"] == 5.4
        # Capa superficial (depth=0.49m -> 14.2°C, no 9.9°C de depth=5m)
        assert slot0["waterTemp"] == 14.2
        assert slot0["currentSpeed"] == 0.9
        assert slot0["currentDirection"] == 90
        assert isinstance(slot0["currentDirection"], int)

        # Horizonte completo hasta 120h (slot 40)
        assert any(s["index"] == 40 and s["hoursFromStart"] == 120.0 for s in tapia_data["slots"])

    conn = sqlite3.connect(str(db_file))
    try:
        sources = {
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT source FROM raw_observations WHERE spot_id = 'tapia'"
            ).fetchall()
        }
        assert {"copernicus_ibi_wav", "copernicus_ibi_phy"}.issubset(sources)
    finally:
        conn.close()


def test_phy_failure_preserves_wav_data(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "test_phy_fail.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    init_db(db_file)

    attempted_ids: list[str] = []

    def fake_opener(**kwargs: Any) -> xr.Dataset:
        dataset_id = kwargs["dataset_id"]
        attempted_ids.append(dataset_id)
        if dataset_id == IBI_WAV_DATASET_ID:
            return _build_synthetic_wav_dataset(hours=25)
        if dataset_id in (IBI_PHY_DATASET_ID, IBI_PHY_FALLBACK_DATASET_ID):
            raise RuntimeError("PHY dataset unavailable")
        raise AssertionError(f"Dataset inesperado: {dataset_id}")

    engine = ForecastEngine(
        connectors=[
            _FakeMeteoGaliciaConnector(),
            CopernicusIbiConnector(
                username="demo-user",
                password="demo-password",
                dataset_opener=fake_opener,
            ),
        ]
    )
    monkeypatch.setattr(server_main, "engine", engine)

    with TestClient(server_main.app) as client:
        refresh = client.post("/api/refresh")
        assert refresh.status_code == 200
        assert len(refresh.json()["updatedSpots"]) == len(SPOTS)

        tapia = client.get("/api/forecast/tapia").json()
        assert "Copernicus IBI" in tapia["sourcesUsed"]
        slot0 = tapia["slots"][0]
        assert slot0["swellHeight"] == 1.7
        assert slot0["windWaveHeight"] == 0.9
        assert slot0["waterTemp"] is None
        assert slot0["currentSpeed"] is None
        assert slot0["currentDirection"] is None

    assert attempted_ids == [IBI_WAV_DATASET_ID, IBI_PHY_DATASET_ID, IBI_PHY_FALLBACK_DATASET_ID]

    conn = sqlite3.connect(str(db_file))
    try:
        sources = {
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT source FROM raw_observations WHERE spot_id = 'tapia'"
            ).fetchall()
        }
        assert "copernicus_ibi_wav" in sources
        assert "copernicus_ibi_phy" not in sources
    finally:
        conn.close()


def test_failed_wav_and_phy_does_not_retry_per_spot(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "test_all_fail.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    init_db(db_file)

    wav_attempts = {"count": 0}
    phy_attempts = {"count": 0}

    def failing_opener(**kwargs: Any) -> Any:
        dataset_id = kwargs["dataset_id"]
        if dataset_id == IBI_WAV_DATASET_ID:
            wav_attempts["count"] += 1
        else:
            phy_attempts["count"] += 1
        raise RuntimeError("Service unreachable")

    engine = ForecastEngine(
        connectors=[
            _FakeMeteoGaliciaConnector(),
            CopernicusIbiConnector(
                username="demo-user",
                password="demo-password",
                dataset_opener=failing_opener,
            ),
        ]
    )
    monkeypatch.setattr(server_main, "engine", engine)

    with TestClient(server_main.app) as client:
        refresh = client.post("/api/refresh")
        assert refresh.status_code == 200
        assert len(refresh.json()["updatedSpots"]) == len(SPOTS)

    assert wav_attempts["count"] == 1
    assert phy_attempts["count"] == 2  # 2D + 3D fallback, una sola vez por ciclo
