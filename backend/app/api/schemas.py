"""Request schemas (Pydantic v2)."""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class _Base(BaseModel):
    model_config = ConfigDict(extra="ignore")


class RegisterRequest(_Base):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=8, max_length=128)


class LoginRequest(_Base):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=128)


class RiskUpdate(_Base):
    risk_per_trade_pct: float | None = None
    max_daily_loss_pct: float | None = None
    max_drawdown_pct: float | None = None
    max_open_positions: int | None = None
    max_exposure_lots_per_currency: float | None = None
    max_consecutive_losses: int | None = None
    cooldown_minutes: int | None = None
    stop_loss_atr_mult: float | None = None
    take_profit_atr_mult: float | None = None
    max_spread_pips: float | None = None
    min_confidence: float | None = None
    max_lots_per_trade: float | None = None
    retrain_every_trades: int | None = None
    retrain_cooldown_minutes: int | None = None
    retrain_after_hours: float | None = None


class SettingsUpdate(_Base):
    pairs: list[str] | None = None
    timeframe: str | None = None
    strategy: str | None = None
    model_algorithm: str | None = None
    gateway: str | None = None
    symbol_prefix: str | None = Field(default=None, max_length=16)
    symbol_suffix: str | None = Field(default=None, max_length=16)
    risk: RiskUpdate | None = None
    notifications: dict[str, bool] | None = None


class TradeOpenRequest(_Base):
    symbol: str
    side: str
    lots: float | None = Field(default=None, gt=0, le=100)
    use_risk_sizing: bool = True
    stop_loss: float | None = Field(default=None, gt=0)
    take_profit: float | None = Field(default=None, gt=0)
    live_confirm: str | None = None


class TrainRequest(_Base):
    symbol: str
    timeframe: str | None = None
    algorithm: str | None = None


class RollbackRequest(_Base):
    symbol: str
    timeframe: str | None = None


class ArmLiveRequest(_Base):
    confirm: str = ""


class BacktestRequest(_Base):
    symbols: list[str] | None = None
    timeframe: str | None = None
    strategy: str = "ai"
    initial_balance: float = Field(default=10000.0, gt=100, le=10_000_000)
    test_frac: float = Field(default=0.35, ge=0.15, le=0.6)
    algorithm: str | None = None


class BrokerTestRequest(_Base):
    gateway: str


class EAQuoteIn(_Base):
    symbol: str
    bid: float | None = None
    ask: float | None = None
    time: int | float | None = None


class EAPositionIn(_Base):
    ticket: str | int
    symbol: str
    side: str = "buy"
    volume: float | None = None
    open_price: float | None = None
    sl: float | None = None
    tp: float | None = None
    profit: float | None = None
    swap: float | None = None
    commission: float | None = None
    comment: str | None = None
    magic: int | float | None = None
    time: int | float | None = None


class EAResultIn(_Base):
    id: str
    ok: bool = False
    position_id: str | int | None = None
    price: float | None = None
    message: str | None = None


class EAAccountIn(_Base):
    login: str | int | None = None
    server: str | None = None
    company: str | None = None
    name: str | None = None
    currency: str | None = None
    leverage: int | float | None = None
    balance: float | None = None
    equity: float | None = None
    free_margin: float | None = None
    margin_level: float | None = None
    is_demo: bool | None = None
    trade_mode: str | None = None
    trade_allowed: bool | None = None


class EAPollRequest(_Base):
    key: str | None = None
    platform: str | None = None
    ea_version: str | None = None
    connected: bool = True
    account: EAAccountIn | None = None
    quotes: list[EAQuoteIn] = []
    positions: list[EAPositionIn] = []
    results: list[EAResultIn] = []
