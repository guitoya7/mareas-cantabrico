import { useState } from 'react';
import { AlertTriangle, ChevronDown, ChevronUp, Clock } from 'lucide-react';
import type { CoastalAlert, CoastalAlertLevel } from '../types/forecast';

interface CoastalAlertBannerProps {
  alerts?: CoastalAlert[] | null;
}

const LEVEL_PRIORITY: Record<CoastalAlertLevel, number> = {
  yellow: 1,
  orange: 2,
  red: 3,
};

const LEVEL_STYLES: Record<
  CoastalAlertLevel,
  {
    bar: string;
    panel: string;
    icon: string;
    badge: string;
    label: string;
  }
> = {
  yellow: {
    bar: 'border-amber-500/35 bg-amber-500/12 text-amber-100 hover:bg-amber-500/18',
    panel: 'border-amber-500/25 bg-[#191712]',
    icon: 'text-amber-400',
    badge: 'border-amber-400/40 bg-amber-500/20 text-amber-200',
    label: 'Aviso amarillo',
  },
  orange: {
    bar: 'border-orange-500/40 bg-orange-500/15 text-orange-100 hover:bg-orange-500/22',
    panel: 'border-orange-500/30 bg-[#1E1510]',
    icon: 'text-orange-400',
    badge: 'border-orange-400/45 bg-orange-500/25 text-orange-200',
    label: 'Aviso naranja',
  },
  red: {
    bar: 'border-rose-500/45 bg-rose-500/18 text-rose-100 hover:bg-rose-500/25',
    panel: 'border-rose-500/35 bg-[#201218]',
    icon: 'text-rose-400',
    badge: 'border-rose-400/50 bg-rose-500/25 text-rose-100',
    label: 'Aviso rojo',
  },
};

function formatAlertTimestamp(raw?: string | null): string | null {
  if (!raw || typeof raw !== 'string') return null;
  const parsed = new Date(raw);
  if (Number.isNaN(parsed.getTime())) return raw;
  return parsed.toLocaleString('es-ES', {
    day: '2-digit',
    month: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  });
}

export function CoastalAlertBanner({ alerts }: CoastalAlertBannerProps) {
  const [expanded, setExpanded] = useState(false);

  if (!alerts || alerts.length === 0) {
    return null;
  }

  const sortedAlerts = [...alerts].sort(
    (a, b) => (LEVEL_PRIORITY[b.level] ?? 0) - (LEVEL_PRIORITY[a.level] ?? 0)
  );
  const topAlert = sortedAlerts[0];
  const topStyle = LEVEL_STYLES[topAlert.level] ?? LEVEL_STYLES.yellow;
  const extraCount = sortedAlerts.length - 1;

  return (
    <section
      aria-label="Avisos costeros AEMET"
      className="border-b border-[#1E293B] bg-[#0B1120]"
    >
      <button
        type="button"
        onClick={() => setExpanded((prev) => !prev)}
        aria-expanded={expanded}
        className={`flex w-full items-center justify-between gap-2 border-b px-3 py-1.5 text-left text-[11px] transition-colors ${topStyle.bar}`}
      >
        <div className="flex min-w-0 items-center gap-2">
          <AlertTriangle className={`h-3.5 w-3.5 shrink-0 ${topStyle.icon}`} />
          <span className="truncate font-semibold leading-tight">
            {topAlert.headline || topAlert.phenomenon}
          </span>
          {extraCount > 0 && (
            <span
              className={`tnum shrink-0 rounded-full border px-1.5 py-0.25 text-[9.5px] font-bold leading-tight ${topStyle.badge}`}
            >
              +{extraCount}
            </span>
          )}
        </div>
        <span className="shrink-0 opacity-80">
          {expanded ? <ChevronUp className="h-3.5 w-3.5" /> : <ChevronDown className="h-3.5 w-3.5" />}
        </span>
      </button>

      {expanded && (
        <div className={`space-y-2 border-t px-3 py-2.5 text-[11px] ${topStyle.panel}`}>
          {sortedAlerts.map((alert, idx) => {
            const style = LEVEL_STYLES[alert.level] ?? LEVEL_STYLES.yellow;
            const onsetLabel = formatAlertTimestamp(alert.onset);
            const expiresLabel = formatAlertTimestamp(alert.expires);
            const validityText =
              onsetLabel && expiresLabel
                ? `${onsetLabel} – ${expiresLabel}`
                : onsetLabel
                  ? `Desde ${onsetLabel}`
                  : expiresLabel
                    ? `Hasta ${expiresLabel}`
                    : 'Vigencia activa';

            return (
              <div
                key={`${alert.level}-${alert.phenomenon}-${alert.onset ?? idx}`}
                className="rounded-lg border border-[#1E293B]/80 bg-[#0B1120]/80 p-2.5"
              >
                <div className="flex flex-wrap items-center justify-between gap-1.5">
                  <span className="font-bold text-slate-100">{alert.phenomenon}</span>
                  <span
                    className={`rounded-full border px-1.5 py-0.5 text-[9.5px] font-bold leading-none ${style.badge}`}
                  >
                    {style.label}
                  </span>
                </div>

                {alert.headline && alert.headline !== alert.phenomenon && (
                  <p className="mt-1 text-[11px] leading-snug text-slate-300">{alert.headline}</p>
                )}

                <div className="mt-1.5 flex flex-wrap items-center justify-between gap-2 text-[10px] text-slate-400">
                  <span className="tnum inline-flex items-center gap-1">
                    <Clock className="h-3 w-3 shrink-0 text-slate-500" />
                    <span>{validityText}</span>
                  </span>
                  <span className="rounded bg-[#131C31] px-1.5 py-0.5 font-semibold text-slate-300 ring-1 ring-[#1E293B]">
                    Fuente: {alert.source || 'AEMET'}
                  </span>
                </div>
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
}
