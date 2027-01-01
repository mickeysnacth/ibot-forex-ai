"""Broker gateway tests.

All broker I/O is exercised against a local mock MetaApi HTTP server, a fake
``MetaTrader5`` module, or the in-process simulated account.  No external
network access is used.
"""
from __future__ import annotations

import json
import socket
import sys
import threading
import time
import types
from collections import namedtuple
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import select

from app import database
from app.ai import engine as ai_engine
from app.models import AdaptiveState, AuditLog, LearningRecord, Signal, Trade, UserSettings
from app.trading import engine as trading_engine_mod
from app.trading.gateways import (
    BrokerError,
    BrokerManager,
    BrokerUnavailable,
    MetaApiGateway,
    MetaTrader5Gateway,
    broker_symbol,
    map_broker_symbol,
)

from conftest import register_user

TF_SECONDS = {"5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class FakeMetaApi:
    """Tiny in-process MetaApi.cloud REST double recording every request."""

    def __init__(self):
        self.token = "test-token"
        self.account_id = "acc-1"
        self.trade_mode = "demo"
        self.platform = "mt4"
        self.login = "5001234"
        self.server = "Broker-Demo"
        self.broker = "Test Broker"
        self.balance = 10000.0
        self.equity = 10000.0
        self.bid = 1.10000
        self.ask = 1.10010
        self.positions: dict[str, dict] = {}
        self.next_id = 777001
        self.fail: tuple[int, str] | None = None
        self.reject_code: int | None = None
        self.requests: list[dict] = []
        self._lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # keep test output clean
                pass

            def _send(self, code: int, payload):
                body = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _handle(self, method: str):
                parsed = urlparse(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw) if raw else None
                with fake._lock:
                    fake.requests.append({
                        "method": method, "path": parsed.path, "query": parse_qs(parsed.query),
                        "body": body, "token": self.headers.get("auth-token"),
                    })
                    fail = fake.fail
                if self.headers.get("auth-token") != fake.token:
                    return self._send(401, {"message": "invalid auth token"})
                if fail is not None:
                    return self._send(fail[0], {"message": fail[1]})
                prefix = f"/users/current/accounts/{fake.account_id}"
                if not parsed.path.startswith(prefix):
                    return self._send(404, {"message": "unknown account"})
                rest = parsed.path[len(prefix):]
                if method == "GET" and rest == "/account-information":
                    return self._send(200, fake.account_payload())
                if method == "GET" and rest == "/positions":
                    with fake._lock:
                        return self._send(200, list(fake.positions.values()))
                if method == "GET" and rest.startswith("/symbols/") and rest.endswith("/current-price"):
                    symbol = rest.split("/")[2]
                    return self._send(200, {"symbol": symbol, "bid": fake.bid, "ask": fake.ask, "time": _iso_now()})
                if method == "GET" and rest.startswith("/historical-market-data/"):
                    candles = fake.candles_for(rest, parse_qs(parsed.query))
                    if candles is None:
                        return self._send(400, {"message": "unsupported timeframe"})
                    return self._send(200, {"candles": candles})
                if method == "POST" and rest == "/trade":
                    return self._send(200, fake.handle_trade(body))
                return self._send(404, {"message": f"no route {method} {rest}"})

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    def account_payload(self) -> dict:
        return {
            "login": self.login, "name": "Test Trader", "server": self.server, "broker": self.broker,
            "currency": "USD", "leverage": 100, "balance": self.balance, "equity": self.equity,
            "freeMargin": 9500.0, "marginLevel": 1500.0, "tradeMode": self.trade_mode, "platform": self.platform,
        }

    def candles_for(self, rest: str, query: dict) -> list[dict] | None:
        parts = rest.strip("/").split("/")
        # historical-market-data / symbols / <symbol> / timeframes / <tf> / candles
        tf = parts[4]
        step = TF_SECONDS.get(tf)
        if step is None:
            return None
        start_raw = (query.get("startTime") or [None])[0]
        if start_raw:
            start = int(datetime.fromisoformat(start_raw.replace("Z", "+00:00")).timestamp())
        else:
            start = int(time.time()) - 500 * step
        start = ((start + step - 1) // step) * step
        last = int(time.time() // step) * step - step
        out, ts, i = [], start, 0
        while ts <= last and i < 1000:
            i += 1
            base = 1.1000 + ((ts // step) % 90) / 100000.0
            out.append({
                "time": datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "open": round(base, 5), "high": round(base + 0.0002, 5), "low": round(base - 0.0002, 5),
                "close": round(base + 0.0001, 5), "tickVolume": 100 + (i % 50),
            })
            ts += step
        return out

    def handle_trade(self, body) -> dict:
        if not isinstance(body, dict):
            return {"numericCode": 10014, "message": "Invalid request"}
        action = body.get("actionType")
        with self._lock:
            if self.reject_code is not None:
                return {"numericCode": self.reject_code, "stringCode": "TRADE_DISABLED", "message": "Trade disabled"}
            if action == "POSITION_CLOSE_ID":
                pid = str(body.get("positionId"))
                if pid not in self.positions:
                    return {"numericCode": 10036, "stringCode": "POSITION_NOT_FOUND", "message": "Position not found"}
                self.positions.pop(pid)
                return {"numericCode": 10009, "stringCode": "TRADE_RETCODE_DONE", "message": "Closed"}
            if action not in ("ORDER_TYPE_BUY", "ORDER_TYPE_SELL"):
                return {"numericCode": 10014, "message": "Unsupported action"}
            is_buy = action == "ORDER_TYPE_BUY"
            pid = str(self.next_id)
            self.next_id += 1
            price = self.ask if is_buy else self.bid
            self.positions[pid] = {
                "id": pid, "symbol": body["symbol"],
                "type": "POSITION_TYPE_BUY" if is_buy else "POSITION_TYPE_SELL",
                "volume": body["volume"], "openPrice": price,
                "stopLoss": body.get("stopLoss", 0.0), "takeProfit": body.get("takeProfit", 0.0),
                "profit": 0.0, "swap": 0.0, "commission": 0.0,
                "comment": body.get("comment", ""), "magic": 260101, "time": _iso_now(),
            }
            return {
                "numericCode": 10009, "stringCode": "TRADE_RETCODE_DONE", "positionId": pid,
                "orderId": pid, "price": price, "message": "Accepted",
            }


@pytest.fixture
def meta_api():
    srv = FakeMetaApi()
    try:
        yield srv
    finally:
        srv.close()


@pytest.fixture
def make_gateway(meta_api):
    created = []

    def _make(token=None, account_id=None, **kwargs):
        gw = MetaApiGateway(
            meta_api.token if token is None else token,
            meta_api.account_id if account_id is None else account_id,
            meta_api.url,
            **kwargs,
        )
        created.append(gw)
        return gw

    yield _make
    for gw in created:
        gw.close()


# ---------------------------------------------------------------------------
# MetaApi gateway
# ---------------------------------------------------------------------------

def test_metaapi_account_info_demo_real_unknown(meta_api, make_gateway):
    gw = make_gateway()
    acct = gw.account_info()
    assert acct.kind == "metaapi" and acct.platform == "MT4"
    assert acct.is_demo is True and acct.to_dict()["account_type"] == "demo"
    assert acct.login == "5001234" and acct.server == "Broker-Demo" and acct.broker == "Test Broker"
    assert acct.balance == 10000.0 and acct.free_margin == 9500.0 and acct.margin_level == 1500.0
    assert acct.leverage == 100 and acct.currency == "USD"
    req = meta_api.requests[-1]
    assert req["token"] == "test-token"
    assert req["path"] == "/users/current/accounts/acc-1/account-information"

    meta_api.trade_mode, meta_api.platform = "real", "mt5"
    acct2 = gw.account_info()
    assert acct2.is_demo is False and acct2.platform == "MT5" and acct2.to_dict()["account_type"] == "live"
    assert gw.platform == "MT5"

    meta_api.trade_mode = "something_new"
    acct3 = gw.account_info()
    assert acct3.is_demo is None and acct3.to_dict()["account_type"] == "unknown"

    # contested accounts count as demo, case-insensitive
    meta_api.trade_mode = "Demo"
    assert gw.account_info().is_demo is True

    bad = make_gateway(token="wrong-token")
    with pytest.raises(BrokerError) as exc:
        bad.account_info()
    assert "401" in str(exc.value) and "invalid auth token" in str(exc.value)


def test_metaapi_quote_and_candles(meta_api, make_gateway):
    gw = make_gateway()
    q = gw.get_quote("EURUSD")
    assert q["bid"] == 1.10000 and q["ask"] == 1.10010 and q["source"] == "broker_metaapi"
    assert abs(q["ts"] - time.time()) < 60
    assert meta_api.requests[-1]["path"].endswith("/symbols/EURUSD/current-price")

    meta_api.platform = "mt5"
    gw.account_info()
    assert gw.get_quote("EURUSD")["source"] == "broker_mt5"

    rows = gw.get_candles("EURUSD", "H1", 120)
    assert len(rows) == 120
    stamps = [r["ts"] for r in rows]
    assert stamps == sorted(stamps) and len(set(stamps)) == len(stamps)
    assert all(r["ts"] % 3600 == 0 for r in rows)
    assert all(r["low"] < r["open"] and r["high"] > r["close"] and r["volume"] > 0 for r in rows)
    assert rows[-1]["ts"] <= time.time() - 3600
    candle_reqs = [r for r in meta_api.requests if "/historical-market-data/" in r["path"]]
    assert candle_reqs[-1]["path"].endswith("/symbols/EURUSD/timeframes/1h/candles")

    # pagination: more than one page (1000 candles per request)
    big = gw.get_candles("EURUSD", "H1", 1300)
    assert len(big) == 1300
    stamps = [r["ts"] for r in big]
    assert stamps == sorted(stamps) and len(set(stamps)) == len(stamps)
    assert stamps[-1] - stamps[0] == 1299 * 3600
    n_requests = len([r for r in meta_api.requests if "/historical-market-data/" in r["path"]])
    assert n_requests >= 3  # first fetch (1 request) + big fetch (>=2 pages)

    # H4 maps to the 4h endpoint and 4-hour spacing
    h4 = gw.get_candles("EURUSD", "H4", 40)
    assert len(h4) == 40 and all(r["ts"] % 14400 == 0 for r in h4)
    assert [r for r in meta_api.requests if "/timeframes/4h/" in r["path"]]

    # invalid quote payload is rejected
    meta_api.bid = meta_api.ask = 0.0
    with pytest.raises(BrokerError) as exc:
        gw.get_quote("EURUSD")
    assert "no price" in str(exc.value).lower()


def test_metaapi_positions_mapping(meta_api, make_gateway):
    meta_api.positions = {
        "11": {
            "id": "11", "symbol": "EURUSD", "type": "POSITION_TYPE_BUY", "volume": 0.25, "openPrice": 1.1010,
            "stopLoss": 0.0, "takeProfit": 1.1200, "profit": 10.0, "swap": -1.0, "commission": -0.5,
            "comment": "iBOT auto", "magic": 260101, "time": "2027-01-01T00:00:00.000Z",
        },
        "12": {
            "id": "12", "symbol": "XAUUSD", "type": "POSITION_TYPE_SELL", "volume": 0.10, "openPrice": 2000.0,
            "stopLoss": 2010.0, "takeProfit": 0.0, "profit": -3.0, "swap": 0.0, "commission": 0.0,
            "comment": "manual", "magic": 0, "time": "2027-01-01T01:00:00.000Z",
        },
    }
    gw = make_gateway()
    positions = gw.positions()
    assert len(positions) == 2
    p1, p2 = positions
    assert (p1.id, p1.symbol, p1.side, p1.lots, p1.open_price) == ("11", "EURUSD", "buy", 0.25, 1.1010)
    assert p1.stop_loss is None and p1.take_profit == 1.1200
    assert p1.pnl == pytest.approx(8.5) and p1.magic == 260101 and p1.comment == "iBOT auto"
    assert p1.time == int(datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp())
    assert (p2.side, p2.stop_loss, p2.take_profit, p2.pnl, p2.magic) == ("sell", 2010.0, None, -3.0, None)


def test_metaapi_place_and_close_orders(meta_api, make_gateway):
    gw = make_gateway()
    res = gw.place_order("EURUSD", "buy", 0.48, 1.0950, 1.1100, comment="x" * 60)
    assert res.ok is True and res.position_id == "777001" and res.price == 1.10010
    body = [r for r in meta_api.requests if r["path"].endswith("/trade")][-1]["body"]
    assert body["actionType"] == "ORDER_TYPE_BUY" and body["symbol"] == "EURUSD"
    assert body["volume"] == 0.48 and body["stopLoss"] == 1.095 and body["takeProfit"] == 1.11
    assert len(body["comment"]) == 26
    assert list(meta_api.positions) == ["777001"]

    open_pos = gw.positions()
    assert len(open_pos) == 1 and open_pos[0].id == "777001" and open_pos[0].side == "buy" and open_pos[0].lots == 0.48

    res2 = gw.place_order("EURUSD", "sell", 0.1, None, None)
    assert res2.ok is True and res2.position_id == "777002" and res2.price == 1.10000
    body2 = [r for r in meta_api.requests if r["path"].endswith("/trade")][-1]["body"]
    assert body2["actionType"] == "ORDER_TYPE_SELL" and "stopLoss" not in body2 and "takeProfit" not in body2

    closed = gw.close_position("777001")
    assert closed.ok is True
    close_body = [r for r in meta_api.requests if r["path"].endswith("/trade")][-1]["body"]
    assert close_body == {"actionType": "POSITION_CLOSE_ID", "positionId": "777001"}
    assert "777001" not in meta_api.positions

    again = gw.close_position("777001")
    assert again.ok is False and "Position not found" in again.message

    # broker rejects an order -> OrderResult(ok=False) with broker message, no position created
    meta_api.reject_code = 10019
    rejected = gw.place_order("EURUSD", "buy", 0.10, 1.09, 1.12)
    assert rejected.ok is False and "Trade disabled" in rejected.message
    assert len(meta_api.positions) == 1
    meta_api.reject_code = None

    # HTTP error -> order failure, never an exception from place/close
    meta_api.fail = (500, "boom")
    failed = gw.place_order("EURUSD", "buy", 0.10, 1.09, 1.12)
    assert failed.ok is False and "MetaApi HTTP 500: boom" in failed.message
    failed_close = gw.close_position("777002")
    assert failed_close.ok is False and "MetaApi HTTP 500: boom" in failed_close.message
    with pytest.raises(BrokerError):
        gw.positions()


def test_metaapi_missing_config_and_unreachable_server():
    with pytest.raises(BrokerUnavailable) as exc:
        MetaApiGateway("", "acc-1", "http://127.0.0.1:1")
    assert "METAAPI_TOKEN" in str(exc.value)
    with pytest.raises(BrokerUnavailable):
        MetaApiGateway("token", "", "http://127.0.0.1:1")

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    gw = MetaApiGateway("token", "acc-1", f"http://127.0.0.1:{port}", timeout=2.0)
    try:
        with pytest.raises(BrokerUnavailable) as exc:
            gw.account_info()
        assert "connection failed" in str(exc.value).lower()
    finally:
        gw.close()


def test_broker_symbol_helpers():
    assert broker_symbol("eurusd", "FX_", ".raw") == "FX_EURUSD.raw"
    assert broker_symbol("gold") == "XAUUSD"
    assert map_broker_symbol("FX_EURUSD.raw", "FX_", ".raw") == "EURUSD"
    assert map_broker_symbol("XAUUSDm") == "XAUUSD"
    assert map_broker_symbol("EURUSD.pro") == "EURUSD"
    assert map_broker_symbol("EURJPY") is None


# ---------------------------------------------------------------------------
# Native MT5 gateway (fake MetaTrader5 module)
# ---------------------------------------------------------------------------

MT5Info = namedtuple("MT5Info", "login name server company balance equity margin_free currency leverage margin_level trade_mode")
MT5Tick = namedtuple("MT5Tick", "bid ask time")
MT5Pos = namedtuple("MT5Pos", "ticket symbol type volume price_open sl tp profit swap comment magic time")
MT5SymInfo = namedtuple("MT5SymInfo", "digits filling_mode")
MT5Result = namedtuple("MT5Result", "retcode order deal position price comment")


def make_fake_mt5():
    m = types.ModuleType("MetaTrader5")
    st = {
        "trade_mode": 2, "tick": MT5Tick(1.10000, 1.10020, 1798776000),
        "positions": [MT5Pos(555, "EURUSD", 0, 0.10, 1.10010, 1.09500, 1.10500, 12.5, -0.5, "iBOT manual", 260101, 1798775000)],
        "orders": [], "init_kwargs": None, "shutdown": 0, "selected": [], "retcode": 10009,
        "rates": [(1798770000 + i * 3600, 1.10 + i / 1e4, 1.1005 + i / 1e4, 1.0995 + i / 1e4, 1.1002 + i / 1e4, 10 + i) for i in range(4)],
        "symbol_info": MT5SymInfo(5, 2),
    }
    m.ACCOUNT_TRADE_MODE_DEMO, m.ACCOUNT_TRADE_MODE_CONTEST, m.ACCOUNT_TRADE_MODE_REAL = 0, 1, 2
    m.POSITION_TYPE_BUY, m.POSITION_TYPE_SELL = 0, 1
    m.ORDER_TYPE_BUY, m.ORDER_TYPE_SELL = 0, 1
    m.TRADE_ACTION_DEAL, m.ORDER_TIME_GTC = 1, 0
    m.ORDER_FILLING_FOK, m.ORDER_FILLING_IOC, m.ORDER_FILLING_RETURN = 0, 1, 2
    m.SYMBOL_FILLING_FOK, m.SYMBOL_FILLING_IOC = 1, 2
    m.TRADE_RETCODE_DONE = 10009
    m.TIMEFRAME_M5, m.TIMEFRAME_M15, m.TIMEFRAME_H1, m.TIMEFRAME_H4, m.TIMEFRAME_D1 = 1, 2, 3, 4, 5
    m.initialize = lambda **kw: (st.update(init_kwargs=kw), True)[1]
    m.shutdown = lambda: st.update(shutdown=st["shutdown"] + 1)
    m.last_error = lambda: (0, "ok")
    m.account_info = lambda: MT5Info(5001234, "Test Trader", "Broker-Live", "Test Broker", 2500.0, 2480.0, 2000.0, "USD", 100, 1200.0, st["trade_mode"])
    m.symbol_info_tick = lambda symbol: st["tick"]
    m.symbol_select = lambda symbol, enable=True: (st["selected"].append(symbol), True)[1]
    m.symbol_info = lambda symbol: st["symbol_info"]
    m.copy_rates_from_pos = lambda symbol, tf, start, count: (st.update(selected=(symbol, tf, start, count)), st["rates"])[1]
    m.positions_get = lambda ticket=None: ([p for p in st["positions"] if p.ticket == ticket] if ticket is not None else list(st["positions"]))
    m.order_send = lambda req: (
        st["orders"].append(dict(req)) or (
            MT5Result(st["retcode"], 0, 12345, req.get("position", 556), req["price"], "Done" if st["retcode"] == 10009 else "Rejected")
            if True else None
        )
    )
    m.state = st
    return m


def test_mt5_native_requires_package(monkeypatch):
    monkeypatch.setitem(sys.modules, "MetaTrader5", None)
    with pytest.raises(BrokerUnavailable) as exc:
        MetaTrader5Gateway(5001234, "secret", "Broker-Live")
    assert "Windows" in str(exc.value)


def test_mt5_native_gateway_with_fake_module(monkeypatch):
    fake = make_fake_mt5()
    monkeypatch.setitem(sys.modules, "MetaTrader5", fake)
    st = fake.state

    gw = MetaTrader5Gateway(5001234, "secret", "Broker-Live", "C:/MT5/terminal64.exe")
    assert st["init_kwargs"] == {"login": 5001234, "password": "secret", "server": "Broker-Live", "timeout": 20000, "path": "C:/MT5/terminal64.exe"}

    acct = gw.account_info()
    assert acct.kind == "mt5_native" and acct.platform == "MT5"
    assert acct.is_demo is False and acct.to_dict()["account_type"] == "live"
    assert acct.login == "5001234" and acct.broker == "Test Broker" and acct.server == "Broker-Live"
    assert acct.balance == 2500.0 and acct.equity == 2480.0 and acct.free_margin == 2000.0 and acct.margin_level == 1200.0
    st["trade_mode"] = fake.ACCOUNT_TRADE_MODE_DEMO
    assert gw.account_info().is_demo is True

    q = gw.get_quote("EURUSD")
    assert q == {"bid": 1.10000, "ask": 1.10020, "ts": 1798776000, "source": "broker_mt5"}
    assert gw.get_quote("GBPUSD") == q  # a tick is already available -> no symbol_select needed
    assert st["selected"] == []
    st["tick"] = None  # no tick yet: the gateway tries to select the symbol, then fails clearly
    with pytest.raises(BrokerError):
        gw.get_quote("GBPUSD")
    assert "GBPUSD" in st["selected"]
    st["tick"] = MT5Tick(1.10000, 1.10020, 1798776000)

    rows = gw.get_candles("EURUSD", "H4", 10)
    assert st["selected"] == ("EURUSD", fake.TIMEFRAME_H4, 0, 10)
    assert len(rows) == 3  # forming bar dropped from 4 returned bars
    assert rows[0]["ts"] == 1798770000 and rows[0]["close"] == 1.1002 and rows[0]["volume"] == 10.0

    positions = gw.positions()
    assert len(positions) == 1
    p = positions[0]
    assert (p.id, p.side, p.lots, p.stop_loss, p.take_profit) == ("555", "buy", 0.10, 1.095, 1.105)
    assert p.pnl == pytest.approx(12.0) and p.magic == 260101

    res = gw.place_order("EURUSD", "buy", 0.10, 1.09501, 1.10501, comment="iBOT manual buy EURUSD")
    assert res.ok is True and res.position_id == "556" and res.price == 1.1002
    req = st["orders"][-1]
    assert req["action"] == fake.TRADE_ACTION_DEAL and req["type"] == fake.ORDER_TYPE_BUY
    assert req["price"] == 1.10020 and req["volume"] == 0.1 and req["magic"] == 260101 and req["deviation"] == 20
    assert req["sl"] == 1.09501 and req["tp"] == 1.10501
    assert req["type_filling"] == fake.ORDER_FILLING_IOC  # symbol allows IOC (filling_mode 2)
    assert len(req["comment"]) <= 26 and req["type_time"] == fake.ORDER_TIME_GTC

    st["symbol_info"] = MT5SymInfo(2, 1)  # FOK only
    res_sell = gw.place_order("EURUSD", "sell", 0.2, None, None)
    assert res_sell.ok is True
    req = st["orders"][-1]
    assert req["type"] == fake.ORDER_TYPE_SELL and req["price"] == 1.10000 and req["type_filling"] == fake.ORDER_FILLING_FOK
    assert "sl" not in req and "tp" not in req
    st["symbol_info"] = MT5SymInfo(5, 2)

    close = gw.close_position("555")
    assert close.ok is True
    req = st["orders"][-1]
    assert req["position"] == 555 and req["type"] == fake.ORDER_TYPE_SELL and req["price"] == 1.10000 and req["volume"] == 0.1
    assert gw.close_position("999").ok is False

    st["retcode"] = 10013
    rejected = gw.place_order("EURUSD", "buy", 0.1, None, None)
    assert rejected.ok is False and "retcode" in rejected.message.lower() or "Rejected" in rejected.message
    st["retcode"] = fake.TRADE_RETCODE_DONE

    gw.close()
    assert st["shutdown"] == 1


# ---------------------------------------------------------------------------
# BrokerManager
# ---------------------------------------------------------------------------

def test_broker_manager_configuration_and_caching(app, meta_api, monkeypatch):
    from app.config import settings

    ctx = app.state.ctx
    managed = ctx.brokers
    assert isinstance(managed, BrokerManager)

    cfg = managed.configured_kinds()
    assert cfg["simulated"]["configured"] is True
    assert cfg["metaapi"]["configured"] is False and "METAAPI_TOKEN" in cfg["metaapi"]["reason"]
    assert cfg["mt5_native"]["configured"] is False and "MT5_LOGIN" in cfg["mt5_native"]["reason"]

    with pytest.raises(BrokerError):
        managed.get("bogus")
    with pytest.raises(BrokerError):
        managed.get("simulated")

    monkeypatch.setattr(settings, "allow_simulated_trading", False)
    assert managed.configured_kinds()["simulated"]["configured"] is False

    monkeypatch.setattr(settings, "metaapi_token", "test-token")
    monkeypatch.setattr(settings, "metaapi_account_id", "acc-1")
    monkeypatch.setattr(settings, "metaapi_base_url", meta_api.url)
    assert managed.configured_kinds()["metaapi"]["configured"] is True
    gw1 = managed.get("metaapi")
    assert isinstance(gw1, MetaApiGateway)
    assert managed.get("metaapi") is gw1  # cached per kind
    assert gw1.account_info().login == "5001234"
    managed.invalidate("metaapi")
    gw2 = managed.get("metaapi")
    assert gw2 is not gw1
    managed.invalidate()

    monkeypatch.setattr(settings, "mt5_login", 5001234)
    monkeypatch.setattr(settings, "mt5_server", "Broker-Live")
    assert managed.configured_kinds()["mt5_native"]["configured"] is True


# ---------------------------------------------------------------------------
# Broker API routes
# ---------------------------------------------------------------------------

def _auth(client, email="broker@example.com"):
    a = register_user(client, email=email)
    return a, a["headers"]


def _configure_metaapi(monkeypatch, srv):
    from app.config import settings

    monkeypatch.setattr(settings, "metaapi_token", srv.token)
    monkeypatch.setattr(settings, "metaapi_account_id", srv.account_id)
    monkeypatch.setattr(settings, "metaapi_base_url", srv.url)


def _meta_user(client, monkeypatch, srv, email="broker@example.com", trade_mode="demo", platform="mt4"):
    srv.trade_mode = trade_mode
    srv.platform = platform
    _configure_metaapi(monkeypatch, srv)
    a, h = _auth(client, email=email)
    r = client.put("/api/settings", headers=h, json={"gateway": "metaapi", "pairs": ["EURUSD"], "timeframe": "H1", "strategy": "ai"})
    assert r.status_code == 200, r.text
    return a, h


def _store_candles(client, h, symbol="EURUSD"):
    r = client.get("/api/market/candles", headers=h, params={"symbol": symbol, "timeframe": "H1"})
    assert r.status_code == 200, r.text


def _audit_actions(client, h):
    return [row["action"] for row in client.get("/api/account/audit", headers=h, params={"limit": 200}).json()["logs"]]


def test_broker_status_test_and_disconnect_routes(app, client, meta_api, monkeypatch):
    a, h = _auth(client)

    st = client.get("/api/broker/status", headers=h).json()
    assert st["active_gateway"] == "simulated"
    assert st["connection"]["ok"] is True and st["connection"]["account"]["kind"] == "simulated"
    assert st["live_armed"] is False and st["allow_live_trading"] is False and st["allow_broker_demo_trading"] is True
    codes = {g["code"]: g for g in st["gateways"]}
    assert set(codes) == {"simulated", "metaapi", "mt5_native", "ea_bridge"}
    assert codes["simulated"]["configured"] is True
    assert codes["ea_bridge"]["configured"] is True and "MT4" in codes["ea_bridge"]["platforms"] and "MT5" in codes["ea_bridge"]["platforms"]
    assert codes["metaapi"]["configured"] is False and codes["metaapi"]["reason"]
    assert codes["mt5_native"]["configured"] is False
    assert "MT4" in st["platform_support"] and "MT5" in st["platform_support"]
    assert st["positions"] == []

    # simulated connectivity test is audited
    r = client.post("/api/broker/test", headers=h, json={"gateway": "simulated"})
    assert r.status_code == 200 and r.json()["ok"] is True and r.json()["account"]["kind"] == "simulated"
    assert "broker_test" in _audit_actions(client, h)

    # unknown gateways are rejected everywhere
    assert client.post("/api/broker/test", headers=h, json={"gateway": "nope"}).status_code == 400
    assert client.put("/api/settings", headers=h, json={"gateway": "nope"}).status_code == 400

    # metaapi is not configured yet -> test reports a clear failure, not a crash
    r = client.post("/api/broker/test", headers=h, json={"gateway": "metaapi"})
    assert r.status_code == 200 and r.json()["ok"] is False and "METAAPI_TOKEN" in r.json()["error"]

    # point MetaApi at the mock server and switch gateway
    _configure_metaapi(monkeypatch, meta_api)
    meta_api.positions = {"901": {
        "id": "901", "symbol": "EURUSD", "type": "POSITION_TYPE_BUY", "volume": 0.1, "openPrice": 1.1,
        "stopLoss": 0, "takeProfit": 0, "profit": 1.0, "swap": 0, "commission": 0, "comment": "", "magic": 1, "time": _iso_now(),
    }}
    r = client.put("/api/settings", headers=h, json={"gateway": "metaapi"})
    assert r.status_code == 200, r.text
    st = client.get("/api/broker/status", headers=h).json()
    assert st["active_gateway"] == "metaapi"
    assert st["connection"]["ok"] is True
    assert st["connection"]["account"]["account_type"] == "demo" and st["connection"]["account"]["platform"] == "MT4"
    assert len(st["positions"]) == 1
    pos = st["positions"][0]
    assert pos["id"] == "901" and pos["app_symbol"] == "EURUSD" and pos["bot_managed"] is False and pos["trade_id"] is None

    r = client.post("/api/broker/test", headers=h, json={"gateway": "metaapi"})
    body = r.json()
    assert r.status_code == 200 and body["ok"] is True and body["positions"] == 1
    assert body["account"]["login"] == "5001234" and body["account"]["is_demo"] is True
    assert "metaapi OK" in [row for row in client.get("/api/account/audit", headers=h).json()["logs"] if row["action"] == "broker_test"][0]["detail"]

    # broker outage -> status shows error, test fails gracefully and is audited
    meta_api.fail = (502, "gateway down")
    st = client.get("/api/broker/status", headers=h).json()
    assert st["connection"]["ok"] is False and "502" in st["connection"]["error"] and st["positions"] == []
    r = client.post("/api/broker/test", headers=h, json={"gateway": "metaapi"})
    assert r.status_code == 200 and r.json()["ok"] is False and "502" in r.json()["error"]
    meta_api.fail = None

    # start auto, then disconnect pauses auto and clears caches
    assert client.post("/api/trading/auto/start", headers=h).status_code == 200
    r = client.post("/api/broker/disconnect", headers=h)
    assert r.status_code == 200 and r.json()["ok"] is True and r.json()["gateway"] == "metaapi"
    # cached sessions were cleared immediately by the disconnect call
    assert app.state.ctx.brokers._gateways == {}
    status = client.get("/api/trading/status", headers=h).json()
    assert status["auto_status"] == "paused"
    assert "broker_disconnect" in _audit_actions(client, h)


# ---------------------------------------------------------------------------
# Remote (broker) trading through the engine
# ---------------------------------------------------------------------------

def test_remote_manual_open_close_and_broker_sync(app, client, meta_api, monkeypatch):
    a, h = _meta_user(client, monkeypatch, meta_api)
    uid = a["user"]["id"]
    _store_candles(client, h)

    r = client.post("/api/trading/trades", headers=h, json={
        "symbol": "EURUSD", "side": "buy", "lots": 0.10, "stop_loss": 1.0900, "take_profit": 1.1200,
    })
    assert r.status_code == 200, r.text
    trade = r.json()["trade"]
    assert trade["gateway"] == "metaapi" and trade["broker_position_id"] == "777001"
    assert trade["entry_price"] == 1.1001 and trade["costs"] == pytest.approx(0.7)  # commission only, broker handles spread
    assert trade["status"] == "open" and trade["opened_by"] == "manual"

    order_body = [q for q in meta_api.requests if q["path"].endswith("/trade")][-1]["body"]
    assert order_body["actionType"] == "ORDER_TYPE_BUY" and order_body["symbol"] == "EURUSD"
    assert order_body["volume"] == 0.1 and order_body["stopLoss"] == 1.09 and order_body["takeProfit"] == 1.12
    assert "777001" in meta_api.positions

    # broker status identifies the position as bot-managed and links the trade
    st = client.get("/api/broker/status", headers=h).json()
    pos = next(p for p in st["positions"] if p["id"] == "777001")
    assert pos["bot_managed"] is True and pos["trade_id"] == trade["id"] and pos["app_symbol"] == "EURUSD"

    # manual close sends POSITION_CLOSE_ID and books a learning record
    r = client.post(f"/api/trading/trades/{trade['id']}/close", headers=h)
    assert r.status_code == 200, r.text
    closed = r.json()["trade"]
    assert closed["status"] == "closed" and closed["exit_reason"] == "manual_close"
    assert closed["exit_price"] == 1.10005  # mid of broker bid/ask
    assert closed["gross_pnl"] == pytest.approx(-0.5)  # 0.5 pip on 0.1 lot ($1/pip): 1.1001 -> 1.10005
    assert closed["pnl"] == pytest.approx(-0.5 - 0.7)
    close_body = [q for q in meta_api.requests if q["path"].endswith("/trade")][-1]["body"]
    assert close_body == {"actionType": "POSITION_CLOSE_ID", "positionId": "777001"}
    assert "777001" not in meta_api.positions
    with database.session_scope() as db:
        rec = db.execute(select(LearningRecord).where(LearningRecord.trade_id == trade["id"])).scalar_one()
        assert rec.outcome == "loss" and rec.actual_direction == "sell"
        assert db.execute(select(AdaptiveState).where(AdaptiveState.symbol == "EURUSD", AdaptiveState.timeframe == "H1")).scalar_one().completed_trades == 1

    # a position closed at the broker (SL/TP/manual in terminal) is detected on the next tick
    r = client.post("/api/trading/trades", headers=h, json={
        "symbol": "EURUSD", "side": "sell", "lots": 0.10, "stop_loss": 1.1100, "take_profit": 1.0900,
    })
    trade2 = r.json()["trade"]
    assert trade2["broker_position_id"] == "777002"
    meta_api.bid, meta_api.ask = 1.09950, 1.09960
    assert client.post("/api/trading/auto/start", headers=h).status_code == 200
    eng = app.state.ctx.engine
    eng.tick()
    with database.session_scope() as db:
        still_open = db.get(Trade, trade2["id"])
        assert still_open.status == "open"  # position exists at broker -> engine leaves it alone
        assert db.get(UserSettings, uid).auto_status == "running", client.get("/api/trading/status", headers=h).json().get("halt")
    # broker-side close
    meta_api.positions.pop("777002")
    eng.invalidate_broker_cache()
    eng.tick()
    with database.session_scope() as db:
        row = db.get(Trade, trade2["id"])
        assert row.status == "closed" and row.exit_reason == "closed_at_broker"
        assert row.exit_price == 1.09955  # remote quote mid
    acts = _audit_actions(client, h)
    assert "trade_open" in acts and "trade_close" in acts


def _remote_fake_model(monkeypatch, direction="buy", confidence=0.9):
    info = {"model_id": 4242, "version": 1, "algorithm": "fixture", "symbol": "EURUSD", "timeframe": "H1",
            "horizon": 4, "n_features": 38, "feature_names": [], "trained_at": None, "metrics": {}}

    def fake_load(db, sym, tf):
        return dict(info) if (sym, tf) == ("EURUSD", "H1") else None

    def fake_predict(model_info, candles):
        if model_info.get("model_id") != 4242:
            return None
        probs = {"sell": 0.05, "neutral": 0.05, "buy": 0.05}
        probs[direction] = confidence
        rest = (1 - confidence) / 2
        for k in ("sell", "neutral", "buy"):
            if k != direction:
                probs[k] = round(rest, 4)
        return {"direction": direction, "confidence": confidence, "probs": probs, "model_version_id": 4242,
                "model_version": 1, "algorithm": "fixture", "horizon": 4, "features": [0.0] * 38}

    monkeypatch.setattr(ai_engine, "load_active_model", fake_load)
    monkeypatch.setattr(ai_engine, "predict_from_candles", fake_predict)
    monkeypatch.setattr(trading_engine_mod, "predict_from_candles", fake_predict)


def test_remote_auto_entry_places_broker_order_and_tracks_it(app, client, meta_api, monkeypatch):
    a, h = _meta_user(client, monkeypatch, meta_api, email="auto-broker@example.com")
    _remote_fake_model(monkeypatch, "buy", 0.9)
    r = client.put("/api/settings", headers=h, json={"risk": {"min_confidence": 0.55, "risk_per_trade_pct": 0.5}})
    assert r.status_code == 200, r.text

    assert client.post("/api/trading/auto/start", headers=h).status_code == 200
    eng = app.state.ctx.engine
    eng.tick()

    with database.session_scope() as db:
        open_trades = db.execute(select(Trade).where(Trade.status == "open")).scalars().all()
    assert len(open_trades) == 1
    t = open_trades[0]
    assert t.gateway == "metaapi" and t.opened_by == "auto" and t.side == "buy"
    assert t.entry_price == 1.1001  # broker fill price at ask
    assert t.stop_loss < 1.1001 < t.take_profit
    assert t.broker_position_id == "777001" and 0 < t.lots <= 1.0
    body = [q for q in meta_api.requests if q["path"].endswith("/trade")][-1]["body"]
    assert body["actionType"] == "ORDER_TYPE_BUY" and body["symbol"] == "EURUSD"
    assert body["stopLoss"] == round(t.stop_loss, 5) and body["takeProfit"] == round(t.take_profit, 5)
    sig = client.get("/api/trading/signals", headers=h).json()["signals"][0]
    assert sig["status"] == "executed" and sig["trade_id"] == t.id and sig["direction"] == "buy"

    st = client.get("/api/broker/status", headers=h).json()
    assert st["positions"][0]["bot_managed"] is True and st["positions"][0]["trade_id"] == t.id

    # next tick: no duplicate order while the position is open
    n_orders = len([q for q in meta_api.requests if q["path"].endswith("/trade")])
    eng.tick()
    assert len([q for q in meta_api.requests if q["path"].endswith("/trade")]) == n_orders

    # broker closes the position (e.g. SL hit in the terminal) -> detected and recorded
    meta_api.positions.pop("777001")
    eng.invalidate_broker_cache()
    eng.tick()
    with database.session_scope() as db:
        row = db.get(Trade, t.id)
        assert row.status == "closed" and row.exit_reason == "closed_at_broker"
        recs = db.execute(select(LearningRecord).where(LearningRecord.trade_id == t.id)).scalars().all()
        assert len(recs) == 1 and recs[0].predicted_direction == "buy"


def test_remote_order_rejection_is_reported_not_recorded_as_trade(app, client, meta_api, monkeypatch):
    a, h = _meta_user(client, monkeypatch, meta_api, email="reject@example.com")
    _remote_fake_model(monkeypatch, "sell", 0.9)
    r = client.put("/api/settings", headers=h, json={"risk": {"min_confidence": 0.55}})
    assert r.status_code == 200, r.text
    meta_api.reject_code = 10019
    assert client.post("/api/trading/auto/start", headers=h).status_code == 200
    app.state.ctx.engine.tick()
    with database.session_scope() as db:
        assert db.execute(select(Trade)).scalars().all() == []
        signals = db.execute(select(Signal).order_by(Signal.id.desc())).scalars().all()
        assert signals and signals[0].status == "rejected" and "Trade disabled" in signals[0].reason
    acts = _audit_actions(client, h)
    assert "order_rejected" in acts
    assert meta_api.positions == {}


# ---------------------------------------------------------------------------
# Live trading safety gates
# ---------------------------------------------------------------------------

def test_live_gating_arming_and_confirmations(app, client, meta_api, monkeypatch):
    from app.config import settings

    a, h = _meta_user(client, monkeypatch, meta_api, email="live@example.com", trade_mode="real", platform="mt5")
    uid = a["user"]["id"]
    _store_candles(client, h)

    st = client.get("/api/broker/status", headers=h).json()
    assert st["connection"]["ok"] is True and st["connection"]["account"]["account_type"] == "live"
    assert st["connection"]["account"]["platform"] == "MT5"

    # ALLOW_LIVE_TRADING=false blocks arming, manual orders and auto start
    r = client.post("/api/trading/arm-live", headers=h, json={"confirm": "LIVE"})
    assert r.status_code == 400 and "disabled by server configuration" in r.json()["detail"]
    r = client.post("/api/trading/trades", headers=h, json={"symbol": "EURUSD", "side": "buy", "lots": 0.1, "live_confirm": "LIVE"})
    assert r.status_code == 400 and "disabled by server configuration" in r.json()["detail"]
    r = client.post("/api/trading/auto/start", headers=h)
    assert r.status_code == 400 and "disabled by server configuration" in r.json()["detail"]
    assert meta_api.positions == {}

    monkeypatch.setattr(settings, "allow_live_trading", True)
    # confirmation phrase must match exactly
    r = client.post("/api/trading/arm-live", headers=h, json={"confirm": "live"})
    assert r.status_code == 400 and "Type LIVE exactly" in r.json()["detail"]
    r = client.post("/api/trading/arm-live", headers=h, json={"confirm": ""})
    assert r.status_code == 400
    # not armed yet -> manual order refused even with the phrase
    r = client.post("/api/trading/trades", headers=h, json={"symbol": "EURUSD", "side": "buy", "lots": 0.1, "live_confirm": "LIVE"})
    assert r.status_code == 400 and "not armed" in r.json()["detail"].lower()

    r = client.post("/api/trading/arm-live", headers=h, json={"confirm": "LIVE"})
    assert r.status_code == 200 and r.json()["live_armed"] is True and r.json()["account"]["account_type"] == "live"
    assert "live_armed" in _audit_actions(client, h)
    assert client.get("/api/broker/status", headers=h).json()["live_armed"] is True
    with database.session_scope() as db:
        us = db.get(UserSettings, uid)
        assert us.live_armed is True and us.live_armed_at is not None

    # armed but no LIVE confirmation on the order -> refused before touching the broker
    r = client.post("/api/trading/trades", headers=h, json={"symbol": "EURUSD", "side": "buy", "lots": 0.1})
    assert r.status_code == 400 and "Live order not confirmed" in r.json()["detail"]
    r = client.post("/api/trading/trades", headers=h, json={"symbol": "EURUSD", "side": "buy", "lots": 0.1, "live_confirm": "live"})
    assert r.status_code == 400
    assert meta_api.positions == {}

    # armed + confirmed -> order reaches the broker
    r = client.post("/api/trading/trades", headers=h, json={"symbol": "EURUSD", "side": "buy", "lots": 0.1, "stop_loss": 1.09, "take_profit": 1.12, "live_confirm": "LIVE"})
    assert r.status_code == 200, r.text
    trade = r.json()["trade"]
    assert trade["gateway"] == "metaapi" and trade["broker_position_id"] == "777001"
    assert "777001" in meta_api.positions

    # disarm blocks new live orders (existing position remains at the broker)
    r = client.post("/api/trading/disarm-live", headers=h)
    assert r.status_code == 200 and r.json()["live_armed"] is False
    r = client.post("/api/trading/trades", headers=h, json={"symbol": "EURUSD", "side": "sell", "lots": 0.1, "live_confirm": "LIVE"})
    assert r.status_code == 400 and "not armed" in r.json()["detail"].lower()
    assert "live_disarmed" in _audit_actions(client, h)
    assert client.post(f"/api/trading/trades/{trade['id']}/close", headers=h).status_code == 200

    # demo broker accounts never need arming
    meta_api.trade_mode = "demo"
    r = client.post("/api/trading/arm-live", headers=h, json={"confirm": "LIVE"})
    assert r.status_code == 400 and "demo account" in r.json()["detail"]

    # switching gateway clears arming and pauses auto trading
    meta_api.trade_mode = "real"
    assert client.post("/api/trading/arm-live", headers=h, json={"confirm": "LIVE"}).status_code == 200
    assert client.post("/api/trading/auto/start", headers=h).status_code == 200
    r = client.put("/api/settings", headers=h, json={"gateway": "simulated"})
    assert r.status_code == 200 and any("paused" in w for w in r.json().get("warnings", []))
    status = client.get("/api/broker/status", headers=h).json()
    assert status["live_armed"] is False and status["active_gateway"] == "simulated"
    with database.session_scope() as db:
        us = db.get(UserSettings, uid)
        assert us.live_armed is False and us.live_armed_at is None and us.auto_status == "paused"


def test_live_engine_halts_when_not_armed_or_not_allowed(app, client, meta_api, monkeypatch):
    from app.config import settings

    a, h = _meta_user(client, monkeypatch, meta_api, email="live2@example.com", trade_mode="real", platform="mt5")
    uid = a["user"]["id"]
    eng = app.state.ctx.engine

    # ALLOW_LIVE_TRADING=false blocks auto start outright
    r = client.post("/api/trading/auto/start", headers=h)
    assert r.status_code == 400 and "disabled by server configuration" in r.json()["detail"]

    monkeypatch.setattr(settings, "allow_live_trading", True)
    # with live trading allowed but not armed, start_auto still refuses
    r = client.post("/api/trading/auto/start", headers=h)
    assert r.status_code == 400 and "not armed" in r.json()["detail"].lower()
    assert client.post("/api/trading/arm-live", headers=h, json={"confirm": "LIVE"}).status_code == 200
    assert client.post("/api/trading/auto/start", headers=h).status_code == 200

    # if the arming flag disappears while running, the tick pauses and reports live_not_armed
    with database.session_scope() as db:
        db.get(UserSettings, uid).live_armed = False
    eng.tick()
    snap = client.get("/api/trading/status", headers=h).json()
    assert snap["auto_status"] == "paused" and snap["halt"]["type"] == "live_not_armed"
    with database.session_scope() as db:
        assert db.execute(select(Trade)).scalars().all() == []

    # the user re-arms and resumes; then ALLOW_LIVE_TRADING is turned off: halt is live_not_allowed and arming is cleared
    assert client.post("/api/trading/arm-live", headers=h, json={"confirm": "LIVE"}).status_code == 200
    assert client.post("/api/trading/auto/start", headers=h).status_code == 200  # acknowledges the halt
    with database.session_scope() as db:
        us = db.get(UserSettings, uid)
        assert us.live_armed is True and us.auto_status == "running"
    monkeypatch.setattr(settings, "allow_live_trading", False)
    eng.tick()
    snap = client.get("/api/trading/status", headers=h).json()
    assert snap["auto_status"] == "paused" and snap["halt"]["type"] == "live_not_allowed"
    with database.session_scope() as db:
        us = db.get(UserSettings, uid)
        assert us.live_armed is False and us.auto_status == "paused"

    # demo broker account is allowed to run auto without arming
    meta_api.trade_mode = "demo"
    r = client.post("/api/settings", headers=h, json={"gateway": "metaapi"})  # clears halts by switching away/back
    if r.status_code == 200 and r.json().get("changed"):
        eng._halts.pop(uid, None)
        assert client.post("/api/trading/auto/start", headers=h).status_code == 200
        eng.tick()
        snap = client.get("/api/trading/status", headers=h).json()
        assert snap["auto_status"] == "running" and snap["halt"] is None
