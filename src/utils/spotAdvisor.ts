import type {
  ForecastSlot,
  Spot,
  SpotForecast,
  TrafficLight,
  UserProfileConfig,
} from '../types/forecast';
import {
  degToSpanishCompass,
  evaluateSlotStatus,
  getEffectiveWave,
} from './forecastRules';

export interface SpotRecommendation {
  spot: Spot;
  rank: number;
  status: TrafficLight;
  score: number;
  greenSlots: number;
  amberSlots: number;
  windowLabel: string;
  reason: string;
  effectiveWave: number;
  avgWind: number;
  avgPeriod: number;
  isSheltered: boolean;
}

function formatSlotRange(startSlot: ForecastSlot, endSlot: ForecastSlot): string {
  const startH = `${String(startSlot.hour).padStart(2, '0')}:00`;
  const endHourNum = (endSlot.hour + 3) % 24;
  const endH = `${String(endHourNum).padStart(2, '0')}:00`;
  const dayPrefix = startSlot.dayIndex > 0 ? 'Mañana ' : '';
  return `${dayPrefix}${startH} – ${endH}`;
}

/**
 * Finds the best contiguous window (green preferred, then amber) inside the next 24h slots.
 */
function findBestWindow(
  slots: ForecastSlot[],
  statuses: TrafficLight[]
): { startIdx: number; endIdx: number; windowStatus: TrafficLight } {
  const findLongestRun = (target: TrafficLight) => {
    let bestStart = -1;
    let bestLen = 0;
    let curStart = -1;
    let curLen = 0;

    for (let i = 0; i < statuses.length; i++) {
      if (statuses[i] === target) {
        if (curStart === -1) curStart = i;
        curLen++;
        if (curLen > bestLen) {
          bestLen = curLen;
          bestStart = curStart;
        }
      } else {
        curStart = -1;
        curLen = 0;
      }
    }
    return bestStart !== -1 ? { startIdx: bestStart, endIdx: bestStart + bestLen - 1 } : null;
  };

  const greenRun = findLongestRun('green');
  if (greenRun) return { ...greenRun, windowStatus: 'green' };

  const amberRun = findLongestRun('amber');
  if (amberRun) return { ...amberRun, windowStatus: 'amber' };

  // Fallback: single slot with lowest effective wave / wind
  let bestIdx = 0;
  for (let i = 1; i < slots.length; i++) {
    if (slots[i].waveHeight + slots[i].windSpeed / 15 < slots[bestIdx].waveHeight + slots[bestIdx].windSpeed / 15) {
      bestIdx = i;
    }
  }
  return { startIdx: bestIdx, endIdx: bestIdx, windowStatus: 'red' };
}

function buildReason(
  spot: Spot,
  windowSlots: ForecastSlot[],
  config: UserProfileConfig,
  windowStatus: TrafficLight
): { reason: string; effectiveWave: number; avgWind: number; avgPeriod: number; isSheltered: boolean } {
  const effWaves = windowSlots.map((s) => getEffectiveWave(s.waveHeight, s.waveDirection, spot));
  const avgEffectiveWave =
    Math.round((effWaves.reduce((acc, w) => acc + w.effectiveHeight, 0) / effWaves.length) * 10) / 10;
  const shelteredCount = effWaves.filter((w) => w.isSheltered).length;
  const isSheltered = shelteredCount >= Math.ceil(windowSlots.length / 2);

  const avgWind = Math.round(
    windowSlots.reduce((acc, s) => acc + s.windSpeed, 0) / windowSlots.length
  );
  const avgPeriod = Math.round(
    windowSlots.reduce((acc, s) => acc + s.wavePeriod, 0) / windowSlots.length
  );
  const dominantSwellDir = degToSpanishCompass(windowSlots[0].waveDirection);

  const parts: string[] = [];

  if (isSheltered) {
    parts.push(`Protegido del ${dominantSwellDir}`);
  } else if (config.activeProfile === 'surfista') {
    parts.push(`Orientado al swell ${dominantSwellDir}`);
  } else {
    parts.push(`Mar de fondo ${dominantSwellDir}`);
  }

  if (config.activeProfile === 'pescador') {
    if (avgEffectiveWave <= config.pescador.maxWaveGood) {
      parts.push(`ola suave (${avgEffectiveWave.toFixed(1)} m)`);
    } else {
      parts.push(`ola ef. ${avgEffectiveWave.toFixed(1)} m`);
    }
    if (avgWind <= config.pescador.maxWindGood) {
      parts.push(`viento flojo (${avgWind} km/h)`);
    } else {
      parts.push(`viento ${avgWind} km/h`);
    }
  } else {
    if (windowStatus === 'green') {
      parts.push(`tamaño ideal ${avgEffectiveWave.toFixed(1)} m · ${avgPeriod}s`);
    } else if (avgEffectiveWave < config.surfista.minWaveGood) {
      parts.push(`algo pequeño (${avgEffectiveWave.toFixed(1)} m)`);
    } else if (avgEffectiveWave > config.surfista.maxWaveGood) {
      parts.push(`pasado de tamaño (${avgEffectiveWave.toFixed(1)} m)`);
    } else {
      parts.push(`${avgEffectiveWave.toFixed(1)} m · ${avgPeriod}s · ${avgWind} km/h`);
    }
  }

  return {
    reason: parts.join(' · '),
    effectiveWave: avgEffectiveWave,
    avgWind,
    avgPeriod,
    isSheltered,
  };
}

/**
 * Evaluates all 8 spots for the next 24 hours (8 slots of 3h from current hour)
 * and returns a ranked Top 3 list tailored to the active user profile & thresholds.
 */
export function rankBestSpotsNext24h(
  forecasts: SpotForecast[],
  config: UserProfileConfig,
  now = new Date()
): SpotRecommendation[] {
  const currentHourSlot = Math.floor(now.getHours() / 3); // 0..7 on Day 0

  const scored = forecasts.map((forecast) => {
    const startIdx = Math.min(currentHourSlot, Math.max(0, forecast.slots.length - 8));
    const next24Slots = forecast.slots.slice(startIdx, startIdx + 8);
    const statuses = next24Slots.map((slot) => evaluateSlotStatus(slot, config, forecast.spot));

    const greenSlots = statuses.filter((s) => s === 'green').length;
    const amberSlots = statuses.filter((s) => s === 'amber').length;

    const { startIdx: wStart, endIdx: wEnd, windowStatus } = findBestWindow(next24Slots, statuses);
    const windowSlots = next24Slots.slice(wStart, wEnd + 1);
    const windowLabel = formatSlotRange(next24Slots[wStart], next24Slots[wEnd]);
    const details = buildReason(forecast.spot, windowSlots, config, windowStatus);

    // Composite score prioritizing green windows, shelter/suitability, and low wind
    let score = greenSlots * 30 + amberSlots * 10;

    if (config.activeProfile === 'pescador') {
      if (details.isSheltered) score += 14;
      score += Math.max(0, 20 - details.effectiveWave * 6);
      score += Math.max(0, 15 - details.avgWind * 0.4);
    } else {
      // Surfista: reward clean size near sweet spot, good period, and light wind
      const idealMid = (config.surfista.minWaveGood + config.surfista.maxWaveGood) / 2;
      score += Math.max(0, 18 - Math.abs(details.effectiveWave - idealMid) * 8);
      if (details.avgPeriod >= config.surfista.minPeriodGood) score += 10;
      score += Math.max(0, 14 - details.avgWind * 0.35);
    }

    const overallStatus: TrafficLight =
      greenSlots >= 1 ? 'green' : amberSlots >= 2 ? 'amber' : 'red';

    return {
      spot: forecast.spot,
      rank: 0,
      status: overallStatus,
      score,
      greenSlots,
      amberSlots,
      windowLabel,
      reason: details.reason,
      effectiveWave: details.effectiveWave,
      avgWind: details.avgWind,
      avgPeriod: details.avgPeriod,
      isSheltered: details.isSheltered,
    };
  });

  return scored
    .sort((a, b) => b.score - a.score)
    .slice(0, 3)
    .map((item, idx) => ({ ...item, rank: idx + 1 }));
}
