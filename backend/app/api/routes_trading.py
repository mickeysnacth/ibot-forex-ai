"""Trading routes: status, auto-trading control, manual trades, signals."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import Signal, Trade, User
from ..symbols import resolve_timeframe
from ..trading.engine import TradingError, ensure_settings, trade_dict, trade_summary, user_settings_dict
from ..util import iso
from .deps import get_current_user
from .schemas import ArmLiveRequest, TradeOpenRequest

router = APIRouter(prefix="/api/trading", tags=["trading"])


@router.get("/status")
def status(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ctx = request.app.state.ctx
    us = ensure_settings(db, user)
    snap = ctx.engine.account_snapshot(db, user.id, us)
    policy = ctx.engine._policy(us)
    open_trades = db.execute(select(Trade).where(Trade.user_id == user.id, Trade.gateway == policy["gateway"], Trade.status == "open")).scalars().all()
    trades = [trade_dict(t, ctx.engine.quote_for(user.id, policy, t.symbol) if t.gateway == "simulated" else ctx.engine._remote_quotes.get((user.id, t.symbol))) for t in open_trades]
    broker_positions = []
    if policy["gateway"] != "simulated":
        try:
            gw = ctx.brokers.get(policy["gateway"], user.id)
            for p in ctx.engine._remote_positions(gw, refresh=False):
                broker_positions.append({**p.to_dict(), "bot_managed": any(t.broker_position_id and str(t.broker_position_id) == str(p.id) for t in open_trades)})
        except Exception:
            pass
    db.commit()
    return {
        "account": snap,
        "settings": user_settings_dict(us),
        "policy": {"gateway": policy["gateway"], "strategy": policy["strategy"], "timeframe": policy["timeframe"], "pairs": policy["pairs"], "risk": policy["risk"].to_dict()},
        "open_trades": trades,
        "broker_positions": broker_positions,
        "auto_status": us.auto_status,
        "halt": snap.get("halt"),
        "engine": {"last_tick_at": iso(ctx.engine.last_tick_at), "last_error": ctx.engine.last_error, "running": ctx.engine._thread is not None and ctx.engine._thread.is_alive()},
        "server": {"allow_live_trading": ctx.settings.allow_live_trading, "allow_broker_demo_trading": ctx.settings.allow_broker_demo_trading, "allow_simulated_trading": ctx.settings.allow_simulated_trading},
    }


def _run(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except TradingError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/auto/start")
async def auto_start(request: Request, user: User = Depends(get_current_user)):
    ctx = request.app.state.ctx
    try:
        res = await asyncio.to_thread(ctx.engine.start_auto, user.id)
    except TradingError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    ctx.engine._emit("auto_status", {"user_id": user.id, "auto_status": res["auto_status"]})
    return res


@router.post("/auto/pause")
async def auto_pause(request: Request, user: User = Depends(get_current_user)):
    ctx = request.app.state.ctx
    try:
        return await asyncio.to_thread(ctx.engine.pause_auto, user.id)
    except TradingError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/auto/stop")
async def auto_stop(request: Request, user: User = Depends(get_current_user)):
    ctx = request.app.state.ctx
    try:
        return await asyncio.to_thread(ctx.engine.stop_auto, user.id)
    except TradingError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/auto/emergency-stop")
async def auto_emergency_stop(request: Request, user: User = Depends(get_current_user)):
    ctx = request.app.state.ctx
    try:
        return await asyncio.to_thread(ctx.engine.emergency_stop, user.id)
    except TradingError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/arm-live")
async def arm_live(request: Request, body: ArmLiveRequest, user: User = Depends(get_current_user)):
    ctx = request.app.state.ctx
    try:
        return await asyncio.to_thread(ctx.engine.arm_live, user.id, body.confirm)
    except TradingError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/disarm-live")
async def disarm_live(request: Request, user: User = Depends(get_current_user)):
    ctx = request.app.state.ctx
    try:
        return await asyncio.to_thread(ctx.engine.disarm_live, user.id)
    except TradingError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/trades")
def trades(request: Request, status: str | None = None, limit: int = Query(100, ge=1, le=500), user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ctx = request.app.state.ctx
    us = ensure_settings(db, user)
    policy = ctx.engine._policy(us)
    q = select(Trade).where(Trade.user_id == user.id).order_by(Trade.entry_time.desc()).limit(limit)
    if status in ("open", "closed"):
        q = q.where(Trade.status == status)
    rows = db.execute(q).scalars().all()
    out = []
    for t in rows:
        q_ = ctx.engine.quote_for(user.id, policy, t.symbol) if t.gateway == "simulated" else ctx.engine._remote_quotes.get((user.id, t.symbol))
        out.append(trade_dict(t, q_))
    all_rows = db.execute(select(Trade).where(Trade.user_id == user.id)).scalars().all()
    return {"trades": out, "summary": trade_summary(all_rows)}


@router.post("/trades")
async def open_trade(request: Request, body: TradeOpenRequest, user: User = Depends(get_current_user)):
    ctx = request.app.state.ctx
    try:
        res = await asyncio.to_thread(
            ctx.engine.open_trade, user.id, body.symbol, body.side, body.lots, body.use_risk_sizing,
            body.stop_loss, body.take_profit, body.live_confirm,
        )
    except TradingError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return res


@router.post("/trades/{trade_id}/close")
async def close_trade(trade_id: str, request: Request, user: User = Depends(get_current_user)):
    ctx = request.app.state.ctx
    try:
        return await asyncio.to_thread(ctx.engine.close_trade, user.id, trade_id)
    except TradingError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/close-all")
async def close_all(request: Request, user: User = Depends(get_current_user)):
    ctx = request.app.state.ctx
    try:
        return await asyncio.to_thread(ctx.engine.close_all, user.id, "close_all")
    except TradingError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/signals")
def signals(symbol: str | None = None, limit: int = Query(60, ge=1, le=300), user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    q = select(Signal).where(Signal.user_id == user.id).order_by(Signal.id.desc()).limit(limit)
    if symbol:
        q = q.where(Signal.symbol == symbol.upper())
    rows = db.execute(q).scalars().all()
    return {
        "signals": [
            {
                "id": s.id, "symbol": s.symbol, "timeframe": s.timeframe, "direction": s.direction, "confidence": s.confidence,
                "strategy": s.strategy, "entry": s.entry, "stop_loss": s.stop_loss, "take_profit": s.take_profit, "lots": s.lots,
                "status": s.status, "reason": s.reason, "trade_id": s.trade_id, "model_version_id": s.model_version_id,
                "condition": s.condition, "created_at": iso(s.created_at),
            }
            for s in rows
        ]
    }
