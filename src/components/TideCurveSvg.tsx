import { useMemo } from 'react';
import type { ForecastDaySummary, ForecastSlot, TideExtreme, TideSample } from '../types/forecast';

interface TideCurveSvgProps {
  samples: TideSample[];
  extremes: TideExtreme[];
  totalSlots: number;
  colWidth: number;
  height?: number;
  days?: ForecastDaySummary[];
  selectedSlot?: ForecastSlot | null;
}

const MIN_TIDE_M = 0.0;
const MAX_TIDE_M = 4.7;
const PAD_TOP = 24;
const PAD_BOTTOM = 24;

/**
 * Converts a sequence of (x, y) points into a smooth Catmull-Rom cubic Bezier SVG path.
 */
function buildSmoothPath(points: Array<{ x: number; y: number }>): string {
  if (points.length === 0) return '';
  if (points.length === 1) return `M ${points[0].x.toFixed(1)} ${points[0].y.toFixed(1)}`;

  let d = `M ${points[0].x.toFixed(1)} ${points[0].y.toFixed(1)}`;
  for (let i = 0; i < points.length - 1; i++) {
    const p0 = points[Math.max(0, i - 1)];
    const p1 = points[i];
    const p2 = points[i + 1];
    const p3 = points[Math.min(points.length - 1, i + 2)];

    const cp1x = p1.x + (p2.x - p0.x) / 6;
    const cp1y = p1.y + (p2.y - p0.y) / 6;
    const cp2x = p2.x - (p3.x - p1.x) / 6;
    const cp2y = p2.y - (p3.y - p1.y) / 6;

    d += ` C ${cp1x.toFixed(1)} ${cp1y.toFixed(1)}, ${cp2x.toFixed(1)} ${cp2y.toFixed(1)}, ${p2.x.toFixed(
      1
    )} ${p2.y.toFixed(1)}`;
  }
  return d;
}

function interpolateTideAtHour(samples: TideSample[], hoursFromStart: number): number | null {
  if (samples.length === 0) return null;
  if (hoursFromStart <= samples[0].hoursFromStart) return samples[0].height;
  const last = samples[samples.length - 1];
  if (hoursFromStart >= last.hoursFromStart) return last.height;

  for (let i = 0; i < samples.length - 1; i++) {
    const a = samples[i];
    const b = samples[i + 1];
    if (hoursFromStart >= a.hoursFromStart && hoursFromStart <= b.hoursFromStart) {
      const span = b.hoursFromStart - a.hoursFromStart;
      if (span <= 0) return a.height;
      const t = (hoursFromStart - a.hoursFromStart) / span;
      return a.height + (b.height - a.height) * t;
    }
  }
  return last.height;
}

export function TideCurveSvg({
  samples,
  extremes,
  totalSlots,
  colWidth,
  height = 108,
  days = [],
  selectedSlot = null,
}: TideCurveSvgProps) {
  const totalWidth = totalSlots * colWidth;
  const plotHeight = height - PAD_TOP - PAD_BOTTOM;

  const hourToX = (hoursFromStart: number) => (hoursFromStart / 3 + 0.5) * colWidth;
  const metersToY = (m: number) =>
    PAD_TOP + (1 - (m - MIN_TIDE_M) / (MAX_TIDE_M - MIN_TIDE_M)) * plotHeight;

  const { linePath, areaPath, dayDividers, currentHourX, currentHourY } = useMemo(() => {
    const pts = samples.map((s) => ({
      x: hourToX(s.hoursFromStart),
      y: metersToY(s.height),
    }));

    const line = buildSmoothPath(pts);
    const firstX = pts[0]?.x ?? 0;
    const lastX = pts[pts.length - 1]?.x ?? totalWidth;
    const area = `${line} L ${lastX.toFixed(1)} ${height} L ${firstX.toFixed(1)} ${height} Z`;

    const totalDays = Math.floor(totalSlots / 8);
    const dividers: Array<{ dayIndex: number; x: number; label: string }> = [];
    for (let d = 1; d < totalDays; d++) {
      dividers.push({
        dayIndex: d,
        x: d * 8 * colWidth,
        label: days[d]?.shortLabel ?? '',
      });
    }

    const now = new Date();
    const nowHours = now.getHours() + now.getMinutes() / 60;
    const nowX = hourToX(nowHours);
    const nowHeight = interpolateTideAtHour(samples, nowHours);
    const nowY = nowHeight !== null ? metersToY(nowHeight) : null;

    return {
      linePath: line,
      areaPath: area,
      dayDividers: dividers,
      currentHourX: nowX,
      currentHourY: nowY,
    };
  }, [samples, totalSlots, colWidth, height, totalWidth, plotHeight, days]);

  const selectedPoint = useMemo(() => {
    if (!selectedSlot) return null;
    const x = hourToX(selectedSlot.hoursFromStart);
    const sampleH = interpolateTideAtHour(samples, selectedSlot.hoursFromStart);
    const tideM = Number.isFinite(selectedSlot.tideHeight)
      ? selectedSlot.tideHeight
      : (sampleH ?? 2.2);
    const y = metersToY(tideM);
    return { x, y, tideM };
  }, [selectedSlot, samples, colWidth, plotHeight]);

  return (
    <svg
      width={totalWidth}
      height={height}
      viewBox={`0 0 ${totalWidth} ${height}`}
      className="block select-none"
      role="img"
      aria-label="Curva continua de mareas con pleamares y bajamares"
    >
      <defs>
        <linearGradient id="tideAreaGrad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="#38BDF8" stopOpacity="0.32" />
          <stop offset="65%" stopColor="#0284C7" stopOpacity="0.11" />
          <stop offset="100%" stopColor="#070E1A" stopOpacity="0" />
        </linearGradient>
        <linearGradient id="tideStrokeGrad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stopColor="#7DD3FC" />
          <stop offset="100%" stopColor="#0EA5E9" />
        </linearGradient>
      </defs>

      {/* Subtle horizontal meter guide lines (1m, 2m, 3m, 4m) */}
      {[1, 2, 3, 4].map((m) => {
        const y = metersToY(m);
        return (
          <line
            key={m}
            x1={0}
            x2={totalWidth}
            y1={y}
            y2={y}
            stroke="rgba(255,255,255,0.12)"
            strokeWidth="1"
            strokeDasharray="3 4"
            opacity="0.7"
          />
        );
      })}

      {/* Midnight day dividers aligned with table columns + discreet next-day markers */}
      {dayDividers.map((div) => (
        <g key={div.dayIndex}>
          <line
            x1={div.x}
            x2={div.x}
            y1={0}
            y2={height}
            stroke="rgba(255,255,255,0.18)"
            strokeWidth="1"
            opacity="0.85"
          />
          {div.label && (
            <text
              x={div.x + 5}
              y={11}
              fill="#94A3B8"
              fontSize="8.5"
              fontWeight="700"
              style={{ fontVariantNumeric: 'tabular-nums' }}
            >
              {div.label}
            </text>
          )}
        </g>
      ))}

      {/* Selected slot translucent column band */}
      {selectedPoint && (
        <rect
          x={selectedPoint.x - colWidth / 2}
          y={0}
          width={colWidth}
          height={height}
          fill="#38BDF8"
          opacity="0.09"
        />
      )}

      {/* Subtle vertical "current hour" line on Day 0 */}
      <g>
        <line
          x1={currentHourX}
          x2={currentHourX}
          y1={0}
          y2={height}
          stroke="#94A3B8"
          strokeWidth="1"
          strokeDasharray="2 3"
          opacity="0.55"
        />
        {currentHourY !== null && (
          <circle
            cx={currentHourX}
            cy={currentHourY}
            r={3}
            fill="#E2E8F0"
            stroke="#0B1120"
            strokeWidth="1.5"
            opacity="0.85"
          />
        )}
      </g>

      {/* Filled ocean tide curve */}
      <path d={areaPath} fill="url(#tideAreaGrad)" />

      {/* Crisp top stroke */}
      <path
        d={linePath}
        fill="none"
        stroke="url(#tideStrokeGrad)"
        strokeWidth="2.2"
        strokeLinejoin="round"
        strokeLinecap="round"
      />

      {/* Pleamar & Bajamar peak labels */}
      {extremes.map((ext) => {
        const x = hourToX(ext.hoursFromStart);
        const y = metersToY(ext.height);
        // Avoid clipping at extreme left/right edges
        if (x < 22 || x > totalWidth - 22) return null;

        const isHigh = ext.type === 'high';
        const labelY1 = isHigh ? Math.max(10, y - 14) : Math.min(height - 12, y + 13);
        const labelY2 = isHigh ? Math.max(19, y - 5) : Math.min(height - 3, y + 22);

        return (
          <g key={`${ext.type}-${ext.hoursFromStart}`}>
            <circle
              cx={x}
              cy={y}
              r={isHigh ? 3.2 : 2.8}
              fill={isHigh ? '#38BDF8' : '#94A3B8'}
              stroke="#0B1120"
              strokeWidth="1.5"
            />
            <text
              x={x}
              y={labelY1}
              textAnchor="middle"
              fill={isHigh ? '#E0F2FE' : '#CBD5E1'}
              fontSize="9.5"
              fontWeight="700"
              style={{ fontVariantNumeric: 'tabular-nums' }}
            >
              {ext.height.toFixed(1)}m
            </text>
            <text
              x={x}
              y={labelY2}
              textAnchor="middle"
              fill={isHigh ? '#7DD3FC' : '#94A3B8'}
              fontSize="8.5"
              fontWeight="600"
              style={{ fontVariantNumeric: 'tabular-nums' }}
            >
              {ext.timeLabel}
            </text>
          </g>
        );
      })}

      {/* Highlighted selected slot marker on the tide curve */}
      {selectedPoint && (
        <g>
          <line
            x1={selectedPoint.x}
            x2={selectedPoint.x}
            y1={0}
            y2={height}
            stroke="#38BDF8"
            strokeWidth="1.4"
            opacity="0.75"
          />
          <circle cx={selectedPoint.x} cy={selectedPoint.y} r={7.5} fill="#38BDF8" opacity="0.24" />
          <circle
            cx={selectedPoint.x}
            cy={selectedPoint.y}
            r={4}
            fill="#38BDF8"
            stroke="#0B1120"
            strokeWidth="1.75"
          />
        </g>
      )}
    </svg>
  );
}
