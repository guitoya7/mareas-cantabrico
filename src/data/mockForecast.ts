import type {
  ForecastDaySummary,
  ForecastSlot,
  PressureTrend,
  ReliabilityLevel,
  Spot,
  SpotForecast,
  SpotId,
  TideExtreme,
  TideSample,
} from '../types/forecast';

import { SPOTS } from './spots';
export { SPOTS };

const WEEKDAYS_SHORT = ['Dom', 'Lun', 'Mar', 'Mié', 'Jue', 'Vie', 'Sáb'];
const WEEKDAYS_FULL = ['Domingo', 'Lunes', 'Martes', 'Miércoles', 'Jueves', 'Viernes', 'Sábado'];
const MONTHS_SHORT = ['Ene', 'Feb', 'Mar', 'Abr', 'May', 'Jun', 'Jul', 'Ago', 'Sep', 'Oct', 'Nov', 'Dic'];

const TOTAL_DAYS = 16;
const SLOTS_PER_DAY = 8;
const HOURS_PER_SLOT = 3;
const TOTAL_HOURS = TOTAL_DAYS * 24;

/** Smooth deterministic pseudo-noise for realistic weather variability */
function smoothWave(t: number, freq: number, phase: number): number {
  return Math.sin(t * freq + phase);
}

function clamp(val: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, val));
}

function round1(val: number): number {
  return Math.round(val * 10) / 10;
}

function round2(val: number): number {
  return Math.round(val * 100) / 100;
}

/**
 * Harmonic semi-diurnal tide model calibrated for the Cantabrian Sea
 * (M2 principal lunar + S2 solar spring/neap modulation + K1 diurnal inequality).
 */
function evaluateTideHeight(hoursFromStart: number, spot: Spot): number {
  const shiftedHours = hoursFromStart - spot.tideOffsetMin / 60;
  // M2 period = 12.4206 h, S2 period = 12.0000 h, K1 period = 23.9345 h
  const m2 = 1.48 * Math.cos((2 * Math.PI * (shiftedHours - 4.25)) / 12.4206);
  const s2 = 0.52 * Math.cos((2 * Math.PI * (shiftedHours - 2.1)) / 12.0);
  const k1 = 0.14 * Math.cos((2 * Math.PI * (shiftedHours - 7.5)) / 23.9345);
  const meanLevel = 2.38;
  const raw = meanLevel + (m2 + s2 + k1) * spot.tideScale;
  return clamp(round2(raw), 0.2, 4.65);
}

function formatHourMinute(hoursFromStart: number): string {
  const dayMod = ((hoursFromStart % 24) + 24) % 24;
  let hours = Math.floor(dayMod);
  let minutes = Math.round((dayMod - hours) * 60);
  if (minutes === 60) {
    minutes = 0;
    hours = (hours + 1) % 24;
  }
  return `${String(hours).padStart(2, '0')}:${String(minutes).padStart(2, '0')}`;
}

/**
 * Generates dense tide curve samples (every 30 min) and detects exact Pleamar / Bajamar peaks.
 */
function buildTideData(spot: Spot): { samples: TideSample[]; extremes: TideExtreme[] } {
  const samples: TideSample[] = [];
  const step = 0.5; // 30 minutes for silky smooth SVG path
  // Extend slightly before 0h and after last slot so the SVG curve bleeds cleanly edge-to-edge
  for (let h = -1.5; h <= TOTAL_HOURS - 1.5; h += step) {
    samples.push({
      hoursFromStart: h,
      height: evaluateTideHeight(h, spot),
    });
  }

  const extremes: TideExtreme[] = [];
  const fineStep = 0.1; // 6-minute scan for accurate peak detection
  let prevH = evaluateTideHeight(-0.2, spot);
  let currH = evaluateTideHeight(-0.1, spot);

  for (let h = 0; h <= TOTAL_HOURS - 0.5; h += fineStep) {
    const nextH = evaluateTideHeight(h + fineStep, spot);
    const isPeak = currH > prevH && currH >= nextH;
    const isTrough = currH < prevH && currH <= nextH;

    if (isPeak || isTrough) {
      const peakHour = Math.max(0, h);
      const dayIndex = Math.floor(peakHour / 24);
      if (dayIndex >= 0 && dayIndex < TOTAL_DAYS) {
        const last = extremes[extremes.length - 1];
        if (!last || peakHour - last.hoursFromStart > 3.5) {
          extremes.push({
            type: isPeak ? 'high' : 'low',
            hoursFromStart: round2(peakHour),
            timeLabel: formatHourMinute(peakHour),
            height: round2(currH),
            dayIndex,
          });
        }
      }
    }
    prevH = currH;
    currH = nextH;
  }

  return { samples, extremes };
}

/**
 * Realistic 16-day Cantabrian synoptic scenario:
 * - Days 0-1: Clean settling NW swell, light/moderate wind (good window)
 * - Days 2-3: Calm high-pressure ridge (ideal fisherman window, small surf)
 * - Days 4-5: Passing Atlantic front (stronger wind, rising steep sea, red window)
 * - Days 6-8: Post-frontal long-period NW groundswell + light offshore S/SE (epic surf, amber/green fishing)
 * - Days 9-10: Mid-week lull, manageable sea
 * - Days 11-12: Deep North Atlantic low (big swell 3.5-4.6m, strong W/NW gusts)
 * - Days 13-15: Gradual recovery with clean medium swell and steady pressure
 */
function buildSynopticBase(hoursFromStart: number, spot: Spot) {
  const day = hoursFromStart / 24;
  const s = spot.seed * 0.13;

  // Atmospheric pressure evolution (hPa)
  const pressureRaw =
    1017 +
    9.5 * Math.cos((day - 2.3) * 0.68) -
    12.5 * Math.exp(-Math.pow((day - 4.7) / 1.15, 2)) -
    16.5 * Math.exp(-Math.pow((day - 11.4) / 1.35, 2)) +
    6.5 * Math.exp(-Math.pow((day - 7.8) / 1.6, 2)) +
    1.8 * smoothWave(day, 1.9, s);
  const pressure = Math.round(clamp(pressureRaw, 991, 1033));

  // Open-ocean significant wave height (m)
  const baseSwell =
    1.35 +
    0.55 * Math.exp(-Math.pow((day - 0.6) / 1.1, 2)) -
    0.55 * Math.exp(-Math.pow((day - 2.6) / 1.1, 2)) +
    1.75 * Math.exp(-Math.pow((day - 5.1) / 1.2, 2)) +
    0.85 * Math.exp(-Math.pow((day - 7.2) / 1.3, 2)) -
    0.4 * Math.exp(-Math.pow((day - 9.4) / 1.0, 2)) +
    2.75 * Math.exp(-Math.pow((day - 11.8) / 1.25, 2)) +
    0.45 * Math.exp(-Math.pow((day - 14.5) / 1.4, 2)) +
    0.22 * smoothWave(day, 2.3, s) +
    0.12 * smoothWave(day, 4.7, s * 1.7);

  const waveHeight = round1(clamp(baseSwell * spot.swellExposure, 0.3, 5.4));

  // Primary swell period (s) — longer period during clean groundswells (days 6-8, 13-15)
  const basePeriod =
    10.5 +
    2.2 * Math.exp(-Math.pow((day - 0.8) / 1.3, 2)) +
    4.6 * Math.exp(-Math.pow((day - 7.1) / 1.4, 2)) +
    3.5 * Math.exp(-Math.pow((day - 12.6) / 1.5, 2)) -
    2.2 * Math.exp(-Math.pow((day - 4.5) / 0.9, 2)) +
    1.1 * smoothWave(day, 1.5, s * 0.8);
  const wavePeriod = Math.round(clamp(basePeriod, 6, 17));

  // Wave direction (deg, meteorological: coming FROM NW 295° - N 355°)
  const waveDirection = Math.round(
    (315 +
      18 * Math.sin(day * 0.52 + s * 0.3) +
      14 * Math.cos(day * 0.95) +
      360) %
      360
  );

  // Real oceanographic wave energy flux: P ≈ 0.49 * Hs^2 * Tp (kW/m)
  const wavePower = Math.max(1, Math.round(0.49 * waveHeight * waveHeight * wavePeriod));

  // Diurnal thermal breeze bump in the afternoon (15h - 18h)
  const hourOfDay = hoursFromStart % 24;
  const afternoonThermal = Math.exp(-Math.pow((hourOfDay - 15.5) / 4.2, 2)) * 5.5;

  // Base wind speed (km/h) coupled to low-pressure fronts
  const front1Wind = 26 * Math.exp(-Math.pow((day - 4.6) / 1.05, 2));
  const front2Wind = 34 * Math.exp(-Math.pow((day - 11.3) / 1.2, 2));
  const calmRidge = -7 * Math.exp(-Math.pow((day - 2.5) / 1.3, 2));
  const postFrontOffshore = -5 * Math.exp(-Math.pow((day - 7.3) / 1.2, 2));

  const windBase =
    15 +
    front1Wind +
    front2Wind +
    calmRidge +
    postFrontOffshore +
    afternoonThermal +
    4.2 * smoothWave(day, 2.7, s) +
    2.4 * smoothWave(hoursFromStart, 0.35, s);

  const windSpeed = Math.round(clamp(windBase * spot.windExposure, 4, 62));

  // Gust factor higher during storms/fronts
  const gustMultiplier = 1.24 + (windSpeed > 28 ? 0.16 : 0.08) + 0.04 * Math.abs(Math.sin(day * 3 + s));
  const windGust = Math.max(windSpeed + 4, Math.round(windSpeed * gustMultiplier));

  // Wind direction (deg): W/NW (260-320) in fronts, NE (45-70) in ridge, S/SE (145-195) offshore post-front
  let windDir = 305;
  if (day >= 1.6 && day <= 3.6) {
    windDir = 55 + 18 * Math.sin(day * 2.1 + s);
  } else if (day >= 6.4 && day <= 8.5) {
    windDir = 165 + 22 * Math.cos(day * 1.8 + s);
  } else if (day >= 4.0 && day <= 5.8) {
    windDir = 278 + 24 * Math.sin(day * 2.4);
  } else if (day >= 10.6 && day <= 12.8) {
    windDir = 290 + 20 * Math.cos(day * 2.0);
  } else {
    windDir = 320 + 35 * Math.sin(day * 0.9 + s);
  }
  const windDirection = Math.round((windDir + 360) % 360);

  return {
    pressure,
    waveHeight,
    wavePeriod,
    waveDirection,
    wavePower,
    windSpeed,
    windGust,
    windDirection,
  };
}

function computeReliability(dayIndex: number, maxWind: number, spotSeed: number): ReliabilityLevel {
  if (dayIndex <= 3) return 'high';
  if (dayIndex <= 6) {
    return maxWind > 36 ? 'medium' : 'high';
  }
  if (dayIndex <= 10) {
    return (dayIndex + spotSeed) % 4 === 0 ? 'low' : 'medium';
  }
  return dayIndex >= 13 || maxWind > 38 ? 'low' : 'medium';
}

const forecastCache = new Map<SpotId, SpotForecast>();

export function getMockForecast(spotId: SpotId): SpotForecast {
  const cached = forecastCache.get(spotId);
  if (cached) return cached;

  const spot = SPOTS.find((item) => item.id === spotId) ?? SPOTS[0];

  // Anchor Day 0 to today's local date at 00:00
  const now = new Date();
  const baseDate = new Date(now.getFullYear(), now.getMonth(), now.getDate());

  const { samples: tideSamples, extremes: tideExtremes } = buildTideData(spot);
  const rawSlots: Omit<ForecastSlot, 'pressureTrend'>[] = [];

  for (let dayIndex = 0; dayIndex < TOTAL_DAYS; dayIndex++) {
    const dayDate = new Date(baseDate);
    dayDate.setDate(baseDate.getDate() + dayIndex);
    const dateKey = `${dayDate.getFullYear()}-${String(dayDate.getMonth() + 1).padStart(2, '0')}-${String(
      dayDate.getDate()
    ).padStart(2, '0')}`;

    for (let sIdx = 0; sIdx < SLOTS_PER_DAY; sIdx++) {
      const hour = sIdx * HOURS_PER_SLOT;
      const index = dayIndex * SLOTS_PER_DAY + sIdx;
      const hoursFromStart = index * HOURS_PER_SLOT;
      const metrics = buildSynopticBase(hoursFromStart, spot);
      const tideHeight = evaluateTideHeight(hoursFromStart, spot);

      // Winter daylight on the Cantabrian coast (~08:45 to ~18:10)
      const isNight = hour < 9 || hour >= 21;

      rawSlots.push({
        index,
        dayIndex,
        dateKey,
        hour,
        hoursFromStart,
        isNight,
        ...metrics,
        tideHeight,
      });
    }
  }

  // Compute barometric pressure tendency from 3h-6h delta
  const slots: ForecastSlot[] = rawSlots.map((slot, i) => {
    const prev = rawSlots[Math.max(0, i - 1)];
    const prev2 = rawSlots[Math.max(0, i - 2)];
    const delta = i === 0 ? (rawSlots[1]?.pressure ?? slot.pressure) - slot.pressure : slot.pressure - prev.pressure;
    const delta6h = slot.pressure - prev2.pressure;

    let pressureTrend: PressureTrend = 'steady';
    if (delta >= 2 || delta6h >= 3) {
      pressureTrend = 'up';
    } else if (delta <= -2 || delta6h <= -3) {
      pressureTrend = 'down';
    }

    return {
      ...slot,
      pressureTrend,
    };
  });

  const days: ForecastDaySummary[] = [];

  for (let dayIndex = 0; dayIndex < TOTAL_DAYS; dayIndex++) {
    const dayDate = new Date(baseDate);
    dayDate.setDate(baseDate.getDate() + dayIndex);
    const weekday = WEEKDAYS_SHORT[dayDate.getDay()];
    const weekdayFull = WEEKDAYS_FULL[dayDate.getDay()];
    const dayNum = dayDate.getDate();
    const monthShort = MONTHS_SHORT[dayDate.getMonth()];
    const daySlots = slots.slice(dayIndex * SLOTS_PER_DAY, (dayIndex + 1) * SLOTS_PER_DAY);

    const maxWave = Math.max(...daySlots.map((s) => s.waveHeight));
    const minWave = Math.min(...daySlots.map((s) => s.waveHeight));
    const maxWind = Math.max(...daySlots.map((s) => s.windSpeed));
    const maxGust = Math.max(...daySlots.map((s) => s.windGust));
    const maxPower = Math.max(...daySlots.map((s) => s.wavePower));
    const avgPeriod = Math.round(daySlots.reduce((acc, s) => acc + s.wavePeriod, 0) / daySlots.length);

    // Compute approximate Cantabrian tide coefficient (35-105) from daily tide range
    const dayTides = tideSamples
      .filter((t) => t.hoursFromStart >= dayIndex * 24 && t.hoursFromStart < (dayIndex + 1) * 24)
      .map((t) => t.height);
    const tideRange = dayTides.length ? Math.max(...dayTides) - Math.min(...dayTides) : 2.8;
    const tideCoeff = Math.round(clamp((tideRange / 4.15) * 100, 34, 108));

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
      reliability: computeReliability(dayIndex, maxWind, spot.seed),
      slots: daySlots,
    });
  }

  const forecast: SpotForecast = {
    spot,
    generatedAt: now.toLocaleTimeString('es-ES', { hour: '2-digit', minute: '2-digit' }),
    fetchedAt: now.getTime(),
    source: 'fallback',
    days,
    slots,
    tideSamples,
    tideExtremes,
  };

  forecastCache.set(spotId, forecast);
  return forecast;
}
