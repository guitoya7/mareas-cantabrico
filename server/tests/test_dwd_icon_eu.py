"""Tests unitarios e integración para el conector DWD ICON-EU."""

from __future__ import annotations

import asyncio
import bz2
import logging
import math
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from server import main as server_main
from server.connectors import dwd_icon_eu as dwd_mod
from server.connectors.base import BaseConnector, ConnectorPayload
from server.connectors.dwd_icon_eu import (
    DWD_HORIZON_HOURS,
    LEGACY_GRIB_BASE_URL,
    DwdIconEuConnector,
    extract_points_from_grib_bytes,
    parse_legacy_files,
    parse_v1_runs,
    parse_v1_steps,
    pressure_pa_to_hpa,
    resolve_unstructured_spot_indices,
    uv_to_wind_speed_direction,
)
from server.db import init_db
from server.engine import ForecastEngine
from server.models import Spot
from server.spots import SPOTS, get_spot_by_id

MADRID_TZ = ZoneInfo("Europe/Madrid")


def _today_madrid_00() -> datetime:
    return datetime(2026, 12, 31, 10, 0, tzinfo=MADRID_TZ)


def _v1_runs_html(runs: list[str]) -> str:
    links = "\n".join(f'<a href="{r.replace(":", "%3A")}/">{r}/</a>' for r in runs)
    return f"<html><body><a href='../'>../</a>\n{links}</body></html>"


def _v1_steps_html(steps: list[int]) -> str:
    links = "\n".join(f'<a href="PT{s:03d}H00M.grib2">PT{s:03d}H00M.grib2</a>' for s in steps)
    return f"<html><body><a href='../'>../</a>\n{links}</body></html>"


def _legacy_files_html(stamp: str, param: str, steps: list[int]) -> str:
    links = "\n".join(
        f'<a href="icon-eu_europe_regular-lat-lon_single-level_{stamp}_{s:03d}_{param}.grib2.bz2">f</a>'
        for s in steps
    )
    return f"<html><body><a href='../'>../</a>\n{links}</body></html>"


def test_default_engine_registers_dwd_and_meteofrance() -> None:
    engine = ForecastEngine()
    assert "dwd_icon_eu" in engine.active_connector_names
    assert "meteofrance" in engine.active_connector_names


def test_uv_to_wind_speed_direction_cardinals() -> None:
    s = math.sqrt(0.5)
    cases = [
        (0.0, -10.0, 36.0, 0.0),      # N (sopla hacia S)
        (-10.0 * s, -10.0 * s, 36.0, 45.0),   # NE
        (-10.0, 0.0, 36.0, 90.0),     # E (sopla hacia W)
        (-10.0 * s, 10.0 * s, 36.0, 135.0),   # SE
        (0.0, 10.0, 36.0, 180.0),     # S (sopla hacia N)
        (10.0 * s, 10.0 * s, 36.0, 225.0),    # SW
        (10.0, 0.0, 36.0, 270.0),     # W (sopla hacia E)
        (10.0 * s, -10.0 * s, 36.0, 315.0),   # NW
        (0.0, 0.0, 0.0, 0.0),         # Calma
    ]
    for u_ms, v_ms, exp_spd, exp_dir in cases:
        spd, direction = uv_to_wind_speed_direction(u_ms, v_ms)
        assert spd == exp_spd
        assert direction == exp_dir


def test_pressure_pa_to_hpa() -> None:
    assert pressure_pa_to_hpa(101325.0) == 1013.2
    assert pressure_pa_to_hpa(102140.0) == 1021.4
    assert pressure_pa_to_hpa(1008.7) == 1008.7
    assert pressure_pa_to_hpa(50000.0) is None
    assert pressure_pa_to_hpa(120000.0) is None
    assert pressure_pa_to_hpa(float("nan")) is None


def test_parse_v1_runs_and_steps_filters_synoptic_and_3h() -> None:
    html = _v1_runs_html(
        [
            "2026-12-30T18:00",
            "2026-12-30T21:00",
            "2026-12-31T00:00",
            "2026-12-31T03:00",
            "2026-12-31T06:00",
            "2026-12-31T09:00",
        ]
    )
    runs = parse_v1_runs(html)
    assert [r[1] for r in runs] == [
        "2026-12-31T06:00",
        "2026-12-31T00:00",
        "2026-12-30T18:00",
    ]

    steps = parse_v1_steps(_v1_steps_html([0, 1, 2, 3, 4, 5, 6, 120, 123]))
    assert sorted(steps.keys()) == [0, 3, 6, 120]

    legacy = parse_legacy_files(_legacy_files_html("2026123100", "U_10M", [0, 1, 2, 3, 6, 120, 123]))
    assert sorted(legacy["2026123100"].keys()) == [0, 3, 6, 120]


def test_resolve_unstructured_spot_indices_degrees_and_radians() -> None:
    lats = np.array([spot.lat + 0.005 for spot in SPOTS], dtype=np.float64)
    lons = np.array([spot.lon - 0.005 for spot in SPOTS], dtype=np.float64)
    idx_deg, coords_deg = resolve_unstructured_spot_indices(lats, lons, SPOTS)
    idx_rad, coords_rad = resolve_unstructured_spot_indices(np.radians(lats), np.radians(lons), SPOTS)

    for i, spot in enumerate(SPOTS):
        assert idx_deg[spot.id] == i
        assert idx_rad[spot.id] == i
        assert coords_deg[spot.id] == coords_rad[spot.id]


def test_extract_points_cleans_temp_files_on_success_and_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    audit_dir = tmp_path / "grib_audit"
    audit_dir.mkdir()
    spot = get_spot_by_id("tapia")
    assert spot is not None

    bz2_payload = bz2.compress(b"GRIB-mock-bytes")

    seen_bz2_decompressed: list[bytes] = []

    def fake_extract(tmp_file: Path, spots: list[Spot], spot_cell_indices: Any = None) -> Any:
        seen_bz2_decompressed.append(tmp_file.read_bytes())
        return ({s.id: 7.5 for s in spots}, {s.id: (s.lat, s.lon) for s in spots})

    monkeypatch.setattr(dwd_mod, "_extract_points_with_xarray", fake_extract)
    vals, coords = extract_points_from_grib_bytes(bz2_payload, [spot], temp_dir=audit_dir)
    assert vals["tapia"] == 7.5
    assert coords["tapia"] == (spot.lat, spot.lon)
    assert seen_bz2_decompressed == [b"GRIB-mock-bytes"]
    assert list(audit_dir.iterdir()) == []

    # En error también debe borrar inmediatamente el .grib2 y cualquier .idx residual
    def failing_extract(tmp_file: Path, spots: list[Spot], spot_cell_indices: Any = None) -> Any:
        idx_file = tmp_file.with_name(tmp_file.name + ".923a8.idx")
        idx_file.write_bytes(b"idx")
        raise RuntimeError("GRIB decode failure")

    monkeypatch.setattr(dwd_mod, "_extract_points_with_xarray", failing_extract)
    with pytest.raises(RuntimeError, match="GRIB decode failure"):
        extract_points_from_grib_bytes(b"raw-grib", [spot], temp_dir=audit_dir)
    assert list(audit_dir.iterdir()) == []


def test_eccodes_missing_logs_hint_and_returns_none(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(
        dwd_mod,
        "is_eccodes_available",
        lambda: (False, "OSError: libeccodes.so not found"),
    )
    connector = DwdIconEuConnector()
    tapia = get_spot_by_id("tapia")
    assert tapia is not None

    with caplog.at_level(logging.WARNING, logger="mareas.connectors.dwd_icon_eu"):
        result = asyncio.run(connector.fetch_for_spot(tapia))

    assert result is None
    assert "libeccodes0" in caplog.text
    assert "pip install cfgrib eccodes" in caplog.text


def test_v1_run_fallback_and_only_3h_steps_downloaded(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(dwd_mod, "is_eccodes_available", lambda: (True, None))

    # Fake GRIB decoding using encoded byte strings "PARAM:STEP"
    lats = np.array([s.lat for s in SPOTS], dtype=np.float64)
    lons = np.array([s.lon for s in SPOTS], dtype=np.float64)

    def fake_decode_1d(raw_bytes: bytes, *, temp_dir: Path | None = None) -> np.ndarray:
        return lats if raw_bytes == b"CLAT" else lons

    def fake_extract_bytes(
        raw_bytes: bytes,
        spots: list[Spot],
        *,
        spot_cell_indices: dict[str, int] | None = None,
        temp_dir: Path | None = None,
    ) -> tuple[dict[str, float], dict[str, tuple[float, float]]]:
        text = raw_bytes.decode("utf-8")
        param, _step = text.split(":", 1)
        val_map = {
            "U_10M": 0.0,       # con v=-10 -> dirección 0.0° (N) y velocidad 36.0 km/h
            "V_10M": -10.0,
            "VMAX_10M": 15.0,   # 54.0 km/h
            "PMSL": 102000.0,   # 1020.0 hPa
        }
        return ({s.id: val_map[param] for s in spots}, {})

    monkeypatch.setattr(dwd_mod, "decode_grib_1d_values", fake_decode_1d)
    monkeypatch.setattr(dwd_mod, "extract_points_from_grib_bytes", fake_extract_bytes)

    downloaded_files: list[str] = []
    full_hourly_steps = list(range(0, 121))  # incluye 1, 2, 4, 5... que NO deben descargarse
    incomplete_steps = list(range(0, 31))    # solo hasta +30h

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/U_10M/r/") or path.endswith("/CLAT/r/"):
            return httpx.Response(
                200,
                text=_v1_runs_html(["2026-12-31T00:00", "2026-12-31T03:00", "2026-12-31T06:00"]),
            )
        if any(f"/{p}/" in path for p in ("U_10M", "V_10M", "VMAX_10M", "PMSL")):
            if "/2026-12-31T06:00/s/" in path or "/2026-12-31T06%3A00/s/" in path:
                if path.endswith("/s/"):
                    return httpx.Response(200, text=_v1_steps_html(incomplete_steps))
            if "/2026-12-31T00:00/s/" in path or "/2026-12-31T00%3A00/s/" in path:
                if path.endswith("/s/"):
                    return httpx.Response(200, text=_v1_steps_html(full_hourly_steps))
        if path.endswith("/CLAT/r/2026-12-31T00:00/s/PT000H00M.grib2") or "/CLAT/" in path and path.endswith(".grib2"):
            return httpx.Response(200, content=b"CLAT")
        if "/CLON/" in path and path.endswith(".grib2"):
            return httpx.Response(200, content=b"CLON")
        if path.endswith(".grib2"):
            downloaded_files.append(path)
            parts = path.split("/")
            param = parts[-5]
            step = parts[-1]
            return httpx.Response(200, content=f"{param}:{step}".encode("utf-8"))
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    mock_client = httpx.AsyncClient(transport=transport)
    connector = DwdIconEuConnector(
        client=mock_client,
        temp_dir=tmp_path,
        reference_now_madrid=_today_madrid_00(),
    )

    try:
        tapia = get_spot_by_id("tapia")
        assert tapia is not None
        payload = asyncio.run(connector.fetch_for_spot(tapia))
        assert payload is not None
        assert payload["source"] == "DWD ICON-EU"
        assert payload["validTime"] == "2026-12-31T00:00:00Z"

        # Solo se descargó de la corrida 00:00 y únicamente pasos múltiplos de 3h
        assert downloaded_files
        for dl_path in downloaded_files:
            assert "2026-12-31T00" in dl_path
            filename = dl_path.rsplit("/", 1)[-1]
            step_h = int(filename[2:5])
            assert step_h % 3 == 0

        # 41 pasos * 4 parámetros = 164 descargas
        assert len(downloaded_files) == 41 * 4
        assert payload["slots"][0]["windSpeed"] == 36.0
        assert payload["slots"][0]["windDirection"] == 0.0
        assert payload["slots"][0]["windGust"] == 54.0
        assert payload["slots"][0]["pressure"] == 1020.0
        assert 40 in payload["slots"]
        assert payload["slots"][40]["hoursFromStart"] == DWD_HORIZON_HOURS
    finally:
        asyncio.run(mock_client.aclose())


def test_legacy_base_url_bz2_support(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(dwd_mod, "is_eccodes_available", lambda: (True, None))
    audit_dir = tmp_path / "legacy_audit"
    audit_dir.mkdir()

    def fake_extract_xarray(tmp_file: Path, spots: list[Spot], spot_cell_indices: Any = None) -> Any:
        text = tmp_file.read_bytes().decode("utf-8")
        param = text.split(":", 1)[0]
        val_map = {"u_10m": 5.0, "v_10m": 0.0, "vmax_10m": 8.0, "pmsl": 101500.0}
        return ({s.id: val_map[param] for s in spots}, {s.id: (s.lat, s.lon) for s in spots})

    monkeypatch.setattr(dwd_mod, "_extract_points_with_xarray", fake_extract_xarray)

    steps = list(range(0, 121, 3))
    stamp = "2026123100"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/00/u_10m/"):
            return httpx.Response(200, text=_legacy_files_html(stamp, "U_10M", steps))
        if path.endswith("/00/v_10m/"):
            return httpx.Response(200, text=_legacy_files_html(stamp, "V_10M", steps))
        if path.endswith("/00/vmax_10m/"):
            return httpx.Response(200, text=_legacy_files_html(stamp, "VMAX_10M", steps))
        if path.endswith("/00/pmsl/"):
            return httpx.Response(200, text=_legacy_files_html(stamp, "PMSL", steps))
        if path.endswith(".grib2.bz2"):
            param = path.split("/")[-2]
            return httpx.Response(200, content=bz2.compress(f"{param}:ok".encode("utf-8")))
        return httpx.Response(404)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    connector = DwdIconEuConnector(
        base_url=LEGACY_GRIB_BASE_URL,
        client=mock_client,
        temp_dir=audit_dir,
        reference_now_madrid=_today_madrid_00(),
    )
    try:
        tapia = get_spot_by_id("tapia")
        assert tapia is not None
        payload = asyncio.run(connector.fetch_for_spot(tapia))
        assert payload is not None
        assert payload["slots"][0]["windSpeed"] == 18.0
        assert payload["slots"][0]["windDirection"] == 270.0
        assert payload["slots"][0]["windGust"] == 28.8
        assert payload["slots"][0]["pressure"] == 1015.0
        assert list(audit_dir.iterdir()) == []
    finally:
        asyncio.run(mock_client.aclose())


class _FakeWindPressureConnector(BaseConnector):
    def __init__(
        self,
        name: str,
        display_name: str,
        priority: int,
        horizon: int,
        slot0: dict[str, Any],
        slot40: dict[str, Any] | None = None,
    ) -> None:
        self.name = name
        self.display_name = display_name
        self.priority = priority
        self.max_horizon_hours = horizon
        self._slot0 = slot0
        self._slot40 = slot40

    async def fetch_for_spot(self, spot: Spot) -> ConnectorPayload:
        slots: dict[int, dict[str, Any]] = {
            0: {
                "index": 0,
                "dayIndex": 0,
                "dateKey": "2026-12-31",
                "hour": 0,
                "hoursFromStart": 0,
                **self._slot0,
            }
        }
        if self._slot40 is not None:
            slots[40] = {
                "index": 40,
                "dayIndex": 5,
                "dateKey": "2027-01-05",
                "hour": 0,
                "hoursFromStart": 120,
                **self._slot40,
            }
        return {
            "source": self.display_name,
            "fetchedAt": 1767171600000,
            "horizonHours": self.max_horizon_hours,
            "slots": slots,
        }


def test_engine_and_api_consensus_wind_pressure_120h(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "test_dwd.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    init_db(db_file)

    monkeypatch.setattr(dwd_mod, "is_eccodes_available", lambda: (True, None))
    lats = np.array([s.lat for s in SPOTS], dtype=np.float64)
    lons = np.array([s.lon for s in SPOTS], dtype=np.float64)
    dwd_calls = {"grib": 0}

    monkeypatch.setattr(
        dwd_mod,
        "decode_grib_1d_values",
        lambda raw, temp_dir=None: lats if raw == b"CLAT" else lons,
    )

    def fake_extract_bytes(raw: bytes, spots: list[Spot], *, spot_cell_indices=None, temp_dir=None):
        param = raw.decode("utf-8")
        # u = -10*sin(5°), v = -10*cos(5°) -> dirección meteorológica 5°, velocidad 36.0 km/h
        ang = math.radians(5.0)
        val_map = {
            "U_10M": -10.0 * math.sin(ang),
            "V_10M": -10.0 * math.cos(ang),
            "VMAX_10M": 15.0,   # 54.0 km/h
            "PMSL": 102200.0,   # 1022.0 hPa
        }
        return ({s.id: val_map[param] for s in spots}, {})

    monkeypatch.setattr(dwd_mod, "extract_points_from_grib_bytes", fake_extract_bytes)

    steps = list(range(0, 121, 3))

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/U_10M/r/") or path.endswith("/CLAT/r/"):
            return httpx.Response(200, text=_v1_runs_html(["2026-12-31T00:00"]))
        if path.endswith("/s/") and any(f"/{p}/" in path for p in ("U_10M", "V_10M", "VMAX_10M", "PMSL")):
            return httpx.Response(200, text=_v1_steps_html(steps))
        if "/CLAT/" in path and path.endswith(".grib2"):
            return httpx.Response(200, content=b"CLAT")
        if "/CLON/" in path and path.endswith(".grib2"):
            return httpx.Response(200, content=b"CLON")
        if path.endswith(".grib2"):
            dwd_calls["grib"] += 1
            param = path.split("/")[-5]
            return httpx.Response(200, content=param.encode("utf-8"))
        return httpx.Response(404)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    dwd_connector = DwdIconEuConnector(
        client=mock_client,
        temp_dir=tmp_path,
        reference_now_madrid=_today_madrid_00(),
    )
    fake_mg = _FakeWindPressureConnector(
        "meteogalicia",
        "MeteoGalicia",
        10,
        96,
        {
            "waveHeight": 1.8,
            "wavePeriod": 12.0,
            "waveDirection": 315.0,
            "windSpeed": 24.0,
            "windGust": 36.0,
            "windDirection": 355.0,
            "pressure": 1018.0,
        },
    )
    fake_mf = _FakeWindPressureConnector(
        "meteofrance",
        "Météo-France",
        35,
        120,
        {
            "windSpeed": 30.0,
            "windGust": 45.0,
            "windDirection": 0.0,
            "pressure": 1020.0,
        },
        slot40={
            "windSpeed": 20.0,
            "windGust": 30.0,
            "windDirection": 350.0,
            "pressure": 1010.0,
        },
    )

    engine = ForecastEngine(connectors=[fake_mg, dwd_connector, fake_mf])
    monkeypatch.setattr(server_main, "engine", engine)

    try:
        with TestClient(server_main.app) as client:
            health = client.get("/api/health")
            assert health.status_code == 200
            assert "dwd_icon_eu" in health.json()["activeConnectors"]
            assert "meteofrance" in health.json()["activeConnectors"]

            refresh = client.post("/api/refresh")
            assert refresh.status_code == 200
            assert len(refresh.json()["updatedSpots"]) == len(SPOTS)
            # 1 sola pasada compartida por ciclo para los 8 spots
            assert dwd_calls["grib"] == 41 * 4

            tapia = client.get("/api/forecast/tapia")
            assert tapia.status_code == 200
            data = tapia.json()
            assert "DWD ICON-EU" in data["sourcesUsed"]
            assert "Météo-France" in data["sourcesUsed"]

            # Slot 0 (0-48h): media ponderada entre MeteoGalicia (w=1.0: 24, 36, 355°, 1018), DWD (w=0.6: 36, 54, 5°, 1022) y MF (w=1.0: 30, 45, 0°, 1020)
            slot0 = data["slots"][0]
            assert slot0["windSpeed"] == 29.1
            assert slot0["windGust"] == 43.6
            assert slot0["windDirection"] == 359.2
            assert slot0["pressure"] == 1019.7

            # Slot 40 (+120h): media entre DWD (36, 54, 5°, 1022) y MF (20, 30, 350°, 1010)
            slot40 = next(s for s in data["slots"] if s["index"] == 40)
            assert slot40["hoursFromStart"] == 120.0
            assert slot40["windSpeed"] == 28.0
            assert slot40["windGust"] == 42.0
            assert slot40["windDirection"] == 357.5
            assert slot40["pressure"] == 1016.0

        conn = sqlite3.connect(str(db_file))
        try:
            sources = {
                row[0]
                for row in conn.execute(
                    "SELECT DISTINCT source FROM raw_observations WHERE spot_id = 'tapia'"
                ).fetchall()
            }
            assert "dwd_icon_eu" in sources
        finally:
            conn.close()
    finally:
        asyncio.run(mock_client.aclose())
