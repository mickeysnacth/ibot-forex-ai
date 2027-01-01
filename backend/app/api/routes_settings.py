"""User settings + account + audit routes."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..ai import analysis as ai_analysis
from ..ai import engine as ai_engine
from ..config import settings
from ..database import get_db
from ..models import AuditLog, Trade, User
from ..symbols import TIMEFRAMES, SYMBOLS, resolve_symbol, resolve_timeframe
from ..trading.engine import TradingError, ensure_settings, trade_summary, user_settings_dict
from ..util import iso
from .deps import get_client_ip, get_current_user
from .schemas import RiskUpdate, SettingsUpdate

router = APIRouter(prefix="/api", tags=["settings"])


def symbol_catalog() -> list[dict]:
    return [
        {
            "code": s.code, "display": s.display, "base": s.base, "quote": s.quote, "kind": s.kind,
            "digits": s.digits, "pip": s.pip, "contract_size": s.contract_size, "spread_pips": s.spread_pips,
            "commission_per_lot": s.commission_per_lot, "min_lots": s.min_lots, "lot_step": s.lot_step,
            "data_ticker": s.yahoo, "note": s.note,
        }
        for s in SYMBOLS.values()
    ]


def timeframe_catalog() -> list[dict]:
    return [{"code": k, "label": v["label"], "horizon_bars": v["horizon"], "seconds": v["seconds"]} for k, v in TIMEFRAMES.items()]


@router.get("/settings")
def get_settings(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    us = ensure_settings(db, user)
    from ..trading.risk import RiskConfig

    return {
        "settings": user_settings_dict(us),
        "options": {
            "symbols": symbol_catalog(),
            "timeframes": timeframe_catalog(),
            "strategies": [{"code": s, "label": ai_analysis.STRATEGY_LABELS[s]} for s in ai_analysis.STRATEGIES],
            "algorithms": [{"code": a, "label": "Histogram Gradient Boosting (trees)" if a == "hist_gradient_boosting" else "Multinomial Logistic Regression (baseline)"} for a in ai_engine.ALGORITHMS],
            "gateways": [
                {"code": "simulated", "label": "Simulated demo account (internal, no broker)"},
                {"code": "metaapi", "label": "MT4/MT5 via MetaApi.cloud (demo or live)"},
                {"code": "mt5_native", "label": "MT5 desktop terminal (Windows only, native Python API)"},
                {"code": "ea_bridge", "label": "MT4/MT5 via the free iBOT bridge EA (your own MetaTrader terminal)"},
            ],
        },
        "risk_limits": {k: list(v) for k, v in RiskConfig.LIMITS.items()},
        "risk_defaults": RiskConfig().to_dict(),
        "server": settings.public_dict(),
    }


@router.put("/settings")
def update_settings(body: SettingsUpdate, request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    us = ensure_settings(db, user)
    warnings: list[str] = []
    changed: list[str] = []
    if body.pairs is not None:
        codes: list[str] = []
        for p in body.pairs:
            try:
                c = resolve_symbol(p).code
            except KeyError as exc:
                raise HTTPException(status_code=400, detail=exc.args[0] if exc.args else "Invalid value.")
            if c not in codes:
                codes.append(c)
        if not codes:
            raise HTTPException(status_code=400, detail="Select at least one instrument.")
        if len(codes) > len(SYMBOLS):
            raise HTTPException(status_code=400, detail="Too many instruments selected.")
        if codes != list(us.pairs or []):
            us.pairs = codes
            changed.append("pairs")
    if body.timeframe is not None:
        try:
            tf = resolve_timeframe(body.timeframe)
        except KeyError as exc:
            raise HTTPException(status_code=400, detail=exc.args[0] if exc.args else "Invalid value.")
        if tf != us.timeframe:
            us.timeframe = tf
            changed.append("timeframe")
    if body.strategy is not None:
        if body.strategy not in ai_analysis.STRATEGIES:
            raise HTTPException(status_code=400, detail=f"Unknown strategy. Choose one of: {', '.join(ai_analysis.STRATEGIES)}")
        if body.strategy != us.strategy:
            us.strategy = body.strategy
            changed.append("strategy")
    if body.model_algorithm is not None:
        if body.model_algorithm not in ai_engine.ALGORITHMS:
            raise HTTPException(status_code=400, detail=f"Unknown algorithm. Choose one of: {', '.join(ai_engine.ALGORITHMS)}")
        if body.model_algorithm != us.model_algorithm:
            us.model_algorithm = body.model_algorithm
            changed.append("model_algorithm")
    if body.gateway is not None:
        from ..trading.gateways import BrokerManager

        if body.gateway not in ("simulated", "metaapi", "mt5_native", "ea_bridge"):
            raise HTTPException(status_code=400, detail="Unknown gateway.")
        if body.gateway != us.gateway:
            if us.auto_status == "running":
                us.auto_status = "paused"
                warnings.append("Auto trading was paused because the broker gateway changed.")
            us.gateway = body.gateway
            us.live_armed = False
            us.live_armed_at = None
            changed.append("gateway")
            request.app.state.ctx.engine.invalidate_broker_cache()
            db.add(AuditLog(user_id=user.id, action="gateway_changed", detail=f"gateway set to {body.gateway} (live arming cleared)", ip=get_client_ip(request)))
    if body.symbol_prefix is not None:
        us.symbol_prefix = body.symbol_prefix.strip()
        changed.append("symbol_prefix")
    if body.symbol_suffix is not None:
        us.symbol_suffix = body.symbol_suffix.strip()
        changed.append("symbol_suffix")
    if body.notifications is not None:
        allowed = {"trade_open", "trade_close", "signal", "risk_halt", "training"}
        notif = dict(us.notifications or {})
        for k, v in body.notifications.items():
            if k in allowed:
                notif[k] = bool(v)
        us.notifications = notif
        changed.append("notifications")
    if body.risk is not None:
        from ..trading.risk import RiskConfig

        current = RiskConfig.from_dict(us.risk)
        patch = body.risk.model_dump(exclude_none=True)
        errors: list[str] = []
        for key, value in patch.items():
            if key not in RiskConfig.LIMITS:
                continue
            lo, hi = RiskConfig.LIMITS[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not (lo <= float(value) <= hi):
                errors.append(f"{key} must be between {lo} and {hi} (got {value})")
        merged = current.to_dict()
        merged.update(patch)
        candidate = RiskConfig.from_dict(merged)
        errors.extend(candidate.validate())
        if errors:
            raise HTTPException(status_code=400, detail="; ".join(errors))
        us.risk = candidate.to_dict()
        changed.append("risk")
    db.add(AuditLog(user_id=user.id, action="settings_update", detail="changed: " + ", ".join(changed) if changed else "no changes", ip=get_client_ip(request)))
    db.commit()
    return {"ok": True, "settings": user_settings_dict(us), "warnings": warnings}


@router.get("/account")
def account(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ctx = request.app.state.ctx
    us = ensure_settings(db, user)
    snap = ctx.engine.account_snapshot(db, user.id, us)
    db.commit()
    return snap


@router.post("/account/reset-demo")
def reset_demo(request: Request, user: User = Depends(get_current_user)):
    ctx = request.app.state.ctx
    try:
        res = ctx.engine.reset_demo_account(user.id)
    except TradingError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return res


@router.get("/account/performance")
def performance(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    trades = db.execute(select(Trade).where(Trade.user_id == user.id).order_by(Trade.entry_time.asc())).scalars().all()
    summary = trade_summary(trades)
    curve = []
    cum = 0.0
    for t in trades:
        if t.status == "closed" and t.exit_time is not None:
            cum += t.pnl or 0.0
            curve.append({"t": int(t.exit_time.replace(tzinfo=timezone.utc).timestamp()) if t.exit_time.tzinfo is None else int(t.exit_time.timestamp()), "pnl": round(cum, 2)})
    by_symbol: dict[str, dict] = {}
    for t in trades:
        if t.status != "closed":
            continue
        b = by_symbol.setdefault(t.symbol, {"trades": 0, "net_pnl": 0.0, "wins": 0})
        b["trades"] += 1
        b["net_pnl"] = round(b["net_pnl"] + (t.pnl or 0.0), 2)
        if (t.pnl or 0) > 0:
            b["wins"] += 1
    return {"summary": summary, "equity_curve": curve[-400:], "by_symbol": by_symbol}


@router.get("/account/audit")
def audit_logs(limit: int = Query(80, ge=1, le=500), user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.execute(select(AuditLog).where(AuditLog.user_id == user.id).order_by(AuditLog.id.desc()).limit(limit)).scalars().all()
    return {"logs": [{"id": r.id, "action": r.action, "detail": r.detail, "ip": r.ip, "created_at": iso(r.created_at)} for r in rows]}
