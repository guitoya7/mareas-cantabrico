"""Tests unitarios para previsión de tiempo en la costa (temperatura, precipitación, nubosidad y weatherCode)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import httpx
import numpy as np
import pytest
import xarray as xr

from server.connectors import dwd_icon_eu as dwd_mod
from server.connectors.base import BaseConnector, ConnectorPayload
from server.connectors.dwd_icon_eu import DwdIconEuConnector
from server.connectors.ecmwf_opendata import (
    deaccumulate_ecmwf_precip,
    extract_grib_series_from_datasets,
)
from server.connectors.meteogalicia import (
    MeteoGaliciaConnector,
    build_three_hour_slots as build_mg_slots,
    parse_wrf_ncss_csv,
)
from server.connectors.noaa_gfs import (
    DEFAULT_GFS_FILTER_URL,
    build_gfs_atmos_url,
    extract_nomads_points_from_datasets,
)
from server.engine import (
    ForecastEngine,
    derive_daily_weather_code,
    derive_weather_code,
    kelvin_to_celsius,
)
from server.models import ForecastDaySummary, ForecastSlot, Spot
from server.spots import SPOTS, get_spot_by_id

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
    air_temp: Optional[float] = None,
    precipitation_mm: Optional[float] = None,
    cloud_cover: Optional[float | int] = None,
    is_night: Optional[bool] = None,
    base_date: Optional[datetime] = None,
) -> dict[str, Any]:
    ref = base_date or datetime(2027, 1, 1, 0, 0, tzinfo=MADRID_TZ)
    dt = ref + timedelta(hours=idx * 3)
    slot: dict[str, Any] = {
        "index": idx,
        "dayIndex": idx // 8,
        "dateKey": dt.strftime("%Y-%m-%d"),
        "hour": dt.hour,
        "hoursFromStart": float(idx * 3),
        "waveHeight": wave_height,
        "wavePeriod": wave_period,
        "waveDirection": wave_direction,
        "windSpeed": wind_speed,
        "windGust": wind_gust,
        "windDirection": wind_direction,
        "pressure": pressure,
    }
    if is_night is not None:
        slot["isNight"] = is_night
    if air_temp is not None:
        slot["airTemp"] = air_temp
    if precipitation_mm is not None:
        slot["precipitationMm"] = precipitation_mm
    if cloud_cover is not None:
        slot["cloudCover"] = cloud_cover
    return slot


class _FakeWeatherConnector(BaseConnector):
    def __init__(
        self,
        name: str,
        display_name: str,
        priority: int,
        horizon_hours: int,
        slots: dict[int, dict[str, Any]],
    ) -> None:
        self.name = name
        self.display_name = display_name
        self.priority = priority
        self.max_horizon_hours = horizon_hours
        self._slots = slots

    async def fetch_for_spot(self, spot: Spot) -> ConnectorPayload:
        return {
            "source": self.display_name,
            "fetchedAt": 1798800000000,
            "horizonHours": self.max_horizon_hours,
            "slots": self._slots,
        }


def test_kelvin_to_celsius_conversion_and_bounds() -> None:
    assert kelvin_to_celsius(273.15) == 0.0
    assert kelvin_to_celsius(288.65) == 15.5
    assert kelvin_to_celsius(286.78088) == 13.6
    # Valores <= 150 ya vienen en °C
    assert kelvin_to_celsius(14.34) == 14.3
    assert kelvin_to_celsius(-2.54) == -2.5
    # Inválidos / fuera de rango
    assert kelvin_to_celsius(None) is None
    assert kelvin_to_celsius(float("nan")) is None
    assert kelvin_to_celsius(500.0) is None
    assert kelvin_to_celsius(-100.0) is None


def test_derive_weather_code_rules() -> None:
    # Tormenta: precip >= 6 o (precip >= 2 y racha >= 65)
    assert derive_weather_code(6.0, 90, 20.0) == "storm"
    assert derive_weather_code(2.0, 80, 65.0) == "storm"
    assert derive_weather_code(2.0, 80, 64.9) == "rain"
    # Lluvia fuerte: precip >= 3
    assert derive_weather_code(3.0, 50, 30.0) == "heavy-rain"
    assert derive_weather_code(5.9, 100, 60.0) == "heavy-rain"
    # Lluvia: precip >= 0.3
    assert derive_weather_code(0.3, 10, 10.0) == "rain"
    assert derive_weather_code(2.9, 95, 50.0) == "rain"
    # Nubosidad si precip < 0.3
    assert derive_weather_code(0.2, 75, 15.0) == "cloudy"
    assert derive_weather_code(0.0, 100, 15.0) == "cloudy"
    assert derive_weather_code(0.0, 74, 15.0) == "partly-cloudy"
    assert derive_weather_code(0.0, 30, 15.0) == "partly-cloudy"
    assert derive_weather_code(0.0, 29, 15.0) == "clear"
    assert derive_weather_code(0.0, 0, 15.0) == "clear"
    # Datos parciales
    assert derive_weather_code(None, 80, 10.0) == "cloudy"
    assert derive_weather_code(None, 10, 10.0) == "clear"
    assert derive_weather_code(0.0, None, 10.0) == "clear"
    # Sin datos de tiempo -> None
    assert derive_weather_code(None, None, 80.0) is None


def test_derive_daily_weather_code_prioritizes_daytime_rain_and_storm() -> None:
    # Si hay tormenta en un tramo diurno, domina sobre tramos despejados
    day_with_storm = [
        {"isNight": True, "weatherCode": "clear"},
        {"isNight": False, "weatherCode": "clear"},
        {"isNight": False, "weatherCode": "storm"},
        {"isNight": False, "weatherCode": "partly-cloudy"},
    ]
    assert derive_daily_weather_code(day_with_storm) == "storm"

    # Lluvia diurna domina aunque la mayoría de horas diurnas estén despejadas
    day_with_rain = [
        {"isNight": False, "weatherCode": "clear"},
        {"isNight": False, "weatherCode": "clear"},
        {"isNight": False, "weatherCode": "rain"},
        {"isNight": False, "weatherCode": "partly-cloudy"},
    ]
    assert derive_daily_weather_code(day_with_rain) == "rain"

    # Sin lluvia diurna: gana la mayoría diurna (ignorando lluvia solo nocturna)
    dry_daytime_wet_night = [
        {"isNight": True, "weatherCode": "rain"},
        {"isNight": False, "weatherCode": "partly-cloudy"},
        {"isNight": False, "weatherCode": "partly-cloudy"},
        {"isNight": False, "weatherCode": "cloudy"},
    ]
    assert derive_daily_weather_code(dry_daytime_wet_night) == "partly-cloudy"

    # Sin códigos -> None
    assert derive_daily_weather_code([{"isNight": False, "weatherCode": None}]) is None


def test_engine_blends_weather_by_horizon_clamps_and_aggregates_daily() -> None:
    tapia = get_spot_by_id("tapia")
    assert tapia is not None

    # Corto plazo (0-48h): MG (w=1.0), DWD (w=0.6), ECMWF (w=0.2)
    # Slot 0 (00h noche), Slot 3 (09h día), Slot 4 (12h día), Slot 5 (15h día)
    mg_slots = {
        0: _make_slot(0, air_temp=283.15, precipitation_mm=-1.5, cloud_cover=120, is_night=True),  # 10.0°C, clamp 0mm, 100%
        3: _make_slot(3, air_temp=12.0, precipitation_mm=0.0, cloud_cover=20, is_night=False),
        4: _make_slot(4, air_temp=16.0, precipitation_mm=4.0, cloud_cover=90, wind_gust=40.0, is_night=False),
        5: _make_slot(5, air_temp=14.0, precipitation_mm=0.5, cloud_cover=60, is_night=False),
    }
    # DWD solo aporta temp y cloud en slot 3 (sin precip -> se ignora para precip)
    dwd_slots = {
        3: _make_slot(3, air_temp=15.0, cloud_cover=50, is_night=False),
        4: _make_slot(4, air_temp=14.0, precipitation_mm=2.0, cloud_cover=80, wind_gust=40.0, is_night=False),
    }
    # Puertos sin ningún campo de tiempo (no debe romper ni diluir)
    puertos_slots = {
        0: _make_slot(0, is_night=True),
        3: _make_slot(3, is_night=False),
        4: _make_slot(4, is_night=False),
        5: _make_slot(5, is_night=False),
    }

    engine = ForecastEngine(
        connectors=[
            _FakeWeatherConnector("meteogalicia", "MeteoGalicia", 10, 96, mg_slots),
            _FakeWeatherConnector("puertos_estado", "Puertos del Estado", 20, 72, puertos_slots),
            _FakeWeatherConnector("dwd_icon_eu", "DWD ICON-EU", 30, 120, dwd_slots),
        ]
    )
    forecast = engine._merge_payloads_by_horizon(
        tapia,
        [
            (c, {"source": c.display_name, "horizonHours": c.max_horizon_hours, "slots": c._slots})
            for c in engine.connectors
        ],
        1798800000000,
    )
    assert forecast is not None
    by_idx = {s.index: s for s in forecast.slots}

    # Slot 0: Kelvin->°C (10.0), precip clampeada a 0.0, cloud clampeado a 100
    assert by_idx[0].airTemp == 10.0
    assert by_idx[0].precipitationMm == 0.0
    assert by_idx[0].cloudCover == 100
    assert by_idx[0].weatherCode == "cloudy"

    # Slot 3: temp ponderada MG (12.0, w=1.0) + DWD (15.0, w=0.6) -> (12 + 9)/1.6 = 13.125 -> 13.1
    assert by_idx[3].airTemp == 13.1
    # precip solo MG (0.0) porque DWD no aporta precip
    assert by_idx[3].precipitationMm == 0.0
    # cloud ponderada MG (20, w=1.0) + DWD (50, w=0.6) -> 50/1.6 = 31.25 -> 31 -> partly-cloudy
    assert by_idx[3].cloudCover == 31
    assert by_idx[3].weatherCode == "partly-cloudy"

    # Slot 4: precip ponderada MG (4.0, w=1.0) + DWD (2.0, w=0.6) -> 5.2/1.6 = 3.25 -> heavy-rain
    assert by_idx[4].precipitationMm == 3.25
    assert by_idx[4].weatherCode == "heavy-rain"

    # Resumen diario día 0
    day0 = forecast.days[0]
    assert isinstance(day0, ForecastDaySummary)
    assert isinstance(by_idx[0], ForecastSlot)
    assert day0.tempMin == 10.0
    assert day0.tempMax == round((16.0 * 1.0 + 14.0 * 0.6) / 1.6, 1)  # 15.2
    assert day0.precipitationSumMm == round(0.0 + 0.0 + 3.25 + 0.5, 2)  # 3.75
    assert day0.weatherCode == "heavy-rain"


def test_engine_clean_degradation_when_no_connector_provides_weather() -> None:
    tapia = get_spot_by_id("tapia")
    assert tapia is not None

    slots_no_weather = {
        0: _make_slot(0, wave_height=2.1, wind_speed=22.0, wind_gust=34.0),
        4: _make_slot(4, wave_height=2.4, wind_speed=25.0, wind_gust=38.0),
    }
    engine = ForecastEngine(
        connectors=[_FakeWeatherConnector("meteogalicia", "MeteoGalicia", 10, 96, slots_no_weather)]
    )
    forecast = engine._merge_payloads_by_horizon(
        tapia,
        [(engine.connectors[0], {"source": "MeteoGalicia", "horizonHours": 96, "slots": slots_no_weather})],
        1798800000000,
    )
    assert forecast is not None
    assert len(forecast.slots) == 2
    for slot in forecast.slots:
        assert slot.waveHeight > 0.0
        assert slot.windSpeed > 0.0
        assert slot.airTemp is None
        assert slot.precipitationMm is None
        assert slot.cloudCover is None
        assert slot.weatherCode is None

    day0 = forecast.days[0]
    assert day0.tempMin is None
    assert day0.tempMax is None
    assert day0.precipitationSumMm is None
    assert day0.weatherCode is None


def test_meteogalicia_wrf_weather_parsing_3h_accum_and_fallback() -> None:
    csv_text = "\n".join(
        [
            'time,wind_gust[unit="m s-1"],mod[unit="m s-1"],dir[unit="degree"],mslp[unit="Pa"],temp[unit="K"],prec[unit="kg m-2"],cft[unit="1"]',
            "2027-01-01T00:00:00Z,10.0,7.0,270.0,101500.0,285.15,0.4,0.80",
            "2027-01-01T01:00:00Z,10.0,7.0,270.0,101500.0,285.65,0.6,0.75",
            "2027-01-01T02:00:00Z,10.0,7.0,270.0,101500.0,286.15,0.5,0.70",
            "2027-01-01T03:00:00Z,11.0,8.0,280.0,101600.0,286.65,-0.2,1.20",
        ]
    )
    parsed = parse_wrf_ncss_csv(csv_text)
    assert parsed["2027-01-01T01:00"]["airTemp"] == 12.0
    assert parsed["2027-01-01T01:00"]["cloudCover"] == 80.0
    assert parsed["2027-01-01T04:00"]["precipitationMm"] == 0.0
    assert parsed["2027-01-01T04:00"]["cloudCover"] == 100.0

    # Verificar suma 3h en build_three_hour_slots (00Z->01:00 CET, 01Z->02:00 CET, 02Z->03:00 CET)
    slots, _ = build_mg_slots(parsed, {})
    assert 0 in slots
    # Slot 0 (00:00 CET) incluye 01:00 y 02:00 -> 0.4 + 0.6 = 1.0 mm; slot 1 (03:00 CET) incluye 03:00 y 04:00 -> 0.5 + 0.0 = 0.5 mm
    assert slots[0]["precipitationMm"] == 1.0
    assert slots[1]["precipitationMm"] == 0.5

    # Fallback resiliente cuando THREDDS rechaza temp/prec/cft con HTTP 400
    core_csv = "\n".join(
        [
            'time,wind_gust[unit="m s-1"],mod[unit="m s-1"],dir[unit="degree"],mslp[unit="Pa"]',
            "2027-01-01T00:00:00Z,10.0,7.0,270.0,101500.0",
        ]
    )
    requested_vars: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "catalog.xml" in str(request.url):
            return httpx.Response(404)
        var_q = request.url.params.get("var", "")
        requested_vars.append(var_q)
        if "temp" in var_q:
            return httpx.Response(400, text="Variable temp not found")
        return httpx.Response(200, text=core_csv)

    async def _run() -> dict[str, dict[str, float]]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            conn = MeteoGaliciaConnector(client=client)
            tapia = get_spot_by_id("tapia")
            assert tapia is not None
            data, _ds = await conn._fetch_wrf_thredds(client, tapia)
            return data

    res = asyncio.run(_run())
    assert res
    assert any("temp" in v for v in requested_vars)
    assert any(v == "wind_gust,mod,dir,mslp" for v in requested_vars)
    first_entry = next(iter(res.values()))
    assert first_entry["windSpeed"] == 25.2
    assert "airTemp" not in first_entry


def test_ecmwf_weather_extraction_and_deaccumulation() -> None:
    lats = np.array([44.0, 43.75, 43.5], dtype=np.float64)
    lons = np.array([-7.25, -7.0, -6.75], dtype=np.float64)
    dts = [
        datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc),
        datetime(2027, 1, 1, 3, 0, tzinfo=timezone.utc),
        datetime(2027, 1, 1, 6, 0, tzinfo=timezone.utc),
    ]
    steps = [np.timedelta64(int((dt - dts[0]).total_seconds()), "s") for dt in dts]
    vt = np.array([np.datetime64(dt.replace(tzinfo=None), "s") for dt in dts])
    shape = (len(dts), lats.size, lons.size)

    tp_data = np.zeros(shape, dtype=np.float64)
    tp_data[0] = 0.0
    tp_data[1] = 0.0015  # 1.5 mm acumulados a +3h
    tp_data[2] = 0.0040  # 4.0 mm acumulados a +6h -> 2.5 mm en el tramo 3-6h

    ds_atmos = xr.Dataset(
        data_vars={
            "u10": (("step", "latitude", "longitude"), np.full(shape, 5.0), {"GRIB_shortName": "10u"}),
            "v10": (("step", "latitude", "longitude"), np.full(shape, -5.0), {"GRIB_shortName": "10v"}),
            "msl": (("step", "latitude", "longitude"), np.full(shape, 101500.0), {"GRIB_shortName": "msl"}),
            "t2m": (("step", "latitude", "longitude"), np.full(shape, 287.65), {"GRIB_shortName": "2t", "GRIB_units": "K"}),
            "tp": (("step", "latitude", "longitude"), tp_data, {"GRIB_shortName": "tp", "GRIB_units": "m"}),
            "tcc": (("step", "latitude", "longitude"), np.full(shape, 0.65), {"GRIB_shortName": "tcc", "GRIB_units": "(0 - 1)"}),
        },
        coords={"step": steps, "valid_time": ("step", vt), "latitude": lats, "longitude": lons},
    )

    tapia = get_spot_by_id("tapia")
    assert tapia is not None
    per_spot, _ = extract_grib_series_from_datasets([ds_atmos], [tapia], stream="oper")
    deacc = deaccumulate_ecmwf_precip(per_spot["tapia"], run_dt=dts[0])

    assert deacc["2027-01-01T00:00Z"]["airTemp"] == 14.5
    assert deacc["2027-01-01T00:00Z"]["cloudCover"] == 65.0
    assert deacc["2027-01-01T00:00Z"]["precipitationMm"] == 0.0
    assert deacc["2027-01-01T03:00Z"]["precipitationMm"] == 1.5
    assert deacc["2027-01-01T06:00Z"]["precipitationMm"] == 2.5


def test_noaa_gfs_weather_url_and_extraction() -> None:
    run_dt = datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc)
    url = build_gfs_atmos_url(DEFAULT_GFS_FILTER_URL, run_dt, 3)
    q = parse_qs(urlparse(url).query, keep_blank_values=True)
    assert q["var_TMP"] == ["on"]
    assert q["var_APCP"] == ["on"]
    assert q["var_TCDC"] == ["on"]
    assert q["lev_2_m_above_ground"] == ["on"]
    assert q["lev_entire_atmosphere"] == ["on"]

    lats = np.array([44.0, 43.75, 43.5], dtype=np.float64)
    lons = np.array([-7.25, -7.0, -6.75], dtype=np.float64)
    shape = (lats.size, lons.size)

    datasets = [
        xr.Dataset(
            data_vars={
                "u10": (("latitude", "longitude"), np.full(shape, 4.0), {"GRIB_shortName": "10u", "GRIB_typeOfLevel": "heightAboveGround"}),
                "v10": (("latitude", "longitude"), np.full(shape, -3.0), {"GRIB_shortName": "10v", "GRIB_typeOfLevel": "heightAboveGround"}),
                # Superficie skin temp debe ignorarse frente a 2m air temp
                "t": (("latitude", "longitude"), np.full(shape, 270.0), {"GRIB_shortName": "t", "GRIB_typeOfLevel": "surface"}),
                "t2m": (("latitude", "longitude"), np.full(shape, 286.15), {"GRIB_shortName": "2t", "GRIB_typeOfLevel": "heightAboveGround"}),
                "tp": (("latitude", "longitude"), np.full(shape, 1.75), {"GRIB_shortName": "tp", "GRIB_typeOfLevel": "surface", "GRIB_units": "kg m**-2"}),
                "tcc": (("latitude", "longitude"), np.full(shape, 82.0), {"GRIB_shortName": "tcc", "GRIB_typeOfLevel": "atmosphere", "GRIB_units": "%"}),
            },
            coords={"latitude": lats, "longitude": lons},
        )
    ]
    tapia = get_spot_by_id("tapia")
    assert tapia is not None
    vals, _ = extract_nomads_points_from_datasets(datasets, [tapia], kind="atmos")
    assert vals["tapia"]["airTemp"] == 13.0
    assert vals["tapia"]["precipitationMm"] == 1.75
    assert vals["tapia"]["cloudCover"] == 82.0


def test_dwd_icon_eu_optional_weather_extraction_and_deaccum(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(dwd_mod, "is_eccodes_available", lambda: (True, None))
    lats = np.array([s.lat for s in SPOTS], dtype=np.float64)
    lons = np.array([s.lon for s in SPOTS], dtype=np.float64)
    monkeypatch.setattr(dwd_mod, "decode_grib_1d_values", lambda raw, temp_dir=None: lats if raw == b"CLAT" else lons)

    def fake_extract(raw: bytes, spots: list[Spot], *, spot_cell_indices=None, temp_dir=None):
        param, step_str = raw.decode("utf-8").split(":", 1)
        step_h = int(step_str[2:5])
        val_map = {
            "U_10M": 0.0,
            "V_10M": -5.0,
            "VMAX_10M": 8.0,
            "PMSL": 101800.0,
            "T_2M": 284.15,  # 11.0 °C
            "TOT_PREC": float(step_h) * 0.5,  # 0.0 a +0h, 1.5 a +3h, 3.0 a +6h -> 1.5 mm por tramo 3h
            "CLCT": 45.0,
        }
        return ({s.id: val_map[param] for s in spots}, {})

    monkeypatch.setattr(dwd_mod, "extract_points_from_grib_bytes", fake_extract)

    steps = list(range(0, 121, 3))
    steps_html = "<html><body>" + "".join(
        f'<a href="PT{s:03d}H00M.grib2">PT{s:03d}H00M.grib2</a>' for s in steps
    ) + "</body></html>"
    runs_html = '<html><body><a href="2027-01-01T00%3A00/">2027-01-01T00:00/</a></body></html>'

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/U_10M/r/") or path.endswith("/CLAT/r/"):
            return httpx.Response(200, text=runs_html)
        if path.endswith("/s/"):
            return httpx.Response(200, text=steps_html)
        if "/CLAT/" in path and path.endswith(".grib2"):
            return httpx.Response(200, content=b"CLAT")
        if "/CLON/" in path and path.endswith(".grib2"):
            return httpx.Response(200, content=b"CLON")
        if path.endswith(".grib2"):
            parts = path.split("/")
            return httpx.Response(200, content=f"{parts[-5]}:{parts[-1]}".encode("utf-8"))
        return httpx.Response(404)

    async def _run() -> Optional[ConnectorPayload]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            conn = DwdIconEuConnector(
                client=client,
                temp_dir=tmp_path,
                reference_now_madrid=datetime(2027, 1, 1, 10, 0, tzinfo=MADRID_TZ),
            )
            tapia = get_spot_by_id("tapia")
            assert tapia is not None
            return await conn.fetch_for_spot(tapia)

    payload = asyncio.run(_run())
    assert payload is not None
    assert payload["slots"][0]["airTemp"] == 11.0
    assert payload["slots"][0]["cloudCover"] == 45
    # Slot 1 (+3h) y Slot 2 (+6h): desacumulación 3h = 1.5 mm
    assert payload["slots"][1]["precipitationMm"] == 1.5
    assert payload["slots"][2]["precipitationMm"] == 1.5
