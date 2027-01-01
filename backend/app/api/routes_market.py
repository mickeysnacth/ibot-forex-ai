"""Market data + live technical analysis routes."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from ..ai import analysis as ai_analysis
from ..ai import engine as ai_engine
from ..database import get_db
from ..market.service import load_candle_source, load_candles
from ..models import User
from ..symbols import SYMBOLS, TIMEFRAMES, resolve_symbol, resolve_timeframe
from ..trading.engine import ensure_settings, user_settings_dict
from ..util import iso
from datetime import datetime, timezone
from .deps import get_current_user
from .routes_settings import symbol_catalog, timeframe_catalog

router = APIRouter(prefix="/api/market", tags=["market"])


@router.get("/symbols")
def symbols():
    return {"symbols": symbol_catalog(), "timeframes": timeframe_catalog(), "default_symbols": ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "XAUUSD"]}


@router.get("/candles")
async def candles(request: Request, symbol: str, timeframe: str = "H1", limit: int = Query(300, ge=20, le=2000), user: User = Depends(get_current_user)):
    try:
        code = resolve_symbol(symbol).code
        tf = resolve_timeframe(timeframe)
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=exc.args[0] if exc.args else "Invalid value.")
    ctx = request.app.state.ctx
    try:
        rows, source = await ctx.market.get_candles(code, tf)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Market data unavailable: {exc}")
    spec = SYMBOLS[code]
    return {
        "symbol": code, "display": spec.display, "timeframe": tf, "source": source,
        "digits": spec.digits, "pip": spec.pip, "spread_pips": spec.spread_pips,
        "candles": [{"t": r["ts"], "o": r["open"], "h": r["high"], "l": r["low"], "c": r["close"], "v": r.get("volume", 0)} for r in rows[-limit:]],
        "total_bars": len(rows),
        "note": "Closed bars only. Free sources are delayed and spreads are modeled." if "yahoo" in source or "sample" in source or "synthetic" in source else "Source: connected broker feed.",
    }


@router.get("/quote")
async def quote(request: Request, symbol: str, timeframe: str | None = None, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        code = resolve_symbol(symbol).code
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=exc.args[0] if exc.args else "Invalid value.")
    ctx = request.app.state.ctx
    us = ensure_settings(db, user)
    policy = ctx.engine._policy(us)
    try:
        tf = resolve_timeframe(timeframe or us.timeframe)
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=exc.args[0] if exc.args else "Unknown timeframe.")
    if policy["gateway"] == "simulated":
        try:
            q = await ctx.market.get_quote(code, tf)
        except Exception as exc:
            q = ctx.engine._sim_quote(code, tf)
            if q is None:
                raise HTTPException(status_code=503, detail=f"No price available: {exc}")
        return {"quote": q}
    try:
        gw = ctx.brokers.get(policy["gateway"], user.id)
        q = await asyncio.to_thread(ctx.engine._remote_quote, gw, user.id, code, policy)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Broker quote unavailable: {exc}")
    if q is None:
        raise HTTPException(status_code=503, detail="Broker quote unavailable for this symbol.")
    return {"quote": q}


@router.get("/analysis")
async def analysis(request: Request, symbol: str, timeframe: str | None = None, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        code = resolve_symbol(symbol).code
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=exc.args[0] if exc.args else "Invalid value.")
    us = ensure_settings(db, user)
    policy = ctx_policy(request, db, user)
    try:
        tf = resolve_timeframe(timeframe or us.timeframe)
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=exc.args[0] if exc.args else "Unknown timeframe.")
    ctx = request.app.state.ctx
    try:
        rows, source = await ctx.market.get_candles(code, tf)
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f"Market data unavailable: {exc}")
    an = ai_analysis.analyze(code, tf, rows)
    info = ai_engine.load_active_model(db, code, tf)
    prediction = ai_engine.predict_from_candles(info, rows) if info is not None else None
    decision = ai_analysis.apply_strategy(policy["strategy"], prediction, an if an.get("ok") else None, info)
    model_meta = None
    if info is not None:
        m = info.get("metrics") or {}
        model_meta = {
            "id": info["model_id"], "version": info["version"], "algorithm": info["algorithm"],
            "trained_at": iso(info["trained_at"]), "horizon_bars": info["horizon"],
            "oos_accuracy": (m.get("oos") or {}).get("accuracy"),
            "oos_ece": (m.get("oos") or {}).get("ece"),
            "baseline_accuracy": (m.get("baseline") or {}).get("majority_accuracy"),
        }
    return {
        "symbol": code, "timeframe": tf, "source": source, "last_bar_time": rows[-1]["ts"] if rows else None,
        "last_bar_time_iso": iso(datetime.fromtimestamp(rows[-1]["ts"], tz=timezone.utc)) if rows else None,
        "analysis": an, "prediction": prediction, "decision": decision, "model": model_meta,
    }


def ctx_policy(request: Request, db: Session, user: User) -> dict:
    us = ensure_settings(db, user)
    return request.app.state.ctx.engine._policy(us)


@router.get("/status")
async def market_status(request: Request, user: User = Depends(get_current_user)):
    ctx = request.app.state.ctx
    st = await ctx.market.status()
    return {"market": st}
