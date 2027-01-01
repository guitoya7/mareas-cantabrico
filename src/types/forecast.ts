export type SpotId =
  | 'luarca'
  | 'navia-frejulfe'
  | 'tapia'
  | 'ria-eo-castropol'
  | 'ribadeo-catedrais'
  | 'foz'
  | 'burela'
  | 'viveiro-covas';

export interface Spot {
  id: SpotId;
  name: string;
  region: 'Asturias' | 'Galicia' | 'Asturias / Galicia';
  lat: number;
  lon: number;
  coords: string;
  orientation: string;
  /** Compass angle range [minDeg, maxDeg] exposed to open-ocean swell (supports wrapping across 0°/360°) */
  exposedAngles: [number, number];
  /** Wave height multiplier when incoming swell falls outside exposedAngles (0.35 - 0.85) */
  shelterFactor: number;
  /** Wave exposure multiplier relative to open Cantabrian swell (0.35 - 1.15) */
  swellExposure: number;
  /** Wind exposure multiplier (0.65 - 1.15) */
  windExposure: number;
  /** Tide phase offset in minutes relative to Ribadeo reference */
  tideOffsetMin: number;
  /** Tide amplitude multiplier */
  tideScale: number;
  /** Deterministic seed offset per spot */
  seed: number;
  /** Public path to the dynamic background image for this port */
  backgroundImage: string;
  /** Optional CSS object-position (defaults to 'center center') to fine-tune focal framing */
  imagePosition?: string;
}

export type PressureTrend = 'up' | 'down' | 'steady';
export type ReliabilityLevel = 'high' | 'medium' | 'low';
export type TrafficLight = 'green' | 'amber' | 'red';
export type ProfileMode = 'pescador' | 'surfista';
export type WeatherCode =
  | 'clear'
  | 'partly-cloudy'
  | 'cloudy'
  | 'rain'
  | 'heavy-rain'
  | 'storm';

export interface ForecastSlot {
  /** Index from 0 to 127 */
  index: number;
  /** Day index from 0 to 15 */
  dayIndex: number;
  /** ISO date key YYYY-MM-DD */
  dateKey: string;
  /** Hour of day: 0, 3, 6, 9, 12, 15, 18, 21 */
  hour: number;
  /** Total hours from start of Day 0 00:00 */
  hoursFromStart: number;
  /** True during astronomical night */
  isNight: boolean;
  /** Significant wave height in meters */
  waveHeight: number;
  /** Wave origin direction in degrees (0=N, 90=E, 180=S, 270=W) */
  waveDirection: number;
  /** Primary swell period in seconds */
  wavePeriod: number;
  /** Deep-water wave energy flux in kW/m */
  wavePower: number;
  /** Mean wind speed in km/h */
  windSpeed: number;
  /** Wind gusts in km/h */
  windGust: number;
  /** Wind origin direction in degrees */
  windDirection: number;
  /** Sea-level atmospheric pressure in hPa */
  pressure: number;
  /** 3h barometric tendency */
  pressureTrend: PressureTrend;
  /** Interpolated tide height in meters at this exact slot hour */
  tideHeight: number;
  /** Astronomical tide height in meters before barometric adjustment */
  astronomicalTideHeight?: number | null;
  /** Primary swell significant height in meters */
  swellHeight?: number | null;
  /** Primary swell period in seconds */
  swellPeriod?: number | null;
  /** Primary swell origin direction in degrees */
  swellDirection?: number | null;
  /** Secondary swell significant height in meters */
  secondarySwellHeight?: number | null;
  /** Secondary swell period in seconds */
  secondarySwellPeriod?: number | null;
  /** Secondary swell origin direction in degrees */
  secondarySwellDirection?: number | null;
  /** Wind-sea (chop) height in meters */
  windWaveHeight?: number | null;
  /** Wind-sea (chop) period in seconds */
  windWavePeriod?: number | null;
  /** Sea surface water temperature in °C */
  waterTemp?: number | null;
  /** Ocean surface current speed in m/s */
  currentSpeed?: number | null;
  /** Ocean surface current direction in degrees */
  currentDirection?: number | null;
  /** Coastal air temperature at 2m in °C */
  airTemp?: number | null;
  /** 3-hour accumulated precipitation in mm */
  precipitationMm?: number | null;
  /** Total cloud cover percentage (0 - 100) */
  cloudCover?: number | null;
  /** Normalized coastal sky condition code */
  weatherCode?: WeatherCode | null;
}

export interface TideExtreme {
  type: 'high' | 'low';
  /** Hours from Day 0 00:00 */
  hoursFromStart: number;
  /** Formatted HH:MM */
  timeLabel: string;
  /** Height in meters */
  height: number;
  dayIndex: number;
  /** Astronomical height in meters before barometric adjustment */
  astronomicalHeight?: number | null;
  /** Whether inverse-barometer correction was applied */
  barometricAdjusted?: boolean | null;
}

export interface TideSample {
  /** Hours from Day 0 00:00 */
  hoursFromStart: number;
  /** Tide height in meters */
  height: number;
  /** Astronomical height in meters before barometric adjustment */
  astronomicalHeight?: number | null;
  /** Whether inverse-barometer correction was applied */
  barometricAdjusted?: boolean | null;
}

export interface ModelSpread {
  windSpreadKmh?: number | null;
  waveSpreadM?: number | null;
  modelsCount?: number | null;
}

export interface ForecastDaySummary {
  dayIndex: number;
  dateKey: string;
  /** Short Spanish label e.g. "Mié 30" */
  shortLabel: string;
  /** Weekday e.g. "Mié" */
  weekday: string;
  /** Day of month e.g. "30" */
  dayNum: number;
  /** Full header label e.g. "Miércoles 30 Dic" */
  fullLabel: string;
  maxWave: number;
  minWave: number;
  maxWind: number;
  maxGust: number;
  avgPeriod: number;
  maxPower: number;
  /** Tide coefficient (30 - 110) */
  tideCoeff: number;
  reliability: ReliabilityLevel;
  /** Ensemble confidence score (0 - 100) from self-hosted backend */
  confidenceScore?: number | null;
  /** Inter-model spread metrics from self-hosted backend */
  modelSpread?: ModelSpread | null;
  /** Minimum daily coastal air temperature in °C */
  tempMin?: number | null;
  /** Maximum daily coastal air temperature in °C */
  tempMax?: number | null;
  /** Daily accumulated precipitation in mm */
  precipitationSumMm?: number | null;
  /** Representative daytime coastal sky condition */
  weatherCode?: WeatherCode | null;
  slots: ForecastSlot[];
}

export interface RealtimeBuoy {
  stationName: string;
  updatedAt?: string | null;
  waveHeight?: number | null;
  wavePeriod?: number | null;
  waveDirection?: number | null;
  waterTemp?: number | null;
  isStale?: boolean;
}

export type CoastalAlertLevel = 'yellow' | 'orange' | 'red';

export interface CoastalAlert {
  level: CoastalAlertLevel;
  phenomenon: string;
  headline: string;
  onset?: string | null;
  expires?: string | null;
  source?: string | null;
}

export type ForecastDataSource = 'live' | 'cache' | 'offline-cache' | 'fallback';
export type ForecastProvider = 'self-hosted' | 'open-meteo' | 'mock';
export type TideSource = 'ihm' | 'astronomical';

export interface SpotForecast {
  spot: Spot;
  generatedAt: string;
  /** Unix epoch ms when data was fetched */
  fetchedAt: number;
  /** Origin of the currently displayed dataset */
  source: ForecastDataSource;
  /** Data provider that produced this forecast */
  provider?: ForecastProvider;
  /** Origin of tide curve and extremes */
  tideSource?: TideSource | null;
  /** Whether inverse-barometer correction was applied to tide heights */
  barometricAdjusted?: boolean | null;
  /** Active upstream connectors reported by the self-hosted backend */
  sourcesUsed?: string[];
  /** Unix epoch ms when the self-hosted server generated the forecast */
  serverGeneratedAt?: number | null;
  /** Live Puertos del Estado buoy observation */
  realtimeBuoy?: RealtimeBuoy | null;
  /** Whether live buoy nowcast calibration was applied to near-term slots */
  nowcastApplied?: boolean | null;
  /** Active AEMET coastal weather alerts for this spot */
  coastalAlerts?: CoastalAlert[] | null;
  days: ForecastDaySummary[];
  slots: ForecastSlot[];
  tideSamples: TideSample[];
  tideExtremes: TideExtreme[];
}

export interface FishermanThresholds {
  /** Max wave height (m) for Green */
  maxWaveGood: number;
  /** Max wave height (m) for Amber (above is Red) */
  maxWaveCaution: number;
  /** Max swell period (s) for Green (long groundswell surges rocks) */
  maxPeriodGood: number;
  /** Max wind speed (km/h) for Green */
  maxWindGood: number;
  /** Max wind speed (km/h) for Amber (above is Red) */
  maxWindCaution: number;
}

export interface SurferThresholds {
  /** Min wave height (m) for Green */
  minWaveGood: number;
  /** Max wave height (m) for Green */
  maxWaveGood: number;
  /** Min swell period (s) for Green */
  minPeriodGood: number;
  /** Max wind speed (km/h) for Green */
  maxWindGood: number;
  /** Max wind speed (km/h) before Red */
  maxWindCaution: number;
}

export interface UserProfileConfig {
  activeProfile: ProfileMode;
  pescador: FishermanThresholds;
  surfista: SurferThresholds;
}
