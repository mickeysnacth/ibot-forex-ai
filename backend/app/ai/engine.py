"""ML model lifecycle: walk-forward evaluation, calibration, promotion gate,
artifact storage, caching, prediction and rollback."""
from __future__ import annotations

import asyncio
import hashlib
import math
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import joblib
import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import database
from ..config import settings
from ..models import AdaptiveState, ModelVersion, TrainingRun
from ..symbols import TIMEFRAMES, SYMBOLS, resolve_symbol, resolve_timeframe
from ..util import iso, json_safe, utcnow
from . import features as feat
from .numpy_ml import (
    CLASSES,
    CalibratedClassifier,
    HistGradientBoostingClassifier,
    LogisticRegressionClassifier,
    TemperatureCalibrator,
    accuracy,
    classification_metrics,
    log_loss,
    softmax,
)

ALGORITHMS = {
    "hist_gradient_boosting": {
        "n_estimators": 140,
        "learning_rate": 0.07,
        "max_depth": 3,
        "min_samples_leaf": 40,
        "l2_regularization": 1.0,
        "max_bins": 64,
        "subsample": 0.85,
        "early_stopping_rounds": 15,
    },
    "logistic": {"l2": 0.05, "learning_rate": 0.06, "epochs": 320, "early_stopping_rounds": 15},
}
DEFAULT_ALGORITHM = "hist_gradient_boosting"
WALK_FORWARD_FOLDS = 4
INITIAL_TRAIN_FRAC = 0.45
MIN_SAMPLES = 300
MIN_CLASS_SAMPLES = 20
OOS_MIN_CONFIDENCE = 0.55
OVERFIT_GAP_LIMIT = 0.20

_train_lock = threading.Lock()


def make_estimator(algorithm: str):
    hp = dict(ALGORITHMS.get(algorithm, ALGORITHMS[DEFAULT_ALGORITHM]))
    hp.pop("early_stopping_rounds", None)
    if algorithm == "logistic":
        return LogisticRegressionClassifier(**hp), ALGORITHMS["logistic"]
    return HistGradientBoostingClassifier(**hp), ALGORITHMS["hist_gradient_boosting"]


def _fit_calibrated(X_fit, y_fit, X_val, y_val, X_cal, y_cal, algorithm: str):
    est, hp = make_estimator(algorithm)
    es_rounds = hp.get("early_stopping_rounds")
    if X_val is not None and len(X_val) >= 30:
        est.fit(X_fit, y_fit, eval_set=(X_val, y_val), early_stopping_rounds=es_rounds)
    else:
        est.fit(X_fit, y_fit)
    calibrator = TemperatureCalibrator()
    if X_cal is not None and len(X_cal) >= 30:
        logits = est.decision_function(X_cal)
        calibrator.fit(logits, y_cal)
    return est, calibrator


def _cost_aware_eval(probs: np.ndarray, y: np.ndarray, future_returns: np.ndarray, bands: np.ndarray, min_conf: float) -> dict:
    """Evaluate the directional signals on out-of-sample bars, net of costs.

    Uses forward returns over the prediction horizon (overlapping windows),
    which estimates statistical edge, not an executable track record.
    """
    pred = np.argmax(probs, axis=1)
    conf = np.max(probs, axis=1)
    pnls = []
    wins = 0
    gross_sum = 0.0
    for i in range(len(y)):
        if conf[i] < min_conf or pred[i] == 1:
            continue
        direction = 1.0 if pred[i] == 2 else -1.0
        cost = bands[i] / 1.5  # round-trip cost fraction (spread + commission)
        gross = direction * future_returns[i]
        net = gross - cost
        pnls.append(net)
        gross_sum += gross
        if net > 0:
            wins += 1
    n = len(pnls)
    arr = np.asarray(pnls, dtype=np.float64) if pnls else np.zeros(0)
    if n == 0:
        return {
            "min_confidence": min_conf, "signals": 0, "win_rate": None, "avg_return_pct": None,
            "net_return_pct": 0.0, "gross_return_pct": 0.0, "profit_factor": None, "max_drawdown_pct": 0.0,
            "buy_hold_return_pct": round(float(future_returns.sum()) * 100, 4) if len(future_returns) else 0.0,
            "note": "No out-of-sample bars met the confidence threshold.",
        }
    equity = np.cumsum(arr)
    peak = np.maximum.accumulate(np.concatenate([[0.0], equity]))[1:]
    dd = equity - peak
    max_dd_pct = float(-dd.min() * 100) if len(dd) else 0.0
    gains = arr[arr > 0].sum()
    losses = -arr[arr < 0].sum()
    return {
        "min_confidence": min_conf,
        "signals": int(n),
        "win_rate": round(wins / n, 4),
        "avg_return_pct": round(float(arr.mean()) * 100, 4),
        "net_return_pct": round(float(arr.sum()) * 100, 4),
        "gross_return_pct": round(gross_sum * 100, 4),
        "profit_factor": round(float(gains / losses), 4) if losses > 0 else None,
        "max_drawdown_pct": round(max_dd_pct, 4),
        "buy_hold_return_pct": round(float(future_returns.sum()) * 100, 4),
        "note": "Sum of forward horizon returns on overlapping bars, net of spread+commission model. Statistical estimate, not investment performance.",
    }


def _majority_baseline(y_train: np.ndarray, y_test: np.ndarray) -> dict:
    counts = np.bincount(y_train, minlength=3).astype(np.float64)
    priors = counts / max(counts.sum(), 1.0)
    majority = int(np.argmax(priors))
    probs = np.tile(priors, (len(y_test), 1))
    return {
        "majority_class": CLASSES[majority],
        "accuracy": float(np.mean(y_test == majority)) if len(y_test) else 0.0,
        "log_loss": log_loss(probs, y_test) if len(y_test) else 0.0,
    }


def walk_forward_predictions(X: np.ndarray, y: np.ndarray, future_returns: np.ndarray, bands: np.ndarray, algorithm: str, n_folds: int = WALK_FORWARD_FOLDS, initial_frac: float = INITIAL_TRAIN_FRAC) -> dict:
    """Expanding-window walk-forward evaluation. Returns oos probs + fold details."""
    n = len(y)
    start = int(n * initial_frac)
    if n - start < n_folds * 10:
        start = max(int(n * 0.7), n - n_folds * 10)
    fold_size = max(10, (n - start) // n_folds)
    oos_probs: list[np.ndarray] = []
    oos_index: list[int] = []
    folds: list[dict] = []
    oos_slices: list[tuple[int, int]] = []
    for f in range(n_folds):
        tr_end = start + f * fold_size
        te_end = min(n, tr_end + fold_size) if f < n_folds - 1 else n
        if te_end <= tr_end or tr_end < 60:
            continue
        X_tr, y_tr = X[:tr_end], y[:tr_end]
        X_te, y_te = X[tr_end:te_end], y[tr_end:te_end]
        if len(np.unique(y_tr)) < 2 or len(y_te) == 0:
            continue
        n_tr = len(y_tr)
        fit_end = int(n_tr * 0.80)
        val_end = int(n_tr * 0.90)
        if n_tr >= 300:
            X_fit, y_fit = X_tr[:fit_end], y_tr[:fit_end]
            X_val, y_val = X_tr[fit_end:val_end], y_tr[fit_end:val_end]
            X_cal, y_cal = X_tr[val_end:], y_tr[val_end:]
        else:
            X_fit, y_fit = X_tr[: int(n_tr * 0.85)], y_tr[: int(n_tr * 0.85)]
            X_val = y_val = None
            X_cal, y_cal = X_tr[int(n_tr * 0.85) :], y_tr[int(n_tr * 0.85) :]
        est, cal = _fit_calibrated(X_fit, y_fit, X_val, y_val, X_cal, y_cal, algorithm)
        probs_te = cal.transform(est.decision_function(X_te))
        probs_tr = cal.transform(est.decision_function(X_fit))
        base = _majority_baseline(y_tr, y_te)
        m_te = classification_metrics(probs_te, y_te)
        folds.append(
            {
                "fold": f + 1,
                "train_bars": int(tr_end),
                "test_bars": int(te_end - tr_end),
                "test_start": None,
                "test_end": None,
                "accuracy": m_te["accuracy"],
                "balanced_accuracy": m_te["balanced_accuracy"],
                "log_loss": m_te["log_loss"],
                "ece": m_te["ece"],
                "baseline_accuracy": round(base["accuracy"], 4),
                "baseline_log_loss": round(base["log_loss"], 4),
                "train_accuracy": round(accuracy(probs_tr, y_fit), 4),
                "train_log_loss": round(log_loss(probs_tr, y_fit), 4),
                "pred_distribution": {
                    CLASSES[c]: int((np.argmax(probs_te, axis=1) == c).sum()) for c in range(3)
                },
            }
        )
        oos_index.extend(range(tr_end, te_end))
        oos_slices.append((tr_end, te_end))
        oos_probs.append(probs_te)
    if not oos_probs:
        raise ValueError("Walk-forward produced no usable folds")
    probs_all = np.vstack(oos_probs)
    y_all = y[np.asarray(oos_index)]
    fr_all = future_returns[np.asarray(oos_index)]
    bands_all = bands[np.asarray(oos_index)]
    return {
        "probs": probs_all,
        "y": y_all,
        "index": oos_index,
        "future_returns": fr_all,
        "bands": bands_all,
        "folds": folds,
        "oos_slices": oos_slices,
    }


def feasibility_check(y: np.ndarray) -> dict:
    counts = [int((y == c).sum()) for c in range(3)]
    issues: list[str] = []
    warnings: list[str] = []
    if len(y) < MIN_SAMPLES:
        issues.append(f"insufficient data: {len(y)} samples (need at least {MIN_SAMPLES})")
    names = ["down (sell)", "neutral", "up (buy)"]
    for c, cnt in enumerate(counts):
        if cnt < MIN_CLASS_SAMPLES:
            issues.append(f"class {names[c]} has only {cnt} samples (need at least {MIN_CLASS_SAMPLES})")
    share = max(counts) / max(len(y), 1)
    if share > 0.75:
        warnings.append(f"class imbalance: dominant class is {share * 100:.0f}% of samples")
    return {"feasible": not issues, "issues": issues, "warnings": warnings, "class_counts": dict(zip(["sell", "neutral", "buy"], counts))}


def _fit_full_model(X: np.ndarray, y: np.ndarray, algorithm: str, symbol: str, timeframe: str, horizon: int, source: str) -> tuple[CalibratedClassifier, dict]:
    n = len(y)
    fit_end = int(n * 0.85)
    val_end = int(n * 0.925)
    if n >= 400:
        X_fit, y_fit = X[:fit_end], y[:fit_end]
        X_val, y_val = X[fit_end:val_end], y[fit_end:val_end]
        X_cal, y_cal = X[val_end:], y[val_end:]
    else:
        X_fit, y_fit = X[: int(n * 0.9)], y[: int(n * 0.9)]
        X_val = y_val = None
        X_cal, y_cal = X[int(n * 0.9) :], y[int(n * 0.9) :]
    est, cal = _fit_calibrated(X_fit, y_fit, X_val, y_val, X_cal, y_cal, algorithm)
    final = CalibratedClassifier(estimator=est, calibrator=cal, n_features=X.shape[1], feature_names=list(feat.FEATURE_NAMES), algorithm=algorithm)
    diag = {
        "fit_bars": int(len(y_fit)),
        "val_bars": int(len(y_val)) if y_val is not None else 0,
        "calibration_bars": int(len(y_cal)),
        "train_accuracy": round(accuracy(cal.transform(est.decision_function(X_fit)), y_fit), 4),
        "train_log_loss": round(log_loss(cal.transform(est.decision_function(X_fit)), y_fit), 4),
        "calibration_accuracy": round(accuracy(cal.transform(est.decision_function(X_cal)), y_cal), 4) if len(y_cal) else None,
    }
    return final, diag


def evaluate_gate(metrics: dict, active_metrics: dict | None) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    feas = metrics.get("feasibility", {})
    if not feas.get("feasible", False):
        return False, ["Model rejected: " + "; ".join(feas.get("issues", ["infeasible dataset"]))]
    oos = metrics["oos"]
    baseline = metrics["baseline"]
    over = metrics["overfitting"]
    cost = metrics["cost_eval"]
    if over.get("flag"):
        reasons.append(
            f"overfitting risk: train accuracy {over['train_accuracy']:.1%} vs out-of-sample {over['test_accuracy']:.1%} (gap {over['accuracy_gap']:.1%})"
        )
        return False, ["Model rejected: " + "; ".join(reasons)]
    if oos["accuracy"] <= baseline["majority_accuracy"]:
        return False, [f"Model rejected: out-of-sample accuracy {oos['accuracy']:.1%} does not beat the majority-class baseline {baseline['majority_accuracy']:.1%}"]
    if oos["log_loss"] >= baseline["majority_log_loss"]:
        return False, [f"Model rejected: out-of-sample log loss {oos['log_loss']:.4f} is not better than the baseline {baseline['majority_log_loss']:.4f}"]
    if active_metrics is None:
        notes = [f"Promoted as first active model: OOS accuracy {oos['accuracy']:.1%} vs baseline {baseline['majority_accuracy']:.1%}, log loss {oos['log_loss']:.4f} vs {baseline['majority_log_loss']:.4f}, calibration ECE {oos['ece']:.4f}"]
        if not cost.get("signals"):
            notes.append("warning: no out-of-sample signals reached the confidence threshold; cost-aware edge is unproven")
        elif (cost.get("net_return_pct") or 0) <= 0:
            notes.append("warning: cost-aware out-of-sample net return is not positive yet")
        return True, notes
    a_oos = active_metrics["oos"]
    a_cost = active_metrics.get("cost_eval", {})
    improved_ll = oos["log_loss"] < a_oos["log_loss"] * 0.99
    improved_acc = oos["accuracy"] >= a_oos["accuracy"] + 0.005
    if not (improved_ll or improved_acc):
        return False, [
            f"Model rejected: no material out-of-sample improvement over active model (accuracy {oos['accuracy']:.1%} vs {a_oos['accuracy']:.1%}, log loss {oos['log_loss']:.4f} vs {a_oos['log_loss']:.4f})"
        ]
    if oos["accuracy"] < a_oos["accuracy"] - 0.01:
        return False, [f"Model rejected: accuracy degraded by more than 1pp ({oos['accuracy']:.1%} vs active {a_oos['accuracy']:.1%})"]
    if oos["ece"] > a_oos["ece"] + 0.03:
        return False, [f"Model rejected: calibration degraded (ECE {oos['ece']:.4f} vs active {a_oos['ece']:.4f})"]
    if (cost.get("net_return_pct") or 0) <= 0:
        return False, [f"Model rejected: out-of-sample cost-aware net return is not positive ({cost.get('net_return_pct')}%)"]
    if (cost.get("net_return_pct") or 0) <= (a_cost.get("net_return_pct") or 0):
        return False, [f"Model rejected: cost-aware net return {cost.get('net_return_pct')}% does not beat active model {a_cost.get('net_return_pct')}%"]
    return True, [
        f"Promoted: OOS accuracy {oos['accuracy']:.1%} (active {a_oos['accuracy']:.1%}), log loss {oos['log_loss']:.4f} (active {a_oos['log_loss']:.4f}), cost-aware net return {cost.get('net_return_pct')}% (active {a_cost.get('net_return_pct')}%)"
    ]


def _train_sync(symbol: str, timeframe: str, algorithm: str, candles: list[dict], source: str, model_path: Path) -> dict:
    """CPU-heavy part: dataset building, walk-forward, final fit. Runs in a worker thread."""
    spec = SYMBOLS[symbol]
    meta_tf = TIMEFRAMES[timeframe]
    horizon = meta_tf["horizon"]
    X, y, meta = feat.build_dataset(candles, spec, timeframe, horizon)
    feasibility = feasibility_check(y)
    result: dict = {
        "algorithm": algorithm,
        "feature_names": list(feat.FEATURE_NAMES),
        "feature_version": feat.FEATURE_VERSION,
        "class_order": list(CLASSES),
        "horizon": horizon,
        "n_samples": int(len(y)),
        "n_features": int(X.shape[1]),
        "n_bars": len(candles),
        "data_start": iso(datetime.fromtimestamp(candles[0]["ts"], tz=timezone.utc)),
        "data_end": iso(datetime.fromtimestamp(candles[-1]["ts"], tz=timezone.utc)),
        "source": source,
        "feasibility": feasibility,
    }
    if not feasibility["feasible"]:
        result["metrics"] = {
            "feasibility": feasibility,
            "class_labels": list(CLASSES),
            "data": {"start": result["data_start"], "end": result["data_end"], "source": source, "bars": len(candles), "horizon": horizon},
            "warnings": feasibility["warnings"] + feasibility["issues"],
        }
        return result
    future_returns = np.asarray(meta["future_returns"], dtype=np.float64)
    bands = np.asarray(meta["deadbands"], dtype=np.float64)
    wf = walk_forward_predictions(X, y, future_returns, bands, algorithm)
    oos_metrics = classification_metrics(wf["probs"], wf["y"])
    baseline_ll = float(np.mean([f["baseline_log_loss"] for f in wf["folds"]]))
    baseline_acc = float(np.mean([f["baseline_accuracy"] for f in wf["folds"]]))
    train_acc = float(np.mean([f["train_accuracy"] for f in wf["folds"]]))
    train_ll = float(np.mean([f["train_log_loss"] for f in wf["folds"]]))
    acc_gap = train_acc - oos_metrics["accuracy"]
    overfit = {
        "train_accuracy": round(train_acc, 4),
        "test_accuracy": oos_metrics["accuracy"],
        "accuracy_gap": round(acc_gap, 4),
        "train_logloss": round(train_ll, 4),
        "test_logloss": oos_metrics["log_loss"],
        "logloss_gap": round(oos_metrics["log_loss"] - train_ll, 4),
        "flag": bool(acc_gap > OVERFIT_GAP_LIMIT),
        "notes": [],
    }
    if overfit["flag"]:
        overfit["notes"].append(f"train-test accuracy gap {acc_gap:.1%} exceeds {OVERFIT_GAP_LIMIT:.0%} limit")
    for f in wf["folds"]:
        f["test_start"] = iso(datetime.fromtimestamp(meta["timestamps"][wf["index"][0]], tz=timezone.utc)) if wf["index"] else None
    # fill fold date ranges
    idx = wf["index"]
    pos = 0
    for f in wf["folds"]:
        n_test = f["test_bars"]
        if pos < len(idx):
            f["test_start"] = iso(datetime.fromtimestamp(meta["timestamps"][idx[pos]], tz=timezone.utc))
            f["test_end"] = iso(datetime.fromtimestamp(meta["timestamps"][idx[min(pos + n_test - 1, len(idx) - 1)]], tz=timezone.utc))
        pos += n_test
    cost = _cost_aware_eval(wf["probs"], wf["y"], wf["future_returns"], wf["bands"], OOS_MIN_CONFIDENCE)
    final_model, diag = _fit_full_model(X, y, algorithm, symbol, timeframe, horizon, source)
    imp = final_model.feature_importances_
    top_imp = sorted(
        [{"feature": n, "importance": round(float(v), 5)} for n, v in zip(feat.FEATURE_NAMES, imp)],
        key=lambda r: -r["importance"],
    )[:12]
    metrics = {
        "oos": {**oos_metrics, "by_fold": wf["folds"], "note": "Pooled walk-forward out-of-sample predictions (expanding window, no shuffling)."},
        "baseline": {
            "majority_accuracy": round(baseline_acc, 4),
            "majority_log_loss": round(baseline_ll, 4),
            "description": "Majority-class / class-prior baseline computed on each fold's training window.",
        },
        "cost_eval": cost,
        "overfitting": overfit,
        "calibration": {
            "method": "temperature_scaling",
            "temperature": final_model.calibrator.temperature_,
            "holdout_before": final_model.calibrator.before_,
            "holdout_after": final_model.calibrator.after_,
            "note": "Temperature fitted on the last 15% holdout of the training window; walk-forward OOS ECE is reported in oos.ece.",
        },
        "feature_importance": top_imp,
        "class_labels": list(CLASSES),
        "feasibility": feasibility,
        "final_fit": diag,
        "data": {
            "start": result["data_start"],
            "end": result["data_end"],
            "source": source,
            "bars": len(candles),
            "horizon": horizon,
            "deadband_avg_pct": round(float(bands.mean()) * 100, 4) if len(bands) else None,
        },
        "warnings": list(feasibility["warnings"]),
    }
    if overfit["flag"]:
        metrics["warnings"].append("overfitting risk detected in walk-forward evaluation")
    model_path.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(
        {
            "model": final_model,
            "symbol": symbol,
            "timeframe": timeframe,
            "algorithm": algorithm,
            "feature_names": list(feat.FEATURE_NAMES),
            "feature_version": feat.FEATURE_VERSION,
            "class_order": list(CLASSES),
            "horizon": horizon,
            "n_features": int(X.shape[1]),
        },
        model_path,
    )
    result["metrics"] = metrics
    result["artifact_path"] = str(model_path)
    result["train_curve"] = None
    return result


def _next_version(db: Session, symbol: str, timeframe: str) -> int:
    cur = db.execute(
        select(ModelVersion.version).where(ModelVersion.symbol == symbol, ModelVersion.timeframe == timeframe).order_by(ModelVersion.version.desc()).limit(1)
    ).scalar_one_or_none()
    return int(cur or 0) + 1


def _active_model(db: Session, symbol: str, timeframe: str) -> ModelVersion | None:
    return db.execute(
        select(ModelVersion).where(ModelVersion.symbol == symbol, ModelVersion.timeframe == timeframe, ModelVersion.status == "active").order_by(ModelVersion.promoted_at.desc()).limit(1)
    ).scalar_one_or_none()


def record_rejection(db: Session, symbol: str, timeframe: str, algorithm: str, metrics: dict, notes: str, config: dict | None = None, n_samples: int = 0) -> ModelVersion:
    row = ModelVersion(
        symbol=symbol,
        timeframe=timeframe,
        version=_next_version(db, symbol, timeframe),
        algorithm=algorithm,
        status="rejected",
        artifact_path=None,
        metrics=json_safe(metrics),
        config=json_safe(config or {}),
        n_samples=n_samples,
        notes=notes[:2000],
    )
    db.add(row)
    db.commit()
    return row


async def train_and_register(market, symbol: str, timeframe: str, algorithm: str = DEFAULT_ALGORITHM, trigger: str = "manual", force: bool = True) -> dict:
    """Fetch data, train in a worker thread, enforce the promotion gate, store the model."""
    symbol = resolve_symbol(symbol).code
    timeframe = resolve_timeframe(timeframe)
    algorithm = algorithm if algorithm in ALGORITHMS else DEFAULT_ALGORITHM
    min_bars = TIMEFRAMES[timeframe]["ml_bars"]
    from ..models import TrainingRun as TR  # local alias to avoid shadowing

    with database.session_scope() as db:
        run = TR(symbol=symbol, timeframe=timeframe, algorithm=algorithm, trigger=trigger, status="running")
        db.add(run)
        db.flush()
        run_id = run.id
    try:
        candles, source = await market.get_history(symbol, timeframe, min_bars)
    except Exception as exc:
        with database.session_scope() as db:
            run = db.get(TR, run_id)
            if run:
                run.status = "failed"
                run.message = f"data unavailable: {exc}"
                run.finished_at = utcnow()
        return {"ok": False, "symbol": symbol, "timeframe": timeframe, "error": f"market data unavailable: {exc}"}

    version_hint = 1
    with database.session_scope() as db:
        version_hint = _next_version(db, symbol, timeframe)
    artifact = settings.models_dir / f"{symbol}_{timeframe}_{algorithm}_v{version_hint}.joblib"

    try:
        with _train_lock:
            result = await asyncio.to_thread(_train_sync, symbol, timeframe, algorithm, candles, source, artifact)
    except Exception as exc:
        with database.session_scope() as db:
            run = db.get(TR, run_id)
            if run:
                run.status = "failed"
                run.message = f"training error: {exc}"
                run.finished_at = utcnow()
            st = db.execute(select(AdaptiveState).where(AdaptiveState.symbol == symbol, AdaptiveState.timeframe == timeframe)).scalar_one_or_none()
            if st:
                st.last_attempt_at = utcnow()
                st.last_error = str(exc)
        return {"ok": False, "symbol": symbol, "timeframe": timeframe, "error": str(exc)}

    metrics = result["metrics"]
    config = {
        "hyperparameters": ALGORITHMS[algorithm],
        "feature_version": feat.FEATURE_VERSION,
        "warmup_bars": feat.WARMUP,
        "walk_forward_folds": WALK_FORWARD_FOLDS,
        "initial_train_frac": INITIAL_TRAIN_FRAC,
        "overfit_gap_limit": OVERFIT_GAP_LIMIT,
        "oos_min_confidence": OOS_MIN_CONFIDENCE,
        "horizon_bars": result["horizon"],
        "n_bars": result["n_bars"],
        "source": source,
    }
    with _train_lock:
        with database.session_scope() as db:
            active = _active_model(db, symbol, timeframe)
            promote, notes = evaluate_gate(metrics, active.metrics if active else None)
            version = _next_version(db, symbol, timeframe)
            # artifact filename may differ from version if another version was created concurrently
            final_path: str | None = result.get("artifact_path")
            artifact_ok = bool(final_path and Path(final_path).is_file())
            if promote and not artifact_ok:
                promote = False
                notes = ["Model rejected: artifact file was not written"]
            row = ModelVersion(
                symbol=symbol,
                timeframe=timeframe,
                version=version,
                algorithm=algorithm,
                status="candidate",
                artifact_path=final_path if promote else None,
                metrics=json_safe(metrics),
                config=json_safe(config),
                n_samples=result["n_samples"],
                n_features=result["n_features"],
                data_start=datetime.fromisoformat(result["data_start"].replace("Z", "+00:00")) if result.get("data_start") else None,
                data_end=datetime.fromisoformat(result["data_end"].replace("Z", "+00:00")) if result.get("data_end") else None,
                parent_id=active.id if active else None,
                notes="; ".join(notes)[:2000],
            )
            db.add(row)
            db.flush()
            if promote:
                if active is not None:
                    active.status = "archived"
                row.status = "active"
                row.promoted_at = utcnow()
            else:
                row.status = "rejected"
                if final_path and Path(final_path).is_file():
                    try:
                        Path(final_path).unlink()
                    except OSError:
                        pass
            run = db.get(TR, run_id)
            if run:
                run.status = "completed"
                run.model_version_id = row.id
                run.message = "; ".join(notes)[:2000]
                run.finished_at = utcnow()
            st = db.execute(select(AdaptiveState).where(AdaptiveState.symbol == symbol, AdaptiveState.timeframe == timeframe)).scalar_one_or_none()
            if st is None:
                st = AdaptiveState(symbol=symbol, timeframe=timeframe)
                db.add(st)
            st.last_attempt_at = utcnow()
            if result["feasibility"]["feasible"]:
                st.last_train_at = utcnow()
            st.last_error = None if result["feasibility"]["feasible"] else "; ".join(result["feasibility"]["issues"])
            if promote:
                st.last_promoted_at = utcnow()
                st.completed_trades = 0
            row_dict = {
                "id": row.id,
                "version": row.version,
                "status": row.status,
                "algorithm": row.algorithm,
                "promoted": promote,
                "notes": "; ".join(notes),
                "metrics": json_safe(metrics),
            }
    invalidate_cache(symbol, timeframe)
    return {"ok": True, "promoted": promote, "notes": "; ".join(notes), "model": row_dict, "symbol": symbol, "timeframe": timeframe}


# ---------------------------------------------------------------------------
# Active model cache + inference
# ---------------------------------------------------------------------------
_cache: dict[tuple[str, str], dict] = {}
_cache_lock = threading.Lock()


def invalidate_cache(symbol: str | None = None, timeframe: str | None = None) -> None:
    with _cache_lock:
        if symbol is None:
            _cache.clear()
        else:
            for key in list(_cache):
                if key[0] == symbol and (timeframe is None or key[1] == timeframe):
                    _cache.pop(key, None)


def load_active_model(db: Session, symbol: str, timeframe: str) -> dict | None:
    symbol = resolve_symbol(symbol).code
    timeframe = resolve_timeframe(timeframe)
    key = (symbol, timeframe)
    with _cache_lock:
        cached = _cache.get(key)
    if cached is not None:
        return cached
    row = _active_model(db, symbol, timeframe)
    if row is None or not row.artifact_path or not Path(row.artifact_path).is_file():
        return None
    try:
        bundle = joblib.load(row.artifact_path)
    except Exception:
        return None
    bundle["model"].feature_names = bundle.get("feature_names", feat.FEATURE_NAMES)
    info = {
        "model": bundle["model"],
        "model_id": row.id,
        "version": row.version,
        "algorithm": row.algorithm,
        "symbol": symbol,
        "timeframe": timeframe,
        "horizon": bundle.get("horizon", TIMEFRAMES[timeframe]["horizon"]),
        "feature_names": bundle.get("feature_names", feat.FEATURE_NAMES),
        "feature_version": bundle.get("feature_version", feat.FEATURE_VERSION),
        "trained_at": row.trained_at,
        "n_features": bundle.get("n_features", len(feat.FEATURE_NAMES)),
        "metrics": row.metrics or {},
    }
    with _cache_lock:
        _cache[key] = info
    return info


def predict_from_candles(info: dict, candles: list[dict]) -> dict | None:
    row = feat.latest_feature_row(candles)
    if row is None:
        return None
    X = np.asarray([row], dtype=np.float64)
    model: CalibratedClassifier = info["model"]
    if X.shape[1] != info["n_features"]:
        return None
    probs = model.predict_proba(X)[0]
    idx = int(np.argmax(probs))
    direction = CLASSES[idx] if idx in (0, 2) else "neutral"
    return {
        "direction": direction,
        "confidence": round(float(probs[idx]), 4),
        "probs": {"sell": round(float(probs[0]), 4), "neutral": round(float(probs[1]), 4), "buy": round(float(probs[2]), 4)},
        "model_version_id": info["model_id"],
        "model_version": info["version"],
        "algorithm": info["algorithm"],
        "horizon": info["horizon"],
        "features": [round(float(v), 6) for v in row],
    }


# ---------------------------------------------------------------------------
# Rollback + adaptive learning helpers
# ---------------------------------------------------------------------------
def rollback_model(db: Session, symbol: str, timeframe: str) -> dict:
    symbol = resolve_symbol(symbol).code
    timeframe = resolve_timeframe(timeframe)
    active = _active_model(db, symbol, timeframe)
    if active is None:
        return {"ok": False, "error": "No active model to roll back."}
    prev = db.execute(
        select(ModelVersion)
        .where(ModelVersion.symbol == symbol, ModelVersion.timeframe == timeframe, ModelVersion.status == "archived", ModelVersion.id != active.id)
        .order_by(ModelVersion.version.desc())
        .limit(1)
    ).scalar_one_or_none()
    if prev is None or not prev.artifact_path or not Path(prev.artifact_path).is_file():
        return {"ok": False, "error": "No previous active model is available for rollback."}
    active.status = "archived"
    prev.status = "active"
    prev.promoted_at = utcnow()
    db.commit()
    invalidate_cache(symbol, timeframe)
    return {"ok": True, "symbol": symbol, "timeframe": timeframe, "active": {"id": prev.id, "version": prev.version, "algorithm": prev.algorithm}, "previous_active": {"id": active.id, "version": active.version}}


def adaptive_state(db: Session, symbol: str, timeframe: str) -> AdaptiveState:
    st = db.execute(select(AdaptiveState).where(AdaptiveState.symbol == symbol, AdaptiveState.timeframe == timeframe)).scalar_one_or_none()
    if st is None:
        st = AdaptiveState(symbol=symbol, timeframe=timeframe)
        db.add(st)
        db.flush()
    return st


def should_retrain(st: AdaptiveState, now: datetime | None = None, retrain_every_trades: int = 5, cooldown_minutes: int = 30, retrain_after_hours: float = 24.0) -> tuple[bool, str]:
    now = now or utcnow()
    if st.last_attempt_at is not None:
        last = st.last_attempt_at if st.last_attempt_at.tzinfo else st.last_attempt_at.replace(tzinfo=timezone.utc)
        if now - last < timedelta(minutes=cooldown_minutes):
            return False, "cooldown"
    completed = int(st.completed_trades or 0)
    if completed >= retrain_every_trades:
        return True, f"completed_trades={completed}"
    if st.last_train_at is not None:
        last_train = st.last_train_at if st.last_train_at.tzinfo else st.last_train_at.replace(tzinfo=timezone.utc)
        if now - last_train >= timedelta(hours=retrain_after_hours):
            return True, "time_elapsed"
    return False, "not_due"


def model_summary(row: ModelVersion) -> dict:
    m = row.metrics or {}
    oos = m.get("oos", {})
    cost = m.get("cost_eval", {})
    over = m.get("overfitting", {})
    return {
        "id": row.id,
        "symbol": row.symbol,
        "timeframe": row.timeframe,
        "version": row.version,
        "algorithm": row.algorithm,
        "status": row.status,
        "promoted_at": iso(row.promoted_at),
        "trained_at": iso(row.trained_at),
        "n_samples": row.n_samples,
        "notes": row.notes,
        "accuracy": oos.get("accuracy"),
        "balanced_accuracy": oos.get("balanced_accuracy"),
        "log_loss": oos.get("log_loss"),
        "ece": oos.get("ece"),
        "net_return_pct": cost.get("net_return_pct"),
        "signals": cost.get("signals"),
        "accuracy_gap": over.get("accuracy_gap"),
        "has_artifact": bool(row.artifact_path and Path(row.artifact_path).is_file()),
    }
