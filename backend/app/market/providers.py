"""Market data providers.

Every provider labels its output with an honest ``source`` string so the UI
can always show the user where a price came from:

* ``yahoo_delayed``      - free Yahoo Finance chart data (delayed, not tick-accurate)
* ``sample_historical``  - bundled historical OHLCV CSVs in data/sample_ohlcv
* ``synthetic_simulated``- deterministic generated prices, for offline demos/tests
* ``broker_mt4`` / ``broker_mt5`` - live feed of the connected broker account

No provider ever claims to deliver live institutional pricing.
"""
from __future__ import annotations

import asyncio
import csv
import hashlib
import math
import random
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import httpx

from ..config import settings
from ..symbols import SYMBOLS, TIMEFRAMES, SymbolSpec, resolve_symbol, resolve_timeframe

YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
YAHOO_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept": "*/*",
}


class ProviderUnavailable(RuntimeError):
    pass


@dataclass
class CandleSeries:
    symbol: str
    timeframe: str
    candles: list[dict]  # [{ts, open, high, low, close, volume}] ascending, closed bars only
    source: str

    @property
    def last(self) -> dict | None:
        return self.candles[-1] if self.candles else None


def normalize_candles(rows: list[dict]) -> list[dict]:
    """Sort, dedupe by ts and drop malformed rows."""
    by_ts: dict[int, dict] = {}
    for r in rows:
        try:
            ts = int(r["ts"])
            o, h, l, c = float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"])
            v = float(r.get("volume") or 0.0)
        except (KeyError, TypeError, ValueError):
            continue
        if not all(math.isfinite(x) for x in (o, h, l, c)) or min(o, h, l, c) <= 0:
            continue
        h = max(h, o, c)
        l = min(l, o, c)
        by_ts[ts] = {"ts": ts, "open": o, "high": h, "low": l, "close": c, "volume": max(v, 0.0)}
    return [by_ts[k] for k in sorted(by_ts)]


def resample_candles(rows: list[dict], factor: int) -> list[dict]:
    """Resample ascending candles by an integer factor, aligned to the first bar."""
    if not rows or factor <= 1:
        return list(rows)
    # infer the bar spacing (seconds) from the source rows: `factor` is a count of bars,
    # so a bucket spans factor * spacing seconds (e.g. 4 * 3600 = 4 hours for H1 -> H4).
    diffs = [rows[i + 1]["ts"] - rows[i]["ts"] for i in range(min(len(rows) - 1, 200)) if rows[i + 1]["ts"] > rows[i]["ts"]]
    if not diffs:
        return list(rows)
    spacing = min(diffs)
    span = spacing * factor
    t0 = rows[0]["ts"]
    buckets: dict[int, dict] = {}
    for r in rows:
        key = t0 + ((r["ts"] - t0) // span) * span
        b = buckets.get(key)
        if b is None:
            buckets[key] = {
                "ts": key,
                "open": r["open"],
                "high": r["high"],
                "low": r["low"],
                "close": r["close"],
                "volume": r["volume"],
                "count": 1,
            }
        else:
            b["high"] = max(b["high"], r["high"])
            b["low"] = min(b["low"], r["low"])
            b["close"] = r["close"]
            b["volume"] += r["volume"]
            b["count"] += 1
    # keep only complete buckets (not the still-forming last one)
    keys = sorted(buckets)
    if keys and buckets[keys[-1]]["count"] < factor:
        keys = keys[:-1]
    return [
        {k: buckets[t][k] for k in ("ts", "open", "high", "low", "close", "volume")}
        for t in keys
    ]


class BaseProvider:
    name = "base"

    async def fetch_candles(self, spec: SymbolSpec, timeframe: str) -> CandleSeries:
        raise NotImplementedError

    async def fetch_quote(self, spec: SymbolSpec, timeframe: str) -> dict:
        """Return {bid, ask, mid, ts, source, delayed, modeled_spread}."""
        series = await self.fetch_candles(spec, timeframe)
        if not series.last:
            raise ProviderUnavailable(f"{self.name}: no candles for {spec.code}")
        px = series.last["close"]
        half = spec.spread_pips * spec.pip / 2.0
        return {
            "symbol": spec.code,
            "bid": round(px - half, spec.digits),
            "ask": round(px + half, spec.digits),
            "mid": px,
            "ts": series.last["ts"],
            "source": series.source,
            "delayed": True,
            "modeled_spread": True,
        }


class YahooProvider(BaseProvider):
    """Free delayed Yahoo Finance chart data. Not tick data; spreads are modeled."""

    name = "yahoo"

    def __init__(self, timeout: float | None = None):
        self.timeout = timeout or settings.yahoo_timeout_seconds

    async def _get_json(self, client: httpx.AsyncClient, url: str) -> dict:
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                resp = await client.get(url, headers=YAHOO_HEADERS, timeout=self.timeout)
                if resp.status_code == 200:
                    return resp.json()
                if resp.status_code in (429, 999):
                    last_exc = ProviderUnavailable(f"Yahoo rate limited ({resp.status_code})")
                else:
                    last_exc = ProviderUnavailable(f"Yahoo HTTP {resp.status_code}")
            except Exception as exc:  # network error / timeout / bad json
                last_exc = exc
            await asyncio.sleep(0.6 * (attempt + 1))
        raise ProviderUnavailable(f"Yahoo request failed: {last_exc}")

    async def fetch_candles(self, spec: SymbolSpec, timeframe: str) -> CandleSeries:
        meta = TIMEFRAMES[timeframe]
        src_tf = timeframe
        if meta.get("resample"):
            src_tf = "H1"
        src_meta = TIMEFRAMES[src_tf]
        ticker = urllib.parse.quote(spec.yahoo, safe="")
        url = (
            YAHOO_CHART_URL.format(ticker=ticker)
            + f"?interval={src_meta['yahoo_interval']}&range={src_meta['yahoo_range']}&includePrePost=false"
        )
        async with httpx.AsyncClient(follow_redirects=True) as client:
            payload = await self._get_json(client, url)
        try:
            result = payload["chart"]["result"][0]
            stamps = result["timestamp"]
            quote = result["indicators"]["quote"][0]
        except (KeyError, IndexError, TypeError):
            err = payload.get("chart", {}).get("error") if isinstance(payload, dict) else None
            raise ProviderUnavailable(f"Yahoo returned no data for {spec.code}: {err}")
        rows = []
        for i, ts in enumerate(stamps):
            try:
                o, h, l, c = quote["open"][i], quote["high"][i], quote["low"][i], quote["close"][i]
                v = (quote.get("volume") or [None] * len(stamps))[i] or 0
            except (KeyError, IndexError, TypeError):
                continue
            if None in (o, h, l, c):
                continue
            rows.append({"ts": int(ts), "open": o, "high": h, "low": l, "close": c, "volume": v})
        rows = normalize_candles(rows)
        # The last bar from the chart API is still forming -> drop it.
        if rows:
            rows = rows[:-1]
        if meta.get("resample"):
            factor = meta["seconds"] // TIMEFRAMES["H1"]["seconds"]
            rows = resample_candles(rows, factor)
        if len(rows) < 10:
            raise ProviderUnavailable(f"Yahoo returned too few candles for {spec.code} {timeframe}")
        source = f"yahoo_delayed:{spec.yahoo}" + (" (resampled from H1)" if meta.get("resample") else "")
        return CandleSeries(spec.code, timeframe, rows, source)

    async def fetch_quote(self, spec: SymbolSpec, timeframe: str) -> dict:
        ticker = urllib.parse.quote(spec.yahoo, safe="")
        url = YAHOO_CHART_URL.format(ticker=ticker) + "?interval=1m&range=1d&includePrePost=false"
        async with httpx.AsyncClient(follow_redirects=True) as client:
            payload = await self._get_json(client, url)
        try:
            result = payload["chart"]["result"][0]
            meta = result["meta"]
        except (KeyError, IndexError, TypeError):
            raise ProviderUnavailable(f"Yahoo returned no quote for {spec.code}")
        px = meta.get("regularMarketPrice")
        if px is None:
            closes = [c for c in result["indicators"]["quote"][0].get("close", []) if c is not None]
            if not closes:
                raise ProviderUnavailable(f"Yahoo returned no price for {spec.code}")
            px = closes[-1]
        px = float(px)
        ts = int(meta.get("regularMarketTime") or time.time())
        half = spec.spread_pips * spec.pip / 2.0
        return {
            "symbol": spec.code,
            "bid": round(px - half, spec.digits),
            "ask": round(px + half, spec.digits),
            "mid": px,
            "ts": ts,
            "source": f"yahoo_delayed:{spec.yahoo}",
            "delayed": True,
            "modeled_spread": True,
        }


class SampleProvider(BaseProvider):
    """Bundled real historical OHLCV (fetched once from Yahoo), used offline."""

    name = "sample"

    def __init__(self, directory: Path | None = None):
        self.directory = directory or settings.sample_dir

    def _path(self, symbol: str, timeframe: str) -> Path:
        return self.directory / f"{symbol}_{timeframe}.csv"

    def save_csv(self, symbol: str, timeframe: str, candles: list[dict]) -> Path:
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self._path(symbol, timeframe)
        with path.open("w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=["ts", "open", "high", "low", "close", "volume"])
            w.writeheader()
            for c in candles:
                w.writerow({k: c[k] for k in ("ts", "open", "high", "low", "close", "volume")})
        return path

    async def fetch_candles(self, spec: SymbolSpec, timeframe: str) -> CandleSeries:
        path = self._path(spec.code, timeframe)
        if not path.is_file():
            if timeframe == "H4":
                h1 = self._read(self._path(spec.code, "H1"))
                if h1:
                    rows = resample_candles(h1, 4)
                    return CandleSeries(spec.code, "H4", rows, "sample_historical (resampled from H1)")
            raise ProviderUnavailable(f"No sample file for {spec.code} {timeframe}")
        rows = self._read(path)
        if len(rows) < 10:
            raise ProviderUnavailable(f"Sample file too small for {spec.code} {timeframe}")
        return CandleSeries(spec.code, timeframe, rows, "sample_historical")

    @staticmethod
    def _read(path: Path) -> list[dict]:
        if not path.is_file():
            return []
        out = []
        with path.open("r", newline="") as fh:
            for row in csv.DictReader(fh):
                try:
                    out.append({"ts": int(float(row["ts"])), "open": float(row["open"]), "high": float(row["high"]), "low": float(row["low"]), "close": float(row["close"]), "volume": float(row.get("volume") or 0)})
                except (KeyError, TypeError, ValueError):
                    continue
        return normalize_candles(out)


SYNTH_BASE = {
    "EURUSD": 1.0850, "GBPUSD": 1.2700, "USDJPY": 150.20, "USDCHF": 0.8850,
    "AUDUSD": 0.6600, "USDCAD": 1.3600, "NZDUSD": 0.6100, "XAUUSD": 2350.0,
}
# annualised-ish vol per bar (rough, for demo realism only)
SYNTH_VOL = {"M5": 0.0006, "M15": 0.0010, "H1": 0.0020, "H4": 0.0040, "D1": 0.0070}


class SyntheticProvider(BaseProvider):
    """Deterministic simulated prices. Explicitly labelled as synthetic."""

    name = "synthetic"

    def _series(self, spec: SymbolSpec, timeframe: str) -> list[dict]:
        meta = TIMEFRAMES[timeframe]
        step = meta["seconds"]
        n = 2600 if timeframe in ("M5", "M15", "H1") else 1600
        seed = int(hashlib.sha256(f"{spec.code}:{timeframe}".encode()).hexdigest()[:12], 16)
        rng = random.Random(seed)
        px = SYNTH_BASE.get(spec.code, 1.0)
        vol = SYNTH_VOL.get(timeframe, 0.002)
        vol *= 1.15 if spec.kind == "metal" else 1.0
        # end at last closed bar aligned to the timeframe
        now = int(time.time())
        end = now - (now % step) - step
        rows: list[dict] = []
        drift = 0.0
        for i in range(n):
            if i % 180 == 0:
                drift = rng.gauss(0, vol * 0.12)  # slow trend regime
            ret = drift + rng.gauss(0, vol)
            o = px
            c = o * (1.0 + ret)
            wick = abs(rng.gauss(0, vol * 0.8))
            h = max(o, c) * (1.0 + wick)
            l = min(o, c) * (1.0 - wick * rng.uniform(0.6, 1.2))
            v = abs(rng.gauss(1000, 300)) * (1.6 if spec.kind == "metal" else 1.0)
            rows.append({"ts": end - (n - 1 - i) * step, "open": round(o, spec.digits + 2), "high": round(h, spec.digits + 2), "low": round(l, spec.digits + 2), "close": round(c, spec.digits + 2), "volume": round(v, 2)})
            px = c
        return normalize_candles(rows)

    async def fetch_candles(self, spec: SymbolSpec, timeframe: str) -> CandleSeries:
        return CandleSeries(spec.code, timeframe, self._series(spec, timeframe), "synthetic_simulated")


class ProviderRouter:
    """Ordered provider chain with honest source reporting."""

    PROVIDERS = {"yahoo": YahooProvider, "sample": SampleProvider, "synthetic": SyntheticProvider}

    def __init__(self, mode: str | None = None):
        self.mode = (mode or settings.market_data_provider or "auto").lower()
        if self.mode == "auto":
            self.chain = ["yahoo", "sample", "synthetic"]
        elif self.mode in self.PROVIDERS:
            self.chain = [self.mode]
        else:
            self.chain = ["yahoo", "sample", "synthetic"]
        self._instances: dict[str, BaseProvider] = {}
        self.last_errors: list[str] = []

    def instance(self, name: str) -> BaseProvider:
        if name not in self._instances:
            self._instances[name] = self.PROVIDERS[name]()
        return self._instances[name]

    async def fetch_candles(self, symbol: str, timeframe: str) -> CandleSeries:
        spec = resolve_symbol(symbol)
        tf = resolve_timeframe(timeframe)
        errors = []
        for name in self.chain:
            try:
                return await self.instance(name).fetch_candles(spec, tf)
            except Exception as exc:
                errors.append(f"{name}: {exc}")
        self.last_errors = errors
        raise ProviderUnavailable("; ".join(errors) or "no market data provider available")

    async def fetch_quote(self, symbol: str, timeframe: str) -> dict:
        spec = resolve_symbol(symbol)
        tf = resolve_timeframe(timeframe)
        errors = []
        for name in self.chain:
            try:
                return await self.instance(name).fetch_quote(spec, tf)
            except Exception as exc:
                errors.append(f"{name}: {exc}")
        self.last_errors = errors
        raise ProviderUnavailable("; ".join(errors) or "no market data provider available")
