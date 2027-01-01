import { getMockForecast, SPOTS } from '../data/mockForecast';
import type {
  CoastalAlert,
  CoastalAlertLevel,
  ForecastDaySummary,
  ForecastSlot,
  PressureTrend,
  RealtimeBuoy,
  ReliabilityLevel,
  Spot,
  SpotForecast,
  SpotId,
  TideExtreme,
  TideSample,
  WeatherCode,
} from '../types/forecast';
import { defaultTideService, type TideService } from './tideService';

const MARINE_API_URL = 'https://marine-api.open-meteo.com/v1/marine';
const FORECAST_API_URL = 'https://api.open-meteo.com/v1/forecast';

const CACHE_KEY_PREFIX = 'cantabrico_mar_forecast_cache_v1_';
export const CACHE_TTL_MS = 3 * 60 * 60 * 1000; // 3 hours
const FETCH_TIMEOUT_MS = 12_000;
const SELF_HOSTED_TIMEOUT_MS = 3_000;

const TOTAL_DAYS = 16;
const SLOTS_PER_DAY = 8;
const HOURS_PER_SLOT = 3;

function getSelfHostedApiBaseUrl(): string | null {
  const raw = import.meta.env.VITE_FORECAST_API_URL;
  if (typeof raw !== 'string') return null;
  const trimmed = raw.trim().replace(/\/+$/, '');
  return trimmed.length > 0 ? trimmed : null;
}

const WEEKDAYS_SHORT = ['Dom', 'Lun', 'Mar', 'Mié', 'Jue', 'Vie', 'Sáb'];
const WEEKDAYS_FULL = ['Domingo', 'Lunes', 'Martes', 'Miércoles', 'Jueves', 'Viernes', 'Sábado'];
const MONTHS_SHORT = ['Ene', 'Feb', 'Mar', 'Abr', 'May', 'Jun', 'Jul', 'Ago', 'Sep', 'Oct', 'Nov', 'Dic'];

interface OpenMeteoMarineResponse {
  hourly?: {
    time?: string[];
    wave_height?: Array<number | null>;
    wave_period?: Array<number | null>;
    wave_direction?: Array<number | null>;
  };
}

interface OpenMeteoForecastResponse {
  hourly?: {
    time?: string[];
    wind_speed_10m_ecmwf_ifs025?: Array<number | null>;
    wind_speed_10m_gfs_seamless?: Array<number | null>;
    wind_gusts_10m_ecmwf_ifs025?: Array<number | null>;
    wind_gusts_10m_gfs_seamless?: Array<number | null>;
    wind_direction_10m_ecmwf_ifs025?: Array<number | null>;
    wind_direction_10m_gfs_seamless?: Array<number | null>;
    pressure_msl_ecmwf_ifs025?: Array<number | null>;
    pressure_msl_gfs_seamless?: Array<number | null>;
    temperature_2m_ecmwf_ifs025?: Array<number | null>;
    temperature_2m_gfs_seamless?: Array<number | null>;
    precipitation_ecmwf_ifs025?: Array<number | null>;
    precipitation_gfs_seamless?: Array<number | null>;
    cloud_cover_ecmwf_ifs025?: Array<number | null>;
    cloud_cover_gfs_seamless?: Array<number | null>;
    weather_code_ecmwf_ifs025?: Array<number | null>;
    weather_code_gfs_seamless?: Array<number | null>;
    // Fallback unsuffixed keys if API ever returns single model
    wind_speed_10m?: Array<number | null>;
    wind_gusts_10m?: Array<number | null>;
    wind_direction_10m?: Array<number | null>;
    pressure_msl?: Array<number | null>;
    temperature_2m?: Array<number | null>;
    precipitation?: Array<number | null>;
    cloud_cover?: Array<number | null>;
    weather_code?: Array<number | null>;
  };
}

interface CachedForecastEntry {
  fetchedAt: number;
  forecast: SpotForecast;
}

/**
 * Pure TypeScript oceanographic wave power formula (kW/m):
 * P = round(0.49 * H^2 * T)
 */
export function calculateWavePower(waveHeightM: number, wavePeriodS: number): number {
  if (!Number.isFinite(waveHeightM) || !Number.isFinite(wavePeriodS)) return 0;
  return Math.max(0, Math.round(0.49 * waveHeightM * waveHeightM * wavePeriodS));
}

/**
 * Circular mean for angles in degrees using atan2(sum(sin), sum(cos)).
 * Never uses arithmetic averaging so 350° and 10° correctly average to 0°.
 */
export function circularMeanDegrees(angles: Array<number | null | undefined>): number {
  let sumSin = 0;
  let sumCos = 0;
  let count = 0;

  for (const angle of angles) {
    if (typeof angle === 'number' && Number.isFinite(angle)) {
      const rad = (angle * Math.PI) / 180;
      sumSin += Math.sin(rad);
      sumCos += Math.cos(rad);
      count++;
    }
  }

  if (count === 0) return 0;
  const meanDeg = (Math.atan2(sumSin, sumCos) * 180) / Math.PI;
  return Math.round(((meanDeg % 360) + 360) % 360);
}

/**
 * Arithmetic mean of two optional model values with graceful fallback
 * when one model ends before day 16.
 */
function consensusAverage(a: number | null | undefined, b: number | null | undefined): number | null {
  const validA = typeof a === 'number' && Number.isFinite(a);
  const validB = typeof b === 'number' && Number.isFinite(b);
  if (validA && validB) return (a + b) / 2;
  if (validA) return a;
  if (validB) return b;
  return null;
}

/**
 * Model reliability based on ECMWF vs GFS wind speed divergence (km/h):
 * <= 6 km/h -> high
 * <= 14 km/h -> medium
 * > 14 km/h -> low
 */
export function classifyModelReliability(diffKmh: number | null): ReliabilityLevel {
  if (diffKmh === null || !Number.isFinite(diffKmh)) return 'low';
  if (diffKmh <= 6) return 'high';
  if (diffKmh <= 14) return 'medium';
  return 'low';
}

/**
 * Barometric pressure tendency compared to the previous 3-hour slot:
 * > +1 hPa -> up
 * < -1 hPa -> down
 * otherwise -> steady
 */
export function classifyPressureTrend(currentHpa: number, previousHpa: number): PressureTrend {
  const delta = currentHpa - previousHpa;
  if (delta > 1) return 'up';
  if (delta < -1) return 'down';
  return 'steady';
}

function round1(val: number): number {
  return Math.round(val * 10) / 10;
}

function round2(val: number): number {
  return Math.round(val * 100) / 100;
}

function clamp(val: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, val));
}

function isValidNum(v: number | null | undefined): v is number {
  return typeof v === 'number' && Number.isFinite(v);
}

const VALID_WEATHER_CODES = new Set<WeatherCode>([
  'clear',
  'partly-cloudy',
  'cloudy',
  'rain',
  'heavy-rain',
  'storm',
]);

function isValidWeatherCode(value: unknown): value is WeatherCode {
  return typeof value === 'string' && VALID_WEATHER_CODES.has(value as WeatherCode);
}

const WEATHER_SEVERITY: Record<WeatherCode, number> = {
  clear: 0,
  'partly-cloudy': 1,
  cloudy: 2,
  rain: 3,
  'heavy-rain': 4,
  storm: 5,
};

function mapWmoWeatherCode(wmo: number | null | undefined): WeatherCode | null {
  if (!isValidNum(wmo)) return null;
  const code = Math.round(wmo);
  if (code >= 95) return 'storm';
  if (code === 65 || code === 67 || code === 75 || code === 82 || code === 86) {
    return 'heavy-rain';
  }
  if (
    (code >= 51 && code <= 67) ||
    (code >= 71 && code <= 77) ||
    (code >= 80 && code <= 86)
  ) {
    return 'rain';
  }
  if (code === 3 || code === 45 || code === 48) return 'cloudy';
  if (code === 1 || code === 2) return 'partly-cloudy';
  if (code === 0) return 'clear';
  return null;
}

function deriveSlotWeatherCode(
  wmoPrimary: number | null | undefined,
  wmoSecondary: number | null | undefined,
  precipitationMm: number | null,
  cloudCover: number | null
): WeatherCode | null {
  const mappedPrimary = mapWmoWeatherCode(wmoPrimary);
  const mappedSecondary = mapWmoWeatherCode(wmoSecondary);

  let code: WeatherCode | null = null;
  if (mappedPrimary && mappedSecondary) {
    code =
      WEATHER_SEVERITY[mappedPrimary] >= WEATHER_SEVERITY[mappedSecondary]
        ? mappedPrimary
        : mappedSecondary;
  } else {
    code = mappedPrimary ?? mappedSecondary;
  }

  if (code === null) {
    if (precipitationMm === null && cloudCover === null) return null;
    if (precipitationMm !== null && precipitationMm >= 3.0) return 'heavy-rain';
    if (precipitationMm !== null && precipitationMm >= 0.3) return 'rain';
    if (cloudCover !== null) {
      if (cloudCover >= 75) return 'cloudy';
      if (cloudCover >= 30) return 'partly-cloudy';
      return 'clear';
    }
    return 'clear';
  }

  // Upgrade sky icon if 3h precipitation accumulation exceeds thresholds
  if (precipitationMm !== null) {
    if (precipitationMm >= 3.0 && WEATHER_SEVERITY[code] < WEATHER_SEVERITY['heavy-rain']) {
      return 'heavy-rain';
    }
    if (precipitationMm >= 0.3 && WEATHER_SEVERITY[code] < WEATHER_SEVERITY.rain) {
      return 'rain';
    }
  }

  return code;
}

function deriveDailyWeatherSummary(daySlots: ForecastSlot[]): {
  tempMin: number | null;
  tempMax: number | null;
  precipitationSumMm: number | null;
  weatherCode: WeatherCode | null;
} {
  const temps = daySlots.map((s) => s.airTemp).filter(isValidNum);
  const tempMin = temps.length > 0 ? round1(Math.min(...temps)) : null;
  const tempMax = temps.length > 0 ? round1(Math.max(...temps)) : null;

  const precips = daySlots.map((s) => s.precipitationMm).filter(isValidNum);
  const precipitationSumMm =
    precips.length > 0 ? round2(precips.reduce((acc, p) => acc + Math.max(0, p), 0)) : null;

  // Prioritize daytime slots for representative sky icon, fall back to all slots
  const daytimeCodes = daySlots
    .filter((s) => !s.isNight && isValidWeatherCode(s.weatherCode))
    .map((s) => s.weatherCode as WeatherCode);
  const candidateCodes =
    daytimeCodes.length > 0
      ? daytimeCodes
      : daySlots
          .filter((s) => isValidWeatherCode(s.weatherCode))
          .map((s) => s.weatherCode as WeatherCode);

  let weatherCode: WeatherCode | null = null;
  if (candidateCodes.length > 0) {
    if (candidateCodes.includes('storm')) {
      weatherCode = 'storm';
    } else if (candidateCodes.includes('heavy-rain')) {
      weatherCode = 'heavy-rain';
    } else if (candidateCodes.includes('rain')) {
      weatherCode = 'rain';
    } else {
      const counts = new Map<WeatherCode, number>();
      for (const c of candidateCodes) {
        counts.set(c, (counts.get(c) ?? 0) + 1);
      }
      let best: WeatherCode = candidateCodes[0];
      let bestCount = -1;
      for (const [c, count] of counts.entries()) {
        if (
          count > bestCount ||
          (count === bestCount && WEATHER_SEVERITY[c] > WEATHER_SEVERITY[best])
        ) {
          best = c;
          bestCount = count;
        }
      }
      weatherCode = best;
    }
  }

  return { tempMin, tempMax, precipitationSumMm, weatherCode };
}

/**
 * Reads an entry from localStorage cache for a given spot.
 */
export function getCachedForecast(spotId: SpotId): CachedForecastEntry | null {
  try {
    const raw = localStorage.getItem(`${CACHE_KEY_PREFIX}${spotId}`);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as CachedForecastEntry;
    if (
      !parsed ||
      typeof parsed.fetchedAt !== 'number' ||
      !parsed.forecast ||
      !Array.isArray(parsed.forecast.slots) ||
      parsed.forecast.slots.length === 0
    ) {
      return null;
    }
    return parsed;
  } catch {
    return null;
  }
}

export function isCacheFresh(entry: CachedForecastEntry | null, now = Date.now()): boolean {
  if (!entry) return false;
  return now - entry.fetchedAt < CACHE_TTL_MS;
}

function saveCachedForecast(spotId: SpotId, forecast: SpotForecast): void {
  try {
    const payload: CachedForecastEntry = {
      fetchedAt: forecast.fetchedAt,
      forecast,
    };
    localStorage.setItem(`${CACHE_KEY_PREFIX}${spotId}`, JSON.stringify(payload));
  } catch {
    // Ignore quota or private-browsing storage errors
  }
}

async function fetchJsonWithTimeout<T>(url: string, timeoutMs = FETCH_TIMEOUT_MS): Promise<T> {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(url, {
      signal: controller.signal,
      headers: { Accept: 'application/json' },
    });
    if (!response.ok) {
      throw new Error(`HTTP ${response.status} al consultar ${url}`);
    }
    return (await response.json()) as T;
  } finally {
    window.clearTimeout(timer);
  }
}

function parseLocalDateKey(dateKey: string): Date {
  const [y, m, d] = dateKey.split('-').map(Number);
  return new Date(y, (m || 1) - 1, d || 1, 0, 0, 0, 0);
}

/**
 * Estimates astronomical night vs day for Asturias/Galicia (~43.5° N)
 * based on month of year so winter vs summer daylight is realistic.
 */
function isCoastalNight(monthIndex: number, hour: number): boolean {
  // Approximate sunrise/sunset in CET/CEST for 43.5° N
  const sunriseByMonth = [8.9, 8.4, 7.6, 7.7, 7.1, 6.8, 7.0, 7.5, 8.1, 8.6, 8.2, 8.8];
  const sunsetByMonth = [18.3, 19.0, 19.6, 21.2, 21.8, 22.2, 22.1, 21.5, 20.6, 19.7, 18.1, 18.0];
  const sunrise = sunriseByMonth[monthIndex] ?? 8.0;
  const sunset = sunsetByMonth[monthIndex] ?? 20.0;
  return hour < sunrise || hour >= sunset;
}

/**
 * Transforms parallel Open-Meteo Marine + Forecast responses into our normalized
 * 16-day / 3-hour `SpotForecast` model.
 */
function transformOpenMeteoToSpotForecast(
  spot: Spot,
  marine: OpenMeteoMarineResponse,
  weather: OpenMeteoForecastResponse,
  tideService: TideService,
  fetchedAt: number
): SpotForecast {
  const weatherHourly = weather.hourly;
  const marineHourly = marine.hourly;

  if (!weatherHourly?.time?.length) {
    throw new Error('Respuesta incompleta de Open-Meteo Forecast');
  }

  // Index both API timelines by ISO timestamp "YYYY-MM-DDTHH:00"
  const weatherIndexByTime = new Map<string, number>();
  weatherHourly.time.forEach((t, idx) => weatherIndexByTime.set(t, idx));

  const marineIndexByTime = new Map<string, number>();
  marineHourly?.time?.forEach((t, idx) => marineIndexByTime.set(t, idx));

  // Anchor Day 0 to the first date returned by Open-Meteo (Europe/Madrid)
  const firstDateKey = weatherHourly.time[0].slice(0, 10);
  const startDate = parseLocalDateKey(firstDateKey);

  // Generate local deterministic astronomical tides (swappable with IHM later)
  const tideSeries = tideService.getTidesForSpot(spot, startDate, TOTAL_DAYS);

  // Track last valid values for graceful carry-forward if Marine ends before Day 16
  let lastWaveHeight = 1.2;
  let lastWavePeriod = 10;
  let lastWaveDirection = 315;
  let lastWindSpeed = 14;
  let lastWindGust = 20;
  let lastWindDirection = 300;
  let lastPressure = 1016;

  const rawSlots: Array<{
    slot: Omit<ForecastSlot, 'pressureTrend'>;
    windModelDiff: number | null;
  }> = [];

  for (let dayIndex = 0; dayIndex < TOTAL_DAYS; dayIndex++) {
    const dayDate = new Date(startDate);
    dayDate.setDate(startDate.getDate() + dayIndex);
    const dateKey = `${dayDate.getFullYear()}-${String(dayDate.getMonth() + 1).padStart(2, '0')}-${String(
      dayDate.getDate()
    ).padStart(2, '0')}`;

    for (let sIdx = 0; sIdx < SLOTS_PER_DAY; sIdx++) {
      const hour = sIdx * HOURS_PER_SLOT;
      const index = dayIndex * SLOTS_PER_DAY + sIdx;
      const hoursFromStart = index * HOURS_PER_SLOT;
      const isoKey = `${dateKey}T${String(hour).padStart(2, '0')}:00`;

      const wIdx = weatherIndexByTime.get(isoKey);
      const mIdx = marineIndexByTime.get(isoKey);

      // Extract ECMWF & GFS values at this 3h timestamp
      const ecmwfWind =
        wIdx !== undefined
          ? (weatherHourly.wind_speed_10m_ecmwf_ifs025?.[wIdx] ?? weatherHourly.wind_speed_10m?.[wIdx] ?? null)
          : null;
      const gfsWind =
        wIdx !== undefined ? (weatherHourly.wind_speed_10m_gfs_seamless?.[wIdx] ?? null) : null;

      const ecmwfGust =
        wIdx !== undefined
          ? (weatherHourly.wind_gusts_10m_ecmwf_ifs025?.[wIdx] ?? weatherHourly.wind_gusts_10m?.[wIdx] ?? null)
          : null;
      const gfsGust =
        wIdx !== undefined ? (weatherHourly.wind_gusts_10m_gfs_seamless?.[wIdx] ?? null) : null;

      const ecmwfDir =
        wIdx !== undefined
          ? (weatherHourly.wind_direction_10m_ecmwf_ifs025?.[wIdx] ?? weatherHourly.wind_direction_10m?.[wIdx] ?? null)
          : null;
      const gfsDir =
        wIdx !== undefined ? (weatherHourly.wind_direction_10m_gfs_seamless?.[wIdx] ?? null) : null;

      const ecmwfPressure =
        wIdx !== undefined
          ? (weatherHourly.pressure_msl_ecmwf_ifs025?.[wIdx] ?? weatherHourly.pressure_msl?.[wIdx] ?? null)
          : null;
      const gfsPressure =
        wIdx !== undefined ? (weatherHourly.pressure_msl_gfs_seamless?.[wIdx] ?? null) : null;

      const windAvg = consensusAverage(ecmwfWind, gfsWind);
      const windSpeed = Math.round(windAvg ?? lastWindSpeed);
      lastWindSpeed = windSpeed;

      const gustAvg = consensusAverage(ecmwfGust, gfsGust);
      const windGust = Math.max(windSpeed, Math.round(gustAvg ?? lastWindGust));
      lastWindGust = windGust;

      const hasDir = isValidNum(ecmwfDir) || isValidNum(gfsDir);
      const windDirection = hasDir ? circularMeanDegrees([ecmwfDir, gfsDir]) : lastWindDirection;
      lastWindDirection = windDirection;

      const pressureAvg = consensusAverage(ecmwfPressure, gfsPressure);
      const pressure = Math.round(pressureAvg ?? lastPressure);
      lastPressure = pressure;

      const windModelDiff =
        isValidNum(ecmwfWind) && isValidNum(gfsWind) ? Math.abs(ecmwfWind - gfsWind) : null;

      // Extract coastal weather (air temperature, 3h precipitation, cloud cover, WMO weather code)
      const ecmwfTemp =
        wIdx !== undefined
          ? (weatherHourly.temperature_2m_ecmwf_ifs025?.[wIdx] ??
            weatherHourly.temperature_2m?.[wIdx] ??
            null)
          : null;
      const gfsTemp =
        wIdx !== undefined ? (weatherHourly.temperature_2m_gfs_seamless?.[wIdx] ?? null) : null;
      const airTempAvg = consensusAverage(ecmwfTemp, gfsTemp);
      const airTemp = airTempAvg !== null ? round1(airTempAvg) : null;

      const ecmwfCloud =
        wIdx !== undefined
          ? (weatherHourly.cloud_cover_ecmwf_ifs025?.[wIdx] ??
            weatherHourly.cloud_cover?.[wIdx] ??
            null)
          : null;
      const gfsCloud =
        wIdx !== undefined ? (weatherHourly.cloud_cover_gfs_seamless?.[wIdx] ?? null) : null;
      const cloudAvg = consensusAverage(ecmwfCloud, gfsCloud);
      const cloudCover = cloudAvg !== null ? Math.round(clamp(cloudAvg, 0, 100)) : null;

      // Sum precipitation across the 3-hour window per model before averaging (handles hourly + 3-hourly grids)
      let ecmwfPrecipSum = 0;
      let ecmwfPrecipCount = 0;
      let gfsPrecipSum = 0;
      let gfsPrecipCount = 0;
      for (let hOffset = 0; hOffset < HOURS_PER_SLOT; hOffset++) {
        const subHour = hour + hOffset;
        if (subHour >= 24) break;
        const subIsoKey = `${dateKey}T${String(subHour).padStart(2, '0')}:00`;
        const subIdx = weatherIndexByTime.get(subIsoKey);
        if (subIdx === undefined) continue;

        const pEcmwf =
          weatherHourly.precipitation_ecmwf_ifs025?.[subIdx] ??
          weatherHourly.precipitation?.[subIdx] ??
          null;
        if (isValidNum(pEcmwf)) {
          ecmwfPrecipSum += Math.max(0, pEcmwf);
          ecmwfPrecipCount++;
        }

        const pGfs = weatherHourly.precipitation_gfs_seamless?.[subIdx] ?? null;
        if (isValidNum(pGfs)) {
          gfsPrecipSum += Math.max(0, pGfs);
          gfsPrecipCount++;
        }
      }
      const precipAvg = consensusAverage(
        ecmwfPrecipCount > 0 ? ecmwfPrecipSum : null,
        gfsPrecipCount > 0 ? gfsPrecipSum : null
      );
      const precipitationMm = precipAvg !== null ? round2(Math.max(0, precipAvg)) : null;

      const ecmwfWmo =
        wIdx !== undefined
          ? (weatherHourly.weather_code_ecmwf_ifs025?.[wIdx] ??
            weatherHourly.weather_code?.[wIdx] ??
            null)
          : null;
      const gfsWmo =
        wIdx !== undefined ? (weatherHourly.weather_code_gfs_seamless?.[wIdx] ?? null) : null;
      const weatherCode = deriveSlotWeatherCode(ecmwfWmo, gfsWmo, precipitationMm, cloudCover);

      // Extract Marine wave values
      const rawWaveH = mIdx !== undefined ? marineHourly?.wave_height?.[mIdx] : null;
      const rawWaveT = mIdx !== undefined ? marineHourly?.wave_period?.[mIdx] : null;
      const rawWaveDir = mIdx !== undefined ? marineHourly?.wave_direction?.[mIdx] : null;

      const waveHeight = round1(isValidNum(rawWaveH) ? rawWaveH : lastWaveHeight);
      lastWaveHeight = waveHeight;

      const wavePeriod = Math.round(isValidNum(rawWaveT) ? rawWaveT : lastWavePeriod);
      lastWavePeriod = wavePeriod;

      const waveDirection = Math.round(
        (((isValidNum(rawWaveDir) ? rawWaveDir : lastWaveDirection) % 360) + 360) % 360
      );
      lastWaveDirection = waveDirection;

      const wavePower = calculateWavePower(waveHeight, wavePeriod);
      const tideHeight = tideSeries.evaluateAtHour(hoursFromStart);

      rawSlots.push({
        slot: {
          index,
          dayIndex,
          dateKey,
          hour,
          hoursFromStart,
          isNight: isCoastalNight(dayDate.getMonth(), hour),
          waveHeight,
          waveDirection,
          wavePeriod,
          wavePower,
          windSpeed,
          windGust,
          windDirection,
          pressure,
          tideHeight,
          airTemp,
          precipitationMm,
          cloudCover,
          weatherCode,
        },
        windModelDiff,
      });
    }
  }

  // Compute pressure trend comparing each slot to the previous 3-hour slot
  const slots: ForecastSlot[] = rawSlots.map(({ slot }, i) => {
    const prevPressure = i === 0 ? slot.pressure : rawSlots[i - 1].slot.pressure;
    return {
      ...slot,
      pressureTrend: classifyPressureTrend(slot.pressure, prevPressure),
    };
  });

  // Build 16 daily summaries with ECMWF vs GFS consensus reliability
  const days: ForecastDaySummary[] = [];
  for (let dayIndex = 0; dayIndex < TOTAL_DAYS; dayIndex++) {
    const dayDate = new Date(startDate);
    dayDate.setDate(startDate.getDate() + dayIndex);
    const weekday = WEEKDAYS_SHORT[dayDate.getDay()];
    const weekdayFull = WEEKDAYS_FULL[dayDate.getDay()];
    const dayNum = dayDate.getDate();
    const monthShort = MONTHS_SHORT[dayDate.getMonth()];

    const startIdx = dayIndex * SLOTS_PER_DAY;
    const endIdx = startIdx + SLOTS_PER_DAY;
    const daySlots = slots.slice(startIdx, endIdx);
    const dayDiffs = rawSlots
      .slice(startIdx, endIdx)
      .map((item) => item.windModelDiff)
      .filter((d): d is number => d !== null);

    const avgWindDiff =
      dayDiffs.length > 0 ? dayDiffs.reduce((acc, d) => acc + d, 0) / dayDiffs.length : null;
    const reliability = classifyModelReliability(avgWindDiff);

    const maxWave = Math.max(...daySlots.map((s) => s.waveHeight));
    const minWave = Math.min(...daySlots.map((s) => s.waveHeight));
    const maxWind = Math.max(...daySlots.map((s) => s.windSpeed));
    const maxGust = Math.max(...daySlots.map((s) => s.windGust));
    const maxPower = Math.max(...daySlots.map((s) => s.wavePower));
    const avgPeriod = Math.round(daySlots.reduce((acc, s) => acc + s.wavePeriod, 0) / daySlots.length);

    const dayTides = tideSeries.samples
      .filter((t) => t.hoursFromStart >= dayIndex * 24 && t.hoursFromStart < (dayIndex + 1) * 24)
      .map((t) => t.height);
    const tideRange = dayTides.length ? Math.max(...dayTides) - Math.min(...dayTides) : 2.8;
    const tideCoeff = Math.round(clamp((tideRange / 4.15) * 100, 34, 108));
    const dayWeather = deriveDailyWeatherSummary(daySlots);

    days.push({
      dayIndex,
      dateKey: daySlots[0].dateKey,
      shortLabel: `${weekday} ${dayNum}`,
      weekday,
      dayNum,
      fullLabel: `${weekdayFull} ${dayNum} ${monthShort}`,
      maxWave,
      minWave,
      maxWind,
      maxGust,
      avgPeriod,
      maxPower,
      tideCoeff,
      reliability,
      ...dayWeather,
      slots: daySlots,
    });
  }

  return {
    spot,
    generatedAt: new Date(fetchedAt).toLocaleTimeString('es-ES', {
      hour: '2-digit',
      minute: '2-digit',
    }),
    fetchedAt,
    source: 'live',
    provider: 'open-meteo',
    tideSource: 'astronomical',
    days,
    slots,
    tideSamples: tideSeries.samples,
    tideExtremes: tideSeries.extremes,
  };
}

function formatGeneratedAtLabel(rawGeneratedAt: unknown, fallbackEpochMs: number): string {
  if (typeof rawGeneratedAt === 'string') {
    const trimmed = rawGeneratedAt.trim();
    if (/^\d{2}:\d{2}$/.test(trimmed)) return trimmed;
    const parsed = new Date(trimmed);
    if (!Number.isNaN(parsed.getTime())) {
      return parsed.toLocaleTimeString('es-ES', {
        hour: '2-digit',
        minute: '2-digit',
      });
    }
  }
  return new Date(fallbackEpochMs).toLocaleTimeString('es-ES', {
    hour: '2-digit',
    minute: '2-digit',
  });
}

function isValidSelfHostedSlot(slot: unknown): slot is ForecastSlot {
  if (!slot || typeof slot !== 'object') return false;
  const candidate = slot as Record<string, unknown>;
  return (
    typeof candidate.dateKey === 'string' &&
    candidate.dateKey.length >= 10 &&
    isValidNum(candidate.hour as number) &&
    isValidNum(candidate.hoursFromStart as number) &&
    isValidNum(candidate.waveHeight as number) &&
    isValidNum(candidate.wavePeriod as number) &&
    isValidNum(candidate.windSpeed as number) &&
    isValidNum(candidate.pressure as number)
  );
}

function isValidTideSample(sample: unknown): sample is TideSample {
  if (!sample || typeof sample !== 'object') return false;
  const candidate = sample as Record<string, unknown>;
  return (
    isValidNum(candidate.hoursFromStart as number) &&
    isValidNum(candidate.height as number)
  );
}

function isValidTideExtreme(extreme: unknown): extreme is TideExtreme {
  if (!extreme || typeof extreme !== 'object') return false;
  const candidate = extreme as Record<string, unknown>;
  return (
    (candidate.type === 'high' || candidate.type === 'low') &&
    isValidNum(candidate.hoursFromStart as number) &&
    isValidNum(candidate.height as number) &&
    typeof candidate.timeLabel === 'string' &&
    candidate.timeLabel.trim().length > 0
  );
}

function interpolateTideFromSamples(samples: TideSample[], hoursFromStart: number): number {
  if (samples.length === 0) return 0;
  const first = samples[0];
  if (hoursFromStart <= first.hoursFromStart) return first.height;
  const last = samples[samples.length - 1];
  if (hoursFromStart >= last.hoursFromStart) return last.height;

  for (let i = 0; i < samples.length - 1; i++) {
    const s0 = samples[i];
    const s1 = samples[i + 1];
    if (hoursFromStart >= s0.hoursFromStart && hoursFromStart <= s1.hoursFromStart) {
      const span = s1.hoursFromStart - s0.hoursFromStart;
      if (span <= 0) return s0.height;
      const frac = (hoursFromStart - s0.hoursFromStart) / span;
      return Math.round((s0.height + (s1.height - s0.height) * frac) * 100) / 100;
    }
  }
  return last.height;
}

function calculateTideCoeffForDay(tideSamples: TideSample[], dayIndex: number): number {
  const dayTides = tideSamples
    .filter((t) => t.hoursFromStart >= dayIndex * 24 && t.hoursFromStart < (dayIndex + 1) * 24)
    .map((t) => (isValidNum(t.astronomicalHeight) ? t.astronomicalHeight : t.height));
  const tideRange = dayTides.length ? Math.max(...dayTides) - Math.min(...dayTides) : 2.8;
  return Math.round(clamp((tideRange / 4.15) * 100, 34, 108));
}

function buildDaysFromSlots(
  slots: ForecastSlot[],
  startDate: Date,
  tideSamples: SpotForecast['tideSamples']
): ForecastDaySummary[] {
  const days: ForecastDaySummary[] = [];
  const totalDays = Math.max(1, Math.ceil(slots.length / SLOTS_PER_DAY));

  for (let dayIndex = 0; dayIndex < totalDays; dayIndex++) {
    const daySlots = slots.slice(dayIndex * SLOTS_PER_DAY, (dayIndex + 1) * SLOTS_PER_DAY);
    if (daySlots.length === 0) continue;

    const dayDate = new Date(startDate);
    dayDate.setDate(startDate.getDate() + dayIndex);
    const weekday = WEEKDAYS_SHORT[dayDate.getDay()];
    const weekdayFull = WEEKDAYS_FULL[dayDate.getDay()];
    const dayNum = dayDate.getDate();
    const monthShort = MONTHS_SHORT[dayDate.getMonth()];

    const maxWave = Math.max(...daySlots.map((s) => s.waveHeight));
    const minWave = Math.min(...daySlots.map((s) => s.waveHeight));
    const maxWind = Math.max(...daySlots.map((s) => s.windSpeed));
    const maxGust = Math.max(...daySlots.map((s) => s.windGust));
    const maxPower = Math.max(...daySlots.map((s) => s.wavePower));
    const avgPeriod = Math.round(daySlots.reduce((acc, s) => acc + s.wavePeriod, 0) / daySlots.length);

    const tideCoeff = calculateTideCoeffForDay(tideSamples, dayIndex);
    const reliability: ReliabilityLevel = dayIndex <= 2 ? 'high' : dayIndex <= 6 ? 'medium' : 'low';
    const dayWeather = deriveDailyWeatherSummary(daySlots);

    days.push({
      dayIndex,
      dateKey: daySlots[0].dateKey,
      shortLabel: `${weekday} ${dayNum}`,
      weekday,
      dayNum,
      fullLabel: `${weekdayFull} ${dayNum} ${monthShort}`,
      maxWave,
      minWave,
      maxWind,
      maxGust,
      avgPeriod,
      maxPower,
      tideCoeff,
      reliability,
      ...dayWeather,
      slots: daySlots,
    });
  }

  return days;
}

/**
 * Validates and normalizes a response from the self-hosted backend, using official
 * server tides directly when both `tideSamples` and `tideExtremes` are non-empty,
 * and falling back to local `tideService` otherwise.
 */
function normalizeSelfHostedForecast(
  spot: Spot,
  payload: Partial<SpotForecast> | null | undefined,
  tideService: TideService,
  fetchedAt: number
): SpotForecast | null {
  if (!payload || !Array.isArray(payload.slots) || payload.slots.length === 0) {
    return null;
  }
  if (!payload.slots.every(isValidSelfHostedSlot)) {
    return null;
  }

  const startDate = parseLocalDateKey(payload.slots[0].dateKey);
  const totalDays = Math.max(1, Math.ceil(payload.slots.length / SLOTS_PER_DAY));

  const hasTideSamples =
    Array.isArray(payload.tideSamples) &&
    payload.tideSamples.length > 0 &&
    payload.tideSamples.every(isValidTideSample);
  const hasTideExtremes =
    Array.isArray(payload.tideExtremes) &&
    payload.tideExtremes.length > 0 &&
    payload.tideExtremes.every(isValidTideExtreme);
  const hasServerTides = hasTideSamples && hasTideExtremes;

  const fallbackTides = hasServerTides
    ? null
    : tideService.getTidesForSpot(spot, startDate, totalDays);

  const tideSamples = hasServerTides ? payload.tideSamples! : fallbackTides!.samples;
  const tideExtremes = hasServerTides ? payload.tideExtremes! : fallbackTides!.extremes;

  const slots: ForecastSlot[] = payload.slots.map((slot, idx) => ({
    ...slot,
    index: isValidNum(slot.index) ? slot.index : idx,
    tideHeight: hasServerTides
      ? isValidNum(slot.tideHeight)
        ? slot.tideHeight
        : interpolateTideFromSamples(tideSamples, slot.hoursFromStart)
      : fallbackTides!.evaluateAtHour(slot.hoursFromStart),
    ...(!hasServerTides ? { astronomicalTideHeight: null } : {}),
    airTemp: isValidNum(slot.airTemp) ? round1(slot.airTemp) : null,
    precipitationMm: isValidNum(slot.precipitationMm) ? round2(Math.max(0, slot.precipitationMm)) : null,
    cloudCover: isValidNum(slot.cloudCover) ? Math.round(clamp(slot.cloudCover, 0, 100)) : null,
    weatherCode: isValidWeatherCode(slot.weatherCode) ? slot.weatherCode : null,
  }));

  const slotsByIndex = new Map<number, ForecastSlot>(slots.map((s) => [s.index, s]));

  let days: ForecastDaySummary[];
  if (Array.isArray(payload.days) && payload.days.length > 0) {
    days = payload.days.map((day) => {
      const daySlots = Array.isArray(day.slots)
        ? day.slots.map((ds) => slotsByIndex.get(ds.index) ?? ds)
        : slots.filter((s) => s.dayIndex === day.dayIndex);
      const derivedWeather = deriveDailyWeatherSummary(daySlots);
      return {
        ...day,
        ...(!hasServerTides ? { tideCoeff: calculateTideCoeffForDay(tideSamples, day.dayIndex) } : {}),
        tempMin: isValidNum(day.tempMin) ? round1(day.tempMin) : derivedWeather.tempMin,
        tempMax: isValidNum(day.tempMax) ? round1(day.tempMax) : derivedWeather.tempMax,
        precipitationSumMm: isValidNum(day.precipitationSumMm)
          ? round2(Math.max(0, day.precipitationSumMm))
          : derivedWeather.precipitationSumMm,
        weatherCode: isValidWeatherCode(day.weatherCode)
          ? day.weatherCode
          : derivedWeather.weatherCode,
        slots: daySlots,
      };
    });
  } else {
    days = buildDaysFromSlots(slots, startDate, tideSamples);
  }

  const sourcesUsed = Array.isArray(payload.sourcesUsed)
    ? payload.sourcesUsed.filter((s): s is string => typeof s === 'string' && s.trim().length > 0)
    : undefined;

  const tideSource: SpotForecast['tideSource'] = hasServerTides
    ? payload.tideSource === 'ihm' || payload.tideSource === 'astronomical'
      ? payload.tideSource
      : 'ihm'
    : 'astronomical';

  const barometricAdjusted = hasServerTides
    ? typeof payload.barometricAdjusted === 'boolean'
      ? payload.barometricAdjusted
      : undefined
    : false;

  const realtimeBuoy: RealtimeBuoy | undefined =
    payload.realtimeBuoy &&
    typeof payload.realtimeBuoy === 'object' &&
    typeof payload.realtimeBuoy.stationName === 'string' &&
    payload.realtimeBuoy.stationName.trim().length > 0
      ? {
          stationName: payload.realtimeBuoy.stationName.trim(),
          updatedAt: typeof payload.realtimeBuoy.updatedAt === 'string' ? payload.realtimeBuoy.updatedAt : null,
          waveHeight: isValidNum(payload.realtimeBuoy.waveHeight) ? payload.realtimeBuoy.waveHeight : null,
          wavePeriod: isValidNum(payload.realtimeBuoy.wavePeriod) ? payload.realtimeBuoy.wavePeriod : null,
          waveDirection: isValidNum(payload.realtimeBuoy.waveDirection) ? payload.realtimeBuoy.waveDirection : null,
          waterTemp: isValidNum(payload.realtimeBuoy.waterTemp) ? payload.realtimeBuoy.waterTemp : null,
          isStale: Boolean(payload.realtimeBuoy.isStale),
        }
      : undefined;

  const validAlertLevels = new Set<CoastalAlertLevel>(['yellow', 'orange', 'red']);
  const coastalAlerts: CoastalAlert[] | undefined = Array.isArray(payload.coastalAlerts)
    ? payload.coastalAlerts
        .filter((item): item is CoastalAlert => {
          if (!item || typeof item !== 'object') return false;
          const candidate = item as unknown as Record<string, unknown>;
          return (
            typeof candidate.level === 'string' &&
            validAlertLevels.has(candidate.level as CoastalAlertLevel) &&
            (typeof candidate.headline === 'string' || typeof candidate.phenomenon === 'string')
          );
        })
        .map((alert) => ({
          level: alert.level,
          phenomenon:
            typeof alert.phenomenon === 'string' && alert.phenomenon.trim().length > 0
              ? alert.phenomenon.trim()
              : 'Fenómenos costeros',
          headline:
            typeof alert.headline === 'string' && alert.headline.trim().length > 0
              ? alert.headline.trim()
              : alert.phenomenon,
          onset: typeof alert.onset === 'string' ? alert.onset : null,
          expires: typeof alert.expires === 'string' ? alert.expires : null,
          source: typeof alert.source === 'string' && alert.source.trim().length > 0 ? alert.source.trim() : 'AEMET',
        }))
    : undefined;

  const nowcastApplied = typeof payload.nowcastApplied === 'boolean' ? payload.nowcastApplied : undefined;
  const serverGeneratedAt = isValidNum(payload.serverGeneratedAt) ? payload.serverGeneratedAt : undefined;

  return {
    spot,
    generatedAt: formatGeneratedAtLabel(payload.generatedAt, fetchedAt),
    fetchedAt,
    source: 'live',
    provider: 'self-hosted',
    tideSource,
    ...(barometricAdjusted !== undefined ? { barometricAdjusted } : {}),
    sourcesUsed,
    ...(serverGeneratedAt !== undefined ? { serverGeneratedAt } : {}),
    ...(realtimeBuoy !== undefined ? { realtimeBuoy } : {}),
    ...(nowcastApplied !== undefined ? { nowcastApplied } : {}),
    ...(coastalAlerts !== undefined ? { coastalAlerts } : {}),
    days,
    slots,
    tideSamples,
    tideExtremes,
  };
}

export interface FetchForecastOptions {
  forceRefresh?: boolean;
  tideService?: TideService;
}

/**
 * Offline-first forecast loader for a coastal spot:
 * 1. Returns fresh localStorage cache (< 3h TTL) immediately unless `forceRefresh` is true.
 * 2. If `VITE_FORECAST_API_URL` is configured, queries the self-hosted server with a strict 3s timeout.
 * 3. On self-hosted failure/timeout/503, silently falls back to Open-Meteo Marine + Forecast (ECMWF + GFS).
 * 4. On offline / network error, seamlessly returns stale cache if present,
 *    or local fallback model (`provider: 'mock'`) so the PWA never breaks.
 */
export async function fetchSpotForecast(
  spotId: SpotId,
  options: FetchForecastOptions = {}
): Promise<SpotForecast> {
  const { forceRefresh = false, tideService = defaultTideService } = options;
  const spot = SPOTS.find((s) => s.id === spotId) ?? SPOTS[0];
  const cached = getCachedForecast(spot.id);

  // 1. Fresh localStorage cache (< 3h)
  if (!forceRefresh && cached && isCacheFresh(cached)) {
    return {
      ...cached.forecast,
      spot,
      fetchedAt: cached.fetchedAt,
      source: 'cache',
    };
  }

  // If browser explicitly reports offline, short-circuit to cache/mock immediately
  if (typeof navigator !== 'undefined' && navigator.onLine === false) {
    if (cached) {
      return {
        ...cached.forecast,
        spot,
        fetchedAt: cached.fetchedAt,
        source: 'offline-cache',
      };
    }
    return { ...getMockForecast(spot.id), provider: 'mock' };
  }

  // 2 & 3. Self-hosted backend (strict 3s timeout, silent fallback to Open-Meteo)
  const selfHostedBaseUrl = getSelfHostedApiBaseUrl();
  if (selfHostedBaseUrl) {
    try {
      const selfHostedData = await fetchJsonWithTimeout<Partial<SpotForecast>>(
        `${selfHostedBaseUrl}/api/forecast/${encodeURIComponent(spot.id)}`,
        SELF_HOSTED_TIMEOUT_MS
      );
      const normalized = normalizeSelfHostedForecast(spot, selfHostedData, tideService, Date.now());
      if (normalized) {
        saveCachedForecast(spot.id, normalized);
        return normalized;
      }
    } catch {
      // Silent fallback to Open-Meteo when laptop is off, times out (>3s), or returns 503
    }
  }

  // 4. Open-Meteo Marine + Forecast (ECMWF + GFS)
  const marineParams = new URLSearchParams({
    latitude: String(spot.lat),
    longitude: String(spot.lon),
    hourly: 'wave_height,wave_period,wave_direction',
    forecast_days: String(TOTAL_DAYS),
    timezone: 'Europe/Madrid',
    cell_selection: 'sea',
  });

  const forecastParams = new URLSearchParams({
    latitude: String(spot.lat),
    longitude: String(spot.lon),
    hourly:
      'wind_speed_10m,wind_gusts_10m,wind_direction_10m,pressure_msl,temperature_2m,precipitation,cloud_cover,weather_code',
    models: 'ecmwf_ifs025,gfs_seamless',
    wind_speed_unit: 'kmh',
    forecast_days: String(TOTAL_DAYS),
    timezone: 'Europe/Madrid',
  });

  try {
    const [marineRes, weatherRes] = await Promise.all([
      fetchJsonWithTimeout<OpenMeteoMarineResponse>(`${MARINE_API_URL}?${marineParams.toString()}`),
      fetchJsonWithTimeout<OpenMeteoForecastResponse>(
        `${FORECAST_API_URL}?${forecastParams.toString()}`
      ),
    ]);

    const fetchedAt = Date.now();
    const forecast = transformOpenMeteoToSpotForecast(
      spot,
      marineRes,
      weatherRes,
      tideService,
      fetchedAt
    );

    saveCachedForecast(spot.id, forecast);
    return forecast;
  } catch {
    // 5. Stale cache or local mock fallback
    if (cached) {
      return {
        ...cached.forecast,
        spot,
        fetchedAt: cached.fetchedAt,
        source: 'offline-cache',
      };
    }
    return { ...getMockForecast(spot.id), provider: 'mock' };
  }
}

/**
 * Formats relative elapsed time since last successful update in Spanish.
 */
export function formatUpdatedAgo(fetchedAt: number, now = Date.now()): string {
  const diffMin = Math.max(0, Math.floor((now - fetchedAt) / 60_000));
  if (diffMin < 1) return 'Actualizado ahora';
  if (diffMin < 60) return `Actualizado hace ${diffMin} min`;
  const diffHours = Math.floor(diffMin / 60);
  const remMin = diffMin % 60;
  if (diffHours < 24) {
    return remMin > 0
      ? `Actualizado hace ${diffHours} h ${remMin} min`
      : `Actualizado hace ${diffHours} h`;
  }
  const diffDays = Math.floor(diffHours / 24);
  return `Actualizado hace ${diffDays} d`;
}
