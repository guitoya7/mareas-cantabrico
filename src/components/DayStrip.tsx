import { useEffect, useRef } from 'react';
import type { ForecastDaySummary, TrafficLight } from '../types/forecast';
import { getReliabilityMeta, getTrafficLightStyles } from '../utils/forecastRules';
import { ReliabilitySignalBars, WeatherIcon } from './WeatherVisuals';

interface DayStripItem {
  day: ForecastDaySummary;
  status: TrafficLight;
}

interface DayStripProps {
  items: DayStripItem[];
  activeDayIndex: number;
  onSelectDay: (dayIndex: number) => void;
}

function isFiniteNum(value: number | null | undefined): value is number {
  return typeof value === 'number' && Number.isFinite(value);
}

export function DayStrip({ items, activeDayIndex, onSelectDay }: DayStripProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const cardRefs = useRef<(HTMLButtonElement | null)[]>([]);

  // Keep active day card centered/visible in the top strip when table scrolls
  useEffect(() => {
    const activeEl = cardRefs.current[activeDayIndex];
    const container = containerRef.current;
    if (!activeEl || !container) return;

    const targetLeft =
      activeEl.offsetLeft - container.clientWidth / 2 + activeEl.clientWidth / 2;
    container.scrollTo({
      left: Math.max(0, targetLeft),
      behavior: 'smooth',
    });
  }, [activeDayIndex]);

  return (
    <section aria-label="Resumen de 16 días" className="py-2.5">
      <div className="mb-1.5 flex items-center justify-between gap-2 px-3">
        <span className="text-[10px] font-bold uppercase tracking-wider text-slate-200/90 drop-shadow-xs">
          Ventanas 16 días
        </span>
        <div className="flex items-center gap-2 rounded-full border border-white/10 bg-[#0B1120]/55 px-2 py-0.5 text-[9.5px] font-medium text-slate-300 backdrop-blur-sm">
          <span className="inline-flex items-center gap-1">
            <span className="h-1.5 w-1.5 rounded-full bg-emerald-400" />
            Buena
          </span>
          <span className="inline-flex items-center gap-1">
            <span className="h-1.5 w-1.5 rounded-full bg-amber-400" />
            Justa
          </span>
          <span className="inline-flex items-center gap-1">
            <span className="h-1.5 w-1.5 rounded-full bg-rose-500" />
            Mal
          </span>
        </div>
      </div>

      <div
        ref={containerRef}
        className="no-scrollbar relative flex gap-2 overflow-x-auto px-3 pb-0.5"
      >
        {items.map(({ day, status }, idx) => {
          const isActive = idx === activeDayIndex;
          const tl = getTrafficLightStyles(status);
          const rel = getReliabilityMeta(day.reliability);
          const hasTempMax = isFiniteNum(day.tempMax);
          const hasWeatherInfo = Boolean(day.weatherCode) || hasTempMax;

          return (
            <button
              key={day.dateKey}
              ref={(el) => {
                cardRefs.current[idx] = el;
              }}
              type="button"
              onClick={() => onSelectDay(idx)}
              aria-pressed={isActive}
              className={`group relative flex w-[88px] shrink-0 flex-col overflow-hidden rounded-xl border px-2 pb-2 pt-2.5 text-left shadow-lg shadow-black/25 transition-colors active:scale-[0.97] ${
                isActive
                  ? tl.activeCard
                  : 'border-white/15 bg-[#0B1120]/55 backdrop-blur-md hover:border-white/30'
              }`}
            >
              {/* Top traffic-light indicator bar — strictly for sea state */}
              <span className={`absolute inset-x-0 top-0 h-[3px] ${tl.bar}`} />

              {/* Row 1: Day label + Neutral Reliability Signal Bars */}
              <div className="flex items-center justify-between gap-1">
                <span
                  className={`tnum truncate text-[11px] font-bold leading-none ${
                    isActive ? 'text-white' : 'text-slate-100'
                  }`}
                >
                  {day.shortLabel}
                </span>
                <span
                  title={
                    isFiniteNum(day.confidenceScore)
                      ? `${rel.label} (${Math.round(day.confidenceScore)}%)`
                      : rel.label
                  }
                  aria-label={rel.label}
                  className="shrink-0"
                >
                  <ReliabilitySignalBars level={day.reliability} size="xs" />
                </span>
              </div>

              {/* Row 2: Sky Icon + Max Air Temp (hidden cleanly if unavailable) */}
              {hasWeatherInfo && (
                <div className="mt-1.5 flex items-center justify-between gap-1 rounded-md bg-[#070E1A]/45 px-1.5 py-0.5">
                  <WeatherIcon code={day.weatherCode} isNight={false} className="h-3.5 w-3.5" />
                  {hasTempMax && (
                    <span className="tnum text-[10.5px] font-semibold leading-none text-slate-100">
                      {Math.round(day.tempMax!)}°
                    </span>
                  )}
                </div>
              )}

              {/* Row 3: Max Wave */}
              <div
                className={`${hasWeatherInfo ? 'mt-1.5' : 'mt-2'} flex items-baseline justify-between gap-1`}
              >
                <span className="text-[9px] font-semibold uppercase text-slate-400">Ola</span>
                <span className="tnum whitespace-nowrap text-[12px] font-extrabold leading-none text-sky-300">
                  {day.maxWave.toFixed(1)}
                  <span className="ml-0.5 text-[8.5px] font-medium text-slate-300">m</span>
                </span>
              </div>

              {/* Row 4: Max Wind with full km/h unit */}
              <div className="mt-1 flex items-baseline justify-between gap-1">
                <span className="text-[9px] font-semibold uppercase text-slate-400">Vie</span>
                <span className="tnum whitespace-nowrap text-[11px] font-bold leading-none text-slate-100">
                  {Math.round(day.maxWind)}
                  <span className="ml-0.5 text-[8px] font-medium text-slate-300">km/h</span>
                </span>
              </div>
            </button>
          );
        })}
      </div>
    </section>
  );
}
