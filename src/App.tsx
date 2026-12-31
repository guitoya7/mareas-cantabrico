import { useCallback, useEffect, useMemo, useState } from 'react';
import { Compass, Radio } from 'lucide-react';
import { BestSpotModal } from './components/BestSpotModal';
import { CoastalAlertBanner } from './components/CoastalAlertBanner';
import { DayStrip } from './components/DayStrip';
import { ForecastTable } from './components/ForecastTable';
import { Header } from './components/Header';
import { ReliabilityPopover } from './components/ReliabilityPopover';
import { SlotDetailDrawer } from './components/SlotDetailDrawer';
import { ThresholdDrawer } from './components/ThresholdDrawer';
import { getMockForecast } from './data/mockForecast';
import { SPOTS } from './data/spots';
import { fetchSpotForecast, getCachedForecast } from './services/forecastApi';
import type { ForecastSlot, SpotForecast, SpotId, UserProfileConfig } from './types/forecast';
import {
  DEFAULT_PROFILE_CONFIG,
  evaluateDayStatus,
  getReliabilityMeta,
  getTrafficLightStyles,
} from './utils/forecastRules';
import { rankBestSpotsNext24h } from './utils/spotAdvisor';

const STORAGE_KEY_PROFILE = 'cantabrico_mar_profile_v1';
const STORAGE_KEY_SPOT = 'cantabrico_mar_spot_v1';

function loadSavedProfile(): UserProfileConfig {
  try {
    const raw = localStorage.getItem(STORAGE_KEY_PROFILE);
    if (!raw) return DEFAULT_PROFILE_CONFIG;
    const parsed = JSON.parse(raw) as Partial<UserProfileConfig>;
    return {
      activeProfile: parsed.activeProfile === 'surfista' ? 'surfista' : 'pescador',
      pescador: { ...DEFAULT_PROFILE_CONFIG.pescador, ...parsed.pescador },
      surfista: { ...DEFAULT_PROFILE_CONFIG.surfista, ...parsed.surfista },
    };
  } catch {
    return DEFAULT_PROFILE_CONFIG;
  }
}

function loadSavedSpot(): SpotId {
  try {
    const raw = localStorage.getItem(STORAGE_KEY_SPOT) as SpotId | null;
    if (raw && SPOTS.some((s) => s.id === raw)) return raw;
  } catch {
    // ignore storage errors
  }
  return 'tapia';
}

function getInitialForecast(spotId: SpotId): SpotForecast {
  const cached = getCachedForecast(spotId);
  if (cached) {
    return {
      ...cached.forecast,
      spot: SPOTS.find((s) => s.id === spotId) ?? cached.forecast.spot,
      fetchedAt: cached.fetchedAt,
      source: 'cache',
    };
  }
  return getMockForecast(spotId);
}

export function App() {
  const [selectedSpotId, setSelectedSpotId] = useState<SpotId>(loadSavedSpot);
  const [profileConfig, setProfileConfig] = useState<UserProfileConfig>(loadSavedProfile);
  const [forecast, setForecast] = useState<SpotForecast>(() =>
    getInitialForecast(loadSavedSpot())
  );
  const [allSpotForecasts, setAllSpotForecasts] = useState<Partial<Record<SpotId, SpotForecast>>>(
    () => {
      const initial: Partial<Record<SpotId, SpotForecast>> = {};
      for (const spot of SPOTS) {
        const cached = getCachedForecast(spot.id);
        if (cached) {
          initial[spot.id] = {
            ...cached.forecast,
            spot,
            fetchedAt: cached.fetchedAt,
            source: 'cache',
          };
        }
      }
      return initial;
    }
  );
  const [isRefreshing, setIsRefreshing] = useState<boolean>(false);
  const [isLoadingBestSpots, setIsLoadingBestSpots] = useState<boolean>(false);
  const [isOffline, setIsOffline] = useState<boolean>(
    typeof navigator !== 'undefined' ? !navigator.onLine : false
  );
  const [nowTick, setNowTick] = useState<number>(() => Date.now());
  const [activeDayIndex, setActiveDayIndex] = useState<number>(0);
  const [scrollTargetDay, setScrollTargetDay] = useState<{ dayIndex: number; seq: number } | null>(
    null
  );
  const [drawerOpen, setDrawerOpen] = useState<boolean>(false);
  const [bestSpotOpen, setBestSpotOpen] = useState<boolean>(false);
  const [reliabilityOpen, setReliabilityOpen] = useState<boolean>(false);
  const [selectedSlot, setSelectedSlot] = useState<ForecastSlot | null>(null);

  // Persist user profile thresholds
  useEffect(() => {
    try {
      localStorage.setItem(STORAGE_KEY_PROFILE, JSON.stringify(profileConfig));
    } catch {
      // ignore storage errors
    }
  }, [profileConfig]);

  // Persist selected spot
  useEffect(() => {
    try {
      localStorage.setItem(STORAGE_KEY_SPOT, selectedSpotId);
    } catch {
      // ignore storage errors
    }
  }, [selectedSpotId]);

  // Track online/offline state and update "hace X min" every minute
  useEffect(() => {
    const handleOnline = () => setIsOffline(false);
    const handleOffline = () => setIsOffline(true);
    window.addEventListener('online', handleOnline);
    window.addEventListener('offline', handleOffline);

    const timer = window.setInterval(() => setNowTick(Date.now()), 60_000);
    return () => {
      window.removeEventListener('online', handleOnline);
      window.removeEventListener('offline', handleOffline);
      window.clearInterval(timer);
    };
  }, []);

  // Load real Open-Meteo data (with 3h localStorage cache + offline fallback)
  useEffect(() => {
    let cancelled = false;

    const cached = getCachedForecast(selectedSpotId);
    if (cached) {
      const spotObj = SPOTS.find((s) => s.id === selectedSpotId) ?? cached.forecast.spot;
      setForecast({
        ...cached.forecast,
        spot: spotObj,
        fetchedAt: cached.fetchedAt,
        source: 'cache',
      });
    }

    setIsRefreshing(true);
    fetchSpotForecast(selectedSpotId)
      .then((nextForecast) => {
        if (cancelled) return;
        setForecast(nextForecast);
        setAllSpotForecasts((prev) => ({ ...prev, [nextForecast.spot.id]: nextForecast }));
        setNowTick(Date.now());
      })
      .finally(() => {
        if (!cancelled) setIsRefreshing(false);
      });

    return () => {
      cancelled = true;
    };
  }, [selectedSpotId]);

  const handleManualRefresh = useCallback(() => {
    if (isRefreshing) return;
    setIsRefreshing(true);
    fetchSpotForecast(selectedSpotId, { forceRefresh: true })
      .then((nextForecast) => {
        setForecast(nextForecast);
        setAllSpotForecasts((prev) => ({ ...prev, [nextForecast.spot.id]: nextForecast }));
        setNowTick(Date.now());
      })
      .finally(() => {
        setIsRefreshing(false);
      });
  }, [isRefreshing, selectedSpotId]);

  // Open "¿Dónde voy hoy?" and sync all 8 spots (uses 3h cache whenever fresh)
  const handleOpenBestSpot = useCallback(() => {
    setBestSpotOpen(true);
    setIsLoadingBestSpots(true);

    Promise.all(SPOTS.map((spot) => fetchSpotForecast(spot.id)))
      .then((results) => {
        const nextMap: Partial<Record<SpotId, SpotForecast>> = {};
        for (const res of results) {
          nextMap[res.spot.id] = res;
        }
        setAllSpotForecasts((prev) => ({ ...prev, ...nextMap }));
      })
      .finally(() => {
        setIsLoadingBestSpots(false);
      });
  }, []);

  // Client-side instant recalculation of 16-day traffic-light strip (zero API calls)
  const dayItems = useMemo(
    () =>
      forecast.days.map((day) => ({
        day,
        status: evaluateDayStatus(day, profileConfig, forecast.spot),
      })),
    [forecast.days, forecast.spot, profileConfig]
  );

  const dayStatuses = useMemo(() => dayItems.map((item) => item.status), [dayItems]);

  // Client-side Top 3 ranking across all 8 spots for the next 24 hours
  const bestSpotRecommendations = useMemo(() => {
    const forecastsForAllSpots: SpotForecast[] = SPOTS.map((spot) => {
      const existing = allSpotForecasts[spot.id];
      if (existing) return { ...existing, spot };
      // Instant fallback projection from currently loaded forecast until per-spot fetch settles
      return { ...forecast, spot };
    });
    return rankBestSpotsNext24h(forecastsForAllSpots, profileConfig);
  }, [allSpotForecasts, forecast, profileConfig]);

  const handleSelectSpot = (spotId: SpotId) => {
    setSelectedSpotId(spotId);
    setSelectedSlot(null);
    setActiveDayIndex(0);
    setScrollTargetDay((prev) => ({ dayIndex: 0, seq: (prev?.seq ?? 0) + 1 }));
  };

  const handleSelectDay = (dayIndex: number) => {
    setActiveDayIndex(dayIndex);
    setScrollTargetDay((prev) => ({ dayIndex, seq: (prev?.seq ?? 0) + 1 }));
  };

  const activeDay = forecast.days[activeDayIndex] ?? forecast.days[0];
  const activeDayStatus = dayStatuses[activeDayIndex] ?? 'amber';
  const activeTl = getTrafficLightStyles(activeDayStatus);
  const activeRel = getReliabilityMeta(activeDay.reliability);
  const hasConfidenceScore =
    typeof activeDay.confidenceScore === 'number' && Number.isFinite(activeDay.confidenceScore);

  const liveBuoy =
    activeDayIndex === 0 && forecast.realtimeBuoy && !forecast.realtimeBuoy.isStale
      ? forecast.realtimeBuoy
      : null;

  const buoyStationLabel = liveBuoy
    ? /estaca/i.test(liveBuoy.stationName)
      ? 'Boya Estaca'
      : /pe[ñn]as/i.test(liveBuoy.stationName)
        ? 'Cabo Peñas'
        : liveBuoy.stationName
    : '';

  const tideFooterLabel =
    forecast.tideSource === 'ihm' ? 'Marea oficial IHM (+ presión)' : 'Marea astronómica local';

  const sourceLabel =
    forecast.source === 'live' || forecast.source === 'cache'
      ? forecast.provider === 'self-hosted'
        ? forecast.sourcesUsed && forecast.sourcesUsed.length > 0
          ? `Motor propio · ${forecast.sourcesUsed.join(' + ')}`
          : 'Motor propio · 16d'
        : 'Open-Meteo ECMWF+GFS · 16d'
      : forecast.source === 'offline-cache'
        ? 'Caché offline · 16d'
        : 'Estimación offline · 16d';

  return (
    <div className="min-h-screen bg-[#070B16]">
      <div className="relative mx-auto flex min-h-screen max-w-md flex-col border-x border-[#1E293B]/80 bg-[#0B1120] shadow-2xl shadow-black/70">
        {/* 1. Sticky Header */}
        <Header
          spots={SPOTS}
          selectedSpot={forecast.spot}
          onSelectSpot={handleSelectSpot}
          activeProfile={profileConfig.activeProfile}
          onOpenProfileDrawer={() => setDrawerOpen(true)}
          fetchedAt={forecast.fetchedAt}
          nowTick={nowTick}
          dataSource={forecast.source}
          isRefreshing={isRefreshing}
          isOffline={isOffline}
          onRefresh={handleManualRefresh}
        />

        {/* Active AEMET Coastal Alerts Banner (0 px when empty) */}
        <CoastalAlertBanner alerts={forecast.coastalAlerts} />

        {/* 2. 16-Day Traffic-Light Strip */}
        <DayStrip
          items={dayItems}
          activeDayIndex={activeDayIndex}
          onSelectDay={handleSelectDay}
        />

        {/* Compact Active Day Context Bar */}
        <div className="flex items-center justify-between gap-2 border-b border-[#1E293B] bg-[#131C31]/70 px-3 py-1.5 text-[11px]">
          <div className="flex min-w-0 items-center gap-2">
            <span className="truncate font-bold text-slate-100">{activeDay.fullLabel}</span>
            <span
              className={`shrink-0 rounded-full border px-2 py-0.5 text-[10px] font-bold leading-none ${activeTl.badge}`}
            >
              {activeTl.label}
            </span>
          </div>
          <button
            type="button"
            onClick={() => setReliabilityOpen(true)}
            className="inline-flex shrink-0 items-center gap-1.5 rounded-full border border-[#1E293B] bg-[#0B1120]/80 px-2 py-0.5 transition-colors hover:border-sky-400/50 hover:bg-[#131C31] active:scale-[0.98]"
            aria-label={`Ver detalle de ${activeRel.label}`}
          >
            <span className={`h-1.5 w-1.5 rounded-full ${activeRel.dotClass}`} />
            <span className={`tnum text-[10px] font-semibold ${activeRel.textClass}`}>
              {activeRel.label}
              {hasConfidenceScore ? ` · ${Math.round(activeDay.confidenceScore!)}%` : ''}
            </span>
          </button>
        </div>

        {/* Live Buoy Micro-Strip (Day 0 only, hidden when stale or unavailable) */}
        {liveBuoy && (
          <div className="flex items-center justify-between gap-2 border-b border-[#1E293B] bg-[#0D1628] px-3 py-1 text-[10.5px] text-slate-300">
            <div className="flex min-w-0 items-center gap-1.5 overflow-hidden">
              <Radio className="h-3 w-3 shrink-0 text-cyan-400" />
              <span className="truncate font-semibold text-slate-200">{buoyStationLabel}</span>
              <span className="tnum flex shrink-0 items-center gap-1.5 text-slate-300">
                {typeof liveBuoy.waveHeight === 'number' && Number.isFinite(liveBuoy.waveHeight) && (
                  <span>{liveBuoy.waveHeight.toFixed(1)}m</span>
                )}
                {typeof liveBuoy.wavePeriod === 'number' && Number.isFinite(liveBuoy.wavePeriod) && (
                  <span className="text-slate-400">{Math.round(liveBuoy.wavePeriod)}s</span>
                )}
                {typeof liveBuoy.waterTemp === 'number' && Number.isFinite(liveBuoy.waterTemp) && (
                  <span className="text-cyan-300">{liveBuoy.waterTemp.toFixed(1)}°C</span>
                )}
              </span>
            </div>
            {forecast.nowcastApplied === true && (
              <span className="shrink-0 rounded-full border border-cyan-500/35 bg-cyan-500/15 px-1.5 py-0.25 text-[9.5px] font-bold leading-tight text-cyan-200">
                Calibrado
              </span>
            )}
          </div>
        )}

        {/* 3. Synchronized Windguru Table + Continuous SVG Tide Curve */}
        <main className="flex-1">
          <ForecastTable
            spot={forecast.spot}
            days={forecast.days}
            dayStatuses={dayStatuses}
            slots={forecast.slots}
            tideSamples={forecast.tideSamples}
            tideExtremes={forecast.tideExtremes}
            profileConfig={profileConfig}
            scrollTargetDay={scrollTargetDay}
            onVisibleDayChange={setActiveDayIndex}
            onSelectSlot={setSelectedSlot}
            selectedSlotIndex={selectedSlot?.index ?? null}
          />
        </main>

        {/* Minimal Coastal Footer */}
        <footer className="border-t border-[#1E293B] bg-[#0B1120] px-3 pb-16 pt-2.5 text-[10px] text-slate-400">
          <div className="flex items-center justify-between gap-2">
            <span className="tnum shrink-0 font-medium text-slate-300">{forecast.spot.coords}</span>
            <span className="truncate rounded bg-[#131C31] px-1.5 py-0.5 font-semibold text-sky-300 ring-1 ring-[#1E293B]">
              {sourceLabel}
            </span>
          </div>
          <div className="mt-1 flex items-center justify-between gap-2 text-slate-500">
            <span className="truncate">{tideFooterLabel} · Flechas en dirección de avance</span>
            <span className="tnum shrink-0">Act. {forecast.generatedAt}</span>
          </div>
        </footer>

        {/* Floating Action Button: "Mejor spot hoy" */}
        <div className="pointer-events-none fixed inset-x-0 bottom-4 z-40 mx-auto flex max-w-md justify-end px-4">
          <button
            type="button"
            onClick={handleOpenBestSpot}
            className="pointer-events-auto inline-flex items-center gap-2 rounded-full border border-sky-400/50 bg-[#0F1E36]/95 px-4 py-2.5 text-[12px] font-bold text-sky-100 shadow-lg shadow-black/60 backdrop-blur-md transition-all hover:border-sky-300 hover:bg-[#14294A] active:scale-[0.97]"
          >
            <Compass className="h-4 w-4 text-sky-400" />
            <span>Mejor spot hoy</span>
          </button>
        </div>

        {/* Profile & Thresholds Drawer */}
        <ThresholdDrawer
          open={drawerOpen}
          onClose={() => setDrawerOpen(false)}
          config={profileConfig}
          onChangeConfig={setProfileConfig}
          dayStatuses={dayStatuses}
        />

        {/* Best Spot Today Ranking Modal */}
        <BestSpotModal
          open={bestSpotOpen}
          onClose={() => setBestSpotOpen(false)}
          recommendations={bestSpotRecommendations}
          isLoadingAll={isLoadingBestSpots}
          activeSpotId={selectedSpotId}
          profileConfig={profileConfig}
          onSelectSpot={handleSelectSpot}
        />

        {/* Reliability & Model Agreement Popover */}
        <ReliabilityPopover
          open={reliabilityOpen}
          onClose={() => setReliabilityOpen(false)}
          day={activeDay}
          sourcesUsed={forecast.sourcesUsed}
          provider={forecast.provider}
          dataSource={forecast.source}
        />

        {/* 3-Hour Slot Detail Bottom Sheet */}
        <SlotDetailDrawer
          slot={selectedSlot}
          day={selectedSlot ? (forecast.days[selectedSlot.dayIndex] ?? null) : null}
          spot={forecast.spot}
          profileConfig={profileConfig}
          onClose={() => setSelectedSlot(null)}
        />
      </div>
    </div>
  );
}

export default App;
