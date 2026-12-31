"""Tests unitarios e integración para el conector opcional Météo-France (ARPEGE/AROME)."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

from server import main as server_main
from server.connectors import meteofrance as mf_mod
from server.connectors.meteofrance import (
    BBOX_MAX_LAT,
    BBOX_MAX_LON,
    BBOX_MIN_LAT,
    BBOX_MIN_LON,
    MeteoFranceConnector,
    parse_wcs_capabilities_coverages,
)
from server.db import init_db
from server.engine import ForecastEngine
from server.models import Spot
from server.spots import SPOTS, get_spot_by_id

MADRID_TZ = ZoneInfo("Europe/Madrid")


def _sample_capabilities_xml(runs: list[str], include_pressure: bool = True) -> str:
    cov_blocks: list[str] = []
    for run_ts in runs:
        cov_blocks.extend(
            [
                f"<wcs:CoverageSummary><wcs:CoverageId>U_COMPONENT_OF_WIND__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND___{run_ts}</wcs:CoverageId></wcs:CoverageSummary>",
                f"<wcs:CoverageSummary><wcs:CoverageId>V_COMPONENT_OF_WIND__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND___{run_ts}</wcs:CoverageId></wcs:CoverageSummary>",
                f"<wcs:CoverageSummary><wcs:CoverageId>WIND_SPEED_GUST__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND___{run_ts}_PT1H</wcs:CoverageId></wcs:CoverageSummary>",
            ]
        )
        if include_pressure:
            cov_blocks.append(
                f"<wcs:CoverageSummary><wcs:CoverageId>PRESSURE__MEAN_SEA_LEVEL___{run_ts}</wcs:CoverageId></wcs:CoverageSummary>"
            )
    inner = "\n".join(cov_blocks)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<wcs:Capabilities xmlns:wcs="http://www.opengis.net/wcs/2.0" version="2.0.1">'
        f"<wcs:Contents>{inner}</wcs:Contents>"
        "</wcs:Capabilities>"
    )


def test_empty_api_key_skips_cleanly_without_http(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.delenv("METEOFRANCE_API_KEY", raising=False)
    calls = {"count": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(500)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    connector = MeteoFranceConnector(client=mock_client)
    try:
        with caplog.at_level(logging.INFO, logger="mareas.connectors.meteofrance"):
            connector.begin_cycle()
            for spot in SPOTS:
                assert asyncio.run(connector.fetch_for_spot(spot)) is None
        assert calls["count"] == 0
        info_msgs = [r.message for r in caplog.records if "METEOFRANCE_API_KEY" in r.message]
        assert len(info_msgs) == 1
    finally:
        asyncio.run(mock_client.aclose())


def test_eccodes_missing_logs_hint_and_returns_none(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(mf_mod, "is_eccodes_available", lambda: (False, "ImportError: no eccodes"))
    calls = {"count": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(200)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    connector = MeteoFranceConnector(api_key="mf-secret-key", client=mock_client)
    tapia = get_spot_by_id("tapia")
    assert tapia is not None
    try:
        with caplog.at_level(logging.WARNING, logger="mareas.connectors.meteofrance"):
            res = asyncio.run(connector.fetch_for_spot(tapia))
        assert res is None
        assert calls["count"] == 0
        assert "libeccodes0" in caplog.text
    finally:
        asyncio.run(mock_client.aclose())


def test_parse_wcs_capabilities_coverages() -> None:
    xml = _sample_capabilities_xml(
        ["2026-12-30T18.00.00Z", "2026-12-31T00:00:00Z"]
    )
    parsed = parse_wcs_capabilities_coverages(xml)
    u_key = "U_COMPONENT_OF_WIND__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND"
    gust_key = "WIND_SPEED_GUST__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND"
    pres_key = "PRESSURE__MEAN_SEA_LEVEL"

    assert sorted(parsed[u_key].keys()) == [
        "2026-12-30T18:00:00Z",
        "2026-12-31T00:00:00Z",
    ]
    assert gust_key in parsed
    assert pres_key in parsed


def test_shared_cycle_bbox_apikey_arome_arpege_merge_and_persistence(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "test_mf.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    init_db(db_file)
    monkeypatch.setattr(mf_mod, "is_eccodes_available", lambda: (True, None))

    def fake_extract_bytes(raw: bytes, spots: list[Spot], *, temp_dir: Path | None = None):
        model, var_key = raw.decode("utf-8").split(":", 1)
        if model == "AROME":
            # AROME: viento 10 m/s desde el Norte (36 km/h, 0°), racha 15 m/s (54 km/h), 1020 hPa
            val_map = {"u": 0.0, "v": -10.0, "gust": 15.0, "pmsl": 102000.0}
        else:
            # ARPEGE: viento 5 m/s desde el Este (18 km/h, 90°), racha 8 m/s (28.8 km/h), 1015 hPa
            val_map = {"u": -5.0, "v": 0.0, "gust": 8.0, "pmsl": 101500.0}
        return ({s.id: val_map[var_key] for s in spots}, {})

    monkeypatch.setattr(mf_mod, "extract_points_from_grib_bytes", fake_extract_bytes)

    caps_calls = {"AROME": 0, "ARPEGE": 0}
    coverage_calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("apikey") == "demo-mf-key"
        path = request.url.path
        model = "AROME" if "/arome/" in path else "ARPEGE"

        if path.endswith("/GetCapabilities"):
            caps_calls[model] += 1
            return httpx.Response(
                200,
                text=_sample_capabilities_xml(["2026-12-31T00.00.00Z"]),
            )
        if path.endswith("/GetCoverage"):
            subsets = request.url.params.get_list("subset")
            assert f"lat({BBOX_MIN_LAT},{BBOX_MAX_LAT})" in subsets
            assert f"long({BBOX_MIN_LON},{BBOX_MAX_LON})" in subsets
            cov_id = request.url.params["coverageId"]
            if cov_id.startswith("U_COMPONENT"):
                var_key = "u"
                assert "height(10)" in subsets
            elif cov_id.startswith("V_COMPONENT"):
                var_key = "v"
                assert "height(10)" in subsets
            elif cov_id.startswith("WIND_SPEED_GUST"):
                var_key = "gust"
                assert "height(10)" in subsets
            else:
                var_key = "pmsl"
                assert "height(10)" not in subsets
            coverage_calls.append({"model": model, "var": var_key, "subsets": subsets})
            return httpx.Response(200, content=f"{model}:{var_key}".encode("utf-8"))
        return httpx.Response(404)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    mf_connector = MeteoFranceConnector(
        api_key="demo-mf-key",
        client=mock_client,
        temp_dir=tmp_path,
        reference_now_madrid=datetime(2026, 12, 31, 10, 0, tzinfo=MADRID_TZ),
    )
    engine = ForecastEngine(connectors=[mf_connector])
    monkeypatch.setattr(server_main, "engine", engine)

    try:
        with TestClient(server_main.app) as client:
            health = client.get("/api/health")
            assert health.status_code == 200
            assert "meteofrance" in health.json()["activeConnectors"]

            refresh = client.post("/api/refresh")
            assert refresh.status_code == 200
            assert len(refresh.json()["updatedSpots"]) == len(SPOTS)

            # 1 sola pasada compartida por ciclo para los 8 spots
            assert caps_calls == {"AROME": 1, "ARPEGE": 1}
            # AROME: 0..42h (15 pasos) * 4 vars = 60; ARPEGE: 0..102h (35 pasos) * 4 vars = 140
            assert len(coverage_calls) == 200

            tapia = client.get("/api/forecast/tapia")
            assert tapia.status_code == 200
            data = tapia.json()
            assert "Météo-France" in data["sourcesUsed"]

            # Corto plazo (slot 0): prevalece AROME (36 km/h, 0°, 54 km/h, 1020 hPa)
            slot0 = data["slots"][0]
            assert slot0["windSpeed"] == 36.0
            assert slot0["windDirection"] == 0.0
            assert slot0["windGust"] == 54.0
            assert slot0["pressure"] == 1020.0

            # Medio plazo (slot 30 = +90h > 42h): rellena ARPEGE (18 km/h, 90°, 28.8 km/h, 1015 hPa)
            slot30 = next(s for s in data["slots"] if s["index"] == 30)
            assert slot30["windSpeed"] == 18.0
            assert slot30["windDirection"] == 90.0
            assert slot30["windGust"] == 28.8
            assert slot30["pressure"] == 1015.0

        conn = sqlite3.connect(str(db_file))
        try:
            sources = {
                row[0]
                for row in conn.execute(
                    "SELECT DISTINCT source FROM raw_observations WHERE spot_id = 'tapia'"
                ).fetchall()
            }
            assert "meteofrance" in sources
        finally:
            conn.close()
    finally:
        asyncio.run(mock_client.aclose())


def test_auth_error_401_aborts_model_and_429_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mf_mod, "is_eccodes_available", lambda: (True, None))
    monkeypatch.setattr(
        mf_mod,
        "extract_points_from_grib_bytes",
        lambda raw, spots, temp_dir=None: ({s.id: 101200.0 for s in spots}, {}),
    )

    state = {"arome_caps": 0, "arpege_caps": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "/arome/" in path:
            state["arome_caps"] += 1
            return httpx.Response(401)
        if "/arpege/" in path and path.endswith("/GetCapabilities"):
            state["arpege_caps"] += 1
            if state["arpege_caps"] == 1:
                return httpx.Response(429, headers={"Retry-After": "0.01"})
            return httpx.Response(
                200,
                text=_sample_capabilities_xml(["2026-12-31T00:00:00Z"]),
            )
        if "/arpege/" in path and path.endswith("/GetCoverage"):
            return httpx.Response(200, content=b"mock")
        return httpx.Response(404)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    connector = MeteoFranceConnector(
        api_key="bad-arome-good-arpege",
        rate_limit_backoff_s=0.01,
        client=mock_client,
        reference_now_madrid=datetime(2026, 12, 31, 10, 0, tzinfo=MADRID_TZ),
    )
    try:
        tapia = get_spot_by_id("tapia")
        assert tapia is not None
        payload = asyncio.run(connector.fetch_for_spot(tapia))
        assert payload is not None
        assert state["arome_caps"] == 1
        assert state["arpege_caps"] == 2
        assert payload["source"] == "Météo-France"
    finally:
        asyncio.run(mock_client.aclose())
