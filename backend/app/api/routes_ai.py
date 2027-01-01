"""AI: predictions, training, model lifecycle, adaptive learning routes."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from ..ai import engine as ai_engine
from ..database import get_db
from ..models import AdaptiveState, AuditLog, LearningRecord, ModelVersion, Prediction, TrainingRun, User
from ..symbols import SYMBOLS, resolve_symbol, resolve_timeframe
from ..trading.engine import ensure_settings
from ..util import iso, json_safe
from .deps import get_current_user
from .schemas import RollbackRequest, TrainRequest

router = APIRouter(prefix="/api/ai", tags=["ai"])


def _resolve(symbol: str, timeframe: str) -> tuple[str, str]:
    try:
        return resolve_symbol(symbol).code, resolve_timeframe(timeframe)
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=exc.args[0] if exc.args else "Invalid value.")


@router.get("/status")
def ai_status(request: Request, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    us = ensure_settings(db, user)
    tf = resolve_timeframe(us.timeframe)
    models = []
    for code in (us.pairs or []):
        info = ai_engine.load_active_model(db, code, tf)
        if info is not None:
            m = info.get("metrics") or {}
            models.append({
                "symbol": code, "timeframe": tf, "active": True, "model_id": info["model_id"], "version": info["version"],
                "algorithm": info["algorithm"], "trained_at": iso(info["trained_at"]),
                "oos_accuracy": (m.get("oos") or {}).get("accuracy"),
                "baseline_accuracy": (m.get("baseline") or {}).get("majority_accuracy"),
                "ece": (m.get("oos") or {}).get("ece"),
                "net_return_pct": (m.get("cost_eval") or {}).get("net_return_pct"),
                "horizon_bars": info["horizon"],
            })
        else:
            models.append({"symbol": code, "timeframe": tf, "active": False})
    runs = db.execute(select(TrainingRun).order_by(TrainingRun.id.desc()).limit(8)).scalars().all()
    return {
        "timeframe": tf,
        "strategy": us.strategy,
        "algorithm": us.model_algorithm,
        "models": models,
        "training_runs": [_run_dict(r) for r in runs],
        "engine": {"last_tick_at": iso(request.app.state.ctx.engine.last_tick_at), "last_error": request.app.state.ctx.engine.last_error},
    }


def _run_dict(r: TrainingRun) -> dict:
    return {"id": r.id, "symbol": r.symbol, "timeframe": r.timeframe, "algorithm": r.algorithm, "trigger": r.trigger, "status": r.status, "message": r.message, "model_version_id": r.model_version_id, "created_at": iso(r.created_at), "finished_at": iso(r.finished_at)}


@router.post("/train")
async def train(request: Request, body: TrainRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    us = ensure_settings(db, user)
    code, tf = _resolve(body.symbol, body.timeframe or us.timeframe)
    algorithm = body.algorithm or us.model_algorithm or ai_engine.DEFAULT_ALGORITHM
    if algorithm not in ai_engine.ALGORITHMS:
        raise HTTPException(status_code=400, detail=f"Unknown algorithm. Choose one of: {', '.join(ai_engine.ALGORITHMS)}")
    ctx = request.app.state.ctx
    result = await ai_engine.train_and_register(ctx.market, code, tf, algorithm, trigger="manual")
    if not result.get("ok"):
        raise HTTPException(status_code=503, detail=result.get("error") or "Training failed")
    db.add(AuditLog(user_id=user.id, action="model_trained", detail=f"{code} {tf} {algorithm} v{result['model']['version']}: {'promoted' if result['promoted'] else 'rejected'} - {result.get('notes', '')[:400]}"))
    db.commit()
    ctx.engine._emit("model", {"symbol": code, "timeframe": tf, "model": result.get("model")})
    return {"ok": True, "promoted": result["promoted"], "notes": result.get("notes"), "model": result.get("model"), "symbol": code, "timeframe": tf}


@router.get("/models")
def models(symbol: str | None = None, timeframe: str | None = None, limit: int = Query(50, ge=1, le=200), user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    q = select(ModelVersion).order_by(ModelVersion.id.desc()).limit(limit)
    try:
        if symbol:
            q = q.where(ModelVersion.symbol == resolve_symbol(symbol).code)
        if timeframe:
            q = q.where(ModelVersion.timeframe == resolve_timeframe(timeframe))
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=exc.args[0] if exc.args else "Unknown filter value.")
    rows = db.execute(q).scalars().all()
    return {"models": [ai_engine.model_summary(r) for r in rows]}


@router.get("/models/{model_id}")
def model_detail(model_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    row = db.get(ModelVersion, model_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Model version not found")
    return {"model": {**ai_engine.model_summary(row), "metrics": row.metrics, "config": row.config, "data_start": iso(row.data_start), "data_end": iso(row.data_end), "parent_id": row.parent_id, "n_features": row.n_features}}


@router.post("/rollback")
def rollback(body: RollbackRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    code, tf = _resolve(body.symbol, body.timeframe or ensure_settings(db, user).timeframe)
    res = ai_engine.rollback_model(db, code, tf)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error"))
    db.add(AuditLog(user_id=user.id, action="model_rollback", detail=f"{code} {tf}: active model rolled back from v{res['previous_active']['version']} to v{res['active']['version']}"))
    db.commit()
    return res


@router.get("/training-runs")
def training_runs(limit: int = Query(30, ge=1, le=100), user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.execute(select(TrainingRun).order_by(TrainingRun.id.desc()).limit(limit)).scalars().all()
    return {"runs": [_run_dict(r) for r in rows]}


@router.get("/predictions")
def predictions(symbol: str | None = None, timeframe: str | None = None, limit: int = Query(60, ge=1, le=300), user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    q = select(Prediction).order_by(Prediction.id.desc()).limit(limit)
    try:
        if symbol:
            q = q.where(Prediction.symbol == resolve_symbol(symbol).code)
        if timeframe:
            q = q.where(Prediction.timeframe == resolve_timeframe(timeframe))
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=exc.args[0] if exc.args else "Unknown filter value.")
    rows = db.execute(q).scalars().all()
    return {
        "predictions": [
            {
                "id": r.id, "symbol": r.symbol, "timeframe": r.timeframe, "bar_time": r.bar_time, "created_at": iso(r.created_at),
                "direction": r.direction, "confidence": r.confidence, "probs": r.probs, "model_version_id": r.model_version_id,
                "strategy": r.strategy, "condition": r.condition, "reasons": r.reasons,
            }
            for r in rows
        ]
    }


@router.get("/learning")
def learning(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    total = db.execute(select(func.count(LearningRecord.id))).scalar_one()
    scored = db.execute(select(func.count(LearningRecord.id)).where(LearningRecord.prediction_correct.isnot(None))).scalar_one()
    hits = db.execute(select(func.count(LearningRecord.id)).where(LearningRecord.prediction_correct.is_(True))).scalar_one()
    wins = db.execute(select(func.count(LearningRecord.id)).where(LearningRecord.outcome == "win")).scalar_one()
    losses = db.execute(select(func.count(LearningRecord.id)).where(LearningRecord.outcome == "loss")).scalar_one()
    by_symbol_rows = db.execute(
        select(
            LearningRecord.symbol,
            func.count(LearningRecord.id),
            func.sum(case((LearningRecord.prediction_correct.is_(True), 1), else_=0)),
        ).where(LearningRecord.prediction_correct.isnot(None)).group_by(LearningRecord.symbol)
    ).all()
    by_symbol = [{"symbol": s, "scored": int(n), "correct": int(c or 0), "accuracy": round((c or 0) / n, 4) if n else None} for s, n, c in by_symbol_rows]
    states = db.execute(select(AdaptiveState).order_by(AdaptiveState.symbol, AdaptiveState.timeframe)).scalars().all()
    recent = db.execute(select(LearningRecord).order_by(LearningRecord.id.desc()).limit(40)).scalars().all()
    return {
        "summary": {
            "records": int(total), "scored_predictions": int(scored), "correct_predictions": int(hits),
            "direction_accuracy": round(hits / scored, 4) if scored else None,
            "wins": int(wins), "losses": int(losses),
            "win_rate": round(wins / (wins + losses), 4) if (wins + losses) else None,
            "note": "Direction accuracy compares the AI direction attached to each closed trade with the actual price direction when it closed. Trades without an AI direction are counted for outcomes but not for accuracy.",
        },
        "by_symbol": by_symbol,
        "adaptive_states": [
            {
                "symbol": s.symbol, "timeframe": s.timeframe, "completed_trades": s.completed_trades,
                "last_train_at": iso(s.last_train_at), "last_attempt_at": iso(s.last_attempt_at),
                "last_promoted_at": iso(s.last_promoted_at), "last_error": s.last_error, "updated_at": iso(s.updated_at),
            }
            for s in states
        ],
        "recent": [
            {
                "id": r.id, "trade_id": r.trade_id, "symbol": r.symbol, "timeframe": r.timeframe, "predicted_direction": r.predicted_direction,
                "confidence": r.confidence, "actual_direction": r.actual_direction, "actual_return_pct": r.actual_return_pct,
                "outcome": r.outcome, "prediction_correct": r.prediction_correct, "market_condition": r.market_condition,
                "model_version_id": r.model_version_id, "created_at": iso(r.created_at),
            }
            for r in recent
        ],
    }


@router.get("/adaptive")
def adaptive(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    states = db.execute(select(AdaptiveState)).scalars().all()
    out = []
    for s in states:
        active = db.execute(select(ModelVersion).where(ModelVersion.symbol == s.symbol, ModelVersion.timeframe == s.timeframe, ModelVersion.status == "active").limit(1)).scalar_one_or_none()
        out.append({
            "symbol": s.symbol, "timeframe": s.timeframe, "completed_trades": s.completed_trades,
            "last_train_at": iso(s.last_train_at), "last_attempt_at": iso(s.last_attempt_at), "last_promoted_at": iso(s.last_promoted_at),
            "last_error": s.last_error, "active_version": active.version if active else None,
        })
    return {"states": out, "note": "Models are retrained automatically after enough closed trades, after a time interval, and whenever new market data accumulates. A retrained candidate is only promoted if it passes the out-of-sample promotion gate."}
