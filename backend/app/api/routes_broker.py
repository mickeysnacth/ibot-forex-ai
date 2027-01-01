"""Broker gateway routes (MT4/MT5 via MetaApi, the free EA bridge, native MT5, plus simulated)."""
from __future__ import annotations

import asyncio
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..database import get_db
from ..models import EABridgeKey, AuditLog, Trade, User
from ..trading.engine import ensure_settings, trade_dict, user_settings_dict
from ..trading.gateways import BrokerError, map_broker_symbol
from ..util import iso
from .deps import get_client_ip, get_current_user
from .schemas import BrokerTestRequest

router = APIRouter(prefix="/api/broker", tags=["broker"])


@router.get("/status")
async def broker_status(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ctx = request.app.state.ctx
    us = ensure_settings(db, user)
    configured = ctx.brokers.configured_kinds()
    out: dict = {
        "active_gateway": us.gateway,
        "configured": configured,
        "live_armed": bool(us.live_armed),
        "allow_live_trading": settings.allow_live_trading,
        "allow_broker_demo_trading": settings.allow_broker_demo_trading,
        "platform_support": {
            "MT4": "via the free iBOT bridge EA in your own MT4 terminal, or MetaApi.cloud",
            "MT5": "via the free iBOT bridge EA in your own MT5 terminal, via MetaApi.cloud, or the native MetaTrader5 Python package on Windows",
        },
        "gateways": [
            {"code": "simulated", "label": "Simulated demo account", "configured": configured["simulated"]["configured"], "reason": configured["simulated"]["reason"], "platforms": ["SIM"]},
            {"code": "metaapi", "label": "MetaApi.cloud (MT4 & MT5)", "configured": configured["metaapi"]["configured"], "reason": configured["metaapi"]["reason"], "platforms": ["MT4", "MT5"]},
            {"code": "mt5_native", "label": "MetaTrader5 terminal (native, Windows)", "configured": configured["mt5_native"]["configured"], "reason": configured["mt5_native"]["reason"], "platforms": ["MT5"]},
            {"code": "ea_bridge", "label": "iBOT bridge EA (MT4 & MT5, free)", "configured": configured["ea_bridge"]["configured"], "reason": configured["ea_bridge"]["reason"], "platforms": ["MT4", "MT5"]},
        ],
        "ea": {**ctx.brokers.ea.snapshot(user.id), "key_ready": db.get(EABridgeKey, user.id) is not None},
    }
    if us.gateway == "simulated":
        snap = ctx.engine.account_snapshot(db, user.id, us)
        out["connection"] = {"ok": True, "account": snap.get("account"), "error": None}
        open_trades = db.execute(select(Trade).where(Trade.user_id == user.id, Trade.gateway == "simulated", Trade.status == "open")).scalars().all()
        policy = ctx.engine._policy(us)
        out["positions"] = [trade_dict(t, ctx.engine.quote_for(user.id, policy, t.symbol)) for t in open_trades]
        return out
    try:
        gw = ctx.brokers.get(us.gateway, user.id)
        acct = await asyncio.to_thread(ctx.engine._remote_account, gw, True)
        positions = await asyncio.to_thread(ctx.engine._remote_positions, gw, True)
        policy = ctx.engine._policy(us)
        open_trades = db.execute(select(Trade).where(Trade.user_id == user.id, Trade.gateway == us.gateway, Trade.status == "open")).scalars().all()
        trade_by_pos = {str(t.broker_position_id): t for t in open_trades if t.broker_position_id}
        pos_out = []
        for p in positions:
            t = trade_by_pos.get(str(p.id))
            pos_out.append({**p.to_dict(), "app_symbol": map_broker_symbol(p.symbol, us.symbol_prefix, us.symbol_suffix), "bot_managed": t is not None, "trade_id": t.id if t else None})
        out["connection"] = {"ok": True, "account": acct.to_dict(), "error": None}
        out["positions"] = pos_out
    except BrokerError as exc:
        out["connection"] = {"ok": False, "account": None, "error": str(exc)}
        out["positions"] = []
    return out


@router.post("/test")
async def broker_test(request: Request, body: BrokerTestRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ctx = request.app.state.ctx
    kind = body.gateway
    t0 = time.monotonic()
    if kind == "simulated":
        snap = ctx.engine.account_snapshot(db, user.id)
        db.add(AuditLog(user_id=user.id, action="broker_test", detail="simulated gateway OK", ip=get_client_ip(request)))
        db.commit()
        return {"ok": True, "gateway": kind, "elapsed_ms": int((time.monotonic() - t0) * 1000), "account": snap.get("account"), "error": None}
    if kind not in ("metaapi", "mt5_native", "ea_bridge"):
        raise HTTPException(status_code=400, detail="Unknown gateway")
    try:
        gw = ctx.brokers.get(kind, user.id)

        def _probe():
            acct = gw.account_info()
            pos = gw.positions()
            return acct, pos

        acct, positions = await asyncio.to_thread(_probe)
        ctx.engine.invalidate_broker_cache()
        elapsed = int((time.monotonic() - t0) * 1000)
        db.add(AuditLog(user_id=user.id, action="broker_test", detail=f"{kind} OK: {acct.platform} {acct.login}@{acct.server} ({'demo' if acct.is_demo else 'live/unknown'}), {len(positions)} positions", ip=get_client_ip(request)))
        db.commit()
        return {"ok": True, "gateway": kind, "elapsed_ms": elapsed, "account": acct.to_dict(), "positions": len(positions), "error": None}
    except BrokerError as exc:
        if kind != "ea_bridge":
            ctx.brokers.invalidate(kind)
        elapsed = int((time.monotonic() - t0) * 1000)
        db.add(AuditLog(user_id=user.id, action="broker_test", detail=f"{kind} FAILED: {exc}", ip=get_client_ip(request)))
        db.commit()
        return {"ok": False, "gateway": kind, "elapsed_ms": elapsed, "account": None, "error": str(exc)}


@router.post("/disconnect")
async def broker_disconnect(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ctx = request.app.state.ctx
    us = ensure_settings(db, user)
    old = us.gateway
    await asyncio.to_thread(ctx.brokers.invalidate)
    ctx.engine.invalidate_broker_cache()
    if us.auto_status == "running":
        await asyncio.to_thread(ctx.engine.pause_auto, user.id)
    db.add(AuditLog(user_id=user.id, action="broker_disconnect", detail=f"gateway {old} disconnected (cached session cleared); switch gateway in settings to use another account", ip=get_client_ip(request)))
    db.commit()
    return {"ok": True, "gateway": old, "note": "Broker session cache cleared. Live orders were not affected; open positions remain at the broker."}
