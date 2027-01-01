"""Backtester tests: execution model, cost accounting, strategies, persistence and API."""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from app import database
from app.api import routes_backtest
from app.ai import features as feat
from app.models import AuditLog, BacktestRun
from app.symbols import SYMBOLS, commission_usd, position_pnl_usd, resolve_symbol, spread_cost_usd
from app.trading import backtest as bt
from app.trading.backtest import STRATEGIES, _simulate, backtest_symbol, run_backtest, run_backtest_sync
from app.trading.risk import RiskConfig, compute_lots, stop_levels

from conftest import make_trend_candles, register_user


def _bar(ts: int, o: float, h: float, l: float, c: float) -> dict:
    return {"ts": ts, "open": o, "high": h, "low": l, "close": c, "volume": 10.0}


def _flat_bars(n: int, price: float = 1.1000, start: int = 1798776000, step: int = 3600) -> list[dict]:
    return [_bar(start + i * step, price, price + 0.0005, price - 0.0005, price) for i in range(n)]


SPEC = SYMBOLS["EURUSD"]


# ---------------------------------------------------------------------------
# Intrabar execution model and costs
# ---------------------------------------------------------------------------

def test_simulate_take_profit_costs_and_equity_curve():
    risk = RiskConfig()
    ts = 1798776000
    candles = [
        _bar(ts, 1.1000, 1.1005, 1.0995, 1.1000),
        _bar(ts + 3600, 1.1000, 1.1010, 1.0995, 1.1005),   # entry bar (opens at 1.1000)
        _bar(ts + 7200, 1.1005, 1.1075, 1.1002, 1.1060),   # takes profit intrabar
        _bar(ts + 10800, 1.1060, 1.1065, 1.1050, 1.1055),
        _bar(ts + 14400, 1.1055, 1.1060, 1.1045, 1.1050),
    ]
    entries = {0: {"direction": "buy", "atr": 0.0020, "confidence": 0.80}}
    res = _simulate(candles, entries, SPEC, risk, 10_000.0, max_hold_bars=5, start_idx=0)

    entry = 1.1000
    sl, tp = stop_levels(SPEC, "buy", entry, 0.0020, risk)
    assert sl == pytest.approx(1.0970) and tp == pytest.approx(1.1060)
    lots, err = compute_lots(SPEC, 10_000.0, abs(entry - sl), risk)
    assert err is None and lots == 0.16  # $50 risk / (30 pips * $10) rounded down to the 0.01 step
    costs = spread_cost_usd(SPEC, lots, entry) + commission_usd(SPEC, lots)
    gross = position_pnl_usd(SPEC, "buy", lots, entry, tp)
    pnl = gross - costs

    assert res["trades"] == 1 and res["wins"] == 1 and res["losses"] == 0
    assert res["win_rate"] == 1.0
    assert res["net_pnl"] == pytest.approx(pnl, abs=0.01)
    assert res["final_equity"] == pytest.approx(10_000.0 + pnl, abs=0.01)
    assert res["total_costs"] == pytest.approx(costs, abs=0.01)
    assert res["profit_factor"] is None  # no losing trades
    assert res["max_drawdown_pct"] == 0.0
    assert res["expectancy"] == pytest.approx(pnl, abs=0.01)
    trade = res["trade_list"][0]
    assert trade["side"] == "buy" and trade["exit_reason"] == "take_profit"
    assert trade["entry_price"] == 1.1 and trade["exit_price"] == pytest.approx(tp, abs=1e-4)
    assert trade["lots"] == lots and trade["costs"] == pytest.approx(costs, abs=1e-3)
    assert trade["pnl"] == pytest.approx(pnl, abs=0.01)
    assert trade["bars_held"] == 2  # entry bar + exit bar
    assert trade["entry_time"].startswith("2027-01-01") or trade["entry_time"]
    assert res["equity_curve"] == [{"t": ts, "equity": 10_000.0}, {"t": ts + 7200, "equity": round(10_000.0 + pnl, 2)}]
    assert res["sharpe_per_trade"] is None  # single trade


def test_simulate_gap_stop_fills_at_open_and_stop_wins_when_both_touched():
    risk = RiskConfig()
    ts = 1798776000
    # bar 2 gaps down through the stop -> fill at the bar open, worse than the stop price
    candles = [
        _bar(ts, 1.1000, 1.1005, 1.0995, 1.1000),
        _bar(ts + 3600, 1.1000, 1.1010, 1.0995, 1.1005),
        _bar(ts + 7200, 1.0900, 1.0910, 1.0890, 1.0905),
        _bar(ts + 10800, 1.0905, 1.0910, 1.0895, 1.0900),
    ]
    res = _simulate(candles, {0: {"direction": "buy", "atr": 0.0020, "confidence": None}}, SPEC, risk, 10_000.0, 5, 0)
    sl, _tp = stop_levels(SPEC, "buy", 1.1000, 0.0020, risk)
    t = res["trade_list"][0]
    assert t["exit_reason"] == "stop_loss" and t["stop_loss"] == pytest.approx(sl, abs=1e-4)
    assert t["exit_price"] == 1.0900  # filled at the gapped open, not the stop level
    assert t["pnl"] < 0 and res["losses"] == 1 and res["avg_loss"] == pytest.approx(t["pnl"])
    assert res["max_drawdown_pct"] > 0 and res["profit_factor"] == 0.0  # losses only

    # both stop and target inside one bar -> the stop is assumed to trigger first
    both = [
        _bar(ts, 1.1000, 1.1005, 1.0995, 1.1000),
        _bar(ts + 3600, 1.1000, 1.1010, 1.0995, 1.1005),
        _bar(ts + 7200, 1.1005, 1.1100, 1.0900, 1.1000),
        _bar(ts + 10800, 1.1000, 1.1005, 1.0995, 1.1000),
    ]
    res2 = _simulate(both, {0: {"direction": "buy", "atr": 0.0020}}, SPEC, risk, 10_000.0, 5, 0)
    t2 = res2["trade_list"][0]
    assert t2["exit_reason"] == "stop_loss" and t2["exit_price"] == pytest.approx(sl, abs=1e-4)


def test_simulate_sell_time_exit_and_skip_on_invalid_size():
    risk = RiskConfig(risk_per_trade_pct=5.0, max_lots_per_trade=100.0, max_exposure_lots_per_currency=20.0)
    ts = 1798776000
    candles = [
        _bar(ts, 1.1000, 1.1005, 1.0995, 1.1000),
        _bar(ts + 3600, 1.1000, 1.1005, 1.0995, 1.1000),
        _bar(ts + 7200, 1.1000, 1.1005, 1.0995, 1.1001),
        _bar(ts + 10800, 1.1001, 1.1006, 1.0996, 1.1003),
        _bar(ts + 14400, 1.1003, 1.1008, 1.0998, 1.1004),
        _bar(ts + 18000, 1.1004, 1.1009, 1.0999, 1.1006),
    ]
    res = _simulate(candles, {0: {"direction": "sell", "atr": 0.01}}, SPEC, risk, 100_000.0, max_hold_bars=3, start_idx=0)
    t = res["trade_list"][0]
    entry, exitp = candles[1]["open"], candles[3]["close"]
    sl, tp = stop_levels(SPEC, "sell", entry, 0.01, risk)
    lots, err = compute_lots(SPEC, 100_000.0, abs(entry - sl), risk)
    assert err is None and lots > 0
    costs = spread_cost_usd(SPEC, lots, entry) + commission_usd(SPEC, lots)
    gross = position_pnl_usd(SPEC, "sell", lots, entry, exitp)
    assert t["side"] == "sell" and t["exit_reason"] == "time_exit" and t["bars_held"] == 3
    assert t["lots"] == lots and t["exit_price"] == exitp and t["entry_price"] == entry
    assert t["pnl"] == pytest.approx(gross - costs, abs=0.01)
    assert res["losses"] == 1 and res["wins"] == 0 and res["profit_factor"] == 0.0

    # signal at the second-to-last bar cannot be filled (no next bar) -> ignored
    short = _flat_bars(4)
    res_empty = _simulate(short, {2: {"direction": "buy", "atr": 0.0020}}, SPEC, risk, 10_000.0, 3, 0)
    assert res_empty["trades"] == 0 and res_empty["net_pnl"] == 0.0
    assert res_empty["equity_curve"] == [{"t": short[0]["ts"], "equity": 10_000.0}]

    # ATR <= 0 is skipped without side effects
    res_bad = _simulate(_flat_bars(5), {0: {"direction": "buy", "atr": 0.0}}, SPEC, risk, 10_000.0, 3, 0)
    assert res_bad["trades"] == 0


# ---------------------------------------------------------------------------
# Strategies
# ---------------------------------------------------------------------------

def test_buy_hold_benchmark_and_costs():
    candles = make_trend_candles(1200)
    risk = RiskConfig()
    res = backtest_symbol("EURUSD", "H1", candles, "buy_hold", risk, 10_000.0, "hist_gradient_boosting", test_frac=0.35, source="unit-test")
    assert "error" not in res
    assert res["strategy"] == "buy_hold" and res["data_source"] == "unit-test" and res["bars"] == 1200
    summary = res["summary"]
    assert summary["trades"] == 1 and len(summary["trade_list"]) == 1
    start_idx = max(int(1200 * 0.65), feat.WARMUP)
    entry, exitp = candles[start_idx]["open"], candles[-1]["close"]
    lots, err = compute_lots(SPEC, 10_000.0, max(abs(entry) * 0.05, SPEC.pip * 20), risk)
    lots = lots or SPEC.min_lots
    assert lots == SPEC.min_lots and err is not None
    costs = spread_cost_usd(SPEC, lots, entry) + commission_usd(SPEC, lots)
    pnl = position_pnl_usd(SPEC, "buy", lots, entry, exitp) - costs
    t = summary["trade_list"][0]
    assert t["entry_price"] == round(entry, SPEC.digits) and t["exit_price"] == round(exitp, SPEC.digits)
    assert t["exit_reason"] == "end_of_data" and t["bars_held"] == 1200 - 1 - start_idx
    assert summary["net_pnl"] == pytest.approx(pnl, abs=0.01)
    assert summary["final_equity"] == pytest.approx(10_000.0 + pnl, abs=0.01)
    assert summary["total_costs"] == pytest.approx(costs, abs=0.01)
    assert res["benchmark"]["buy_hold_return_pct"] == pytest.approx((exitp - entry) / entry * 100.0, abs=0.01)
    assert res["cost_model"] == f"spread {SPEC.spread_pips} pips + ${SPEC.commission_per_lot}/lot commission per round trip"


def test_not_enough_bars_returns_error_not_exception():
    res = backtest_symbol("EURUSD", "H1", make_trend_candles(100), "ma_rsi", RiskConfig(), 10_000.0, "hist_gradient_boosting")
    assert "error" in res and "Not enough historical bars" in res["error"] and "summary" not in res


def test_ma_rsi_backtest_structure_costs_and_determinism():
    candles = make_trend_candles(1500)
    risk = RiskConfig()
    res = backtest_symbol("EURUSD", "H1", candles, "ma_rsi", risk, 10_000.0, "hist_gradient_boosting", test_frac=0.35, n_blocks=3, source="unit-test")
    assert "error" not in res
    summary = res["summary"]
    assert summary["trades"] >= 1, "trending/choppy cycle should trigger EMA+RSI entries"
    assert summary["wins"] + summary["losses"] <= summary["trades"]  # breakeven trades possible
    assert summary["win_rate"] == pytest.approx(summary["wins"] / summary["trades"], abs=1e-4)
    assert summary["net_pnl"] == pytest.approx(summary["final_equity"] - 10_000.0, abs=0.01)
    listed = summary["trade_list"]
    assert len(listed) == min(200, summary["trades"])
    start_idx = max(int(1500 * 0.65), feat.WARMUP)
    first_ts = candles[start_idx]["ts"]
    reasons = set()
    open_ts = {c["ts"] for c in candles}
    for t in listed:
        reasons.add(t["exit_reason"])
        assert t["exit_reason"] in ("stop_loss", "take_profit", "time_exit")
        assert t["stop_loss"] is not None and t["take_profit"] is not None
        assert t["lots"] >= SPEC.min_lots and t["lots"] <= risk.max_lots_per_trade
        assert t["pnl"] == pytest.approx(
            position_pnl_usd(SPEC, t["side"], t["lots"], t["entry_price"], t["exit_price"]) - t["costs"], abs=0.5
        )
        assert t["costs"] > 0
        assert t["bars_held"] >= 1
        # entries happen on real bar timestamps at/after the test-window start
        from datetime import datetime
        et = int(datetime.fromisoformat(t["entry_time"].replace("Z", "+00:00")).timestamp())
        assert et in open_ts and et >= first_ts
    if summary["trades"] <= 200:
        assert summary["total_costs"] == pytest.approx(sum(c["costs"] for c in listed), abs=0.5)
    assert reasons  # every listed trade has a recognised exit reason
    assert res["benchmark"]["signals_generated"] >= summary["trades"]
    assert res["cost_model"] == f"spread {SPEC.spread_pips} pips + ${SPEC.commission_per_lot}/lot commission per round trip"

    # deterministic: same input -> identical result
    again = backtest_symbol("EURUSD", "H1", candles, "ma_rsi", risk, 10_000.0, "hist_gradient_boosting", test_frac=0.35, n_blocks=3, source="unit-test")
    assert again == res


def test_ai_backtest_walk_forward_with_fast_model(fast_ai):
    candles = make_trend_candles(1300)
    risk = RiskConfig(min_confidence=0.45)
    res = backtest_symbol("EURUSD", "H1", candles, "ai", risk, 10_000.0, "hist_gradient_boosting", test_frac=0.35, n_blocks=3, source="unit-test")
    assert "error" not in res, res.get("error")
    assert res["strategy"] == "ai" and res["timeframe"] == "H1"
    summary = res["summary"]
    assert summary["trades"] >= 0
    assert summary["net_pnl"] == pytest.approx(summary["final_equity"] - 10_000.0, abs=0.01)
    start_idx = max(int(1300 * 0.65), feat.WARMUP)
    first_ts = candles[start_idx]["ts"]
    from datetime import datetime
    for t in summary["trade_list"]:
        et = int(datetime.fromisoformat(t["entry_time"].replace("Z", "+00:00")).timestamp())
        assert et >= first_ts, "walk-forward trades must stay inside the out-of-sample window"
        assert 0.45 <= (t["confidence"] or 0) <= 1.0
        assert t["pnl"] == pytest.approx(
            position_pnl_usd(SPEC, t["side"], t["lots"], t["entry_price"], t["exit_price"]) - t["costs"], abs=0.5
        )
    # filtered variants run and never exceed the unfiltered signal count
    trend = backtest_symbol("EURUSD", "H1", candles, "ai_trend", risk, 10_000.0, "hist_gradient_boosting", test_frac=0.35, source="unit-test")
    strict = backtest_symbol("EURUSD", "H1", candles, "ai_strict", risk, 10_000.0, "hist_gradient_boosting", test_frac=0.35, source="unit-test")
    assert "error" not in trend and "error" not in strict
    assert trend["benchmark"]["signals_generated"] <= res["benchmark"]["signals_generated"]
    assert strict["benchmark"]["signals_generated"] <= trend["benchmark"]["signals_generated"]


def test_ai_backtest_logistic_algorithm(fast_ai):
    res = backtest_symbol("EURUSD", "H1", make_trend_candles(1000), "ai", RiskConfig(), 10_000.0, "logistic", test_frac=0.3, n_blocks=2, source="unit-test")
    assert "error" not in res, res.get("error")
    assert res["summary"]["final_equity"] > 0


# ---------------------------------------------------------------------------
# Portfolio aggregation and async persistence
# ---------------------------------------------------------------------------

def test_run_backtest_sync_aggregates_portfolio():
    candles_a = make_trend_candles(1300, seed=7)
    candles_b = make_trend_candles(1300, start_price=1.2500, seed=11)
    risk = RiskConfig()
    res = run_backtest_sync({"EURUSD": (candles_a, "src_a"), "GBPUSD": (candles_b, "src_b")}, "ma_rsi", "H1", risk, 10_000.0, "hist_gradient_boosting")
    assert res["strategy"] == "ma_rsi" and res["algorithm"] is None and res["timeframe"] == "H1"
    assert set(res["symbols"]) == {"EURUSD", "GBPUSD"}
    a, b = res["symbols"]["EURUSD"]["summary"], res["symbols"]["GBPUSD"]["summary"]
    assert a["trades"] >= 1 and b["trades"] >= 1
    pf = res["portfolio"]
    total_pnl = a["net_pnl"] + b["net_pnl"]
    assert pf["net_pnl"] == pytest.approx(total_pnl, abs=0.02)
    assert pf["final_equity"] == pytest.approx(10_000.0 + total_pnl, abs=0.02)
    assert pf["trades"] == a["trades"] + b["trades"]
    assert pf["win_rate"] == pytest.approx((a["wins"] + b["wins"]) / pf["trades"], abs=1e-4)
    assert pf["return_pct"] == pytest.approx(total_pnl / 100.0, abs=0.01)
    assert len(res["notes"]) == 4 and any("look-ahead" in n or "next bar" in n for n in res["notes"])
    assert res["risk"]["risk_per_trade_pct"] == 0.5
    assert res["algorithm"] is None  # only ML strategies report an algorithm


def test_run_backtest_async_persists_and_reports_symbol_errors(app, client, fast_ai):
    a = register_user(client, "bt@example.com")
    uid = a["user"]["id"]

    class FakeMarket:
        async def get_history(self, symbol, tf, min_bars):
            if symbol == "XAUUSD":
                raise RuntimeError("no gold data")
            return make_trend_candles(1000), f"fake_source_{symbol}"

    res = asyncio.run(run_backtest(FakeMarket(), uid, ["EURUSD", "XAUUSD"], "H1", "ma_rsi", RiskConfig(), 10_000.0))
    assert res["id"] and isinstance(res["id"], int)
    assert res["requested_symbols"] == ["EURUSD", "XAUUSD"]
    assert "EURUSD" in res["symbols"] and "XAUUSD" not in res["symbols"]
    assert "no gold data" in res["errors"]["XAUUSD"]
    assert res["created_at"]
    with database.session_scope() as db:
        row = db.get(BacktestRun, res["id"])
        assert row is not None and row.user_id == uid and row.strategy == "ma_rsi"
        assert row.data_source == "fake_source_EURUSD" and row.symbols == ["EURUSD", "XAUUSD"]
        assert row.params["initial_balance"] == 10_000.0 and row.params["test_frac"] == pytest.approx(0.35)
        assert row.result["portfolio"]["trades"] == res["portfolio"]["trades"]

    # unknown strategy and all-symbols failure raise ValueError (translated to HTTP 400 by the route)
    with pytest.raises(ValueError):
        asyncio.run(run_backtest(FakeMarket(), uid, ["EURUSD"], "H1", "nope", RiskConfig(), 10_000.0))

    class DeadMarket:
        async def get_history(self, symbol, tf, min_bars):
            raise RuntimeError("feed down")

    with pytest.raises(ValueError) as exc:
        asyncio.run(run_backtest(DeadMarket(), uid, ["EURUSD"], "H1", "ma_rsi", RiskConfig(), 10_000.0))
    assert "No market data available" in str(exc.value) and "feed down" in str(exc.value)


# ---------------------------------------------------------------------------
# API routes
# ---------------------------------------------------------------------------

def test_backtest_api_run_history_detail_and_validation(app, client):
    a = register_user(client, "btapi@example.com")
    h = a["headers"]

    r = client.post("/api/backtest/run", headers=h, json={"symbols": ["EURUSD"], "timeframe": "H1", "strategy": "buy_hold"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    res = body["result"]
    run_id = res["id"]
    assert res["strategy"] == "buy_hold" and res["timeframe"] == "H1"
    assert res["symbols"]["EURUSD"]["summary"]["trades"] == 1
    assert res["portfolio"]["trades"] == 1
    src = res["symbols"]["EURUSD"]["data_source"]
    assert "synthetic" in src or "sample" in src or "yahoo" in src
    assert res["errors"] == {} and res["requested_symbols"] == ["EURUSD"]
    assert any("look-ahead" in n for n in res["notes"])

    logs = client.get("/api/account/audit", headers=h).json()["logs"]
    entry = next(x for x in logs if x["action"] == "backtest_run")
    assert "buy_hold on EURUSD H1" in entry["detail"] and "1 trades" in entry["detail"]

    hist = client.get("/api/backtest/history", headers=h).json()["runs"]
    assert hist and hist[0]["id"] == run_id and hist[0]["strategy"] == "buy_hold"
    assert hist[0]["portfolio"]["trades"] == 1 and hist[0]["symbols"] == ["EURUSD"]
    assert hist[0]["data_source"] and hist[0]["created_at"]

    detail = client.get(f"/api/backtest/{run_id}", headers=h)
    assert detail.status_code == 200
    d = detail.json()
    assert d["id"] == run_id and d["params"]["initial_balance"] == 10_000.0
    assert d["params"]["algorithm"] and d["result"]["portfolio"]["trades"] == 1
    assert d["symbols"] == ["EURUSD"]

    assert client.get("/api/backtest/999999", headers=h).status_code == 404
    other = register_user(client, "otherbt@example.com")
    assert client.get(f"/api/backtest/{run_id}", headers=other["headers"]).status_code == 404
    assert client.get("/api/backtest/history", headers=other["headers"]).json()["runs"] == []

    # input validation never 500s
    cases = [
        ({"strategy": "nope"}, "Unknown strategy"),
        ({"strategy": "buy_hold", "symbols": ["ZZZ"]}, "Unknown symbol"),
        ({"strategy": "buy_hold", "timeframe": "XYZ"}, "Unknown timeframe"),
        ({"strategy": "ma_rsi", "algorithm": "nope"}, "Unknown model algorithm"),
    ]
    for extra, expected in cases:
        payload = {"symbols": ["EURUSD"], "timeframe": "H1", "strategy": "buy_hold"}
        payload.update(extra)
        rr = client.post("/api/backtest/run", headers=h, json=payload)
        assert rr.status_code == 400, (extra, rr.status_code, rr.text)
        assert expected in rr.json()["detail"], (extra, rr.json())
    assert client.post("/api/backtest/run", headers=h, json={"symbols": ["EURUSD"], "strategy": "buy_hold", "test_frac": 0.95}).status_code == 422
    assert client.post("/api/backtest/run", headers=h, json={"symbols": ["EURUSD"], "strategy": "buy_hold", "initial_balance": 10}).status_code == 422

    # related read endpoints reject bad filters with 400 instead of crashing
    assert client.get("/api/market/quote", headers=h, params={"symbol": "EURUSD", "timeframe": "XYZ"}).status_code == 400
    assert client.get("/api/market/analysis", headers=h, params={"symbol": "EURUSD", "timeframe": "XYZ"}).status_code == 400
    assert client.get("/api/ai/models", headers=h, params={"timeframe": "XYZ"}).status_code == 400
    assert client.get("/api/ai/models", headers=h, params={"symbol": "ZZZ"}).status_code == 400
    assert client.get("/api/ai/predictions", headers=h, params={"timeframe": "XYZ"}).status_code == 400
    assert client.get("/api/ai/predictions", headers=h, params={"symbol": "ZZZ"}).status_code == 400


def test_backtest_api_lock_multi_symbol_ma_rsi_and_ai(app, client, fast_ai):
    a = register_user(client, "btml@example.com")
    h = a["headers"]

    # concurrent run -> 409 while the lock is held
    assert routes_backtest._lock.acquire(blocking=False)
    try:
        r = client.post("/api/backtest/run", headers=h, json={"strategy": "buy_hold", "symbols": ["EURUSD"]})
        assert r.status_code == 409 and "already running" in r.json()["detail"]
    finally:
        routes_backtest._lock.release()

    r = client.post("/api/backtest/run", headers=h, json={"strategy": "ma_rsi", "symbols": ["EURUSD", "GBPUSD"], "timeframe": "H1"})
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    assert res["algorithm"] is None and res["portfolio"]["trades"] >= 2
    assert set(res["symbols"]) == {"EURUSD", "GBPUSD"}
    assert all("error" not in v for v in res["symbols"].values())
    assert res["risk"]["risk_per_trade_pct"] == 0.5
    ma_id = res["id"]

    r = client.post("/api/backtest/run", headers=h, json={"strategy": "ai", "symbols": ["EURUSD"], "timeframe": "H1", "initial_balance": 5000.0})
    assert r.status_code == 200, r.text
    ai_res = r.json()["result"]
    assert ai_res["algorithm"] == "hist_gradient_boosting" and ai_res["initial_balance"] == 5000.0
    assert "summary" in ai_res["symbols"]["EURUSD"]
    ai_id = ai_res["id"]
    assert ai_id != ma_id

    hist = client.get("/api/backtest/history", headers=h, params={"limit": 10}).json()["runs"]
    assert [x["id"] for x in hist[:2]] == [ai_id, ma_id]
    detail = client.get(f"/api/backtest/{ai_id}", headers=h).json()
    assert detail["params"]["algorithm"] == "hist_gradient_boosting" and detail["params"]["initial_balance"] == 5000.0
    assert routes_backtest._lock.acquire(blocking=False)  # released even after errors above
    routes_backtest._lock.release()
