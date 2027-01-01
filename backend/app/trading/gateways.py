"""Broker gateways.

* ``MetaApiGateway``    - MetaApi.cloud REST trading API; works with MT4 and MT5
                          accounts (demo and live) from any platform.
* ``MetaTrader5Gateway``- official ``MetaTrader5`` Python package; Windows only,
                          requires the MT5 terminal; MT5 accounts only.
* ``eabridge``          - free polling bridge Expert Advisor (see ``trading.ea_bridge``);
                          MT4 & MT5, requires the user's own MetaTrader terminal.
* The built-in simulated demo account is handled by ``trading.engine`` (DB backed).

Live-trading safety is enforced by the engine with ``ALLOW_LIVE_TRADING`` plus an
explicit per-user arming flag; gateways only execute what they are asked to.
"""
from __future__ import annotations

import importlib
import math
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import httpx

from ..config import settings
from ..symbols import TIMEFRAMES, resolve_symbol, resolve_timeframe

METAAPI_TF = {"M5": "5m", "M15": "15m", "H1": "1h", "H4": "4h", "D1": "1d"}
MT5_TF_ATTR = {"M5": "TIMEFRAME_M5", "M15": "TIMEFRAME_M15", "H1": "TIMEFRAME_H1", "H4": "TIMEFRAME_H4", "D1": "TIMEFRAME_D1"}
MAGIC = 260101


class BrokerError(RuntimeError):
    pass


class BrokerUnavailable(BrokerError):
    pass


@dataclass
class BrokerAccount:
    kind: str
    platform: str  # "MT4" | "MT5" | "MT4/MT5" | "SIM"
    login: str
    server: str
    broker: str
    is_demo: bool | None  # None = unknown -> engine treats as live
    balance: float
    equity: float
    free_margin: float | None
    currency: str
    leverage: int | None
    margin_level: float | None = None
    name: str = ""

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "platform": self.platform,
            "login": self.login,
            "server": self.server,
            "broker": self.broker,
            "is_demo": self.is_demo,
            "account_type": "demo" if self.is_demo else ("live" if self.is_demo is False else "unknown"),
            "balance": round(self.balance, 2),
            "equity": round(self.equity, 2),
            "free_margin": None if self.free_margin is None else round(self.free_margin, 2),
            "currency": self.currency,
            "leverage": self.leverage,
            "margin_level": None if self.margin_level is None else round(self.margin_level, 2),
            "name": self.name,
        }


@dataclass
class BrokerPosition:
    id: str
    symbol: str
    side: str  # buy|sell
    lots: float
    open_price: float
    stop_loss: float | None
    take_profit: float | None
    pnl: float
    comment: str = ""
    magic: int | None = None
    time: int | None = None

    def to_dict(self) -> dict:
        return {
            "id": self.id, "symbol": self.symbol, "side": self.side, "lots": self.lots,
            "open_price": self.open_price, "stop_loss": self.stop_loss, "take_profit": self.take_profit,
            "pnl": round(self.pnl, 2), "comment": self.comment, "magic": self.magic, "time": self.time,
        }


@dataclass
class OrderResult:
    ok: bool
    position_id: str | None = None
    price: float | None = None
    message: str = ""
    raw: dict = field(default_factory=dict)


class BrokerGateway(ABC):
    kind: str = "base"
    platform: str = "?"

    @abstractmethod
    def account_info(self) -> BrokerAccount: ...

    @abstractmethod
    def get_quote(self, broker_symbol: str) -> dict: ...

    @abstractmethod
    def get_candles(self, broker_symbol: str, timeframe: str, count: int) -> list[dict]: ...

    @abstractmethod
    def positions(self) -> list[BrokerPosition]: ...

    @abstractmethod
    def place_order(self, broker_symbol: str, side: str, lots: float, sl: float | None, tp: float | None, comment: str = "") -> OrderResult: ...

    @abstractmethod
    def close_position(self, position_id: str, broker_symbol: str | None = None) -> OrderResult: ...

    def close(self) -> None:
        pass


def _parse_ts(value: Any) -> int:
    if value is None:
        return int(time.time())
    if isinstance(value, (int, float)):
        return int(value / 1000) if value > 1e11 else int(value)
    if isinstance(value, str):
        try:
            return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
        except ValueError:
            try:
                return int(float(value))
            except ValueError:
                return int(time.time())
    return int(time.time())


def _num(v: Any, default: float = 0.0) -> float:
    try:
        f = float(v)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


class MetaApiGateway(BrokerGateway):
    """MetaApi.cloud REST trading API (MT4 & MT5, demo & live)."""

    kind = "metaapi"

    def __init__(self, token: str, account_id: str, base_url: str, platform: str | None = None, timeout: float = 20.0):
        if not token or not account_id:
            raise BrokerUnavailable("METAAPI_TOKEN and METAAPI_ACCOUNT_ID must be set in the environment")
        self.token = token
        self.account_id = account_id
        self.base_url = base_url.rstrip("/")
        self.platform = (platform or "MT4/MT5").upper()
        self.timeout = timeout
        self._client = httpx.Client(
            base_url=self.base_url,
            headers={"auth-token": token, "Content-Type": "application/json", "Accept": "application/json"},
            timeout=timeout,
        )

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            pass

    def _path(self, suffix: str) -> str:
        return f"/users/current/accounts/{self.account_id}{suffix}"

    def _request(self, method: str, path: str, **kwargs) -> Any:
        try:
            resp = self._client.request(method, self._path(path), **kwargs)
        except httpx.HTTPError as exc:
            raise BrokerUnavailable(f"MetaApi connection failed: {exc}") from exc
        if resp.status_code >= 400:
            msg = resp.text[:300]
            try:
                body = resp.json()
                msg = body.get("message") or body.get("error") or msg
            except ValueError:
                pass
            raise BrokerError(f"MetaApi HTTP {resp.status_code}: {msg}")
        if resp.status_code == 204 or not resp.content:
            return None
        try:
            return resp.json()
        except ValueError:
            return None

    def account_info(self) -> BrokerAccount:
        raw = self._request("GET", "/account-information") or {}
        tm = str(raw.get("tradeMode") or raw.get("accountType") or "").strip().lower()
        if tm in ("demo", "contest"):
            is_demo: bool | None = True
        elif tm in ("real", "live"):
            is_demo = False
        else:
            is_demo = None  # unknown -> treated as live by the engine
        plat = str(raw.get("platform") or "").lower()
        if "mt4" in plat:
            platform = "MT4"
        elif "mt5" in plat:
            platform = "MT5"
        else:
            platform = self.platform if self.platform != "MT4/MT5" else "MT4/MT5"
        self.platform = platform
        return BrokerAccount(
            kind="metaapi",
            platform=platform,
            login=str(raw.get("login") or ""),
            server=str(raw.get("server") or ""),
            broker=str(raw.get("broker") or ""),
            is_demo=is_demo,
            balance=_num(raw.get("balance")),
            equity=_num(raw.get("equity"), _num(raw.get("balance"))),
            free_margin=_num(raw["freeMargin"]) if raw.get("freeMargin") is not None else None,
            currency=str(raw.get("currency") or "USD"),
            leverage=int(_num(raw.get("leverage"))) or None,
            margin_level=_num(raw["marginLevel"]) if raw.get("marginLevel") is not None else None,
            name=str(raw.get("name") or ""),
        )

    def get_quote(self, broker_symbol: str) -> dict:
        raw = self._request("GET", f"/symbols/{broker_symbol}/current-price") or {}
        bid, ask = _num(raw.get("bid")), _num(raw.get("ask"))
        if bid <= 0 or ask <= 0:
            raise BrokerError(f"MetaApi returned no price for {broker_symbol}")
        source = f"broker_{self.platform.lower()}" if self.platform in ("MT4", "MT5") else "broker_metaapi"
        return {"bid": bid, "ask": ask, "ts": _parse_ts(raw.get("time")), "source": source}

    def get_candles(self, broker_symbol: str, timeframe: str, count: int) -> list[dict]:
        tf = resolve_timeframe(timeframe)
        api_tf = METAAPI_TF[tf]
        step = TIMEFRAMES[tf]["seconds"]
        wanted = max(10, min(int(count), 3000))
        start = int(time.time()) - (wanted + 20) * step
        rows: dict[int, dict] = {}
        for _ in range(4):
            params = {"startTime": datetime.fromtimestamp(start, tz=timezone.utc).isoformat().replace("+00:00", "Z"), "limit": 1000}
            raw = self._request("GET", f"/historical-market-data/symbols/{broker_symbol}/timeframes/{api_tf}/candles", params=params) or {}
            candles = raw.get("candles") if isinstance(raw, dict) else raw
            if not candles:
                break
            added = 0
            for c in candles:
                if isinstance(c, dict):
                    ts = _parse_ts(c.get("time"))
                    row = {"ts": ts, "open": _num(c.get("open")), "high": _num(c.get("high")), "low": _num(c.get("low")), "close": _num(c.get("close")), "volume": _num(c.get("tickVolume", c.get("volume")))}
                elif isinstance(c, (list, tuple)) and len(c) >= 5:
                    row = {"ts": _parse_ts(c[0]), "open": _num(c[1]), "high": _num(c[2]), "low": _num(c[3]), "close": _num(c[4]), "volume": _num(c[5]) if len(c) > 5 else 0.0}
                else:
                    continue
                if row["ts"] not in rows:
                    rows[row["ts"]] = row
                    added += 1
            if added == 0:
                break
            last_ts = max(rows)
            start = last_ts + step
            if len(rows) >= wanted or last_ts >= time.time() - step:
                break
        out = [rows[k] for k in sorted(rows)]
        return out[-wanted:] if len(out) > wanted else out

    def positions(self) -> list[BrokerPosition]:
        raw = self._request("GET", "/positions") or []
        if isinstance(raw, dict):
            raw = raw.get("positions") or []
        out = []
        for p in raw:
            ptype = str(p.get("type") or "").upper()
            side = "buy" if "BUY" in ptype else "sell"
            sl = _num(p.get("stopLoss"), 0.0)
            tp = _num(p.get("takeProfit"), 0.0)
            out.append(
                BrokerPosition(
                    id=str(p.get("id") or p.get("positionId") or ""),
                    symbol=str(p.get("symbol") or ""),
                    side=side,
                    lots=_num(p.get("volume")),
                    open_price=_num(p.get("openPrice")),
                    stop_loss=sl if sl > 0 else None,
                    take_profit=tp if tp > 0 else None,
                    pnl=_num(p.get("profit")) + _num(p.get("swap")) + _num(p.get("commission")),
                    comment=str(p.get("comment") or ""),
                    magic=int(_num(p.get("magic"), 0)) or None,
                    time=_parse_ts(p.get("time")) if p.get("time") is not None else None,
                )
            )
        return out

    def place_order(self, broker_symbol: str, side: str, lots: float, sl: float | None, tp: float | None, comment: str = "") -> OrderResult:
        body: dict[str, Any] = {
            "actionType": "ORDER_TYPE_BUY" if side == "buy" else "ORDER_TYPE_SELL",
            "symbol": broker_symbol,
            "volume": round(float(lots), 2),
            "comment": (comment or "iBOT")[:26],
        }
        if sl is not None:
            body["stopLoss"] = round(float(sl), 5)
        if tp is not None:
            body["takeProfit"] = round(float(tp), 5)
        try:
            res = self._request("POST", "/trade", json=body) or {}
        except BrokerError as exc:
            return OrderResult(ok=False, message=str(exc))
        code = res.get("numericCode")
        ok = code in (None, 0, 10009)
        return OrderResult(
            ok=ok,
            position_id=str(res.get("positionId") or res.get("orderId")) if res.get("positionId") or res.get("orderId") else None,
            price=_num(res["price"]) if res.get("price") is not None else None,
            message=str(res.get("message") or res.get("stringCode") or ("order accepted" if ok else "order rejected")),
            raw={k: res.get(k) for k in ("orderId", "positionId", "stringCode", "numericCode", "message") if k in res},
        )

    def close_position(self, position_id: str, broker_symbol: str | None = None) -> OrderResult:
        body = {"actionType": "POSITION_CLOSE_ID", "positionId": str(position_id)}
        try:
            res = self._request("POST", "/trade", json=body) or {}
        except BrokerError as exc:
            return OrderResult(ok=False, message=str(exc))
        code = res.get("numericCode")
        ok = code in (None, 0, 10009)
        return OrderResult(ok=ok, position_id=str(position_id), message=str(res.get("message") or res.get("stringCode") or ("close accepted" if ok else "close rejected")), raw=res if isinstance(res, dict) else {})


class MetaTrader5Gateway(BrokerGateway):
    """Native MT5 terminal gateway (Windows only, ``pip install MetaTrader5``)."""

    kind = "mt5_native"
    platform = "MT5"

    def __init__(self, login: int, password: str, server: str, path: str = ""):
        try:
            self.mt5 = importlib.import_module("MetaTrader5")
        except Exception as exc:  # pragma: no cover - platform dependent
            raise BrokerUnavailable(
                "The MetaTrader5 Python package is not installed. It requires Windows with the MT5 terminal "
                "(pip install MetaTrader5). On any other platform use the MetaApi gateway for MT4/MT5."
            ) from exc
        kwargs: dict[str, Any] = {"login": int(login), "password": password, "server": server, "timeout": 20000}
        if path:
            kwargs["path"] = path
        if not self.mt5.initialize(**kwargs):
            raise BrokerUnavailable(f"MetaTrader5 initialize failed: {self.mt5.last_error()}")

    def close(self) -> None:
        try:
            self.mt5.shutdown()
        except Exception:
            pass

    def account_info(self) -> BrokerAccount:
        info = self.mt5.account_info()
        if info is None:
            raise BrokerUnavailable(f"MetaTrader5 account_info failed: {self.mt5.last_error()}")
        d = info._asdict()
        trade_mode = d.get("trade_mode")
        is_demo = None
        if trade_mode == getattr(self.mt5, "ACCOUNT_TRADE_MODE_DEMO", 0) or trade_mode == getattr(self.mt5, "ACCOUNT_TRADE_MODE_CONTEST", 1):
            is_demo = True
        elif trade_mode == getattr(self.mt5, "ACCOUNT_TRADE_MODE_REAL", 2):
            is_demo = False
        return BrokerAccount(
            kind="mt5_native",
            platform="MT5",
            login=str(d.get("login") or ""),
            server=str(d.get("server") or ""),
            broker=str(d.get("company") or ""),
            is_demo=is_demo,
            balance=_num(d.get("balance")),
            equity=_num(d.get("equity")),
            free_margin=_num(d.get("margin_free")),
            currency=str(d.get("currency") or "USD"),
            leverage=int(_num(d.get("leverage"))) or None,
            margin_level=_num(d.get("margin_level")) if d.get("margin_level") is not None else None,
            name=str(d.get("name") or ""),
        )

    def get_quote(self, broker_symbol: str) -> dict:
        tick = self.mt5.symbol_info_tick(broker_symbol)
        if tick is None:
            if not self.mt5.symbol_select(broker_symbol, True):
                raise BrokerError(f"Symbol {broker_symbol} is not available in the MT5 terminal")
            tick = self.mt5.symbol_info_tick(broker_symbol)
        if tick is None:
            raise BrokerError(f"No tick for {broker_symbol}")
        return {"bid": float(tick.bid), "ask": float(tick.ask), "ts": int(tick.time), "source": "broker_mt5"}

    def get_candles(self, broker_symbol: str, timeframe: str, count: int) -> list[dict]:
        tf = resolve_timeframe(timeframe)
        self.mt5.symbol_select(broker_symbol, True)
        rates = self.mt5.copy_rates_from_pos(broker_symbol, getattr(self.mt5, MT5_TF_ATTR[tf]), 0, int(count))
        if rates is None:
            raise BrokerError(f"No candles for {broker_symbol}: {self.mt5.last_error()}")
        rows = [
            {"ts": int(r[0]), "open": float(r[1]), "high": float(r[2]), "low": float(r[3]), "close": float(r[4]), "volume": float(r[5])}
            for r in rates
        ]
        return rows[:-1] if rows else rows  # drop the forming bar

    def positions(self) -> list[BrokerPosition]:
        raw = self.mt5.positions_get() or ()
        out = []
        for p in raw:
            d = p._asdict()
            out.append(
                BrokerPosition(
                    id=str(d.get("ticket")),
                    symbol=str(d.get("symbol")),
                    side="buy" if int(d.get("type", 0)) == getattr(self.mt5, "POSITION_TYPE_BUY", 0) else "sell",
                    lots=float(d.get("volume", 0.0)),
                    open_price=float(d.get("price_open", 0.0)),
                    stop_loss=float(d["sl"]) if d.get("sl") else None,
                    take_profit=float(d["tp"]) if d.get("tp") else None,
                    pnl=float(d.get("profit", 0.0)) + float(d.get("swap", 0.0)),
                    comment=str(d.get("comment") or ""),
                    magic=int(d.get("magic", 0)) or None,
                    time=int(d["time"]) if d.get("time") else None,
                )
            )
        return out

    def _filling(self, broker_symbol: str) -> int:
        info = self.mt5.symbol_info(broker_symbol)
        mode = int(getattr(info, "filling_mode", 0) or 0) if info is not None else 0
        flags = getattr(self.mt5, "SYMBOL_FILLING_FOK", 1), getattr(self.mt5, "SYMBOL_FILLING_IOC", 2)
        if mode & flags[0]:
            return getattr(self.mt5, "ORDER_FILLING_FOK", 0)
        if mode & flags[1]:
            return getattr(self.mt5, "ORDER_FILLING_IOC", 1)
        return getattr(self.mt5, "ORDER_FILLING_RETURN", 2)

    def _send(self, request: dict) -> OrderResult:
        result = self.mt5.order_send(request)
        if result is None:
            return OrderResult(ok=False, message=f"order_send failed: {self.mt5.last_error()}")
        d = result._asdict()
        ok = int(d.get("retcode", 0)) == getattr(self.mt5, "TRADE_RETCODE_DONE", 10009)
        return OrderResult(
            ok=ok,
            position_id=str(d.get("position") or d.get("order") or "") or None,
            price=_num(d.get("price")) or None,
            message=str(d.get("comment") or f"retcode {d.get('retcode')}"),
            raw={k: d.get(k) for k in ("retcode", "order", "deal", "position", "price", "comment") if k in d},
        )

    def place_order(self, broker_symbol: str, side: str, lots: float, sl: float | None, tp: float | None, comment: str = "") -> OrderResult:
        tick = self.mt5.symbol_info_tick(broker_symbol)
        if tick is None:
            return OrderResult(ok=False, message=f"No tick for {broker_symbol}")
        info = self.mt5.symbol_info(broker_symbol)
        digits = int(getattr(info, "digits", 5)) if info is not None else 5
        req: dict[str, Any] = {
            "action": getattr(self.mt5, "TRADE_ACTION_DEAL", 1),
            "symbol": broker_symbol,
            "volume": round(float(lots), 2),
            "type": getattr(self.mt5, "ORDER_TYPE_BUY", 0) if side == "buy" else getattr(self.mt5, "ORDER_TYPE_SELL", 1),
            "price": float(tick.ask if side == "buy" else tick.bid),
            "deviation": 20,
            "magic": MAGIC,
            "comment": (comment or "iBOT")[:26],
            "type_time": getattr(self.mt5, "ORDER_TIME_GTC", 0),
            "type_filling": self._filling(broker_symbol),
        }
        if sl is not None:
            req["sl"] = round(float(sl), digits)
        if tp is not None:
            req["tp"] = round(float(tp), digits)
        return self._send(req)

    def close_position(self, position_id: str, broker_symbol: str | None = None) -> OrderResult:
        found = self.mt5.positions_get(ticket=int(position_id)) if str(position_id).lstrip("-").isdigit() else None
        if not found:
            return OrderResult(ok=False, message=f"Position {position_id} not found")
        pos = found[0]
        d = pos._asdict()
        tick = self.mt5.symbol_info_tick(d["symbol"])
        if tick is None:
            return OrderResult(ok=False, message=f"No tick for {d['symbol']}")
        is_buy = int(d.get("type", 0)) == getattr(self.mt5, "POSITION_TYPE_BUY", 0)
        info = self.mt5.symbol_info(d["symbol"])
        digits = int(getattr(info, "digits", 5)) if info is not None else 5
        req: dict[str, Any] = {
            "action": getattr(self.mt5, "TRADE_ACTION_DEAL", 1),
            "symbol": d["symbol"],
            "volume": float(d["volume"]),
            "type": getattr(self.mt5, "ORDER_TYPE_SELL", 1) if is_buy else getattr(self.mt5, "ORDER_TYPE_BUY", 0),
            "position": int(d["ticket"]),
            "price": round(float(tick.bid if is_buy else tick.ask), digits),
            "deviation": 20,
            "magic": MAGIC,
            "comment": "iBOT close",
            "type_time": getattr(self.mt5, "ORDER_TIME_GTC", 0),
            "type_filling": self._filling(d["symbol"]),
        }
        return self._send(req)


class BrokerManager:
    """Creates and caches gateway instances from environment configuration."""

    def __init__(self):
        from .ea_bridge import EABridgeHub

        self.ea = EABridgeHub()
        self._gateways: dict[str, BrokerGateway] = {}
        self._lock = threading.Lock()

    def invalidate(self, kind: str | None = None) -> None:
        with self._lock:
            kinds = [kind] if kind else list(self._gateways)
            for k in kinds:
                gw = self._gateways.pop(k, None)
                if gw is not None:
                    try:
                        gw.close()
                    except Exception:
                        pass
        if kind in (None, "ea_bridge"):
            self.ea.clear_state()

    def configured_kinds(self) -> dict:
        return {
            "simulated": {"configured": settings.allow_simulated_trading, "reason": "" if settings.allow_simulated_trading else "Simulated trading disabled by configuration"},
            "metaapi": {
                "configured": bool(settings.metaapi_token and settings.metaapi_account_id),
                "reason": "" if (settings.metaapi_token and settings.metaapi_account_id) else "Set METAAPI_TOKEN and METAAPI_ACCOUNT_ID in .env to enable MT4/MT5 access via MetaApi",
            },
            "mt5_native": {
                "configured": bool(settings.mt5_login and settings.mt5_server),
                "reason": "" if (settings.mt5_login and settings.mt5_server) else "Set MT5_LOGIN, MT5_PASSWORD, MT5_SERVER in .env (Windows + MT5 terminal only)",
            },
            "ea_bridge": {
                "configured": True,
                "reason": "",
            },
        }

    def get(self, kind: str, user_id: int | None = None) -> BrokerGateway:
        if kind == "simulated":
            raise BrokerError("The simulated account is handled by the trading engine")
        if kind == "ea_bridge":
            if user_id is None:
                raise BrokerError("The EA bridge gateway requires an authenticated user context")
            from .ea_bridge import EABridgeGateway

            return EABridgeGateway(self.ea, user_id)
        with self._lock:
            gw = self._gateways.get(kind)
            if gw is not None:
                return gw
            if kind == "metaapi":
                gw = MetaApiGateway(settings.metaapi_token, settings.metaapi_account_id, settings.metaapi_base_url)
            elif kind == "mt5_native":
                gw = MetaTrader5Gateway(settings.mt5_login, settings.mt5_password, settings.mt5_server, settings.mt5_path)
            else:
                raise BrokerError(f"Unknown gateway: {kind}")
            self._gateways[kind] = gw
            return gw


def broker_symbol(code: str, prefix: str = "", suffix: str = "") -> str:
    return f"{prefix}{resolve_symbol(code).code}{suffix}"


def map_broker_symbol(sym: str, prefix: str = "", suffix: str = "") -> str | None:
    """Map a broker symbol name back to an app symbol (used to identify bot trades)."""
    s = sym.strip().upper()
    if prefix and s.startswith(prefix.upper()):
        s = s[len(prefix):]
    if suffix and s.endswith(suffix.upper()):
        s = s[: -len(suffix)]
    s = s.replace(".", "").replace("_", "").replace("-", "").replace("#", "")
    for code in ("EURUSD", "GBPUSD", "USDJPY", "USDCHF", "AUDUSD", "USDCAD", "NZDUSD", "XAUUSD"):
        if s == code or s.startswith(code):
            return code
    return None
