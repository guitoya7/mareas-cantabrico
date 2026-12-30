import { useEffect } from 'react';
import { Clock, Compass, ShieldCheck, X } from 'lucide-react';
import type { SpotId, UserProfileConfig } from '../types/forecast';
import { getProfileLabel, getTrafficLightStyles } from '../utils/forecastRules';
import type { SpotRecommendation } from '../utils/spotAdvisor';

interface BestSpotModalProps {
  open: boolean;
  onClose: () => void;
  recommendations: SpotRecommendation[];
  isLoadingAll: boolean;
  activeSpotId: SpotId;
  profileConfig: UserProfileConfig;
  onSelectSpot: (spotId: SpotId) => void;
}

export function BestSpotModal({
  open,
  onClose,
  recommendations,
  isLoadingAll,
  activeSpotId,
  profileConfig,
  onSelectSpot,
}: BestSpotModalProps) {
  useEffect(() => {
    if (!open) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    document.addEventListener('keydown', handleKeyDown);
    return () => document.removeEventListener('keydown', handleKeyDown);
  }, [open, onClose]);

  if (!open) return null;

  return (
    <div
      className="fixed inset-0 z-50 flex items-end justify-center bg-black/70 backdrop-blur-xs"
      onClick={onClose}
      role="dialog"
      aria-modal="true"
      aria-label="Mejor spot hoy: ranking de próximas 24 horas"
    >
      <div
        className="w-full max-w-md rounded-t-2xl border-t border-x border-[#1E293B] bg-[#131C31] px-4 pb-6 pt-3 shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Drag handle */}
        <div className="mx-auto mb-3 h-1 w-10 rounded-full bg-slate-600" />

        {/* Header */}
        <div className="mb-3 flex items-start justify-between gap-2">
          <div>
            <div className="flex items-center gap-1.5">
              <Compass className="h-4 w-4 text-sky-400" />
              <h2 className="text-[15px] font-bold text-slate-50">¿Dónde voy hoy?</h2>
            </div>
            <p className="mt-0.5 text-[11px] text-slate-400">
              Top 3 próximas 24 h · Perfil{' '}
              <span className="font-semibold text-sky-300">
                {getProfileLabel(profileConfig.activeProfile)}
              </span>
              {isLoadingAll ? ' · Sincronizando spots…' : ''}
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg border border-[#1E293B] bg-[#0B1120] p-1.5 text-slate-300 hover:text-white"
            aria-label="Cerrar recomendación"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {/* Top 3 Spot Cards */}
        <div className="space-y-2.5">
          {recommendations.map((rec) => {
            const tl = getTrafficLightStyles(rec.status);
            const isCurrent = rec.spot.id === activeSpotId;
            const rankColors =
              rec.rank === 1
                ? 'bg-emerald-500/20 text-emerald-300 border-emerald-400/40'
                : rec.rank === 2
                  ? 'bg-sky-500/20 text-sky-300 border-sky-400/40'
                  : 'bg-slate-700/40 text-slate-300 border-slate-600/50';

            return (
              <button
                key={rec.spot.id}
                type="button"
                onClick={() => {
                  onSelectSpot(rec.spot.id);
                  onClose();
                }}
                className={`w-full rounded-xl border p-3 text-left transition-all hover:border-sky-400/60 active:scale-[0.99] ${
                  rec.rank === 1
                    ? 'border-emerald-500/40 bg-[#0D1A2B]'
                    : 'border-[#1E293B] bg-[#0B1120]/90'
                }`}
              >
                <div className="flex items-start justify-between gap-2">
                  <div className="flex min-w-0 items-center gap-2">
                    <span
                      className={`tnum flex h-6 w-6 shrink-0 items-center justify-center rounded-lg border text-[11px] font-extrabold ${rankColors}`}
                    >
                      #{rec.rank}
                    </span>
                    <div className="min-w-0">
                      <div className="flex items-center gap-1.5">
                        <span className="truncate text-[13.5px] font-bold text-slate-50">
                          {rec.spot.name}
                        </span>
                        {isCurrent && (
                          <span className="rounded bg-sky-500/20 px-1.5 py-0.5 text-[9px] font-bold text-sky-300">
                            Actual
                          </span>
                        )}
                      </div>
                      <div className="text-[10.5px] text-slate-400">
                        {rec.spot.region} · {rec.spot.orientation}
                      </div>
                    </div>
                  </div>

                  <span
                    className={`shrink-0 rounded-full border px-2 py-0.5 text-[10px] font-bold ${tl.badge}`}
                  >
                    {tl.label}
                  </span>
                </div>

                {/* Best window + shelter badge */}
                <div className="mt-2.5 flex flex-wrap items-center gap-2 text-[11px]">
                  <span className="inline-flex items-center gap-1 rounded-md bg-[#131C31] px-2 py-0.5 font-semibold text-slate-200 ring-1 ring-[#1E293B] tnum">
                    <Clock className="h-3 w-3 text-sky-400" />
                    {rec.windowLabel}
                  </span>
                  {rec.greenSlots > 0 && (
                    <span className="tnum text-[10.5px] font-semibold text-emerald-300">
                      {rec.greenSlots * 3} h buenas
                    </span>
                  )}
                  {rec.isSheltered && (
                    <span className="inline-flex items-center gap-1 rounded-md bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-emerald-300">
                      <ShieldCheck className="h-3 w-3" />
                      Abrigo activo
                    </span>
                  )}
                </div>

                {/* Human-readable reason */}
                <p className="mt-2 text-[11.5px] leading-snug text-slate-300">{rec.reason}</p>

                {/* Compact numeric summary */}
                <div className="mt-2 flex items-center gap-3 border-t border-[#1E293B]/80 pt-2 text-[10.5px] text-slate-400 tnum">
                  <span>
                    Ola ef. <strong className="text-sky-300">{rec.effectiveWave.toFixed(1)} m</strong>
                  </span>
                  <span>
                    Per. <strong className="text-slate-200">{rec.avgPeriod} s</strong>
                  </span>
                  <span>
                    Viento <strong className="text-slate-200">{rec.avgWind} km/h</strong>
                  </span>
                </div>
              </button>
            );
          })}
        </div>
      </div>
    </div>
  );
}
