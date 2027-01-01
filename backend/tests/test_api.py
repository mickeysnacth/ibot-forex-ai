"""End-to-end API tests through the FastAPI TestClient (offline: synthetic market data)."""
from __future__ import annotations

import asyncio
import time

import pytest
from sqlalchemy import select

from app import database
from app.models import AuditLog, ModelVersion, Signal, Trade, TrainingRun, User
from app.services.security import create_access_token

from conftest import make_trend_candles, register_user

PW = "Str0ngPass!2026"


def _make_user(client, email="trader@example.com"):
    return register_user(client, email=email)


# --------------------------------------------------------------------------- health & auth
def test_health_and_disclosures(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok" and body["version"] == "1.0.0"
    assert "engine_running" in body
    r = client.get("/api/disclosures")
    assert r.status_code == 200
    text = " ".join(r.json()["disclosures"]).lower()
    assert "delayed" in text and "financial advice" in text and "synthetic" in text
    # root is JSON notice when the frontend has not been built
    root = client.get("/")
    assert root.status_code == 200
    if root.headers["content-type"].startswith("text/html"):
        assert "<div id=\"root\">" in root.text
    else:
        assert root.json()["service"] == "iBOT FOREX AI" and root.json()["api_docs"] == "/api/docs"


def test_register_login_me_flow(client):
    r = client.post("/api/auth/register", json={"email": "Test@Example.com", "password": PW})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["token_type"] == "bearer" and data["access_token"]
    assert data["user"]["email"] == "test@example.com"
    assert data["settings"]["pairs"] and data["settings"]["timeframe"] == "H1"
    assert "password" not in str(data).lower()
    # duplicate
    assert client.post("/api/auth/register", json={"email": "test@example.com", "password": PW}).status_code == 409
    # bad email / weak password
    assert client.post("/api/auth/register", json={"email": "not-an-email", "password": PW}).status_code == 400
    weak = client.post("/api/auth/register", json={"email": "x@example.com", "password": "weak"})
    assert weak.status_code == 422 or weak.status_code == 400
    # login failures
    assert client.post("/api/auth/login", json={"email": "test@example.com", "password": "WrongPass1"}).status_code == 401
    assert client.post("/api/auth/login", json={"email": "nobody@example.com", "password": PW}).status_code == 401
    # login success
    ok = client.post("/api/auth/login", json={"email": "test@example.com", "password": PW})
    assert ok.status_code == 200
    token = ok.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    me = client.get("/api/auth/me", headers=headers)
    assert me.status_code == 200 and me.json()["user"]["email"] == "test@example.com"
    # token required / invalid rejected
    assert client.get("/api/auth/me").status_code == 401
    assert client.get("/api/auth/me", headers={"Authorization": "Bearer garbage"}).status_code == 401
    # logout is audited and revokes the token server-side
    logs = client.get("/api/account/audit", headers=headers).json()["logs"]
    actions = {l["action"] for l in logs}
    assert "register" in actions and "login" in actions
    assert client.post("/api/auth/logout", headers=headers).status_code == 200
    assert client.get("/api/auth/me", headers=headers).status_code == 401
    assert client.get("/api/account", headers=headers).status_code == 401
    # a fresh login still works after logout
    again = client.post("/api/auth/login", json={"email": "test@example.com", "password": PW})
    assert again.status_code == 200
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {again.json()['access_token']}"}).status_code == 200
    with database.session_scope() as db:
        assert len(db.execute(select(AuditLog).where(AuditLog.action == "login_failed")).scalars().all()) >= 2


# --------------------------------------------------------------------------- settings
def test_settings_validation_and_updates(client):
    auth = _make_user(client)
    h = auth["headers"]
    r = client.get("/api/settings", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert len(body["options"]["symbols"]) == 8 and len(body["options"]["timeframes"]) == 5
    assert {s["code"] for s in body["options"]["strategies"]} == {"ai", "ai_trend", "ai_strict"}
    assert {a["code"] for a in body["options"]["algorithms"]} == {"hist_gradient_boosting", "logistic"}
    assert "risk_limits" in body and "risk_defaults" in body
    # invalid values are rejected, not silently stored
    assert client.put("/api/settings", headers=h, json={"pairs": ["DOGEUSD"]}).status_code == 400
    assert client.put("/api/settings", headers=h, json={"pairs": []}).status_code == 400
    assert client.put("/api/settings", headers=h, json={"timeframe": "M1"}).status_code == 400
    assert client.put("/api/settings", headers=h, json={"strategy": "yolo"}).status_code == 400
    assert client.put("/api/settings", headers=h, json={"model_algorithm": "transformer"}).status_code == 400
    assert client.put("/api/settings", headers=h, json={"gateway": "binance"}).status_code == 400
    bad_risk = client.put("/api/settings", headers=h, json={"risk": {"risk_per_trade_pct": 99, "max_open_positions": 0}})
    assert bad_risk.status_code == 400 and "risk_per_trade_pct" in bad_risk.text
    # valid update (aliases + duplicates are normalised)
    r = client.put("/api/settings", headers=h, json={
        "pairs": ["eurusd", "GOLD", "EURUSD"], "timeframe": "4h", "strategy": "ai_strict", "model_algorithm": "logistic",
        "symbol_prefix": "m", "symbol_suffix": ".raw", "risk": {"risk_per_trade_pct": 0.25, "max_open_positions": 2, "min_confidence": 0.6},
        "notifications": {"trade_open": False, "bogus_key": True},
    })
    assert r.status_code == 200, r.text
    s = r.json()["settings"]
    assert s["pairs"] == ["EURUSD", "XAUUSD"]
    assert s["timeframe"] == "H4" and s["strategy"] == "ai_strict" and s["model_algorithm"] == "logistic"
    assert s["symbol_prefix"] == "m" and s["symbol_suffix"] == ".raw"
    assert s["risk"]["risk_per_trade_pct"] == 0.25 and s["risk"]["max_open_positions"] == 2
    assert s["risk"]["min_confidence"] == 0.6 and s["risk"]["max_daily_loss_pct"] == 3.0  # untouched default
    assert s["notifications"]["trade_open"] is False and "bogus_key" not in s["notifications"]
    # persisted
    again = client.get("/api/settings", headers=h).json()["settings"]
    assert again["pairs"] == ["EURUSD", "XAUUSD"] and again["risk"]["risk_per_trade_pct"] == 0.25
    # switching gateway works and is audited (no broker credentials configured -> UI state only)
    r = client.put("/api/settings", headers=h, json={"gateway": "metaapi"})
    assert r.status_code == 200 and r.json()["settings"]["gateway"] == "metaapi"
    logs = client.get("/api/account/audit", headers=h).json()["logs"]
    assert any(l["action"] == "gateway_changed" for l in logs)


# --------------------------------------------------------------------------- account
def test_account_snapshot_and_reset_demo(client):
    auth = _make_user(client)
    h = auth["headers"]
    r = client.get("/api/account", headers=h)
    assert r.status_code == 200
    snap = r.json()
    assert snap["account"]["kind"] == "simulated" and snap["account"]["is_demo"] is True
    assert snap["balance"] == 10000.0 and snap["equity"] == 10000.0
    assert snap["account"]["platform"] == "SIM" and snap["gateway"] == "simulated"
    assert snap["auto_status"] == "stopped"
    r = client.post("/api/account/reset-demo", headers=h)
    assert r.status_code == 200 and r.json()["ok"] is True
    logs = client.get("/api/account/audit", headers=h).json()["logs"]
    assert any(l["action"] == "demo_reset" for l in logs)


# --------------------------------------------------------------------------- market
def test_market_endpoints_with_synthetic_data(client):
    auth = _make_user(client)
    h = auth["headers"]
    syms = client.get("/api/market/symbols")
    assert syms.status_code == 200 and len(syms.json()["symbols"]) == 8
    r = client.get("/api/market/candles", headers=h, params={"symbol": "EURUSD", "timeframe": "H1", "limit": 250})
    assert r.status_code == 200, r.text
    c = r.json()
    assert c["symbol"] == "EURUSD" and c["timeframe"] == "H1" and c["source"] == "synthetic_simulated"
    assert len(c["candles"]) == 250 and c["total_bars"] == 2600
    assert c["note"] and "delayed" in c["note"].lower()
    ts = [x["t"] for x in c["candles"]]
    assert ts == sorted(ts)
    assert client.get("/api/market/candles", headers=h, params={"symbol": "NOPE"}).status_code == 400
    assert client.get("/api/market/candles", headers=h, params={"symbol": "EURUSD", "timeframe": "M1"}).status_code == 400
    q = client.get("/api/market/quote", headers=h, params={"symbol": "EURUSD"}).json()["quote"]
    assert q["bid"] < q["mid"] < q["ask"] and q["spread_pips"] == pytest.approx(1.0)
    assert q["source"] == "synthetic_simulated"
    a = client.get("/api/market/analysis", headers=h, params={"symbol": "EURUSD"}).json()
    assert a["analysis"]["ok"] is True
    assert "trend" in a["analysis"] and "indicators" in a["analysis"]
    assert a["prediction"] is None and a["model"] is None
    assert a["decision"]["actionable"] is False and "Train a model" in a["decision"]["reasons"][0]
    st = client.get("/api/market/status", headers=h)
    assert st.status_code == 200 and st.json()["market"]["provider_mode"] == "synthetic"


# --------------------------------------------------------------------------- AI
def _patch_history_for_training(app, symbol="EURUSD", candles=None):
    ctx = app.state.ctx
    trend = candles or make_trend_candles(n=1600, seed=11)

    async def fake_get_history(sym, tf, min_bars):
        if sym == symbol:
            return trend, "fixture_candles"
        return await _orig_get_history(sym, tf, min_bars)

    _orig_get_history = ctx.market.get_history
    ctx.market.get_history = fake_get_history  # restored by clean_state next test? explicit restore below


def test_ai_training_status_models_and_analysis(app, client, fast_ai):
    auth = _make_user(client)
    h = auth["headers"]
    ctx = app.state.ctx
    trend = make_trend_candles(n=1600, seed=11)
    orig = ctx.market.get_history

    async def fake_get_history(sym, tf, min_bars):
        if sym == "EURUSD":
            return trend, "fixture_candles"
        return await orig(sym, tf, min_bars)

    ctx.market.get_history = fake_get_history
    try:
        # make sure candles are in the DB for analysis/inference
        assert client.get("/api/market/candles", headers=h, params={"symbol": "EURUSD", "timeframe": "H1"}).status_code == 200
        st0 = client.get("/api/ai/status", headers=h).json()
        assert st0["models"][0]["symbol"] == "EURUSD" and st0["models"][0]["active"] is False
        r = client.post("/api/ai/train", headers=h, json={"symbol": "EURUSD", "timeframe": "H1"})
        assert r.status_code == 200, r.text
        res = r.json()
        assert res["ok"] is True and res["symbol"] == "EURUSD"
        assert res["promoted"] is True, res["notes"]
        model = res["model"]
        assert model["status"] == "active" and model["version"] >= 1
        # metrics are honestly reported
        metrics = model["metrics"]
        assert metrics["oos"]["accuracy"] > metrics["baseline"]["majority_accuracy"]
        assert metrics["oos"]["log_loss"] < metrics["baseline"]["majority_log_loss"]
        assert 0 <= metrics["oos"]["ece"] <= 1
        assert len(metrics["oos"]["by_fold"]) >= 3
        assert metrics["cost_eval"]["signals"] >= 0
        assert metrics["data"]["source"] == "fixture_candles"
        assert metrics["overfitting"]["flag"] is False
        # status + list + detail
        st = client.get("/api/ai/status", headers=h).json()
        eur = [m for m in st["models"] if m["symbol"] == "EURUSD"][0]
        assert eur["active"] is True and eur["model_id"] == model["id"]
        assert eur["oos_accuracy"] == pytest.approx(metrics["oos"]["accuracy"])
        lst = client.get("/api/ai/models", headers=h, params={"symbol": "EURUSD"}).json()["models"]
        assert len(lst) == 1 and lst[0]["id"] == model["id"]
        detail = client.get(f"/api/ai/models/{model['id']}", headers=h).json()["model"]
        assert detail["n_features"] == 38 and detail["config"]["feature_version"] == 1
        assert client.get("/api/ai/models/99999", headers=h).status_code == 404
        runs = client.get("/api/ai/training-runs", headers=h).json()["runs"]
        assert runs and runs[0]["status"] == "completed" and runs[0]["model_version_id"] == model["id"]
        # analysis now includes a calibrated prediction and an actionable/skip decision
        a = client.get("/api/market/analysis", headers=h, params={"symbol": "EURUSD"}).json()
        assert a["prediction"] is not None and a["model"]["id"] == model["id"]
        assert a["prediction"]["direction"] in ("buy", "sell", "neutral")
        assert abs(sum(a["prediction"]["probs"].values()) - 1.0) < 0.02
        assert a["decision"]["strategy"] == "ai_trend"
        assert a["decision"]["actionable"] in (True, False)
        # invalid training requests fail cleanly
        assert client.post("/api/ai/train", headers=h, json={"symbol": "NOPE"}).status_code == 400
        assert client.post("/api/ai/train", headers=h, json={"symbol": "EURUSD", "algorithm": "lstm"}).status_code == 400
        # rollback without any archived model is refused with a clear message
        rb = client.post("/api/ai/rollback", headers=h, json={"symbol": "EURUSD"})
        assert rb.status_code == 400 and "previous" in rb.json()["detail"].lower()
        # learning/adaptive endpoints respond with honest empty state
        learn = client.get("/api/ai/learning", headers=h).json()
        assert learn["summary"]["records"] == 0 and learn["summary"]["direction_accuracy"] is None
        assert learn["adaptive_states"] and learn["adaptive_states"][0]["symbol"] == "EURUSD"
        adapt = client.get("/api/ai/adaptive", headers=h).json()
        assert adapt["states"] and adapt["states"][0]["active_version"] == model["version"]
    finally:
        ctx.market.get_history = orig


# --------------------------------------------------------------------------- trading (simulated)
def _prepare_candles(client, h, symbol="EURUSD", tf="H1"):
    assert client.get("/api/market/candles", headers=h, params={"symbol": symbol, "timeframe": tf}).status_code == 200


def test_manual_trade_open_close_and_accounting(client):
    auth = _make_user(client)
    h = auth["headers"]
    _prepare_candles(client, h)
    quote = client.get("/api/market/quote", headers=h, params={"symbol": "EURUSD"}).json()["quote"]
    mid = quote["mid"]
    # invalid orders are rejected with clear messages and change nothing
    r = client.post("/api/trading/trades", headers=h, json={"symbol": "EURUSD", "side": "sideways", "lots": 0.1})
    assert r.status_code == 400
    r = client.post("/api/trading/trades", headers=h, json={"symbol": "NOPE", "side": "buy", "lots": 0.1})
    assert r.status_code == 400
    r = client.post("/api/trading/trades", headers=h, json={"symbol": "EURUSD", "side": "buy", "lots": 0.001})
    assert r.status_code == 400 and "lot" in r.json()["detail"].lower()
    r = client.post("/api/trading/trades", headers=h, json={"symbol": "EURUSD", "side": "buy", "lots": 5.0})
    assert r.status_code == 400  # above default max_lots_per_trade 1.0
    r = client.post("/api/trading/trades", headers=h, json={"symbol": "EURUSD", "side": "buy", "lots": 0.1, "stop_loss": mid + 0.01, "take_profit": mid + 0.02})
    assert r.status_code == 400 and "stop loss" in r.json()["detail"].lower()
    # valid market order sized from explicit levels
    sl, tp = round(mid - 0.0030, 5), round(mid + 0.0060, 5)
    r = client.post("/api/trading/trades", headers=h, json={"symbol": "EURUSD", "side": "buy", "lots": 0.20, "stop_loss": sl, "take_profit": tp})
    assert r.status_code == 200, r.text
    trade = r.json()["trade"]
    assert trade["status"] == "open" and trade["side"] == "buy" and trade["lots"] == 0.2
    assert trade["entry_price"] == pytest.approx(mid, abs=1e-5)
    assert trade["stop_loss"] == sl and trade["take_profit"] == tp
    assert trade["gateway"] == "simulated" and trade["costs"] > 0
    assert trade["data_source"] == "synthetic_simulated"
    tid = trade["id"]
    # account shows the open position: entry costs (spread + commission) are already accounted for
    assert trade["costs"] == pytest.approx(2.0 + 1.4)
    snap = client.get("/api/account", headers=h).json()
    assert snap["balance"] == 10000.0
    assert snap["equity"] == pytest.approx(10000.0 - trade["costs"], abs=0.01)
    assert snap["floating_pnl"] == pytest.approx(-trade["costs"], abs=0.01)
    st = client.get("/api/trading/status", headers=h).json()
    assert len(st["open_trades"]) == 1 and st["open_trades"][0]["id"] == tid
    # risk-based sizing without explicit lots works from ATR stops
    q2 = client.get("/api/market/quote", headers=h, params={"symbol": "GBPUSD"}).json()["quote"]
    _prepare_candles(client, h, "GBPUSD")
    r2 = client.post("/api/trading/trades", headers=h, json={"symbol": "GBPUSD", "side": "sell"})
    assert r2.status_code == 200, r2.text
    t2 = r2.json()["trade"]
    assert t2["lots"] >= 0.01 and t2["lots"] <= 1.0 and t2["stop_loss"] > t2["entry_price"] > t2["take_profit"]
    # close the first trade at the current price
    close = client.post(f"/api/trading/trades/{tid}/close", headers=h)
    assert close.status_code == 200, close.text
    closed = close.json()["trade"]
    assert closed["status"] == "closed" and closed["exit_price"] is not None and closed["exit_reason"] == "manual_close"
    quote2 = client.get("/api/market/quote", headers=h, params={"symbol": "EURUSD"}).json()["quote"]
    expected_gross = (closed["exit_price"] - closed["entry_price"]) * 0.20 * 100_000
    assert closed["gross_pnl"] == pytest.approx(expected_gross, abs=1e-4)
    assert closed["pnl"] == pytest.approx(closed["gross_pnl"] - closed["costs"], abs=1e-4)
    assert closed["pnl"] == pytest.approx(expected_gross - (10.0 * 0.2 + 7.0 * 0.2), abs=0.05)
    # double close is refused
    assert client.post(f"/api/trading/trades/{tid}/close", headers=h).status_code == 400
    # trade list, summary and performance include the closed trade
    tl = client.get("/api/trading/trades", headers=h).json()
    assert tl["summary"]["total_trades"] == 2 and tl["summary"]["closed_trades"] == 1 and tl["summary"]["open_trades"] == 1
    assert tl["summary"]["net_pnl"] == pytest.approx(closed["pnl"], abs=0.01)
    perf = client.get("/api/account/performance", headers=h).json()
    assert perf["summary"]["total_trades"] == 2 and perf["summary"]["closed_trades"] == 1
    assert len(perf["equity_curve"]) == 1 and perf["equity_curve"][0]["pnl"] == pytest.approx(closed["pnl"], abs=0.01)
    assert perf["by_symbol"]["EURUSD"]["trades"] == 1
    # learning record was created for the closed trade (no AI direction since no model -> not scored)
    learn = client.get("/api/ai/learning", headers=h).json()
    assert learn["summary"]["records"] == 1 and learn["summary"]["scored_predictions"] == 0
    # close-all closes remaining position
    ca = client.post("/api/trading/close-all", headers=h)
    assert ca.status_code == 200 and len(ca.json()["closed"]) == 1
    assert client.get("/api/trading/status", headers=h).json()["open_trades"] == []
    # audit trail has open/close entries
    actions = [l["action"] for l in client.get("/api/account/audit", headers=h).json()["logs"]]
    assert "trade_open" in actions and "trade_close" in actions


def test_manual_trade_risk_limits_and_emergency_stop(client):
    auth = _make_user(client)
    h = auth["headers"]
    _prepare_candles(client, h)
    _prepare_candles(client, h, "GBPUSD")
    # one position max
    assert client.put("/api/settings", headers=h, json={"risk": {"max_open_positions": 1}}).status_code == 200
    r1 = client.post("/api/trading/trades", headers=h, json={"symbol": "EURUSD", "side": "buy", "lots": 0.1})
    assert r1.status_code == 200, r1.text
    r2 = client.post("/api/trading/trades", headers=h, json={"symbol": "GBPUSD", "side": "buy", "lots": 0.1})
    assert r2.status_code == 400 and "maximum open positions" in r2.json()["detail"].lower()
    # currency exposure limit: EURUSD 0.1 lots uses EUR+USD; adding 0.95 breaches the 1.0 limit
    assert client.put("/api/settings", headers=h, json={"risk": {"max_open_positions": 5}}).status_code == 200
    r3 = client.post("/api/trading/trades", headers=h, json={"symbol": "EURUSD", "side": "buy", "lots": 0.95})
    assert r3.status_code == 400 and "exposure" in r3.json()["detail"].lower()
    # emergency stop closes positions and blocks new trades until resumed
    es = client.post("/api/trading/auto/emergency-stop", headers=h)
    assert es.status_code == 200 and len(es.json()["closed"]) == 1
    blocked = client.post("/api/trading/trades", headers=h, json={"symbol": "EURUSD", "side": "buy", "lots": 0.1})
    assert blocked.status_code == 400 and "emergency stop" in blocked.json()["detail"].lower()
    snap = client.get("/api/account", headers=h).json()
    assert snap["halt"]["type"] == "emergency_stop" and snap["auto_status"] == "paused"
    # resuming (start auto) acknowledges the halt
    sa = client.post("/api/trading/auto/start", headers=h)
    assert sa.status_code == 200 and sa.json()["auto_status"] == "running"
    assert client.get("/api/account", headers=h).json()["halt"] is None
    # pause / stop transitions
    assert client.post("/api/trading/auto/pause", headers=h).json()["auto_status"] == "paused"
    assert client.post("/api/trading/auto/stop", headers=h).json()["auto_status"] == "stopped"
    # lot step validation
    bad = client.post("/api/trading/trades", headers=h, json={"symbol": "EURUSD", "side": "buy", "lots": 0.123})
    assert bad.status_code == 400


def test_reset_demo_closes_open_positions_and_restores_balance(client):
    auth = _make_user(client)
    h = auth["headers"]
    _prepare_candles(client, h)
    r = client.post("/api/trading/trades", headers=h, json={"symbol": "EURUSD", "side": "buy", "lots": 0.1})
    assert r.status_code == 200
    tid = r.json()["trade"]["id"]
    res = client.post("/api/account/reset-demo", headers=h)
    assert res.status_code == 200, res.text
    assert res.json()["closed_positions"] == 1 and res.json()["balance"] == 10000.0
    snap = client.get("/api/account", headers=h).json()
    assert snap["balance"] == 10000.0 and snap["equity"] == 10000.0 and snap["halt"] is None
    # the open position was closed at market and recorded
    closed = [t for t in client.get("/api/trading/trades", headers=h).json()["trades"] if t["id"] == tid][0]
    assert closed["status"] == "closed" and closed["exit_reason"] == "account_reset"
    logs = client.get("/api/account/audit", headers=h).json()["logs"]
    assert any(l["action"] == "demo_reset" for l in logs)


# --------------------------------------------------------------------------- websocket
def test_websocket_requires_token_and_sends_hello(client):
    from starlette.websockets import WebSocketDisconnect

    auth = _make_user(client)
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws?token=invalid.token.here") as ws:
            ws.receive_json()
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws") as ws:
            ws.receive_json()
    with client.websocket_connect(f"/ws?token={auth['token']}") as ws:
        hello = ws.receive_json()
        assert hello["type"] == "hello"
        assert hello["data"]["account"]["account"]["kind"] == "simulated"
        assert hello["data"]["settings"]["timeframe"] == "H1"
        ws.send_text("ping")
        pong = ws.receive_json()
        assert pong["type"] == "pong"
    # revoked tokens are refused by the websocket too
    h = {"Authorization": f"Bearer {auth['token']}"}
    assert client.post("/api/auth/logout", headers=h).status_code == 200
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect(f"/ws?token={auth['token']}") as ws:
            ws.receive_json()


# --------------------------------------------------------------------------- misc endpoints
def test_unauthorized_access_is_rejected(client):
    for method, path in [
        ("get", "/api/settings"), ("get", "/api/account"), ("get", "/api/account/performance"), ("get", "/api/account/audit"),
        ("get", "/api/market/quote?symbol=EURUSD"), ("get", "/api/ai/status"), ("get", "/api/trading/status"),
        ("get", "/api/trading/trades"), ("get", "/api/broker/status"), ("get", "/api/backtest/history"), ("get", "/api/system/status"),
    ]:
        r = getattr(client, method)(path)
        assert r.status_code == 401, f"{path} -> {r.status_code}"
    # bad token for a POST is also rejected
    assert client.post("/api/trading/trades", headers={"Authorization": "Bearer bad"}, json={"symbol": "EURUSD", "side": "buy", "lots": 0.1}).status_code == 401
