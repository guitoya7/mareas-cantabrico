"""Tests unitarios e integración para el conector oficial de mareas del IHM."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

from server import main as server_main
from server.connectors.base import BaseConnector, ConnectorPayload
from server.connectors.ihm_tides import (
    IHM_CACHE_TTL_SECONDS,
    IhmTidesConnector,
    apply_barometric_correction,
    build_ihm_tide_series,
    calculate_barometric_delta_m,
    evaluate_tide_height_at_hour,
    interpolate_pressure_at_hour,
    interpolate_tide_cosine,
    local_wall_hour_to_utc_ts,
    parse_ihm_day_payload,
)
from server.db import init_db, save_raw_observation
from server.engine import ForecastEngine, _build_day_summaries
from server.models import Spot
from server.spots import IHM_PORTS, SPOTS, get_spot_by_id

MADRID_TZ = ZoneInfo("Europe/Madrid")


def _make_ihm_response(
    port_id: str,
    target_date: date,
    events: list[tuple[str, str, str]],
) -> dict[str, Any]:
    """Construye una respuesta JSON diaria idéntica al formato oficial del IHM."""
    return {
        "mareas": {
            "copyright": "© Instituto Hidrográfico de la Marina (2026)",
            "id": port_id,
            "puerto": str(IHM_PORTS.get(port_id, {}).get("name", f"Puerto {port_id}")),
            "fecha": target_date.strftime("%Y-%m-%d"),
            "ndatos": str(len(events)),
            "datos": {
                "marea": [
                    {"hora": hora, "altura": altura, "tipo": tipo}
                    for hora, altura, tipo in events
                ]
            },
        }
    }


def _standard_day_events() -> list[tuple[str, str, str]]:
    return [
        ("02:46", "1.121", "bajamar"),
        ("09:13", "3.385", "pleamar"),
        ("15:29", "1.136", "bajamar"),
        ("21:53", "3.168", "pleamar"),
    ]


class _FakeWeatherConnector(BaseConnector):
    """Conector sintético de meteo/oleaje para probar fusión con IHM."""

    name = "fake_weather"
    display_name = "ECMWF Open Data"
    priority = 40
    max_horizon_hours = 384

    def __init__(self, pressure_fn=None, slot_count: int = 128, start_date: date | None = None) -> None:
        self._pressure_fn = pressure_fn or (lambda _idx: 1013.0)
        self._slot_count = slot_count
        self._start_date = start_date or date(2026, 12, 31)

    async def fetch_for_spot(self, _spot: Spot) -> ConnectorPayload:
        slots: dict[int, dict[str, Any]] = {}
        for idx in range(self._slot_count):
            day_idx = idx // 8
            hour = (idx % 8) * 3
            slot_date = self._start_date + timedelta(days=day_idx)
            slots[idx] = {
                "index": idx,
                "dayIndex": day_idx,
                "dateKey": slot_date.strftime("%Y-%m-%d"),
                "hour": hour,
                "hoursFromStart": float(idx * 3),
                "isNight": hour < 8 or hour >= 18,
                "waveHeight": 1.4,
                "wavePeriod": 11.0,
                "waveDirection": 315.0,
                "windSpeed": 12.0,
                "windGust": 18.0,
                "windDirection": 270.0,
                "pressure": float(self._pressure_fn(idx)),
            }
        return {
            "source": self.display_name,
            "fetchedAt": int(time.time() * 1000),
            "horizonHours": self.max_horizon_hours,
            "slots": slots,
        }


def test_all_spots_have_valid_ihm_port_mapping() -> None:
    expected = {
        "luarca": ("9", "Navia", -4),
        "navia-frejulfe": ("9", "Navia", 0),
        "tapia": ("10", "Tapia", 0),
        "ria-eo-castropol": ("11", "Ribadeo", 4),
        "ribadeo-catedrais": ("11", "Ribadeo", 0),
        "foz": ("12", "Foz", 0),
        "burela": ("13", "Burela", 0),
        "viveiro-covas": ("15", "Cillero (Ría de Viveiro)", 0),
    }
    assert len(SPOTS) == 8
    for spot in SPOTS:
        assert spot.id in expected
        port_id, port_name, offset_min = expected[spot.id]
        assert spot.ihm_port_id == port_id
        assert spot.ihm_port_name == port_name
        assert spot.ihm_offset_min == offset_min
        assert port_id in IHM_PORTS

    unique_ports = {s.ihm_port_id for s in SPOTS}
    assert unique_ports == {"9", "10", "11", "12", "13", "15"}


def test_parse_ihm_day_payload_variants() -> None:
    d = date(2026, 12, 31)
    # Día estándar de 4 mareas
    ev4 = parse_ihm_day_payload(_make_ihm_response("11", d, _standard_day_events()), d)
    assert len(ev4) == 4
    assert ev4[0]["type"] == "low"
    assert ev4[0]["height"] == pytest.approx(1.121)
    assert ev4[0]["dtUtc"] == datetime(2026, 12, 31, 2, 46, tzinfo=timezone.utc)
    assert ev4[1]["type"] == "high"

    # Día de 3 mareas
    ev3 = parse_ihm_day_payload(
        _make_ihm_response(
            "11",
            date(2027, 1, 2),
            [
                ("05:04", "1.349", "bajamar"),
                ("11:30", "3.091", "pleamar"),
                ("17:41", "1.308", "bajamar"),
            ],
        ),
        date(2027, 1, 2),
    )
    assert len(ev3) == 3

    # Caso borde: `marea` como diccionario único y hora `24:00`
    single_payload = {
        "mareas": {
            "fecha": "2026-12-31",
            "datos": {"marea": {"hora": "24:00", "altura": "3.25", "tipo": "pleamar"}},
        }
    }
    ev_single = parse_ihm_day_payload(single_payload, d)
    assert len(ev_single) == 1
    assert ev_single[0]["dtUtc"] == datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc)
    assert ev_single[0]["height"] == pytest.approx(3.25)

    # Entradas malformadas / vacías
    assert parse_ihm_day_payload({}, d) == []
    assert parse_ihm_day_payload({"mareas": {"datos": {"marea": [{"hora": "99:99", "altura": "2.0", "tipo": "pleamar"}]}}}, d) == []
    assert parse_ihm_day_payload({"mareas": {"datos": {"marea": [{"hora": "05:00", "altura": "NaN", "tipo": "pleamar"}]}}}, d) == []


def test_utc_to_madrid_winter_summer_and_dst_transitions() -> None:
    # Invierno (CET = UTC+1): 02:46 UTC -> 03:46 CET
    winter_start = date(2026, 12, 31)
    winter_events = parse_ihm_day_payload(_make_ihm_response("11", winter_start, _standard_day_events()), winter_start)
    samples_w, extremes_w = build_ihm_tide_series(winter_events, winter_start, total_days=2)
    assert extremes_w[0]["timeLabel"] == "03:46"
    assert extremes_w[0]["hoursFromStart"] == pytest.approx(3.77, abs=0.01)
    assert len(samples_w) == 2 * 48 + 1

    # Verano (CEST = UTC+2): 22:33 UTC del Día -1 -> 00:33 CEST del Día 0
    summer_start = date(2026, 7, 15)
    summer_events = [
        {"dtUtc": datetime(2026, 7, 14, 22, 33, tzinfo=timezone.utc), "height": 0.42, "type": "low"},
        {"dtUtc": datetime(2026, 7, 15, 4, 0, tzinfo=timezone.utc), "height": 3.725, "type": "high"},
        {"dtUtc": datetime(2026, 7, 15, 9, 54, tzinfo=timezone.utc), "height": 0.42, "type": "low"},
        {"dtUtc": datetime(2026, 7, 15, 16, 16, tzinfo=timezone.utc), "height": 4.111, "type": "high"},
        {"dtUtc": datetime(2026, 7, 15, 22, 33, tzinfo=timezone.utc), "height": 0.209, "type": "low"},
    ]
    _samples_s, extremes_s = build_ihm_tide_series(summer_events, summer_start, total_days=2)
    assert extremes_s[0]["dayIndex"] == 0
    assert extremes_s[0]["timeLabel"] == "00:33"
    assert extremes_s[1]["dayIndex"] == 0
    assert extremes_s[1]["timeLabel"] == "06:00"
    # 22:33 UTC del 15 de julio es 00:33 CEST del 16 de julio (día 1)
    assert extremes_s[-1]["dayIndex"] == 1
    assert extremes_s[-1]["timeLabel"] == "00:33"

    # Salto DST primavera (2026-03-29): timestamps UTC monótonos y sin desfase de 1h en día 1/2
    spring_start = date(2026, 3, 29)
    utc_ts = [local_wall_hour_to_utc_ts(spring_start, step * 0.5) for step in range(-3, 48 * 3 - 2)]
    assert all(utc_ts[i] <= utc_ts[i + 1] for i in range(len(utc_ts) - 1))
    # El hueco 02:30 se ajusta al instante de transición 03:00 CEST (01:00 UTC)
    assert local_wall_hour_to_utc_ts(spring_start, 2.5) == local_wall_hour_to_utc_ts(spring_start, 3.0)
    spring_events = [
        {"dtUtc": datetime(2026, 3, 29, 0, 48, tzinfo=timezone.utc), "height": 3.50, "type": "high"},
        {"dtUtc": datetime(2026, 3, 29, 7, 5, tzinfo=timezone.utc), "height": 1.03, "type": "low"},
        {"dtUtc": datetime(2026, 3, 30, 1, 15, tzinfo=timezone.utc), "height": 3.40, "type": "high"},
    ]
    _sp_samples, sp_extremes = build_ihm_tide_series(spring_events, spring_start, total_days=3)
    # 00:48 UTC el 29 mar (CET) -> 01:48
    assert sp_extremes[0]["timeLabel"] == "01:48"
    # 07:05 UTC el 29 mar (CEST) -> 09:05
    assert sp_extremes[1]["timeLabel"] == "09:05"
    # 01:15 UTC el 30 mar (CEST, día 1) -> 03:15 -> hoursFromStart = 24 + 3.25 = 27.25
    assert sp_extremes[2]["dayIndex"] == 1
    assert sp_extremes[2]["timeLabel"] == "03:15"
    assert sp_extremes[2]["hoursFromStart"] == pytest.approx(27.25)

    # Salto DST otoño (2026-10-25): 02:16 UTC ya es CET (UTC+1) -> 03:16
    autumn_start = date(2026, 10, 25)
    autumn_events = [
        {"dtUtc": datetime(2026, 10, 25, 0, 30, tzinfo=timezone.utc), "height": 0.90, "type": "low"},  # 02:30 CEST
        {"dtUtc": datetime(2026, 10, 25, 2, 16, tzinfo=timezone.utc), "height": 3.66, "type": "high"},  # 03:16 CET
        {"dtUtc": datetime(2026, 10, 25, 8, 20, tzinfo=timezone.utc), "height": 0.55, "type": "low"},  # 09:20 CET
    ]
    _au_samples, au_extremes = build_ihm_tide_series(autumn_events, autumn_start, total_days=2)
    assert [e["timeLabel"] for e in au_extremes] == ["02:30", "03:16", "09:20"]


def test_offset_min_and_cosine_interpolation() -> None:
    start = date(2026, 12, 31)
    events = [
        {"dtUtc": datetime(2026, 12, 31, 0, 0, tzinfo=timezone.utc), "height": 1.0, "type": "low"},
        {"dtUtc": datetime(2026, 12, 31, 6, 0, tzinfo=timezone.utc), "height": 3.0, "type": "high"},
    ]
    samples, extremes = build_ihm_tide_series(events, start, total_days=16, offset_minutes=4)
    # 00:00 UTC + 4 min -> 01:04 CET
    assert extremes[0]["timeLabel"] == "01:04"
    assert len(samples) == 769
    assert samples[0]["hoursFromStart"] == pytest.approx(-1.5)
    assert samples[-1]["hoursFromStart"] == pytest.approx(382.5)

    # Exactitud de interpolación cosenoidal
    t0 = datetime(2026, 12, 31, 0, 0, tzinfo=timezone.utc).timestamp()
    t1 = datetime(2026, 12, 31, 6, 0, tzinfo=timezone.utc).timestamp()
    pts = [(t0, 1.0), (t1, 3.0)]
    assert interpolate_tide_cosine(pts, t0) == pytest.approx(1.0)
    assert interpolate_tide_cosine(pts, t1) == pytest.approx(3.0)
    assert interpolate_tide_cosine(pts, (t0 + t1) / 2.0) == pytest.approx(2.0)
    # En u=0.25: 1 + 2 * (1 - cos(pi/4))/2 = 1 + (1 - sqrt(2)/2) ≈ 1.2929
    assert interpolate_tide_cosine(pts, t0 + 0.25 * (t1 - t0)) == pytest.approx(1.2929, abs=1e-3)


def test_barometric_correction_and_astronomical_tide_coeff() -> None:
    assert calculate_barometric_delta_m(1013.0) == pytest.approx(0.0)
    assert calculate_barometric_delta_m(993.0) == pytest.approx(0.20)
    assert calculate_barometric_delta_m(950.0) == pytest.approx(0.35)
    assert calculate_barometric_delta_m(1033.0) == pytest.approx(-0.20)
    assert calculate_barometric_delta_m(1060.0) == pytest.approx(-0.35)

    # Extrapolación acotada a 3h en los bordes
    p_series = [(0.0, 993.0), (24.0, 1033.0)]
    assert interpolate_pressure_at_hour(p_series, -1.5) == pytest.approx(993.0)
    assert interpolate_pressure_at_hour(p_series, -4.0) is None
    assert interpolate_pressure_at_hour(p_series, 12.0) == pytest.approx(1013.0)
    assert interpolate_pressure_at_hour(p_series, 28.0) is None

    samples = [
        {"hoursFromStart": 0.0, "height": 1.0, "astronomicalHeight": 1.0},
        {"hoursFromStart": 6.0, "height": 3.5, "astronomicalHeight": 3.5},
        {"hoursFromStart": 12.0, "height": 1.0, "astronomicalHeight": 1.0},
        {"hoursFromStart": 36.0, "height": 2.0, "astronomicalHeight": 2.0},
    ]
    extremes = [
        {"type": "low", "hoursFromStart": 0.0, "timeLabel": "00:00", "height": 1.0, "astronomicalHeight": 1.0, "dayIndex": 0},
        {"type": "high", "hoursFromStart": 6.0, "timeLabel": "06:00", "height": 3.5, "astronomicalHeight": 3.5, "dayIndex": 0},
    ]
    # Borrasca profunda (993 hPa -> +0.20 m) en día 0, y fuera de rango en h=36
    adj_s, adj_e, adjusted = apply_barometric_correction(samples, extremes, [(0.0, 993.0), (12.0, 993.0)])
    assert adjusted is True
    assert adj_s[0]["height"] == pytest.approx(1.20)
    assert adj_s[0]["astronomicalHeight"] == pytest.approx(1.0)
    assert adj_s[0]["barometricAdjusted"] is True
    assert adj_s[3]["height"] == pytest.approx(2.0)
    assert adj_s[3]["barometricAdjusted"] is False
    assert adj_e[1]["height"] == pytest.approx(3.70)
    assert adj_e[1]["astronomicalHeight"] == pytest.approx(3.5)

    h_val, astro_val = evaluate_tide_height_at_hour(adj_s, 3.0)
    assert h_val == pytest.approx(2.45)
    assert astro_val == pytest.approx(2.25)

    # El coeficiente diario se calcula sobre la marea astronómica pura (no afectada por presión)
    dummy_slots = [
        {
            "index": 0,
            "dayIndex": 0,
            "dateKey": "2026-12-31",
            "hour": 0,
            "hoursFromStart": 0.0,
            "isNight": True,
            "waveHeight": 1.0,
            "waveDirection": 315.0,
            "wavePeriod": 10.0,
            "wavePower": 5.0,
            "windSpeed": 10.0,
            "windGust": 15.0,
            "windDirection": 270.0,
            "pressure": 993.0,
            "pressureTrend": "steady",
            "tideHeight": 1.2,
        }
    ]
    days_astro = _build_day_summaries(dummy_slots, samples, extremes)
    days_adj = _build_day_summaries(dummy_slots, adj_s, adj_e)
    assert days_adj[0]["tideCoeff"] == days_astro[0]["tideCoeff"]


def test_port_grouping_and_sqlite_24h_ttl_cache(tmp_path: Path) -> None:
    db_file = tmp_path / "ihm_cache.db"
    init_db(db_file)
    start_now = datetime(2026, 12, 31, 10, 0, tzinfo=MADRID_TZ)
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        port_id = request.url.params["id"]
        date_str = request.url.params["date"]
        calls.append((port_id, date_str))
        d = datetime.strptime(date_str, "%Y%m%d").date()
        return httpx.Response(200, json=_make_ihm_response(port_id, d, _standard_day_events()))

    async def _run() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            conn1 = IhmTidesConnector(
                client=client,
                db_path=db_file,
                request_delay_seconds=0.0,
                reference_now_madrid=start_now,
            )
            conn1.begin_cycle()
            try:
                for spot in SPOTS:
                    payload = await conn1.fetch_for_spot(spot)
                    assert payload is not None
                    assert payload["source"] == "IHM"
                    assert payload["tideSource"] == "ihm"
                    assert len(payload["tideSamples"]) == 769
                    assert len(payload["tideExtremes"]) >= 56
            finally:
                conn1.end_cycle()

            # 6 puertos únicos * 18 días (día -1 .. día 16) = 108 peticiones (no 8*18=144)
            assert len(calls) == 6 * 18

            # Segunda pasada con instancia nueva dentro de las 24 h: 0 peticiones HTTP
            calls.clear()
            conn2 = IhmTidesConnector(
                client=client,
                db_path=db_file,
                request_delay_seconds=0.0,
                reference_now_madrid=start_now,
            )
            ribadeo = get_spot_by_id("ribadeo-catedrais")
            assert ribadeo is not None
            payload2 = await conn2.fetch_for_spot(ribadeo)
            assert payload2 is not None
            assert len(calls) == 0

            # Expirar una entrada (>24 h) debe forzar re-consulta solo de ese día
            expired_ts = int(time.time() * 1000) - (IHM_CACHE_TTL_SECONDS + 60) * 1000
            with sqlite3.connect(str(db_file)) as sq:
                sq.execute(
                    "UPDATE raw_observations SET fetched_at = ? WHERE source = 'ihm_tides' AND spot_id = 'ihm_port:11' AND valid_time = '2026-12-31'",
                    (expired_ts,),
                )
                sq.commit()

            payload3 = await conn2.fetch_for_spot(ribadeo)
            assert payload3 is not None
            assert calls == [("11", "20261231")]

    asyncio.run(_run())


def test_clean_fallback_when_ihm_is_down(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db_file = tmp_path / "ihm_down.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    init_db(db_file)
    calls = 0

    def failing_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, text="Service Unavailable")

    async def _run_with_client() -> None:
        transport = httpx.MockTransport(failing_handler)
        async with httpx.AsyncClient(transport=transport) as client:
            ihm = IhmTidesConnector(
                client=client,
                db_path=db_file,
                request_delay_seconds=0.0,
                reference_now_madrid=datetime(2026, 12, 31, 10, 0, tzinfo=MADRID_TZ),
            )
            test_engine = ForecastEngine(connectors=[ihm, _FakeWeatherConnector()])
            monkeypatch.setattr(server_main, "engine", test_engine)

            with TestClient(server_main.app) as api:
                r_ref = api.post("/api/refresh")
                assert r_ref.status_code == 200
                assert "ribadeo-catedrais" in r_ref.json()["updatedSpots"]

                r_fc = api.get("/api/forecast/ribadeo-catedrais")
                assert r_fc.status_code == 200
                body = r_fc.json()
                assert body["tideSamples"] == []
                assert body["tideExtremes"] == []
                assert body["tideSource"] is None
                assert body["barometricAdjusted"] is None
                assert "IHM" not in (body.get("sourcesUsed") or [])
                assert len(body["slots"]) == 128

    asyncio.run(_run_with_client())
    # Circuit-breaker: 6 puertos * 3 errores consecutivos = 18 llamadas (no 108)
    assert calls == 6 * 3


def test_fastapi_integration_ihm_barometric_forecast(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "ihm_integration.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    init_db(db_file)
    start_now = datetime(2026, 12, 31, 10, 0, tzinfo=MADRID_TZ)

    def handler(request: httpx.Request) -> httpx.Response:
        port_id = request.url.params["id"]
        date_str = request.url.params["date"]
        d = datetime.strptime(date_str, "%Y%m%d").date()
        return httpx.Response(200, json=_make_ihm_response(port_id, d, _standard_day_events()))

    async def _run() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            ihm = IhmTidesConnector(
                client=client,
                db_path=db_file,
                request_delay_seconds=0.0,
                reference_now_madrid=start_now,
            )
            # Presión de 993 hPa -> +0.20 m de marea meteorológica en todos los tramos
            weather = _FakeWeatherConnector(pressure_fn=lambda _idx: 993.0, start_date=start_now.date())
            test_engine = ForecastEngine(connectors=[ihm, weather])
            monkeypatch.setattr(server_main, "engine", test_engine)

            with TestClient(server_main.app) as api:
                r_health = api.get("/api/health")
                assert r_health.status_code == 200
                assert "ihm_tides" in r_health.json()["activeConnectors"]

                r_ref = api.post("/api/refresh")
                assert r_ref.status_code == 200
                assert len(r_ref.json()["updatedSpots"]) == 8

                r_fc = api.get("/api/forecast/ribadeo-catedrais")
                assert r_fc.status_code == 200
                body = r_fc.json()
                assert body["tideSource"] == "ihm"
                assert body["barometricAdjusted"] is True
                assert "IHM" in body["sourcesUsed"]
                assert len(body["tideSamples"]) == 769
                assert len(body["tideExtremes"]) >= 56
                assert body["slots"][0]["astronomicalTideHeight"] is not None
                assert body["slots"][0]["tideHeight"] == pytest.approx(
                    body["slots"][0]["astronomicalTideHeight"] + 0.20,
                    abs=0.01,
                )

                # Verificar que NO se duplicaron filas genéricas por spot en raw_observations
                with sqlite3.connect(str(db_file)) as sq:
                    spots_in_ihm = {
                        r[0]
                        for r in sq.execute(
                            "SELECT DISTINCT spot_id FROM raw_observations WHERE source = 'ihm_tides'"
                        ).fetchall()
                    }
                    assert spots_in_ihm == {
                        "ihm_port:9",
                        "ihm_port:10",
                        "ihm_port:11",
                        "ihm_port:12",
                        "ihm_port:13",
                        "ihm_port:15",
                    }

    asyncio.run(_run())
