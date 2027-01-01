"""Free MetaTrader 4/5 Expert Advisor bridge.

The user attaches the iBOT bridge EA (``frontend/public/ea/IBotBridge.mq4`` or
``.mq5``) in their own MetaTrader terminal on a Windows PC/VPS.  The EA polls
``POST /api/ea/poll`` with its bridge key and posts:

* account state (balance, equity, margin, demo/live flag, login, server ...)
* quotes for the broker symbols the backend asks for (``track``)
* open positions
* results of the commands the backend sent in the previous poll response

The backend answers each poll with queued commands (``open`` / ``close``).  All
session state lives in :class:`EABridgeHub` (in-process, thread safe).  The
pairing key itself is stored in the database (``EaBridgeKey``).

The EA is a transport only: every trading decision, risk check, live-trading
arming gate and audit trail stays on the backend, exactly like the other
broker gateways.
"""
from __future__ import annotations

import math
import threading
import time
import uuid
from datetime import datetime, timezone

from .gateways import (
    MAGIC,
    BrokerAccount,
    BrokerError,
    BrokerGateway,
    BrokerPosition,
    BrokerUnavailable,
    OrderResult,
)

STALE_AFTER = 8.0
QUOTE_TIMEOUT = 5.0
COMMAND_TIMEOUT = 15.0
TRACK_TTL = 600.0
MAX_TRACKED = 40
EA_VERSION = "1.0"


def _f(v, default: float = 0.0) -> float:
    try:
        f = float(v)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _i(v, default: int = 0) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _iso_wall(ts: float | None) -> str | None:
    if not ts:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _platform(value) -> str:
    s = str(value or "").strip().upper()
    if s in ("MT4", "MT5"):
        return s
    return ""


class _EAConnection:
    def __init__(self, user_id: int):
        self.user_id = user_id
        self.lock = threading.RLock()
        self.last_seen_mono: float = 0.0
        self.last_seen_wall: float = 0.0
        self.terminal_connected = False
        self.platform = ""
        self.ea_version = ""
        self.account: dict | None = None
        self.account_mono: float = 0.0
        self.quotes: dict[str, dict] = {}
        self.positions: list[dict] = []
        self.positions_mono: float = 0.0
        self.outgoing: list[dict] = []
        self.pending: dict[str, dict] = {}
        self.tracked: dict[str, float] = {}
        self.poll_count = 0
        self.connected_at_wall: float | None = None


class EABridgeHub:
    """In-memory state for all EA bridge sessions (one per user)."""

    def __init__(self) -> None:
        self._conns: dict[int, _EAConnection] = {}
        self._hub_lock = threading.Lock()

    # ---- internal helpers ------------------------------------------------
    def _conn(self, user_id: int) -> _EAConnection:
        with self._hub_lock:
            conn = self._conns.get(user_id)
            if conn is None:
                conn = _EAConnection(user_id)
                self._conns[user_id] = conn
            return conn

    @staticmethod
    def _connected(conn: _EAConnection | None) -> bool:
        if conn is None or not conn.terminal_connected:
            return False
        return (time.monotonic() - conn.last_seen_mono) <= STALE_AFTER

    def _offline_reason(self, user_id: int) -> str:
        conn = self._conns.get(user_id)
        if conn is None or conn.last_seen_mono <= 0:
            return (
                "EA bridge is not connected: no bridge EA has polled with your key yet. "
                "Open the Broker tab for the setup steps (attach the iBOT EA in MetaTrader)."
            )
        if not conn.terminal_connected:
            return (
                "EA bridge: the bridge EA is running but the MetaTrader terminal is not connected "
                "to a trade server (or AutoTrading is off)."
            )
        age = max(0.0, time.monotonic() - conn.last_seen_mono)
        return (
            f"EA bridge is not connected: last poll from the EA was {age:.0f}s ago. "
            "Check that MetaTrader is running with the iBOT EA attached and AutoTrading enabled."
        )

    @staticmethod
    def _fail_pending(conn: _EAConnection, reason: str) -> None:
        with conn.lock:
            slots = list(conn.pending.values())
            conn.pending.clear()
            conn.outgoing.clear()
        for slot in slots:
            slot["result"] = {"ok": False, "message": reason}
            slot["event"].set()

    # ---- lifecycle -------------------------------------------------------
    def drop_user(self, user_id: int, reason: str = "EA bridge session was cleared") -> None:
        with self._hub_lock:
            conn = self._conns.pop(user_id, None)
        if conn is not None:
            self._fail_pending(conn, reason)

    def clear_state(self) -> None:
        with self._hub_lock:
            conns = list(self._conns.values())
            self._conns.clear()
        for conn in conns:
            self._fail_pending(conn, "EA bridge session was cleared")

    # ---- EA -> backend ---------------------------------------------------
    def handle_poll(self, user_id: int, data: dict) -> dict:
        conn = self._conn(user_id)
        now_wall = time.time()
        now = time.monotonic()
        commands: list[dict] = []
        with conn.lock:
            conn.last_seen_mono = now
            conn.last_seen_wall = now_wall
            conn.poll_count += 1
            platform = _platform(data.get("platform"))
            if platform:
                conn.platform = platform
            version = str(data.get("ea_version") or "").strip()
            if version:
                conn.ea_version = version
            terminal_ok = bool(data.get("connected", True))
            if terminal_ok and not conn.terminal_connected:
                conn.connected_at_wall = now_wall
            conn.terminal_connected = terminal_ok
            account = data.get("account")
            if terminal_ok and isinstance(account, dict) and account:
                conn.account = dict(account)
                conn.account_mono = now
            if terminal_ok:
                for q in data.get("quotes") or []:
                    if not isinstance(q, dict):
                        continue
                    sym = str(q.get("symbol") or "").strip().upper()
                    bid, ask = _f(q.get("bid")), _f(q.get("ask"))
                    if not sym or bid <= 0 or ask <= 0:
                        continue
                    conn.quotes[sym] = {
                        "bid": bid,
                        "ask": ask,
                        "ts": _i(q.get("time")) or int(now_wall),
                        "mono": now,
                    }
                positions = data.get("positions")
                if isinstance(positions, list):
                    conn.positions = [dict(p) for p in positions if isinstance(p, dict)]
                    conn.positions_mono = now
            for r in data.get("results") or []:
                if not isinstance(r, dict):
                    continue
                slot = conn.pending.pop(str(r.get("id") or ""), None)
                if slot is not None:
                    slot["result"] = dict(r)
                    slot["event"].set()
            if terminal_ok:
                commands = conn.outgoing
                conn.outgoing = []
            tracked: list[str] = []
            for sym, ts in conn.tracked.items():
                if now - ts <= TRACK_TTL:
                    tracked.append(sym)
            for p in conn.positions:
                sym = str(p.get("symbol") or "").strip().upper()
                if sym and sym not in tracked:
                    tracked.append(sym)
            track = tracked[:MAX_TRACKED]
        return {
            "ok": True,
            "server": "iBOT FOREX AI EA bridge",
            "time": int(now_wall),
            "commands": commands,
            "track": track,
        }

    # ---- backend -> EA ---------------------------------------------------
    def submit_command(self, user_id: int, cmd: str, fields: dict, timeout: float = COMMAND_TIMEOUT) -> dict:
        conn = self._conns.get(user_id)
        if not self._connected(conn):
            raise BrokerUnavailable(self._offline_reason(user_id))
        cid = uuid.uuid4().hex[:12]
        slot = {"event": threading.Event(), "result": None}
        record = {"id": cid, "cmd": cmd, **fields}
        with conn.lock:
            if not self._connected(conn):
                raise BrokerUnavailable(self._offline_reason(user_id))
            conn.pending[cid] = slot
            conn.outgoing.append(record)
        if not slot["event"].wait(timeout):
            with conn.lock:
                conn.pending.pop(cid, None)
            raise BrokerError(
                f"The bridge EA did not confirm the {cmd} command within {timeout:.0f}s. "
                "Check MetaTrader: terminal connected, EA attached, AutoTrading enabled."
            )
        return slot["result"] or {"ok": False, "message": "No result returned by the EA"}

    # ---- state readers ---------------------------------------------------
    def account(self, user_id: int) -> BrokerAccount:
        conn = self._conns.get(user_id)
        if not self._connected(conn):
            raise BrokerUnavailable(self._offline_reason(user_id))
        with conn.lock:
            acct = dict(conn.account) if conn.account else None
            platform = conn.platform
            if acct is not None and conn.account_mono > 0 and (time.monotonic() - conn.account_mono) > STALE_AFTER:
                acct = None
        if acct is None:
            raise BrokerUnavailable(
                "EA bridge: the EA has not reported account information recently (is the terminal logged in?)."
            )
        is_demo = acct.get("is_demo")
        if is_demo is not None:
            is_demo = bool(is_demo)
        else:
            mode = str(acct.get("trade_mode") or "").lower()
            if mode in ("demo", "contest"):
                is_demo = True
            elif mode == "real":
                is_demo = False
            else:
                is_demo = None
        free_margin = acct.get("free_margin")
        margin_level = acct.get("margin_level")
        leverage = _i(acct.get("leverage"))
        return BrokerAccount(
            kind="ea_bridge",
            platform=platform or "MT4/MT5",
            login=str(acct.get("login") or ""),
            server=str(acct.get("server") or ""),
            broker=str(acct.get("company") or ""),
            is_demo=is_demo,
            balance=_f(acct.get("balance")),
            equity=_f(acct.get("equity")),
            free_margin=None if free_margin is None else _f(free_margin),
            currency=str(acct.get("currency") or "USD"),
            leverage=leverage if leverage > 0 else None,
            margin_level=None if margin_level is None else _f(margin_level),
            name=str(acct.get("name") or ""),
        )

    def positions(self, user_id: int) -> list[BrokerPosition]:
        conn = self._conns.get(user_id)
        if not self._connected(conn):
            raise BrokerUnavailable(self._offline_reason(user_id))
        with conn.lock:
            if (time.monotonic() - conn.positions_mono) > STALE_AFTER:
                raise BrokerUnavailable("EA bridge: no position snapshot received from the EA recently.")
            rows = [dict(r) for r in conn.positions]
        out: list[BrokerPosition] = []
        for r in rows:
            side = str(r.get("side") or "").strip().lower()
            if side not in ("buy", "sell"):
                continue
            ticket = r.get("ticket")
            if ticket is None or str(ticket) == "":
                continue
            sl, tp = r.get("sl"), r.get("tp")
            sl_f = _f(sl) if sl not in (None, "") else 0.0
            tp_f = _f(tp) if tp not in (None, "") else 0.0
            out.append(
                BrokerPosition(
                    id=str(ticket),
                    symbol=str(r.get("symbol") or "").strip(),
                    side=side,
                    lots=_f(r.get("volume")),
                    open_price=_f(r.get("open_price")),
                    stop_loss=sl_f if sl_f > 0 else None,
                    take_profit=tp_f if tp_f > 0 else None,
                    pnl=_f(r.get("profit")) + _f(r.get("swap")) + _f(r.get("commission")),
                    comment=str(r.get("comment") or ""),
                    magic=_i(r.get("magic")) if r.get("magic") is not None else None,
                    time=_i(r.get("time")) if r.get("time") is not None else None,
                )
            )
        return out

    def request_quote(self, user_id: int, symbol: str, timeout: float = QUOTE_TIMEOUT) -> dict:
        sym = str(symbol or "").strip().upper()
        if not sym:
            raise BrokerError("Empty broker symbol requested from the EA bridge.")
        conn = self._conns.get(user_id)
        if not self._connected(conn):
            raise BrokerUnavailable(self._offline_reason(user_id))
        t0 = time.monotonic()
        with conn.lock:
            conn.tracked[sym] = t0
            q = conn.quotes.get(sym)
            if q and q["mono"] >= t0 - 0.75 and q["bid"] > 0 and q["ask"] > 0:
                return self._quote_out(q, conn.platform)
        deadline = t0 + timeout
        while time.monotonic() < deadline:
            time.sleep(0.05)
            with conn.lock:
                q = conn.quotes.get(sym)
                if q and q["mono"] >= t0 and q["bid"] > 0 and q["ask"] > 0:
                    return self._quote_out(q, conn.platform)
                if not self._connected(conn):
                    break
        if not self._connected(conn):
            raise BrokerUnavailable(self._offline_reason(user_id))
        raise BrokerError(
            f"No quote for {sym} arrived from the bridge EA within {timeout:.0f}s. "
            "Make sure the symbol exists at your broker (Market Watch) and that the EA is polling."
        )

    @staticmethod
    def _quote_out(q: dict, platform: str) -> dict:
        return {
            "symbol": None,  # filled by the gateway with the requested broker symbol
            "bid": q["bid"],
            "ask": q["ask"],
            "ts": q["ts"],
            "source": f"{(platform or 'mt').lower()}_ea_bridge",
        }

    def snapshot(self, user_id: int) -> dict:
        conn = self._conns.get(user_id)
        if conn is None:
            return {
                "connected": False,
                "terminal_connected": False,
                "last_seen_at": None,
                "age_s": None,
                "platform": None,
                "ea_version": "",
                "poll_count": 0,
                "quotes": 0,
                "positions": 0,
                "pending": 0,
                "account": None,
                "tracked": [],
            }
        now = time.monotonic()
        with conn.lock:
            acct = dict(conn.account) if conn.account else None
            age = max(0.0, now - conn.last_seen_mono) if conn.last_seen_mono > 0 else None
            return {
                "connected": self._connected(conn),
                "terminal_connected": conn.terminal_connected,
                "last_seen_at": _iso_wall(conn.last_seen_wall or None),
                "age_s": round(age, 1) if age is not None else None,
                "platform": conn.platform or None,
                "ea_version": conn.ea_version,
                "poll_count": conn.poll_count,
                "quotes": len(conn.quotes),
                "positions": len(conn.positions),
                "pending": len(conn.pending),
                "account": acct,
                "tracked": sorted(s for s, ts in conn.tracked.items() if now - ts <= TRACK_TTL)[:MAX_TRACKED],
            }


class EABridgeGateway(BrokerGateway):
    """Per-user gateway backed by the bridge EA connected through :class:`EABridgeHub`."""

    kind = "ea_bridge"
    platform = "MT4/MT5"

    def __init__(self, hub: EABridgeHub, user_id: int):
        self.hub = hub
        self.user_id = int(user_id)

    @property
    def cache_key(self) -> str:
        return f"ea_bridge:{self.user_id}"

    def account_info(self) -> BrokerAccount:
        return self.hub.account(self.user_id)

    def get_quote(self, broker_symbol: str) -> dict:
        q = self.hub.request_quote(self.user_id, broker_symbol)
        q["symbol"] = broker_symbol
        return q

    def get_candles(self, broker_symbol: str, timeframe: str, count: int) -> list[dict]:
        raise BrokerError(
            "The EA bridge does not serve historical candles; market data and AI analysis "
            "use the server's market-data provider chain."
        )

    def positions(self) -> list[BrokerPosition]:
        return self.hub.positions(self.user_id)

    def place_order(self, broker_symbol: str, side: str, lots: float, sl: float | None, tp: float | None, comment: str = "") -> OrderResult:
        side = (side or "").strip().lower()
        if side not in ("buy", "sell"):
            raise BrokerError(f"Unsupported order side: {side}")
        fields = {
            "symbol": broker_symbol,
            "side": side,
            "volume": round(float(lots), 2),
            "sl": round(float(sl), 5) if sl else None,
            "tp": round(float(tp), 5) if tp else None,
            "comment": (comment or "")[:27],
            "magic": MAGIC,
        }
        res = self.hub.submit_command(self.user_id, "open", fields)
        ok = bool(res.get("ok"))
        pid = res.get("position_id")
        price = res.get("price")
        return OrderResult(
            ok=ok,
            position_id=str(pid) if pid not in (None, "") else None,
            price=_f(price) if price not in (None, "") else None,
            message=str(res.get("message") or ("Order executed by the EA" if ok else "The EA rejected the order")),
            raw=res,
        )

    def close_position(self, position_id: str, broker_symbol: str | None = None) -> OrderResult:
        fields: dict = {"position_id": str(position_id)}
        if broker_symbol:
            fields["symbol"] = broker_symbol
        res = self.hub.submit_command(self.user_id, "close", fields)
        ok = bool(res.get("ok"))
        pid = res.get("position_id")
        price = res.get("price")
        return OrderResult(
            ok=ok,
            position_id=str(pid) if pid not in (None, "") else str(position_id),
            price=_f(price) if price not in (None, "") else None,
            message=str(res.get("message") or ("Position closed by the EA" if ok else "The EA could not close the position")),
            raw=res,
        )
