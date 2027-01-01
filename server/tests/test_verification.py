"""Tests unitarios e integración para la verificación permanente de modelos y pesos dinámicos."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from server import main as server_main
from server.connectors.base import BaseConnector, ConnectorPayload
from server.db import get_connection, init_db, purge_old_data, save_raw_observation
from server.engine import ForecastEngine
from server.models import Spot
from server.spots import get_spot_by_id
from server.verification import (
    MAX_WEIGHT_MULTIPLIER,
    MIN_WEIGHT_MULTIPLIER,
    get_dynamic_weight_multipliers,
    get_model_scores,
    run_verification_cycle,
)

MADRID_TZ = ZoneInfo("Europe/Madrid")


def _insert_verifications(
    db_path: Path,
    *,
    model_source: str,
    metric: str,
    errors_signed: list[float],
    spot_id: str = "luarca",
    horizon_hours: int = 24,
    days_ago_start: int = 1,
) -> None:
    now_utc = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    conn = get_connection(db_path)
    try:
        for idx, err in enumerate(errors_signed):
            verified_dt = now_utc - timedelta(days=days_ago_start, hours=idx)
            observed = 2.0
            predicted = round(observed + err, 4)
            conn.execute(
                """
                INSERT OR IGNORE INTO model_verification (
                    verified_at, spot_id, model_source, horizon_hours, metric,
                    predicted_value, observed_value, error_signed, error_abs
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    verified_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    spot_id,
                    model_source,
                    horizon_hours,
                    metric,
                    predicted,
                    observed,
                    round(err, 4),
                    round(abs(err), 4),
                ),
            )
        conn.commit()
    finally:
        conn.close()


def test_cold_start_below_20_samples_returns_neutral_multiplier(tmp_path: Path) -> None:
    db_path = tmp_path / "cold_start.db"
    init_db(db_path)

    # Insertar 19 muestras (< 20) con errores muy dispares
    _insert_verifications(
        db_path,
        model_source="copernicus_ibi_wav",
        metric="wave_height",
        errors_signed=[0.05] * 19,
    )
    _insert_verifications(
        db_path,
        model_source="ecmwf_wam",
        metric="wave_height",
        errors_signed=[0.90] * 19,
    )

    multipliers = get_dynamic_weight_multipliers(db_path, days=14)
    assert multipliers["copernicus_ibi_wav"]["wave_height"] == 1.0
    assert multipliers["ecmwf_wam"]["wave_height"] == 1.0

    scores = get_model_scores(db_path, days=14)
    assert scores["status"] == "collecting"
    assert scores["totalSamples"] == 38
    assert scores["windowDays"] == 14


def test_active_calibration_rewards_lower_mae_within_safe_bounds(tmp_path: Path) -> None:
    db_path = tmp_path / "calibrated.db"
    init_db(db_path)

    # Modelo bueno: MAE = 0.15, bias = +0.15 (sobreestima ligeramente)
    _insert_verifications(
        db_path,
        model_source="copernicus_ibi_wav",
        metric="wave_height",
        errors_signed=[0.15] * 25,
    )
    # Modelo medio: MAE = 0.30, bias = -0.30 (subestima)
    _insert_verifications(
        db_path,
        model_source="puertos_simar",
        metric="wave_height",
        errors_signed=[-0.30] * 25,
    )
    # Modelo muy malo: MAE = 2.00 (debe quedar acotado a >= 0.60 y el bueno a <= 1.40)
    _insert_verifications(
        db_path,
        model_source="noaa_gfs_wave",
        metric="wave_height",
        errors_signed=[2.00] * 25,
    )

    multipliers = get_dynamic_weight_multipliers(db_path, days=14)
    m_good = multipliers["copernicus_ibi_wav"]["wave_height"]
    m_mid = multipliers["puertos_simar"]["wave_height"]
    m_bad = multipliers["noaa_gfs_wave"]["wave_height"]

    assert m_good > m_mid > m_bad
    assert MIN_WEIGHT_MULTIPLIER <= m_bad <= MAX_WEIGHT_MULTIPLIER
    assert MIN_WEIGHT_MULTIPLIER <= m_mid <= MAX_WEIGHT_MULTIPLIER
    assert MIN_WEIGHT_MULTIPLIER <= m_good <= MAX_WEIGHT_MULTIPLIER
    assert m_good == MAX_WEIGHT_MULTIPLIER
    assert m_bad == MIN_WEIGHT_MULTIPLIER

    scores = get_model_scores(db_path, days=14)
    assert scores["status"] == "active"
    assert scores["totalSamples"] == 75
    ranking = scores["ranking"]["wave_height"]
    assert [item["source"] for item in ranking] == [
        "copernicus_ibi_wav",
        "puertos_simar",
        "noaa_gfs_wave",
    ]
    assert ranking[0]["bias"] == pytest.approx(0.15, abs=1e-3)
    assert ranking[1]["bias"] == pytest.approx(-0.30, abs=1e-3)


def test_purge_old_data_preserves_model_verification(tmp_path: Path) -> None:
    db_path = tmp_path / "purge_safe.db"
    init_db(db_path)

    now_utc = datetime.now(timezone.utc)
    old_ms = int((now_utc - timedelta(days=10)).timestamp() * 1000)

    # raw_observations antigua (> 7 días) que SÍ debe purgarse
    save_raw_observation(
        source="copernicus_ibi_wav",
        spot_id="luarca",
        fetched_at=old_ms,
        valid_time=(now_utc - timedelta(days=10)).isoformat(),
        payload={"hourly": {}},
        db_path=db_path,
    )
    # model_verification de hace 30 días que NO debe purgarse con purge(days=7)
    _insert_verifications(
        db_path,
        model_source="copernicus_ibi_wav",
        metric="wave_height",
        errors_signed=[0.2] * 5,
        days_ago_start=30,
    )

    purge_res = purge_old_data(days=7, db_path=db_path)
    assert purge_res["deletedRawObservations"] == 1
    assert purge_res["deletedModelVerifications"] == 0

    conn = get_connection(db_path)
    try:
        raw_count = conn.execute("SELECT COUNT(*) FROM raw_observations").fetchone()[0]
        verif_count = conn.execute("SELECT COUNT(*) FROM model_verification").fetchone()[0]
    finally:
        conn.close()

    assert raw_count == 0
    assert verif_count == 5


def test_run_verification_cycle_matches_horizons_and_deduplicates(tmp_path: Path) -> None:
    db_path = tmp_path / "cycle.db"
    init_db(db_path)

    obs_dt = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    obs_ms = int(obs_dt.timestamp() * 1000)
    obs_local_key = obs_dt.astimezone(MADRID_TZ).strftime("%Y-%m-%dT%H:00")
    obs_utc_key = obs_dt.strftime("%Y-%m-%dT%H:00Z")

    # Lectura fresca de boya
    save_raw_observation(
        source="puertos_boya",
        spot_id="luarca",
        fetched_at=obs_ms,
        valid_time=obs_dt.isoformat(),
        payload={
            "spotId": "luarca",
            "isStale": False,
            "readings": [
                {
                    "timestamp": obs_dt.isoformat(),
                    "waveHeight": 2.0,
                    "wavePeriod": 11.0,
                    "windSpeed": 20.0,
                }
            ],
        },
        db_path=db_path,
    )
    # Lectura obsoleta en otro spot (debe ignorarse)
    save_raw_observation(
        source="puertos_boya",
        spot_id="foz",
        fetched_at=obs_ms,
        valid_time=obs_dt.isoformat(),
        payload={
            "spotId": "foz",
            "isStale": True,
            "readings": [{"timestamp": obs_dt.isoformat(), "waveHeight": 2.0}],
        },
        db_path=db_path,
    )

    # Corrida de Copernicus IBI hace 6h (+1h dentro de tolerancia ±2h) en formato hourly (Madrid)
    save_raw_observation(
        source="copernicus_ibi_wav",
        spot_id="luarca",
        fetched_at=obs_ms - 5 * 3600 * 1000,
        valid_time=obs_dt.isoformat(),
        payload={"hourly": {obs_local_key: {"waveHeight": 2.3, "wavePeriod": 10.5}}},
        db_path=db_path,
    )
    # Corrida de ECMWF WAM hace 24h en formato seriesUtc (UTC)
    save_raw_observation(
        source="ecmwf_wam",
        spot_id="luarca",
        fetched_at=obs_ms - 24 * 3600 * 1000,
        valid_time=obs_dt.isoformat(),
        payload={"seriesUtc": {obs_utc_key: {"waveHeight": 1.6, "wavePeriod": 12.0}}},
        db_path=db_path,
    )
    # Corrida de MeteoGalicia WRF hace 48h para viento
    save_raw_observation(
        source="meteogalicia_wrf",
        spot_id="luarca",
        fetched_at=obs_ms - 48 * 3600 * 1000,
        valid_time=obs_dt.isoformat(),
        payload={"hourly": {obs_local_key: {"windSpeed": 24.0}}},
        db_path=db_path,
    )

    first = run_verification_cycle(db_path)
    assert first["inserted"] == 5  # copernicus (2) + ecmwf_wam (2) + meteogalicia_wrf (1)

    # Re-ejecutar no debe insertar duplicados
    second = run_verification_cycle(db_path)
    assert second["inserted"] == 0

    conn = get_connection(db_path)
    try:
        rows = conn.execute(
            "SELECT model_source, horizon_hours, metric, error_signed, error_abs FROM model_verification ORDER BY model_source, metric"
        ).fetchall()
    finally:
        conn.close()

    assert len(rows) == 5
    by_key = {(r["model_source"], r["metric"]): r for r in rows}
    assert by_key[("copernicus_ibi_wav", "wave_height")]["horizon_hours"] == 6
    assert by_key[("copernicus_ibi_wav", "wave_height")]["error_signed"] == pytest.approx(0.3, abs=1e-4)
    assert by_key[("ecmwf_wam", "wave_height")]["horizon_hours"] == 24
    assert by_key[("ecmwf_wam", "wave_height")]["error_signed"] == pytest.approx(-0.4, abs=1e-4)
    assert by_key[("meteogalicia_wrf", "wind_speed")]["horizon_hours"] == 48
    assert by_key[("meteogalicia_wrf", "wind_speed")]["error_abs"] == pytest.approx(4.0, abs=1e-4)


def test_engine_dynamic_multipliers_zero_regression_and_weighting() -> None:
    spot = get_spot_by_id("luarca")
    assert spot is not None

    class _DummyConnector(BaseConnector):
        def __init__(self, name: str, wave_h: float) -> None:
            self.name = name
            self.display_name = name
            self.priority = 10
            self.max_horizon_hours = 48
            self._wave_h = wave_h

        async def fetch_for_spot(self, s: Spot) -> ConnectorPayload:
            return {
                "source": self.display_name,
                "fetchedAt": 1767171600000,
                "horizonHours": 48,
                "slots": {
                    0: {
                        "index": 0,
                        "dayIndex": 0,
                        "dateKey": "2026-12-31",
                        "hour": 0,
                        "hoursFromStart": 0.0,
                        "waveHeight": self._wave_h,
                        "wavePeriod": 10.0,
                        "waveDirection": 315.0,
                        "windSpeed": 15.0,
                        "windGust": 20.0,
                        "windDirection": 270.0,
                        "pressure": 1015.0,
                    }
                },
            }

    c_cop = _DummyConnector("copernicus_ibi", 2.0)
    c_sim = _DummyConnector("puertos_estado", 1.0)
    p_cop = {
        "source": "Copernicus",
        "horizonHours": 48,
        "slots": {0: {"index": 0, "dayIndex": 0, "dateKey": "2026-12-31", "hour": 0, "hoursFromStart": 0.0, "waveHeight": 2.0, "wavePeriod": 10.0, "waveDirection": 315.0}},
    }
    p_sim = {
        "source": "SIMAR",
        "horizonHours": 48,
        "slots": {0: {"index": 0, "dayIndex": 0, "dateKey": "2026-12-31", "hour": 0, "hoursFromStart": 0.0, "waveHeight": 1.0, "wavePeriod": 10.0, "waveDirection": 315.0}},
    }

    engine = ForecastEngine(connectors=[c_cop, c_sim])
    base_fc = engine._merge_payloads_by_horizon(spot, [(c_cop, p_cop), (c_sim, p_sim)], 1767171600000)
    empty_fc = engine._merge_payloads_by_horizon(
        spot, [(c_cop, p_cop), (c_sim, p_sim)], 1767171600000, dynamic_multipliers={}
    )
    assert base_fc is not None and empty_fc is not None
    assert base_fc.slots[0].waveHeight == empty_fc.slots[0].waveHeight == 1.5

    weighted_fc = engine._merge_payloads_by_horizon(
        spot,
        [(c_cop, p_cop), (c_sim, p_sim)],
        1767171600000,
        dynamic_multipliers={
            "copernicus_ibi_wav": {"wave_height": 1.4},
            "puertos_simar": {"wave_height": 0.6},
        },
    )
    assert weighted_fc is not None
    # (2.0 * 1.4 + 1.0 * 0.6) / (1.4 + 0.6) = 3.4 / 2.0 = 1.7
    assert weighted_fc.slots[0].waveHeight == pytest.approx(1.7, abs=1e-2)


def test_api_model_scores_and_refresh_endpoints(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "api_test.db"
    monkeypatch.setenv("DB_PATH", str(db_path))
    init_db(db_path)

    obs_dt = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    obs_local_key = obs_dt.astimezone(MADRID_TZ).strftime("%Y-%m-%dT%H:00")
    obs_ms = int(obs_dt.timestamp() * 1000)

    # Sembrar una corrida previa de hace 6h para que POST /api/refresh la verifique
    save_raw_observation(
        source="copernicus_ibi_wav",
        spot_id="luarca",
        fetched_at=obs_ms - 6 * 3600 * 1000,
        valid_time=obs_dt.isoformat(),
        payload={"hourly": {obs_local_key: {"waveHeight": 2.2, "wavePeriod": 11.0}}},
        db_path=db_path,
    )

    class _FakePuertosConnector(BaseConnector):
        name = "puertos_estado"
        display_name = "Puertos del Estado"
        priority = 10
        max_horizon_hours = 72

        async def fetch_for_spot(self, spot: Spot) -> ConnectorPayload:
            return {
                "source": self.display_name,
                "fetchedAt": obs_ms,
                "validTime": obs_dt.isoformat(),
                "horizonHours": 72,
                "slots": {
                    0: {
                        "index": 0,
                        "dayIndex": 0,
                        "dateKey": obs_dt.astimezone(MADRID_TZ).strftime("%Y-%m-%d"),
                        "hour": 0,
                        "hoursFromStart": 0.0,
                        "waveHeight": 2.0,
                        "wavePeriod": 10.0,
                        "waveDirection": 315.0,
                        "windSpeed": 12.0,
                        "windGust": 16.0,
                        "windDirection": 280.0,
                        "pressure": 1016.0,
                    }
                },
                "rawObservations": [
                    {
                        "source": "puertos_boya",
                        "validTime": obs_dt.isoformat(),
                        "payload": {
                            "spotId": spot.id,
                            "isStale": False,
                            "readings": [
                                {
                                    "timestamp": obs_dt.isoformat(),
                                    "waveHeight": 1.9,
                                    "wavePeriod": 10.5,
                                }
                            ],
                        },
                    }
                ],
            }

    fake_engine = ForecastEngine(connectors=[_FakePuertosConnector()])
    monkeypatch.setattr(server_main, "engine", fake_engine)

    with TestClient(server_main.app) as client:
        # 1) Estado inicial collecting (0 muestras)
        r_empty = client.get("/api/model-scores?days=14")
        assert r_empty.status_code == 200
        body_empty = r_empty.json()
        assert body_empty["status"] == "collecting"
        assert body_empty["windowDays"] == 14
        assert body_empty["totalSamples"] == 0
        assert isinstance(body_empty["updatedAt"], int)
        assert isinstance(body_empty["models"], list) and len(body_empty["models"]) >= 10
        assert any(
            m["source"] == "copernicus_ibi_wav" and m["label"] == "Copernicus IBI"
            for m in body_empty["models"]
        )

        # Validación de rango days [7, 90]
        assert client.get("/api/model-scores?days=3").status_code == 422
        assert client.get("/api/model-scores?days=120").status_code == 422

        # 2) POST /api/refresh ejecuta verificación y puebla model_verification
        r_refresh = client.post("/api/refresh")
        assert r_refresh.status_code == 200
        refresh_body = r_refresh.json()
        assert refresh_body["status"] == "ok"
        assert refresh_body["verification"]["inserted"] >= 2

        # 3) GET /api/model-scores refleja las muestras recién verificadas
        r_after = client.get("/api/model-scores?days=14")
        assert r_after.status_code == 200
        body_after = r_after.json()
        assert body_after["totalSamples"] >= 2
        cop_model = next(m for m in body_after["models"] if m["source"] == "copernicus_ibi_wav")
        assert cop_model["metrics"]["wave_height"]["samples"] >= 1
        assert cop_model["metrics"]["wave_height"]["mae"] == pytest.approx(0.3, abs=1e-3)
        assert cop_model["metrics"]["wave_height"]["weightMultiplier"] == 1.0
