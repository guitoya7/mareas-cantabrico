import { useEffect, useRef } from 'react';
import type {
  ForecastDaySummary,
  ForecastSlot,
  PressureTrend,
  Spot,
  TideExtreme,
  TideSample,
  UserProfileConfig,
} from '../types/forecast';
import {
  degToCompass,
  evaluateSlotStatus,
  getPeriodHeatmapStyle,
  getPowerHeatmapStyle,
  getPressureHeatmapStyle,
  getTrafficLightStyles,
  getWaveHeatmapStyle,
  getWindHeatmapStyle,
} from '../utils/forecastRules';
import { TideCurveSvg } from './TideCurveSvg';
import { WeatherIcon } from './WeatherVisuals';

export const FORECAST_COL_WIDTH = 52;
const SLOTS_PER_DAY = 8;
const DAY_WIDTH = FORECAST_COL_WIDTH * SLOTS_PER_DAY;
const STICKY_LABEL_WIDTH = 72;

interface ForecastTableProps {
  spot: Spot;
  days: ForecastDaySummary[];
  slots: ForecastSlot[];
  tideSamples: TideSample[];
  tideExtremes: TideExtreme[];
  profileConfig: UserProfileConfig;
  scrollTargetDay: { dayIndex: number; seq: number } | null;
  onVisibleDayChange: (dayIndex: number) => void;
  onSelectSlot?: (slot: ForecastSlot) => void;
  selectedSlot?: ForecastSlot | null;
}

function isFiniteNum(value: number | null | undefined): value is number {
  return typeof value === 'number' && Number.isFinite(value);
}

/**
 * Custom crisp SVG direction arrow.
 * Meteorological degrees indicate where swell/wind comes FROM,
 * so rotating by (deg + 180) points in the direction of travel.
 */
function DirectionArrow({
  deg,
  colorClass,
  size = 12,
}: {
  deg: number;
  colorClass: string;
  size?: number;
}) {
  const travelDeg = (deg + 180) % 360;
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 16 16"
      className={`shrink-0 ${colorClass}`}
      style={{ transform: `rotate(${travelDeg}deg)` }}
      aria-label={`Dirección ${degToCompass(deg)}`}
    >
      <path d="M8 1.5L12.6 13.5L8 10.6L3.4 13.5L8 1.5Z" fill="currentColor" />
    </svg>
  );
}

function PressureTrendGlyph({ trend }: { trend: PressureTrend }) {
  if (trend === 'up') {
    return (
      <span className="font-bold text-emerald-400" title="Presión subiendo">
        ↑
      </span>
    );
  }
  if (trend === 'down') {
    return (
      <span className="font-bold text-rose-400" title="Presión bajando">
        ↓
      </span>
    );
  }
  return (
    <span className="font-semibold text-slate-500" title="Presión estable">
      →
    </span>
  );
}

export function ForecastTable({
  spot,
  days,
  slots,
  tideSamples,
  tideExtremes,
  profileConfig,
  scrollTargetDay,
  onVisibleDayChange,
  onSelectSlot,
  selectedSlot = null,
}: ForecastTableProps) {
  const scrollRef = useRef<HTMLDivElement>(null);
  const programmaticScrollUntilRef = useRef<number>(0);
  const lastReportedDayRef = useRef<number>(0);

  // Smooth scroll directly to the selected day when user taps a card in the top strip
  useEffect(() => {
    if (!scrollTargetDay || !scrollRef.current) return;
    const targetLeft = scrollTargetDay.dayIndex * DAY_WIDTH;
    programmaticScrollUntilRef.current = Date.now() + 650;
    lastReportedDayRef.current = scrollTargetDay.dayIndex;
    scrollRef.current.scrollTo({
      left: targetLeft,
      behavior: 'smooth',
    });
  }, [scrollTargetDay]);

  const handleScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    if (Date.now() < programmaticScrollUntilRef.current) return;

    const currentDay = Math.max(
      0,
      Math.min(days.length - 1, Math.round(el.scrollLeft / DAY_WIDTH))
    );
    if (currentDay !== lastReportedDayRef.current) {
      lastReportedDayRef.current = currentDay;
      onVisibleDayChange(currentDay);
    }
  };

  const totalGridWidth = slots.length * FORECAST_COL_WIDTH;
  const selectedSlotIndex = selectedSlot?.index ?? null;
  const isInteractive = Boolean(onSelectSlot);

  const getSlotInteractiveClass = (slotIndex: number) => {
    const isSelected = selectedSlotIndex === slotIndex;
    return [
      isInteractive
        ? 'cursor-pointer transition-colors hover:bg-[#1B2742]/75 active:bg-[#1E293B]'
        : '',
      isSelected ? 'bg-sky-500/[0.10] ring-1 ring-inset ring-sky-400/45' : '',
    ]
      .filter(Boolean)
      .join(' ');
  };

  const getCellBg = (slot: ForecastSlot, altRow: boolean) => {
    if (selectedSlotIndex === slot.index) return '';
    if (slot.isNight) return altRow ? 'bg-[#0D1425]' : 'bg-[#0B1120]';
    return altRow ? 'bg-[#131C31]/75' : 'bg-[#0F172A]';
  };

  return (
    <section
      aria-label="Tabla horaria sincronizada de mareas, tiempo, oleaje y viento"
      className="relative border-t border-slate-800/75 bg-[#0B1120]"
    >
      <div ref={scrollRef} onScroll={handleScroll} className="forecast-scroll overflow-x-auto">
        <div className="relative" style={{ width: STICKY_LABEL_WIDTH + totalGridWidth }}>
          {/* ROW 1: Synchronized Tide Curve SVG */}
          <div className="flex border-b border-slate-800/80 bg-[#0B1120]">
            <div
              style={{ width: STICKY_LABEL_WIDTH }}
              className="sticky left-0 z-20 flex shrink-0 flex-col justify-between border-r border-slate-800/80 bg-[#0F172A]/95 px-2 py-2.5 backdrop-blur-sm"
            >
              <div>
                <div className="text-[11px] font-bold leading-tight text-sky-300">Marea</div>
                <div className="text-[9px] font-medium text-slate-400">metros</div>
              </div>
              <div className="space-y-0.5 text-[9px] text-slate-400">
                <div className="flex items-center gap-1">
                  <span className="h-1.5 w-1.5 rounded-full bg-sky-400" />
                  Pleamar
                </div>
                <div className="flex items-center gap-1">
                  <span className="h-1.5 w-1.5 rounded-full bg-slate-400" />
                  Bajamar
                </div>
              </div>
            </div>
            <div className="shrink-0" style={{ width: totalGridWidth }}>
              <TideCurveSvg
                samples={tideSamples}
                extremes={tideExtremes}
                totalSlots={slots.length}
                colWidth={FORECAST_COL_WIDTH}
                height={108}
                days={days}
                selectedSlot={selectedSlot}
              />
            </div>
          </div>

          {/* ROW 2: Hour + Coastal Sky Icon + Air Temp + Rain */}
          <div className="flex border-b border-slate-800/80">
            <div
              style={{ width: STICKY_LABEL_WIDTH }}
              className="sticky left-0 z-20 flex shrink-0 flex-col justify-center border-r border-slate-800/80 bg-[#0F172A] px-2 py-2"
            >
              <span className="text-[11px] font-bold leading-tight text-slate-100">Hora</span>
              <span className="text-[9px] text-slate-400">cielo · °C</span>
              {isInteractive && (
                <span className="mt-0.5 text-[8px] font-medium text-sky-400/80">Toca col.</span>
              )}
            </div>
            <div className="flex">
              {slots.map((slot) => {
                const isDayStart = slot.hour === 0 && slot.index > 0;
                const slotStatus = evaluateSlotStatus(slot, profileConfig, spot);
                const tl = getTrafficLightStyles(slotStatus);
                const hasTemp = isFiniteNum(slot.airTemp);
                const hasRain = isFiniteNum(slot.precipitationMm) && slot.precipitationMm >= 0.3;

                return (
                  <button
                    key={slot.index}
                    type="button"
                    onClick={onSelectSlot ? () => onSelectSlot(slot) : undefined}
                    aria-label={`Ver detalle ${String(slot.hour).padStart(2, '0')}:00`}
                    style={{ width: FORECAST_COL_WIDTH }}
                    className={`relative flex shrink-0 flex-col items-center justify-center gap-0.5 pb-1.5 pt-2 focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-sky-400 ${
                      slot.isNight
                        ? 'bg-[#0B1120] text-slate-400'
                        : 'bg-[#131C31] text-slate-100'
                    } ${
                      isDayStart ? 'border-l border-slate-700/85' : 'border-l border-slate-800/60'
                    } ${getSlotInteractiveClass(slot.index)}`}
                  >
                    {/* Thin 2.5px top sea-state semaphore bar */}
                    <span
                      className={`absolute inset-x-0 top-0 h-[2.5px] ${tl.bar} ${
                        slot.isNight ? 'opacity-45' : 'opacity-95'
                      }`}
                    />

                    <span className="tnum text-[11px] font-bold leading-none">
                      {String(slot.hour).padStart(2, '0')}h
                    </span>

                    <div className="mt-0.5 flex items-center gap-0.5">
                      <WeatherIcon
                        code={slot.weatherCode}
                        isNight={slot.isNight}
                        className="h-3.5 w-3.5"
                      />
                      {hasTemp && (
                        <span className="tnum text-[10px] font-semibold leading-none text-slate-200">
                          {Math.round(slot.airTemp!)}°
                        </span>
                      )}
                    </div>

                    {hasRain && (
                      <span className="tnum text-[8.5px] font-semibold leading-none text-sky-400">
                        {slot.precipitationMm!.toFixed(1)}mm
                      </span>
                    )}
                  </button>
                );
              })}
            </div>
          </div>

          {/* ROW 3: Wave Height (m) + Direction SVG Arrow */}
          <div className="flex border-b border-slate-800/75">
            <div
              style={{ width: STICKY_LABEL_WIDTH }}
              className="sticky left-0 z-20 flex shrink-0 flex-col justify-center border-r border-slate-800/80 bg-[#0F172A] px-2 py-2"
            >
              <span className="text-[11px] font-bold leading-tight text-slate-100">Ola</span>
              <span className="text-[9px] text-slate-400">m · dir</span>
            </div>
            <div className="flex">
              {slots.map((slot) => {
                const isDayStart = slot.hour === 0 && slot.index > 0;
                const hm = getWaveHeatmapStyle(slot.waveHeight);
                return (
                  <div
                    key={slot.index}
                    onClick={onSelectSlot ? () => onSelectSlot(slot) : undefined}
                    style={{ width: FORECAST_COL_WIDTH }}
                    className={`relative flex shrink-0 flex-col items-center justify-center gap-1 py-2 ${getCellBg(
                      slot,
                      false
                    )} ${
                      isDayStart ? 'border-l border-slate-700/85' : 'border-l border-slate-800/55'
                    } ${getSlotInteractiveClass(slot.index)}`}
                  >
                    <span className={`absolute inset-x-1.5 top-0 h-[2px] rounded-b-full ${hm.bar}`} />
                    <span className={`tnum text-[13px] font-extrabold leading-none ${hm.text}`}>
                      {slot.waveHeight.toFixed(1)}
                    </span>
                    <div className="flex items-center gap-0.5">
                      <DirectionArrow deg={slot.waveDirection} colorClass="text-sky-300/90" size={11} />
                      <span className="text-[8.5px] font-semibold text-slate-400">
                        {degToCompass(slot.waveDirection)}
                      </span>
                    </div>
                  </div>
                );
              })}
            </div>
          </div>

          {/* ROW 4: Period (s) */}
          <div className="flex border-b border-slate-800/75">
            <div
              style={{ width: STICKY_LABEL_WIDTH }}
              className="sticky left-0 z-20 flex shrink-0 flex-col justify-center border-r border-slate-800/80 bg-[#0F172A] px-2 py-2"
            >
              <span className="text-[11px] font-bold leading-tight text-slate-100">Periodo</span>
              <span className="text-[9px] text-slate-400">seg</span>
            </div>
            <div className="flex">
              {slots.map((slot) => {
                const isDayStart = slot.hour === 0 && slot.index > 0;
                const hm = getPeriodHeatmapStyle(slot.wavePeriod);
                return (
                  <div
                    key={slot.index}
                    onClick={onSelectSlot ? () => onSelectSlot(slot) : undefined}
                    style={{ width: FORECAST_COL_WIDTH }}
                    className={`flex shrink-0 items-center justify-center py-2 ${getCellBg(
                      slot,
                      true
                    )} ${
                      isDayStart ? 'border-l border-slate-700/85' : 'border-l border-slate-800/55'
                    } ${getSlotInteractiveClass(slot.index)}`}
                  >
                    <span className={`tnum text-[12px] font-bold ${hm.text}`}>
                      {Math.round(slot.wavePeriod)}
                      <span className="text-[9px] font-medium text-slate-500">s</span>
                    </span>
                  </div>
                );
              })}
            </div>
          </div>

          {/* ROW 5: Wave Power (kW/m) */}
          <div className="flex border-b border-slate-800/75">
            <div
              style={{ width: STICKY_LABEL_WIDTH }}
              className="sticky left-0 z-20 flex shrink-0 flex-col justify-center border-r border-slate-800/80 bg-[#0F172A] px-2 py-2"
            >
              <span className="text-[11px] font-bold leading-tight text-slate-100">Potencia</span>
              <span className="text-[9px] text-slate-400">kW/m</span>
            </div>
            <div className="flex">
              {slots.map((slot) => {
                const isDayStart = slot.hour === 0 && slot.index > 0;
                const hm = getPowerHeatmapStyle(slot.wavePower);
                return (
                  <div
                    key={slot.index}
                    onClick={onSelectSlot ? () => onSelectSlot(slot) : undefined}
                    style={{ width: FORECAST_COL_WIDTH }}
                    className={`flex shrink-0 items-center justify-center py-2 ${getCellBg(
                      slot,
                      false
                    )} ${
                      isDayStart ? 'border-l border-slate-700/85' : 'border-l border-slate-800/55'
                    } ${getSlotInteractiveClass(slot.index)}`}
                  >
                    <span className={`tnum text-[12px] font-bold ${hm.text}`}>
                      {Math.round(slot.wavePower)}
                    </span>
                  </div>
                );
              })}
            </div>
          </div>

          {/* ROW 6: Wind / Gusts (km/h) + Direction SVG Arrow */}
          <div className="flex border-b border-slate-800/75">
            <div
              style={{ width: STICKY_LABEL_WIDTH }}
              className="sticky left-0 z-20 flex shrink-0 flex-col justify-center border-r border-slate-800/80 bg-[#0F172A] px-2 py-2"
            >
              <span className="text-[11px] font-bold leading-tight text-slate-100">Viento</span>
              <span className="text-[9px] text-slate-400">rach. km/h</span>
            </div>
            <div className="flex">
              {slots.map((slot) => {
                const isDayStart = slot.hour === 0 && slot.index > 0;
                const hm = getWindHeatmapStyle(slot.windSpeed);
                return (
                  <div
                    key={slot.index}
                    onClick={onSelectSlot ? () => onSelectSlot(slot) : undefined}
                    style={{ width: FORECAST_COL_WIDTH }}
                    className={`relative flex shrink-0 flex-col items-center justify-center gap-0.5 py-2 ${getCellBg(
                      slot,
                      true
                    )} ${
                      isDayStart ? 'border-l border-slate-700/85' : 'border-l border-slate-800/55'
                    } ${getSlotInteractiveClass(slot.index)}`}
                  >
                    <span className={`absolute inset-x-1.5 top-0 h-[2px] rounded-b-full ${hm.bar}`} />
                    <span className={`tnum text-[12.5px] font-extrabold leading-none ${hm.text}`}>
                      {Math.round(slot.windSpeed)}
                    </span>
                    <span className="tnum text-[10px] font-semibold leading-none text-slate-400">
                      {Math.round(slot.windGust)}
                    </span>
                    <div className="mt-0.5 flex items-center gap-0.5">
                      <DirectionArrow
                        deg={slot.windDirection}
                        colorClass="text-amber-300/90"
                        size={11}
                      />
                      <span className="text-[8px] font-semibold text-slate-400">
                        {degToCompass(slot.windDirection)}
                      </span>
                    </div>
                  </div>
                );
              })}
            </div>
          </div>

          {/* ROW 7: Atmospheric Pressure (hPa) + Trend Arrow */}
          <div className="flex">
            <div
              style={{ width: STICKY_LABEL_WIDTH }}
              className="sticky left-0 z-20 flex shrink-0 flex-col justify-center border-r border-slate-800/80 bg-[#0F172A] px-2 py-2"
            >
              <span className="text-[11px] font-bold leading-tight text-slate-100">Presión</span>
              <span className="text-[9px] text-slate-400">hPa</span>
            </div>
            <div className="flex">
              {slots.map((slot) => {
                const isDayStart = slot.hour === 0 && slot.index > 0;
                const hm = getPressureHeatmapStyle(slot.pressure);
                return (
                  <div
                    key={slot.index}
                    onClick={onSelectSlot ? () => onSelectSlot(slot) : undefined}
                    style={{ width: FORECAST_COL_WIDTH }}
                    className={`flex shrink-0 flex-col items-center justify-center gap-0.5 py-2 ${getCellBg(
                      slot,
                      false
                    )} ${
                      isDayStart ? 'border-l border-slate-700/85' : 'border-l border-slate-800/55'
                    } ${getSlotInteractiveClass(slot.index)}`}
                  >
                    <span className={`tnum text-[11px] font-bold leading-none ${hm.text}`}>
                      {Math.round(slot.pressure)}
                    </span>
                    <span className="text-[11px] leading-none">
                      <PressureTrendGlyph trend={slot.pressureTrend} />
                    </span>
                  </div>
                );
              })}
            </div>
          </div>
        </div>
      </div>
    </section>
  );
}
