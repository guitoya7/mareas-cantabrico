"""Tests unitarios e integración para el motor ensemble ponderado, nowcasting y fiabilidad."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from server import main as server_main
from server.connectors.base import BaseConnector, ConnectorPayload
from server.db import init_db
from server.engine import (
    ForecastEngine,
    apply_buoy_nowcasting,
    calculate_wave_power,
    circular_mean_degrees,
    compute_day_reliability,
    get_connector_weight,
    get_horizon_band,
    weighted_average,
    weighted_spread,
)
from server.models import Spot
from server.spots import get_spot_by_id

MADRID_TZ = ZoneInfo("Europe/Madrid")


def _make_slot(
    idx: int,
    *,
    wave_height: float = 1.5,
    wave_period: float = 10.0,
    wave_direction: float = 315.0,
    wind_speed: float = 15.0,
    wind_gust: float = 22.0,
    wind_direction: float = 270.0,
    pressure: float = 1015.0,
    include_wave: bool = True,
    include_wind: bool = True,
    include_pressure: bool = True,
    base_date: Optional[datetime] = None,
) -> dict[str, Any]:
    ref = base_date or datetime(2026, 12, 31, 0, 0, tzinfo=MADRID_TZ)
    dt = ref + timedelta(hours=idx * 3)
    slot: dict[str, Any] = {
        "index": idx,
        "dayIndex": idx // 8,
        "dateKey": dt.strftime("%Y-%m-%d"),
        "hour": dt.hour,
        "hoursFromStart": float(idx * 3),
    }
    if include_wave:
        slot["waveHeight"] = wave_height
        slot["wavePeriod"] = wave_period
        slot["waveDirection"] = wave_direction
    if include_wind:
        slot["windSpeed"] = wind_speed
        slot["windGust"] = wind_gust
        slot["windDirection"] = wind_direction
    if include_pressure:
        slot["pressure"] = pressure
    return slot


class _FakeEnsembleConnector(BaseConnector):
    def __init__(
        self,
        name: str,
        display_name: str,
        priority: int,
        horizon_hours: int,
        slots: dict[int, dict[str, Any]],
        realtime_buoy: Optional[dict[str, Any]] = None,
    ) -> None:
        self.name = name
        self.display_name = display_name
        self.priority = priority
        self.max_horizon_hours = horizon_hours
        self._slots = slots
        self._realtime_buoy = realtime_buoy

    async def fetch_for_spot(self, spot: Spot) -> ConnectorPayload:
        payload: ConnectorPayload = {
            "source": self.display_name,
            "fetchedAt": 1767171600000,
            "horizonHours": self.max_horizon_hours,
            "slots": self._slots,
        }
        if self._realtime_buoy is not None:
            payload["realtimeBuoy"] = self._realtime_buoy
        return payload


def test_horizon_weights_ordering_and_bands() -> None:
    assert get_horizon_band(0) == "short"
    assert get_horizon_band(48) == "short"
    assert get_horizon_band(51) == "medium"
    assert get_horizon_band(120) == "medium"
    assert get_horizon_band(123) == "long"
    assert get_horizon_band(381) == "long"

    # Corto plazo (0-48 h): locales/alta res > DWD > ECMWF > NOAA
    for local_name in ("meteogalicia", "aemet", "copernicus_ibi", "meteofrance", "puertos_estado"):
        assert get_connector_weight(local_name, 12) > get_connector_weight("dwd_icon_eu", 12)
    assert get_connector_weight("dwd_icon_eu", 12) > get_connector_weight("ecmwf_opendata", 12)
    assert get_connector_weight("ecmwf_opendata", 12) > get_connector_weight("noaa_gfs", 12)

    # Medio plazo (48-120 h): DWD, ECMWF, Copernicus IBI, Météo-France > NOAA
    for med_name in ("dwd_icon_eu", "ecmwf_opendata", "copernicus_ibi", "meteofrance"):
        assert get_connector_weight(med_name, 72) > get_connector_weight("noaa_gfs", 72)

    # Largo plazo (120-384 h): ECMWF > NOAA
    assert get_connector_weight("ecmwf_opendata", 168) > get_connector_weight("noaa_gfs", 168)


def test_weighted_average_and_dynamic_normalization() -> None:
    assert weighted_average([10.0], [0.15]) == 10.0
    assert weighted_average([10.0, 20.0], [3.0, 1.0]) == pytest.approx(12.5)
    # Pesos en cero o no finitos no producen ZeroDivisionError
    assert weighted_average([10.0, 20.0], [0.0, 0.0]) == pytest.approx(15.0)
    assert weighted_average([], []) is None


def test_circular_mean_weighted_wraparound_and_safety() -> None:
    assert circular_mean_degrees([350.0, 10.0]) == 0.0
    assert circular_mean_degrees([350.0, 10.0], [1.0, 1.0]) == 0.0
    # Peso mayor en 350° tira del promedio hacia 355°
    assert circular_mean_degrees([350.0, 10.0], [3.0, 1.0]) == 355.0
    # Peso mayor en 10° tira del promedio hacia 5°
    assert circular_mean_degrees([350.0, 10.0], [1.0, 3.0]) == 5.0
    # Casos límite: vacío, pesos cero y redondeo en frontera 359.99° -> 0.0°
    assert circular_mean_degrees([]) == 0.0
    assert circular_mean_degrees([350.0, 10.0], [0.0, 0.0]) == 0.0
    assert circular_mean_degrees([359.99], [1.0]) == 0.0
    # Ángulos opuestos desempatan hacia el de mayor peso sin NaN
    assert circular_mean_degrees([0.0, 180.0], [2.0, 1.0]) == 0.0


def test_engine_horizon_blending_and_weighted_directions() -> None:
    tapia = get_spot_by_id("tapia")
    assert tapia is not None

    # 0h (corto): MG (w=1.0), DWD (w=0.6), ECMWF (w=0.2), NOAA (w=0.15)
    # 72h (medio): MG (w=0.75), DWD (w=1.0), ECMWF (w=1.0), NOAA (w=0.35)
    # 144h (largo): ECMWF (w=0.75), NOAA (w=0.25)
    # 264h (día 11): solo NOAA (normalizado al 100%)
    mg_slots = {
        0: _make_slot(0, wave_height=2.0, wave_period=12.0, wave_direction=350.0, wind_speed=10.0, wind_gust=16.0, wind_direction=350.0, pressure=1020.0),
        24: _make_slot(24, wave_height=2.0, wave_period=12.0, wave_direction=320.0, wind_speed=10.0, wind_gust=15.0, wind_direction=320.0, pressure=1020.0),
    }
    dwd_slots = {
        0: _make_slot(0, include_wave=False, wind_speed=20.0, wind_gust=30.0, wind_direction=10.0, pressure=1010.0),
        24: _make_slot(24, include_wave=False, wind_speed=30.0, wind_gust=42.0, wind_direction=10.0, pressure=1008.0),
    }
    ecmwf_slots = {
        0: _make_slot(0, wave_height=4.0, wave_period=16.0, wave_direction=10.0, wind_speed=30.0, wind_gust=40.0, wind_direction=10.0, pressure=1000.0),
        24: _make_slot(24, wave_height=4.0, wave_period=14.0, wave_direction=300.0, wind_speed=30.0, wind_gust=40.0, wind_direction=350.0, pressure=1008.0),
        48: _make_slot(48, wave_height=2.0, wave_period=11.0, wave_direction=350.0, wind_speed=20.0, wind_gust=28.0, wind_direction=350.0, pressure=1010.0),
    }
    noaa_slots = {
        0: _make_slot(0, wave_height=5.0, wave_period=18.0, wave_direction=10.0, wind_speed=40.0, wind_gust=50.0, wind_direction=10.0, pressure=995.0),
        24: _make_slot(24, wave_height=1.0, wave_period=9.0, wave_direction=280.0, wind_speed=5.0, wind_gust=10.0, wind_direction=10.0, pressure=1030.0),
        48: _make_slot(48, wave_height=3.0, wave_period=15.0, wave_direction=10.0, wind_speed=40.0, wind_gust=52.0, wind_direction=10.0, pressure=1022.0),
        88: _make_slot(88, wave_height=1.8, wave_period=10.5, wave_direction=310.0, wind_speed=18.0, wind_gust=25.0, wind_direction=290.0, pressure=1016.0),
    }

    engine = ForecastEngine(
        connectors=[
            _FakeEnsembleConnector("meteogalicia", "MeteoGalicia", 10, 96, mg_slots),
            _FakeEnsembleConnector("dwd_icon_eu", "DWD ICON-EU", 30, 120, dwd_slots),
            _FakeEnsembleConnector("ecmwf_opendata", "ECMWF Open Data", 40, 240, ecmwf_slots),
            _FakeEnsembleConnector("noaa_gfs", "NOAA GFS", 50, 384, noaa_slots),
        ]
    )
    forecast = engine._merge_payloads_by_horizon(
        tapia,
        [(c, c._slots and {"source": c.display_name, "horizonHours": c.max_horizon_hours, "slots": c._slots}) for c in engine.connectors],
        1767171600000,
    )
    assert forecast is not None
    by_idx = {s.index: s for s in forecast.slots}

    # Slot 0: ola dominada por MeteoGalicia (w=1.0 vs ECMWF 0.2 y NOAA 0.15)
    exp_w0 = round((2.0 * 1.0 + 4.0 * 0.2 + 5.0 * 0.15) / 1.35, 2)
    assert by_idx[0].waveHeight == exp_w0
    assert by_idx[0].waveDirection == circular_mean_degrees([350.0, 10.0, 10.0], [1.0, 0.2, 0.15])
    assert by_idx[0].wavePower == float(calculate_wave_power(by_idx[0].waveHeight, by_idx[0].wavePeriod))

    # Slot 24 (72h, medio): ECMWF + DWD pesan 1.0 cada uno vs MG 0.75 y NOAA 0.35
    exp_ws24 = round((10.0 * 0.75 + 30.0 * 1.0 + 30.0 * 1.0 + 5.0 * 0.35) / (0.75 + 1.0 + 1.0 + 0.35), 1)
    assert by_idx[24].windSpeed == exp_ws24

    # Slot 48 (144h, largo): ECMWF (0.75) + NOAA (0.25)
    assert by_idx[48].waveHeight == 2.25
    assert by_idx[48].wavePeriod == 12.0
    assert by_idx[48].waveDirection == 355.0
    assert by_idx[48].windSpeed == 25.0
    assert by_idx[48].windDirection == 355.0
    assert by_idx[48].pressure == 1013.0

    # Slot 88 (264h, día 11): solo NOAA -> normalizado al 100%, nunca "high"
    assert by_idx[88].waveHeight == 1.8
    assert by_idx[88].windSpeed == 18.0
    day11 = next(d for d in forecast.days if d.dayIndex == 11)
    assert day11.reliability != "high"


def test_buoy_nowcasting_decay_exposure_clamp_and_floors() -> None:
    tapia = get_spot_by_id("tapia")
    ria_eo = get_spot_by_id("ria-eo-castropol")
    assert tapia is not None and ria_eo is not None

    # Caso 1: sesgo positivo extremo (+2.0 m -> clamp +0.8 m; +5.0 s -> clamp +3.0 s)
    tapia_slots = [_make_slot(i, wave_height=1.5, wave_period=10.0) for i in range(7)]
    ria_slots = [_make_slot(i, wave_height=1.5, wave_period=10.0) for i in range(7)]
    fresh_buoy = {
        "stationName": "Boya de Cabo de Peñas",
        "waveHeight": 3.5,
        "wavePeriod": 15.0,
        "isStale": False,
    }
    assert apply_buoy_nowcasting(tapia_slots, fresh_buoy, tapia) is True
    assert apply_buoy_nowcasting(ria_slots, fresh_buoy, ria_eo) is True

    # h=0 (100%): bias escalado por swellExposure (tapia 1.12 vs ria-eo 0.42)
    assert tapia_slots[0]["waveHeight"] == round(1.5 + 0.8 * tapia.swellExposure, 2)
    assert ria_slots[0]["waveHeight"] == round(1.5 + 0.8 * ria_eo.swellExposure, 2)
    assert tapia_slots[0]["waveHeight"] > ria_slots[0]["waveHeight"]
    assert tapia_slots[0]["wavePeriod"] == 13.0
    assert tapia_slots[0]["wavePower"] == float(
        calculate_wave_power(tapia_slots[0]["waveHeight"], tapia_slots[0]["wavePeriod"])
    )

    # Decaimiento lineal: h=3 (75%), h=6 (50%), h=9 (25%), h=12 (0%), h=15 (0%)
    for slot_idx, decay in ((1, 0.75), (2, 0.5), (3, 0.25), (4, 0.0), (5, 0.0)):
        exp_h = round(1.5 + 0.8 * tapia.swellExposure * decay, 2)
        exp_t = round(10.0 + 3.0 * decay, 1)
        assert tapia_slots[slot_idx]["waveHeight"] == exp_h
        assert tapia_slots[slot_idx]["wavePeriod"] == exp_t

    # Caso 2: boya stale o ausente no modifica nada
    stale_slots = [_make_slot(i, wave_height=1.5, wave_period=10.0) for i in range(5)]
    stale_buoy = {"stationName": "Boya vieja", "waveHeight": 3.0, "wavePeriod": 14.0, "isStale": True}
    assert apply_buoy_nowcasting(stale_slots, stale_buoy, tapia) is False
    assert stale_slots[0]["waveHeight"] == 1.5
    assert stale_slots[0]["wavePeriod"] == 10.0
    assert apply_buoy_nowcasting(stale_slots, None, tapia) is False

    # Caso 3: sesgo negativo fuerte nunca produce waveHeight < 0.1 ni wavePeriod < 3.0
    tiny_slots = [_make_slot(i, wave_height=0.3, wave_period=4.0) for i in range(5)]
    calm_buoy = {"stationName": "Boya calma", "waveHeight": 0.05, "wavePeriod": 1.0, "isStale": False}
    assert apply_buoy_nowcasting(tiny_slots, calm_buoy, tapia) is True
    for slot in tiny_slots:
        assert slot["waveHeight"] >= 0.1
        assert slot["wavePeriod"] >= 3.0


def test_joint_reliability_classification_and_caps() -> None:
    # Acuerdo multi-modelo en día 0 -> high
    score_high, rel_high = compute_day_reliability(day_index=0, wind_spread_kmh=2.0, wave_spread_m=0.1, models_count=3)
    assert rel_high == "high"
    assert score_high >= 75

    # Fuerte divergencia solo en viento -> penalizado (no high; extremo -> low)
    score_wind_med, rel_wind_med = compute_day_reliability(day_index=0, wind_spread_kmh=12.0, wave_spread_m=0.05, models_count=3)
    assert score_wind_med < score_high
    assert rel_wind_med != "high"
    _, rel_wind_low = compute_day_reliability(day_index=0, wind_spread_kmh=25.0, wave_spread_m=0.05, models_count=3)
    assert rel_wind_low == "low"

    # Fuerte divergencia solo en oleaje -> penalizado (no high; extremo -> low)
    score_wave_med, rel_wave_med = compute_day_reliability(day_index=0, wind_spread_kmh=1.0, wave_spread_m=0.8, models_count=3)
    assert score_wave_med < score_high
    assert rel_wave_med != "high"
    _, rel_wave_low = compute_day_reliability(day_index=0, wind_spread_kmh=1.0, wave_spread_m=2.0, models_count=3)
    assert rel_wave_low == "low"

    # Solo 1 modelo activo en día 0 -> nunca high
    score_single, rel_single = compute_day_reliability(day_index=0, wind_spread_kmh=0.0, wave_spread_m=0.0, models_count=1)
    assert score_single <= 69
    assert rel_single != "high"

    # Días 11-16 (dayIndex >= 10) -> NUNCA high aunque coincidan 3 modelos
    for day_idx in range(10, 16):
        score_late, rel_late = compute_day_reliability(day_index=day_idx, wind_spread_kmh=0.0, wave_spread_m=0.0, models_count=3)
        assert score_late <= 64
        assert rel_late != "high"

    # 2 conectores sin solapamiento métrico -> nunca high
    score_no_overlap, rel_no_overlap = compute_day_reliability(
        day_index=0,
        wind_spread_kmh=0.0,
        wave_spread_m=0.0,
        models_count=2,
        wind_models_count=1,
        wave_models_count=1,
    )
    assert score_no_overlap <= 74
    assert rel_no_overlap != "high"


def test_single_connector_fallback_and_api_cache_headers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "ensemble_api.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    init_db(db_file)

    slots_mg = {i: _make_slot(i, wave_height=1.6, wave_period=11.0, wind_speed=14.0, wind_gust=20.0) for i in range(16)}
    slots_pe = {
        i: _make_slot(i, wave_height=1.8, wave_period=11.5, include_wind=False, include_pressure=False)
        for i in range(8)
    }
    fresh_buoy = {
        "stationName": "Boya de Cabo de Peñas",
        "updatedAt": "2026-12-31T08:00:00+00:00",
        "waveHeight": 2.2,
        "wavePeriod": 13.0,
        "waveDirection": 318.0,
        "waterTemp": 13.8,
        "isStale": False,
    }
    slots_ecmwf = {i: _make_slot(i, wave_height=1.7, wave_period=11.2, wind_speed=16.0, wind_gust=23.0) for i in range(16)}

    engine = ForecastEngine(
        connectors=[
            _FakeEnsembleConnector("meteogalicia", "MeteoGalicia", 10, 96, slots_mg),
            _FakeEnsembleConnector("puertos_estado", "Puertos del Estado", 20, 72, slots_pe, realtime_buoy=fresh_buoy),
            _FakeEnsembleConnector("ecmwf_opendata", "ECMWF Open Data", 40, 240, slots_ecmwf),
        ]
    )
    monkeypatch.setattr(server_main, "engine", engine)

    with TestClient(server_main.app) as client:
        # 404 y 503 NO deben llevar Cache-Control público
        r_404 = client.get("/api/forecast/no-existe")
        assert r_404.status_code == 404
        assert "stale-while-revalidate" not in r_404.headers.get("cache-control", "")

        r_503 = client.get("/api/forecast/tapia")
        assert r_503.status_code == 503
        assert "stale-while-revalidate" not in r_503.headers.get("cache-control", "")

        r_ref = client.post("/api/refresh")
        assert r_ref.status_code == 200

        r_tapia = client.get("/api/forecast/tapia")
        assert r_tapia.status_code == 200
        assert (
            r_tapia.headers.get("cache-control")
            == "public, max-age=1800, stale-while-revalidate=21600"
        )

        data = r_tapia.json()
        assert data["nowcastApplied"] is True
        assert data["days"][0]["confidenceScore"] is not None
        assert 0 <= data["days"][0]["confidenceScore"] <= 100
        spread0 = data["days"][0]["modelSpread"]
        assert spread0["modelsCount"] == 3
        # MG (w=1.0, 14 km/h) vs ECMWF (w=0.2, 16 km/h) -> dispersión ponderada < rango bruto (2.0)
        assert spread0["windSpreadKmh"] == pytest.approx(1.1, abs=0.1)
        # MG (w=1.0, 1.6 m), PE (w=1.0, 1.8 m), ECMWF (w=0.2, 1.7 m) -> dispersión ponderada 0.18 m
        assert spread0["waveSpreadM"] == pytest.approx(0.18, abs=0.02)
        assert data["days"][0]["reliability"] == "high"

        # Resumen de día 0 coherente con el slot 0 ya calibrado por la boya
        assert data["days"][0]["maxWave"] >= data["slots"][0]["waveHeight"]
        assert data["days"][0]["maxPower"] >= data["slots"][0]["wavePower"]

        # Solo 1 conector activo: sin división por cero, previsión válida y nunca "high"
        single_engine = ForecastEngine(
            connectors=[_FakeEnsembleConnector("noaa_gfs", "NOAA GFS", 50, 384, slots_ecmwf)]
        )
        tapia_spot = get_spot_by_id("tapia")
        assert tapia_spot is not None
        single_fc = single_engine._merge_payloads_by_horizon(
            tapia_spot,
            [(single_engine.connectors[0], {"source": "NOAA GFS", "horizonHours": 384, "slots": slots_ecmwf})],
            1767171600000,
        )
        assert single_fc is not None
        assert single_fc.nowcastApplied is False
        assert single_fc.days[0].modelSpread == {
            "windSpreadKmh": 0.0,
            "waveSpreadM": 0.0,
            "modelsCount": 1,
        }
        assert single_fc.days[0].reliability != "high"


def test_weighted_spread_and_storm_vs_calm_reliability() -> None:
    tapia = get_spot_by_id("tapia")
    assert tapia is not None

    # Dos modelos de igual peso coinciden con |a - b|
    assert weighted_spread([10.0, 20.0], [1.0, 1.0]) == pytest.approx(10.0)
    # En 0-48h un modelo global con peso bajo no infla artificialmente la dispersión costera
    coastal_weighted = weighted_spread([50.0, 51.0, 49.0, 25.0], [1.0, 1.0, 1.0, 0.15])
    assert coastal_weighted < 5.0

    # (a) Calma con modelos alineados -> fiabilidad alta
    calm_mg = {i: _make_slot(i, wave_height=1.0, wind_speed=10.0, wind_gust=14.0) for i in range(8)}
    calm_aemet = {i: _make_slot(i, include_wave=False, wind_speed=11.0, wind_gust=15.0) for i in range(8)}
    calm_cop = {i: _make_slot(i, wave_height=1.05, include_wind=False, include_pressure=False) for i in range(8)}
    calm_ecmwf = {i: _make_slot(i, wave_height=1.1, wind_speed=11.5, wind_gust=15.5) for i in range(8)}
    calm_engine = ForecastEngine(
        connectors=[
            _FakeEnsembleConnector("meteogalicia", "MeteoGalicia", 10, 96, calm_mg),
            _FakeEnsembleConnector("aemet", "AEMET", 15, 72, calm_aemet),
            _FakeEnsembleConnector("copernicus_ibi", "Copernicus IBI", 25, 120, calm_cop),
            _FakeEnsembleConnector("ecmwf_opendata", "ECMWF Open Data", 40, 240, calm_ecmwf),
        ]
    )
    calm_fc = calm_engine._merge_payloads_by_horizon(
        tapia,
        [(c, {"source": c.display_name, "horizonHours": c.max_horizon_hours, "slots": c._slots}) for c in calm_engine.connectors],
        1767171600000,
    )
    assert calm_fc is not None
    assert calm_fc.days[0].reliability == "high"
    assert calm_fc.days[0].confidenceScore is not None
    assert calm_fc.days[0].confidenceScore >= 85

    # (b) Temporal fuerte (50 km/h y 4.5 m) el Día 0 con modelos costeros alineados y globales rezagados:
    # la fiabilidad debe ser realista (media/alta, >= 50%), sin desplomarse al 8%
    storm_mg = {i: _make_slot(i, wave_height=4.5, wind_speed=50.0, wind_gust=68.0) for i in range(8)}
    storm_aemet = {i: _make_slot(i, include_wave=False, wind_speed=52.0, wind_gust=70.0) for i in range(8)}
    storm_mf = {i: _make_slot(i, wave_height=4.4, wind_speed=49.0, wind_gust=66.0) for i in range(8)}
    storm_cop = {i: _make_slot(i, wave_height=4.6, include_wind=False, include_pressure=False) for i in range(8)}
    storm_dwd = {i: _make_slot(i, include_wave=False, wind_speed=48.0, wind_gust=65.0) for i in range(8)}
    storm_ecmwf = {i: _make_slot(i, wave_height=3.2, wind_speed=30.0, wind_gust=42.0) for i in range(8)}
    storm_noaa = {i: _make_slot(i, wave_height=3.0, wind_speed=26.0, wind_gust=36.0) for i in range(8)}
    storm_engine = ForecastEngine(
        connectors=[
            _FakeEnsembleConnector("meteogalicia", "MeteoGalicia", 10, 96, storm_mg),
            _FakeEnsembleConnector("aemet", "AEMET", 15, 72, storm_aemet),
            _FakeEnsembleConnector("meteofrance", "Météo-France", 22, 96, storm_mf),
            _FakeEnsembleConnector("copernicus_ibi", "Copernicus IBI", 25, 120, storm_cop),
            _FakeEnsembleConnector("dwd_icon_eu", "DWD ICON-EU", 30, 120, storm_dwd),
            _FakeEnsembleConnector("ecmwf_opendata", "ECMWF Open Data", 40, 240, storm_ecmwf),
            _FakeEnsembleConnector("noaa_gfs", "NOAA GFS", 50, 384, storm_noaa),
        ]
    )
    storm_fc = storm_engine._merge_payloads_by_horizon(
        tapia,
        [(c, {"source": c.display_name, "horizonHours": c.max_horizon_hours, "slots": c._slots}) for c in storm_engine.connectors],
        1767171600000,
    )
    assert storm_fc is not None
    day0_storm = storm_fc.days[0]
    assert day0_storm.confidenceScore is not None
    assert day0_storm.confidenceScore >= 50
    assert day0_storm.reliability in ("medium", "high")
    # Dispersión ponderada dominada por costeros (muy inferior al rango bruto 52-26=26 km/h y 4.6-3.0=1.6 m)
    assert day0_storm.modelSpread is not None
    assert day0_storm.modelSpread["windSpreadKmh"] < 12.0
    assert day0_storm.modelSpread["waveSpreadM"] < 0.8

    # Tolerancia híbrida directa en compute_day_reliability para temporal fuerte
    storm_score, storm_rel = compute_day_reliability(
        day_index=0,
        wind_spread_kmh=14.0,
        wave_spread_m=0.95,
        models_count=6,
        mean_wind_kmh=50.0,
        mean_wave_m=4.5,
    )
    assert storm_score >= 50
    assert storm_rel in ("medium", "high")

    # (c) Divergencia severa real entre los propios modelos costeros -> fiabilidad baja
    div_mg = {i: _make_slot(i, wave_height=1.2, wind_speed=15.0, wind_gust=22.0) for i in range(8)}
    div_aemet = {i: _make_slot(i, include_wave=False, wind_speed=55.0, wind_gust=72.0) for i in range(8)}
    div_mf = {i: _make_slot(i, wave_height=4.8, wind_speed=35.0, wind_gust=48.0) for i in range(8)}
    div_cop = {i: _make_slot(i, wave_height=2.8, include_wind=False, include_pressure=False) for i in range(8)}
    div_engine = ForecastEngine(
        connectors=[
            _FakeEnsembleConnector("meteogalicia", "MeteoGalicia", 10, 96, div_mg),
            _FakeEnsembleConnector("aemet", "AEMET", 15, 72, div_aemet),
            _FakeEnsembleConnector("meteofrance", "Météo-France", 22, 96, div_mf),
            _FakeEnsembleConnector("copernicus_ibi", "Copernicus IBI", 25, 120, div_cop),
        ]
    )
    div_fc = div_engine._merge_payloads_by_horizon(
        tapia,
        [(c, {"source": c.display_name, "horizonHours": c.max_horizon_hours, "slots": c._slots}) for c in div_engine.connectors],
        1767171600000,
    )
    assert div_fc is not None
    assert div_fc.days[0].reliability == "low"
    assert div_fc.days[0].confidenceScore is not None
    assert div_fc.days[0].confidenceScore < 45

    # Horizonte largo (120-384h, día 6): dispersión ponderada por ECMWF (0.75) + NOAA (0.25)
    long_ecmwf = {i: _make_slot(i, wave_height=2.0, wind_speed=20.0, wind_gust=28.0) for i in range(48, 56)}
    long_noaa = {i: _make_slot(i, wave_height=3.0, wind_speed=40.0, wind_gust=52.0) for i in range(48, 56)}
    long_engine = ForecastEngine(
        connectors=[
            _FakeEnsembleConnector("ecmwf_opendata", "ECMWF Open Data", 40, 240, long_ecmwf),
            _FakeEnsembleConnector("noaa_gfs", "NOAA GFS", 50, 384, long_noaa),
        ]
    )
    long_fc = long_engine._merge_payloads_by_horizon(
        tapia,
        [(c, {"source": c.display_name, "horizonHours": c.max_horizon_hours, "slots": c._slots}) for c in long_engine.connectors],
        1767171600000,
    )
    assert long_fc is not None
    day6 = next(d for d in long_fc.days if d.dayIndex == 6)
    assert day6.modelSpread is not None
    # 2 * MAD ponderada con pesos 0.75 / 0.25 = 0.75 * |a - b|
    assert day6.modelSpread["windSpreadKmh"] == pytest.approx(15.0, abs=0.1)
    assert day6.modelSpread["waveSpreadM"] == pytest.approx(0.75, abs=0.02)

