"""Modelos Pydantic alineados con el contrato de src/types/forecast.ts."""

from typing import Any, Literal, Optional

from pydantic import BaseModel

SpotId = Literal[
    "luarca",
    "navia-frejulfe",
    "tapia",
    "ria-eo-castropol",
    "ribadeo-catedrais",
    "foz",
    "burela",
    "viveiro-covas",
]

SpotRegion = Literal["Asturias", "Galicia", "Asturias / Galicia"]
PressureTrend = Literal["up", "down", "steady"]
ReliabilityLevel = Literal["high", "medium", "low"]
ForecastDataSource = Literal["live", "cache", "offline-cache", "fallback"]
WeatherCode = Literal["clear", "partly-cloudy", "cloudy", "rain", "heavy-rain", "storm"]


class Spot(BaseModel):
    id: SpotId
    name: str
    region: SpotRegion
    lat: float
    lon: float
    coords: str
    orientation: str
    exposedAngles: tuple[int, int]
    shelterFactor: float
    swellExposure: float
    windExposure: float
    tideOffsetMin: int
    tideScale: float
    seed: int
    aemet_ine: Optional[str] = None
    aemet_cap_area: Optional[str] = None
    aemet_coastal_zone: Optional[str] = None
    ihm_port_id: Optional[str] = None
    ihm_port_name: Optional[str] = None
    ihm_offset_min: int = 0


class ForecastSlot(BaseModel):
    index: int
    dayIndex: int
    dateKey: str
    hour: int
    hoursFromStart: float
    isNight: bool
    waveHeight: float
    waveDirection: float
    wavePeriod: float
    wavePower: float
    windSpeed: float
    windGust: float
    windDirection: float
    pressure: float
    pressureTrend: PressureTrend
    tideHeight: float
    astronomicalTideHeight: float | None = None
    swellHeight: float | None = None
    swellPeriod: float | None = None
    swellDirection: int | None = None
    secondarySwellHeight: float | None = None
    secondarySwellPeriod: float | None = None
    secondarySwellDirection: int | None = None
    windWaveHeight: float | None = None
    windWavePeriod: float | None = None
    waterTemp: float | None = None
    currentSpeed: float | None = None
    currentDirection: int | None = None
    airTemp: float | None = None
    precipitationMm: float | None = None
    cloudCover: int | None = None
    weatherCode: WeatherCode | None = None


class TideExtreme(BaseModel):
    type: Literal["high", "low"]
    hoursFromStart: float
    timeLabel: str
    height: float
    dayIndex: int
    astronomicalHeight: float | None = None
    barometricAdjusted: bool | None = None


class TideSample(BaseModel):
    hoursFromStart: float
    height: float
    astronomicalHeight: float | None = None
    barometricAdjusted: bool | None = None


class ForecastDaySummary(BaseModel):
    dayIndex: int
    dateKey: str
    shortLabel: str
    weekday: str
    dayNum: int
    fullLabel: str
    maxWave: float
    minWave: float
    maxWind: float
    maxGust: float
    avgPeriod: float
    maxPower: float
    tideCoeff: int
    reliability: ReliabilityLevel
    confidenceScore: int | None = None
    modelSpread: dict[str, Any] | None = None
    tempMin: float | None = None
    tempMax: float | None = None
    precipitationSumMm: float | None = None
    weatherCode: WeatherCode | None = None
    slots: list[ForecastSlot]


class RealtimeBuoy(BaseModel):
    stationName: str
    updatedAt: Optional[str] = None
    waveHeight: Optional[float] = None
    wavePeriod: Optional[float] = None
    waveDirection: Optional[float] = None
    waterTemp: Optional[float] = None
    isStale: bool = False


class SpotForecast(BaseModel):
    spot: Spot
    generatedAt: str
    fetchedAt: int
    source: ForecastDataSource
    days: list[ForecastDaySummary]
    slots: list[ForecastSlot]
    tideSamples: list[TideSample]
    tideExtremes: list[TideExtreme]
    tideSource: Literal["ihm", "astronomical"] | None = None
    barometricAdjusted: bool | None = None
    sourcesUsed: Optional[list[str]] = None
    serverGeneratedAt: Optional[int] = None
    realtimeBuoy: Optional[RealtimeBuoy] = None
    nowcastApplied: bool | None = None
    coastalAlerts: Optional[list[dict[str, Any]]] = None
