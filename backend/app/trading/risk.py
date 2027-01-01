"""Risk configuration, position sizing and capital-protection checks."""
from __future__ import annotations

from dataclasses import asdict, dataclass, fields

from ..symbols import SymbolSpec, quote_to_usd


def _clampf(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(v)))


@dataclass
class RiskConfig:
    risk_per_trade_pct: float = 0.5
    max_daily_loss_pct: float = 3.0
    max_drawdown_pct: float = 10.0
    max_open_positions: int = 3
    max_exposure_lots_per_currency: float = 1.0
    max_consecutive_losses: int = 3
    cooldown_minutes: int = 30
    stop_loss_atr_mult: float = 1.5
    take_profit_atr_mult: float = 3.0
    max_spread_pips: float = 3.0
    min_confidence: float = 0.58
    max_lots_per_trade: float = 1.0
    retrain_every_trades: int = 5
    retrain_cooldown_minutes: int = 30
    retrain_after_hours: float = 24.0

    LIMITS = {
        "risk_per_trade_pct": (0.05, 5.0),
        "max_daily_loss_pct": (0.5, 20.0),
        "max_drawdown_pct": (1.0, 50.0),
        "max_open_positions": (1, 20),
        "max_exposure_lots_per_currency": (0.1, 20.0),
        "max_consecutive_losses": (1, 20),
        "cooldown_minutes": (1, 1440),
        "stop_loss_atr_mult": (0.3, 10.0),
        "take_profit_atr_mult": (0.5, 20.0),
        "max_spread_pips": (0.1, 50.0),
        "min_confidence": (0.34, 0.95),
        "max_lots_per_trade": (0.01, 100.0),
        "retrain_every_trades": (1, 500),
        "retrain_cooldown_minutes": (1, 1440),
        "retrain_after_hours": (0.5, 720.0),
    }

    def validate(self) -> list[str]:
        errors = []
        for f in fields(self):
            lo, hi = self.LIMITS[f.name]
            v = getattr(self, f.name)
            if v is None or not (lo <= float(v) <= hi):
                errors.append(f"{f.name} must be between {lo} and {hi} (got {v})")
        if self.take_profit_atr_mult < self.stop_loss_atr_mult:
            errors.append("take_profit_atr_mult should be >= stop_loss_atr_mult (reward/risk >= 1)")
        return errors

    def to_dict(self) -> dict:
        d = asdict(self)
        for k, v in d.items():
            lo, hi = self.LIMITS[k]
            if isinstance(v, int) and not isinstance(v, bool):
                d[k] = int(_clampf(v, lo, hi)) if float(v) == int(v) else v
        return d

    @classmethod
    def from_dict(cls, data: dict | None) -> "RiskConfig":
        cfg = cls()
        if not data:
            return cfg
        for f in fields(cls):
            if f.name in data and data[f.name] is not None:
                try:
                    lo, hi = cls.LIMITS[f.name]
                    val = _clampf(float(data[f.name]), lo, hi)
                    setattr(cfg, f.name, int(round(val)) if isinstance(getattr(cfg, f.name), int) else round(val, 4))
                except (TypeError, ValueError):
                    pass
        return cfg


def compute_lots(spec: SymbolSpec, equity: float, stop_distance_price: float, cfg: RiskConfig) -> tuple[float, str | None]:
    """Position size so that a stop-loss hit loses about risk_per_trade_pct of equity."""
    if equity <= 0:
        return 0.0, "Account equity is not positive."
    if stop_distance_price <= 0:
        return 0.0, "Stop distance must be positive."
    risk_usd = equity * cfg.risk_per_trade_pct / 100.0
    loss_per_lot = quote_to_usd(spec, stop_distance_price * spec.contract_size, stop_distance_price) + spec.commission_per_lot
    if loss_per_lot <= 0:
        return 0.0, "Invalid instrument specification."
    raw = risk_usd / loss_per_lot
    steps = int(raw / spec.lot_step)
    lots = round(steps * spec.lot_step, 2)
    lots = min(lots, cfg.max_lots_per_trade)
    if lots < spec.min_lots:
        return 0.0, (
            f"Risk budget (${risk_usd:.2f} at {cfg.risk_per_trade_pct}% of ${equity:.2f}) is too small for the minimum lot size "
            f"({spec.min_lots} lots would risk about ${loss_per_lot * spec.min_lots:.2f})."
        )
    return lots, None


def stop_levels(spec: SymbolSpec, side: str, entry: float, atr: float, cfg: RiskConfig) -> tuple[float, float]:
    stop_dist = max(atr * cfg.stop_loss_atr_mult, spec.pip * spec.spread_pips * 2.0, spec.pip * 3.0)
    tp_dist = max(atr * cfg.take_profit_atr_mult, stop_dist)
    if side == "buy":
        sl = round(entry - stop_dist, spec.digits)
        tp = round(entry + tp_dist, spec.digits)
    else:
        sl = round(entry + stop_dist, spec.digits)
        tp = round(entry - tp_dist, spec.digits)
    return sl, tp


def currency_exposure(open_positions: list[dict]) -> dict[str, float]:
    """Sum lots per currency across open positions. Each position counts for base and quote."""
    out: dict[str, float] = {}
    for p in open_positions:
        spec = p.get("spec")
        if spec is None:
            continue
        out[spec.base] = out.get(spec.base, 0.0) + p["lots"]
        out[spec.quote] = out.get(spec.quote, 0.0) + p["lots"]
    return out


def exposure_violation(open_positions: list[dict], spec: SymbolSpec, lots: float, cfg: RiskConfig) -> str | None:
    exp = currency_exposure(open_positions)
    for ccy in (spec.base, spec.quote):
        if exp.get(ccy, 0.0) + lots > cfg.max_exposure_lots_per_currency + 1e-9:
            return (
                f"Currency exposure limit: adding {lots} lots on {spec.code} would bring {ccy} exposure to "
                f"{exp.get(ccy, 0.0) + lots:.2f} lots (limit {cfg.max_exposure_lots_per_currency} lots)."
            )
    return None
