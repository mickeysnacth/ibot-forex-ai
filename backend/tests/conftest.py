"""Shared pytest fixtures. All external I/O is stubbed or local; tests are offline."""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="ibot-tests-"))
os.environ.update(
    {
        "DATA_DIR": str(_TMP / "data"),
        "MODELS_DIR": str(_TMP / "models"),
        "SAMPLE_DIR": str(_TMP / "data" / "sample_ohlcv"),
        "FRONTEND_DIST": str(_TMP / "no-frontend"),
        "DATABASE_URL": f"sqlite:///{_TMP / 'test.db'}",
        "MARKET_DATA_PROVIDER": "synthetic",
        "IBOT_DISABLE_BACKGROUND": "1",
        "JWT_SECRET": "unit-test-secret-0123456789abcdefghijklmnopqrstuvwxyz",
        "AUTH_RATE_LIMIT_PER_MINUTE": "100000",
        "API_RATE_LIMIT_PER_MINUTE": "100000",
        "ALLOW_LIVE_TRADING": "false",
        "ALLOW_SIMULATED_TRADING": "true",
        "ALLOW_BROKER_DEMO_TRADING": "true",
    }
)
for _k in ("METAAPI_TOKEN", "METAAPI_ACCOUNT_ID", "METAAPI_BASE_URL", "MT5_LOGIN", "MT5_PASSWORD", "MT5_SERVER", "MT5_PATH"):
    os.environ.pop(_k, None)

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture(scope="session")
def app():
    from app.main import create_app

    return create_app()


@pytest.fixture(scope="session")
def client(app):
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def clean_state(app, client, monkeypatch):
    """Fresh database, empty model directory and clean in-memory engine state for every test."""
    from app import database
    from app.ai import engine as ai_engine
    from app.config import settings, reload_settings
    from app.database import Base, get_engine
    from app.services.rate_limit import rate_limiter

    reload_settings()
    # restore defaults that individual tests may override via monkeypatch
    monkeypatch.setattr(settings, "allow_live_trading", False)
    monkeypatch.setattr(settings, "allow_broker_demo_trading", True)
    monkeypatch.setattr(settings, "allow_simulated_trading", True)
    monkeypatch.setattr(settings, "metaapi_token", "")
    monkeypatch.setattr(settings, "metaapi_account_id", "")
    monkeypatch.setattr(settings, "mt5_login", 0)
    monkeypatch.setattr(settings, "mt5_password", "")
    monkeypatch.setattr(settings, "mt5_server", "")

    Base.metadata.drop_all(get_engine())
    Base.metadata.create_all(get_engine())
    shutil.rmtree(settings.models_dir, ignore_errors=True)
    settings.models_dir.mkdir(parents=True, exist_ok=True)
    ai_engine.invalidate_cache()
    rate_limiter.reset()

    ctx = app.state.ctx
    eng = ctx.engine
    eng._halts.clear()
    eng._processed_bars.clear()
    eng._quote_ts.clear()
    eng._remote_quotes.clear()
    eng._remote_stats.clear()
    eng._broker_accounts.clear()
    eng._broker_positions.clear()
    eng._train_cooldowns.clear()
    eng._window_reset.clear()
    eng._last_adaptive_tick = 0.0
    eng.last_error = None
    eng.last_tick_at = None
    eng.adaptive_enabled = True
    ctx.market._quotes.clear()
    ctx.market._fresh.clear()
    ctx.market._sources.clear()
    ctx.market._broker_quote_hook = None
    ctx.market.last_error = None
    ctx.brokers.invalidate()
    yield
    database.reset_engine()


def register_user(client: TestClient, email: str = "trader@example.com", password: str = "Str0ngPass!2026") -> dict:
    r = client.post("/api/auth/register", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    data = r.json()
    return {"token": data["access_token"], "headers": {"Authorization": f"Bearer {data['access_token']}"}, "user": data["user"], "settings": data["settings"]}


@pytest.fixture
def auth(client):
    return register_user(client)


def make_trend_candles(n: int = 1500, start_price: float = 1.1000, step_seconds: int = 3600, seed: int = 7, digits: int = 4) -> list[dict]:
    """Deterministic cyclic market: up-leg, quiet chop, down-leg, quiet chop.

    The cycle is shorter than a walk-forward test window, so every fold sees all three
    classes and the direction is genuinely learnable from recent momentum features.
    """
    import random
    import time

    rng = random.Random(seed)
    px = start_price
    now = int(time.time())
    end = now - (now % step_seconds) - step_seconds
    rows = []
    plan: list[tuple[int, int]] = []
    while len(plan) < n:
        plan += [(1, 48), (0, 30), (-1, 48), (0, 30)]
    i = 0
    for sign, length in plan:
        for _ in range(length):
            if i >= n:
                break
            vol = 0.00028 if sign != 0 else 0.00011
            ret = sign * 0.00095 + rng.gauss(0, vol)
            o = px
            c = o * (1.0 + ret)
            wick = abs(rng.gauss(0, vol * 0.5))
            h = max(o, c) * (1.0 + wick)
            l = min(o, c) * (1.0 - wick)
            rows.append({
                "ts": end - (n - 1 - i) * step_seconds,
                "open": round(o, digits + 2),
                "high": round(h, digits + 2),
                "low": round(l, digits + 2),
                "close": round(c, digits + 2),
                "volume": 1000.0,
            })
            px = c
            i += 1
    return rows


@pytest.fixture
def fast_ai(monkeypatch):
    """Shrink model hyperparameters so tests train in well under a second."""
    from app.ai import engine as ai_engine

    monkeypatch.setitem(ai_engine.ALGORITHMS, "hist_gradient_boosting", {
        "n_estimators": 18, "learning_rate": 0.15, "max_depth": 3, "min_samples_leaf": 30,
        "l2_regularization": 1.0, "max_bins": 32, "subsample": 0.9, "early_stopping_rounds": 6,
    })
    monkeypatch.setitem(ai_engine.ALGORITHMS, "logistic", {"l2": 0.05, "learning_rate": 0.06, "epochs": 120, "early_stopping_rounds": 8})
    return ai_engine
