"""System health, disclosures and WebSocket event stream."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Query, Request, WebSocket, WebSocketDisconnect
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..ai.engine import ALGORITHMS
from ..config import settings
from ..database import get_db, session_scope
from ..models import ModelVersion, Trade, User, RevokedToken
from ..services.security import decode_access_token
from ..trading.backtest import STRATEGIES
from ..util import iso, utcnow
from .deps import get_current_user
from .routes_settings import symbol_catalog, timeframe_catalog

router = APIRouter(tags=["system"])
STARTED_AT = time.time()
STARTED_DT = datetime.fromtimestamp(STARTED_AT, tz=timezone.utc)
VERSION = "1.0.0"

DISCLOSURES = [
    "Market data: Yahoo Finance chart data is delayed and not tick-accurate; bid/ask spreads are modeled from the configured spread, not observed. Bundled sample CSVs are historical Yahoo data. 'Synthetic' data is generated and clearly labelled; it is never presented as live.",
    "Broker data: when a MetaApi or native MT5 gateway is connected, quotes, candles, account values and positions come from your broker account and are labelled as such.",
    "AI/ML: models are trained on historical bars with an expanding walk-forward evaluation and temperature calibration. Reported accuracy, calibration error and cost-aware returns are out-of-sample estimates on historical data. They are not guarantees and do not constitute financial advice.",
    "Simulated account: the internal demo account fills at the mid price with configured spread + commission costs and has no slippage or swap; it is for product testing only.",
    "Live trading: real orders are sent to your broker only when ALLOW_LIVE_TRADING=true on the server, the account is not identified as a demo account, live trading is armed in the UI by typing LIVE, and auto trading is started. You are responsible for all live orders.",
]


@router.get("/api/health")
def health(request: Request):
    ctx = getattr(request.app.state, "ctx", None)
    return {
        "status": "ok",
        "version": VERSION,
        "uptime_seconds": int(time.time() - STARTED_AT),
        "engine_running": bool(ctx and ctx.engine._thread is not None and ctx.engine._thread.is_alive()),
        "websocket_clients": ctx.hub.client_count if ctx else 0,
        "time": iso(utcnow()),
    }


@router.get("/api/system/status")
async def system_status(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    ctx = request.app.state.ctx
    market = await ctx.market.status()
    counts = {
        "users": db.execute(select(func.count(User.id))).scalar_one(),
        "trades": db.execute(select(func.count(Trade.id))).scalar_one(),
        "models": db.execute(select(func.count(ModelVersion.id))).scalar_one(),
    }
    return {
        "version": VERSION,
        "started_at": iso(STARTED_DT),
        "uptime_seconds": int(time.time() - STARTED_AT),
        "market": market,
        "engine": {"running": ctx.engine._thread is not None and ctx.engine._thread.is_alive(), "last_tick_at": iso(ctx.engine.last_tick_at), "last_error": ctx.engine.last_error, "adaptive_enabled": ctx.engine.adaptive_enabled},
        "hub": {"clients": ctx.hub.client_count},
        "counts": counts,
        "config": settings.public_dict(),
        "options": {"symbols": symbol_catalog(), "timeframes": timeframe_catalog(), "strategies": STRATEGIES, "algorithms": list(ALGORITHMS)},
        "disclosures": DISCLOSURES,
    }


@router.get("/api/disclosures")
def disclosures():
    return {"disclosures": DISCLOSURES, "version": VERSION}


@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket, token: str | None = Query(default=None)):
    if not token:
        await websocket.close(code=4401)
        return
    try:
        payload = decode_access_token(token)
        user_id = int(payload.get("sub"))
    except Exception:
        await websocket.close(code=4401)
        return
    jti = payload.get("jti")
    with session_scope() as db:
        user = db.get(User, user_id)
        if user is None or not user.is_active:
            await websocket.close(code=4401)
            return
        if jti and db.get(RevokedToken, str(jti)) is not None:
            await websocket.close(code=4401)
            return
    ctx = websocket.app.state.ctx
    hub = ctx.hub
    await websocket.accept()
    queue = hub.register(websocket)
    try:
        # initial snapshot so a fresh client renders immediately
        from ..trading.engine import ensure_settings, user_settings_dict

        with session_scope() as db:
            us = ensure_settings(db, db.get(User, user_id))
            snap = ctx.engine.account_snapshot(db, user_id, us)
            settings_payload = user_settings_dict(us)
        await websocket.send_json({"type": "hello", "data": {"user_id": user_id, "account": snap, "settings": settings_payload, "time": iso(utcnow())}})
        sender = asyncio.create_task(hub.sender(websocket, queue))

        async def receiver():
            while True:
                msg = await websocket.receive_text()
                if msg == "ping":
                    await websocket.send_json({"type": "pong", "data": {"time": iso(utcnow())}})

        recv = asyncio.create_task(receiver())
        done, pending = await asyncio.wait({sender, recv}, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        hub.unregister(websocket)
