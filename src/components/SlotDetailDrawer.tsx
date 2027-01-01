import { useEffect } from 'react';
import {
  CloudRain,
  Compass,
  Droplets,
  Gauge,
  Navigation,
  ShieldCheck,
  Thermometer,
  Waves,
  Wind,
  X,
  Zap,
} from 'lucide-react';
import type {
  ForecastDaySummary,
  ForecastSlot,
  PressureTrend,
  Spot,
  TrafficLight,
  UserProfileConfig,
} from '../types/forecast';
import {
  degToSpanishCompass,
  evaluateSlotStatus,
  getEffectiveWave,
  getProfileLabel,
  getTrafficLightStyles,
} from '../utils/forecastRules';
import { getWeatherLabel, WeatherIcon } from './WeatherVisuals';

interface SlotDetailDrawerProps {
  slot: ForecastSlot | null;
  day: ForecastDaySummary | null;
  spot: Spot;
  profileConfig: UserProfileConfig;
  onClose: () => void;
}

function isFiniteNum(value: number | null | undefined): value is number {
  return typeof value === 'number' && Number.isFinite(value);
}

function formatHourRange(hour: number): string {
  const start = `${String(hour).padStart(2, '0')}:00`;
  const endHour = (hour + 3) % 24;
  const end = `${String(endHour).padStart(2, '0')}:00`;
  return `${start} – ${end}`;
}

function getPressureTrendLabel(trend: PressureTrend): { glyph: string; label: string; color: string } {
  if (trend === 'up') {
    return { glyph: '↑', label: 'Subiendo', color: 'text-emerald-400' };
  }
  if (trend === 'down') {
    return { glyph: '↓', label: 'Bajando', color: 'text-rose-400' };
  }
  return { glyph: '→', label: 'Estable', color: 'text-slate-400' };
}

function buildSlotStatusReason(
  slot: ForecastSlot,
  effectiveHeight: number,
  status: TrafficLight,
  config: UserProfileConfig
): string {
  const profileLabel = getProfileLabel(config.activeProfile);

  if (config.activeProfile === 'pescador') {
    const t = config.pescador;
    if (status === 'green') {
      return `${profileLabel}: ola ef. ≤ ${t.maxWaveGood.toFixed(1)} m, periodo ≤ ${t.maxPeriodGood} s y viento ≤ ${t.maxWindGood} km/h.`;
    }
    if (status === 'red') {
      const reasons: string[] = [];
      if (effectiveHeight > t.maxWaveCaution) {
        reasons.push(`ola ef. ${effectiveHeight.toFixed(1)} m > ${t.maxWaveCaution.toFixed(1)} m`);
      }
      if (slot.windSpeed > t.maxWindCaution) {
        reasons.push(`viento ${slot.windSpeed} > ${t.maxWindCaution} km/h`);
      }
      if (slot.wavePeriod > t.maxPeriodGood + 4) {
        reasons.push(`periodo ${slot.wavePeriod} s > ${t.maxPeriodGood + 4} s`);
      }
      return `${profileLabel}: ${reasons.join(' · ')}.`;
    }
    const reasons: string[] = [];
    if (effectiveHeight > t.maxWaveGood) {
      reasons.push(`ola ef. ${effectiveHeight.toFixed(1)} m > ${t.maxWaveGood.toFixed(1)} m`);
    }
    if (slot.wavePeriod > t.maxPeriodGood) {
      reasons.push(`periodo ${slot.wavePeriod} s > ${t.maxPeriodGood} s`);
    }
    if (slot.windSpeed > t.maxWindGood) {
      reasons.push(`viento ${slot.windSpeed} > ${t.maxWindGood} km/h`);
    }
    return `${profileLabel}: ${reasons.join(' · ')}.`;
  }

  const s = config.surfista;
  if (status === 'green') {
    return `${profileLabel}: ola ${s.minWaveGood.toFixed(1)}–${s.maxWaveGood.toFixed(1)} m, periodo ≥ ${s.minPeriodGood} s y viento ≤ ${s.maxWindGood} km/h.`;
  }
  if (status === 'red') {
    const minPlayable = Math.max(0.4, s.minWaveGood - 0.3);
    const maxPlayable = s.maxWaveGood + 0.9;
    const reasons: string[] = [];
    if (effectiveHeight < minPlayable) {
      reasons.push(`ola ef. muy pequeña (< ${minPlayable.toFixed(1)} m)`);
    }
    if (effectiveHeight > maxPlayable) {
      reasons.push(`ola ef. pasada (> ${maxPlayable.toFixed(1)} m)`);
    }
    if (slot.windSpeed > s.maxWindCaution) {
      reasons.push(`viento fuerte (${slot.windSpeed} > ${s.maxWindCaution} km/h)`);
    }
    return `${profileLabel}: ${reasons.join(' · ')}.`;
  }

  const reasons: string[] = [];
  if (effectiveHeight < s.minWaveGood) {
    reasons.push(`ola ef. < ${s.minWaveGood.toFixed(1)} m`);
  } else if (effectiveHeight > s.maxWaveGood) {
    reasons.push(`ola ef. > ${s.maxWaveGood.toFixed(1)} m`);
  }
  if (slot.wavePeriod < s.minPeriodGood) {
    reasons.push(`periodo ${slot.wavePeriod} s < ${s.minPeriodGood} s`);
  }
  if (slot.windSpeed > s.maxWindGood) {
    reasons.push(`viento ${slot.windSpeed} > ${s.maxWindGood} km/h`);
  }
  return `${profileLabel}: ${reasons.join(' · ')}.`;
}

export function SlotDetailDrawer({
  slot,
  day,
  spot,
  profileConfig,
  onClose,
}: SlotDetailDrawerProps) {
  useEffect(() => {
    if (!slot) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    document.addEventListener('keydown', handleKeyDown);
    return () => document.removeEventListener('keydown', handleKeyDown);
  }, [slot, onClose]);

  if (!slot) return null;

  const status = evaluateSlotStatus(slot, profileConfig, spot);
  const tl = getTrafficLightStyles(status);
  const { effectiveHeight, isSheltered } = getEffectiveWave(
    slot.waveHeight,
    slot.waveDirection,
    spot
  );
  const waveDir = degToSpanishCompass(slot.waveDirection);
  const windDir = degToSpanishCompass(slot.windDirection);
  const pressureTrend = getPressureTrendLabel(slot.pressureTrend);
  const statusReason = buildSlotStatusReason(slot, effectiveHeight, status, profileConfig);

  const hasAirTemp = isFiniteNum(slot.airTemp);
  const hasWeatherCode = Boolean(slot.weatherCode);
  const hasRain = isFiniteNum(slot.precipitationMm) && slot.precipitationMm > 0.2;
  const hasCloudCover = isFiniteNum(slot.cloudCover);
  const showCoastalWeatherCard = hasAirTemp || hasWeatherCode || hasRain;

  const hasPrimarySwell = isFiniteNum(slot.swellHeight);
  const hasSecondarySwell =
    isFiniteNum(slot.secondarySwellHeight) && slot.secondarySwellHeight > 0.1;
  const hasWindWave = isFiniteNum(slot.windWaveHeight);
  const showSwellBlock = hasPrimarySwell || hasWindWave;

  const hasWaterTemp = isFiniteNum(slot.waterTemp);
  const hasCurrentSpeed = isFiniteNum(slot.currentSpeed);
  const showOceanPhysicsBlock = hasWaterTemp || hasCurrentSpeed;

  const statusReasonTone =
    status === 'green'
      ? 'border-emerald-500/25 bg-emerald-500/10 text-emerald-200'
      : status === 'amber'
        ? 'border-amber-500/25 bg-amber-500/10 text-amber-200'
        : 'border-rose-500/25 bg-rose-500/10 text-rose-200';

  return (
    <div
      className="fixed inset-0 z-50 flex items-end justify-center bg-black/70 backdrop-blur-xs"
      onClick={onClose}
      role="dialog"
      aria-modal="true"
      aria-label={`Detalle horario ${day?.fullLabel ?? slot.dateKey} ${formatHourRange(slot.hour)}`}
    >
      <div
        className="max-h-[82vh] w-full max-w-md overflow-y-auto rounded-t-2xl border-x border-t border-slate-800/90 bg-[#131C31] px-4 pb-6 pt-3 shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Drag handle */}
        <div className="mx-auto mb-3 h-1 w-10 rounded-full bg-slate-600" />

        {/* Header */}
        <div className="mb-3 flex items-start justify-between gap-2">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-1.5">
              <h2 className="truncate text-[15px] font-bold text-slate-50">
                {day?.fullLabel ?? slot.dateKey}
              </h2>
              <span
                className={`shrink-0 rounded-full border px-2 py-0.5 text-[10px] font-bold leading-none ${tl.badge}`}
              >
                {tl.label}
              </span>
            </div>
            <div className="mt-1 flex flex-wrap items-center gap-2 text-[11px] text-slate-400">
              <span className="tnum font-semibold text-slate-200">
                {formatHourRange(slot.hour)}
              </span>
              <span className="inline-flex items-center gap-1 rounded-md border border-slate-800 bg-[#0B1120] px-1.5 py-0.5 text-[10px] font-medium text-slate-300">
                <WeatherIcon code={slot.weatherCode} isNight={slot.isNight} className="h-3 w-3" />
                {getWeatherLabel(slot.weatherCode, slot.isNight)}
              </span>
              <span className="truncate text-[10.5px] text-slate-400">{spot.name}</span>
            </div>
          </div>

          <button
            type="button"
            onClick={onClose}
            className="shrink-0 rounded-lg border border-slate-800 bg-[#0B1120] p-1.5 text-slate-300 hover:text-white"
            aria-label="Cerrar detalle horario"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {/* Bloque 1 — Resumen de condiciones (siempre visible) */}
        <div className="space-y-2.5">
          {/* Coastal Weather card inside Bloque 1 (shown when available) */}
          {showCoastalWeatherCard && (
            <div className="flex items-center justify-between gap-2 rounded-xl border border-slate-800/80 bg-[#0B1120] px-3 py-2.5">
              <div className="flex min-w-0 items-center gap-2">
                <WeatherIcon
                  code={slot.weatherCode}
                  isNight={slot.isNight}
                  className="h-5 w-5"
                />
                <div className="min-w-0">
                  <div className="truncate text-[12px] font-bold text-slate-100">
                    {getWeatherLabel(slot.weatherCode, slot.isNight)}
                  </div>
                  {hasCloudCover && (
                    <div className="tnum text-[10px] text-slate-400">
                      Nubosidad {Math.round(slot.cloudCover!)}%
                    </div>
                  )}
                </div>
              </div>

              <div className="flex shrink-0 items-center gap-2">
                {hasRain && (
                  <span className="tnum inline-flex items-center gap-1 rounded-md bg-sky-500/15 px-2 py-0.5 text-[11px] font-semibold text-sky-300">
                    <CloudRain className="h-3.5 w-3.5 text-sky-400" />
                    {slot.precipitationMm!.toFixed(1)} mm
                  </span>
                )}
                {hasAirTemp && (
                  <span className="tnum text-[15px] font-extrabold text-slate-100">
                    {slot.airTemp!.toFixed(1)}
                    <span className="ml-0.5 text-[10.5px] font-medium text-slate-400">°C</span>
                  </span>
                )}
              </div>
            </div>
          )}

          {/* Open-ocean vs Effective Wave card */}
          <div className="rounded-xl border border-slate-800/80 bg-[#0B1120] p-3">
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-1.5 text-[10.5px] font-semibold uppercase tracking-wider text-slate-400">
                <Waves className="h-3.5 w-3.5 text-sky-400" />
                Oleaje en spot
              </span>
              {isSheltered && (
                <span className="inline-flex items-center gap-1 rounded-md border border-emerald-500/30 bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-300">
                  <ShieldCheck className="h-3 w-3" />
                  Abrigo activo
                </span>
              )}
            </div>

            <div className="mt-2 grid grid-cols-2 gap-2">
              <div className="rounded-lg border border-slate-800/80 bg-[#131C31]/65 px-2.5 py-2">
                <div className="text-[10px] text-slate-400">Ola efectiva</div>
                <div className="tnum mt-0.5 flex items-baseline gap-1">
                  <span className="text-[18px] font-extrabold leading-none text-sky-300">
                    {effectiveHeight.toFixed(1)}
                  </span>
                  <span className="text-[11px] font-semibold text-slate-400">m</span>
                </div>
              </div>

              <div className="rounded-lg border border-slate-800/80 bg-[#131C31]/65 px-2.5 py-2">
                <div className="text-[10px] text-slate-400">Mar abierto</div>
                <div className="tnum mt-0.5 flex items-baseline justify-between gap-1">
                  <div>
                    <span className="text-[18px] font-extrabold leading-none text-slate-100">
                      {slot.waveHeight.toFixed(1)}
                    </span>
                    <span className="ml-1 text-[11px] font-semibold text-slate-400">m</span>
                  </div>
                  <span className="inline-flex items-center gap-0.5 text-[11px] font-bold text-sky-300">
                    <Compass className="h-3 w-3" />
                    {waveDir}
                  </span>
                </div>
              </div>
            </div>
          </div>

          {/* Core metrics grid */}
          <div className="grid grid-cols-2 gap-2">
            <div className="rounded-xl border border-slate-800/80 bg-[#0B1120] px-3 py-2">
              <div className="flex items-center gap-1 text-[10px] text-slate-400">
                <Waves className="h-3 w-3 text-cyan-400" />
                <span>Periodo · Potencia</span>
              </div>
              <div className="tnum mt-1 flex items-baseline gap-1.5 text-[13px] font-bold text-slate-100">
                <span>{slot.wavePeriod} s</span>
                <span className="text-slate-600">·</span>
                <span className="inline-flex items-center gap-0.5 text-amber-300">
                  <Zap className="h-3 w-3" />
                  {slot.wavePower} <span className="text-[10px] font-medium text-slate-400">kW/m</span>
                </span>
              </div>
            </div>

            <div className="rounded-xl border border-slate-800/80 bg-[#0B1120] px-3 py-2">
              <div className="flex items-center gap-1 text-[10px] text-slate-400">
                <Wind className="h-3 w-3 text-amber-300" />
                <span>Viento / rachas</span>
              </div>
              <div className="tnum mt-1 flex items-baseline justify-between gap-1">
                <span className="text-[13px] font-bold text-slate-100">
                  {slot.windSpeed}
                  <span className="text-[11px] font-medium text-slate-400">/{slot.windGust}</span>
                  <span className="ml-0.5 text-[10px] font-medium text-slate-400">km/h</span>
                </span>
                <span className="text-[11px] font-bold text-amber-300">{windDir}</span>
              </div>
            </div>

            <div className="rounded-xl border border-slate-800/80 bg-[#0B1120] px-3 py-2">
              <div className="flex items-center gap-1 text-[10px] text-slate-400">
                <Gauge className="h-3 w-3 text-indigo-300" />
                <span>Presión</span>
              </div>
              <div className="tnum mt-1 flex items-baseline justify-between gap-1">
                <span className="text-[13px] font-bold text-slate-100">
                  {slot.pressure}
                  <span className="ml-0.5 text-[10px] font-medium text-slate-400">hPa</span>
                </span>
                <span className={`text-[10.5px] font-semibold ${pressureTrend.color}`}>
                  {pressureTrend.glyph} {pressureTrend.label}
                </span>
              </div>
            </div>

            <div className="rounded-xl border border-slate-800/80 bg-[#0B1120] px-3 py-2">
              <div className="flex items-center gap-1 text-[10px] text-slate-400">
                <Droplets className="h-3 w-3 text-sky-400" />
                <span>Marea</span>
              </div>
              <div className="tnum mt-1 text-[13px] font-bold text-slate-100">
                {slot.tideHeight.toFixed(2)}
                <span className="ml-0.5 text-[10px] font-medium text-slate-400">m</span>
              </div>
            </div>
          </div>

          {/* 1-line traffic-light explanation */}
          <div
            className={`tnum rounded-xl border px-3 py-2 text-[11px] font-medium leading-snug ${statusReasonTone}`}
          >
            {statusReason}
          </div>
        </div>

        {/* Bloque 2 — Desglose de oleaje (solo si existe swellHeight o windWaveHeight) */}
        {showSwellBlock && (
          <div className="mt-3.5">
            <div className="mb-1.5 text-[10px] font-semibold uppercase tracking-wider text-slate-400">
              Desglose de oleaje
            </div>
            <div className="divide-y divide-slate-800/80 rounded-xl border border-slate-800/80 bg-[#0B1120]">
              {hasPrimarySwell && (
                <div className="flex items-center justify-between gap-2 px-3 py-2 text-[11.5px]">
                  <span className="font-medium text-slate-300">Swell primario</span>
                  <span className="tnum font-bold text-sky-200">
                    {slot.swellHeight!.toFixed(1)} m
                    {isFiniteNum(slot.swellPeriod) ? ` · ${Math.round(slot.swellPeriod)} s` : ''}
                    {isFiniteNum(slot.swellDirection)
                      ? ` · ${degToSpanishCompass(slot.swellDirection)}`
                      : ''}
                  </span>
                </div>
              )}

              {hasSecondarySwell && (
                <div className="flex items-center justify-between gap-2 px-3 py-2 text-[11.5px]">
                  <span className="font-medium text-slate-300">Swell secundario</span>
                  <span className="tnum font-bold text-cyan-200">
                    {slot.secondarySwellHeight!.toFixed(1)} m
                    {isFiniteNum(slot.secondarySwellPeriod)
                      ? ` · ${Math.round(slot.secondarySwellPeriod)} s`
                      : ''}
                    {isFiniteNum(slot.secondarySwellDirection)
                      ? ` · ${degToSpanishCompass(slot.secondarySwellDirection)}`
                      : ''}
                  </span>
                </div>
              )}

              {hasWindWave && (
                <div className="flex items-center justify-between gap-2 px-3 py-2 text-[11.5px]">
                  <span className="font-medium text-slate-300">Mar de viento</span>
                  <span className="tnum font-bold text-amber-200">
                    {slot.windWaveHeight!.toFixed(1)} m
                    {isFiniteNum(slot.windWavePeriod)
                      ? ` · ${Math.round(slot.windWavePeriod)} s`
                      : ''}
                  </span>
                </div>
              )}
            </div>
          </div>
        )}

        {/* Bloque 3 — Física oceánica (solo si existe waterTemp o currentSpeed) */}
        {showOceanPhysicsBlock && (
          <div className="mt-3.5">
            <div className="mb-1.5 text-[10px] font-semibold uppercase tracking-wider text-slate-400">
              Física oceánica
            </div>
            <div
              className={`grid gap-2 ${hasWaterTemp && hasCurrentSpeed ? 'grid-cols-2' : 'grid-cols-1'}`}
            >
              {hasWaterTemp && (
                <div className="rounded-xl border border-slate-800/80 bg-[#0B1120] px-3 py-2">
                  <div className="flex items-center gap-1 text-[10px] text-slate-400">
                    <Thermometer className="h-3 w-3 text-cyan-400" />
                    <span>Temp. agua</span>
                  </div>
                  <div className="tnum mt-1 text-[13.5px] font-bold text-cyan-200">
                    {slot.waterTemp!.toFixed(1)}
                    <span className="ml-0.5 text-[10.5px] font-medium text-slate-400">°C</span>
                  </div>
                </div>
              )}

              {hasCurrentSpeed && (
                <div className="rounded-xl border border-slate-800/80 bg-[#0B1120] px-3 py-2">
                  <div className="flex items-center gap-1 text-[10px] text-slate-400">
                    <Navigation className="h-3 w-3 text-indigo-300" />
                    <span>Corriente</span>
                  </div>
                  <div className="tnum mt-1 flex items-baseline justify-between gap-1">
                    <span className="text-[13.5px] font-bold text-indigo-200">
                      {(slot.currentSpeed! * 1.94384).toFixed(1)}
                      <span className="ml-0.5 text-[10.5px] font-medium text-slate-400">kt</span>
                    </span>
                    {isFiniteNum(slot.currentDirection) && (
                      <span className="text-[11px] font-bold text-indigo-300">
                        {degToSpanishCompass(slot.currentDirection)}
                      </span>
                    )}
                  </div>
                </div>
              )}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
