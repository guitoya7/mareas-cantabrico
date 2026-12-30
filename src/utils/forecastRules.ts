import type {
  FishermanThresholds,
  ForecastDaySummary,
  ForecastSlot,
  ProfileMode,
  ReliabilityLevel,
  Spot,
  SurferThresholds,
  TrafficLight,
  UserProfileConfig,
} from '../types/forecast';

export const PESCADOR_PRESET: FishermanThresholds = {
  maxWaveGood: 1.5,
  maxWaveCaution: 2.3,
  maxPeriodGood: 12,
  maxWindGood: 20,
  maxWindCaution: 32,
};

export const SURFISTA_PRESET: SurferThresholds = {
  minWaveGood: 0.8,
  maxWaveGood: 2.5,
  minPeriodGood: 10,
  maxWindGood: 25,
  maxWindCaution: 36,
};

export const DEFAULT_PROFILE_CONFIG: UserProfileConfig = {
  activeProfile: 'pescador',
  pescador: { ...PESCADOR_PRESET },
  surfista: { ...SURFISTA_PRESET },
};

/**
 * Checks if a compass bearing (0-360°) lies inside a spot's exposed angle window [minDeg, maxDeg].
 * Properly handles windows that wrap across North (0°/360°), e.g. [295, 25].
 */
export function isAngleExposed(deg: number, [minDeg, maxDeg]: [number, number]): boolean {
  const normalized = ((deg % 360) + 360) % 360;
  if (minDeg <= maxDeg) {
    return normalized >= minDeg && normalized <= maxDeg;
  }
  return normalized >= minDeg || normalized <= maxDeg;
}

/**
 * Computes effective wave height at a spot considering its directional exposure and shelter factor.
 */
export function getEffectiveWave(
  waveHeight: number,
  waveDirection: number,
  spot?: Spot
): { effectiveHeight: number; isSheltered: boolean } {
  if (!spot) {
    return { effectiveHeight: waveHeight, isSheltered: false };
  }
  const exposed = isAngleExposed(waveDirection, spot.exposedAngles);
  if (exposed) {
    return { effectiveHeight: waveHeight, isSheltered: false };
  }
  return {
    effectiveHeight: Math.round(waveHeight * spot.shelterFactor * 10) / 10,
    isSheltered: true,
  };
}

export function evaluateSlotStatus(
  slot: ForecastSlot,
  config: UserProfileConfig,
  spot?: Spot
): TrafficLight {
  const { effectiveHeight } = getEffectiveWave(slot.waveHeight, slot.waveDirection, spot);

  if (config.activeProfile === 'pescador') {
    const t = config.pescador;
    const periodExtreme = slot.wavePeriod > t.maxPeriodGood + 4;
    if (effectiveHeight > t.maxWaveCaution || slot.windSpeed > t.maxWindCaution || periodExtreme) {
      return 'red';
    }
    if (
      effectiveHeight <= t.maxWaveGood &&
      slot.wavePeriod <= t.maxPeriodGood &&
      slot.windSpeed <= t.maxWindGood
    ) {
      return 'green';
    }
    return 'amber';
  }

  // Surfista profile: needs enough swell + manageable size + decent period + clean wind
  const s = config.surfista;
  const tooSmall = effectiveHeight < Math.max(0.4, s.minWaveGood - 0.3);
  const tooBig = effectiveHeight > s.maxWaveGood + 0.9;
  const blownOut = slot.windSpeed > s.maxWindCaution;

  if (tooSmall || tooBig || blownOut) {
    return 'red';
  }

  const goodSize = effectiveHeight >= s.minWaveGood && effectiveHeight <= s.maxWaveGood;
  const goodPeriod = slot.wavePeriod >= s.minPeriodGood;
  const goodWind = slot.windSpeed <= s.maxWindGood;

  if (goodSize && goodPeriod && goodWind) {
    return 'green';
  }

  return 'amber';
}

/**
 * Evaluates a day's traffic light based on playable coastal hours (06:00 - 21:00).
 * - Green: at least 2 green slots during playable hours
 * - Amber: at least 2 non-red slots during playable hours (or 1 green slot)
 * - Red: impracticable conditions across the day
 */
export function evaluateDayStatus(
  day: ForecastDaySummary,
  config: UserProfileConfig,
  spot?: Spot
): TrafficLight {
  const playableSlots = day.slots.filter((s) => s.hour >= 6 && s.hour <= 21);
  const statuses = playableSlots.map((slot) => evaluateSlotStatus(slot, config, spot));

  const greenCount = statuses.filter((s) => s === 'green').length;
  const nonRedCount = statuses.filter((s) => s !== 'red').length;

  if (greenCount >= 2) return 'green';
  if (greenCount >= 1 || nonRedCount >= 3) return 'amber';
  return 'red';
}

export function degToCompass(deg: number): string {
  const dirs = ['N', 'NNE', 'NE', 'ENE', 'E', 'ESE', 'SE', 'SSE', 'S', 'SSW', 'SW', 'WSW', 'W', 'WNW', 'NW', 'NNW'];
  const idx = Math.round((((deg % 360) + 360) % 360) / 22.5) % 16;
  return dirs[idx];
}

export function degToSpanishCompass(deg: number): string {
  const dirs = ['N', 'NNE', 'NE', 'ENE', 'E', 'ESE', 'SE', 'SSE', 'S', 'SSO', 'SO', 'OSO', 'O', 'ONO', 'NO', 'NNO'];
  const idx = Math.round((((deg % 360) + 360) % 360) / 22.5) % 16;
  return dirs[idx];
}

export function getProfileLabel(mode: ProfileMode): string {
  return mode === 'pescador' ? 'Pescador' : 'Surfista';
}

export function getReliabilityMeta(level: ReliabilityLevel): {
  label: string;
  dotClass: string;
  textClass: string;
} {
  switch (level) {
    case 'high':
      return { label: 'Fiabilidad alta', dotClass: 'bg-emerald-400', textClass: 'text-emerald-400' };
    case 'medium':
      return { label: 'Fiabilidad media', dotClass: 'bg-amber-400', textClass: 'text-amber-400' };
    case 'low':
      return { label: 'Fiabilidad baja', dotClass: 'bg-rose-400', textClass: 'text-rose-400' };
  }
}

export function getTrafficLightStyles(status: TrafficLight) {
  switch (status) {
    case 'green':
      return {
        bar: 'bg-emerald-400',
        dot: 'bg-emerald-400',
        badge: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/35',
        activeCard: 'border-emerald-400/80 bg-[#152436] shadow-[0_0_0_1px_rgba(52,211,153,0.35)]',
        label: 'Buena',
      };
    case 'amber':
      return {
        bar: 'bg-amber-400',
        dot: 'bg-amber-400',
        badge: 'bg-amber-500/15 text-amber-300 border-amber-500/35',
        activeCard: 'border-amber-400/80 bg-[#221F2D] shadow-[0_0_0_1px_rgba(251,191,36,0.35)]',
        label: 'Justa',
      };
    case 'red':
      return {
        bar: 'bg-rose-500',
        dot: 'bg-rose-500',
        badge: 'bg-rose-500/15 text-rose-300 border-rose-500/35',
        activeCard: 'border-rose-500/80 bg-[#261829] shadow-[0_0_0_1px_rgba(244,63,94,0.35)]',
        label: 'Impracticable',
      };
  }
}

/** Subtle high-contrast nautical heatmap styles for table cells */
export function getWaveHeatmapStyle(height: number): { bg: string; text: string } {
  if (height < 0.8) return { bg: 'rgba(14, 116, 144, 0.14)', text: 'text-slate-200' };
  if (height < 1.5) return { bg: 'rgba(14, 165, 233, 0.20)', text: 'text-sky-100' };
  if (height < 2.3) return { bg: 'rgba(16, 185, 129, 0.22)', text: 'text-emerald-100' };
  if (height < 3.2) return { bg: 'rgba(245, 158, 11, 0.26)', text: 'text-amber-100' };
  return { bg: 'rgba(244, 63, 94, 0.32)', text: 'text-rose-100' };
}

export function getPeriodHeatmapStyle(period: number): { bg: string; text: string } {
  if (period < 9) return { bg: 'rgba(51, 65, 85, 0.18)', text: 'text-slate-300' };
  if (period < 12) return { bg: 'rgba(14, 165, 233, 0.16)', text: 'text-sky-200' };
  if (period < 14) return { bg: 'rgba(6, 182, 212, 0.24)', text: 'text-cyan-100' };
  return { bg: 'rgba(99, 102, 241, 0.28)', text: 'text-indigo-100' };
}

export function getPowerHeatmapStyle(power: number): { bg: string; text: string } {
  if (power < 8) return { bg: 'rgba(30, 41, 59, 0.28)', text: 'text-slate-300' };
  if (power < 22) return { bg: 'rgba(14, 165, 233, 0.18)', text: 'text-sky-100' };
  if (power < 50) return { bg: 'rgba(245, 158, 11, 0.22)', text: 'text-amber-100' };
  if (power < 95) return { bg: 'rgba(249, 115, 22, 0.28)', text: 'text-orange-100' };
  return { bg: 'rgba(225, 29, 72, 0.34)', text: 'text-rose-100' };
}

export function getWindHeatmapStyle(speed: number): { bg: string; text: string } {
  if (speed < 12) return { bg: 'rgba(16, 185, 129, 0.14)', text: 'text-emerald-200' };
  if (speed < 22) return { bg: 'rgba(56, 189, 248, 0.18)', text: 'text-sky-100' };
  if (speed < 32) return { bg: 'rgba(245, 158, 11, 0.24)', text: 'text-amber-100' };
  if (speed < 44) return { bg: 'rgba(249, 115, 22, 0.30)', text: 'text-orange-100' };
  return { bg: 'rgba(244, 63, 94, 0.36)', text: 'text-rose-100' };
}

export function getPressureHeatmapStyle(pressure: number): { bg: string; text: string } {
  if (pressure <= 1004) return { bg: 'rgba(244, 63, 94, 0.18)', text: 'text-rose-200' };
  if (pressure <= 1012) return { bg: 'rgba(245, 158, 11, 0.14)', text: 'text-amber-100' };
  if (pressure >= 1022) return { bg: 'rgba(16, 185, 129, 0.14)', text: 'text-emerald-100' };
  return { bg: 'rgba(30, 41, 59, 0.22)', text: 'text-slate-200' };
}
