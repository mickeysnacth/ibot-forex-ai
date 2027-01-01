"""Backtest routes."""
from __future__ import annotations

import asyncio
import threading

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..ai import engine as ai_engine
from ..database import get_db
from ..models import AuditLog, BacktestRun, User
from ..symbols import resolve_symbol, resolve_timeframe
from ..trading.backtest import STRATEGIES, run_backtest
from ..trading.engine import ensure_settings
from ..trading.risk import RiskConfig
from ..util import iso
from .deps import get_current_user
from .schemas import BacktestRequest

router = APIRouter(prefix="/api/backtest", tags=["backtest"])
_lock = threading.Lock()


@router.post("/run")
async def run(request: Request, body: BacktestRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not _lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="A backtest is already running. Please wait for it to finish.")
    try:
        us = ensure_settings(db, user)
        try:
            tf = resolve_timeframe(body.timeframe or us.timeframe)
        except KeyError as exc:
            raise HTTPException(status_code=400, detail=exc.args[0] if exc.args else "Unknown timeframe.")
        symbols = body.symbols or list(us.pairs or [])
        if not symbols:
            raise HTTPException(status_code=400, detail="Select at least one symbol.")
        codes = []
        for s in symbols:
            try:
                c = resolve_symbol(s).code
            except KeyError as exc:
                raise HTTPException(status_code=400, detail=exc.args[0] if exc.args else "Invalid value.")
            if c not in codes:
                codes.append(c)
        if body.strategy not in STRATEGIES:
            raise HTTPException(status_code=400, detail=f"Unknown strategy. Choose one of: {', '.join(STRATEGIES)}")
        algorithm = body.algorithm or us.model_algorithm or ai_engine.DEFAULT_ALGORITHM
        if algorithm not in ai_engine.ALGORITHMS:
            raise HTTPException(status_code=400, detail="Unknown model algorithm.")
        risk = RiskConfig.from_dict(us.risk)
        ctx = request.app.state.ctx
        try:
            result = await run_backtest(ctx.market, user.id, codes, tf, body.strategy, risk, body.initial_balance, algorithm, body.test_frac)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        db.add(AuditLog(user_id=user.id, action="backtest_run", detail=f"{body.strategy} on {', '.join(codes)} {tf}: net {result['portfolio']['net_pnl']} USD, {result['portfolio']['trades']} trades"))
        db.commit()
        return {"ok": True, "result": result}
    finally:
        _lock.release()


@router.get("/history")
def history(limit: int = Query(20, ge=1, le=100), user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.execute(select(BacktestRun).where(BacktestRun.user_id == user.id).order_by(BacktestRun.id.desc()).limit(limit)).scalars().all()
    out = []
    for r in rows:
        res = r.result or {}
        out.append({
            "id": r.id, "strategy": r.strategy, "timeframe": r.timeframe, "symbols": r.symbols, "created_at": iso(r.created_at),
            "portfolio": res.get("portfolio"), "data_source": r.data_source,
        })
    return {"runs": out}


@router.get("/{run_id}")
def detail(run_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    row = db.get(BacktestRun, run_id)
    if row is None or row.user_id != user.id:
        raise HTTPException(status_code=404, detail="Backtest not found")
    return {"id": row.id, "strategy": row.strategy, "timeframe": row.timeframe, "symbols": row.symbols, "params": row.params, "created_at": iso(row.created_at), "data_source": row.data_source, "result": row.result}
