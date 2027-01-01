"""EA bridge tests (free MQL4/MQL5 polling Expert Advisor bridge).

The bridge EA is simulated with plain HTTP posts to ``/api/ea/poll`` (and, in
the engine test, by driving the hub directly from a background thread).  No
MetaTrader terminal or external network access is involved.
"""
from __future__ import annotations

import threading
import time

import pytest

from app import database
from app.models import Trade
from app.trading.gateways import BrokerError, BrokerUnavailable
from conftest import register_user


def _auth(client, email="ea@example.com"):
    a = register_user(client, email=email)
    return a, a["headers"]


def _acct(**over):
    base = {
        "login": "12345678",
        "server": "Demo-Server",
        "company": "Test Broker",
        "name": "EA Tester",
        "currency": "USD",
        "leverage": 500,
        "balance": 5000.0,
        "equity": 5010.0,
        "free_margin": 4900.0,
        "margin_level": 1200.0,
        "is_demo": True,
        "trade_mode": "demo",
        "trade_allowed": True,
    }
    base.update(over)
    return base


def _poll_body(**over):
    body = {
        "platform": "MT5",
        "ea_version": "1.0",
        "connected": True,
        "key": "",
        "account": _acct(),
        "quotes": [{"symbol": "EURUSD", "bid": 1.1000, "ask": 1.1002, "time": int(time.time())}],
        "positions": [],
        "results": [],
    }
    body.update(over)
    return body


def _pos(ticket="777", symbol="EURUSD", side="buy", volume=0.1, price=1.1001, sl=1.0950, tp=1.1100, profit=1.25, **over):
    base = {
        "ticket": ticket, "symbol": symbol, "side": side, "volume": volume, "open_price": price,
        "sl": sl, "tp": tp, "profit": profit, "swap": 0.0, "commission": 0.0,
        "comment": "iBOT manual buy", "magic": 260101, "time": int(time.time()),
    }
    base.update(over)
    return base


def test_ea_key_lifecycle_and_poll_auth(client):
    a, h = _auth(client, "ea-key@example.com")

    info = client.get("/api/ea/info", headers=h).json()
    assert info["has_key"] is False and info["key"] is None
    assert info["connection"]["connected"] is False and info["connection"]["poll_count"] == 0
    assert info["poll_path"] == "/api/ea/poll" and info["magic"] == 260101
    assert info["files"]["mt4"].endswith(".mq4") and info["files"]["mt5"].endswith(".mq5")
    assert info["server_url"].startswith("http://")

    # no key / wrong key in body or header -> 401
    assert client.post("/api/ea/poll", json=_poll_body()).status_code == 401
    assert client.post("/api/ea/poll", json=_poll_body(key="ibt_wrong")).status_code == 401
    assert client.post("/api/ea/poll", headers={"X-Bridge-Key": "ibt_wrong"}, json=_poll_body()).status_code == 401
    assert client.post("/api/ea/poll", params={"key": "ibt_wrong"}, json=_poll_body()).status_code == 401

    k1 = client.post("/api/ea/key", headers=h, json={}).json()
    assert k1["ok"] is True and k1["key"].startswith("ibt_") and len(k1["key"]) > 24
    info = client.get("/api/ea/info", headers=h).json()
    assert info["has_key"] is True and info["key"] == k1["key"] and info["created_at"]

    # poll with key in body, header and query string all work
    r = client.post("/api/ea/poll", json=_poll_body(key=k1["key"]))
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True and r.json()["commands"] == [] and r.json()["track"] == []
    assert client.post("/api/ea/poll", headers={"X-Bridge-Key": k1["key"]}, json=_poll_body()).status_code == 200
    assert client.post("/api/ea/poll", params={"key": k1["key"]}, json=_poll_body()).status_code == 200

    snap = client.get("/api/ea/info", headers=h).json()["connection"]
    assert snap["connected"] is True and snap["platform"] == "MT5" and snap["ea_version"] == "1.0"
    assert snap["poll_count"] == 3 and snap["account"]["login"] == "12345678"
    st = client.get("/api/broker/status", headers=h).json()
    assert st["ea"]["key_ready"] is True and st["ea"]["connected"] is True

    # rotate -> old key rejected, session dropped, new key works
    k2 = client.post("/api/ea/key", headers=h, json={}).json()
    assert k2["key"] != k1["key"]
    assert client.post("/api/ea/poll", json=_poll_body(key=k1["key"])).status_code == 401
    assert client.get("/api/ea/info", headers=h).json()["connection"]["connected"] is False
    assert client.post("/api/ea/poll", json=_poll_body(key=k2["key"])).status_code == 200

    # revoke -> key gone, poll rejected, session dropped
    assert client.delete("/api/ea/key", headers=h).json()["ok"] is True
    assert client.post("/api/ea/poll", json=_poll_body(key=k2["key"])).status_code == 401
    info = client.get("/api/ea/info", headers=h).json()
    assert info["has_key"] is False and info["key"] is None and info["connection"]["connected"] is False
    assert client.delete("/api/ea/key", headers=h).json()["ok"] is True

    actions = [row["action"] for row in client.get("/api/account/audit", headers=h, params={"limit": 200}).json()["logs"]]
    assert actions.count("ea_key_created") == 2 and "ea_key_revoked" in actions


def test_ea_bridge_status_test_route_and_account_mapping(app, client):
    a, h = _auth(client, "ea-status@example.com")
    uid = a["user"]["id"]
    key = client.post("/api/ea/key", headers=h, json={}).json()["key"]

    st = client.get("/api/broker/status", headers=h).json()
    codes = {g["code"]: g for g in st["gateways"]}
    assert codes["ea_bridge"]["configured"] is True and codes["ea_bridge"]["platforms"] == ["MT4", "MT5"]
    assert st["ea"]["key_ready"] is True and st["ea"]["connected"] is False
    assert "bridge EA" in st["platform_support"]["MT4"] and "bridge EA" in st["platform_support"]["MT5"]

    # not connected yet -> clear failure, not a crash
    r = client.post("/api/broker/test", headers=h, json={"gateway": "ea_bridge"})
    assert r.status_code == 200 and r.json()["ok"] is False
    assert "not connected" in r.json()["error"].lower()

    # EA connects reporting a demo MT4 account with one open position
    client.post("/api/ea/poll", json=_poll_body(key=key, platform="MT4", positions=[_pos()]))
    r = client.post("/api/broker/test", headers=h, json={"gateway": "ea_bridge"})
    assert r.status_code == 200 and r.json()["ok"] is True, r.text
    acct = r.json()["account"]
    assert acct["kind"] == "ea_bridge" and acct["platform"] == "MT4" and acct["is_demo"] is True
    assert acct["login"] == "12345678" and acct["server"] == "Demo-Server" and acct["broker"] == "Test Broker"
    assert acct["balance"] == 5000.0 and acct["equity"] == 5010.0 and acct["leverage"] == 500
    assert r.json()["positions"] == 1

    # switch active gateway to ea_bridge and inspect status
    assert client.put("/api/settings", headers=h, json={"gateway": "ea_bridge"}).status_code == 200
    st = client.get("/api/broker/status", headers=h).json()
    assert st["active_gateway"] == "ea_bridge" and st["connection"]["ok"] is True
    assert st["connection"]["account"]["platform"] == "MT4"
    assert len(st["positions"]) == 1
    p = st["positions"][0]
    assert p["id"] == "777" and p["symbol"] == "EURUSD" and p["side"] == "buy" and p["lots"] == 0.1
    assert p["stop_loss"] == 1.095 and p["take_profit"] == 1.11 and p["pnl"] == 1.25
    assert p["app_symbol"] == "EURUSD" and p["bot_managed"] is False

    # live (real) account flag mapping -> engine treats as live and refuses live orders (ALLOW_LIVE_TRADING=false)
    client.post("/api/ea/poll", json=_poll_body(key=key, platform="MT5", account=_acct(is_demo=None, trade_mode="real")))
    acct = app.state.ctx.brokers.ea.account(uid)
    assert acct.platform == "MT5" and acct.is_demo is False
    with pytest.raises(Exception) as excinfo:
        app.state.ctx.engine.open_trade(uid, "EURUSD", "buy", lots=0.1, use_risk_sizing=False, stop_loss=1.09, take_profit=1.12)
    assert "disabled" in str(excinfo.value).lower() or "live" in str(excinfo.value).lower()

    # unknown/contest trade modes: contest -> demo, anything else -> unknown (None)
    client.post("/api/ea/poll", json=_poll_body(key=key, account=_acct(is_demo=None, trade_mode="contest")))
    assert app.state.ctx.brokers.ea.account(uid).is_demo is True
    client.post("/api/ea/poll", json=_poll_body(key=key, account=_acct(is_demo=None, trade_mode="weird")))
    assert app.state.ctx.brokers.ea.account(uid).is_demo is None

    # stale session -> explicit error; next poll restores it
    conn = app.state.ctx.brokers.ea._conns[uid]
    with conn.lock:
        conn.last_seen_mono -= 60.0
    st = client.get("/api/broker/status", headers=h).json()
    assert st["connection"]["ok"] is False and "not connected" in st["connection"]["error"].lower()
    client.post("/api/ea/poll", json=_poll_body(key=key))
    st = client.get("/api/broker/status", headers=h).json()
    assert st["connection"]["ok"] is True

    # terminal disconnected flag
    client.post("/api/ea/poll", json=_poll_body(key=key, connected=False))
    assert app.state.ctx.brokers.ea.snapshot(uid)["connected"] is False
    r = client.post("/api/broker/test", headers=h, json={"gateway": "ea_bridge"})
    assert r.json()["ok"] is False and "not connected" in r.json()["error"].lower()

    # disconnect clears the EA session state (EA simply reconnects on its next poll)
    client.post("/api/ea/poll", json=_poll_body(key=key))
    assert client.post("/api/broker/disconnect", headers=h, json={}).status_code == 200
    assert app.state.ctx.brokers.ea.snapshot(uid)["connected"] is False
    assert client.post("/api/ea/poll", json=_poll_body(key=key)).status_code == 200
    assert app.state.ctx.brokers.ea.snapshot(uid)["connected"] is True


def test_ea_bridge_quotes_and_tracking(app, client):
    a, h = _auth(client, "ea-quote@example.com")
    uid = a["user"]["id"]
    key = client.post("/api/ea/key", headers=h, json={}).json()["key"]
    client.post("/api/ea/poll", json=_poll_body(key=key))
    ctx = app.state.ctx
    gw = ctx.brokers.get("ea_bridge", uid)
    assert gw.kind == "ea_bridge" and gw.cache_key == f"ea_bridge:{uid}"
    assert ctx.brokers.get("ea_bridge", uid) is not gw

    q = gw.get_quote("EURUSD")
    assert q["bid"] == 1.1 and q["ask"] == 1.1002 and q["symbol"] == "EURUSD" and q["source"] == "mt5_ea_bridge"
    assert q["ts"] > 0

    # a symbol the EA has not streamed yet: the backend asks for it in "track" and waits for the next poll
    def fake_ea():
        deadline = time.time() + 6
        while time.time() < deadline:
            r = client.post("/api/ea/poll", json=_poll_body(key=key))
            if "XAUUSD" in r.json()["track"]:
                body = _poll_body(key=key, quotes=[{"symbol": "XAUUSD", "bid": 2400.0, "ask": 2400.3, "time": int(time.time())}])
                client.post("/api/ea/poll", json=body)
                return
            time.sleep(0.05)

    t = threading.Thread(target=fake_ea, daemon=True)
    t.start()
    q = gw.get_quote("XAUUSD")
    t.join(3)
    assert q["bid"] == 2400.0 and q["ask"] == 2400.3 and q["symbol"] == "XAUUSD"

    # nobody answers -> BrokerError after the timeout (shortened here)
    t0 = time.monotonic()
    with pytest.raises(BrokerError) as excinfo:
        ctx.brokers.ea.request_quote(uid, "GBPJPY", timeout=0.3)
    assert "GBPJPY" in str(excinfo.value)
    assert time.monotonic() - t0 >= 0.25

    # no historical candles over the bridge
    with pytest.raises(BrokerError) as excinfo:
        gw.get_candles("EURUSD", "H1", 10)
    assert "candles" in str(excinfo.value).lower()


def test_ea_bridge_command_round_trip(app, client):
    a, h = _auth(client, "ea-cmd@example.com")
    uid = a["user"]["id"]
    key = client.post("/api/ea/key", headers=h, json={}).json()["key"]
    ctx = app.state.ctx
    client.post("/api/ea/poll", json=_poll_body(key=key))
    gw = ctx.brokers.get("ea_bridge", uid)

    # open: the backend call blocks until the EA confirms in a later poll
    out: dict = {}

    def place():
        try:
            out["res"] = gw.place_order("EURUSD", "buy", 0.1, 1.09, 1.12, "iBOT test")
        except Exception as exc:  # pragma: no cover - surfaced by the assertions below
            out["err"] = exc

    t = threading.Thread(target=place)
    t.start()
    cmds = None
    deadline = time.time() + 5
    while time.time() < deadline and cmds is None:
        cmds = client.post("/api/ea/poll", json=_poll_body(key=key)).json()["commands"] or None
        if cmds is None:
            time.sleep(0.05)
    assert cmds is not None, "EA never received the open command"
    cmd = cmds[0]
    assert cmd["cmd"] == "open" and cmd["symbol"] == "EURUSD" and cmd["side"] == "buy" and cmd["volume"] == 0.1
    assert cmd["sl"] == 1.09 and cmd["tp"] == 1.12 and cmd["magic"] == 260101 and cmd["comment"] == "iBOT test"
    assert cmd["id"]
    # command was delivered exactly once: the next poll has none
    r = client.post("/api/ea/poll", json=_poll_body(key=key))
    assert r.json()["commands"] == []
    # EA confirms (numeric position id, as sent by the EA JSON)
    client.post("/api/ea/poll", json=_poll_body(key=key, results=[{"id": cmd["id"], "ok": True, "position_id": 4242, "price": 1.1002, "message": "done"}]))
    t.join(5)
    assert "err" not in out, out.get("err")
    res = out["res"]
    assert res.ok is True and res.position_id == "4242" and res.price == 1.1002 and res.message == "done"

    # close rejected by the EA (e.g. AutoTrading off) -> ok False with the EA message
    def close1():
        try:
            out["close1"] = gw.close_position("4242", "EURUSD")
        except Exception as exc:  # pragma: no cover
            out["close1_err"] = exc

    t = threading.Thread(target=close1)
    t.start()
    cmds = None
    deadline = time.time() + 5
    while time.time() < deadline and cmds is None:
        cmds = client.post("/api/ea/poll", json=_poll_body(key=key)).json()["commands"] or None
        if cmds is None:
            time.sleep(0.05)
    assert cmds is not None and cmds[0]["cmd"] == "close" and cmds[0]["position_id"] == "4242"
    client.post("/api/ea/poll", json=_poll_body(key=key, results=[{"id": cmds[0]["id"], "ok": False, "message": "AutoTrading disabled"}]))
    t.join(5)
    res = out["close1"]
    assert res.ok is False and "AutoTrading disabled" in res.message and res.position_id == "4242"

    # close accepted
    def close2():
        try:
            out["close2"] = gw.close_position("4242", "EURUSD")
        except Exception as exc:  # pragma: no cover
            out["close2_err"] = exc

    t = threading.Thread(target=close2)
    t.start()
    cmds = None
    deadline = time.time() + 5
    while time.time() < deadline and cmds is None:
        cmds = client.post("/api/ea/poll", json=_poll_body(key=key)).json()["commands"] or None
        if cmds is None:
            time.sleep(0.05)
    assert cmds is not None and cmds[0]["cmd"] == "close"
    client.post("/api/ea/poll", json=_poll_body(key=key, results=[{"id": cmds[0]["id"], "ok": True, "position_id": "4242", "price": 1.1050}]))
    t.join(5)
    res = out["close2"]
    assert res.ok is True and res.position_id == "4242" and res.price == 1.105


def test_ea_bridge_offline_and_command_timeout(app, client):
    a, h = _auth(client, "ea-timeout@example.com")
    uid = a["user"]["id"]
    key = client.post("/api/ea/key", headers=h, json={}).json()["key"]
    ctx = app.state.ctx
    gw = ctx.brokers.get("ea_bridge", uid)

    # never polled
    with pytest.raises(BrokerUnavailable) as excinfo:
        gw.account_info()
    assert "not connected" in str(excinfo.value).lower()
    with pytest.raises(BrokerUnavailable) as excinfo:
        gw.place_order("EURUSD", "buy", 0.01, None, None)
    assert "not connected" in str(excinfo.value).lower()

    # connected, but the EA never answers the command
    client.post("/api/ea/poll", json=_poll_body(key=key))
    with pytest.raises(BrokerError) as excinfo:
        ctx.brokers.ea.submit_command(uid, "open", {"symbol": "EURUSD", "side": "buy", "volume": 0.01}, timeout=0.2)
    assert "did not confirm" in str(excinfo.value)
    # stale pending slot was cleaned up
    assert ctx.brokers.ea.snapshot(uid)["pending"] == 0

    # rotating the key fails in-flight commands with a clear message
    out: dict = {}

    def place():
        try:
            out["res"] = gw.place_order("EURUSD", "buy", 0.01, None, None)
        except Exception as exc:  # pragma: no cover
            out["err"] = exc

    t = threading.Thread(target=place)
    t.start()
    deadline = time.time() + 5
    got = False
    while time.time() < deadline and not got:
        got = bool(client.post("/api/ea/poll", json=_poll_body(key=key)).json()["commands"])
        if not got:
            time.sleep(0.05)
    assert got
    client.post("/api/ea/key", headers=h, json={})
    t.join(5)
    assert out["res"].ok is False and "rotated" in out["res"].message.lower()

    # terminal disconnected flag -> account info unavailable with explicit reason
    key2 = client.get("/api/ea/info", headers=h).json()["key"]
    client.post("/api/ea/poll", json=_poll_body(key=key2, connected=False))
    with pytest.raises(BrokerUnavailable) as excinfo:
        gw.account_info()
    assert "not connected" in str(excinfo.value).lower()


def test_engine_trades_over_ea_bridge(app, client):
    a, h = _auth(client, "ea-engine@example.com")
    uid = a["user"]["id"]
    key = client.post("/api/ea/key", headers=h, json={}).json()["key"]
    assert client.put("/api/settings", headers=h, json={"gateway": "ea_bridge"}).status_code == 200
    ctx = app.state.ctx
    hub = ctx.brokers.ea
    client.post("/api/ea/poll", json=_poll_body(key=key))

    state = {"positions": [], "next_ticket": 1001, "results": [], "errors": []}
    stop = threading.Event()

    def ea_loop():
        last_quotes = {"EURUSD": {"symbol": "EURUSD", "bid": 1.1000, "ask": 1.1002, "time": int(time.time())}}
        while not stop.is_set():
            results = list(state["results"])
            state["results"].clear()
            body = _poll_body(key="", platform="MT5", quotes=list(last_quotes.values()), positions=list(state["positions"]), results=results)
            try:
                resp = hub.handle_poll(uid, body)
            except Exception as exc:  # pragma: no cover
                state["errors"].append(exc)
                time.sleep(0.05)
                continue
            for c in resp["commands"]:
                if c["cmd"] == "open":
                    ticket = str(state["next_ticket"])
                    state["next_ticket"] += 1
                    state["positions"].append(
                        _pos(ticket=ticket, symbol=c["symbol"], side=c["side"], volume=c["volume"],
                             price=1.1002, sl=c["sl"], tp=c["tp"], profit=0.0, comment=c["comment"],
                             magic=c["magic"])
                    )
                    state["results"].append({"id": c["id"], "ok": True, "position_id": ticket, "price": 1.1002, "message": "ok"})
                elif c["cmd"] == "close":
                    state["positions"] = [p for p in state["positions"] if str(p["ticket"]) != str(c["position_id"])]
                    state["results"].append({"id": c["id"], "ok": True, "position_id": c["position_id"], "price": 1.1050, "message": "ok"})
            time.sleep(0.03)

    t = threading.Thread(target=ea_loop, daemon=True)
    t.start()
    try:
        res = ctx.engine.open_trade(uid, "EURUSD", "buy", lots=0.1, use_risk_sizing=False, stop_loss=1.09, take_profit=1.12)
        trade = res["trade"]
        assert trade["gateway"] == "ea_bridge" and trade["status"] == "open" and trade["lots"] == 0.1
        assert trade["entry_price"] == pytest.approx(1.1002)
        with database.session_scope() as db:
            row = db.get(Trade, trade["id"])
            assert row.gateway == "ea_bridge" and row.broker_position_id == "1001" and row.status == "open"

        # broker status now shows the position as bot managed
        st = client.get("/api/broker/status", headers=h).json()
        assert st["active_gateway"] == "ea_bridge" and st["connection"]["ok"] is True
        assert st["connection"]["account"]["kind"] == "ea_bridge" and st["connection"]["account"]["is_demo"] is True
        assert len(st["positions"]) == 1 and st["positions"][0]["bot_managed"] is True
        assert st["positions"][0]["id"] == "1001" and st["positions"][0]["trade_id"] == trade["id"]

        # per-user cache keys are isolated from other users
        assert ctx.engine._gw_cache_key(ctx.brokers.get("ea_bridge", uid)) == f"ea_bridge:{uid}"
        assert ctx.engine._gw_cache_key(ctx.brokers.get("ea_bridge", uid + 999)) == f"ea_bridge:{uid + 999}"

        # close through the engine -> close command -> EA closes -> trade finalized
        closed = ctx.engine.close_trade(uid, trade["id"])
        assert closed["ok"] is True and closed["trade"]["status"] == "closed"
        with database.session_scope() as db:
            row = db.get(Trade, trade["id"])
            assert row.status == "closed" and row.exit_reason == "manual_close"
            assert row.exit_price == pytest.approx(1.1001)
        assert state["positions"] == []
        assert not state["errors"], state["errors"]
    finally:
        stop.set()
        t.join(3)

    # account snapshot reflects the bridge account
    acct = client.get("/api/account", headers=h).json()
    assert acct["account"]["kind"] == "ea_bridge" and acct["account"]["platform"] == "MT5"
    assert acct["account"]["balance"] == 5000.0
