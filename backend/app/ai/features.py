"""Feature engineering and labelling for the ML models."""
from __future__ import annotations

import math

from ..symbols import TIMEFRAMES, SymbolSpec
from . import indicators as ind

FEATURE_VERSION = 1
WARMUP = 210

FEATURE_NAMES = [
    "ret1", "ret2", "ret3", "ret5", "ret10", "ret20",
    "rsi14", "macd_hist_atr", "macd_line_atr",
    "dist_ema20_atr", "dist_ema50_atr", "dist_ema200_atr", "ema20_50_atr", "ema50_200_atr",
    "ema20_slope_atr", "ema50_slope_atr",
    "atr_pct", "atr_ratio",
    "bb_pos", "bb_width_atr", "stoch_k", "stoch_kd",
    "adx", "di_diff",
    "body_atr", "upper_wick_atr", "lower_wick_atr", "close_pos",
    "vol20_norm", "dist_high20_atr", "dist_low20_atr", "zscore20",
    "consec_dir", "range_atr",
    "hour_sin", "hour_cos", "dow_sin", "dow_cos",
]


def session_name(ts: int) -> str:
    hour = (int(ts) % 86400) // 3600
    if hour < 7:
        return "tokyo"
    if hour < 12:
        return "london"
    if hour < 16:
        return "london_newyork_overlap"
    if hour < 21:
        return "newyork"
    return "sydney"


def compute_context(candles: list[dict]) -> dict:
    opens = [c["open"] for c in candles]
    highs = [c["high"] for c in candles]
    lows = [c["low"] for c in candles]
    closes = [c["close"] for c in candles]
    vols = [c.get("volume", 0.0) for c in candles]
    n = len(closes)
    ema20 = ind.ema(closes, 20)
    ema50 = ind.ema(closes, 50)
    ema200 = ind.ema(closes, 200)
    sma20 = ind.sma(closes, 20)
    std20 = ind.rolling_std(closes, 20)
    rsi14 = ind.rsi(closes, 14)
    macd_line, macd_sig, macd_hist = ind.macd(closes)
    atr14 = ind.atr(highs, lows, closes, 14)
    atr_sma100 = ind.sma([a if a is not None else 0.0 for a in atr14], 100)
    bb_mid, bb_up, bb_low = ind.bollinger(closes, 20, 2.0)
    stoch_k, stoch_d = ind.stochastic(highs, lows, closes, 14, 3)
    adx14, di_plus, di_minus = ind.adx(highs, lows, closes, 14)
    # log returns
    ret1 = [0.0] * n
    for i in range(1, n):
        if closes[i - 1] > 0 and closes[i] > 0:
            ret1[i] = math.log(closes[i] / closes[i - 1])
    vol20 = [None] * n
    for i in range(19, n):
        vol20[i] = float((sum(v * v for v in ret1[i - 19 : i + 1]) / 20.0) ** 0.5)
    return {
        "n": n, "opens": opens, "highs": highs, "lows": lows, "closes": closes, "vols": vols,
        "ret1": ret1, "ema20": ema20, "ema50": ema50, "ema200": ema200, "sma20": sma20, "std20": std20,
        "rsi14": rsi14, "macd_line": macd_line, "macd_sig": macd_sig, "macd_hist": macd_hist,
        "atr14": atr14, "atr_sma100": atr_sma100, "bb_mid": bb_mid, "bb_up": bb_up, "bb_low": bb_low,
        "stoch_k": stoch_k, "stoch_d": stoch_d, "adx14": adx14, "di_plus": di_plus, "di_minus": di_minus,
        "vol20": vol20,
    }


def feature_row(ctx: dict, i: int) -> list[float] | None:
    if i < WARMUP:
        return None
    c = ctx["closes"]
    o = ctx["opens"][i]
    h = ctx["highs"][i]
    l = ctx["lows"][i]
    atr = ctx["atr14"][i]
    ema20, ema50, ema200 = ctx["ema20"][i], ctx["ema50"][i], ctx["ema200"][i]
    rsi = ctx["rsi14"][i]
    macd_hist, macd_line = ctx["macd_hist"][i], ctx["macd_line"][i]
    std20 = ctx["std20"][i]
    adx, dip, dim = ctx["adx14"][i], ctx["di_plus"][i], ctx["di_minus"][i]
    vol20 = ctx["vol20"][i]
    atr_sma = ctx["atr_sma100"][i]
    bb_low, bb_up = ctx["bb_low"][i], ctx["bb_up"][i]
    k, d = ctx["stoch_k"][i], ctx["stoch_d"][i]
    if None in (atr, ema20, ema50, ema200, rsi, macd_hist, macd_line, std20, adx, dip, dim, vol20, atr_sma, bb_low, bb_up, k, d):
        return None
    if atr <= 0 or c[i] <= 0 or std20 <= 0 or atr_sma <= 0 or bb_up <= bb_low:
        return None
    px = c[i]
    r1 = ctx["ret1"]

    def ret(kb: int) -> float:
        base = c[i - kb] if i - kb >= 0 else None
        return math.log(px / base) if base and base > 0 else 0.0

    high20 = max(ctx["highs"][i - 19 : i + 1])
    low20 = min(ctx["lows"][i - 19 : i + 1])
    consec = 0
    for j in range(i, max(i - 6, 0), -1):
        d2 = c[j] - c[j - 1]
        if d2 > 0 and consec >= 0:
            consec += 1
        elif d2 < 0 and consec <= 0:
            consec -= 1
        else:
            break
    ts = ctx.get("timestamps")
    hour = ((int(ts[i]) % 86400) / 3600.0) if ts else 0.0
    dow = (((int(ts[i]) // 86400) + 4) % 7) if ts else 0  # 1970-01-01 was Thursday
    hr_angle = 2 * math.pi * hour / 24.0
    dow_angle = 2 * math.pi * dow / 7.0
    return [
        r1[i], ret(2), ret(3), ret(5), ret(10), ret(20),
        rsi / 100.0, macd_hist / atr, macd_line / atr,
        (px - ema20) / atr, (px - ema50) / atr, (px - ema200) / atr,
        (ema20 - ema50) / atr, (ema50 - ema200) / atr,
        (ema20 - (ctx["ema20"][i - 3] or ema20)) / atr,
        (ema50 - (ctx["ema50"][i - 5] or ema50)) / atr,
        atr / px * 100.0, atr / atr_sma,
        (px - bb_low) / (bb_up - bb_low), (bb_up - bb_low) / atr,
        k / 100.0, (k - d) / 100.0,
        adx / 100.0, (dip - dim) / 100.0,
        (px - o) / atr, (h - max(o, px)) / atr, (min(o, px) - l) / atr,
        (px - l) / max(h - l, 1e-12),
        vol20 / (atr / px), (px - high20) / atr, (px - low20) / atr,
        (px - ctx["sma20"][i]) / std20,
        max(-1.0, min(1.0, consec / 5.0)), (h - l) / atr,
        math.sin(hr_angle), math.cos(hr_angle), math.sin(dow_angle), math.cos(dow_angle),
    ]


def deadband_fraction(spec: SymbolSpec, price: float) -> float:
    """Round-trip trading cost as a fraction of price (spread + commission), with margin."""
    if price <= 0:
        return 0.0
    comm_price = (spec.commission_per_lot / spec.contract_size) * (price if spec.base == "USD" else 1.0)
    cost_price = spec.spread_pips * spec.pip + comm_price
    return 1.5 * cost_price / price


def build_dataset(candles: list[dict], spec: SymbolSpec, timeframe: str, horizon: int | None = None):
    """Return (X, y, meta) where meta has timestamps, future_returns and deadband per sample."""
    import numpy as np

    h = horizon or TIMEFRAMES[timeframe]["horizon"]
    n = len(candles)
    if n < WARMUP + h + 50:
        raise ValueError(f"Not enough candles for training: {n}")
    ctx = compute_context(candles)
    ctx["timestamps"] = [c["ts"] for c in candles]
    closes = ctx["closes"]
    rows, labels, stamps, future, bands = [], [], [], [], []
    for i in range(WARMUP, n - h):
        row = feature_row(ctx, i)
        if row is None:
            continue
        ret = (closes[i + h] - closes[i]) / closes[i]
        band = deadband_fraction(spec, closes[i])
        if ret > band:
            y = 2
        elif ret < -band:
            y = 0
        else:
            y = 1
        rows.append(row)
        labels.append(y)
        stamps.append(candles[i]["ts"])
        future.append(ret)
        bands.append(band)
    X = np.asarray(rows, dtype=np.float64)
    y = np.asarray(labels, dtype=np.int64)
    meta = {
        "timestamps": stamps,
        "future_returns": future,
        "deadbands": bands,
        "horizon": h,
        "feature_names": list(FEATURE_NAMES),
        "warmup": WARMUP,
    }
    return X, y, meta


def latest_feature_row(candles: list[dict], ctx: dict | None = None) -> list[float] | None:
    if len(candles) <= WARMUP:
        return None
    if ctx is None:
        ctx = compute_context(candles)
        ctx["timestamps"] = [c["ts"] for c in candles]
    return feature_row(ctx, len(candles) - 1)
