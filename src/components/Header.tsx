import { useEffect, useRef, useState } from 'react';
import {
  ChevronDown,
  Compass,
  Fish,
  MapPin,
  RefreshCw,
  SlidersHorizontal,
  Waves,
  WifiOff,
} from 'lucide-react';
import type { ForecastDataSource, ProfileMode, Spot, SpotId } from '../types/forecast';
import { formatUpdatedAgo } from '../services/forecastApi';
import { getProfileLabel } from '../utils/forecastRules';

interface HeaderProps {
  spots: Spot[];
  selectedSpot: Spot;
  onSelectSpot: (id: SpotId) => void;
  activeProfile: ProfileMode;
  onOpenProfileDrawer: () => void;
  onOpenBestSpot: () => void;
  fetchedAt: number;
  nowTick: number;
  dataSource: ForecastDataSource;
  isRefreshing: boolean;
  isOffline: boolean;
  onRefresh: () => void;
}

export function Header({
  spots,
  selectedSpot,
  onSelectSpot,
  activeProfile,
  onOpenProfileDrawer,
  onOpenBestSpot,
  fetchedAt,
  nowTick,
  dataSource,
  isRefreshing,
  isOffline,
  onRefresh,
}: HeaderProps) {
  const [dropdownOpen, setDropdownOpen] = useState(false);
  const menuRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!dropdownOpen) return;
    const handlePointerDown = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) {
        setDropdownOpen(false);
      }
    };
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setDropdownOpen(false);
    };
    document.addEventListener('mousedown', handlePointerDown);
    document.addEventListener('keydown', handleKeyDown);
    return () => {
      document.removeEventListener('mousedown', handlePointerDown);
      document.removeEventListener('keydown', handleKeyDown);
    };
  }, [dropdownOpen]);

  const ProfileIcon = activeProfile === 'pescador' ? Fish : Waves;
  const updatedText = formatUpdatedAgo(fetchedAt, nowTick);
  const showOfflineBadge = isOffline || dataSource === 'offline-cache' || dataSource === 'fallback';

  const compactStatusLabel = isRefreshing
    ? 'Actualizando…'
    : dataSource === 'offline-cache'
      ? `Offline · ${updatedText.replace('Actualizado ', '')}`
      : dataSource === 'fallback'
        ? 'Offline · Local'
        : updatedText;

  return (
    <header className="sticky top-0 z-30 border-b border-slate-800/80 bg-[#0B1120]/95 backdrop-blur-md">
      {/* Row 1: Spot selector + Profile button */}
      <div className="flex items-center justify-between gap-2 px-3 pb-1.5 pt-2.5">
        <div className="relative min-w-0 flex-1" ref={menuRef}>
          <button
            type="button"
            onClick={() => setDropdownOpen((open) => !open)}
            aria-expanded={dropdownOpen}
            aria-haspopup="listbox"
            className="flex w-full items-center justify-between gap-2 rounded-xl border border-slate-800/90 bg-[#131C31] px-2.5 py-2 text-left transition-colors hover:border-sky-500/45 active:scale-[0.99]"
          >
            <div className="flex min-w-0 items-center gap-2">
              <MapPin className="h-4 w-4 shrink-0 text-sky-400" />
              <div className="min-w-0">
                <div className="truncate text-[13.5px] font-bold leading-tight text-slate-50">
                  {selectedSpot.name}
                </div>
                <div className="truncate text-[10.5px] font-medium text-slate-400">
                  {selectedSpot.region} · {selectedSpot.orientation}
                </div>
              </div>
            </div>
            <ChevronDown
              className={`h-4 w-4 shrink-0 text-slate-400 transition-transform duration-200 ${
                dropdownOpen ? 'rotate-180 text-sky-400' : ''
              }`}
            />
          </button>

          {dropdownOpen && (
            <div
              role="listbox"
              aria-label="Seleccionar spot costero"
              className="absolute left-0 right-0 top-[calc(100%+6px)] z-50 max-h-[65vh] overflow-y-auto rounded-xl border border-slate-700/80 bg-[#131C31] p-1.5 shadow-2xl shadow-black/75"
            >
              {spots.map((spot) => {
                const isSelected = spot.id === selectedSpot.id;
                return (
                  <button
                    key={spot.id}
                    type="button"
                    role="option"
                    aria-selected={isSelected}
                    onClick={() => {
                      onSelectSpot(spot.id);
                      setDropdownOpen(false);
                    }}
                    className={`flex w-full items-center justify-between rounded-lg px-2.5 py-2 text-left transition-colors ${
                      isSelected
                        ? 'bg-sky-500/20 text-sky-200'
                        : 'text-slate-200 hover:bg-[#1E293B]'
                    }`}
                  >
                    <div className="min-w-0">
                      <div className="truncate text-[13px] font-semibold leading-tight">
                        {spot.name}
                      </div>
                      <div className="mt-0.5 text-[11px] text-slate-400">
                        {spot.region} · {spot.orientation}
                      </div>
                    </div>
                    {isSelected && (
                      <span className="ml-2 h-2 w-2 shrink-0 rounded-full bg-sky-400" />
                    )}
                  </button>
                );
              })}
            </div>
          )}
        </div>

        {/* Active Profile Button */}
        <button
          type="button"
          onClick={onOpenProfileDrawer}
          className="flex shrink-0 items-center gap-1.5 rounded-xl border border-sky-500/30 bg-[#131C31] px-2.5 py-2.5 text-slate-100 transition-colors hover:border-sky-400/60 hover:bg-[#1B2742] active:scale-[0.98]"
          aria-label="Editar perfil y umbrales"
        >
          <ProfileIcon className="h-4 w-4 text-sky-400" />
          <span className="text-[12px] font-bold tracking-tight">
            {getProfileLabel(activeProfile)}
          </span>
          <SlidersHorizontal className="h-3.5 w-3.5 text-slate-400" />
        </button>
      </div>

      {/* Row 2: Merged discreet refresh control + compact "Mejor spot hoy" action */}
      <div className="flex items-center justify-between gap-2 px-3 pb-2">
        <button
          type="button"
          onClick={onRefresh}
          disabled={isRefreshing}
          aria-label="Actualizar previsión ahora"
          className="inline-flex min-w-0 items-center gap-1.5 rounded-lg px-1.5 py-1 text-[10.5px] font-medium text-slate-400 transition-colors hover:bg-[#131C31] hover:text-slate-200 active:scale-[0.98] disabled:opacity-60"
        >
          {showOfflineBadge ? (
            <WifiOff className="h-3 w-3 shrink-0 text-amber-400" />
          ) : (
            <span
              className={`h-1.5 w-1.5 shrink-0 rounded-full ${
                isRefreshing ? 'animate-pulse bg-sky-400' : 'bg-emerald-400/90'
              }`}
            />
          )}
          <span className="truncate tnum">{compactStatusLabel}</span>
          <RefreshCw
            className={`h-3 w-3 shrink-0 text-slate-400 ${
              isRefreshing ? 'animate-spin text-sky-400' : ''
            }`}
          />
        </button>

        <button
          type="button"
          onClick={onOpenBestSpot}
          className="inline-flex shrink-0 items-center gap-1.5 rounded-lg border border-sky-500/30 bg-[#131C31] px-2.5 py-1 text-[11px] font-semibold text-sky-200 transition-colors hover:border-sky-400/60 hover:bg-[#1E293B] active:scale-[0.98]"
        >
          <Compass className="h-3.5 w-3.5 text-sky-400" />
          <span>Mejor spot hoy</span>
        </button>
      </div>
    </header>
  );
}
