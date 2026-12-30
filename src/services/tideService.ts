import type { Spot, TideExtreme, TideSample } from '../types/forecast';

export interface TideSeries {
  samples: TideSample[];
  extremes: TideExtreme[];
  /** Evaluates interpolated tide height (m) at any hour offset from Day 0 00:00 */
  evaluateAtHour: (hoursFromStart: number) => number;
}

/**
 * Clean abstraction for tide providers.
 * Swap `AstronomicalTideService` for a future `IhmTideService` (Instituto Hidrográfico de la Marina)
 * without modifying any UI components.
 */
export interface TideService {
  getTidesForSpot(spot: Spot, startDate: Date, totalDays: number): TideSeries;
}

const M2_PERIOD_H = 12.4206012; // Principal lunar semi-diurnal (~12h 25m 14s)
const S2_PERIOD_H = 12.0; // Principal solar semi-diurnal
const K1_PERIOD_H = 23.9344696; // Lunisolar diurnal

// Reference astronomical epoch (J2000-aligned Cantabrian spring-tide phase)
const REFERENCE_EPOCH_MS = Date.UTC(2025, 0, 1, 4, 15, 0);

function clamp(val: number, min: number, max: number): number {
  return Math.max(min, Math.min(max, val));
}

function round2(val: number): number {
  return Math.round(val * 100) / 100;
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
 * Deterministic astronomical harmonic tide service calibrated for the Cantabrian Sea
 * (Occidente de Asturias & Oriente de Galicia).
 */
export class AstronomicalTideService implements TideService {
  getTidesForSpot(spot: Spot, startDate: Date, totalDays: number): TideSeries {
    const startEpochHours = (startDate.getTime() - REFERENCE_EPOCH_MS) / (1000 * 60 * 60);
    const totalHours = totalDays * 24;

    const evaluateAtHour = (hoursFromStart: number): number => {
      const absHours = startEpochHours + hoursFromStart - spot.tideOffsetMin / 60;
      const m2 = 1.46 * Math.cos((2 * Math.PI * absHours) / M2_PERIOD_H);
      const s2 = 0.51 * Math.cos((2 * Math.PI * absHours) / S2_PERIOD_H);
      const k1 = 0.14 * Math.cos((2 * Math.PI * (absHours - 6.2)) / K1_PERIOD_H);
      const meanLevel = 2.38;
      return clamp(round2(meanLevel + (m2 + s2 + k1) * spot.tideScale), 0.2, 4.65);
    };

    const samples: TideSample[] = [];
    for (let h = -1.5; h <= totalHours - 1.5; h += 0.5) {
      samples.push({
        hoursFromStart: h,
        height: evaluateAtHour(h),
      });
    }

    const extremes: TideExtreme[] = [];
    const fineStep = 0.1; // 6-minute resolution for peak/trough detection
    let prevH = evaluateAtHour(-0.2);
    let currH = evaluateAtHour(-0.1);

    for (let h = 0; h <= totalHours - 0.5; h += fineStep) {
      const nextH = evaluateAtHour(h + fineStep);
      const isPeak = currH > prevH && currH >= nextH;
      const isTrough = currH < prevH && currH <= nextH;

      if (isPeak || isTrough) {
        const peakHour = Math.max(0, h);
        const dayIndex = Math.floor(peakHour / 24);
        if (dayIndex >= 0 && dayIndex < totalDays) {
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

    return {
      samples,
      extremes,
      evaluateAtHour,
    };
  }
}

export const defaultTideService: TideService = new AstronomicalTideService();
