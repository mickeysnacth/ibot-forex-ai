"""Technical analysis, market-condition classification and strategy filters."""
from __future__ import annotations

from ..symbols import TIMEFRAMES, SYMBOLS, resolve_symbol, resolve_timeframe
from . import indicators as ind
from .features import compute_context, session_name

STRATEGIES = ["ai", "ai_trend", "ai_strict"]
STRATEGY_LABELS = {
    "ai": "AI model signal (calibrated probability threshold)",
    "ai_trend": "AI model + trend filter (EMA structure must agree)",
    "ai_strict": "AI model + trend + momentum + RSI filter (strictest)",
}
DEFAULT_STRATEGY = "ai_trend"


def _r(v, digits=5):
    return None if v is None else round(float(v), digits)


def classify_condition(trend: str, volatility: str) -> str:
    if volatility == "high":
        return "volatile"
    if trend == "bullish":
        return "bullish_trend"
    if trend == "bearish":
        return "bearish_trend"
    return "ranging"


def analyze(symbol: str, timeframe: str, candles: list[dict]) -> dict:
    spec = resolve_symbol(symbol)
    tf = resolve_timeframe(timeframe)
    if len(candles) < 30:
        return {"ok": False, "error": "Not enough candles for analysis"}
    ctx = compute_context(candles)
    ctx["timestamps"] = [c["ts"] for c in candles]
    i = len(candles) - 1
    px = ctx["closes"][i]
    atr = ctx["atr14"][i] or 0.0
    ema20, ema50, ema200 = ctx["ema20"][i], ctx["ema50"][i], ctx["ema200"][i]
    rsi = ctx["rsi14"][i] or 50.0
    macd_hist = ctx["macd_hist"][i] or 0.0
    macd_line = ctx["macd_line"][i] or 0.0
    macd_sig = ctx["macd_sig"][i] or 0.0
    adx = ctx["adx14"][i] or 0.0
    dip, dim = ctx["di_plus"][i] or 0.0, ctx["di_minus"][i] or 0.0
    atr_pct = (atr / px * 100.0) if px else 0.0
    atr_avg = ctx["atr_sma100"][i] or atr or 1e-12
    atr_ratio = atr / atr_avg if atr_avg else 1.0
    k = ctx["stoch_k"][i] or 50.0
    d = ctx["stoch_d"][i] or 50.0
    bb_mid, bb_up, bb_low = ctx["bb_mid"][i], ctx["bb_up"][i], ctx["bb_low"][i]

    ema50_prev = ctx["ema50"][i - 10] if i >= 10 and ctx["ema50"][i - 10] is not None else ema50
    slope50 = ((ema50 - ema50_prev) / atr) if (ema50 is not None and ema50_prev is not None and atr > 0) else 0.0

    if ema20 is not None and ema50 is not None and ema200 is not None:
        if ema20 > ema50 > ema200 and slope50 > 0.05:
            trend = "bullish"
        elif ema20 < ema50 < ema200 and slope50 < -0.05:
            trend = "bearish"
        else:
            trend = "sideways"
    else:
        trend = "sideways"

    if rsi >= 70:
        rsi_state = "overbought"
    elif rsi <= 30:
        rsi_state = "oversold"
    elif rsi > 55:
        rsi_state = "bullish"
    elif rsi < 45:
        rsi_state = "bearish"
    else:
        rsi_state = "neutral"

    if macd_hist > 0 and macd_line > macd_sig:
        momentum = "bullish"
    elif macd_hist < 0 and macd_line < macd_sig:
        momentum = "bearish"
    else:
        momentum = "neutral"

    if atr_ratio > 1.35 or atr_pct > 3.5:
        volatility = "high"
    elif atr_ratio < 0.7:
        volatility = "low"
    else:
        volatility = "normal"

    spread_price = spec.spread_pips * spec.pip
    spread_vs_atr = (spread_price / atr) if atr > 0 else 0.0
    if volatility == "high" or spread_vs_atr > 0.25:
        risk_level = "high"
    elif volatility == "low" or spread_vs_atr > 0.12:
        risk_level = "medium"
    else:
        risk_level = "low"

    condition = classify_condition(trend, volatility)
    highs = ctx["highs"]
    lows = ctx["lows"]
    support, resistance = ind.support_resistance(highs, lows, 50)
    session = session_name(candles[-1]["ts"])
    patterns = ind.candle_patterns(candles)

    trend_txt = {
        "bullish": f"EMA20 {ema20:.{spec.digits}f} > EMA50 {ema50:.{spec.digits}f} > EMA200 {ema200:.{spec.digits}f} and EMA50 is rising",
        "bearish": f"EMA20 {ema20:.{spec.digits}f} < EMA50 {ema50:.{spec.digits}f} < EMA200 {ema200:.{spec.digits}f} and EMA50 is falling",
        "sideways": "EMA20/EMA50/EMA200 are not aligned in a clear trend",
    }[trend]
    reasons = [
        f"Trend: {trend} - {trend_txt} (ADX {adx:.1f}).",
        f"Momentum: RSI(14) {rsi:.1f} ({rsi_state}), MACD histogram {macd_hist / atr if atr else 0:.2f} ATR ({momentum})",
        f"Volatility: {volatility} - ATR(14) {atr_pct:.2f}% of price, {atr_ratio:.2f}x its 100-bar average",
        f"Range: support {support:.{spec.digits}f} / resistance {resistance:.{spec.digits}f}; price is {(resistance - px) / atr if atr else 0:.2f} ATR below resistance and {(px - support) / atr if atr else 0:.2f} ATR above support",
        f"Trading cost: configured spread {spec.spread_pips} pips = {spread_vs_atr:.2f} ATR",
        f"Session: {session} (UTC)",
    ]
    if patterns:
        reasons.append("Candle patterns: " + ", ".join(p.replace("_", " ") for p in patterns))
    reasons.append(f"Market condition: {condition}; risk level: {risk_level}")
    return {
        "ok": True,
        "symbol": spec.code,
        "timeframe": tf,
        "bar_time": candles[-1]["ts"],
        "price": px,
        "trend": trend,
        "momentum": momentum,
        "volatility": volatility,
        "rsi_state": rsi_state,
        "condition": condition,
        "risk_level": risk_level,
        "session": session,
        "patterns": patterns,
        "indicators": {
            "ema20": _r(ema20, spec.digits), "ema50": _r(ema50, spec.digits), "ema200": _r(ema200, spec.digits),
            "rsi14": _r(rsi, 2), "macd_line": _r(macd_line, spec.digits + 1), "macd_signal": _r(macd_sig, spec.digits + 1), "macd_hist": _r(macd_hist, spec.digits + 1),
            "atr14": _r(atr, spec.digits + 1), "atr_pct": _r(atr_pct, 3), "atr_ratio": _r(atr_ratio, 3),
            "bb_upper": _r(bb_up, spec.digits), "bb_mid": _r(bb_mid, spec.digits), "bb_lower": _r(bb_low, spec.digits),
            "stoch_k": _r(k, 2), "stoch_d": _r(d, 2), "adx14": _r(adx, 2), "di_plus": _r(dip, 2), "di_minus": _r(dim, 2),
            "support": _r(support, spec.digits), "resistance": _r(resistance, spec.digits),
            "spread_pips": spec.spread_pips, "spread_vs_atr": _r(spread_vs_atr, 3),
            "pip": spec.pip, "digits": spec.digits,
        },
        "reasons": reasons,
        "summary": "; ".join(r.rstrip(".") for r in reasons[:3]),
    }


def apply_strategy(strategy: str, prediction: dict | None, analysis: dict | None, model_info: dict | None = None) -> dict:
    """Combine the calibrated model prediction with strategy filters.

    Returns {"direction": "buy"|"sell"|"neutral"|None, "actionable": bool, "reasons": [...]}.
    """
    strategy = strategy if strategy in STRATEGIES else DEFAULT_STRATEGY
    reasons: list[str] = []
    if prediction is None or model_info is None:
        return {"direction": None, "actionable": False, "reasons": ["No active calibrated model for this symbol/timeframe. Train a model first."], "strategy": strategy}
    direction = prediction["direction"]
    conf = prediction["confidence"]
    probs = prediction["probs"]
    reasons.append(
        f"Calibrated model outcome: {direction.upper() if direction != 'neutral' else 'NEUTRAL'} at {conf:.1%} confidence (P sell {probs['sell']:.1%} / neutral {probs['neutral']:.1%} / buy {probs['buy']:.1%}), model v{prediction['model_version']} ({prediction['algorithm']})"
    )
    if direction == "neutral":
        reasons.append("Probability of a move larger than trading costs is below the directional classes; no trade.")
        return {"direction": "neutral", "actionable": False, "reasons": reasons, "strategy": strategy}
    if analysis is None or not analysis.get("ok"):
        reasons.append("Technical analysis unavailable; strategy filters cannot be evaluated.")
        return {"direction": direction, "actionable": False, "reasons": reasons, "strategy": strategy}
    trend = analysis["trend"]
    momentum = analysis["momentum"]
    rsi_state = analysis["rsi_state"]
    if strategy == "ai":
        reasons.append("Strategy 'ai': no technical filter, model probability decides.")
        return {"direction": direction, "actionable": True, "reasons": reasons, "strategy": strategy}
    if strategy in ("ai_trend", "ai_strict"):
        want = "bullish" if direction == "buy" else "bearish"
        if trend != want:
            reasons.append(f"Trend filter rejected the {direction} signal: current trend is {trend} (need {want}).")
            return {"direction": direction, "actionable": False, "reasons": reasons, "strategy": strategy}
        reasons.append(f"Trend filter passed: trend is {trend}.")
        if strategy == "ai_strict":
            if momentum != want:
                reasons.append(f"Momentum filter rejected the {direction} signal: MACD momentum is {momentum} (need {want}).")
                return {"direction": direction, "actionable": False, "reasons": reasons, "strategy": strategy}
            if direction == "buy" and rsi_state in ("overbought",):
                reasons.append("RSI filter rejected the buy signal: RSI is overbought (>=70).")
                return {"direction": direction, "actionable": False, "reasons": reasons, "strategy": strategy}
            if direction == "sell" and rsi_state in ("oversold",):
                reasons.append("RSI filter rejected the sell signal: RSI is oversold (<=30).")
                return {"direction": direction, "actionable": False, "reasons": reasons, "strategy": strategy}
            reasons.append("Momentum and RSI filters passed.")
    return {"direction": direction, "actionable": True, "reasons": reasons, "strategy": strategy}
