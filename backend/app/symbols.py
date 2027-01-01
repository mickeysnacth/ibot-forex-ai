"""Instrument catalogue and timeframe metadata."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SymbolSpec:
    code: str
    display: str
    base: str
    quote: str
    yahoo: str
    digits: int
    pip: float
    contract_size: float
    spread_pips: float
    commission_per_lot: float  # round-turn USD per 1.00 lot
    min_lots: float = 0.01
    lot_step: float = 0.01
    kind: str = "forex"
    note: str = ""


SYMBOLS: dict[str, SymbolSpec] = {
    s.code: s
    for s in [
        SymbolSpec("EURUSD", "EUR/USD", "EUR", "USD", "EURUSD=X", 5, 0.0001, 100_000, 1.0, 7.0),
        SymbolSpec("GBPUSD", "GBP/USD", "GBP", "USD", "GBPUSD=X", 5, 0.0001, 100_000, 1.4, 7.0),
        SymbolSpec("USDJPY", "USD/JPY", "USD", "JPY", "USDJPY=X", 3, 0.01, 100_000, 1.2, 7.0),
        SymbolSpec("USDCHF", "USD/CHF", "USD", "CHF", "USDCHF=X", 5, 0.0001, 100_000, 1.5, 7.0),
        SymbolSpec("AUDUSD", "AUD/USD", "AUD", "USD", "AUDUSD=X", 5, 0.0001, 100_000, 1.2, 7.0),
        SymbolSpec("USDCAD", "USD/CAD", "USD", "CAD", "USDCAD=X", 5, 0.0001, 100_000, 1.5, 7.0),
        SymbolSpec("NZDUSD", "NZD/USD", "NZD", "USD", "NZDUSD=X", 5, 0.0001, 100_000, 1.6, 7.0),
        SymbolSpec(
            "XAUUSD",
            "XAU/USD",
            "XAU",
            "USD",
            "GC=F",
            2,
            0.1,
            100.0,
            2.5,
            7.0,
            kind="metal",
            note="Gold vs USD. Historical/free data uses COMEX gold futures (GC=F) as a proxy.",
        ),
    ]
}

# timeframe -> metadata
#   seconds: bar length
#   yahoo_interval / yahoo_range: source data (H4 is resampled from 60m)
#   horizon: default prediction horizon in bars
#   ml_bars: how many bars to pull for training when using a broker/native feed
TIMEFRAMES: dict[str, dict] = {
    "M5": {"seconds": 300, "yahoo_interval": "5m", "yahoo_range": "1mo", "horizon": 12, "ml_bars": 6000, "label": "5 minutes"},
    "M15": {"seconds": 900, "yahoo_interval": "15m", "yahoo_range": "1mo", "horizon": 8, "ml_bars": 4000, "label": "15 minutes"},
    "H1": {"seconds": 3600, "yahoo_interval": "60m", "yahoo_range": "2y", "horizon": 4, "ml_bars": 8000, "label": "1 hour"},
    "H4": {"seconds": 14400, "yahoo_interval": "60m", "yahoo_range": "1y", "horizon": 3, "ml_bars": 2000, "label": "4 hours", "resample": True},
    "D1": {"seconds": 86400, "yahoo_interval": "1d", "yahoo_range": "5y", "horizon": 2, "ml_bars": 2000, "label": "1 day"},
}

DEFAULT_SYMBOLS = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "XAUUSD"]
DEFAULT_TIMEFRAME = "H1"


def resolve_symbol(name: str) -> SymbolSpec:
    if not name:
        raise KeyError("empty symbol")
    key = name.strip().upper().replace("/", "").replace("_", "").replace("-", "")
    if key.endswith("=X"):
        key = key[:-2]
    aliases = {"GOLD": "XAUUSD", "XAU": "XAUUSD", "XAUUSD": "XAUUSD"}
    key = aliases.get(key, key)
    if key not in SYMBOLS:
        raise KeyError(f"Unknown symbol: {name}")
    return SYMBOLS[key]


def resolve_timeframe(tf: str) -> str:
    key = (tf or "").strip().upper()
    aliases = {"1H": "H1", "60M": "H1", "4H": "H4", "240M": "H4", "1D": "D1", "DAILY": "D1", "5M": "M5", "15M": "M15"}
    key = aliases.get(key, key)
    if key not in TIMEFRAMES:
        raise KeyError(f"Unknown timeframe: {tf}")
    return key


def yahoo_ticker(symbol: str) -> str:
    return resolve_symbol(symbol).yahoo


def pip_value_per_lot_usd(spec: SymbolSpec, price: float) -> float:
    """Value in USD of a 1-pip move for 1.00 lot."""
    if spec.quote == "USD":
        return spec.pip * spec.contract_size
    # USD is the base currency (USD/JPY, USD/CHF, USD/CAD): convert quote -> USD
    if spec.base == "USD" and price > 0:
        return spec.pip * spec.contract_size / price
    return spec.pip * spec.contract_size


def quote_to_usd(spec: SymbolSpec, amount: float, price: float) -> float:
    if spec.quote == "USD":
        return amount
    if spec.base == "USD" and price > 0:
        return amount / price
    return amount


def position_pnl_usd(spec: SymbolSpec, side: str, lots: float, entry: float, exit: float, price_for_conversion: float | None = None) -> float:
    """Gross P&L in USD for a position (quote currency converted)."""
    direction = 1.0 if side == "buy" else -1.0
    quote_pnl = (exit - entry) * direction * lots * spec.contract_size
    conv = price_for_conversion if price_for_conversion else exit
    return quote_to_usd(spec, quote_pnl, conv)


def spread_cost_usd(spec: SymbolSpec, lots: float, price: float) -> float:
    """Cost of crossing the spread on entry (half-spread applied on entry price)."""
    return quote_to_usd(spec, spec.spread_pips * spec.pip * lots * spec.contract_size, price)


def commission_usd(spec: SymbolSpec, lots: float) -> float:
    return spec.commission_per_lot * lots
