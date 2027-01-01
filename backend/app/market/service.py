"""Market data service: provider fallback, DB persistence, quote cache."""
from __future__ import annotations

import threading
import time
from typing import Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .. import database
from ..models import Candle
from ..symbols import SYMBOLS, TIMEFRAMES, resolve_symbol, resolve_timeframe
from .providers import CandleSeries, ProviderRouter, ProviderUnavailable, normalize_candles


def _tf_ttl(timeframe: str) -> float:
    sec = TIMEFRAMES[timeframe]["seconds"]
    return float(max(45.0, min(sec * 0.8, 300.0)))


def load_candles(db, symbol: str, timeframe: str, limit: int | None = None) -> list[dict]:
    q = select(Candle).where(Candle.symbol == symbol, Candle.timeframe == timeframe).order_by(Candle.ts.asc())
    rows = db.execute(q).scalars().all()
    out = [{"ts": r.ts, "open": r.open, "high": r.high, "low": r.low, "close": r.close, "volume": r.volume, "source": r.source} for r in rows]
    if limit is not None:
        out = out[-limit:]
    return out


def load_candle_source(db, symbol: str, timeframe: str) -> str | None:
    q = (
        select(Candle.source)
        .where(Candle.symbol == symbol, Candle.timeframe == timeframe)
        .order_by(Candle.ts.desc())
        .limit(1)
    )
    return db.execute(q).scalar_one_or_none()


def store_candles(db, symbol: str, timeframe: str, candles: list[dict], source: str) -> int:
    """Insert candles that are not yet stored. Returns number of new rows."""
    if not candles:
        return 0
    first_ts = candles[0]["ts"]
    existing = set(
        db.execute(select(Candle.ts).where(Candle.symbol == symbol, Candle.timeframe == timeframe, Candle.ts >= first_ts)).scalars().all()
    )
    added = 0
    for c in candles:
        if c["ts"] in existing:
            continue
        db.add(
            Candle(
                symbol=symbol,
                timeframe=timeframe,
                ts=int(c["ts"]),
                open=float(c["open"]),
                high=float(c["high"]),
                low=float(c["low"]),
                close=float(c["close"]),
                volume=float(c.get("volume") or 0.0),
                source=source,
            )
        )
        existing.add(c["ts"])
        added += 1
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
    return added


class MarketService:
    def __init__(self, router: ProviderRouter | None = None):
        self.router = router or ProviderRouter()
        self._fresh: dict[tuple[str, str], float] = {}
        self._sources: dict[tuple[str, str], str] = {}
        self._quotes: dict[str, dict] = {}
        self._quotes_lock = threading.Lock()
        self._query_lock = threading.Lock()
        self._broker_quote_hook: Callable[[str], Awaitable[dict | None]] | None = None
        self.last_error: str | None = None

    def set_broker_quote_hook(self, hook: Callable[[str], Awaitable[dict | None]] | None) -> None:
        self._broker_quote_hook = hook

    # ---- candles -------------------------------------------------------
    async def refresh_candles(self, symbol: str, timeframe: str, force: bool = False) -> CandleSeries:
        symbol = resolve_symbol(symbol).code
        timeframe = resolve_timeframe(timeframe)
        key = (symbol, timeframe)
        now = time.monotonic()
        if not force and key in self._fresh and now - self._fresh[key] < _tf_ttl(timeframe):
            with database.session_scope() as db:
                rows = load_candles(db, symbol, timeframe)
                src = load_candle_source(db, symbol, timeframe) or "unknown"
            if rows:
                return CandleSeries(symbol, timeframe, rows, src)
        series = await self.router.fetch_candles(symbol, timeframe)
        series.candles = normalize_candles(series.candles)
        with database.session_scope() as db:
            added = store_candles(db, symbol, timeframe, series.candles, series.source)
        self._fresh[key] = time.monotonic()
        self._sources[key] = series.source
        self.last_error = None
        return series

    async def get_candles(self, symbol: str, timeframe: str, limit: int | None = None) -> tuple[list[dict], str]:
        """Return stored candles (refreshing when stale) and their source label."""
        symbol = resolve_symbol(symbol).code
        timeframe = resolve_timeframe(timeframe)
        key = (symbol, timeframe)
        with database.session_scope() as db:
            rows = load_candles(db, symbol, timeframe, limit=limit)
            src = load_candle_source(db, symbol, timeframe)
        stale = key not in self._fresh or time.monotonic() - self._fresh[key] >= _tf_ttl(timeframe)
        if stale or not rows:
            try:
                series = await self.refresh_candles(symbol, timeframe)
                src = series.source
                with database.session_scope() as db:
                    rows = load_candles(db, symbol, timeframe, limit=limit)
            except ProviderUnavailable as exc:
                self.last_error = str(exc)
                if not rows:
                    raise
        return rows, (src or "unknown")

    async def get_history(self, symbol: str, timeframe: str, min_bars: int) -> tuple[list[dict], str]:
        """Ensure enough historical bars are stored for ML training / backtests."""
        symbol = resolve_symbol(symbol).code
        timeframe = resolve_timeframe(timeframe)
        key = (symbol, timeframe)
        with database.session_scope() as db:
            rows = load_candles(db, symbol, timeframe)
            src = load_candle_source(db, symbol, timeframe)
        needs = len(rows) < min_bars or key not in self._fresh or time.monotonic() - self._fresh[key] >= max(_tf_ttl(timeframe), 120.0)
        if needs:
            try:
                series = await self.refresh_candles(symbol, timeframe)
                src = series.source
            except ProviderUnavailable as exc:
                self.last_error = str(exc)
                if len(rows) < 100:
                    raise
        with database.session_scope() as db:
            rows = load_candles(db, symbol, timeframe)
        return rows, (src or "unknown")

    # ---- quotes --------------------------------------------------------
    async def get_quote(self, symbol: str, timeframe: str = "H1") -> dict:
        symbol = resolve_symbol(symbol).code
        spec = SYMBOLS[symbol]
        quote = None
        if self._broker_quote_hook is not None:
            try:
                quote = await self._broker_quote_hook(symbol)
            except Exception:
                quote = None
        if quote is None:
            quote = await self.router.fetch_quote(symbol, timeframe)
        quote.setdefault("symbol", symbol)
        quote["spread_pips"] = round((quote["ask"] - quote["bid"]) / spec.pip, 2)
        with self._quotes_lock:
            self._quotes[symbol] = quote
        return quote

    async def poll_quotes(self, symbols: list[str], timeframe: str = "H1") -> dict[str, dict]:
        out: dict[str, dict] = {}
        for symbol in symbols:
            try:
                out[symbol] = await self.get_quote(symbol, timeframe)
            except Exception as exc:
                self.last_error = f"quote {symbol}: {exc}"
        return out

    def cached_quote(self, symbol: str) -> dict | None:
        with self._quotes_lock:
            q = self._quotes.get(symbol)
            return dict(q) if q else None

    def all_cached_quotes(self) -> dict[str, dict]:
        with self._quotes_lock:
            return {k: dict(v) for k, v in self._quotes.items()}

    def put_quote(self, quote: dict) -> None:
        with self._quotes_lock:
            self._quotes[quote["symbol"]] = dict(quote)

    async def status(self) -> dict:
        info: dict = {
            "provider_mode": self.router.mode,
            "chain": self.router.chain,
            "last_error": self.last_error,
            "sources": {f"{s}/{t}": src for (s, t), src in self._sources.items()},
            "quotes": {
                s: {k: q.get(k) for k in ("bid", "ask", "mid", "ts", "source", "spread_pips", "delayed")}
                for s, q in self.all_cached_quotes().items()
            },
        }
        return info
