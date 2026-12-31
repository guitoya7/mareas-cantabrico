import { useEffect } from 'react';
import { Activity, Layers, Waves, Wind, X } from 'lucide-react';
import type {
  ForecastDataSource,
  ForecastDaySummary,
  ForecastProvider,
} from '../types/forecast';
import { getReliabilityMeta } from '../utils/forecastRules';

interface ReliabilityPopoverProps {
  open: boolean;
  onClose: () => void;
  day: ForecastDaySummary;
  sourcesUsed?: string[];
  provider?: ForecastProvider;
  dataSource: ForecastDataSource;
}

function isFiniteNum(value: number | null | undefined): value is number {
  return typeof value === 'number' && Number.isFinite(value);
}

export function ReliabilityPopover({
  open,
  onClose,
  day,
  sourcesUsed,
  provider,
  dataSource,
}: ReliabilityPopoverProps) {
  useEffect(() => {
    if (!open) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    document.addEventListener('keydown', handleKeyDown);
    return () => document.removeEventListener('keydown', handleKeyDown);
  }, [open, onClose]);

  if (!open) return null;

  const relMeta = getReliabilityMeta(day.reliability);
  const hasConfidenceScore = isFiniteNum(day.confidenceScore);
  const spread = day.modelSpread;
  const hasModelsCount = isFiniteNum(spread?.modelsCount);
  const hasWindSpread = isFiniteNum(spread?.windSpreadKmh);
  const hasWaveSpread = isFiniteNum(spread?.waveSpreadM);
  const hasSpreadDetails = hasModelsCount || hasWindSpread || hasWaveSpread;

  const activeSources =
    sourcesUsed && sourcesUsed.length > 0
      ? sourcesUsed
      : provider === 'open-meteo'
        ? ['Open-Meteo ECMWF', 'Open-Meteo GFS', 'Open-Meteo Marine']
        : dataSource === 'offline-cache'
          ? ['Caché local offline']
          : ['Estimación local offline'];

  const fallbackDetailText =
    provider === 'open-meteo'
      ? 'Calculada según el consenso de viento entre los modelos ECMWF y GFS.'
      : dataSource === 'offline-cache'
        ? 'Calculada a partir de los últimos datos guardados en caché local.'
        : 'Estimación orientativa basada en el horizonte temporal (modo offline).';

  const badgeTone =
    day.reliability === 'high'
      ? 'border-emerald-500/35 bg-emerald-500/15 text-emerald-300'
      : day.reliability === 'medium'
        ? 'border-amber-500/35 bg-amber-500/15 text-amber-300'
        : 'border-rose-500/35 bg-rose-500/15 text-rose-300';

  return (
    <div
      className="fixed inset-0 z-50 flex items-end justify-center bg-black/70 backdrop-blur-xs sm:items-center"
      onClick={onClose}
      role="dialog"
      aria-modal="true"
      aria-label={`Detalle de fiabilidad para ${day.fullLabel}`}
    >
      <div
        className="w-full max-w-md rounded-t-2xl border border-[#1E293B] bg-[#131C31] px-4 pb-5 pt-3 shadow-2xl sm:rounded-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="mx-auto mb-3 h-1 w-10 rounded-full bg-slate-600 sm:hidden" />

        {/* Header */}
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <div className="flex items-center gap-1.5">
              <Activity className="h-4 w-4 shrink-0 text-sky-400" />
              <h2 className="truncate text-[14px] font-bold text-slate-50">
                Fiabilidad · {day.fullLabel}
              </h2>
            </div>
            <p className="mt-0.5 text-[11px] leading-snug text-slate-400">
              Mide el grado de acuerdo entre los modelos meteorológicos para este día.
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="shrink-0 rounded-lg border border-[#1E293B] bg-[#0B1120] p-1.5 text-slate-300 hover:text-white"
            aria-label="Cerrar detalle de fiabilidad"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {/* Reliability Traffic Light + Score */}
        <div className="mt-3 flex items-center justify-between gap-2 rounded-xl border border-[#1E293B] bg-[#0B1120] px-3 py-2.5">
          <div className="flex items-center gap-2">
            <span className={`h-2.5 w-2.5 rounded-full ${relMeta.dotClass}`} />
            <span className={`text-[13px] font-bold ${relMeta.textClass}`}>{relMeta.label}</span>
          </div>
          {hasConfidenceScore && (
            <span
              className={`tnum rounded-full border px-2.5 py-0.5 text-[12px] font-extrabold leading-tight ${badgeTone}`}
            >
              {Math.round(day.confidenceScore!)}%
            </span>
          )}
        </div>

        {/* Model Spread Metrics or Clean Fallback */}
        <div className="mt-3">
          <div className="mb-1.5 text-[10px] font-semibold uppercase tracking-wider text-slate-400">
            Coincidencia entre modelos
          </div>

          {hasSpreadDetails ? (
            <div className="grid grid-cols-3 gap-2">
              <div className="rounded-xl border border-[#1E293B] bg-[#0B1120] px-2.5 py-2">
                <div className="flex items-center gap-1 text-[10px] text-slate-400">
                  <Layers className="h-3 w-3 text-sky-400" />
                  <span>Modelos</span>
                </div>
                <div className="tnum mt-1 text-[14px] font-bold text-slate-100">
                  {hasModelsCount ? Math.round(spread!.modelsCount!) : '—'}
                </div>
              </div>

              <div className="rounded-xl border border-[#1E293B] bg-[#0B1120] px-2.5 py-2">
                <div className="flex items-center gap-1 text-[10px] text-slate-400">
                  <Wind className="h-3 w-3 text-cyan-400" />
                  <span>Viento</span>
                </div>
                <div className="tnum mt-1 text-[14px] font-bold text-slate-100">
                  {hasWindSpread ? `±${spread!.windSpreadKmh!.toFixed(1)}` : '—'}
                  {hasWindSpread && (
                    <span className="ml-0.5 text-[10px] font-medium text-slate-400">km/h</span>
                  )}
                </div>
              </div>

              <div className="rounded-xl border border-[#1E293B] bg-[#0B1120] px-2.5 py-2">
                <div className="flex items-center gap-1 text-[10px] text-slate-400">
                  <Waves className="h-3 w-3 text-indigo-400" />
                  <span>Ola</span>
                </div>
                <div className="tnum mt-1 text-[14px] font-bold text-slate-100">
                  {hasWaveSpread ? `±${spread!.waveSpreadM!.toFixed(2)}` : '—'}
                  {hasWaveSpread && (
                    <span className="ml-0.5 text-[10px] font-medium text-slate-400">m</span>
                  )}
                </div>
              </div>
            </div>
          ) : (
            <div className="rounded-xl border border-[#1E293B] bg-[#0B1120] px-3 py-2.5 text-[11px] leading-snug text-slate-300">
              {fallbackDetailText}
            </div>
          )}
        </div>

        {/* Active Sources */}
        <div className="mt-3">
          <div className="mb-1.5 text-[10px] font-semibold uppercase tracking-wider text-slate-400">
            Fuentes activas
          </div>
          <div className="flex flex-wrap gap-1.5">
            {activeSources.map((src) => (
              <span
                key={src}
                className="rounded-md border border-[#1E293B] bg-[#0B1120] px-2 py-0.5 text-[10.5px] font-medium text-sky-200"
              >
                {src}
              </span>
            ))}
          </div>
        </div>
      </div>
    </div>
  );
}
