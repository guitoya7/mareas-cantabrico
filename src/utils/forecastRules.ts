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
        activeCard:
          'border-emerald-400/80 bg-[#0F242E]/80 backdrop-blur-md shadow-[0_0_0_1px_rgba(52,211,153,0.35)]',
        label: 'Buena',
      };
    case 'amber':
      return {
        bar: 'bg-amber-400',
        dot: 'bg-amber-400',
        badge: 'bg-amber-500/15 text-amber-300 border-amber-500/35',
        activeCard:
          'border-amber-400/80 bg-[#221D2B]/80 backdrop-blur-md shadow-[0_0_0_1px_rgba(251,191,36,0.35)]',
        label: 'Justa',
      };
    case 'red':
      return {
        bar: 'bg-rose-500',
        dot: 'bg-rose-500',
        badge: 'bg-rose-500/15 text-rose-300 border-rose-500/35',
        activeCard:
          'border-rose-500/80 bg-[#261626]/80 backdrop-blur-md shadow-[0_0_0_1px_rgba(244,63,94,0.35)]',
        label: 'Impracticable',
      };
  }
}

/** Clean nautical numeric & thin top-bar accent styles (neutral dark cell backgrounds) */
export function getWaveHeatmapStyle(height: number): { bg: string; text: string; bar: string } {
  if (height < 0.8) return { bg: 'transparent', text: 'text-slate-300', bar: 'bg-slate-600/50' };
  if (height < 1.5) return { bg: 'transparent', text: 'text-sky-300', bar: 'bg-sky-400/80' };
  if (height < 2.3) return { bg: 'transparent', text: 'text-emerald-300', bar: 'bg-emerald-400/80' };
  if (height < 3.2) return { bg: 'transparent', text: 'text-amber-300', bar: 'bg-amber-400/85' };
  return { bg: 'transparent', text: 'text-rose-400', bar: 'bg-rose-500/90' };
}

export function getPeriodHeatmapStyle(period: number): { bg: string; text: string; bar: string } {
  if (period < 9) return { bg: 'transparent', text: 'text-slate-400', bar: 'bg-slate-700/50' };
  if (period < 12) return { bg: 'transparent', text: 'text-sky-300', bar: 'bg-sky-400/70' };
  if (period < 14) return { bg: 'transparent', text: 'text-cyan-300', bar: 'bg-cyan-400/80' };
  return { bg: 'transparent', text: 'text-indigo-300', bar: 'bg-indigo-400/85' };
}

export function getPowerHeatmapStyle(power: number): { bg: string; text: string; bar: string } {
  if (power < 8) return { bg: 'transparent', text: 'text-slate-400', bar: 'bg-slate-700/50' };
  if (power < 22) return { bg: 'transparent', text: 'text-sky-300', bar: 'bg-sky-400/70' };
  if (power < 50) return { bg: 'transparent', text: 'text-amber-300', bar: 'bg-amber-400/80' };
  if (power < 95) return { bg: 'transparent', text: 'text-orange-300', bar: 'bg-orange-400/85' };
  return { bg: 'transparent', text: 'text-rose-400', bar: 'bg-rose-500/90' };
}

export function getWindHeatmapStyle(speed: number): { bg: string; text: string; bar: string } {
  if (speed < 12) return { bg: 'transparent', text: 'text-emerald-300', bar: 'bg-emerald-400/75' };
  if (speed < 22) return { bg: 'transparent', text: 'text-sky-300', bar: 'bg-sky-400/75' };
  if (speed < 32) return { bg: 'transparent', text: 'text-amber-300', bar: 'bg-amber-400/85' };
  if (speed < 44) return { bg: 'transparent', text: 'text-orange-300', bar: 'bg-orange-400/90' };
  return { bg: 'transparent', text: 'text-rose-400', bar: 'bg-rose-500/95' };
}

export function getPressureHeatmapStyle(pressure: number): { bg: string; text: string; bar: string } {
  if (pressure <= 1004) return { bg: 'transparent', text: 'text-rose-300', bar: 'bg-rose-500/70' };
  if (pressure <= 1012) return { bg: 'transparent', text: 'text-amber-200', bar: 'bg-amber-400/65' };
  if (pressure >= 1022) return { bg: 'transparent', text: 'text-emerald-300', bar: 'bg-emerald-400/65' };
  return { bg: 'transparent', text: 'text-slate-200', bar: 'bg-slate-700/45' };
}
