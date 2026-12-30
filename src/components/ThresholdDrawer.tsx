import { useEffect } from 'react';
import { Fish, RotateCcw, Waves, X } from 'lucide-react';
import type { ProfileMode, TrafficLight, UserProfileConfig } from '../types/forecast';
import { PESCADOR_PRESET, SURFISTA_PRESET } from '../utils/forecastRules';

interface ThresholdDrawerProps {
  open: boolean;
  onClose: () => void;
  config: UserProfileConfig;
  onChangeConfig: (next: UserProfileConfig) => void;
  dayStatuses: TrafficLight[];
}

interface SliderFieldProps {
  label: string;
  value: number;
  unit: string;
  min: number;
  max: number;
  step: number;
  accent?: 'emerald' | 'amber' | 'sky';
  onChange: (value: number) => void;
}

function SliderField({
  label,
  value,
  unit,
  min,
  max,
  step,
  accent = 'sky',
  onChange,
}: SliderFieldProps) {
  const accentClass =
    accent === 'emerald'
      ? 'accent-emerald-400 text-emerald-300'
      : accent === 'amber'
        ? 'accent-amber-400 text-amber-300'
        : 'accent-sky-400 text-sky-300';

  return (
    <div className="rounded-xl border border-[#1E293B] bg-[#0B1120]/80 px-3 py-2.5">
      <div className="mb-1.5 flex items-center justify-between">
        <span className="text-[12px] font-semibold text-slate-200">{label}</span>
        <span className={`tnum text-[13px] font-extrabold ${accentClass.split(' ')[1]}`}>
          {step < 1 ? value.toFixed(1) : value} {unit}
        </span>
      </div>
      <input
        type="range"
        min={min}
        max={max}
        step={step}
        value={value}
        onChange={(e) => onChange(parseFloat(e.target.value))}
        className={`h-1.5 w-full cursor-pointer rounded-lg bg-[#1E293B] ${accentClass.split(' ')[0]}`}
      />
      <div className="mt-1 flex justify-between text-[10px] text-slate-500 tnum">
        <span>
          {min} {unit}
        </span>
        <span>
          {max} {unit}
        </span>
      </div>
    </div>
  );
}

export function ThresholdDrawer({
  open,
  onClose,
  config,
  onChangeConfig,
  dayStatuses,
}: ThresholdDrawerProps) {
  useEffect(() => {
    if (!open) return;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    document.addEventListener('keydown', handleKeyDown);
    return () => document.removeEventListener('keydown', handleKeyDown);
  }, [open, onClose]);

  if (!open) return null;

  const greenDays = dayStatuses.filter((s) => s === 'green').length;
  const amberDays = dayStatuses.filter((s) => s === 'amber').length;
  const redDays = dayStatuses.filter((s) => s === 'red').length;

  const applyOneTapPreset = (mode: ProfileMode) => {
    if (mode === 'pescador') {
      onChangeConfig({
        ...config,
        activeProfile: 'pescador',
        pescador: { ...PESCADOR_PRESET },
      });
    } else {
      onChangeConfig({
        ...config,
        activeProfile: 'surfista',
        surfista: { ...SURFISTA_PRESET },
      });
    }
  };

  const resetActivePreset = () => {
    applyOneTapPreset(config.activeProfile);
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-end justify-center bg-black/70 backdrop-blur-xs"
      onClick={onClose}
      role="dialog"
      aria-modal="true"
      aria-label="Configurar perfil y umbrales del semáforo"
    >
      <div
        className="w-full max-w-md rounded-t-2xl border-t border-x border-[#1E293B] bg-[#131C31] px-4 pb-6 pt-3 shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Drag handle */}
        <div className="mx-auto mb-3 h-1 w-10 rounded-full bg-slate-600" />

        {/* Drawer Header */}
        <div className="mb-3 flex items-center justify-between">
          <div>
            <h2 className="text-[15px] font-bold text-slate-50">Perfil y umbrales</h2>
            <p className="text-[11px] text-slate-400">
              Presets de un toque · Recálculo instantáneo en cliente
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg border border-[#1E293B] bg-[#0B1120] p-1.5 text-slate-300 hover:text-white"
            aria-label="Cerrar panel"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {/* One-Tap Presets */}
        <div className="mb-3 grid grid-cols-2 gap-2">
          <button
            type="button"
            onClick={() => applyOneTapPreset('pescador')}
            className={`flex flex-col items-start rounded-xl border p-2.5 text-left transition-all active:scale-[0.98] ${
              config.activeProfile === 'pescador'
                ? 'border-sky-400/70 bg-sky-500/15 text-sky-100 shadow-[0_0_0_1px_rgba(56,189,248,0.25)]'
                : 'border-[#1E293B] bg-[#0B1120] text-slate-300 hover:border-slate-600'
            }`}
          >
            <div className="flex w-full items-center justify-between">
              <span className="inline-flex items-center gap-1.5 text-[12.5px] font-bold">
                <Fish className="h-4 w-4 text-sky-400" />
                Pescador
              </span>
              {config.activeProfile === 'pescador' && (
                <span className="h-2 w-2 rounded-full bg-sky-400" />
              )}
            </div>
            <span className="tnum mt-1 text-[10px] text-slate-400">
              ≤ 1.5m · ≤ 12s · ≤ 20 km/h
            </span>
          </button>

          <button
            type="button"
            onClick={() => applyOneTapPreset('surfista')}
            className={`flex flex-col items-start rounded-xl border p-2.5 text-left transition-all active:scale-[0.98] ${
              config.activeProfile === 'surfista'
                ? 'border-sky-400/70 bg-sky-500/15 text-sky-100 shadow-[0_0_0_1px_rgba(56,189,248,0.25)]'
                : 'border-[#1E293B] bg-[#0B1120] text-slate-300 hover:border-slate-600'
            }`}
          >
            <div className="flex w-full items-center justify-between">
              <span className="inline-flex items-center gap-1.5 text-[12.5px] font-bold">
                <Waves className="h-4 w-4 text-sky-400" />
                Surfista
              </span>
              {config.activeProfile === 'surfista' && (
                <span className="h-2 w-2 rounded-full bg-sky-400" />
              )}
            </div>
            <span className="tnum mt-1 text-[10px] text-slate-400">
              0.8–2.5m · ≥ 10s · ≤ 25 km/h
            </span>
          </button>
        </div>

        {/* Live 16-day impact summary */}
        <div className="mb-3 grid grid-cols-3 gap-2 text-center">
          <div className="rounded-lg border border-emerald-500/25 bg-emerald-500/10 py-1.5">
            <div className="tnum text-[14px] font-extrabold text-emerald-300">{greenDays}</div>
            <div className="text-[10px] font-semibold text-emerald-200/80">Buenas</div>
          </div>
          <div className="rounded-lg border border-amber-500/25 bg-amber-500/10 py-1.5">
            <div className="tnum text-[14px] font-extrabold text-amber-300">{amberDays}</div>
            <div className="text-[10px] font-semibold text-amber-200/80">Justas</div>
          </div>
          <div className="rounded-lg border border-rose-500/25 bg-rose-500/10 py-1.5">
            <div className="tnum text-[14px] font-extrabold text-rose-300">{redDays}</div>
            <div className="text-[10px] font-semibold text-rose-200/80">Impracticables</div>
          </div>
        </div>

        {/* Threshold Sliders */}
        <div className="max-h-[40vh] space-y-2.5 overflow-y-auto pr-0.5">
          {config.activeProfile === 'pescador' ? (
            <>
              <SliderField
                label="Ola máxima (Verde)"
                value={config.pescador.maxWaveGood}
                unit="m"
                min={0.5}
                max={3.0}
                step={0.1}
                accent="emerald"
                onChange={(val) =>
                  onChangeConfig({
                    ...config,
                    pescador: {
                      ...config.pescador,
                      maxWaveGood: val,
                      maxWaveCaution: Math.max(val + 0.3, config.pescador.maxWaveCaution),
                    },
                  })
                }
              />
              <SliderField
                label="Periodo máximo (Verde)"
                value={config.pescador.maxPeriodGood}
                unit="s"
                min={7}
                max={18}
                step={1}
                accent="sky"
                onChange={(val) =>
                  onChangeConfig({
                    ...config,
                    pescador: { ...config.pescador, maxPeriodGood: val },
                  })
                }
              />
              <SliderField
                label="Viento máximo (Verde)"
                value={config.pescador.maxWindGood}
                unit="km/h"
                min={8}
                max={40}
                step={1}
                accent="emerald"
                onChange={(val) =>
                  onChangeConfig({
                    ...config,
                    pescador: {
                      ...config.pescador,
                      maxWindGood: val,
                      maxWindCaution: Math.max(val + 5, config.pescador.maxWindCaution),
                    },
                  })
                }
              />
              <SliderField
                label="Ola límite practicable (Ámbar)"
                value={config.pescador.maxWaveCaution}
                unit="m"
                min={1.0}
                max={4.5}
                step={0.1}
                accent="amber"
                onChange={(val) =>
                  onChangeConfig({
                    ...config,
                    pescador: {
                      ...config.pescador,
                      maxWaveCaution: val,
                      maxWaveGood: Math.min(config.pescador.maxWaveGood, val - 0.2),
                    },
                  })
                }
              />
            </>
          ) : (
            <>
              <SliderField
                label="Ola mínima surfeable"
                value={config.surfista.minWaveGood}
                unit="m"
                min={0.4}
                max={2.0}
                step={0.1}
                accent="sky"
                onChange={(val) =>
                  onChangeConfig({
                    ...config,
                    surfista: {
                      ...config.surfista,
                      minWaveGood: val,
                      maxWaveGood: Math.max(val + 0.5, config.surfista.maxWaveGood),
                    },
                  })
                }
              />
              <SliderField
                label="Ola máxima cómoda"
                value={config.surfista.maxWaveGood}
                unit="m"
                min={1.2}
                max={4.5}
                step={0.1}
                accent="emerald"
                onChange={(val) =>
                  onChangeConfig({
                    ...config,
                    surfista: {
                      ...config.surfista,
                      maxWaveGood: val,
                      minWaveGood: Math.min(config.surfista.minWaveGood, val - 0.4),
                    },
                  })
                }
              />
              <SliderField
                label="Periodo mínimo óptimo"
                value={config.surfista.minPeriodGood}
                unit="s"
                min={7}
                max={16}
                step={1}
                accent="sky"
                onChange={(val) =>
                  onChangeConfig({
                    ...config,
                    surfista: { ...config.surfista, minPeriodGood: val },
                  })
                }
              />
              <SliderField
                label="Viento máximo (Verde)"
                value={config.surfista.maxWindGood}
                unit="km/h"
                min={8}
                max={40}
                step={1}
                accent="emerald"
                onChange={(val) =>
                  onChangeConfig({
                    ...config,
                    surfista: {
                      ...config.surfista,
                      maxWindGood: val,
                      maxWindCaution: Math.max(val + 5, config.surfista.maxWindCaution),
                    },
                  })
                }
              />
            </>
          )}
        </div>

        {/* Footer actions */}
        <div className="mt-4 flex items-center justify-between gap-2">
          <button
            type="button"
            onClick={resetActivePreset}
            className="inline-flex items-center gap-1.5 rounded-xl border border-[#1E293B] bg-[#0B1120] px-3 py-2 text-[12px] font-semibold text-slate-300 hover:border-slate-600 hover:text-white"
          >
            <RotateCcw className="h-3.5 w-3.5" />
            Preset
          </button>
          <button
            type="button"
            onClick={onClose}
            className="flex-1 rounded-xl bg-sky-500 px-4 py-2 text-[13px] font-bold text-slate-950 transition-colors hover:bg-sky-400 active:scale-[0.99]"
          >
            Listo
          </button>
        </div>
      </div>
    </div>
  );
}
