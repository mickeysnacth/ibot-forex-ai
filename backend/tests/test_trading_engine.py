"""Trading engine tests: simulated trades, auto entries, SL/TP exits, halts, adaptive learning."""
from __future__ import annotations

import time

import pytest
from sqlalchemy import select

from app import database
from app.ai import engine as ai_engine
from app.models import AdaptiveState, AuditLog, LearningRecord, ModelVersion, Prediction, Signal, Trade
from app.services.hub import Hub
from app.trading import engine as trading_engine_mod
from app.trading.engine import TradingEngine

from conftest import register_user


def _fake_model(monkeypatch, app, direction_box, confidence_box, symbol="EURUSD", timeframe="H1"):
    info = {
        "model_id": 4242, "version": 1, "algorithm": "fixture", "symbol": symbol, "timeframe": timeframe,
        "horizon": 4, "n_features": 38, "feature_names": [], "trained_at": None, "metrics": {},
    }

    def fake_load(db, sym, tf):
        return dict(info) if (sym == symbol and tf == timeframe) else None

    def fake_predict(model_info, candles):
        if model_info.get("model_id") != 4242:
            return None
        d = direction_box["direction"]
        conf = confidence_box["confidence"]
        probs = {"sell": 0.05, "neutral": 0.05, "buy": 0.05}
        probs[d] = conf
        rest = (1.0 - conf) / 2.0
        for k in probs:
            if k != d:
                probs[k] = round(rest, 4)
        return {
            "direction": d, "confidence": conf, "probs": probs,
            "model_version_id": 4242, "model_version": 1, "algorithm": "fixture", "horizon": 4,
            "features": [0.0] * 38,
        }

    monkeypatch.setattr(ai_engine, "load_active_model", fake_load)
    monkeypatch.setattr(ai_engine, "predict_from_candles", fake_predict)
    monkeypatch.setattr(trading_engine_mod, "predict_from_candles", fake_predict)


def _setup(client, pairs=("EURUSD",), strategy="ai", risk=None, email="auto@example.com"):
    auth = register_user(client, email=email)
    h = auth["headers"]
    payload = {"pairs": list(pairs), "timeframe": "H1", "strategy": strategy}
    if risk:
        payload["risk"] = risk
    r = client.put("/api/settings", headers=h, json=payload)
    assert r.status_code == 200, r.text
    for sym in pairs:
        assert client.get("/api/market/candles", headers=h, params={"symbol": sym, "timeframe": "H1"}).status_code == 200
    uid = auth["user"]["id"]
    return auth, h, uid


def _last_close(client, h, symbol="EURUSD"):
    candles = client.get("/api/market/candles", headers=h, params={"symbol": symbol, "timeframe": "H1", "limit": 20}).json()["candles"]
    return candles[-1]["c"]


def _put_quote(app, symbol, mid, ts=None):
    spec_pip = 0.0001 if symbol != "XAUUSD" else 0.1
    half = spec_pip * 0.5
    app.state.ctx.market.put_quote({
        "symbol": symbol, "bid": round(mid - half, 5), "ask": round(mid + half, 5), "mid": mid,
        "ts": int(ts or time.time()), "source": "synthetic_simulated", "delayed": True, "modeled_spread": True,
    })


def test_tick_auto_entry_and_stop_loss_flow(app, client, monkeypatch):
    direction = {"direction": "buy"}
    confidence = {"confidence": 0.90}
    _fake_model(monkeypatch, app, direction, confidence)
    auth, h, uid = _setup(client, risk={"min_confidence": 0.55, "risk_per_trade_pct": 0.5})

    r = client.post("/api/trading/auto/start", headers=h)
    assert r.status_code == 200 and r.json()["auto_status"] == "running"

    eng = app.state.ctx.engine
    entry_close = _last_close(client, h)
    eng.tick()

    trades = client.get("/api/trading/trades", headers=h, params={"status": "open"}).json()["trades"]
    assert len(trades) == 1, f"expected one auto trade, signals: {client.get('/api/trading/signals', headers=h).json()}"
    t = trades[0]
    assert t["opened_by"] == "auto" and t["gateway"] == "simulated" and t["side"] == "buy"
    assert t["entry_price"] == pytest.approx(entry_close, abs=1e-5)
    assert t["stop_loss"] < t["entry_price"] < t["take_profit"]
    assert t["ai_direction"] == "buy" and t["ai_confidence"] == 0.9
    assert t["model_version_id"] == 4242
    assert t["lots"] > 0 and t["lots"] <= 0.5
    assert t["data_source"] == "synthetic_simulated"
    # risk per trade: (entry - stop) * lots * contract + commission ≈ 0.5% of 10k (lot-step rounding)
    risk_usd = (t["entry_price"] - t["stop_loss"]) * t["lots"] * 100_000 + 7.0 * t["lots"]
    assert 30.0 <= risk_usd <= 55.0
    # signal + prediction recorded for transparency
    sig = client.get("/api/trading/signals", headers=h).json()["signals"]
    assert sig and sig[0]["status"] == "executed" and sig[0]["direction"] == "buy" and sig[0]["trade_id"] == t["id"]
    preds = client.get("/api/ai/predictions", headers=h).json()["predictions"]
    assert preds and preds[0]["direction"] == "buy" and preds[0]["confidence"] == 0.9

    # a second tick on the same bar must not duplicate the entry
    eng.tick()
    assert len(client.get("/api/trading/trades", headers=h, params={"status": "open"}).json()["trades"]) == 1

    # crash through the stop loss: gap fill at the quoted mid (worse than the stop)
    crash_mid = round(t["stop_loss"] - 0.0010, 5)
    _put_quote(app, "EURUSD", crash_mid)
    eng.tick()
    closed = [x for x in client.get("/api/trading/trades", headers=h).json()["trades"] if x["id"] == t["id"]][0]
    assert closed["status"] == "closed" and closed["exit_reason"] == "stop_loss"
    assert closed["exit_price"] == pytest.approx(crash_mid, abs=1e-5)
    assert closed["pnl"] < 0 and closed["gross_pnl"] < 0
    assert closed["prediction_correct"] is False
    assert closed["exit_time"] is not None
    # account reflects the realised loss (no other trades were opened on the crash bar)
    snap = client.get("/api/account", headers=h).json()
    assert snap["balance"] == pytest.approx(10000.0 + closed["pnl"], abs=0.01)
    assert snap["equity"] == pytest.approx(snap["balance"], abs=0.01)
    # learning record + adaptive counter
    learn = client.get("/api/ai/learning", headers=h).json()
    assert learn["summary"]["records"] == 1 and learn["summary"]["scored_predictions"] == 1
    assert learn["summary"]["correct_predictions"] == 0 and learn["summary"]["direction_accuracy"] == 0.0
    assert learn["recent"][0]["outcome"] == "loss" and learn["recent"][0]["actual_direction"] == "sell"
    with database.session_scope() as db:
        st = db.execute(select(AdaptiveState).where(AdaptiveState.symbol == "EURUSD", AdaptiveState.timeframe == "H1")).scalar_one()
        assert st.completed_trades == 1
        rec = db.execute(select(LearningRecord)).scalar_one()
        assert rec.trade_id == t["id"] and rec.model_version_id == 4242 and rec.predicted_direction == "buy"
        assert rec.confidence == 0.9 and rec.actual_direction == "sell"
        assert len(db.execute(select(Trade)).scalars().all()) == 1


def test_tick_take_profit_marks_prediction_correct(app, client, monkeypatch):
    direction = {"direction": "sell"}
    confidence = {"confidence": 0.88}
    _fake_model(monkeypatch, app, direction, confidence)
    auth, h, uid = _setup(client, risk={"min_confidence": 0.55}, email="tp@example.com")
    eng = app.state.ctx.engine
    assert client.post("/api/trading/auto/start", headers=h).status_code == 200
    eng.tick()
    trades = client.get("/api/trading/trades", headers=h, params={"status": "open"}).json()["trades"]
    assert len(trades) == 1 and trades[0]["side"] == "sell"
    t = trades[0]
    assert t["take_profit"] < t["entry_price"] < t["stop_loss"]
    # price rallies to the take profit: TP fills exactly at the target
    _put_quote(app, "EURUSD", round(t["take_profit"] - 0.0005, 5))
    eng.tick()
    closed = [x for x in client.get("/api/trading/trades", headers=h).json()["trades"] if x["id"] == t["id"]][0]
    assert closed["status"] == "closed" and closed["exit_reason"] == "take_profit"
    assert closed["exit_price"] == pytest.approx(t["take_profit"], abs=1e-5)
    assert closed["pnl"] > 0 and closed["prediction_correct"] is True
    learn = client.get("/api/ai/learning", headers=h).json()
    assert learn["summary"]["wins"] == 1 and learn["summary"]["direction_accuracy"] == 1.0
    # after the winning close on the same bar, no duplicate entry is opened
    assert client.get("/api/trading/trades", headers=h, params={"status": "open"}).json()["trades"] == []


def test_filters_skip_low_confidence_and_trend_mismatch(app, client, monkeypatch):
    direction = {"direction": "buy"}
    confidence = {"confidence": 0.50}  # below min_confidence 0.58 and below actionable threshold
    _fake_model(monkeypatch, app, direction, confidence)
    auth, h, uid = _setup(client, strategy="ai", risk={"min_confidence": 0.58}, email="skip@example.com")
    eng = app.state.ctx.engine
    assert client.post("/api/trading/auto/start", headers=h).status_code == 200
    eng.tick()
    assert client.get("/api/trading/trades", headers=h).json()["trades"] == []
    sig = client.get("/api/trading/signals", headers=h).json()["signals"]
    assert sig and sig[0]["status"] == "skipped"
    assert "confidence" in sig[0]["reason"].lower() or "below" in sig[0]["reason"].lower()
    # high confidence but neutral is never traded
    confidence["confidence"] = 0.95
    direction["direction"] = "neutral"
    with database.session_scope() as db:
        db.query(Prediction).delete()
    eng._processed_bars.clear()
    eng.tick()
    assert client.get("/api/trading/trades", headers=h).json()["trades"] == []


def test_no_model_means_no_trades_and_clear_signal(client):
    auth, h, uid = _setup(client, email="nomodel@example.com")
    eng = client.app.state.ctx.engine
    assert client.post("/api/trading/auto/start", headers=h).status_code == 200
    eng.tick()
    assert client.get("/api/trading/trades", headers=h).json()["trades"] == []
    sig = client.get("/api/trading/signals", headers=h).json()["signals"]
    assert sig and sig[0]["status"] == "skipped" and "no active ai model" in sig[0]["reason"].lower()


def test_consecutive_loss_cooldown_pauses_auto(app, client, monkeypatch):
    direction = {"direction": "buy"}
    confidence = {"confidence": 0.90}
    _fake_model(monkeypatch, app, direction, confidence)
    auth, h, uid = _setup(client, risk={"min_confidence": 0.55, "max_consecutive_losses": 1, "cooldown_minutes": 30}, email="cooldown@example.com")
    eng = app.state.ctx.engine
    assert client.post("/api/trading/auto/start", headers=h).status_code == 200
    eng.tick()
    t = client.get("/api/trading/trades", headers=h, params={"status": "open"}).json()["trades"][0]
    _put_quote(app, "EURUSD", round(t["stop_loss"] - 0.0010, 5))
    eng.tick()
    snap = client.get("/api/account", headers=h).json()
    assert snap["auto_status"] == "paused"
    assert snap["halt"]["type"] == "consecutive_losses" and snap["halt"]["until"] is not None
    # paused engine does not open new positions even though a signal exists
    with database.session_scope() as db:
        db.query(Prediction).delete()
    eng._processed_bars.clear()
    eng.tick()
    assert client.get("/api/trading/trades", headers=h, params={"status": "open"}).json()["trades"] == []


def test_daily_loss_limit_halts_and_blocks_manual_trades(app, client, monkeypatch):
    direction = {"direction": "buy"}
    confidence = {"confidence": 0.90}
    _fake_model(monkeypatch, app, direction, confidence)
    auth, h, uid = _setup(client, risk={"min_confidence": 0.55, "risk_per_trade_pct": 0.5, "max_daily_loss_pct": 0.5, "max_consecutive_losses": 5}, email="daily@example.com")
    eng = app.state.ctx.engine
    assert client.post("/api/trading/auto/start", headers=h).status_code == 200
    eng.tick()
    t = client.get("/api/trading/trades", headers=h, params={"status": "open"}).json()["trades"][0]
    _put_quote(app, "EURUSD", round(t["stop_loss"] - 0.0010, 5))
    eng.tick()
    snap = client.get("/api/account", headers=h).json()
    assert snap["auto_status"] == "paused"
    assert snap["halt"]["type"] == "daily_loss_limit" and snap["halt"]["until"] is not None
    assert snap["daily_pnl_pct"] <= -0.5
    # manual trades are blocked while the daily loss budget is exhausted
    r = client.post("/api/trading/trades", headers=h, json={"symbol": "EURUSD", "side": "buy", "lots": 0.05})
    assert r.status_code == 400 and "daily loss" in r.json()["detail"].lower()
    # starting auto acknowledges the halt by resetting the daily reference to current equity
    r = client.post("/api/trading/auto/start", headers=h)
    assert r.status_code == 200 and r.json()["auto_status"] == "running"
    snap2 = client.get("/api/account", headers=h).json()
    assert snap2["halt"] is None and snap2["daily_pnl_pct"] == pytest.approx(0.0, abs=1e-9)


def test_drawdown_limit_requires_acknowledgement(app, client):
    auth, h, uid = _setup(client, risk={"max_drawdown_pct": 1.0, "max_daily_loss_pct": 20.0}, email="dd@example.com")
    eng = app.state.ctx.engine
    # risk monitoring (drawdown halts) runs while auto trading is active or paused
    assert client.post("/api/trading/auto/start", headers=h).status_code == 200
    eng.tick()  # establishes the quote refresh timestamp so the injected crash quote is not overwritten
    mid = _last_close(client, h)
    # oversized manual position with a far stop, then a large adverse move
    r = client.post("/api/trading/trades", headers=h, json={
        "symbol": "EURUSD", "side": "buy", "lots": 0.50, "stop_loss": round(mid - 0.0500, 5), "take_profit": round(mid + 0.0500, 5),
    })
    assert r.status_code == 200, r.text
    t = r.json()["trade"]
    _put_quote(app, "EURUSD", round(mid - 0.0100, 5))  # -100 pips on 0.5 lots = -500 USD = -5%
    eng.tick()
    with database.session_scope() as db:
        row = db.get(Trade, t["id"])
        assert row is not None and row.status == "open"  # far stop not hit
    snap = client.get("/api/account", headers=h).json()
    assert snap["drawdown_pct"] >= 1.0
    assert snap["halt"]["type"] == "drawdown_limit" and snap["halt"]["until"] is None
    assert snap["auto_status"] == "paused"
    # manual entries are blocked while the drawdown halt is active
    blocked = client.post("/api/trading/trades", headers=h, json={"symbol": "EURUSD", "side": "buy", "lots": 0.01})
    assert blocked.status_code == 400 and "drawdown" in blocked.json()["detail"].lower()
    # closing the position and acknowledging by starting auto resets the high-water mark
    assert client.post("/api/trading/close-all", headers=h).status_code == 200
    r = client.post("/api/trading/auto/start", headers=h)
    assert r.status_code == 200 and r.json()["auto_status"] == "running"
    snap2 = client.get("/api/account", headers=h).json()
    assert snap2["halt"] is None and snap2["drawdown_pct"] == pytest.approx(0.0, abs=1e-6)
    # ... and manual trading works again within the limits
    ok = client.post("/api/trading/trades", headers=h, json={"symbol": "EURUSD", "side": "buy", "lots": 0.01})
    assert ok.status_code == 200, ok.text


def test_engine_start_stop_is_idempotent_and_threaded(app, client):
    ctx = app.state.ctx
    # fresh engine instance so the shared app engine is not left running
    eng = TradingEngine(ctx.market, ctx.brokers, Hub())
    assert eng._thread is None
    eng.start_background()
    assert eng._thread is not None and eng._thread.is_alive()
    first = eng._thread
    eng.start_background()
    assert eng._thread is first  # no duplicate threads
    eng.stop_background()
    assert not eng._thread.is_alive()
    # stopping twice is safe
    eng.stop_background()


def test_hub_register_publish_unregister():
    hub = Hub()
    assert hub.client_count == 0
    q = hub.register("ws-sentinel")
    assert hub.client_count == 1
    # without a bound loop publish is a no-op instead of crashing
    hub.publish("price", {"symbol": "EURUSD"})
    assert q.empty()
    hub.unregister("ws-sentinel")
    assert hub.client_count == 0
