"""Trading engine: simulated demo account, remote MT4/MT5 execution, risk
protection, auto trading loop, adaptive retraining scheduler."""
from __future__ import annotations

import asyncio
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import database
from ..ai import analysis as ai_analysis
from ..ai import engine as ai_engine
from ..ai.engine import predict_from_candles
from ..config import settings
from ..market.service import MarketService, load_candles, load_candle_source
from ..models import (
    AdaptiveState,
    AuditLog,
    LearningRecord,
    ModelVersion,
    Prediction,
    Signal,
    SimAccount,
    Trade,
    TrainingRun,
    User,
    UserSettings,
)
from ..symbols import (
    DEFAULT_SYMBOLS,
    DEFAULT_TIMEFRAME,
    SYMBOLS,
    TIMEFRAMES,
    commission_usd,
    pip_value_per_lot_usd,
    position_pnl_usd,
    quote_to_usd,
    resolve_symbol,
    resolve_timeframe,
    spread_cost_usd,
)
from ..util import iso, json_safe, utcnow
from .gateways import BrokerError, BrokerGateway, BrokerManager, BrokerUnavailable, broker_symbol, map_broker_symbol
from .risk import RiskConfig, compute_lots, currency_exposure, exposure_violation, stop_levels

LIVE_CONFIRM_PHRASE = "LIVE"


class TradingError(ValueError):
    pass


# ---------------------------------------------------------------------------
# user state helpers
# ---------------------------------------------------------------------------
def ensure_settings(db: Session, user: User) -> UserSettings:
    us = db.get(UserSettings, user.id)
    if us is None:
        us = UserSettings(
            user_id=user.id,
            pairs=list(DEFAULT_SYMBOLS),
            timeframe=DEFAULT_TIMEFRAME,
            strategy=ai_analysis.DEFAULT_STRATEGY,
            model_algorithm=ai_engine.DEFAULT_ALGORITHM,
            risk=RiskConfig().to_dict(),
            auto_status="stopped",
            gateway="simulated",
            symbol_prefix="",
            symbol_suffix="",
            live_armed=False,
            notifications={"trade_open": True, "trade_close": True, "signal": True, "risk_halt": True, "training": True},
        )
        db.add(us)
        db.flush()
    if not us.pairs:
        us.pairs = list(DEFAULT_SYMBOLS)
    if us.risk is None or not isinstance(us.risk, dict):
        us.risk = RiskConfig().to_dict()
    return us


def ensure_account(db: Session, user_id: int) -> SimAccount:
    acc = db.get(SimAccount, user_id)
    if acc is None:
        bal = float(settings.default_demo_balance)
        acc = SimAccount(
            user_id=user_id,
            initial_balance=bal,
            balance=bal,
            peak_equity=bal,
            day_key=utcnow().strftime("%Y-%m-%d"),
            day_start_equity=bal,
            trades_closed=0,
        )
        db.add(acc)
        db.flush()
    return acc


def user_settings_dict(us: UserSettings) -> dict:
    risk = RiskConfig.from_dict(us.risk)
    return {
        "pairs": list(us.pairs or []),
        "timeframe": us.timeframe,
        "strategy": us.strategy,
        "model_algorithm": us.model_algorithm,
        "risk": risk.to_dict(),
        "auto_status": us.auto_status,
        "gateway": us.gateway,
        "symbol_prefix": us.symbol_prefix,
        "symbol_suffix": us.symbol_suffix,
        "live_armed": bool(us.live_armed),
        "live_armed_at": iso(us.live_armed_at),
        "notifications": dict(us.notifications or {}),
    }


def trade_dict(t: Trade, quote: dict | None = None, price_digits: int | None = None) -> dict:
    spec = SYMBOLS.get(t.symbol)
    unrealized = None
    if t.status == "open" and quote and spec:
        mid = quote.get("mid", quote.get("bid"))
        if mid:
            unrealized = position_pnl_usd(spec, t.side, t.lots, t.entry_price, mid) - (t.costs or 0.0)
    return {
        "id": t.id,
        "gateway": t.gateway,
        "broker_position_id": t.broker_position_id,
        "symbol": t.symbol,
        "side": t.side,
        "lots": t.lots,
        "entry_price": t.entry_price,
        "exit_price": t.exit_price,
        "stop_loss": t.stop_loss,
        "take_profit": t.take_profit,
        "entry_time": iso(t.entry_time),
        "exit_time": iso(t.exit_time),
        "status": t.status,
        "exit_reason": t.exit_reason,
        "costs": round(t.costs or 0.0, 4),
        "gross_pnl": round(t.gross_pnl or 0.0, 4),
        "pnl": round(t.pnl or 0.0, 4),
        "unrealized_pnl": None if unrealized is None else round(unrealized, 4),
        "ai_direction": t.ai_direction,
        "ai_confidence": t.ai_confidence,
        "model_version_id": t.model_version_id,
        "market_condition": t.market_condition,
        "opened_by": t.opened_by,
        "comment": t.comment,
        "data_source": t.data_source,
        "prediction_correct": t.prediction_correct,
    }


class TradingEngine:
    def __init__(self, market: MarketService, brokers: BrokerManager, hub=None):
        self.market = market
        self.brokers = brokers
        self.hub = hub
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._halts: dict[int, dict] = {}
        self._processed_bars: dict[tuple, float] = {}
        self._quote_ts: dict[str, float] = {}
        self._remote_quotes: dict[tuple[int, str], dict] = {}
        self._remote_stats: dict[int, dict] = {}
        self._broker_accounts: dict[str, tuple[float, object]] = {}
        self._broker_positions: dict[str, tuple[float, list]] = {}
        self._train_cooldowns: dict[tuple[str, str], float] = {}
        self._last_adaptive_tick = 0.0
        self._window_reset: dict[int, datetime] = {}
        self.adaptive_enabled = True
        self.last_tick_at: datetime | None = None
        self.last_error: str | None = None

    # ---- events --------------------------------------------------------
    def _emit(self, event: str, data: dict) -> None:
        if self.hub is not None:
            try:
                self.hub.publish(event, data)
            except Exception:
                pass

    def _audit(self, db: Session, user_id: int | None, action: str, detail: str) -> None:
        db.add(AuditLog(user_id=user_id, action=action, detail=detail[:2000]))

    # ---- lifecycle -----------------------------------------------------
    def start_background(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="ibot-trading-loop", daemon=True)
        self._thread.start()

    def stop_background(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:  # keep the loop alive
                self.last_error = f"{type(exc).__name__}: {exc}"
                traceback.print_exc()
            now = time.monotonic()
            if self.adaptive_enabled and now - self._last_adaptive_tick >= 15.0:
                self._last_adaptive_tick = now
                try:
                    self.adaptive_tick()
                except Exception as exc:
                    self.last_error = f"adaptive: {type(exc).__name__}: {exc}"
            self._stop.wait(min(2.0, settings.market_poll_seconds / 2))

    # ---- quotes --------------------------------------------------------
    def _policy(self, us: UserSettings) -> dict:
        return {
            "pairs": [p for p in (us.pairs or []) if p in SYMBOLS],
            "timeframe": resolve_timeframe(us.timeframe),
            "strategy": us.strategy if us.strategy in ai_analysis.STRATEGIES else ai_analysis.DEFAULT_STRATEGY,
            "risk": RiskConfig.from_dict(us.risk),
            "gateway": us.gateway,
            "prefix": us.symbol_prefix or "",
            "suffix": us.symbol_suffix or "",
        }

    @staticmethod
    def _gw_cache_key(gw: BrokerGateway) -> str:
        return str(getattr(gw, "cache_key", None) or gw.kind)

    def _remote_account(self, gw: BrokerGateway, refresh: bool = False):
        key = self._gw_cache_key(gw)
        cache = self._broker_accounts.get(key)
        now = time.monotonic()
        if cache is not None and not refresh and now - cache[0] < 8.0:
            return cache[1]
        acct = gw.account_info()
        self._broker_accounts[key] = (now, acct)
        return acct

    def _remote_positions(self, gw: BrokerGateway, refresh: bool = False):
        key = self._gw_cache_key(gw)
        cache = self._broker_positions.get(key)
        now = time.monotonic()
        if cache is not None and not refresh and now - cache[0] < 5.0:
            return cache[1]
        pos = gw.positions()
        self._broker_positions[key] = (now, pos)
        return pos

    def invalidate_broker_cache(self) -> None:
        self._broker_accounts.clear()
        self._broker_positions.clear()

    def _sim_quote(self, symbol: str, tf: str = "H1") -> dict | None:
        """Latest market quote for the simulated account; falls back to last stored candle."""
        q = self.market.cached_quote(symbol)
        if q is not None:
            age = time.time() - float(q.get("ts") or 0)
            source = str(q.get("source") or "")
            sim_time = source.startswith("sample_historical") or source.startswith("synthetic_simulated")
            # Delayed free data (Yahoo) can lag by minutes; sample/synthetic bars are evaluated in their own time frame.
            if sim_time or age < max(180.0, settings.market_poll_seconds * 6):
                q = dict(q)
                q["stale"] = False if sim_time else age > max(60.0, settings.market_poll_seconds * 2.5)
                return q
        spec = SYMBOLS[symbol]
        with database.session_scope() as db:
            rows = load_candles(db, symbol, tf, limit=1)
            src = load_candle_source(db, symbol, tf) or "unknown"
        if not rows:
            return None
        px = rows[-1]["close"]
        half = spec.spread_pips * spec.pip / 2.0
        return {
            "symbol": symbol, "bid": round(px - half, spec.digits), "ask": round(px + half, spec.digits),
            "mid": px, "ts": rows[-1]["ts"], "source": src, "delayed": True, "modeled_spread": True,
            "spread_pips": spec.spread_pips, "stale": True,
        }

    def _remote_quote(self, gw: BrokerGateway, uid: int, code: str, policy: dict) -> dict | None:
        spec = SYMBOLS[code]
        try:
            q = gw.get_quote(broker_symbol(code, policy["prefix"], policy["suffix"]))
        except BrokerError:
            return None
        bid, ask = float(q["bid"]), float(q["ask"])
        if bid <= 0 or ask <= 0:
            return None
        out = {
            "symbol": code, "bid": bid, "ask": ask, "mid": round((bid + ask) / 2.0, spec.digits + 1),
            "ts": int(q.get("ts") or time.time()), "source": q.get("source", "broker"),
            "delayed": False, "modeled_spread": False, "spread_pips": round((ask - bid) / spec.pip, 2),
        }
        self._remote_quotes[(uid, code)] = out
        return out

    def quote_for(self, uid: int, policy: dict, code: str, gw: BrokerGateway | None = None, refresh: bool = False) -> dict | None:
        if policy["gateway"] == "simulated":
            return self._sim_quote(code, policy["timeframe"])
        if gw is None:
            return self._remote_quotes.get((uid, code))
        if not refresh:
            cached = self._remote_quotes.get((uid, code))
            if cached and time.time() - float(cached.get("ts") or 0) < max(20.0, settings.market_poll_seconds * 2):
                return cached
        return self._remote_quote(gw, uid, code, policy)

    # ---- account snapshot ---------------------------------------------
    def _sim_equity(self, db: Session, acc: SimAccount, uid: int) -> tuple[float, list[Trade]]:
        open_trades = db.execute(select(Trade).where(Trade.user_id == uid, Trade.gateway == "simulated", Trade.status == "open")).scalars().all()
        unreal = 0.0
        for t in open_trades:
            q = self._sim_quote(t.symbol)
            spec = SYMBOLS.get(t.symbol)
            if q and spec:
                unreal += position_pnl_usd(spec, t.side, t.lots, t.entry_price, q["mid"]) - (t.costs or 0.0)
        return acc.balance + unreal, list(open_trades)

    def _equity_stats(self, db: Session, uid: int, policy: dict, gw_kind: str, acct, open_trades: list[Trade], now: datetime) -> dict:
        """Equity, peak, day start with day rollover. Persists sim account fields."""
        today = now.strftime("%Y-%m-%d")
        if gw_kind == "simulated":
            acc: SimAccount = acct
            equity, _ = self._sim_equity(db, acc, uid)
            if acc.day_key != today:
                acc.day_key = today
                acc.day_start_equity = equity
                if self._halts.get(uid, {}).get("type") == "daily_loss_limit":
                    self._halts.pop(uid, None)
            if equity > acc.peak_equity:
                acc.peak_equity = equity
            return {"balance": acc.balance, "equity": equity, "peak_equity": max(acc.peak_equity, equity), "day_start_equity": acc.day_start_equity, "day_key": today, "initial_balance": acc.initial_balance}
        stats = self._remote_stats.get(uid)
        equity = float(acct.equity)
        if stats is None or stats.get("day_key") != today:
            stats = {"day_key": today, "day_start_equity": equity, "peak_equity": equity}
        if equity > stats["peak_equity"]:
            stats["peak_equity"] = equity
        self._remote_stats[uid] = stats
        return {"balance": float(acct.balance), "equity": equity, "peak_equity": stats["peak_equity"], "day_start_equity": stats["day_start_equity"], "day_key": today, "initial_balance": None}

    def account_snapshot(self, db: Session, uid: int, us: UserSettings | None = None, refresh_broker: bool = False) -> dict:
        us = us or ensure_settings(db, db.get(User, uid))
        policy = self._policy(us)
        gw_kind = policy["gateway"]
        gw = None
        error = None
        if gw_kind == "simulated":
            acc = ensure_account(db, uid)
            equity, open_trades = self._sim_equity(db, acc, uid)
            stats = self._equity_stats(db, uid, policy, gw_kind, acc, open_trades, utcnow())
            info = {
                "kind": "simulated", "platform": "SIM", "login": f"demo-{uid}", "server": "iBOT internal simulator",
                "broker": "iBOT FOREX AI", "is_demo": True, "account_type": "demo", "balance": round(stats["balance"], 2),
                "equity": round(equity, 2), "free_margin": round(equity, 2), "currency": "USD", "leverage": None,
                "margin_level": None, "name": "Simulated demo account", "initial_balance": acc.initial_balance,
                "trades_closed": acc.trades_closed, "last_reset_at": iso(acc.last_reset_at),
            }
        else:
            try:
                gw = self.brokers.get(gw_kind, uid)
                acct = self._remote_account(gw, refresh=refresh_broker)
                info = acct.to_dict()
                info["initial_balance"] = None
                stats = self._equity_stats(db, uid, policy, gw_kind, acct, [], utcnow())
                info["free_margin"] = None if acct.free_margin is None else round(acct.free_margin, 2)
            except BrokerError as exc:
                error = str(exc)
                info = None
                stats = None
        floating = 0.0
        if info is not None and gw_kind == "simulated":
            floating = round(stats["equity"] - stats["balance"], 2)
        halt = self._halts.get(uid)
        return {
            "account": info,
            "error": error,
            "equity": round(stats["equity"], 2) if stats else None,
            "balance": round(stats["balance"], 2) if stats else None,
            "peak_equity": round(stats["peak_equity"], 2) if stats else None,
            "day_start_equity": round(stats["day_start_equity"], 2) if stats else None,
            "daily_pnl": round(stats["equity"] - stats["day_start_equity"], 2) if stats else None,
            "daily_pnl_pct": round((stats["equity"] - stats["day_start_equity"]) / stats["day_start_equity"] * 100, 2) if stats and stats["day_start_equity"] else None,
            "drawdown_pct": round((stats["peak_equity"] - stats["equity"]) / stats["peak_equity"] * 100, 2) if stats and stats["peak_equity"] else None,
            "floating_pnl": floating,
            "halt": halt,
            "auto_status": us.auto_status,
            "gateway": gw_kind,
            "live_armed": bool(us.live_armed),
        }

    # ---- main tick -----------------------------------------------------
    def _active_users(self) -> list[tuple[int, str, list[str], str]]:
        with database.session_scope() as db:
            rows = db.execute(select(UserSettings).where(UserSettings.auto_status.in_(["running", "paused"]))).scalars().all()
            return [(r.user_id, r.gateway, [p for p in (r.pairs or []) if p in SYMBOLS], resolve_timeframe(r.timeframe)) for r in rows]

    async def _market_sync(self, reqs: set[tuple[str, str]], quote_reqs: set[tuple[str, str]]) -> None:
        for symbol, tf in reqs:
            try:
                await self.market.get_candles(symbol, tf, limit=400)
            except Exception as exc:
                self.last_error = f"candles {symbol} {tf}: {exc}"
        for symbol, tf in quote_reqs:
            now = time.monotonic()
            if now - self._quote_ts.get(symbol, 0.0) < max(8.0, settings.market_poll_seconds * 0.8):
                continue
            try:
                await self.market.get_quote(symbol, tf)
                self._quote_ts[symbol] = time.monotonic()
            except Exception as exc:
                self.last_error = f"quote {symbol}: {exc}"

    async def _refresh_market_data(self, users: list[tuple[int, str, list[str], str]]) -> None:
        reqs: set[tuple[str, str]] = set()
        quote_reqs: set[tuple[str, str]] = set()
        for _uid, gw, pairs, tf in users:
            for s in pairs:
                reqs.add((s, tf))
                if gw == "simulated":
                    quote_reqs.add((s, tf))
        if reqs:
            await self._market_sync(reqs, quote_reqs)

    def tick(self) -> None:
        with self._lock:
            users = self._active_users()
            self.last_tick_at = utcnow()
            if not users:
                return
            try:
                asyncio.run(self._refresh_market_data(users))
            except Exception as exc:
                self.last_error = f"market sync: {exc}"
            for uid, _gw, _pairs, _tf in users:
                try:
                    self._process_user(uid)
                except Exception as exc:
                    self.last_error = f"user {uid}: {type(exc).__name__}: {exc}"
                    traceback.print_exc()

    def _process_user(self, uid: int) -> None:
        now = utcnow()
        with database.session_scope() as db:
            user = db.get(User, uid)
            if user is None:
                return
            us = ensure_settings(db, user)
            if us.auto_status not in ("running", "paused"):
                return
            policy = self._policy(us)
            gw_kind = policy["gateway"]
            gw: BrokerGateway | None = None
            acct = None
            broker_error = None
            if gw_kind == "simulated":
                if not settings.allow_simulated_trading:
                    self._halt(db, uid, us, "gateway_disabled", "Simulated trading is disabled in server settings.", None)
                    return
                acct = ensure_account(db, uid)
                open_trades = db.execute(select(Trade).where(Trade.user_id == uid, Trade.gateway == "simulated", Trade.status == "open")).scalars().all()
                positions = None
            else:
                try:
                    gw = self.brokers.get(gw_kind, uid)
                    acct = self._remote_account(gw)
                    positions = self._remote_positions(gw)
                except BrokerError as exc:
                    broker_error = str(exc)
                    open_trades = db.execute(select(Trade).where(Trade.user_id == uid, Trade.gateway == gw_kind, Trade.status == "open")).scalars().all()
                    positions = None
                if broker_error is None:
                    open_trades = db.execute(select(Trade).where(Trade.user_id == uid, Trade.gateway == gw_kind, Trade.status == "open")).scalars().all()
                    # keep remote quotes fresh for the user's symbols
                    for code in policy["pairs"]:
                        self._remote_quote(gw, uid, code, policy)
            if broker_error is not None:
                self._set_halt_runtime(uid, {"type": "broker_unavailable", "reason": broker_error[:300], "until": None, "since": iso(now)})
                self._emit("auto_status", {"user_id": uid, "auto_status": us.auto_status, "halt": self._halts.get(uid)})
                return
            stats = self._equity_stats(db, uid, policy, gw_kind, acct, open_trades, now)
            equity = stats["equity"]

            # ---- manage existing positions --------------------------------
            if gw_kind == "simulated":
                for trade in list(open_trades):
                    q = self._sim_quote(trade.symbol, policy["timeframe"])
                    if q is not None:
                        self._check_sim_exit(db, us, trade, q, risk=policy["risk"], now=now)
                open_trades = db.execute(select(Trade).where(Trade.user_id == uid, Trade.gateway == "simulated", Trade.status == "open")).scalars().all()
                stats = self._equity_stats(db, uid, policy, gw_kind, acct, open_trades, now)
                equity = stats["equity"]
            else:
                self._sync_remote_positions(db, us, policy, gw, positions or [], open_trades, now)
                open_trades = db.execute(select(Trade).where(Trade.user_id == uid, Trade.gateway == gw_kind, Trade.status == "open")).scalars().all()
                acct = self._remote_account(gw)
                stats = self._equity_stats(db, uid, policy, gw_kind, acct, open_trades, now)
                equity = stats["equity"]

            # ---- risk halts ------------------------------------------------
            halt = self._evaluate_halts(db, uid, us, policy, stats, open_trades, now)
            if halt is not None:
                return
            if us.auto_status != "running":
                return

            # ---- auto entries ---------------------------------------------
            for code in policy["pairs"]:
                try:
                    self._evaluate_symbol(db, uid, us, policy, gw, acct, open_trades, positions or [], code, equity, now)
                except TradingError as exc:
                    self._record_signal(db, uid, policy, code, direction="neutral", confidence=0.0, status="rejected", reason=str(exc), strategy=policy["strategy"])
                except Exception as exc:
                    self.last_error = f"eval {code}: {type(exc).__name__}: {exc}"
            # refresh stats for UI event
            stats2 = self._equity_stats(db, uid, policy, gw_kind, acct, open_trades, now)
            self._emit("account", {"user_id": uid, **{k: stats2[k] for k in ("balance", "equity", "peak_equity")}, "open_positions": len(open_trades)})

    # ---- halts ---------------------------------------------------------
    def _set_halt_runtime(self, uid: int, halt: dict) -> None:
        self._halts[uid] = halt

    def _halt(self, db: Session, uid: int, us: UserSettings, halt_type: str, reason: str, until: datetime | None) -> None:
        prev = self._halts.get(uid)
        self._halts[uid] = {"type": halt_type, "reason": reason, "until": iso(until), "since": iso(utcnow())}
        if us.auto_status == "running":
            us.auto_status = "paused"
            self._audit(db, uid, "auto_paused", f"{halt_type}: {reason}")
            db.commit()
            self._emit("auto_status", {"user_id": uid, "auto_status": "paused", "halt": self._halts[uid]})
            self._emit("risk_halt", {"user_id": uid, "type": halt_type, "reason": reason})
        elif prev is None or prev.get("type") != halt_type or prev.get("reason") != reason:
            db.commit()
            self._emit("auto_status", {"user_id": uid, "auto_status": us.auto_status, "halt": self._halts[uid]})

    def _evaluate_halts(self, db: Session, uid: int, us: UserSettings, policy: dict, stats: dict, open_trades: list[Trade], now: datetime) -> dict | None:
        risk: RiskConfig = policy["risk"]
        equity = stats["equity"]
        peak = stats["peak_equity"]
        day_start = stats["day_start_equity"]
        dd_pct = (peak - equity) / peak * 100.0 if peak > 0 else 0.0
        day_pnl_pct = (equity - day_start) / day_start * 100.0 if day_start > 0 else 0.0
        current = self._halts.get(uid)
        # live gating
        if policy["gateway"] != "simulated":
            try:
                acct = self._remote_account(self.brokers.get(policy["gateway"], uid))
            except BrokerError as exc:
                self._halt(db, uid, us, "broker_unavailable", str(exc), None)
                return self._halts[uid]
            is_live = acct.is_demo is not True
            if is_live:
                if not settings.allow_live_trading:
                    if us.live_armed:
                        us.live_armed = False
                        us.live_armed_at = None
                    self._halt(db, uid, us, "live_not_allowed", "Live trading is disabled by server configuration (ALLOW_LIVE_TRADING=false).", None)
                    return self._halts[uid]
                if not us.live_armed:
                    self._halt(db, uid, us, "live_not_armed", "Account is a live account and live trading is not armed. Arm live trading in Broker settings before enabling auto trading.", None)
                    return self._halts[uid]
            elif not settings.allow_broker_demo_trading:
                self._halt(db, uid, us, "broker_demo_disabled", "Broker demo-account trading is disabled by server configuration.", None)
                return self._halts[uid]
        # manual / emergency halt persists until the user resumes
        if current and current.get("type") in ("manual_pause", "emergency_stop", "drawdown_limit", "live_not_armed", "live_not_allowed", "broker_disabled", "broker_unavailable"):
            if us.auto_status == "running":
                # user resumed via start_auto, which clears these halts; safety net
                self._set_halt_runtime(uid, current)
                self._halt(db, uid, us, "manual_pause", current.get("reason", "paused"), None)
            return self._halts.get(uid)
        # time-based halts auto-clear when their condition expires
        if current and current.get("until"):
            try:
                until = datetime.fromisoformat(current["until"].replace("Z", "+00:00"))
            except ValueError:
                until = now
            if now >= until:
                self._halts.pop(uid, None)
                current = None
                if us.auto_status == "paused":
                    us.auto_status = "running"
                    self._audit(db, uid, "auto_resumed", f"halt {current} expired" if current else "cooldown expired")
                    db.commit()
                    self._emit("auto_status", {"user_id": uid, "auto_status": "running", "halt": None})
        # max drawdown (stricter: persists until the user explicitly acknowledges by resuming)
        if dd_pct >= risk.max_drawdown_pct:
            self._halt(db, uid, us, "drawdown_limit", f"Drawdown {dd_pct:.2f}% reached the limit of {risk.max_drawdown_pct}%. Auto trading is paused until you acknowledge and resume (this resets the high-water mark).", None)
            return self._halts[uid]
        # daily loss (auto-clears at the next UTC day)
        if day_pnl_pct <= -risk.max_daily_loss_pct:
            next_day = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            self._halt(db, uid, us, "daily_loss_limit", f"Daily loss {day_pnl_pct:.2f}% reached the limit of {risk.max_daily_loss_pct}%. New trades are blocked until {iso(next_day)} UTC.", next_day)
            return self._halts[uid]
        # consecutive losses -> cooldown
        window_start = self._window_reset.get(uid)
        q = select(Trade).where(Trade.user_id == uid, Trade.status == "closed", Trade.exit_time.isnot(None)).order_by(Trade.exit_time.desc()).limit(max(risk.max_consecutive_losses, 1))
        if window_start is not None:
            q = q.where(Trade.exit_time >= window_start)
        recent = db.execute(q).scalars().all()
        if len(recent) >= risk.max_consecutive_losses and all((t.pnl or 0.0) < 0 for t in recent[: risk.max_consecutive_losses]):
            last_exit = recent[0].exit_time
            if last_exit is not None and last_exit.tzinfo is None:
                last_exit = last_exit.replace(tzinfo=timezone.utc)
            until = (last_exit or now) + timedelta(minutes=risk.cooldown_minutes)
            if now < until:
                self._halt(db, uid, us, "consecutive_losses", f"{risk.max_consecutive_losses} consecutive losing trades. Cooldown until {iso(until)} UTC.", until)
                return self._halts[uid]
        if current and us.auto_status == "running":
            return None
        return None

    # ---- exits ---------------------------------------------------------
    def _finalize_close(self, db: Session, trade: Trade, exit_price: float, reason: str, now: datetime) -> None:
        spec = SYMBOLS[trade.symbol]
        trade.exit_price = round(float(exit_price), spec.digits + 1)
        trade.gross_pnl = position_pnl_usd(spec, trade.side, trade.lots, trade.entry_price, trade.exit_price)
        trade.pnl = trade.gross_pnl - (trade.costs or 0.0)
        trade.status = "closed"
        trade.exit_time = now
        trade.exit_reason = reason
        raw_move = (trade.exit_price - trade.entry_price) / trade.entry_price if trade.entry_price else 0.0
        actual_dir = "buy" if raw_move > 0 else ("sell" if raw_move < 0 else "neutral")
        if trade.ai_direction in ("buy", "sell"):
            trade.prediction_correct = bool(trade.ai_direction == actual_dir)
        else:
            trade.prediction_correct = None
        if trade.gateway == "simulated":
            acc = ensure_account(db, trade.user_id)
            acc.balance = round(acc.balance + trade.pnl, 2)
            acc.trades_closed = int(acc.trades_closed or 0) + 1
        tf = None
        if trade.model_version_id:
            mv = db.get(ModelVersion, trade.model_version_id)
            if mv is not None:
                tf = mv.timeframe
        if tf is None:
            us = db.get(UserSettings, trade.user_id)
            tf = resolve_timeframe(us.timeframe) if us and us.timeframe else DEFAULT_TIMEFRAME
        record = LearningRecord(
            trade_id=trade.id,
            user_id=trade.user_id,
            model_version_id=trade.model_version_id,
            symbol=trade.symbol,
            timeframe=tf,
            predicted_direction=trade.ai_direction,
            confidence=trade.ai_confidence,
            market_condition=trade.market_condition,
            features=trade.features,
            entry_price=trade.entry_price,
            exit_price=trade.exit_price,
            exit_time=now,
            actual_return_pct=round(raw_move * 100, 6),
            actual_direction=actual_dir,
            outcome="win" if trade.pnl > 0 else ("loss" if trade.pnl < 0 else "breakeven"),
            prediction_correct=trade.prediction_correct,
            created_at=now,
        )
        db.add(record)
        st = db.execute(select(AdaptiveState).where(AdaptiveState.symbol == trade.symbol, AdaptiveState.timeframe == tf)).scalar_one_or_none()
        if st is None:
            st = AdaptiveState(symbol=trade.symbol, timeframe=tf, completed_trades=0)
            db.add(st)
        st.completed_trades = int(st.completed_trades or 0) + 1
        st.updated_at = now
        self._audit(db, trade.user_id, "trade_close", f"{trade.symbol} {trade.side} {trade.lots} lots closed ({reason}) at {trade.exit_price}, net P&L {trade.pnl:.2f} USD")
        db.flush()

    def _check_sim_exit(self, db: Session, us: UserSettings, trade: Trade, quote: dict, risk: RiskConfig, now: datetime) -> None:
        mid = quote.get("mid")
        if mid is None or trade.status != "open":
            return
        exit_price = None
        reason = None
        if trade.side == "buy":
            if trade.stop_loss is not None and mid <= trade.stop_loss:
                exit_price, reason = min(mid, trade.stop_loss), "stop_loss"
            elif trade.take_profit is not None and mid >= trade.take_profit:
                exit_price, reason = trade.take_profit, "take_profit"
        else:
            if trade.stop_loss is not None and mid >= trade.stop_loss:
                exit_price, reason = max(mid, trade.stop_loss), "stop_loss"
            elif trade.take_profit is not None and mid <= trade.take_profit:
                exit_price, reason = trade.take_profit, "take_profit"
        if exit_price is None:
            return
        self._finalize_close(db, trade, exit_price, reason, now)
        db.commit()
        self._emit("trade_close", {"user_id": trade.user_id, "trade": trade_dict(trade)})

    def _sync_remote_positions(self, db: Session, us: UserSettings, policy: dict, gw: BrokerGateway, positions: list, open_trades: list[Trade], now: datetime) -> None:
        by_id = {str(p.id): p for p in positions}
        for trade in open_trades:
            if trade.broker_position_id is None:
                continue
            pos = by_id.get(str(trade.broker_position_id))
            if pos is not None:
                continue
            # position no longer exists at broker -> it was closed (SL/TP/broker/manual)
            q = self._remote_quotes.get((trade.user_id, trade.symbol))
            exit_price = (q or {}).get("mid") or (q or {}).get("bid") or trade.entry_price
            self._finalize_close(db, trade, float(exit_price), "closed_at_broker", now)
            db.commit()
            self._emit("trade_close", {"user_id": trade.user_id, "trade": trade_dict(trade)})

    # ---- signal evaluation --------------------------------------------
    def _record_signal(self, db: Session, uid: int, policy: dict, code: str, direction: str, confidence: float, status: str, reason: str, strategy: str, model_id: int | None = None, entry=None, sl=None, tp=None, lots=None, trade_id=None, condition=None) -> Signal:
        sig = Signal(
            user_id=uid, symbol=code, timeframe=policy["timeframe"], direction=direction, confidence=round(float(confidence), 4),
            strategy=strategy, entry=entry, stop_loss=sl, take_profit=tp, lots=lots, status=status, reason=reason[:255],
            trade_id=trade_id, model_version_id=model_id, condition=condition,
        )
        db.add(sig)
        db.flush()
        self._emit("signal", {"user_id": uid, "signal": {"id": sig.id, "symbol": code, "timeframe": sig.timeframe, "direction": direction, "confidence": sig.confidence, "status": status, "reason": reason, "entry": entry, "stop_loss": sl, "take_profit": tp, "lots": lots, "created_at": iso(sig.created_at), "strategy": strategy, "condition": condition}})
        return sig

    def _record_prediction(self, db: Session, code: str, tf: str, bar_time: int, prediction: dict, strategy: str, condition: str | None, reasons: list[str]) -> None:
        exists = db.execute(
            select(Prediction.id).where(
                Prediction.symbol == code, Prediction.timeframe == tf, Prediction.bar_time == bar_time,
                Prediction.model_version_id == prediction["model_version_id"], Prediction.strategy == strategy,
            ).limit(1)
        ).scalar_one_or_none()
        if exists is None:
            db.add(
                Prediction(
                    symbol=code, timeframe=tf, bar_time=bar_time, direction=prediction["direction"],
                    confidence=prediction["confidence"], probs=prediction["probs"],
                    model_version_id=prediction["model_version_id"], strategy=strategy,
                    condition=condition, reasons=reasons[:12],
                )
            )
            db.flush()

    def _existing_symbol_exposure(self, uid: int, policy: dict, open_trades: list[Trade], positions: list, positions_is_broker: bool) -> tuple[list[dict], list[str]]:
        """Build open-position list (with spec) and set of symbols already exposed."""
        pos_list: list[dict] = []
        symbols_open: set[str] = set()
        for t in open_trades:
            spec = SYMBOLS.get(t.symbol)
            if spec:
                pos_list.append({"spec": spec, "lots": t.lots, "symbol": t.symbol})
                symbols_open.add(t.symbol)
        if positions_is_broker:
            for p in positions:
                code = map_broker_symbol(p.symbol, policy["prefix"], policy["suffix"])
                spec = SYMBOLS.get(code) if code else None
                pos_list.append({"spec": spec, "lots": p.lots, "symbol": code or p.symbol})
                if code:
                    symbols_open.add(code)
        return pos_list, sorted(symbols_open)

    def _current_exposure(self, db: Session, uid: int, policy: dict, gw: BrokerGateway | None) -> tuple[list[dict], list[str]]:
        gw_kind = policy["gateway"]
        open_now = db.execute(select(Trade).where(Trade.user_id == uid, Trade.gateway == gw_kind, Trade.status == "open")).scalars().all()
        positions_now: list = []
        if gw_kind != "simulated" and gw is not None:
            try:
                positions_now = self._remote_positions(gw)
            except BrokerError:
                positions_now = []
        return self._existing_symbol_exposure(uid, policy, open_now, positions_now, gw_kind != "simulated")

    def _evaluate_symbol(self, db: Session, uid: int, us: UserSettings, policy: dict, gw: BrokerGateway | None, acct, open_trades: list[Trade], positions: list, code: str, equity: float, now: datetime) -> None:
        spec = SYMBOLS[code]
        tf = policy["timeframe"]
        rows = load_candles(db, code, tf, limit=420)
        source = load_candle_source(db, code, tf) or "unknown"
        if len(rows) < 260:
            return
        bar_time = rows[-1]["ts"]
        model_info = ai_engine.load_active_model(db, code, tf)
        if model_info is None:
            key = (uid, code, tf, bar_time, "no_model")
            if key not in self._processed_bars:
                self._processed_bars[key] = time.time()
                self._record_signal(db, uid, policy, code, direction="neutral", confidence=0.0, status="skipped", reason=f"No active AI model for {code} {tf}. Train a model to enable signals.", strategy=policy["strategy"])
            return
        key = (uid, code, tf, bar_time, model_info["model_id"])
        if key in self._processed_bars:
            return
        self._processed_bars[key] = time.time()
        if len(self._processed_bars) > 4000:
            self._processed_bars = dict(list(self._processed_bars.items())[-2000:])

        prediction = predict_from_candles(model_info, rows)
        if prediction is None:
            self._record_signal(db, uid, policy, code, direction="neutral", confidence=0.0, status="skipped", reason="Not enough warm-up bars for feature calculation.", strategy=policy["strategy"], model_id=model_info["model_id"])
            return
        analysis = ai_analysis.analyze(code, tf, rows)
        decision = ai_analysis.apply_strategy(policy["strategy"], prediction, analysis, model_info)
        self._record_prediction(db, code, tf, bar_time, prediction, policy["strategy"], analysis.get("condition"), decision["reasons"] + analysis.get("reasons", []))
        self._emit("analysis", {"user_id": uid, "symbol": code, "timeframe": tf, "prediction": prediction, "analysis": analysis, "decision": decision})
        if prediction["direction"] == "neutral":
            return
        if not decision["actionable"]:
            self._record_signal(db, uid, policy, code, direction=prediction["direction"], confidence=prediction["confidence"], status="skipped", reason=decision["reasons"][-1], strategy=policy["strategy"], model_id=model_info["model_id"], condition=analysis.get("condition"))
            db.commit()
            return
        risk: RiskConfig = policy["risk"]
        if prediction["confidence"] < risk.min_confidence:
            self._record_signal(db, uid, policy, code, direction=prediction["direction"], confidence=prediction["confidence"], status="skipped", reason=f"Confidence {prediction['confidence']:.1%} is below the minimum threshold {risk.min_confidence:.0%}.", strategy=policy["strategy"], model_id=model_info["model_id"], condition=analysis.get("condition"))
            db.commit()
            return
        quote = self.quote_for(uid, policy, code, gw if policy["gateway"] != "simulated" else None, refresh=True)
        if quote is None:
            self._record_signal(db, uid, policy, code, direction=prediction["direction"], confidence=prediction["confidence"], status="skipped", reason="No fresh quote is available for this symbol.", strategy=policy["strategy"], model_id=model_info["model_id"], condition=analysis.get("condition"))
            db.commit()
            return
        if quote.get("stale"):
            self._record_signal(db, uid, policy, code, direction=prediction["direction"], confidence=prediction["confidence"], status="skipped", reason=f"Quote is delayed/stale (source: {quote.get('source')}); not placing a trade on stale prices.", strategy=policy["strategy"], model_id=model_info["model_id"], condition=analysis.get("condition"))
            db.commit()
            return
        spread = float(quote.get("spread_pips") or 0.0)
        if spread > risk.max_spread_pips:
            self._record_signal(db, uid, policy, code, direction=prediction["direction"], confidence=prediction["confidence"], status="skipped", reason=f"Spread {spread:.2f} pips exceeds the limit of {risk.max_spread_pips} pips.", strategy=policy["strategy"], model_id=model_info["model_id"], condition=analysis.get("condition"))
            db.commit()
            return
        pos_list, symbols_open = self._current_exposure(db, uid, policy, gw)
        if code in symbols_open:
            self._record_signal(db, uid, policy, code, direction=prediction["direction"], confidence=prediction["confidence"], status="skipped", reason=f"A position is already open on {code}.", strategy=policy["strategy"], model_id=model_info["model_id"], condition=analysis.get("condition"))
            db.commit()
            return
        if len(pos_list) >= risk.max_open_positions:
            self._record_signal(db, uid, policy, code, direction=prediction["direction"], confidence=prediction["confidence"], status="skipped", reason=f"Maximum open positions ({risk.max_open_positions}) reached.", strategy=policy["strategy"], model_id=model_info["model_id"], condition=analysis.get("condition"))
            db.commit()
            return
        atr = (analysis.get("indicators") or {}).get("atr14") or 0.0
        if atr <= 0:
            return
        side = prediction["direction"]
        entry_ref = float(quote["ask"] if side == "buy" else quote["bid"]) if policy["gateway"] != "simulated" else float(quote["mid"])
        decision_price = float(quote["mid"]) if policy["gateway"] == "simulated" else entry_ref
        sl, tp = stop_levels(spec, side, decision_price, atr, risk)
        stop_dist = abs(decision_price - sl)
        lots, err = compute_lots(spec, equity, stop_dist, risk)
        if err:
            self._record_signal(db, uid, policy, code, direction=side, confidence=prediction["confidence"], status="skipped", reason=err, strategy=policy["strategy"], model_id=model_info["model_id"], condition=analysis.get("condition"))
            db.commit()
            return
        violation = exposure_violation(pos_list, spec, lots, risk)
        if violation:
            self._record_signal(db, uid, policy, code, direction=side, confidence=prediction["confidence"], status="skipped", reason=violation, strategy=policy["strategy"], model_id=model_info["model_id"], condition=analysis.get("condition"))
            db.commit()
            return
        if policy["gateway"] == "simulated":
            self._open_sim_trade(db, uid, policy, code, side, lots, quote, sl, tp, prediction, model_info, analysis, "auto", source, features=prediction["features"])
            self._record_signal(db, uid, policy, code, direction=side, confidence=prediction["confidence"], status="executed", reason="; ".join(decision["reasons"]), strategy=policy["strategy"], model_id=model_info["model_id"], entry=round(float(quote["mid"]), spec.digits), sl=sl, tp=tp, lots=lots, condition=analysis.get("condition"), trade_id=self._last_trade_id)
            db.commit()
        else:
            live_check = self._check_remote_trading_allowed(uid, us, policy, acct)
            if live_check:
                self._record_signal(db, uid, policy, code, direction=side, confidence=prediction["confidence"], status="rejected", reason=live_check, strategy=policy["strategy"], model_id=model_info["model_id"], condition=analysis.get("condition"))
                db.commit()
                return
            res = gw.place_order(broker_symbol(code, policy["prefix"], policy["suffix"]), side, lots, sl, tp, comment=f"iBOT {side} {code}")
            if not res.ok:
                self._record_signal(db, uid, policy, code, direction=side, confidence=prediction["confidence"], status="rejected", reason=f"Broker rejected the order: {res.message}", strategy=policy["strategy"], model_id=model_info["model_id"], condition=analysis.get("condition"))
                self._audit(db, uid, "order_rejected", f"{code} {side} {lots} lots: {res.message}")
                db.commit()
                return
            self._open_remote_trade(db, uid, policy, code, side, lots, res, entry_ref, sl, tp, prediction, model_info, analysis, "auto", source)
            self._record_signal(db, uid, policy, code, direction=side, confidence=prediction["confidence"], status="executed", reason="; ".join(decision["reasons"]), strategy=policy["strategy"], model_id=model_info["model_id"], entry=round(entry_ref, spec.digits), sl=sl, tp=tp, lots=lots, condition=analysis.get("condition"), trade_id=self._last_trade_id)
            db.commit()
            self.invalidate_broker_cache()

    # ---- opening trades ----------------------------------------------
    def _check_remote_trading_allowed(self, uid: int, us: UserSettings, policy: dict, acct) -> str | None:
        if policy["gateway"] == "simulated":
            return None if settings.allow_simulated_trading else "Simulated trading is disabled by server configuration."
        is_live = acct.is_demo is not True
        if is_live:
            if not settings.allow_live_trading:
                return "Live trading is disabled by server configuration (ALLOW_LIVE_TRADING=false)."
            if not us.live_armed:
                return "Live trading is not armed. Arm live trading in Broker settings (requires typing LIVE) before placing live orders."
        elif not settings.allow_broker_demo_trading:
            return "Broker demo-account trading is disabled by server configuration."
        return None

    def _new_trade(self, db: Session, uid: int, policy: dict, code: str, side: str, lots: float, entry_price: float, sl: float | None, tp: float | None, prediction: dict | None, model_info: dict | None, analysis: dict | None, opened_by: str, source: str, gateway: str, costs: float, broker_position_id: str | None, features: list | None, comment: str, now: datetime) -> Trade:
        import uuid

        spec = SYMBOLS[code]
        trade = Trade(
            id=uuid.uuid4().hex,
            user_id=uid,
            gateway=gateway,
            broker_position_id=broker_position_id,
            symbol=code,
            side=side,
            lots=round(float(lots), 2),
            entry_price=round(float(entry_price), spec.digits + 1),
            stop_loss=round(float(sl), spec.digits) if sl is not None else None,
            take_profit=round(float(tp), spec.digits) if tp is not None else None,
            entry_time=now,
            status="open",
            costs=round(float(costs), 4),
            gross_pnl=0.0,
            pnl=0.0,
            ai_direction=(prediction or {}).get("direction") if opened_by == "auto" else ((prediction or {}).get("direction") if prediction and (prediction.get("direction") in ("buy", "sell")) else None),
            ai_confidence=(prediction or {}).get("confidence"),
            model_version_id=(model_info or {}).get("model_id"),
            market_condition=(analysis or {}).get("condition"),
            opened_by=opened_by,
            comment=comment[:255],
            data_source=source[:64],
            features=features if features else None,
        )
        db.add(trade)
        db.flush()
        self._last_trade_id = trade.id
        return trade

    def _open_sim_trade(self, db: Session, uid: int, policy: dict, code: str, side: str, lots: float, quote: dict, sl: float, tp: float, prediction: dict | None, model_info: dict | None, analysis: dict | None, opened_by: str, source: str, features: list | None = None) -> Trade:
        spec = SYMBOLS[code]
        mid = float(quote["mid"])
        costs = spread_cost_usd(spec, lots, mid) + commission_usd(spec, lots)
        comment = "iBOT auto" if opened_by == "auto" else "iBOT manual"
        trade = self._new_trade(db, uid, policy, code, side, lots, mid, sl, tp, prediction, model_info, analysis, opened_by, source, "simulated", costs, None, features, comment, utcnow())
        self._audit(db, uid, "trade_open", f"[simulated] {code} {side} {lots} lots @ {mid} SL {sl} TP {tp} ({opened_by})")
        self._emit("trade_open", {"user_id": uid, "trade": trade_dict(trade, quote)})
        return trade

    def _open_remote_trade(self, db: Session, uid: int, policy: dict, code: str, side: str, lots: float, res, entry_ref: float, sl: float, tp: float, prediction: dict | None, model_info: dict | None, analysis: dict | None, opened_by: str, source: str) -> Trade:
        spec = SYMBOLS[code]
        entry = float(res.price) if res.price else entry_ref
        costs = commission_usd(spec, lots)
        trade = self._new_trade(db, uid, policy, code, side, lots, entry, sl, tp, prediction, model_info, analysis, opened_by, source, policy["gateway"], costs, res.position_id, (prediction or {}).get("features"), f"iBOT {opened_by}", utcnow())
        self._audit(db, uid, "trade_open", f"[{policy['gateway']}] {code} {side} {lots} lots @ {entry} SL {sl} TP {tp} (broker position {res.position_id}); broker ack: {res.message}")
        self._emit("trade_open", {"user_id": uid, "trade": trade_dict(trade)})
        return trade

    # ---- adaptive retraining -----------------------------------------
    def adaptive_tick(self) -> None:
        with self._lock:
            now = utcnow()
            jobs: list[tuple[str, str, str, str]] = []
            with database.session_scope() as db:
                users = db.execute(select(UserSettings).where(UserSettings.auto_status.in_(["running", "paused"]))).scalars().all()
                seen: set[tuple[str, str]] = set()
                for us in users:
                    tf = resolve_timeframe(us.timeframe)
                    risk = RiskConfig.from_dict(us.risk)
                    for code in (us.pairs or []):
                        if code not in SYMBOLS or (code, tf) in seen:
                            continue
                        seen.add((code, tf))
                        if (code, tf) in self._train_cooldowns and time.monotonic() - self._train_cooldowns[(code, tf)] < 900:
                            continue
                        active = ai_engine.load_active_model(db, code, tf)
                        if active is None:
                            jobs.append((code, tf, us.model_algorithm or ai_engine.DEFAULT_ALGORITHM, "auto_initial"))
                            continue
                        st = db.execute(select(AdaptiveState).where(AdaptiveState.symbol == code, AdaptiveState.timeframe == tf)).scalar_one_or_none()
                        if st is None:
                            continue
                        due, why = ai_engine.should_retrain(st, now, retrain_every_trades=risk.retrain_every_trades, cooldown_minutes=risk.retrain_cooldown_minutes, retrain_after_hours=risk.retrain_after_hours)
                        if due:
                            jobs.append((code, tf, us.model_algorithm or active["algorithm"], f"adaptive:{why}"))
                if not jobs:
                    # also handle schedules when nobody is auto-trading (new bars / elapsed time)
                    states = db.execute(select(AdaptiveState)).scalars().all()
                    for st in states:
                        active = ai_engine.load_active_model(db, st.symbol, st.timeframe)
                        if active is None:
                            continue
                        risk = RiskConfig()
                        due, why = ai_engine.should_retrain(st, now, retrain_every_trades=risk.retrain_every_trades, cooldown_minutes=risk.retrain_cooldown_minutes, retrain_after_hours=risk.retrain_after_hours)
                        if due and (st.symbol, st.timeframe) not in seen:
                            jobs.append((st.symbol, st.timeframe, active["algorithm"], f"adaptive:{why}"))
            if not jobs:
                return
            code, tf, algo, trigger = jobs[0]
            self._train_cooldowns[(code, tf)] = time.monotonic()
            self._emit("training", {"status": "started", "symbol": code, "timeframe": tf, "trigger": trigger})
            try:
                result = asyncio.run(ai_engine.train_and_register(self.market, code, tf, algo, trigger=trigger))
            except Exception as exc:
                result = {"ok": False, "error": str(exc), "symbol": code, "timeframe": tf}
            if not result.get("ok"):
                self._train_cooldowns[(code, tf)] = time.monotonic()
            self._emit("training", {"status": "finished", "result": json_safe(result)})
            if result.get("ok"):
                self._emit("model", {"symbol": code, "timeframe": tf, "model": result.get("model")})

    # ---- user actions (API) -------------------------------------------
    def _require_user_policy(self, db: Session, uid: int) -> tuple[User, UserSettings, dict]:
        user = db.get(User, uid)
        if user is None:
            raise TradingError("User not found")
        us = ensure_settings(db, user)
        return user, us, self._policy(us)

    def _fresh_quote(self, db: Session, uid: int, policy: dict, code: str, gw: BrokerGateway | None) -> dict:
        if policy["gateway"] == "simulated":
            q = self._sim_quote(code, policy["timeframe"])
        else:
            q = self._remote_quote(gw, uid, code, policy) if gw is not None else None
        if q is None:
            raise TradingError(f"No price available for {code} right now.")
        return q

    def _positions_for_limits(self, db: Session, uid: int, policy: dict, gw: BrokerGateway | None) -> tuple[list[dict], list[Trade], list]:
        gw_kind = policy["gateway"]
        open_trades = db.execute(select(Trade).where(Trade.user_id == uid, Trade.gateway == gw_kind, Trade.status == "open")).scalars().all()
        positions: list = []
        if gw_kind != "simulated" and gw is not None:
            try:
                positions = self._remote_positions(gw, refresh=True)
            except BrokerError as exc:
                raise TradingError(str(exc))
        pos_list, _ = self._existing_symbol_exposure(uid, policy, open_trades, positions, gw_kind != "simulated")
        return pos_list, open_trades, positions

    def _risk_equity(self, db: Session, uid: int, policy: dict, gw: BrokerGateway | None) -> tuple[float, dict]:
        now = utcnow()
        if policy["gateway"] == "simulated":
            acc = ensure_account(db, uid)
            open_trades = db.execute(select(Trade).where(Trade.user_id == uid, Trade.gateway == "simulated", Trade.status == "open")).scalars().all()
            stats = self._equity_stats(db, uid, policy, "simulated", acc, open_trades, now)
            return stats["equity"], stats
        acct = self._remote_account(gw, refresh=True)
        stats = self._equity_stats(db, uid, policy, policy["gateway"], acct, [], now)
        return stats["equity"], stats

    def _ensure_can_trade(self, db: Session, uid: int, us: UserSettings, policy: dict, stats: dict, live_confirm: str | None = None) -> None:
        risk: RiskConfig = policy["risk"]
        equity = stats["equity"]
        peak = stats["peak_equity"]
        day_start = stats["day_start_equity"]
        if peak > 0 and (peak - equity) / peak * 100.0 >= risk.max_drawdown_pct:
            raise TradingError(f"Trading blocked: drawdown limit reached ({risk.max_drawdown_pct}% of peak equity). Reset the demo account or acknowledge the risk by resuming auto trading after a reset.")
        if day_start > 0 and (equity - day_start) / day_start * 100.0 <= -risk.max_daily_loss_pct:
            raise TradingError(f"Trading blocked: daily loss limit reached (-{risk.max_daily_loss_pct}%). New trades resume the next UTC day.")
        halt = self._halts.get(uid)
        if halt and halt.get("type") == "emergency_stop":
            raise TradingError("Trading blocked: emergency stop is active. Resume auto trading or reset the halt first.")

    def _prepare_quote_and_gateway(self, db: Session, uid: int, policy: dict, gw: BrokerGateway | None):
        if policy["gateway"] == "simulated":
            if not settings.allow_simulated_trading:
                raise TradingError("Simulated trading is disabled by server configuration.")
            return None, None
        try:
            gw = gw or self.brokers.get(policy["gateway"], uid)
            acct = self._remote_account(gw, refresh=True)
        except BrokerError as exc:
            raise TradingError(str(exc))
        return gw, acct

    def open_trade(self, uid: int, symbol: str, side: str, lots: float | None = None, use_risk_sizing: bool = True, stop_loss: float | None = None, take_profit: float | None = None, live_confirm: str | None = None, opened_by: str = "manual") -> dict:
        with self._lock:
            try:
                spec = resolve_symbol(symbol)
            except KeyError as exc:
                raise TradingError(str(exc))
            side = (side or "").lower()
            if side not in ("buy", "sell"):
                raise TradingError("Side must be 'buy' or 'sell'.")
            with database.session_scope() as db:
                _user, us, policy = self._require_user_policy(db, uid)
                risk: RiskConfig = policy["risk"]
                gw, acct = self._prepare_quote_and_gateway(db, uid, policy, None)
                code = spec.code
                if gw is not None:
                    live_check = self._check_remote_trading_allowed(uid, us, policy, acct)
                    if live_check:
                        raise TradingError(live_check)
                    if acct.is_demo is not True and live_confirm != LIVE_CONFIRM_PHRASE:
                        raise TradingError("Live order not confirmed. Type LIVE in the confirmation field to place a live trade.")
                equity, stats = self._risk_equity(db, uid, policy, gw)
                self._ensure_can_trade(db, uid, us, policy, stats)
                quote = self._fresh_quote(db, uid, policy, code, gw)
                if gw is not None and quote.get("delayed"):
                    raise TradingError("Broker quote unavailable; refusing to execute on delayed third-party data.")
                spread = float(quote.get("spread_pips") or 0.0)
                if spread > risk.max_spread_pips:
                    raise TradingError(f"Spread {spread:.2f} pips exceeds the configured maximum of {risk.max_spread_pips} pips.")
                pos_list, open_trades, positions = self._positions_for_limits(db, uid, policy, gw)
                if len(pos_list) >= risk.max_open_positions:
                    raise TradingError(f"Maximum open positions ({risk.max_open_positions}) reached.")
                rows = load_candles(db, code, policy["timeframe"], limit=420)
                source = load_candle_source(db, code, policy["timeframe"]) or (quote.get("source") or "unknown")
                analysis = ai_analysis.analyze(code, policy["timeframe"], rows) if len(rows) >= 30 else None
                atr = ((analysis or {}).get("indicators") or {}).get("atr14") or 0.0
                mid = float(quote["mid"])
                entry_ref = float(quote["ask"] if side == "buy" else quote["bid"]) if gw is not None else mid
                pricing = entry_ref if gw is not None else mid
                if stop_loss is None or take_profit is None:
                    if atr <= 0:
                        raise TradingError("Not enough chart history to compute ATR-based stop levels; specify stop loss and take profit manually.")
                    auto_sl, auto_tp = stop_levels(spec, side, pricing, atr, risk)
                    sl = float(stop_loss) if stop_loss is not None else auto_sl
                    tp = float(take_profit) if take_profit is not None else auto_tp
                else:
                    sl, tp = float(stop_loss), float(take_profit)
                if side == "buy" and not (sl < pricing < tp):
                    raise TradingError(f"Invalid levels for a buy: require stop loss < entry ({pricing:.{spec.digits}f}) < take profit.")
                if side == "sell" and not (tp < pricing < sl):
                    raise TradingError(f"Invalid levels for a sell: require take profit < entry ({pricing:.{spec.digits}f}) < stop loss.")
                if stop_loss is not None and take_profit is not None and (tp - pricing if side == "buy" else pricing - tp) <= 0:
                    raise TradingError("Invalid stop/target levels.")
                if lots is None:
                    if not use_risk_sizing:
                        raise TradingError("Lots are required when risk-based sizing is disabled.")
                    lots_val, err = compute_lots(spec, equity, abs(pricing - sl), risk)
                    if err:
                        raise TradingError(err)
                else:
                    raw_lots = float(lots)
                    step_ratio = raw_lots / spec.lot_step
                    if raw_lots < spec.min_lots - 1e-9 or abs(step_ratio - round(step_ratio)) > 1e-6:
                        raise TradingError(f"Invalid lot size {raw_lots}: minimum {spec.min_lots}, step {spec.lot_step}.")
                    lots_val = round(raw_lots, 2)
                    if lots_val > risk.max_lots_per_trade:
                        raise TradingError(f"Lot size {lots_val} exceeds the per-trade limit of {risk.max_lots_per_trade}.")
                violation = exposure_violation(pos_list, spec, lots_val, risk)
                if violation:
                    raise TradingError(violation)
                # context for learning: latest prediction (if a model exists) is attached to manual trades too
                model_info = ai_engine.load_active_model(db, code, policy["timeframe"])
                prediction = None
                if model_info is not None and len(rows) >= 260:
                    prediction = predict_from_candles(model_info, rows)
                now = utcnow()
                if gw is None:
                    trade = self._open_sim_trade(db, uid, policy, code, side, lots_val, quote, round(sl, spec.digits), round(tp, spec.digits), prediction, model_info, analysis, opened_by, source, features=(prediction or {}).get("features"))
                else:
                    res = gw.place_order(broker_symbol(code, policy["prefix"], policy["suffix"]), side, lots_val, round(sl, spec.digits), round(tp, spec.digits), comment=f"iBOT manual {side} {code}")
                    if not res.ok:
                        self._audit(db, uid, "order_rejected", f"manual {code} {side} {lots_val} lots: {res.message}")
                        db.commit()
                        raise TradingError(f"Broker rejected the order: {res.message}")
                    trade = self._open_remote_trade(db, uid, policy, code, side, lots_val, res, entry_ref, round(sl, spec.digits), round(tp, spec.digits), prediction, model_info, analysis, opened_by, source)
                db.commit()
                self.invalidate_broker_cache()
                return {"ok": True, "trade": trade_dict(trade, quote)}

    def close_trade(self, uid: int, trade_id: str) -> dict:
        with self._lock:
            with database.session_scope() as db:
                trade = db.get(Trade, trade_id)
                if trade is None or trade.user_id != uid:
                    raise TradingError("Trade not found.")
                if trade.status != "open":
                    raise TradingError("Trade is already closed.")
                _user, us, policy = self._require_user_policy(db, uid)
                now = utcnow()
                if trade.gateway == "simulated":
                    q = self._sim_quote(trade.symbol, policy["timeframe"])
                    if q is None:
                        raise TradingError("No price available to close the position.")
                    self._finalize_close(db, trade, float(q["mid"]), "manual_close", now)
                    db.commit()
                    out = trade_dict(trade, q)
                    self._emit("trade_close", {"user_id": uid, "trade": out})
                    return {"ok": True, "trade": out}
                gw = None
                try:
                    gw = self.brokers.get(trade.gateway, uid)
                except BrokerError as exc:
                    raise TradingError(str(exc))
                if not trade.broker_position_id:
                    raise TradingError("This trade has no broker position id (order may have been rejected); close it at your broker.")
                res = gw.close_position(trade.broker_position_id, trade.symbol)
                if not res.ok:
                    self._audit(db, uid, "close_failed", f"{trade.symbol} position {trade.broker_position_id}: {res.message}")
                    db.commit()
                    raise TradingError(f"Broker did not confirm the close: {res.message}")
                q = self._remote_quote(gw, uid, trade.symbol, policy) or {}
                exit_price = float(q.get("mid") or q.get("bid") or trade.entry_price)
                self._finalize_close(db, trade, exit_price, "manual_close", now)
                db.commit()
                self.invalidate_broker_cache()
                out = trade_dict(trade, q)
                self._emit("trade_close", {"user_id": uid, "trade": out})
                return {"ok": True, "trade": out}

    def close_all(self, uid: int, reason: str = "close_all") -> dict:
        with self._lock:
            closed, errors = [], []
            with database.session_scope() as db:
                _user, us, policy = self._require_user_policy(db, uid)
                now = utcnow()
                gw_kind = policy["gateway"]
                gw = None
                if gw_kind != "simulated":
                    try:
                        gw = self.brokers.get(gw_kind, uid)
                    except BrokerError as exc:
                        raise TradingError(str(exc))
                open_trades = db.execute(select(Trade).where(Trade.user_id == uid, Trade.gateway == gw_kind, Trade.status == "open")).scalars().all()
                if gw_kind == "simulated":
                    for t in open_trades:
                        q = self._sim_quote(t.symbol, policy["timeframe"])
                        if q is None:
                            errors.append(f"{t.symbol}: no price available")
                            continue
                        self._finalize_close(db, t, float(q["mid"]), reason, now)
                        out = trade_dict(t, q)
                        closed.append(out)
                        self._emit("trade_close", {"user_id": uid, "trade": out})
                    db.commit()
                    return {"ok": True, "closed": closed, "errors": errors}
                try:
                    positions = self._remote_positions(gw, refresh=True)
                except BrokerError as exc:
                    raise TradingError(str(exc))
                trade_by_pos = {str(t.broker_position_id): t for t in open_trades if t.broker_position_id}
                for pos in positions:
                    res = gw.close_position(pos.id, pos.symbol)
                    if not res.ok:
                        errors.append(f"{pos.symbol} #{pos.id}: {res.message}")
                        continue
                    t = trade_by_pos.get(str(pos.id))
                    if t is not None:
                        code = t.symbol
                        q = self._remote_quote(gw, uid, code, policy) or {}
                        exit_price = float(q.get("mid") or pos.open_price)
                        self._finalize_close(db, t, exit_price, reason, now)
                        out = trade_dict(t, q)
                        closed.append(out)
                        self._emit("trade_close", {"user_id": uid, "trade": out})
                    else:
                        closed.append({"broker_position_id": str(pos.id), "symbol": pos.symbol, "side": pos.side, "lots": pos.lots, "manual": True})
                for t in open_trades:
                    if str(t.broker_position_id) not in {str(p.id) for p in positions}:
                        q = self._remote_quotes.get((uid, t.symbol)) or {}
                        exit_price = float(q.get("mid") or t.entry_price)
                        self._finalize_close(db, t, exit_price, "closed_at_broker", now)
                db.commit()
                self.invalidate_broker_cache()
                return {"ok": True, "closed": closed, "errors": errors}

    def reset_demo_account(self, uid: int) -> dict:
        with self._lock:
            with database.session_scope() as db:
                _user, us, policy = self._require_user_policy(db, uid)
                if policy["gateway"] != "simulated":
                    raise TradingError("Only the simulated demo account can be reset. A broker account is controlled by your broker.")
                acc = ensure_account(db, uid)
                now = utcnow()
                open_trades = db.execute(select(Trade).where(Trade.user_id == uid, Trade.gateway == "simulated", Trade.status == "open")).scalars().all()
                for t in open_trades:
                    q = self._sim_quote(t.symbol, policy["timeframe"])
                    price = float(q["mid"]) if q else t.entry_price
                    self._finalize_close(db, t, price, "account_reset", now)
                bal = float(settings.default_demo_balance)
                acc.initial_balance = bal
                acc.balance = bal
                acc.peak_equity = bal
                acc.day_start_equity = bal
                acc.day_key = now.strftime("%Y-%m-%d")
                acc.trades_closed = 0
                acc.last_reset_at = now
                self._halts.pop(uid, None)
                self._remote_stats.pop(uid, None)
                if us.auto_status == "paused":
                    us.auto_status = "stopped"
                self._audit(db, uid, "demo_reset", f"Simulated account reset to {bal:.2f} USD; {len(open_trades)} open positions closed at market.")
                db.commit()
                self._emit("account", {"user_id": uid, "reset": True, "balance": bal, "equity": bal})
                self._emit("auto_status", {"user_id": uid, "auto_status": us.auto_status, "halt": None})
                return {"ok": True, "balance": bal, "closed_positions": len(open_trades)}

    def start_auto(self, uid: int) -> dict:
        with self._lock:
            with database.session_scope() as db:
                _user, us, policy = self._require_user_policy(db, uid)
                gw_kind = policy["gateway"]
                gw = None
                if gw_kind == "simulated":
                    if not settings.allow_simulated_trading:
                        raise TradingError("Simulated trading is disabled by server configuration.")
                    acc = ensure_account(db, uid)
                    open_trades = db.execute(select(Trade).where(Trade.user_id == uid, Trade.gateway == "simulated", Trade.status == "open")).scalars().all()
                    acct = None
                else:
                    try:
                        gw = self.brokers.get(gw_kind, uid)
                        acct = self._remote_account(gw, refresh=True)
                    except BrokerError as exc:
                        raise TradingError(str(exc))
                    live_check = self._check_remote_trading_allowed(uid, us, policy, acct)
                    if live_check:
                        raise TradingError(live_check)
                # acknowledging a pause resets the relevant high-water / budget reference
                halt = self._halts.get(uid)
                now = utcnow()
                if halt and halt.get("type") == "drawdown_limit":
                    if gw_kind == "simulated":
                        equity, _ = self._sim_equity(db, acc, uid)
                        acc.peak_equity = equity
                    else:
                        self._remote_stats[uid] = {"day_key": now.strftime("%Y-%m-%d"), "day_start_equity": float(acct.equity), "peak_equity": float(acct.equity)}
                    self._audit(db, uid, "risk_ack", "User acknowledged the drawdown halt; high-water mark reset to current equity.")
                if halt and halt.get("type") == "daily_loss_limit":
                    if gw_kind == "simulated":
                        equity, _ = self._sim_equity(db, acc, uid)
                        acc.day_start_equity = equity
                    else:
                        st = self._remote_stats.get(uid) or {}
                        st.update({"day_key": now.strftime("%Y-%m-%d"), "day_start_equity": float(acct.equity), "peak_equity": max(float(acct.equity), st.get("peak_equity", float(acct.equity)))})
                        self._remote_stats[uid] = st
                    self._audit(db, uid, "risk_ack", "User resumed within the same day; daily loss budget restarted from current equity.")
                if halt and halt.get("type") in ("consecutive_losses", "cooldown"):
                    self._window_reset[uid] = now
                self._halts.pop(uid, None)
                us.auto_status = "running"
                self._audit(db, uid, "auto_start", f"Auto trading started on gateway {gw_kind} with strategy {policy['strategy']} on {policy['timeframe']} for {', '.join(policy['pairs'])}")
                db.commit()
                self._emit("auto_status", {"user_id": uid, "auto_status": "running", "halt": None})
                return {"ok": True, "auto_status": "running"}

    def pause_auto(self, uid: int) -> dict:
        with self._lock:
            with database.session_scope() as db:
                _user, us, _policy = self._require_user_policy(db, uid)
                us.auto_status = "paused"
                self._set_halt_runtime(uid, {"type": "manual_pause", "reason": "Paused by user.", "until": None, "since": iso(utcnow())})
                self._audit(db, uid, "auto_pause", "Auto trading paused by user")
                db.commit()
                self._emit("auto_status", {"user_id": uid, "auto_status": "paused", "halt": self._halts[uid]})
                return {"ok": True, "auto_status": "paused"}

    def stop_auto(self, uid: int) -> dict:
        with self._lock:
            with database.session_scope() as db:
                _user, us, _policy = self._require_user_policy(db, uid)
                us.auto_status = "stopped"
                self._halts.pop(uid, None)
                self._audit(db, uid, "auto_stop", "Auto trading stopped by user")
                db.commit()
                self._emit("auto_status", {"user_id": uid, "auto_status": "stopped", "halt": None})
                return {"ok": True, "auto_status": "stopped"}

    def emergency_stop(self, uid: int) -> dict:
        with self._lock:
            with database.session_scope() as db:
                _user, us, _policy = self._require_user_policy(db, uid)
                us.auto_status = "paused"
                self._set_halt_runtime(uid, {"type": "emergency_stop", "reason": "Emergency stop activated by user.", "until": None, "since": iso(utcnow())})
                self._audit(db, uid, "emergency_stop", "EMERGENCY STOP: auto trading paused and all positions closed")
                db.commit()
            res = self.close_all(uid, reason="emergency_stop")
            self._emit("auto_status", {"user_id": uid, "auto_status": "paused", "halt": self._halts.get(uid)})
            return {"ok": True, "auto_status": "paused", "closed": res.get("closed", []), "errors": res.get("errors", [])}

    def arm_live(self, uid: int, confirm: str | None) -> dict:
        with self._lock:
            with database.session_scope() as db:
                _user, us, policy = self._require_user_policy(db, uid)
                if policy["gateway"] == "simulated":
                    raise TradingError("The simulated account is always a demo account; live arming is not needed.")
                if not settings.allow_live_trading:
                    raise TradingError("Live trading is disabled by server configuration (set ALLOW_LIVE_TRADING=true and restart to enable).")
                try:
                    gw = self.brokers.get(policy["gateway"], uid)
                    acct = self._remote_account(gw, refresh=True)
                except BrokerError as exc:
                    raise TradingError(str(exc))
                if acct.is_demo is True:
                    raise TradingError("This broker account is a demo account. Arming is only required for live accounts.")
                if (confirm or "").strip() != LIVE_CONFIRM_PHRASE:
                    raise TradingError(f"Type {LIVE_CONFIRM_PHRASE} exactly to arm live trading.")
                us.live_armed = True
                us.live_armed_at = utcnow()
                self._audit(db, uid, "live_armed", f"LIVE trading ARMED for {acct.platform} account {acct.login} @ {acct.server} ({acct.broker})")
                db.commit()
                return {"ok": True, "live_armed": True, "account": acct.to_dict()}

    def disarm_live(self, uid: int) -> dict:
        with self._lock:
            with database.session_scope() as db:
                _user, us, _policy = self._require_user_policy(db, uid)
                us.live_armed = False
                us.live_armed_at = None
                if us.auto_status == "running":
                    us.auto_status = "paused"
                    self._set_halt_runtime(uid, {"type": "live_not_armed", "reason": "Live trading disarmed. Auto trading paused.", "until": None, "since": iso(utcnow())})
                self._audit(db, uid, "live_disarmed", "LIVE trading disarmed")
                db.commit()
                return {"ok": True, "live_armed": False, "auto_status": us.auto_status}


def trade_summary(trades: list[Trade]) -> dict:
    closed = [t for t in trades if t.status == "closed"]
    wins = [t for t in closed if (t.pnl or 0) > 0]
    losses = [t for t in closed if (t.pnl or 0) < 0]
    gross_win = sum(t.pnl for t in wins)
    gross_loss = -sum(t.pnl for t in losses)
    return {
        "total_trades": len(trades),
        "closed_trades": len(closed),
        "open_trades": len(trades) - len(closed),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / len(closed), 4) if closed else None,
        "net_pnl": round(sum(t.pnl or 0 for t in closed), 2),
        "profit_factor": round(gross_win / gross_loss, 3) if gross_loss > 0 else None,
        "avg_win": round(gross_win / len(wins), 2) if wins else None,
        "avg_loss": round(-gross_loss / len(losses), 2) if losses else None,
        "prediction_accuracy": round(sum(1 for t in closed if t.prediction_correct) / max(1, sum(1 for t in closed if t.prediction_correct is not None)), 4) if any(t.prediction_correct is not None for t in closed) else None,
        "prediction_samples": sum(1 for t in closed if t.prediction_correct is not None),
    }
