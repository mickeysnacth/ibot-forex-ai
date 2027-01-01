import { useEffect, useMemo, useRef, useState } from "react";
import type { PointerEvent as ReactPointerEvent, RefObject } from "react";
import type { Candle } from "./types";
import { fmtDate, fmtNum, fmtPrice, fmtTs } from "./format";

function useWidth<T extends HTMLElement>(): [RefObject<T | null>, number] {
  const ref = useRef<T | null>(null);
  const [w, setW] = useState(640);
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const update = () => {
      const cw = el.clientWidth;
      if (cw > 0) setW(Math.max(260, Math.floor(cw)));
    };
    update();
    if (typeof ResizeObserver === "undefined") {
      window.addEventListener("resize", update);
      return () => window.removeEventListener("resize", update);
    }
    const ro = new ResizeObserver(update);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  return [ref, w];
}

function niceTicks(lo: number, hi: number, count: number): number[] {
  if (!(hi > lo)) return [lo];
  const step = (hi - lo) / Math.max(1, count - 1);
  return Array.from({ length: count }, (_, i) => lo + step * i);
}

export function CandlestickChart(props: { candles: Candle[]; digits: number; height?: number; pip?: number }) {
  const { candles, digits } = props;
  const height = props.height ?? 320;
  const [wrapRef, width] = useWidth<HTMLDivElement>();
  const [hover, setHover] = useState<number | null>(null);

  const padL = 6;
  const padR = 70;
  const padT = 10;
  const padB = 24;
  const volH = 40;
  const plotW = Math.max(50, width - padL - padR);
  const priceTop = padT;
  const priceBottom = height - padB - volH - 6;
  const priceH = Math.max(40, priceBottom - priceTop);

  const geo = useMemo(() => {
    const n = candles.length;
    if (!n) return null;
    let lo = Infinity;
    let hi = -Infinity;
    let maxVol = 0;
    for (const c of candles) {
      if (c.l < lo) lo = c.l;
      if (c.h > hi) hi = c.h;
      if (c.v > maxVol) maxVol = c.v;
    }
    const span = hi - lo || Math.abs(hi) * 0.001 || 1;
    lo -= span * 0.06;
    hi += span * 0.06;
    const slot = plotW / n;
    return { n, lo, hi, maxVol, slot };
  }, [candles, plotW]);

  if (!candles.length || !geo) {
    return (
      <div className="chart-empty" ref={wrapRef}>
        No candles to display.
      </div>
    );
  }

  const { lo, hi, maxVol, slot } = geo;
  const yFor = (p: number) => priceTop + ((hi - p) / (hi - lo)) * priceH;
  const bodyW = Math.max(1, Math.min(14, slot * 0.68));
  const last = candles[candles.length - 1];
  const lastY = yFor(last.c);
  const ticks = niceTicks(lo, hi, 5);
  const spanSec = candles[candles.length - 1].t - candles[0].t;
  const timeFmt = spanSec > 86400 * 3 ? fmtDate : fmtTs;
  const timeIdx = Array.from(new Set([0, Math.floor((candles.length - 1) / 3), Math.floor(((candles.length - 1) * 2) / 3), candles.length - 1]));
  const hoverC = hover !== null ? candles[hover] : null;

  const onMove = (e: ReactPointerEvent<SVGSVGElement>) => {
    const rect = e.currentTarget.getBoundingClientRect();
    const x = e.clientX - rect.left;
    const idx = Math.floor((x - padL) / slot);
    if (idx >= 0 && idx < candles.length) setHover(idx);
    else setHover(null);
  };

  return (
    <div className="candle-chart" ref={wrapRef}>
      <svg
        width={width}
        height={height}
        onPointerMove={onMove}
        onPointerLeave={() => setHover(null)}
        role="img"
        aria-label="Candlestick chart"
      >
        {ticks.map((t) => {
          const y = yFor(t);
          return (
            <g key={t}>
              <line x1={padL} x2={padL + plotW} y1={y} y2={y} className="grid-line" />
              <text x={padL + plotW + 6} y={y + 3.5} className="axis-text">
                {fmtPrice(t, digits)}
              </text>
            </g>
          );
        })}
        {timeIdx.map((i) => {
          const x = padL + i * slot + slot / 2;
          const anchor = i === 0 ? "start" : i === candles.length - 1 ? "end" : "middle";
          return (
            <text key={i} x={x} y={height - 6} textAnchor={anchor} className="axis-text">
              {timeFmt(candles[i].t)}
            </text>
          );
        })}
        <line x1={padL} x2={padL + plotW} y1={lastY} y2={lastY} className="last-line" />
        <g>
          {candles.map((c, i) => {
            const x = padL + i * slot + slot / 2;
            const up = c.c >= c.o;
            const cls = up ? "candle-up" : "candle-down";
            const yO = yFor(c.o);
            const yC = yFor(c.c);
            const top = Math.min(yO, yC);
            const h = Math.max(1, Math.abs(yO - yC));
            const volBase = height - padB;
            const vh = maxVol > 0 ? Math.max(0.5, (c.v / maxVol) * (volH - 4)) : 0;
            return (
              <g key={c.t} className={cls}>
                <line x1={x} x2={x} y1={yFor(c.h)} y2={yFor(c.l)} strokeWidth={1} />
                <rect x={x - bodyW / 2} y={top} width={bodyW} height={h} />
                {c.v > 0 && <rect x={x - bodyW / 2} y={volBase - vh} width={bodyW} height={vh} className="vol-bar" />}
              </g>
            );
          })}
        </g>
        <g>
          <rect x={padL + plotW + 2} y={lastY - 9} width={padR - 4} height={18} rx={3} className={last.c >= last.o ? "tag-up" : "tag-down"} />
          <text x={padL + plotW + 6} y={lastY + 3.5} className="tag-text">
            {fmtPrice(last.c, digits)}
          </text>
        </g>
        {hover !== null && hoverC && (
          <g>
            <line
              x1={padL + hover * slot + slot / 2}
              x2={padL + hover * slot + slot / 2}
              y1={padT}
              y2={height - padB}
              className="cross-line"
            />
            <line x1={padL} x2={padL + plotW} y1={yFor(hoverC.c)} y2={yFor(hoverC.c)} className="cross-line" />
          </g>
        )}
      </svg>
      {hover !== null && hoverC && (
        <div
          className="chart-tooltip"
          style={{
            left: `${Math.min(Math.max(8, padL + hover * slot - 60), Math.max(8, width - 190))}px`,
            top: "8px",
          }}
        >
          <div className="tt-time">{fmtIsoShort(hoverC.t)}</div>
          <div className="tt-row">
            <span>O</span>
            <b>{fmtPrice(hoverC.o, digits)}</b>
          </div>
          <div className="tt-row">
            <span>H</span>
            <b>{fmtPrice(hoverC.h, digits)}</b>
          </div>
          <div className="tt-row">
            <span>L</span>
            <b>{fmtPrice(hoverC.l, digits)}</b>
          </div>
          <div className="tt-row">
            <span>C</span>
            <b>{fmtPrice(hoverC.c, digits)}</b>
          </div>
          {hoverC.v > 0 && (
            <div className="tt-row">
              <span>V</span>
              <b>{fmtNum(hoverC.v, 0)}</b>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function fmtIsoShort(ts: number): string {
  const d = new Date(ts * 1000);
  return d.toLocaleString(undefined, { year: "numeric", month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit" });
}

export interface LinePoint {
  x: number;
  y: number;
}

export function LineChart(props: {
  points: LinePoint[];
  height?: number;
  color?: string;
  baseline?: number | null;
  valueFormatter?: (v: number) => string;
  xFormatter?: (x: number) => string;
  emptyText?: string;
}) {
  const { points, height = 220, color = "#38bdf8", baseline = null } = props;
  const [wrapRef, width] = useWidth<HTMLDivElement>();
  const fmt = props.valueFormatter || ((v: number) => fmtNum(v, 2));
  const xfmt = props.xFormatter || ((x: number) => String(x));
  const padL = 6;
  const padR = 74;
  const padT = 10;
  const padB = 24;
  const plotW = Math.max(50, width - padL - padR);
  const plotH = Math.max(40, height - padT - padB);

  const geo = useMemo(() => {
    if (!points.length) return null;
    let minX = Infinity;
    let maxX = -Infinity;
    let minY = Infinity;
    let maxY = -Infinity;
    for (const p of points) {
      if (p.x < minX) minX = p.x;
      if (p.x > maxX) maxX = p.x;
      if (p.y < minY) minY = p.y;
      if (p.y > maxY) maxY = p.y;
    }
    if (baseline !== null && baseline !== undefined) {
      minY = Math.min(minY, baseline);
      maxY = Math.max(maxY, baseline);
    }
    if (maxY === minY) {
      const d = Math.abs(maxY) * 0.01 || 1;
      minY -= d;
      maxY += d;
    }
    const spanY = maxY - minY;
    minY -= spanY * 0.05;
    maxY += spanY * 0.05;
    return { minX, maxX, minY, maxY };
  }, [points, baseline]);

  if (!points.length || !geo) {
    return (
      <div className="chart-empty" ref={wrapRef}>
        {props.emptyText || "No data to chart yet."}
      </div>
    );
  }

  const xFor = (x: number) => padL + (geo.maxX === geo.minX ? plotW / 2 : ((x - geo.minX) / (geo.maxX - geo.minX)) * plotW);
  const yFor = (y: number) => padT + ((geo.maxY - y) / (geo.maxY - geo.minY)) * plotH;
  const ticks = niceTicks(geo.minY, geo.maxY, 4);
  const path = points.map((p, i) => `${i === 0 ? "M" : "L"}${xFor(p.x).toFixed(1)},${yFor(p.y).toFixed(1)}`).join(" ");
  const baseY = yFor(geo.minY);
  const area = `${path} L${xFor(points[points.length - 1].x).toFixed(1)},${baseY.toFixed(1)} L${xFor(points[0].x).toFixed(1)},${baseY.toFixed(1)} Z`;
  const last = points[points.length - 1];
  const xTickIdx = Array.from(new Set([0, Math.floor((points.length - 1) / 2), points.length - 1]));
  return (
    <div className="line-chart" ref={wrapRef}>
      <svg width={width} height={height} role="img" aria-label="Line chart">
        {ticks.map((t) => {
          const y = yFor(t);
          return (
            <g key={t}>
              <line x1={padL} x2={padL + plotW} y1={y} y2={y} className="grid-line" />
              <text x={padL + plotW + 6} y={y + 3.5} className="axis-text">
                {fmt(t)}
              </text>
            </g>
          );
        })}
        {baseline !== null && baseline !== undefined && (
          <line x1={padL} x2={padL + plotW} y1={yFor(baseline)} y2={yFor(baseline)} className="base-line" />
        )}
        <path d={area} fill={color} opacity={0.12} />
        <path d={path} fill="none" stroke={color} strokeWidth={2} strokeLinejoin="round" strokeLinecap="round" />
        <circle cx={xFor(last.x)} cy={yFor(last.y)} r={3.5} fill={color} />
        <rect x={padL + plotW + 2} y={yFor(last.y) - 9} width={padR - 4} height={18} rx={3} fill={color} />
        <text x={padL + plotW + 6} y={yFor(last.y) + 3.5} className="tag-text">
          {fmt(last.y)}
        </text>
        {xTickIdx.map((i) => {
          const p = points[i];
          const anchor = i === 0 ? "start" : i === points.length - 1 ? "end" : "middle";
          return (
            <text key={i} x={xFor(p.x)} y={height - 6} textAnchor={anchor} className="axis-text">
              {xfmt(p.x)}
            </text>
          );
        })}
      </svg>
    </div>
  );
}
