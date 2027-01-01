"""Tests unitarios e integración para el conector oficial de AEMET OpenData."""

from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from server import main as server_main
from server.connectors.aemet import (
    AemetConnector,
    cardinal_to_degrees,
    decode_aemet_bytes,
    filter_alerts_for_spot,
    haversine_km,
    parse_aemet_hourly_wind,
    parse_cap_tar_alerts,
    select_nearest_station_obs,
)
from server.connectors.base import BaseConnector, ConnectorPayload
from server.db import init_db
from server.engine import ForecastEngine
from server.models import Spot
from server.spots import SPOTS, get_spot_by_id


def _build_cap_tar(xml_entries: list[tuple[str, str]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, xml_content in xml_entries:
            data = xml_content.encode("iso-8859-15")
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _sample_cap_xml(
    *,
    area_desc: str,
    geocode: str,
    event: str = "Fenómenos costeros",
    level: str = "naranja",
    onset: str = "2026-12-31T06:00:00+01:00",
    expires: str = "2027-01-01T18:00:00+01:00",
    msg_type: str = "Alert",
) -> str:
    return f"""<?xml version="1.0" encoding="ISO-8859-15"?>
<alert xmlns="urn:oasis:names:tc:emergency:cap:1.2">
  <identifier>AEMET-TEST-001</identifier>
  <sender>aemet@aemet.es</sender>
  <sent>2026-12-31T05:00:00+01:00</sent>
  <status>Actual</status>
  <msgType>{msg_type}</msgType>
  <info>
    <language>es-ES</language>
    <category>Met</category>
    <event>{event}</event>
    <severity>Severe</severity>
    <onset>{onset}</onset>
    <expires>{expires}</expires>
    <headline>Aviso {level} por {event} en {area_desc}</headline>
    <parameter>
      <valueName>AEMET-Meteoalerta nivel</valueName>
      <value>{level}</value>
    </parameter>
    <area>
      <areaDesc>{area_desc}</areaDesc>
      <geocode>
        <valueName>AEMET-Meteoalerta zona</valueName>
        <value>{geocode}</value>
      </geocode>
    </area>
  </info>
</alert>
"""


def _sample_hourly_payload(date_str: str = "2026-12-31") -> list[dict[str, Any]]:
    return [
        {
            "nombre": "Tapia de Casariego",
            "provincia": "Asturias",
            "prediccion": {
                "dia": [
                    {
                        "fecha": f"{date_str}T00:00:00",
                        "vientoAndRachaMax": [
                            {"direccion": ["NO"], "velocidad": ["20"], "periodo": "00"},
                            {"value": "34", "periodo": "00"},
                            {"direccion": ["O"], "velocidad": ["24"], "periodo": "03"},
                            {"value": "40", "periodo": "03"},
                            {"direccion": ["C"], "velocidad": ["0"], "periodo": "06"},
                            {"value": "5", "periodo": "06"},
                            {"direccion": ["NNO"], "velocidad": ["30"], "periodo": "09"},
                            {"value": "50", "periodo": "09"},
                        ],
                    }
                ]
            },
        }
    ]


def _sample_observations() -> list[dict[str, Any]]:
    return [
        {
            "idema": "1283U",
            "ubi": "CASTROPOL",
            "lat": 43.526,
            "lon": -7.031,
            "fint": "2026-12-31T08:00:00+0000",
            "vv": 6.5,       # 23.4 km/h
            "dv": 310.0,
            "vmax": 11.0,    # 39.6 km/h
            "pres_nmar": 1016.4,
        },
        {
            "idema": "1351",
            "ubi": "BURELA",
            "lat": 43.661,
            "lon": -7.358,
            "fint": "2026-12-31T08:00:00+0000",
            "vv": 7.0,
            "dv": 325.0,
            "vmax": 12.5,
            "pres": 1015.2,
        },
        {
            "idema": "3195",
            "ubi": "MADRID RETIRO",
            "lat": 40.412,
            "lon": -3.678,
            "fint": "2026-12-31T08:00:00+0000",
            "vv": 2.0,
            "dv": 180.0,
            "pres": 1020.0,
        },
    ]


class _FakeMeteoGaliciaConnector(BaseConnector):
    name = "meteogalicia"
    display_name = "MeteoGalicia"
    priority = 10
    max_horizon_hours = 96

    async def fetch_for_spot(self, spot: Spot) -> ConnectorPayload:
        return {
            "source": self.display_name,
            "fetchedAt": 1767171600000,
            "horizonHours": 96,
            "slots": {
                0: {
                    "index": 0,
                    "dayIndex": 0,
                    "dateKey": "2026-12-31",
                    "hour": 0,
                    "hoursFromStart": 0,
                    "waveHeight": 1.8,
                    "wavePeriod": 12.0,
                    "waveDirection": 315.0,
                    "windSpeed": 10.0,
                    "windGust": 20.0,
                    "windDirection": 355.0,
                    "pressure": 1016.0,
                },
                1: {
                    "index": 1,
                    "dayIndex": 0,
                    "dateKey": "2026-12-31",
                    "hour": 3,
                    "hoursFromStart": 3,
                    "waveHeight": 1.9,
                    "wavePeriod": 12.5,
                    "waveDirection": 310.0,
                    "windSpeed": 16.0,
                    "windGust": 24.0,
                    "windDirection": 290.0,
                    "pressure": 1015.5,
                },
                2: {
                    "index": 2,
                    "dayIndex": 0,
                    "dateKey": "2026-12-31",
                    "hour": 6,
                    "hoursFromStart": 6,
                    "waveHeight": 2.0,
                    "wavePeriod": 13.0,
                    "waveDirection": 310.0,
                    "windSpeed": 4.0,
                    "windGust": 7.0,
                    "windDirection": 280.0,
                    "pressure": 1015.0,
                },
                3: {
                    "index": 3,
                    "dayIndex": 0,
                    "dateKey": "2026-12-31",
                    "hour": 9,
                    "hoursFromStart": 9,
                    "waveHeight": 2.1,
                    "wavePeriod": 13.0,
                    "waveDirection": 315.0,
                    "windSpeed": 20.0,
                    "windGust": 30.0,
                    "windDirection": 22.5,
                    "pressure": 1014.5,
                },
            },
        }


class _FakePuertosConnector(BaseConnector):
    name = "puertos_estado"
    display_name = "Puertos del Estado"
    priority = 20
    max_horizon_hours = 72

    async def fetch_for_spot(self, spot: Spot) -> ConnectorPayload:
        return {
            "source": self.display_name,
            "fetchedAt": 1767171600000,
            "horizonHours": 72,
            "slots": {
                0: {
                    "index": 0,
                    "dayIndex": 0,
                    "dateKey": "2026-12-31",
                    "hour": 0,
                    "hoursFromStart": 0,
                    "waveHeight": 2.0,
                    "wavePeriod": 11.0,
                    "waveDirection": 325.0,
                }
            },
            "realtimeBuoy": {
                "stationName": "Boya de Cabo de Peñas",
                "updatedAt": "2026-12-31T08:00:00+00:00",
                "waveHeight": 1.9,
                "wavePeriod": 12.0,
                "waveDirection": 320.0,
                "waterTemp": 13.5,
                "isStale": False,
            },
        }


def test_spots_have_expected_aemet_ine_codes() -> None:
    expected = {
        "luarca": ("33074", "63"),
        "navia-frejulfe": ("33041", "63"),
        "tapia": ("33070", "63"),
        "ria-eo-castropol": ("33017", "63"),
        "ribadeo-catedrais": ("27051", "71"),
        "foz": ("27019", "71"),
        "burela": ("27902", "71"),
        "viveiro-covas": ("27066", "71"),
    }
    for spot_id, (ine, cap_area) in expected.items():
        spot = get_spot_by_id(spot_id)
        assert spot is not None
        assert spot.aemet_ine == ine
        assert spot.aemet_cap_area == cap_area


def test_cardinal_conversion_and_iso8859_15_decoding() -> None:
    assert cardinal_to_degrees("N") == 0.0
    assert cardinal_to_degrees("NE") == 45.0
    assert cardinal_to_degrees("O") == 270.0
    assert cardinal_to_degrees("NO") == 315.0
    assert cardinal_to_degrees("SO") == 225.0
    assert cardinal_to_degrees("C") is None
    assert cardinal_to_degrees("") is None

    iso_bytes = "A Mariña · Fenómenos costeros · Peñas".encode("iso-8859-15")
    assert decode_aemet_bytes(iso_bytes, "application/json; charset=ISO-8859-15") == (
        "A Mariña · Fenómenos costeros · Peñas"
    )
    assert decode_aemet_bytes(iso_bytes, "") == "A Mariña · Fenómenos costeros · Peñas"


def test_parse_hourly_wind_handles_calma() -> None:
    hourly, first_date = parse_aemet_hourly_wind(_sample_hourly_payload())
    assert first_date == "2026-12-31"
    assert hourly["2026-12-31T00:00"] == {
        "windSpeed": 20.0,
        "windDirection": 315.0,
        "windGust": 34.0,
    }
    assert hourly["2026-12-31T06:00"]["windSpeed"] == 0.0
    assert "windDirection" not in hourly["2026-12-31T06:00"]
    assert hourly["2026-12-31T06:00"]["windGust"] == 5.0


def test_nearest_station_within_45km() -> None:
    tapia = get_spot_by_id("tapia")
    assert tapia is not None
    nearest = select_nearest_station_obs(_sample_observations(), tapia, max_distance_km=45.0)
    assert nearest is not None
    assert nearest["stationId"] == "1283U"
    assert nearest["stationName"] == "CASTROPOL"
    assert nearest["distanceKm"] <= 45.0
    assert nearest["windSpeed"] == 23.4
    assert nearest["windGust"] == 39.6
    assert nearest["pressure"] == 1016.4
    assert haversine_km(tapia.lat, tapia.lon, 40.412, -3.678) > 300.0


def test_cap_tar_parsing_and_zone_filtering() -> None:
    ast_tar = _build_cap_tar(
        [
            (
                "aviso_costeros_occ.xml",
                _sample_cap_xml(
                    area_desc="Litoral Occidental Asturiano",
                    geocode="633302",
                    event="Fenómenos costeros",
                    level="naranja",
                ),
            ),
            (
                "aviso_oriental.xml",
                _sample_cap_xml(
                    area_desc="Litoral Oriental Asturiano",
                    geocode="633303",
                    event="Fenómenos costeros",
                    level="amarillo",
                ),
            ),
            (
                "aviso_expirado.xml",
                _sample_cap_xml(
                    area_desc="Litoral Occidental Asturiano",
                    geocode="633302",
                    event="Viento",
                    level="amarillo",
                    expires="2025-01-01T00:00:00+00:00",
                ),
            ),
        ]
    )
    now_utc = datetime(2026, 12, 31, 9, 0, tzinfo=timezone.utc)
    parsed = parse_cap_tar_alerts(ast_tar, now_utc=now_utc)
    assert len(parsed) == 2

    tapia = get_spot_by_id("tapia")
    assert tapia is not None
    tapia_alerts = filter_alerts_for_spot(parsed, tapia)
    assert len(tapia_alerts) == 1
    assert tapia_alerts[0]["level"] == "orange"
    assert tapia_alerts[0]["source"] == "AEMET"
    assert "Fenómenos costeros" in tapia_alerts[0]["phenomenon"]


def test_aemet_without_api_key_skips_cleanly(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db_file = tmp_path / "test_no_key.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    monkeypatch.delenv("AEMET_API_KEY", raising=False)
    init_db(db_file)

    engine = ForecastEngine(
        connectors=[
            _FakeMeteoGaliciaConnector(),
            AemetConnector(api_key="", municipal_delay_s=0.0),
            _FakePuertosConnector(),
        ]
    )
    monkeypatch.setattr(server_main, "engine", engine)

    with TestClient(server_main.app) as client:
        refresh_resp = client.post("/api/refresh")
        assert refresh_resp.status_code == 200
        body = refresh_resp.json()
        assert body["status"] == "ok"
        assert len(body["updatedSpots"]) == len(SPOTS)

        forecast_resp = client.get("/api/forecast/tapia")
        assert forecast_resp.status_code == 200
        data = forecast_resp.json()
        assert "MeteoGalicia" in data["sourcesUsed"]
        assert "Puertos del Estado" in data["sourcesUsed"]
        assert "AEMET" not in data["sourcesUsed"]


def test_aemet_full_cycle_deduplication_429_retry_and_wind_blend(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "test_with_key.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    init_db(db_file)

    call_counts: dict[str, int] = {"obs": 0, "cap_63": 0, "cap_71": 0, "municipal": 0}
    rate_limit_triggered = {"done": False}

    future_expires = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    ast_tar = _build_cap_tar(
        [
            (
                "costeros_asturias.xml",
                _sample_cap_xml(
                    area_desc="Litoral Occidental Asturiano",
                    geocode="633302",
                    event="Fenómenos costeros",
                    level="naranja",
                    expires=future_expires,
                ),
            )
        ]
    )
    hourly_bytes = json.dumps(_sample_hourly_payload(), ensure_ascii=False).encode("iso-8859-15")
    obs_bytes = json.dumps(_sample_observations(), ensure_ascii=False).encode("iso-8859-15")

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/opendata/api/prediccion/especifica/municipio/horaria/"):
            assert request.headers.get("api_key") == "test-key-123"
            # Simular 429 en la primera petición municipal para verificar reintento con backoff
            if not rate_limit_triggered["done"]:
                rate_limit_triggered["done"] = True
                return httpx.Response(429, headers={"Retry-After": "0.01"})
            call_counts["municipal"] += 1
            return httpx.Response(
                200,
                json={"estado": 200, "datos": "https://opendata.aemet.es/datos/horaria.json"},
            )
        if path == "/datos/horaria.json":
            return httpx.Response(
                200,
                content=hourly_bytes,
                headers={"Content-Type": "text/plain; charset=ISO-8859-15"},
            )
        if path == "/opendata/api/observacion/convencional/todas":
            call_counts["obs"] += 1
            return httpx.Response(
                200,
                json={"estado": 200, "datos": "https://opendata.aemet.es/datos/obs.json"},
            )
        if path == "/datos/obs.json":
            return httpx.Response(
                200,
                content=obs_bytes,
                headers={"Content-Type": "text/plain; charset=ISO-8859-15"},
            )
        if path == "/opendata/api/avisos_cap/ultimoelaborado/area/63":
            call_counts["cap_63"] += 1
            return httpx.Response(
                200,
                json={"estado": 200, "datos": "https://opendata.aemet.es/datos/cap63.tar"},
            )
        if path == "/datos/cap63.tar":
            return httpx.Response(200, content=ast_tar)
        if path == "/opendata/api/avisos_cap/ultimoelaborado/area/71":
            call_counts["cap_71"] += 1
            # 404 = sin avisos vigentes en Galicia -> debe devolver coastalAlerts: [] sin error
            return httpx.Response(200, json={"estado": 404, "descripcion": "No hay datos"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    mock_client = httpx.AsyncClient(transport=transport)

    aemet_connector = AemetConnector(
        api_key="test-key-123",
        municipal_delay_s=0.0,
        rate_limit_backoff_s=0.01,
        client=mock_client,
    )
    engine = ForecastEngine(
        connectors=[
            _FakeMeteoGaliciaConnector(),
            aemet_connector,
            _FakePuertosConnector(),
        ]
    )
    monkeypatch.setattr(server_main, "engine", engine)

    try:
        with TestClient(server_main.app) as client:
            health = client.get("/api/health")
            assert health.status_code == 200
            assert "aemet" in health.json()["activeConnectors"]

            refresh = client.post("/api/refresh")
            assert refresh.status_code == 200
            assert len(refresh.json()["updatedSpots"]) == 8

            # Verificar que /observacion/convencional/todas y los CAP se descargaron solo 1 vez
            assert call_counts["obs"] == 1
            assert call_counts["cap_63"] == 1
            assert call_counts["cap_71"] == 1
            assert call_counts["municipal"] == 8

            # Tapia (Asturias): debe tener AEMET en sourcesUsed, alerta naranja y viento fusionado
            tapia_resp = client.get("/api/forecast/tapia")
            assert tapia_resp.status_code == 200
            tapia_data = tapia_resp.json()
            assert "AEMET" in tapia_data["sourcesUsed"]
            assert isinstance(tapia_data["coastalAlerts"], list)
            assert len(tapia_data["coastalAlerts"]) == 1
            assert tapia_data["coastalAlerts"][0]["level"] == "orange"
            assert tapia_data["coastalAlerts"][0]["source"] == "AEMET"

            # Slot 0: MeteoGalicia windSpeed=10, gust=20, dir=355; AEMET windSpeed=20, gust=34, dir=315
            slot0 = tapia_data["slots"][0]
            assert slot0["windSpeed"] == 15.0
            assert slot0["windGust"] == 27.0
            assert slot0["windDirection"] == 335.0

            # Slot 3: MeteoGalicia dir=22.5, AEMET NNO=337.5 -> media circular = 0.0
            slot3 = tapia_data["slots"][3]
            assert slot3["windSpeed"] == 25.0
            assert slot3["windGust"] == 40.0
            assert slot3["windDirection"] == 0.0

            # Burela (Galicia, área 71 devolvió 404): coastalAlerts debe ser [] sin error
            burela_resp = client.get("/api/forecast/burela")
            assert burela_resp.status_code == 200
            burela_data = burela_resp.json()
            assert "AEMET" in burela_data["sourcesUsed"]
            assert burela_data["coastalAlerts"] == []

        # Verificar persistencia en raw_observations con las 3 fuentes normalizadas
        conn = sqlite3.connect(str(db_file))
        try:
            sources = {
                row[0]
                for row in conn.execute(
                    "SELECT DISTINCT source FROM raw_observations WHERE spot_id = 'tapia'"
                ).fetchall()
            }
            assert {"aemet_horaria", "aemet_obs", "aemet_avisos"}.issubset(sources)
        finally:
            conn.close()
    finally:
        asyncio.run(mock_client.aclose())
