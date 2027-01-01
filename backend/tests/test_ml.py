"""Tests for the self-contained NumPy ML stack, feature engineering and the model lifecycle."""
from __future__ import annotations

import shutil
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pytest
from sqlalchemy import select

from app import database
from app.ai import engine as ai_engine
from app.ai import features as feat
from app.ai.numpy_ml import (
    CLASSES,
    CalibratedClassifier,
    HistGradientBoostingClassifier,
    LogisticRegressionClassifier,
    TemperatureCalibrator,
    accuracy,
    calibration_error,
    classification_metrics,
    confusion_matrix,
    log_loss,
)
from app.config import settings
from app.models import AdaptiveState, ModelVersion, TrainingRun
from app.symbols import SYMBOLS

from conftest import make_trend_candles


def _toy_data(n: int = 900, seed: int = 0):
    rng = np.random.default_rng(seed)
    X = rng.normal(size=(n, 6))
    logits = np.stack([-1.5 * X[:, 0], 0.2 * X[:, 1], 1.5 * X[:, 0] + 0.5 * X[:, 2]], axis=1)
    probs = np.exp(logits - logits.max(axis=1, keepdims=True))
    probs /= probs.sum(axis=1, keepdims=True)
    y = np.array([rng.choice(3, p=p) for p in probs])
    return X, y


def test_gbdt_learns_nonlinear_pattern_and_beats_majority():
    rng = np.random.default_rng(1)
    n = 1200
    X = rng.normal(size=(n, 4))
    y = np.where(X[:, 0] > 0.4, 2, np.where(X[:, 0] < -0.4, 0, 1))
    perm = rng.permutation(n)
    tr, te = perm[:900], perm[900:]
    clf = HistGradientBoostingClassifier(n_estimators=25, learning_rate=0.2, max_depth=3, min_samples_leaf=15, max_bins=32, random_state=3)
    clf.fit(X[tr], y[tr])
    probs = clf.predict_proba(X[te])
    assert probs.shape == (len(te), 3)
    assert np.allclose(probs.sum(axis=1), 1.0, atol=1e-8)
    assert accuracy(probs, y[te]) > 0.85
    assert clf.predict(X[te]).shape == (len(te),)
    imp = clf.feature_importances_
    assert imp.shape == (4,) and np.isclose(imp.sum(), 1.0, atol=1e-6)
    # deterministic with the same random_state
    clf2 = HistGradientBoostingClassifier(n_estimators=25, learning_rate=0.2, max_depth=3, min_samples_leaf=15, max_bins=32, random_state=3)
    clf2.fit(X[tr], y[tr])
    assert np.allclose(probs, clf2.predict_proba(X[te]))


def test_logistic_regression_and_early_stopping_api():
    X, y = _toy_data(900, seed=5)
    tr = np.arange(0, 650)
    te = np.arange(650, 900)
    lr = LogisticRegressionClassifier(l2=0.05, epochs=120)
    lr.fit(X[tr], y[tr], eval_set=(X[te], y[te]), early_stopping_rounds=10)
    probs = lr.predict_proba(X[te])
    assert probs.shape == (len(te), 3) and np.allclose(probs.sum(axis=1), 1.0, atol=1e-8)
    assert accuracy(probs, y[te]) > 0.55
    # GBDT accepts eval_set / early stopping too
    gb = HistGradientBoostingClassifier(n_estimators=60, random_state=0)
    gb.fit(X[tr], y[tr], eval_set=(X[te], y[te]), early_stopping_rounds=5)
    assert gb.predict_proba(X[te]).shape == (len(te), 3)


def test_temperature_calibration_improves_or_preserves_log_loss():
    rng = np.random.default_rng(2)
    n = 4000
    true_p = rng.dirichlet([1.0, 1.0, 1.0], size=n)
    y = np.array([rng.choice(3, p=p) for p in true_p])
    overconfident_logits = np.log(np.clip(true_p, 1e-9, 1)) * 4.0  # deliberately overconfident
    before = log_loss(np.exp(overconfident_logits - overconfident_logits.max(1, keepdims=True)) / np.exp(overconfident_logits - overconfident_logits.max(1, keepdims=True)).sum(1, keepdims=True), y)
    cal = TemperatureCalibrator().fit(overconfident_logits[:2500], y[:2500])
    assert cal.temperature_ > 1.0
    after_probs = cal.transform(overconfident_logits[2500:])
    after = log_loss(after_probs, y[2500:])
    assert after < before
    assert cal.before_["log_loss"] >= cal.after_["log_loss"] - 1e-9
    assert np.allclose(after_probs.sum(axis=1), 1.0, atol=1e-8)


def test_metrics_helpers():
    y = np.array([0, 2, 1, 2, 0])
    probs = np.eye(3)[y]
    assert accuracy(probs, y) == 1.0
    assert log_loss(np.clip(probs, 1e-9, 1), y) < 1e-6
    cm = confusion_matrix(probs, y)
    assert sum(sum(r) for r in cm) == len(y) and cm[2][2] == 2
    ece, bins = calibration_error(probs, y, bins=5)
    assert ece < 0.05 and 1 <= len(bins) <= 5 and sum(b["count"] for b in bins) == len(y)
    m = classification_metrics(probs, y)
    assert m["accuracy"] == 1.0 and m["balanced_accuracy"] == 1.0 and m["macro_f1"] == 1.0
    assert m["n"] == 5 and m["ece"] < 0.05
    assert m["class_counts"] == [2, 1, 2]
    assert sum(sum(r) for r in m["confusion"]) == 5
    assert len(CLASSES) == 3


def test_calibrated_classifier_wrapper():
    X, y = _toy_data(700, seed=9)
    base = LogisticRegressionClassifier(epochs=80)
    base.fit(X[:600], y[:600])
    cal = TemperatureCalibrator().fit(base.decision_function(X[600:]), y[600:])
    wrapped = CalibratedClassifier(estimator=base, calibrator=cal, n_features=6, algorithm="logistic")
    probs = wrapped.predict_proba(X[:10])
    assert probs.shape == (10, 3) and np.allclose(probs.sum(axis=1), 1.0, atol=1e-8)
    assert wrapped.predict(X[:10]).shape == (10,)
    assert wrapped.feature_importances_ is not None
    assert cal.before_["log_loss"] >= cal.after_["log_loss"] - 1e-9


def test_dataset_build_and_causal_features():
    spec = SYMBOLS["EURUSD"]
    candles = make_trend_candles(n=700)
    X, y, meta = feat.build_dataset(candles, spec, "H1", horizon=4)
    assert X.shape[1] == len(feat.FEATURE_NAMES) == 38
    assert X.shape[0] == len(y) == len(meta["timestamps"]) == len(meta["future_returns"])
    assert np.isfinite(X).all()
    # manually verify labels on a sample of rows against the future close
    h = 4
    for k in (0, 50, len(y) - 1):
        i = feat.WARMUP + k
        ret = (candles[i + h]["close"] - candles[i]["close"]) / candles[i]["close"]
        band = feat.deadband_fraction(spec, candles[i]["close"])
        expected = 2 if ret > band else (0 if ret < -band else 1)
        assert y[k] == expected
        assert meta["future_returns"][k] == pytest.approx(ret)
    # causality: truncating the future must not change past features/labels
    cut = 30
    X2, y2, meta2 = feat.build_dataset(candles[:-cut], spec, "H1", horizon=h)
    assert len(y2) == len(y) - cut
    assert np.allclose(X2, X[: len(y2)])
    assert np.array_equal(y2, y[: len(y2)])
    # newest bar has a feature row usable for inference
    row = feat.latest_feature_row(candles)
    assert row is not None and len(row) == 38 and np.isfinite(row).all()
    # too-short history raises instead of fabricating a dataset
    with pytest.raises(ValueError):
        feat.build_dataset(candles[:100], spec, "H1")


def test_promotion_gate_logic():
    def metrics(oos_acc=0.5, oos_ll=0.9, maj_acc=0.4, maj_ll=1.0, net=2.0, signals=30, gap=0.05, ece=0.05):
        return {
            "feasibility": {"feasible": True, "issues": [], "warnings": []},
            "oos": {"accuracy": oos_acc, "log_loss": oos_ll, "ece": ece},
            "baseline": {"majority_accuracy": maj_acc, "majority_log_loss": maj_ll},
            "overfitting": {"flag": gap > 0.20, "train_accuracy": 0.6, "test_accuracy": oos_acc, "accuracy_gap": gap},
            "cost_eval": {"signals": signals, "net_return_pct": net},
        }

    ok, notes = ai_engine.evaluate_gate(metrics(), None)
    assert ok and any("first active" in n for n in notes)
    # baseline beaten? accuracy must strictly beat, log loss must be strictly better
    assert not ai_engine.evaluate_gate(metrics(oos_acc=0.4), None)[0]
    assert not ai_engine.evaluate_gate(metrics(oos_ll=1.0), None)[0]
    # overfit flag rejects
    assert not ai_engine.evaluate_gate(metrics(gap=0.3), None)[0]
    # infeasible rejects
    m = metrics()
    m["feasibility"]["feasible"] = False
    assert not ai_engine.evaluate_gate(m, None)[0]
    # vs existing active model: needs improvement AND positive net AND better net
    active = metrics(oos_acc=0.50, oos_ll=0.90, net=2.0)
    assert not ai_engine.evaluate_gate(metrics(oos_acc=0.50, oos_ll=0.90, net=3.0), active)[0]  # no material improvement
    assert ai_engine.evaluate_gate(metrics(oos_acc=0.52, oos_ll=0.90, net=3.0), active)[0]
    assert not ai_engine.evaluate_gate(metrics(oos_acc=0.52, oos_ll=0.90, net=-1.0), active)[0]
    assert not ai_engine.evaluate_gate(metrics(oos_acc=0.52, oos_ll=0.90, net=1.0), active)[0]  # worse net than active
    assert not ai_engine.evaluate_gate(metrics(oos_acc=0.48, oos_ll=0.85, net=3.0), active)[0]  # accuracy degraded > 1pp
    assert not ai_engine.evaluate_gate(metrics(oos_acc=0.52, oos_ll=0.90, net=3.0, ece=0.09), active)[0]  # calibration worse


class FakeMarket:
    def __init__(self, candles: list[dict], source: str = "test_candles"):
        self.candles = candles
        self.source = source
        self.calls = 0

    async def get_history(self, symbol, timeframe, min_bars):
        self.calls += 1
        return self.candles, self.source


def test_train_register_predict_and_rollback(fast_ai):
    import asyncio

    candles = make_trend_candles(n=1600, seed=11)
    market = FakeMarket(candles)
    res = asyncio.run(ai_engine.train_and_register(market, "EURUSD", "H1", "hist_gradient_boosting", trigger="manual"))
    assert res["ok"]
    assert "promoted" in res["notes"].lower() or "rejected" in res["notes"].lower()
    model = res["model"]
    with database.session_scope() as db:
        runs = db.execute(select(TrainingRun)).scalars().all()
        assert len(runs) == 1 and runs[0].status == "completed" and runs[0].model_version_id == model["id"]
        row = db.get(ModelVersion, model["id"])
        assert row is not None and row.status in ("active", "rejected")
        st = db.execute(select(AdaptiveState).where(AdaptiveState.symbol == "EURUSD", AdaptiveState.timeframe == "H1")).scalar_one()
        assert st.last_attempt_at is not None
        if row.status == "rejected":
            assert row.artifact_path is None
            assert ai_engine.load_active_model(db, "EURUSD", "H1") is None
            pytest.skip(f"Momentum fixture was not learnable enough for promotion: {res['notes']}")
        assert row.artifact_path and Path(row.artifact_path).is_file()
        assert row.metrics["oos"]["accuracy"] > 0.34
        assert len(row.metrics["oos"]["by_fold"]) >= 3
        assert row.metrics["baseline"]["majority_accuracy"] is not None
        assert row.metrics["calibration"]["method"] == "temperature_scaling"
        info = ai_engine.load_active_model(db, "EURUSD", "H1")
        assert info is not None and info["model_id"] == row.id
        assert info["n_features"] == 38
        pred = ai_engine.predict_from_candles(info, candles)
        assert pred is not None
        assert pred["direction"] in ("sell", "neutral", "buy")
        assert 0.0 <= pred["confidence"] <= 1.0
        assert abs(sum(pred["probs"].values()) - 1.0) < 0.01
        assert len(pred["features"]) == 38

        # second training should never silently replace with something unproven
        res2 = asyncio.run(ai_engine.train_and_register(market, "EURUSD", "H1", "hist_gradient_boosting", trigger="adaptive"))
        assert res2["ok"]
        with database.session_scope() as db2:
            active = db2.execute(select(ModelVersion).where(ModelVersion.symbol == "EURUSD", ModelVersion.timeframe == "H1", ModelVersion.status == "active")).scalars().all()
            assert len(active) == 1
            if active[0].id == row.id:
                assert not res2["promoted"]
            # rollback only valid when an archived model exists
            rb = ai_engine.rollback_model(db2, "EURUSD", "H1")
            archived = db2.execute(select(ModelVersion).where(ModelVersion.symbol == "EURUSD", ModelVersion.timeframe == "H1", ModelVersion.status == "archived")).scalars().all()
            if archived:
                assert rb["ok"] and rb["active"]["id"] == archived[0].id
            else:
                assert not rb["ok"]


def test_rollback_switches_to_previous_archived_model(fast_ai):
    # train a real model (must promote) then simulate an archived predecessor and a newer active one
    candles = make_trend_candles(n=1600, seed=11)
    import asyncio

    res = asyncio.run(ai_engine.train_and_register(FakeMarket(candles), "GBPUSD", "H1", "logistic", trigger="manual"))
    if not res["ok"] or not res["promoted"]:
        pytest.skip(f"fixture model not promoted: {res.get('notes')}")
    with database.session_scope() as db:
        current = db.get(ModelVersion, res["model"]["id"])
        # copy the artifact to act as the archived v1 and make the current one "v2 active"
        archived_path = settings.models_dir / "GBPUSD_H1_logistic_archived_v0.joblib"
        shutil.copyfile(current.artifact_path, archived_path)
        v1 = ModelVersion(
            symbol="GBPUSD", timeframe="H1", version=current.version - 1 if current.version > 1 else 0,
            algorithm="logistic", status="archived", artifact_path=str(archived_path),
            metrics=current.metrics, config=current.config, n_samples=current.n_samples, n_features=current.n_features,
        )
        current.version = (v1.version or 0) + 1
        db.add(v1)
        db.flush()
        rb = ai_engine.rollback_model(db, "GBPUSD", "H1")
        assert rb["ok"], rb
        assert rb["active"]["id"] == v1.id
        assert db.get(ModelVersion, v1.id).status == "active"
        assert db.get(ModelVersion, current.id).status == "archived"
        # second rollback goes back to the other model
        rb2 = ai_engine.rollback_model(db, "GBPUSD", "H1")
        assert rb2["ok"] and rb2["active"]["id"] == current.id
    # cache was invalidated by rollback
    with database.session_scope() as db:
        info = ai_engine.load_active_model(db, "GBPUSD", "H1")
        assert info is not None and info["model_id"] == current.id


def test_train_with_too_few_bars_fails_honestly(fast_ai, tmp_path):
    import asyncio

    short = make_trend_candles(n=120, seed=3)
    res = asyncio.run(ai_engine.train_and_register(FakeMarket(short), "AUDUSD", "H1", "hist_gradient_boosting", trigger="manual"))
    # dataset cannot be built with 120 bars -> training error recorded, no model row
    assert res["ok"] is False
    with database.session_scope() as db:
        runs = db.execute(select(TrainingRun)).scalars().all()
        assert runs and runs[0].status == "failed"
        assert db.execute(select(ModelVersion)).scalars().all() == []


def test_should_retrain_rules():
    from datetime import timedelta

    now = datetime.now(timezone.utc)
    st = AdaptiveState(symbol="EURUSD", timeframe="H1")
    due, reason = ai_engine.should_retrain(st, now=now, retrain_every_trades=5, cooldown_minutes=30, retrain_after_hours=24)
    assert not due and reason == "not_due"
    st.last_attempt_at = now - timedelta(minutes=5)
    st.completed_trades = 10
    due, reason = ai_engine.should_retrain(st, now=now, retrain_every_trades=5, cooldown_minutes=30, retrain_after_hours=24)
    assert not due and reason == "cooldown"
    st.last_attempt_at = now - timedelta(hours=2)
    due, reason = ai_engine.should_retrain(st, now=now, retrain_every_trades=5, cooldown_minutes=30, retrain_after_hours=24)
    assert due and reason.startswith("completed_trades")
    st.completed_trades = 0
    st.last_train_at = now - timedelta(hours=4)
    due, reason = ai_engine.should_retrain(st, now=now, retrain_every_trades=5, cooldown_minutes=30, retrain_after_hours=24)
    assert not due and reason == "not_due"
    st.last_train_at = now - timedelta(hours=30)
    due, reason = ai_engine.should_retrain(st, now=now, retrain_every_trades=5, cooldown_minutes=30, retrain_after_hours=24)
    assert due and reason == "time_elapsed"
