import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  ChevronRight,
  CloudRain,
  Compass,
  Info,
  MapPin,
  Radio,
  SlidersHorizontal,
  Waves,
  Wind,
} from 'lucide-react';
import { BestSpotModal } from './components/BestSpotModal';
import { CoastalAlertBanner } from './components/CoastalAlertBanner';
import { DayStrip } from './components/DayStrip';
import { ForecastTable } from './components/ForecastTable';
import { Header } from './components/Header';
import { ReliabilityPopover } from './components/ReliabilityPopover';
import { SlotDetailDrawer } from './components/SlotDetailDrawer';
import { ThresholdDrawer } from './components/ThresholdDrawer';
import {
  getShortReliabilityLabel,
  getWeatherLabel,
  ReliabilitySignalBars,
  WeatherIcon,
} from './components/WeatherVisuals';
import { getMockForecast } from './data/mockForecast';
import { SPOTS } from './data/spots';
import { fetchSpotForecast, getCachedForecast } from './services/forecastApi';
import type { ForecastSlot, SpotForecast, SpotId, UserProfileConfig } from './types/forecast';
import {
  DEFAULT_PROFILE_CONFIG,
  degToSpanishCompass,
  evaluateDayStatus,
  getPeriodHeatmapStyle,
  getPowerHeatmapStyle,
  getReliabilityMeta,
  getTrafficLightStyles,
  getWaveHeatmapStyle,
  getWindHeatmapStyle,
} from './utils/forecastRules';
import { rankBestSpotsNext24h } from './utils/spotAdvisor';

const STORAGE_KEY_PROFILE = 'cantabrico_mar_profile_v1';
const STORAGE_KEY_SPOT = 'cantabrico_mar_spot_v1';

function isFiniteNum(value: number | null | undefined): value is number {
  return typeof value === 'number' && Number.isFinite(value);
}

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
  const [spotMenuOpen, setSpotMenuOpen] = useState<boolean>(false);
  const [drawerOpen, setDrawerOpen] = useState<boolean>(false);
  const [bestSpotOpen, setBestSpotOpen] = useState<boolean>(false);
  const [reliabilityOpen, setReliabilityOpen] = useState<boolean>(false);
  const [selectedSlot, setSelectedSlot] = useState<ForecastSlot | null>(null);

  // Dynamic background crossfade + graceful error fallback state
  const activeBgSrc = forecast.spot.backgroundImage || `/spots/${forecast.spot.id}.jpg`;
  const activeBgPosition = forecast.spot.imagePosition ?? 'center center';
  const [previousBg, setPreviousBg] = useState<{ src: string; position: string } | null>(null);
  const [loadedBgSrcs, setLoadedBgSrcs] = useState<Record<string, boolean>>({});
  const [failedBgSrcs, setFailedBgSrcs] = useState<Record<string, boolean>>({});
  const lastActiveBgRef = useRef<{ src: string; position: string }>({
    src: activeBgSrc,
    position: activeBgPosition,
  });

  useEffect(() => {
    if (lastActiveBgRef.current.src !== activeBgSrc) {
      const prev = lastActiveBgRef.current;
      lastActiveBgRef.current = { src: activeBgSrc, position: activeBgPosition };
      setPreviousBg(failedBgSrcs[prev.src] ? null : prev);
    } else {
      lastActiveBgRef.current.position = activeBgPosition;
    }
  }, [activeBgSrc, activeBgPosition, failedBgSrcs]);

  const handleBgRef = useCallback(
    (img: HTMLImageElement | null) => {
      if (!img) return;
      if (img.complete && img.naturalWidth > 0 && !loadedBgSrcs[activeBgSrc]) {
        setLoadedBgSrcs((prev) => ({ ...prev, [activeBgSrc]: true }));
      }
    },
    [activeBgSrc, loadedBgSrcs]
  );

  const handleBgLoad = useCallback(() => {
    setLoadedBgSrcs((prev) => (prev[activeBgSrc] ? prev : { ...prev, [activeBgSrc]: true }));
  }, [activeBgSrc]);

  const handleBgError = useCallback(() => {
    setFailedBgSrcs((prev) => ({ ...prev, [activeBgSrc]: true }));
    setPreviousBg(null);
  }, [activeBgSrc]);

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

  // Load real forecast data (self-hosted -> Open-Meteo -> cache -> mock)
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
    } else {
      setForecast(getMockForecast(selectedSpotId));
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
    setSpotMenuOpen(false);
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

  const handleScrollToTop = () => {
    setSpotMenuOpen(false);
    setDrawerOpen(false);
    setBestSpotOpen(false);
    window.scrollTo({ top: 0, behavior: 'smooth' });
  };

  const handleToggleSpotsFromNav = () => {
    setDrawerOpen(false);
    setBestSpotOpen(false);
    setSpotMenuOpen((open) => {
      const next = !open;
      if (next) {
        window.scrollTo({ top: 0, behavior: 'smooth' });
      }
      return next;
    });
  };

  const handleOpenSettingsFromNav = () => {
    setSpotMenuOpen(false);
    setBestSpotOpen(false);
    setDrawerOpen(true);
  };

  const activeDay = forecast.days[activeDayIndex] ?? forecast.days[0];
  const activeDayStatus = dayStatuses[activeDayIndex] ?? 'amber';
  const activeTl = getTrafficLightStyles(activeDayStatus);
  const activeRel = getReliabilityMeta(activeDay.reliability);
  const hasConfidenceScore = isFiniteNum(activeDay.confidenceScore);

  // Representative slot for the panoramic bottom weather strip (nearest hour on Day 0, midday on future days)
  const panoramicSlot = useMemo(() => {
    if (!activeDay.slots.length) return null;
    if (activeDayIndex === 0) {
      const currentHour = new Date(nowTick).getHours();
      let best = activeDay.slots[0];
      let bestDist = Math.abs(best.hour - currentHour);
      for (const s of activeDay.slots) {
        const dist = Math.abs(s.hour - currentHour);
        if (dist < bestDist) {
          best = s;
          bestDist = dist;
        }
      }
      return best;
    }
    return activeDay.slots.find((s) => s.hour === 12) ?? activeDay.slots[0];
  }, [activeDay.slots, activeDayIndex, nowTick]);

  const panoWeatherCode = panoramicSlot?.weatherCode ?? activeDay.weatherCode ?? null;
  const panoIsNight = activeDayIndex === 0 ? Boolean(panoramicSlot?.isNight) : false;
  const panoTemp = isFiniteNum(panoramicSlot?.airTemp)
    ? panoramicSlot.airTemp
    : isFiniteNum(activeDay.tempMax)
      ? activeDay.tempMax
      : null;
  const panoRainMm =
    isFiniteNum(panoramicSlot?.precipitationMm) && panoramicSlot.precipitationMm > 0.2
      ? panoramicSlot.precipitationMm
      : isFiniteNum(activeDay.precipitationSumMm) && activeDay.precipitationSumMm > 0.2
        ? activeDay.precipitationSumMm
        : null;
  const panoWindSpeed = panoramicSlot?.windSpeed ?? activeDay.maxWind;
  const panoWindDir = panoramicSlot ? degToSpanishCompass(panoramicSlot.windDirection) : null;

  const hasDayTempMin = isFiniteNum(activeDay.tempMin);
  const hasDayTempMax = isFiniteNum(activeDay.tempMax);
  const hasDayTemp = hasDayTempMin || hasDayTempMax;
  const hasDayRain =
    isFiniteNum(activeDay.precipitationSumMm) && activeDay.precipitationSumMm > 0.2;

  const waveKpiTone = getWaveHeatmapStyle(activeDay.maxWave).text;
  const periodKpiTone = getPeriodHeatmapStyle(activeDay.avgPeriod).text;
  const powerKpiTone = getPowerHeatmapStyle(activeDay.maxPower).text;
  const windKpiTone = getWindHeatmapStyle(activeDay.maxWind).text;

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

  const isForecastNavActive = !spotMenuOpen && !drawerOpen && !bestSpotOpen;
  const showActiveBgImage = !failedBgSrcs[activeBgSrc];
  const showPreviousBgImage =
    Boolean(previousBg) &&
    previousBg!.src !== activeBgSrc &&
    !failedBgSrcs[previousBg!.src] &&
    showActiveBgImage;

  return (
    <div className="min-h-screen bg-[#070E1A]">
      <div className="relative mx-auto flex min-h-screen max-w-md flex-col border-x border-white/10 bg-[#070E1A] pb-24 shadow-2xl shadow-black/70">
        {/* 1. Panoramic Port Banner (h-[310px] sm:h-[340px], centered focal framing, edge-only gradients) */}
        <section
          aria-label="Panorámica del puerto y tiempo en costa"
          className="relative flex h-[310px] w-full flex-col justify-between sm:h-[340px]"
        >
          {/* Clipped background image & edge gradients at z-0 so Hero (-mt-5 z-10) paints above */}
          <div
            aria-hidden="true"
            className="pointer-events-none absolute inset-0 z-0 overflow-hidden bg-[#070E1A]"
          >
            {showPreviousBgImage && (
              <img
                src={previousBg!.src}
                alt=""
                style={{ objectPosition: previousBg!.position }}
                className="absolute inset-0 h-full w-full object-cover"
              />
            )}
            {showActiveBgImage && (
              <img
                key={activeBgSrc}
                ref={handleBgRef}
                src={activeBgSrc}
                alt=""
                loading="eager"
                decoding="async"
                onLoad={handleBgLoad}
                onError={handleBgError}
                style={{ objectPosition: activeBgPosition }}
                className={`absolute inset-0 h-full w-full object-cover transition-opacity duration-500 ${
                  loadedBgSrcs[activeBgSrc] ? 'opacity-100' : 'opacity-0'
                }`}
              />
            )}
            {/* Subtle top edge shadow strictly for Header legibility (leaves middle 50-60% untouched) */}
            <div className="absolute inset-x-0 top-0 h-20 bg-gradient-to-b from-[#070E1A]/65 via-[#070E1A]/20 to-transparent" />
            {/* Compact bottom edge fade into #070E1A content */}
            <div className="absolute inset-x-0 bottom-0 h-20 bg-gradient-to-t from-[#070E1A] via-[#070E1A]/45 to-transparent" />
          </div>

          <Header
            spots={SPOTS}
            selectedSpot={forecast.spot}
            onSelectSpot={handleSelectSpot}
            activeProfile={profileConfig.activeProfile}
            onOpenProfileDrawer={() => setDrawerOpen(true)}
            dropdownOpen={spotMenuOpen}
            onDropdownOpenChange={setSpotMenuOpen}
            fetchedAt={forecast.fetchedAt}
            nowTick={nowTick}
            dataSource={forecast.source}
            isRefreshing={isRefreshing}
            isOffline={isOffline}
            onRefresh={handleManualRefresh}
          />

          {/* Compact Coastal Weather Pill in bottom-left corner of the banner */}
          <div className="relative z-10 px-3 pb-7">
            <div className="inline-flex max-w-full flex-wrap items-center gap-x-2.5 gap-y-1 rounded-full border border-white/15 bg-[#070E1A]/55 px-3 py-1.5 text-[11.5px] text-slate-100 shadow-lg shadow-black/30 backdrop-blur-md">
              <span className="inline-flex items-center gap-1.5">
                <WeatherIcon
                  code={panoWeatherCode}
                  isNight={panoIsNight}
                  className="h-4 w-4"
                />
                {panoTemp !== null ? (
                  <span className="tnum font-bold text-white">{Math.round(panoTemp)}°C</span>
                ) : (
                  <span className="font-medium text-slate-200">
                    {getWeatherLabel(panoWeatherCode, panoIsNight)}
                  </span>
                )}
              </span>

              {panoRainMm !== null && (
                <>
                  <span className="text-white/25">·</span>
                  <span className="tnum inline-flex items-center gap-1 font-semibold text-sky-300">
                    <CloudRain className="h-3.5 w-3.5 text-sky-400" aria-hidden="true" />
                    {panoRainMm.toFixed(1)} mm
                  </span>
                </>
              )}

              <span className="text-white/25">·</span>

              <span className="tnum inline-flex items-center gap-1 font-semibold text-slate-100">
                <Wind className="h-3.5 w-3.5 text-amber-300/90" aria-hidden="true" />
                <span>{Math.round(panoWindSpeed)}</span>
                <span className="text-[10px] font-medium text-slate-300">km/h</span>
                {panoWindDir && (
                  <span className="text-[10px] font-semibold text-slate-300">{panoWindDir}</span>
                )}
              </span>
            </div>
          </div>
        </section>

        {/* Active AEMET Coastal Alerts Banner (0 px when empty) */}
        <CoastalAlertBanner alerts={forecast.coastalAlerts} />

        {/* 2. Selected-Day Glass Hero Card (starts below port banner with subtle -mt-5 blend) */}
        <section
          aria-label="Resumen del día seleccionado"
          className={`relative z-10 px-3 pb-1 ${
            forecast.coastalAlerts && forecast.coastalAlerts.length > 0 ? 'mt-2' : '-mt-5'
          }`}
        >
          <div className="relative overflow-hidden rounded-2xl border border-white/15 bg-[#0B1120]/55 shadow-lg shadow-black/30 backdrop-blur-md">
            {/* Subtle top sea-state accent hairline */}
            <span className={`absolute inset-x-0 top-0 h-[2.5px] ${activeTl.bar}`} />

            <div className="px-3 pb-2.5 pt-3">
              {/* Top row: Date + Sea Verdict + Neutral Ensemble Reliability trigger */}
              <div className="flex items-center justify-between gap-2">
                <div className="flex min-w-0 items-center gap-2">
                  <h2 className="truncate text-[14.5px] font-bold tracking-tight text-white">
                    {activeDay.fullLabel}
                  </h2>
                  <span
                    className={`shrink-0 rounded-full border px-2 py-0.5 text-[10px] font-bold leading-none ${activeTl.badge}`}
                  >
                    {activeTl.label}
                  </span>
                </div>

                <button
                  type="button"
                  onClick={() => setReliabilityOpen(true)}
                  className="inline-flex shrink-0 items-center gap-1.5 rounded-full border border-white/15 bg-[#070E1A]/55 px-2 py-1 text-slate-100 transition-colors hover:border-white/30 hover:bg-[#0B1120]/80 active:scale-[0.97]"
                  aria-label={`Ver detalle de ${activeRel.label}`}
                >
                  <ReliabilitySignalBars level={activeDay.reliability} size="xs" />
                  <span className="tnum text-[10.5px] font-semibold leading-none text-slate-100">
                    {hasConfidenceScore
                      ? `${Math.round(activeDay.confidenceScore!)}%`
                      : getShortReliabilityLabel(activeDay.reliability)}
                  </span>
                  <Info className="h-3 w-3 text-slate-400" aria-hidden="true" />
                </button>
              </div>

              {/* 4 Large KPIs: Ola, Periodo, Potencia, Viento */}
              <div className="mt-2.5 grid grid-cols-4 gap-1.5">
                <div className="rounded-xl border border-white/10 bg-[#070E1A]/45 px-1.5 py-2 text-center">
                  <div className="text-[9px] font-semibold uppercase tracking-wider text-slate-400">
                    Ola
                  </div>
                  <div className={`tnum mt-0.5 text-[16px] font-extrabold leading-none ${waveKpiTone}`}>
                    {activeDay.maxWave.toFixed(1)}
                    <span className="ml-0.5 text-[9.5px] font-semibold text-slate-400">m</span>
                  </div>
                </div>

                <div className="rounded-xl border border-white/10 bg-[#070E1A]/45 px-1.5 py-2 text-center">
                  <div className="text-[9px] font-semibold uppercase tracking-wider text-slate-400">
                    Periodo
                  </div>
                  <div className={`tnum mt-0.5 text-[16px] font-extrabold leading-none ${periodKpiTone}`}>
                    {Math.round(activeDay.avgPeriod)}
                    <span className="ml-0.5 text-[9.5px] font-semibold text-slate-400">s</span>
                  </div>
                </div>

                <div className="rounded-xl border border-white/10 bg-[#070E1A]/45 px-1.5 py-2 text-center">
                  <div className="text-[9px] font-semibold uppercase tracking-wider text-slate-400">
                    Potencia
                  </div>
                  <div className={`tnum mt-0.5 text-[15px] font-extrabold leading-none ${powerKpiTone}`}>
                    {Math.round(activeDay.maxPower)}
                    <span className="ml-0.5 text-[8.5px] font-semibold text-slate-400">kW/m</span>
                  </div>
                </div>

                <div className="rounded-xl border border-white/10 bg-[#070E1A]/45 px-1.5 py-2 text-center">
                  <div className="text-[9px] font-semibold uppercase tracking-wider text-slate-400">
                    Viento
                  </div>
                  <div className={`tnum mt-0.5 text-[15px] font-extrabold leading-none ${windKpiTone}`}>
                    {Math.round(activeDay.maxWind)}
                    <span className="ml-0.5 text-[8.5px] font-semibold text-slate-400">km/h</span>
                  </div>
                </div>
              </div>

              {/* Compact Daily Weather Range + Tide Coefficient */}
              <div className="mt-2 flex flex-wrap items-center justify-between gap-x-2 gap-y-1 text-[11px]">
                {hasDayTemp || hasDayRain || activeDay.weatherCode ? (
                  <div className="flex min-w-0 items-center gap-2 text-slate-200">
                    <span className="inline-flex items-center gap-1">
                      <WeatherIcon
                        code={activeDay.weatherCode}
                        isNight={false}
                        className="h-3.5 w-3.5"
                      />
                      {activeDay.weatherCode && (
                        <span className="truncate font-medium">
                          {getWeatherLabel(activeDay.weatherCode, false)}
                        </span>
                      )}
                    </span>
                    {hasDayTemp && (
                      <span className="tnum shrink-0 font-bold text-slate-100">
                        {hasDayTempMin && hasDayTempMax
                          ? `${Math.round(activeDay.tempMin!)}° / ${Math.round(activeDay.tempMax!)}°C`
                          : `${Math.round((activeDay.tempMax ?? activeDay.tempMin)!)}°C`}
                      </span>
                    )}
                    {hasDayRain && (
                      <span className="tnum shrink-0 font-semibold text-sky-300">
                        {activeDay.precipitationSumMm!.toFixed(1)} mm
                      </span>
                    )}
                  </div>
                ) : (
                  <span className="text-[10.5px] font-medium text-slate-300">
                    {forecast.spot.orientation} · Rango {activeDay.minWave.toFixed(1)}–
                    {activeDay.maxWave.toFixed(1)} m
                  </span>
                )}

                <span className="tnum shrink-0 rounded-md border border-white/10 bg-[#070E1A]/50 px-1.5 py-0.5 text-[10px] font-semibold text-slate-200">
                  Coef. {activeDay.tideCoeff}
                </span>
              </div>
            </div>

            {/* Integrated Live Buoy Strip (Day 0 only, hidden when stale or unavailable) */}
            {liveBuoy && (
              <div className="flex items-center justify-between gap-2 border-t border-white/10 bg-[#070E1A]/45 px-3 py-1.5 text-[10.5px] text-slate-300">
                <div className="flex min-w-0 items-center gap-1.5 overflow-hidden">
                  <Radio className="h-3 w-3 shrink-0 text-cyan-400" />
                  <span className="truncate font-semibold text-slate-100">{buoyStationLabel}</span>
                  <span className="tnum flex shrink-0 items-center gap-1.5 text-slate-200">
                    {isFiniteNum(liveBuoy.waveHeight) && (
                      <span>{liveBuoy.waveHeight.toFixed(1)} m</span>
                    )}
                    {isFiniteNum(liveBuoy.wavePeriod) && (
                      <span className="text-slate-400">{Math.round(liveBuoy.wavePeriod)} s</span>
                    )}
                    {isFiniteNum(liveBuoy.waterTemp) && (
                      <span className="font-semibold text-cyan-300">
                        {liveBuoy.waterTemp.toFixed(1)}°C
                      </span>
                    )}
                  </span>
                </div>
                {forecast.nowcastApplied === true ? (
                  <span className="shrink-0 rounded-full border border-cyan-500/35 bg-cyan-500/15 px-1.5 py-0.5 text-[9.5px] font-bold leading-none text-cyan-200">
                    Calibrado
                  </span>
                ) : (
                  <ChevronRight className="h-3 w-3 shrink-0 text-slate-500" aria-hidden="true" />
                )}
              </div>
            )}
          </div>
        </section>

        {/* 3. 16-Day Traffic-Light Strip (placed below Hero Card) */}
        <DayStrip
          items={dayItems}
          activeDayIndex={activeDayIndex}
          onSelectDay={handleSelectDay}
        />

        {/* 4. Synchronized Tide Curve + Hourly Table (higher opacity for crisp readability) */}
        <main className="flex-1">
          <ForecastTable
            spot={forecast.spot}
            days={forecast.days}
            slots={forecast.slots}
            tideSamples={forecast.tideSamples}
            tideExtremes={forecast.tideExtremes}
            profileConfig={profileConfig}
            scrollTargetDay={scrollTargetDay}
            onVisibleDayChange={setActiveDayIndex}
            onSelectSlot={setSelectedSlot}
            selectedSlot={selectedSlot}
          />
        </main>

        {/* Minimal Coastal Glass Footer */}
        <footer className="border-t border-white/10 bg-[#0B1120]/75 px-3 py-3 text-[10px] text-slate-400 backdrop-blur-md">
          <div className="flex items-center justify-between gap-2">
            <span className="tnum shrink-0 font-medium text-slate-300">{forecast.spot.coords}</span>
            <span className="truncate rounded-md border border-white/10 bg-[#070E1A]/60 px-1.5 py-0.5 font-semibold text-sky-300">
              {sourceLabel}
            </span>
          </div>
          <div className="mt-1 flex items-center justify-between gap-2 text-slate-400">
            <span className="truncate">{tideFooterLabel} · Flechas en dirección de avance</span>
            <span className="tnum shrink-0">Act. {forecast.generatedAt}</span>
          </div>
        </footer>

        {/* Native-Style Fixed Bottom Navigation Bar */}
        <nav
          aria-label="Navegación principal"
          className="fixed inset-x-0 bottom-0 z-30 border-t border-white/10 bg-[#070E1A]/85 shadow-2xl shadow-black/80 backdrop-blur-xl"
          style={{ paddingBottom: 'max(0.5rem, env(safe-area-inset-bottom))' }}
        >
          <div className="mx-auto flex max-w-md items-center justify-between gap-1 px-2.5 pt-2">
            <button
              type="button"
              onClick={handleScrollToTop}
              className={`flex min-w-[54px] flex-col items-center gap-0.5 rounded-xl px-2 py-1 transition-colors active:scale-95 ${
                isForecastNavActive ? 'text-sky-300' : 'text-slate-400 hover:text-slate-200'
              }`}
            >
              <Waves className="h-4 w-4" />
              <span className="text-[10px] font-semibold leading-none">Previsión</span>
            </button>

            <button
              type="button"
              data-spot-toggle="true"
              onClick={handleToggleSpotsFromNav}
              aria-expanded={spotMenuOpen}
              className={`flex min-w-[50px] flex-col items-center gap-0.5 rounded-xl px-2 py-1 transition-colors active:scale-95 ${
                spotMenuOpen ? 'text-sky-300' : 'text-slate-400 hover:text-slate-200'
              }`}
            >
              <MapPin className="h-4 w-4" />
              <span className="text-[10px] font-semibold leading-none">Spots</span>
            </button>

            <button
              type="button"
              onClick={handleOpenBestSpot}
              className={`inline-flex shrink-0 items-center gap-1.5 rounded-full border px-3 py-2 text-[11px] font-bold shadow-md transition-all active:scale-[0.97] ${
                bestSpotOpen
                  ? 'border-sky-300/70 bg-sky-500/30 text-white shadow-sky-900/60'
                  : 'border-sky-400/40 bg-sky-500/20 text-sky-100 shadow-black/40 hover:border-sky-300/60 hover:bg-sky-500/25'
              }`}
            >
              <Compass className="h-3.5 w-3.5 text-sky-300" />
              <span>Mejor spot hoy</span>
            </button>

            <button
              type="button"
              onClick={handleOpenSettingsFromNav}
              className={`flex min-w-[52px] flex-col items-center gap-0.5 rounded-xl px-2 py-1 transition-colors active:scale-95 ${
                drawerOpen ? 'text-sky-300' : 'text-slate-400 hover:text-slate-200'
              }`}
            >
              <SlidersHorizontal className="h-4 w-4" />
              <span className="text-[10px] font-semibold leading-none">Ajustes</span>
            </button>
          </div>
        </nav>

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
