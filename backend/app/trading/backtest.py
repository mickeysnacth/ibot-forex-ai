"""Causal, cost-aware historical backtester.

Strategies
----------
* ``ai`` / ``ai_trend`` / ``ai_strict`` - walk-forward ML signals: for each test
  block the model is trained only on data *before* the block (expanding window),
  calibrated on a holdout at the end of the training window, then used to label
  the block. Signals at bar close are executed at the next bar open.
* ``ma_rsi`` - rule-based EMA/MACD/RSI strategy (no ML involved).
* ``buy_hold`` - benchmark.

Execution model: one position per symbol at a time, sized by risk % with SL/TP
from ATR, SL/TP checked intrabar against high/low (stop assumed first when both
levels are touched within one bar), time exit after max_hold_bars, costs =
configured spread + commission per round trip. All timestamps are bar-open UTC.
"""
from __future__ import annotations

import asyncio
import math
from datetime import datetime, timezone

import numpy as np
from sqlalchemy import select

from .. import database
from ..ai import analysis as ai_analysis
from ..ai import engine as ai_engine
from ..ai import features as feat
from ..ai.numpy_ml import softmax
from ..models import BacktestRun
from ..symbols import TIMEFRAMES, SYMBOLS, SymbolSpec, commission_usd, position_pnl_usd, resolve_symbol, resolve_timeframe, spread_cost_usd
from ..util import iso, json_safe, utcnow
from .risk import RiskConfig, compute_lots, stop_levels

STRATEGIES = ["ai", "ai_trend", "ai_strict", "ma_rsi", "buy_hold"]


def _make_bt_estimator(algorithm: str):
    hp = dict(ai_engine.ALGORITHMS.get(algorithm, ai_engine.ALGORITHMS[ai_engine.DEFAULT_ALGORITHM]))
    hp.pop("early_stopping_rounds", None)
    if algorithm == "logistic":
        from ..ai.numpy_ml import LogisticRegressionClassifier

        return LogisticRegressionClassifier(**hp)
    from ..ai.numpy_ml import HistGradientBoostingClassifier

    hp["n_estimators"] = min(hp.get("n_estimators", 120), 90)
    return HistGradientBoostingClassifier(**hp)


def _fit_and_predict(X_tr, y_tr, X_te, algorithm):
    n_tr = len(y_tr)
    fit_end = int(n_tr * 0.80)
    val_end = int(n_tr * 0.90)
    if len(np.unique(y_tr)) < 2:
        return None
    if n_tr >= 300:
        est = _make_bt_estimator(algorithm)
        est.fit(X_tr[:fit_end], y_tr[:fit_end], eval_set=(X_tr[fit_end:val_end], y_tr[fit_end:val_end]), early_stopping_rounds=12)
        cal_X, cal_y = X_tr[val_end:], y_tr[val_end:]
    else:
        est = _make_bt_estimator(algorithm)
        split = int(n_tr * 0.85)
        est.fit(X_tr[:split], y_tr[:split])
        cal_X, cal_y = X_tr[split:], y_tr[split:]
    from ..ai.numpy_ml import TemperatureCalibrator

    cal = TemperatureCalibrator()
    if len(cal_y) >= 30:
        cal.fit(est.decision_function(cal_X), cal_y)
    return cal.transform(est.decision_function(X_te))


def _simulate(candles: list[dict], entries: dict[int, dict], spec: SymbolSpec, risk: RiskConfig, initial_balance: float, max_hold_bars: int, start_idx: int) -> dict:
    equity = initial_balance
    peak = initial_balance
    trades = []
    curve = [{"t": candles[start_idx]["ts"], "equity": round(equity, 2)}]
    n = len(candles)
    i = start_idx
    while i < n - 2:
        sig = entries.get(i)
        if sig is None:
            i += 1
            continue
        side = sig["direction"]
        atr = sig.get("atr") or 0.0
        entry_idx = i + 1
        entry_price = float(candles[entry_idx]["open"])
        if atr <= 0 or entry_price <= 0:
            i += 1
            continue
        sl, tp = stop_levels(spec, side, entry_price, atr, risk)
        stop_dist = abs(entry_price - sl)
        lots, err = compute_lots(spec, equity, stop_dist, risk)
        if err or lots <= 0:
            i += 1
            continue
        exit_price = None
        exit_idx = None
        reason = None
        for j in range(entry_idx, min(n, entry_idx + max_hold_bars)):
            bar = candles[j]
            if side == "buy":
                if bar["low"] <= sl:
                    exit_price = min(sl, bar["open"]) if bar["open"] < sl else sl
                    exit_idx, reason = j, "stop_loss"
                    break
                if bar["high"] >= tp:
                    exit_price, exit_idx, reason = tp, j, "take_profit"
                    break
            else:
                if bar["high"] >= sl:
                    exit_price = max(sl, bar["open"]) if bar["open"] > sl else sl
                    exit_idx, reason = j, "stop_loss"
                    break
                if bar["low"] <= tp:
                    exit_price, exit_idx, reason = tp, j, "take_profit"
                    break
        if exit_price is None:
            exit_idx = min(n - 1, entry_idx + max_hold_bars - 1)
            exit_price = float(candles[exit_idx]["close"])
            reason = "time_exit"
        costs = spread_cost_usd(spec, lots, entry_price) + commission_usd(spec, lots)
        gross = position_pnl_usd(spec, side, lots, entry_price, exit_price)
        pnl = gross - costs
        equity += pnl
        peak = max(peak, equity)
        trades.append(
            {
                "side": side,
                "lots": round(lots, 2),
                "entry_time": iso(datetime.fromtimestamp(candles[entry_idx]["ts"], tz=timezone.utc)),
                "exit_time": iso(datetime.fromtimestamp(candles[exit_idx]["ts"], tz=timezone.utc)),
                "entry_price": round(entry_price, spec.digits),
                "exit_price": round(exit_price, spec.digits),
                "stop_loss": sl,
                "take_profit": tp,
                "exit_reason": reason,
                "costs": round(costs, 4),
                "pnl": round(pnl, 2),
                "equity_after": round(equity, 2),
                "bars_held": exit_idx - entry_idx + 1,
                "confidence": sig.get("confidence"),
            }
        )
        curve.append({"t": candles[exit_idx]["ts"], "equity": round(equity, 2)})
        i = exit_idx + 1
    return _summarize(trades, equity, initial_balance, curve)


def _summarize(trades: list[dict], final_equity: float, initial: float, curve: list[dict]) -> dict:
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] < 0]
    gross_win = sum(t["pnl"] for t in wins)
    gross_loss = -sum(t["pnl"] for t in losses)
    eq = [p["equity"] for p in curve]
    peak = initial
    max_dd = 0.0
    for v in eq:
        peak = max(peak, v)
        if peak > 0:
            max_dd = max(max_dd, (peak - v) / peak * 100.0)
    pnls = np.asarray([t["pnl"] for t in trades], dtype=np.float64)
    sharpe = None
    if len(pnls) > 2 and pnls.std() > 0:
        sharpe = round(float(pnls.mean() / pnls.std() * math.sqrt(len(pnls))), 3)
    return {
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / len(trades), 4) if trades else None,
        "net_pnl": round(final_equity - initial, 2),
        "return_pct": round((final_equity - initial) / initial * 100.0, 3) if initial else None,
        "final_equity": round(final_equity, 2),
        "profit_factor": round(gross_win / gross_loss, 3) if gross_loss > 0 else None,
        "avg_win": round(gross_win / len(wins), 2) if wins else None,
        "avg_loss": round(-gross_loss / len(losses), 2) if losses else None,
        "expectancy": round(float(pnls.mean()), 2) if len(pnls) else None,
        "max_drawdown_pct": round(max_dd, 3),
        "sharpe_per_trade": sharpe,
        "total_costs": round(sum(t["costs"] for t in trades), 2),
        "equity_curve": curve[-150:],
        "trade_list": trades[-200:],
    }


def _bar_filters(ctx: dict, i: int, spec: SymbolSpec) -> dict:
    """Compute strategy filter state at bar i without look-ahead."""
    atr = ctx["atr14"][i]
    ema20, ema50, ema200 = ctx["ema20"][i], ctx["ema50"][i], ctx["ema200"][i]
    rsi = ctx["rsi14"][i]
    macd_hist = ctx["macd_hist"][i]
    slope = 0.0
    if i >= 10 and ctx["ema50"][i - 10] is not None and ema50 is not None and atr:
        slope = (ema50 - ctx["ema50"][i - 10]) / atr
    if ema20 is not None and ema50 is not None and ema200 is not None:
        if ema20 > ema50 > ema200 and slope > 0.05:
            trend = "bullish"
        elif ema20 < ema50 < ema200 and slope < -0.05:
            trend = "bearish"
        else:
            trend = "sideways"
    else:
        trend = "sideways"
    if macd_hist is None:
        momentum = "neutral"
        macd_hist = 0.0
    else:
        momentum = "bullish" if macd_hist > 0 else ("bearish" if macd_hist < 0 else "neutral")
    return {"atr": atr or 0.0, "trend": trend, "momentum": momentum, "rsi": rsi if rsi is not None else 50.0}


def _passes_filters(strategy: str, direction: str, flt: dict) -> bool:
    if strategy == "ai":
        return True
    want = "bullish" if direction == "buy" else "bearish"
    if flt["trend"] != want:
        return False
    if strategy == "ai_strict":
        if flt["momentum"] != want:
            return False
        if direction == "buy" and flt["rsi"] >= 70:
            return False
        if direction == "sell" and flt["rsi"] <= 30:
            return False
    return True


def backtest_symbol(symbol: str, timeframe: str, candles: list[dict], strategy: str, risk: RiskConfig, initial_balance: float, algorithm: str, test_frac: float = 0.35, n_blocks: int = 3, source: str = "unknown") -> dict:
    spec = SYMBOLS[symbol]
    tf = resolve_timeframe(timeframe)
    horizon = TIMEFRAMES[tf]["horizon"]
    meta_tf = TIMEFRAMES[tf]
    n = len(candles)
    if n < feat.WARMUP + 80:
        return {"symbol": symbol, "error": f"Not enough historical bars ({n}) for a backtest on {tf}."}
    ctx = feat.compute_context(candles)
    ctx["timestamps"] = [c["ts"] for c in candles]
    result_meta = {"symbol": symbol, "timeframe": tf, "strategy": strategy, "bars": n, "data_source": source, "data_start": iso(datetime.fromtimestamp(candles[0]["ts"], tz=timezone.utc)), "data_end": iso(datetime.fromtimestamp(candles[-1]["ts"], tz=timezone.utc)), "initial_balance": initial_balance, "cost_model": f"spread {spec.spread_pips} pips + ${spec.commission_per_lot}/lot commission per round trip"}
    if strategy == "buy_hold":
        start_idx = int(n * (1 - test_frac))
        start_idx = max(start_idx, feat.WARMUP)
        entry = float(candles[start_idx]["open"])
        exitp = float(candles[-1]["close"])
        lots, _ = compute_lots(spec, initial_balance, max(abs(entry) * 0.05, spec.pip * 20), risk)
        lots = lots or spec.min_lots
        costs = spread_cost_usd(spec, lots, entry) + commission_usd(spec, lots)
        pnl = position_pnl_usd(spec, "buy", lots, entry, exitp) - costs
        trades = [{"side": "buy", "lots": round(lots, 2), "entry_time": iso(datetime.fromtimestamp(candles[start_idx]["ts"], tz=timezone.utc)), "exit_time": iso(datetime.fromtimestamp(candles[-1]["ts"], tz=timezone.utc)), "entry_price": round(entry, spec.digits), "exit_price": round(exitp, spec.digits), "stop_loss": None, "take_profit": None, "exit_reason": "end_of_data", "costs": round(costs, 4), "pnl": round(pnl, 2), "equity_after": round(initial_balance + pnl, 2), "bars_held": n - 1 - start_idx, "confidence": None}]
        curve = [{"t": candles[start_idx]["ts"], "equity": round(initial_balance, 2)}, {"t": candles[-1]["ts"], "equity": round(initial_balance + pnl, 2)}]
        return {**result_meta, "summary": _summarize(trades, initial_balance + pnl, initial_balance, curve), "benchmark": {"buy_hold_return_pct": round((exitp - entry) / entry * 100, 3)}}
    start_test = int(n * (1 - test_frac))
    entries: dict[int, dict] = {}
    if strategy == "ma_rsi":
        for i in range(max(start_test, feat.WARMUP), n - 1):
            flt = _bar_filters(ctx, i, spec)
            if flt["atr"] <= 0:
                continue
            direction = None
            if flt["trend"] == "bullish" and flt["momentum"] == "bullish" and flt["rsi"] > 50:
                direction = "buy"
            elif flt["trend"] == "bearish" and flt["momentum"] == "bearish" and flt["rsi"] < 50:
                direction = "sell"
            if direction:
                entries[i] = {"direction": direction, "confidence": None, "atr": flt["atr"]}
        max_hold = max(horizon * 3, 10)
    else:
        X, y, meta = feat.build_dataset(candles, spec, tf, horizon)
        if len(y) < 150:
            return {"symbol": symbol, "error": "Not enough samples for ML backtest."}
        n_samples = len(y)
        s_start = int(n_samples * (1 - test_frac))
        if n_samples - s_start < 30:
            return {"symbol": symbol, "error": "Test segment too short."}
        blocks = np.array_split(np.arange(s_start, n_samples), n_blocks)
        for blk in blocks:
            if len(blk) == 0:
                continue
            b0 = int(blk[0])
            if b0 < 120:
                continue
            probs = _fit_and_predict(X[:b0], y[:b0], X[blk], algorithm)
            if probs is None:
                continue
            for local_i, s_idx in enumerate(blk):
                p = probs[local_i]
                cls = int(np.argmax(p))
                if cls == 1 or float(p[cls]) < risk.min_confidence:
                    continue
                direction = "buy" if cls == 2 else "sell"
                bar_i = feat.WARMUP + int(s_idx)
                if bar_i >= n - 1:
                    continue
                flt = _bar_filters(ctx, bar_i, spec)
                if flt["atr"] <= 0 or not _passes_filters(strategy, direction, flt):
                    continue
                entries[bar_i] = {"direction": direction, "confidence": round(float(p[cls]), 4), "atr": flt["atr"]}
        max_hold = max(horizon * 2, 4)
    summary = _simulate(candles, entries, spec, risk, initial_balance, max_hold, max(start_test, feat.WARMUP))
    # buy & hold benchmark over the same test window
    s0 = max(start_test, feat.WARMUP)
    bh = (candles[-1]["close"] - candles[s0]["open"]) / candles[s0]["open"] * 100 if candles[s0]["open"] else None
    return {**result_meta, "summary": summary, "benchmark": {"buy_hold_return_pct": round(bh, 3) if bh is not None else None, "signals_generated": len(entries)}}


def run_backtest_sync(history: dict[str, tuple[list[dict], str]], strategy: str, timeframe: str, risk: RiskConfig, initial_balance: float, algorithm: str, test_frac: float = 0.35, n_blocks: int = 3) -> dict:
    per_symbol = {}
    total_pnl = 0.0
    total_trades = 0
    wins = 0
    gross_win = 0.0
    gross_loss = 0.0
    for symbol, (rows, source) in history.items():
        res = backtest_symbol(symbol, timeframe, rows, strategy, risk, initial_balance, algorithm, test_frac, n_blocks, source)
        per_symbol[symbol] = res
        if "summary" in res:
            s = res["summary"]
            total_pnl += s["net_pnl"]
            total_trades += s["trades"]
            wins += s["wins"]
            gross_win += s["avg_win"] * s["wins"] if s["avg_win"] else 0.0
            gross_loss += (s["avg_loss"] * -1) * s["losses"] if s["avg_loss"] else 0.0
    portfolio_equity = initial_balance + total_pnl
    return {
        "strategy": strategy,
        "timeframe": timeframe,
        "algorithm": algorithm if strategy.startswith("ai") else None,
        "initial_balance": initial_balance,
        "test_frac": test_frac,
        "risk": risk.to_dict(),
        "portfolio": {
            "net_pnl": round(total_pnl, 2),
            "return_pct": round(total_pnl / initial_balance * 100.0, 3) if initial_balance else None,
            "final_equity": round(portfolio_equity, 2),
            "trades": total_trades,
            "win_rate": round(wins / total_trades, 4) if total_trades else None,
            "profit_factor": round(gross_win / gross_loss, 3) if gross_loss > 0 else None,
        },
        "symbols": per_symbol,
        "notes": [
            "Signals are evaluated on closed bars and executed at the next bar's open (no look-ahead).",
            "SL/TP are checked intrabar against high/low; when both would be hit in one bar the stop is assumed to trigger first.",
            "Costs: configured spread + commission per round trip. Swap/overnight financing and slippage beyond stop gaps are not modeled.",
            "Past performance on historical data does not guarantee future results.",
        ],
    }


async def run_backtest(market, user_id: int, symbols: list[str], timeframe: str, strategy: str, risk: RiskConfig, initial_balance: float, algorithm: str = ai_engine.DEFAULT_ALGORITHM, test_frac: float = 0.35) -> dict:
    symbols = [resolve_symbol(s).code for s in symbols]
    tf = resolve_timeframe(timeframe)
    if strategy not in STRATEGIES:
        raise ValueError(f"Unknown strategy: {strategy}")
    min_bars = TIMEFRAMES[tf]["ml_bars"]
    history: dict[str, tuple[list[dict], str]] = {}
    errors: dict[str, str] = {}
    for s in symbols:
        try:
            rows, source = await market.get_history(s, tf, min_bars)
            if len(rows) < feat.WARMUP + 80:
                errors[s] = f"not enough history ({len(rows)} bars)"
                continue
            history[s] = (rows, source)
        except Exception as exc:
            errors[s] = str(exc)
    if not history:
        raise ValueError("No market data available for the selected symbols: " + "; ".join(f"{k}: {v}" for k, v in errors.items()))
    result = await asyncio.to_thread(run_backtest_sync, history, strategy, tf, risk, float(initial_balance), algorithm, test_frac)
    result["requested_symbols"] = symbols
    result["errors"] = errors
    result["created_at"] = iso(utcnow())
    with database.session_scope() as db:
        row = BacktestRun(
            user_id=user_id, strategy=strategy, timeframe=tf, symbols=symbols,
            params={"initial_balance": initial_balance, "test_frac": test_frac, "algorithm": algorithm, "risk": risk.to_dict()},
            result=json_safe(result), data_source=", ".join(sorted({src for _, src in history.values()})),
        )
        db.add(row)
        db.flush()
        result["id"] = row.id
    return result
