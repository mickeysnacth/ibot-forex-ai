"""Technical indicators (pure Python, NaN-free warm-up as None)."""
from __future__ import annotations

import math


def sma(values: list[float], period: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if period <= 0:
        return out
    s = 0.0
    for i, v in enumerate(values):
        s += v
        if i >= period:
            s -= values[i - period]
        if i >= period - 1:
            out[i] = s / period
    return out


def ema(values: list[float], period: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if not values or period <= 0:
        return out
    k = 2.0 / (period + 1.0)
    prev = values[0]
    out[0] = prev
    for i in range(1, len(values)):
        prev = values[i] * k + prev * (1 - k)
        out[i] = prev
    return out


def rolling_std(values: list[float], period: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if period <= 1:
        return out
    s = 0.0
    s2 = 0.0
    for i, v in enumerate(values):
        s += v
        s2 += v * v
        if i >= period:
            s -= values[i - period]
            s2 -= values[i - period] ** 2
        if i >= period - 1:
            mean = s / period
            var = max(s2 / period - mean * mean, 0.0)
            out[i] = math.sqrt(var)
    return out


def rsi(closes: list[float], period: int = 14) -> list[float | None]:
    out: list[float | None] = [None] * len(closes)
    if len(closes) <= period:
        return out
    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0.0)
        losses += max(-d, 0.0)
    avg_g = gains / period
    avg_l = losses / period
    out[period] = 100.0 if avg_l == 0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l)
    for i in range(period + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        avg_g = (avg_g * (period - 1) + max(d, 0.0)) / period
        avg_l = (avg_l * (period - 1) + max(-d, 0.0)) / period
        out[i] = 100.0 if avg_l == 0 else 100.0 - 100.0 / (1.0 + avg_g / avg_l)
    return out


def macd(closes: list[float], fast: int = 12, slow: int = 26, signal: int = 9):
    ef = ema(closes, fast)
    es = ema(closes, slow)
    line: list[float | None] = [None if (ef[i] is None or es[i] is None) else ef[i] - es[i] for i in range(len(closes))]
    valid = [v for v in line if v is not None]
    sig_valid = ema(valid, signal)
    sig: list[float | None] = [None] * len(closes)
    j = 0
    for i in range(len(closes)):
        if line[i] is not None:
            sig[i] = sig_valid[j]
            j += 1
    hist = [None if (line[i] is None or sig[i] is None) else line[i] - sig[i] for i in range(len(closes))]
    return line, sig, hist


def atr(highs: list[float], lows: list[float], closes: list[float], period: int = 14) -> list[float | None]:
    n = len(closes)
    out: list[float | None] = [None] * n
    if n < 2:
        return out
    trs = [highs[0] - lows[0]]
    for i in range(1, n):
        trs.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
    if n < period:
        return out
    first = sum(trs[:period]) / period
    out[period - 1] = first
    prev = first
    for i in range(period, n):
        prev = (prev * (period - 1) + trs[i]) / period
        out[i] = prev
    return out


def bollinger(closes: list[float], period: int = 20, mult: float = 2.0):
    mid = sma(closes, period)
    sd = rolling_std(closes, period)
    upper = [None if (mid[i] is None or sd[i] is None) else mid[i] + mult * sd[i] for i in range(len(closes))]
    lower = [None if (mid[i] is None or sd[i] is None) else mid[i] - mult * sd[i] for i in range(len(closes))]
    return mid, upper, lower


def stochastic(highs: list[float], lows: list[float], closes: list[float], k_period: int = 14, d_period: int = 3):
    n = len(closes)
    k: list[float | None] = [None] * n
    for i in range(k_period - 1, n):
        hh = max(highs[i - k_period + 1 : i + 1])
        ll = min(lows[i - k_period + 1 : i + 1])
        k[i] = 50.0 if hh == ll else (closes[i] - ll) / (hh - ll) * 100.0
    valid = [v for v in k if v is not None]
    d_valid = sma(valid, d_period)
    d: list[float | None] = [None] * n
    j = 0
    for i in range(n):
        if k[i] is not None:
            d[i] = d_valid[j]
            j += 1
    return k, d


def adx(highs: list[float], lows: list[float], closes: list[float], period: int = 14):
    n = len(closes)
    adx_out: list[float | None] = [None] * n
    di_plus: list[float | None] = [None] * n
    di_minus: list[float | None] = [None] * n
    if n <= period * 2:
        return adx_out, di_plus, di_minus
    trs = [0.0] * n
    plus_dm = [0.0] * n
    minus_dm = [0.0] * n
    for i in range(1, n):
        trs[i] = max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
        up = highs[i] - highs[i - 1]
        dn = lows[i - 1] - lows[i]
        plus_dm[i] = up if (up > dn and up > 0) else 0.0
        minus_dm[i] = dn if (dn > up and dn > 0) else 0.0
    sm_tr = sum(trs[1 : period + 1])
    sm_p = sum(plus_dm[1 : period + 1])
    sm_m = sum(minus_dm[1 : period + 1])
    dxs: list[float | None] = [None] * n
    for i in range(period, n):
        if i > period:
            sm_tr = sm_tr - sm_tr / period + trs[i]
            sm_p = sm_p - sm_p / period + plus_dm[i]
            sm_m = sm_m - sm_m / period + minus_dm[i]
        p = 100.0 * sm_p / sm_tr if sm_tr > 0 else 0.0
        m = 100.0 * sm_m / sm_tr if sm_tr > 0 else 0.0
        di_plus[i] = p
        di_minus[i] = m
        dxs[i] = 0.0 if (p + m) == 0 else 100.0 * abs(p - m) / (p + m)
    first_dx = [v for v in dxs[period:] if v is not None]
    if len(first_dx) < period:
        return adx_out, di_plus, di_minus
    prev = sum(first_dx[:period]) / period
    adx_out[2 * period - 1] = prev
    idx = 2 * period
    for i in range(period + period, n):
        prev = (prev * (period - 1) + (dxs[i] or 0.0)) / period
        adx_out[i] = prev
        idx += 1
    return adx_out, di_plus, di_minus


def support_resistance(highs: list[float], lows: list[float], lookback: int = 50) -> tuple[float, float]:
    hh = highs[-lookback:] if len(highs) >= lookback else highs
    ll = lows[-lookback:] if len(lows) >= lookback else lows
    return min(ll), max(hh)


def candle_patterns(candles: list[dict]) -> list[str]:
    if len(candles) < 2:
        return []
    c = candles[-1]
    p = candles[-2]
    out: list[str] = []
    body = abs(c["close"] - c["open"])
    rng = max(c["high"] - c["low"], 1e-12)
    pbody = abs(p["close"] - p["open"])
    if p["close"] < p["open"] and c["close"] > c["open"] and c["close"] >= p["open"] and c["open"] <= p["close"]:
        out.append("bullish_engulfing")
    if p["close"] > p["open"] and c["close"] < c["open"] and c["close"] <= p["open"] and c["open"] >= p["close"]:
        out.append("bearish_engulfing")
    if body <= rng * 0.1:
        out.append("doji")
    upper = c["high"] - max(c["open"], c["close"])
    lower = min(c["open"], c["close"]) - c["low"]
    if lower >= body * 2 and upper <= body * 0.6 and c["close"] > c["open"]:
        out.append("hammer")
    if upper >= body * 2 and lower <= body * 0.6 and c["close"] < c["open"]:
        out.append("shooting_star")
    if c["high"] <= p["high"] and c["low"] >= p["low"]:
        out.append("inside_bar")
    return out


def last_valid(values: list[float | None]) -> float | None:
    for v in reversed(values):
        if v is not None:
            return v
    return None
