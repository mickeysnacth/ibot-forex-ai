"""Database models."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)

from .database import Base
from .util import utcnow


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, autoincrement=True)
    email = Column(String(255), unique=True, nullable=False, index=True)
    password_hash = Column(String(512), nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class UserSettings(Base):
    __tablename__ = "user_settings"

    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    pairs = Column(JSON, nullable=False, default=list)
    timeframe = Column(String(8), nullable=False, default="H1")
    strategy = Column(String(32), nullable=False, default="ai_trend")
    model_algorithm = Column(String(32), nullable=False, default="hist_gradient_boosting")
    risk = Column(JSON, nullable=False, default=dict)
    auto_status = Column(String(16), nullable=False, default="stopped")  # stopped|running|paused
    gateway = Column(String(16), nullable=False, default="simulated")  # simulated|metaapi|mt5_native
    symbol_prefix = Column(String(16), nullable=False, default="")
    symbol_suffix = Column(String(16), nullable=False, default="")
    live_armed = Column(Boolean, nullable=False, default=False)
    live_armed_at = Column(DateTime(timezone=True), nullable=True)
    notifications = Column(JSON, nullable=False, default=dict)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class SimAccount(Base):
    __tablename__ = "sim_accounts"

    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    initial_balance = Column(Float, nullable=False, default=10000.0)
    balance = Column(Float, nullable=False, default=10000.0)
    peak_equity = Column(Float, nullable=False, default=10000.0)
    day_key = Column(String(10), nullable=False, default="")
    day_start_equity = Column(Float, nullable=False, default=10000.0)
    trades_closed = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)
    last_reset_at = Column(DateTime(timezone=True), nullable=True)


class Candle(Base):
    __tablename__ = "candles"
    __table_args__ = (
        UniqueConstraint("symbol", "timeframe", "ts", name="uq_candle"),
        Index("ix_candle_lookup", "symbol", "timeframe", "ts"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    symbol = Column(String(16), nullable=False)
    timeframe = Column(String(8), nullable=False)
    ts = Column(Integer, nullable=False)  # bar open time, epoch seconds UTC
    open = Column(Float, nullable=False)
    high = Column(Float, nullable=False)
    low = Column(Float, nullable=False)
    close = Column(Float, nullable=False)
    volume = Column(Float, nullable=False, default=0.0)
    source = Column(String(32), nullable=False, default="unknown")
    fetched_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class Trade(Base):
    __tablename__ = "trades"
    __table_args__ = (Index("ix_trades_user_status", "user_id", "status"),)

    id = Column(String(36), primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    gateway = Column(String(16), nullable=False, default="simulated")
    broker_position_id = Column(String(64), nullable=True, index=True)
    symbol = Column(String(16), nullable=False)
    side = Column(String(4), nullable=False)  # buy|sell
    lots = Column(Float, nullable=False)
    entry_price = Column(Float, nullable=False)
    exit_price = Column(Float, nullable=True)
    stop_loss = Column(Float, nullable=True)
    take_profit = Column(Float, nullable=True)
    entry_time = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    exit_time = Column(DateTime(timezone=True), nullable=True)
    status = Column(String(8), nullable=False, default="open")  # open|closed
    exit_reason = Column(String(32), nullable=True)
    costs = Column(Float, nullable=False, default=0.0)  # spread + commission, USD
    gross_pnl = Column(Float, nullable=False, default=0.0)
    pnl = Column(Float, nullable=False, default=0.0)  # net USD
    ai_direction = Column(String(8), nullable=True)
    ai_confidence = Column(Float, nullable=True)
    model_version_id = Column(Integer, nullable=True)
    market_condition = Column(String(32), nullable=True)
    opened_by = Column(String(8), nullable=False, default="auto")  # auto|manual
    comment = Column(String(255), nullable=True)
    data_source = Column(String(64), nullable=True)
    prediction_correct = Column(Boolean, nullable=True)
    features = Column(JSON, nullable=True)


class ModelVersion(Base):
    __tablename__ = "model_versions"
    __table_args__ = (
        UniqueConstraint("symbol", "timeframe", "version", name="uq_model_version"),
        Index("ix_model_lookup", "symbol", "timeframe", "status"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    symbol = Column(String(16), nullable=False)
    timeframe = Column(String(8), nullable=False)
    version = Column(Integer, nullable=False)
    algorithm = Column(String(32), nullable=False)
    status = Column(String(16), nullable=False, default="candidate")  # candidate|active|archived|rejected
    is_baseline = Column(Boolean, nullable=False, default=False)
    artifact_path = Column(String(512), nullable=True)
    metrics = Column(JSON, nullable=False, default=dict)
    config = Column(JSON, nullable=False, default=dict)
    n_samples = Column(Integer, nullable=False, default=0)
    n_features = Column(Integer, nullable=False, default=0)
    data_start = Column(DateTime(timezone=True), nullable=True)
    data_end = Column(DateTime(timezone=True), nullable=True)
    trained_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    promoted_at = Column(DateTime(timezone=True), nullable=True)
    parent_id = Column(Integer, nullable=True)
    notes = Column(Text, nullable=True)


class TrainingRun(Base):
    __tablename__ = "training_runs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    symbol = Column(String(16), nullable=False)
    timeframe = Column(String(8), nullable=False)
    algorithm = Column(String(32), nullable=False)
    trigger = Column(String(32), nullable=False, default="manual")
    status = Column(String(16), nullable=False, default="queued")  # queued|running|completed|failed
    message = Column(Text, nullable=True)
    model_version_id = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    finished_at = Column(DateTime(timezone=True), nullable=True)


class Prediction(Base):
    __tablename__ = "predictions"
    __table_args__ = (Index("ix_pred_lookup", "symbol", "timeframe", "bar_time"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    symbol = Column(String(16), nullable=False)
    timeframe = Column(String(8), nullable=False)
    bar_time = Column(Integer, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    direction = Column(String(8), nullable=False)  # buy|sell|neutral
    confidence = Column(Float, nullable=False)
    probs = Column(JSON, nullable=False, default=dict)
    model_version_id = Column(Integer, nullable=True)
    strategy = Column(String(32), nullable=False, default="ai_trend")
    condition = Column(String(32), nullable=True)
    reasons = Column(JSON, nullable=False, default=list)


class Signal(Base):
    __tablename__ = "signals"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    symbol = Column(String(16), nullable=False)
    timeframe = Column(String(8), nullable=False)
    direction = Column(String(8), nullable=False)
    confidence = Column(Float, nullable=False)
    strategy = Column(String(32), nullable=False)
    entry = Column(Float, nullable=True)
    stop_loss = Column(Float, nullable=True)
    take_profit = Column(Float, nullable=True)
    lots = Column(Float, nullable=True)
    status = Column(String(16), nullable=False, default="executed")  # executed|skipped|rejected
    reason = Column(String(255), nullable=True)
    trade_id = Column(String(36), nullable=True)
    model_version_id = Column(Integer, nullable=True)
    condition = Column(String(32), nullable=True)


class LearningRecord(Base):
    __tablename__ = "learning_records"
    __table_args__ = (Index("ix_learning_lookup", "symbol", "timeframe", "created_at"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    trade_id = Column(String(36), nullable=False, index=True)
    user_id = Column(Integer, nullable=False)
    model_version_id = Column(Integer, nullable=True)
    symbol = Column(String(16), nullable=False)
    timeframe = Column(String(8), nullable=False)
    predicted_direction = Column(String(8), nullable=True)
    confidence = Column(Float, nullable=True)
    market_condition = Column(String(32), nullable=True)
    features = Column(JSON, nullable=True)
    entry_price = Column(Float, nullable=True)
    exit_price = Column(Float, nullable=True)
    exit_time = Column(DateTime(timezone=True), nullable=True)
    actual_return_pct = Column(Float, nullable=True)
    actual_direction = Column(String(8), nullable=True)
    outcome = Column(String(16), nullable=True)  # win|loss|breakeven
    prediction_correct = Column(Boolean, nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class AdaptiveState(Base):
    __tablename__ = "adaptive_states"
    __table_args__ = (UniqueConstraint("symbol", "timeframe", name="uq_adaptive"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    symbol = Column(String(16), nullable=False)
    timeframe = Column(String(8), nullable=False)
    completed_trades = Column(Integer, nullable=False, default=0)
    last_train_at = Column(DateTime(timezone=True), nullable=True)
    last_attempt_at = Column(DateTime(timezone=True), nullable=True)
    last_promoted_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(Text, nullable=True)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class BacktestRun(Base):
    __tablename__ = "backtest_runs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    strategy = Column(String(32), nullable=False)
    timeframe = Column(String(8), nullable=False)
    symbols = Column(JSON, nullable=False, default=list)
    params = Column(JSON, nullable=False, default=dict)
    result = Column(JSON, nullable=False, default=dict)
    data_source = Column(String(64), nullable=True)


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, nullable=True, index=True)
    action = Column(String(64), nullable=False)
    detail = Column(Text, nullable=True)
    ip = Column(String(64), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False, index=True)


class RevokedToken(Base):
    __tablename__ = "revoked_tokens"

    jti = Column(String(64), primary_key=True)
    expires_at = Column(Integer, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)


class EABridgeKey(Base):
    """Per-user pairing key for the free MQL4/MQL5 polling bridge Expert Advisor."""

    __tablename__ = "ea_bridge_keys"

    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    api_key = Column(String(128), unique=True, nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
