"""Unit tests: security helpers, rate limiter, symbols, risk config and sizing."""
from __future__ import annotations

import time

import pytest

from app.services.rate_limit import RateLimiter
from app.services.security import (
    create_access_token,
    decode_access_token,
    hash_password,
    validate_password_strength,
    verify_password,
)
from app.symbols import SYMBOLS, TIMEFRAMES, resolve_symbol, resolve_timeframe, position_pnl_usd, spread_cost_usd, pip_value_per_lot_usd
from app.trading.risk import RiskConfig, compute_lots, exposure_violation, stop_levels


def test_password_hash_roundtrip():
    stored = hash_password("Str0ngPass!2026")
    assert stored.startswith("pbkdf2_sha256$")
    assert stored != "Str0ngPass!2026"
    assert verify_password("Str0ngPass!2026", stored)
    assert not verify_password("wrong password", stored)
    assert not verify_password("Str0ngPass!2026", "garbage")
    # unique salts
    assert hash_password("Str0ngPass!2026") != stored


def test_password_strength_rules():
    assert validate_password_strength("short1A") is not None
    assert validate_password_strength("alllowercase1") is not None
    assert validate_password_strength("ALLUPPERCASE1") is not None
    assert validate_password_strength("NoDigitsHere") is not None
    assert validate_password_strength("GoodPass1") is None


def test_jwt_roundtrip_and_tamper():
    token, exp = create_access_token(42, "a@example.com")
    payload = decode_access_token(token)
    assert payload["sub"] == "42"
    assert payload["email"] == "a@example.com"
    assert payload["iss"] == "ibot-forex-ai"
    assert payload["aud"] == "ibot-web"
    assert isinstance(payload.get("jti"), str) and len(payload["jti"]) >= 16
    assert exp > time.time()
    with pytest.raises(Exception):
        decode_access_token(token + "x")


def test_rate_limiter_window():
    rl = RateLimiter()
    results = [rl.check("k", limit=3, window_seconds=60)[0] for _ in range(4)]
    assert results == [True, True, True, False]
    allowed, retry = rl.check("k", limit=3, window_seconds=60)
    assert not allowed and retry >= 1
    rl.reset("k")
    assert rl.check("k", limit=3, window_seconds=60)[0]
    # separate keys are independent
    assert rl.check("other", limit=1, window_seconds=60)[0]


def test_symbol_resolution_and_aliases():
    assert resolve_symbol("eur/usd").code == "EURUSD"
    assert resolve_symbol("GOLD").code == "XAUUSD"
    assert resolve_symbol("XAUUSD").yahoo == "GC=F"
    assert resolve_timeframe("1h") == "H1"
    assert resolve_timeframe("4h") == "H4"
    with pytest.raises(KeyError):
        resolve_symbol("DOGEUSD")
    with pytest.raises(KeyError):
        resolve_timeframe("M1")
    for spec in SYMBOLS.values():
        assert spec.digits >= 2 and spec.spread_pips > 0 and spec.contract_size > 0
    for tf in TIMEFRAMES.values():
        assert tf["horizon"] >= 2


def test_pnl_and_cost_math():
    eur = SYMBOLS["EURUSD"]
    # 1.1000 -> 1.1010, 1 lot = 100k units = 100 USD gross
    assert position_pnl_usd(eur, "buy", 1.0, 1.1000, 1.1010) == pytest.approx(100.0)
    assert position_pnl_usd(eur, "sell", 1.0, 1.1000, 1.1010) == pytest.approx(-100.0)
    # JPY quote converted to USD at exit
    jpy = SYMBOLS["USDJPY"]
    pnl = position_pnl_usd(jpy, "buy", 1.0, 150.00, 150.10)
    assert pnl == pytest.approx(0.10 * 100_000 / 150.10, rel=1e-6)
    # spread cost: 1 pip on EURUSD, 1 lot = 10 USD
    assert spread_cost_usd(eur, 1.0, 1.1) == pytest.approx(10.0)
    # pip value per lot
    assert pip_value_per_lot_usd(eur, 1.1) == pytest.approx(10.0)
    assert pip_value_per_lot_usd(jpy, 150.0) == pytest.approx(1000 / 150.0)


def test_risk_config_validation_and_clamping():
    cfg = RiskConfig()
    assert cfg.validate() == []
    bad = RiskConfig(risk_per_trade_pct=99, max_open_positions=0, take_profit_atr_mult=0.1, stop_loss_atr_mult=5)
    errs = bad.validate()
    assert any("risk_per_trade_pct" in e for e in errs)
    assert any("max_open_positions" in e for e in errs)
    assert any("take_profit_atr_mult" in e for e in errs)
    # from_dict clamps out-of-range values into legal bounds
    clamped = RiskConfig.from_dict({"risk_per_trade_pct": 99, "max_open_positions": 1000, "min_confidence": -1, "max_daily_loss_pct": "abc"})
    assert clamped.risk_per_trade_pct == 5.0
    assert clamped.max_open_positions == 20
    assert clamped.min_confidence == 0.34
    assert clamped.max_daily_loss_pct == 3.0  # invalid value ignored -> default
    assert clamped.validate() == []
    # roundtrip
    assert RiskConfig.from_dict(RiskConfig().to_dict()).to_dict() == RiskConfig().to_dict()


def test_position_sizing_matches_risk_budget():
    eur = SYMBOLS["EURUSD"]
    cfg = RiskConfig(risk_per_trade_pct=1.0, max_lots_per_trade=10.0)
    lots, err = compute_lots(eur, 10_000.0, 0.0020, cfg)
    assert err is None
    # risk 100 USD, stop 20 pips => 20 pips * $10/pip = $200 loss per lot + $7 commission => 0.48 lots
    assert lots == pytest.approx(0.48)
    # actual loss at stop is within a few percent of the budget (lot step rounding)
    actual = lots * (0.0020 * 100_000 + 7.0)
    assert 0.95 * 100 <= actual <= 1.02 * 100
    # capped by max lots per trade
    lots2, _ = compute_lots(eur, 10_000_000.0, 0.0005, RiskConfig(max_lots_per_trade=2.5))
    assert lots2 <= 2.5
    # too small an account / stop -> clear error, no trade
    lots3, err3 = compute_lots(eur, 50.0, 0.0050, RiskConfig())
    assert lots3 == 0.0 and err3 and "minimum lot" in err3.lower()
    # zero equity / bad stop
    assert compute_lots(eur, 0.0, 0.001, cfg)[1] is not None
    assert compute_lots(eur, 1000.0, 0.0, cfg)[1] is not None


def test_stop_levels_brackets_entry():
    eur = SYMBOLS["EURUSD"]
    cfg = RiskConfig()
    sl, tp = stop_levels(eur, "buy", 1.1000, 0.0010, cfg)
    assert sl < 1.1000 < tp
    assert tp - 1.1000 == pytest.approx(2 * (1.1000 - sl), abs=1e-6)
    sl2, tp2 = stop_levels(eur, "sell", 1.1000, 0.0010, cfg)
    assert tp2 < 1.1000 < sl2
    # tiny ATR still respects minimum spread-based stop
    sl3, tp3 = stop_levels(eur, "buy", 1.1000, 0.00001, cfg)
    assert 1.1000 - sl3 >= eur.pip * eur.spread_pips * 2 - 1e-9


def test_currency_exposure_limits():
    eur = SYMBOLS["EURUSD"]
    usd = SYMBOLS["USDJPY"]
    cfg = RiskConfig(max_exposure_lots_per_currency=1.0)
    open_pos = [{"spec": eur, "lots": 0.6}]
    assert exposure_violation(open_pos, usd, 0.5, cfg) is not None  # USD exposure 0.6 + 0.5 > 1.0
    assert exposure_violation(open_pos, usd, 0.4, cfg) is None
    assert exposure_violation([], eur, 1.01, cfg) is not None
