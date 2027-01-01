import { useEffect, useRef } from 'react';
import {
  ChevronDown,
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
  dropdownOpen: boolean;
  onDropdownOpenChange: (open: boolean) => void;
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
  dropdownOpen,
  onDropdownOpenChange,
  fetchedAt,
  nowTick,
  dataSource,
  isRefreshing,
  isOffline,
  onRefresh,
}: HeaderProps) {
  const menuRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!dropdownOpen) return;
    const handlePointerDown = (e: MouseEvent) => {
      const target = e.target as HTMLElement | null;
      if (target?.closest('[data-spot-toggle="true"]')) return;
      if (menuRef.current && !menuRef.current.contains(target)) {
        onDropdownOpenChange(false);
      }
    };
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onDropdownOpenChange(false);
    };
    document.addEventListener('mousedown', handlePointerDown);
    document.addEventListener('keydown', handleKeyDown);
    return () => {
      document.removeEventListener('mousedown', handlePointerDown);
      document.removeEventListener('keydown', handleKeyDown);
    };
  }, [dropdownOpen, onDropdownOpenChange]);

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
    <header className="sticky top-0 z-30 border-b border-white/10 bg-[#0B1120]/65 shadow-lg shadow-black/25 backdrop-blur-md">
      {/* Row 1: Spot selector + Profile button */}
      <div className="flex items-center justify-between gap-2 px-3 pb-1.5 pt-2.5">
        <div className="relative min-w-0 flex-1" ref={menuRef}>
          <button
            type="button"
            onClick={() => onDropdownOpenChange(!dropdownOpen)}
            aria-expanded={dropdownOpen}
            aria-haspopup="listbox"
            className="flex w-full items-center justify-between gap-2 rounded-xl border border-white/10 bg-[#0B1120]/60 px-2.5 py-2 text-left transition-colors hover:border-sky-400/45 active:scale-[0.99]"
          >
            <div className="flex min-w-0 items-center gap-2">
              <MapPin className="h-4 w-4 shrink-0 text-sky-400" />
              <div className="min-w-0">
                <div className="truncate text-[13.5px] font-bold leading-tight text-slate-50">
                  {selectedSpot.name}
                </div>
                <div className="truncate text-[10.5px] font-medium text-slate-300/80">
                  {selectedSpot.region} · {selectedSpot.orientation}
                </div>
              </div>
            </div>
            <ChevronDown
              className={`h-4 w-4 shrink-0 text-slate-300 transition-transform duration-200 ${
                dropdownOpen ? 'rotate-180 text-sky-400' : ''
              }`}
            />
          </button>

          {dropdownOpen && (
            <div
              role="listbox"
              aria-label="Seleccionar spot costero"
              className="absolute left-0 right-0 top-[calc(100%+6px)] z-50 max-h-[65vh] overflow-y-auto rounded-xl border border-white/15 bg-[#0B1120]/92 p-1.5 shadow-2xl shadow-black/80 backdrop-blur-xl"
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
                      onDropdownOpenChange(false);
                    }}
                    className={`flex w-full items-center justify-between rounded-lg px-2.5 py-2 text-left transition-colors ${
                      isSelected
                        ? 'bg-sky-500/20 text-sky-200'
                        : 'text-slate-100 hover:bg-white/10'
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
          className="flex shrink-0 items-center gap-1.5 rounded-xl border border-sky-400/30 bg-[#0B1120]/60 px-2.5 py-2.5 text-slate-100 transition-colors hover:border-sky-400/60 hover:bg-[#131C31]/75 active:scale-[0.98]"
          aria-label="Editar perfil y umbrales"
        >
          <ProfileIcon className="h-4 w-4 text-sky-400" />
          <span className="text-[12px] font-bold tracking-tight">
            {getProfileLabel(activeProfile)}
          </span>
          <SlidersHorizontal className="h-3.5 w-3.5 text-slate-300/80" />
        </button>
      </div>

      {/* Row 2: Single discreet merged sync & refresh control */}
      <div className="flex items-center justify-between px-3 pb-1.5">
        <button
          type="button"
          onClick={onRefresh}
          disabled={isRefreshing}
          aria-label="Actualizar previsión ahora"
          className="inline-flex min-w-0 items-center gap-1.5 rounded-lg px-1.5 py-0.5 text-[10.5px] font-medium text-slate-300/90 transition-colors hover:bg-white/10 hover:text-white active:scale-[0.98] disabled:opacity-60"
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
            className={`h-3 w-3 shrink-0 text-slate-300/80 ${
              isRefreshing ? 'animate-spin text-sky-400' : ''
            }`}
          />
        </button>
      </div>
    </header>
  );
}
