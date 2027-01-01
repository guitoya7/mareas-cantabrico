import {
  Cloud,
  CloudLightning,
  CloudMoon,
  CloudRain,
  CloudRainWind,
  CloudSun,
  Moon,
  Sun,
} from 'lucide-react';
import type { ReliabilityLevel, WeatherCode } from '../types/forecast';

interface WeatherIconProps {
  code?: WeatherCode | null;
  isNight?: boolean;
  className?: string;
}

/**
 * Renders a crisp coastal sky icon for the given normalized `WeatherCode`,
 * respecting day/night for clear and partly-cloudy skies, and cleanly falling
 * back to the classic Sun/Moon icon when weather data is unavailable.
 */
export function WeatherIcon({ code, isNight = false, className = 'h-3.5 w-3.5' }: WeatherIconProps) {
  switch (code) {
    case 'clear':
      return isNight ? (
        <Moon className={`shrink-0 text-indigo-300 ${className}`} aria-hidden="true" />
      ) : (
        <Sun className={`shrink-0 text-amber-300 ${className}`} aria-hidden="true" />
      );
    case 'partly-cloudy':
      return isNight ? (
        <CloudMoon className={`shrink-0 text-indigo-200 ${className}`} aria-hidden="true" />
      ) : (
        <CloudSun className={`shrink-0 text-amber-200 ${className}`} aria-hidden="true" />
      );
    case 'cloudy':
      return <Cloud className={`shrink-0 text-slate-300 ${className}`} aria-hidden="true" />;
    case 'rain':
      return <CloudRain className={`shrink-0 text-sky-300 ${className}`} aria-hidden="true" />;
    case 'heavy-rain':
      return <CloudRainWind className={`shrink-0 text-blue-300 ${className}`} aria-hidden="true" />;
    case 'storm':
      return <CloudLightning className={`shrink-0 text-amber-300 ${className}`} aria-hidden="true" />;
    default:
      return isNight ? (
        <Moon className={`shrink-0 text-indigo-400/80 ${className}`} aria-hidden="true" />
      ) : (
        <Sun className={`shrink-0 text-amber-300/90 ${className}`} aria-hidden="true" />
      );
  }
}

export function getWeatherLabel(code?: WeatherCode | null, isNight = false): string {
  switch (code) {
    case 'clear':
      return isNight ? 'Despejado' : 'Soleado';
    case 'partly-cloudy':
      return 'Intervalos nubosos';
    case 'cloudy':
      return 'Nuboso';
    case 'rain':
      return 'Lluvia';
    case 'heavy-rain':
      return 'Lluvia fuerte';
    case 'storm':
      return 'Tormenta';
    default:
      return isNight ? 'Noche' : 'Día';
  }
}

export function getShortReliabilityLabel(level: ReliabilityLevel): string {
  switch (level) {
    case 'high':
      return 'Alta';
    case 'medium':
      return 'Media';
    case 'low':
      return 'Baja';
  }
}

interface ReliabilitySignalBarsProps {
  level: ReliabilityLevel;
  size?: 'xs' | 'sm';
  className?: string;
}

/**
 * Neutral signal-strength indicator for ensemble model agreement.
 * Intentionally avoids green/amber/red traffic-light hues so it never
 * visually clashes with sea-state status accents.
 */
export function ReliabilitySignalBars({
  level,
  size = 'sm',
  className = '',
}: ReliabilitySignalBarsProps) {
  const activeCount = level === 'high' ? 3 : level === 'medium' ? 2 : 1;
  const barWidths = size === 'xs' ? 'w-[2.5px]' : 'w-[3px]';
  const heights = size === 'xs' ? ['h-[5px]', 'h-[8px]', 'h-[11px]'] : ['h-[6px]', 'h-[9px]', 'h-[12px]'];
  const activeTone = 'bg-slate-200';
  const inactiveTone = 'bg-slate-600/55';

  return (
    <span
      className={`inline-flex shrink-0 items-end gap-[2px] ${className}`}
      aria-hidden="true"
    >
      {heights.map((h, i) => (
        <span
          key={h}
          className={`${barWidths} ${h} rounded-[1px] transition-colors ${
            i < activeCount ? activeTone : inactiveTone
          }`}
        />
      ))}
    </span>
  );
}
