import { useEffect, useRef } from 'react';
import type { ForecastDaySummary, TrafficLight } from '../types/forecast';
import { getReliabilityMeta, getTrafficLightStyles } from '../utils/forecastRules';

interface DayStripItem {
  day: ForecastDaySummary;
  status: TrafficLight;
}

interface DayStripProps {
  items: DayStripItem[];
  activeDayIndex: number;
  onSelectDay: (dayIndex: number) => void;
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
    <section
      aria-label="Resumen de 16 días"
      className="border-b border-[#1E293B] bg-[#0B1120] py-2.5"
    >
      <div className="mb-1.5 flex items-center justify-between px-3">
        <span className="text-[10px] font-bold uppercase tracking-wider text-slate-400">
          Ventanas 16 días
        </span>
        <div className="flex items-center gap-2.5 text-[10px] font-medium text-slate-400">
          <span className="inline-flex items-center gap-1">
            <span className="h-1.5 w-1.5 rounded-full bg-emerald-400" />
            Alta
          </span>
          <span className="inline-flex items-center gap-1">
            <span className="h-1.5 w-1.5 rounded-full bg-amber-400" />
            Media
          </span>
          <span className="inline-flex items-center gap-1">
            <span className="h-1.5 w-1.5 rounded-full bg-rose-400" />
            Baja
          </span>
          <span className="text-slate-500">· Fiab.</span>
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

          return (
            <button
              key={day.dateKey}
              ref={(el) => {
                cardRefs.current[idx] = el;
              }}
              type="button"
              onClick={() => onSelectDay(idx)}
              className={`group relative flex w-[76px] shrink-0 flex-col overflow-hidden rounded-xl border p-2 text-left transition-all active:scale-[0.97] ${
                isActive
                  ? tl.activeCard
                  : 'border-[#1E293B] bg-[#131C31] hover:border-slate-600'
              }`}
            >
              {/* Top traffic-light indicator bar */}
              <span className={`absolute inset-x-0 top-0 h-[3px] ${tl.bar}`} />

              {/* Row 1: Day label + Reliability dot */}
              <div className="mt-0.5 flex items-center justify-between gap-1">
                <span
                  className={`tnum text-[11px] font-bold leading-none ${
                    isActive ? 'text-white' : 'text-slate-200'
                  }`}
                >
                  {day.shortLabel}
                </span>
                <span
                  title={rel.label}
                  aria-label={rel.label}
                  className={`h-2 w-2 shrink-0 rounded-full ring-2 ring-[#0B1120] ${rel.dotClass}`}
                />
              </div>

              {/* Row 2: Max Wave */}
              <div className="mt-2 flex items-baseline justify-between">
                <span className="text-[9px] font-semibold uppercase text-slate-400">Ola</span>
                <span className="tnum text-[12px] font-extrabold leading-none text-sky-300">
                  {day.maxWave.toFixed(1)}
                  <span className="ml-0.5 text-[9px] font-semibold text-slate-400">m</span>
                </span>
              </div>

              {/* Row 3: Max Wind */}
              <div className="mt-1 flex items-baseline justify-between">
                <span className="text-[9px] font-semibold uppercase text-slate-400">Vie</span>
                <span className="tnum text-[11px] font-bold leading-none text-slate-200">
                  {Math.round(day.maxWind)}
                  <span className="ml-0.5 text-[9px] font-medium text-slate-400">k</span>
                </span>
              </div>
            </button>
          );
        })}
      </div>
    </section>
  );
}
