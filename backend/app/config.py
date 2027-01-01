"""Application settings loaded from environment / .env file.

All secrets (JWT secret, MetaApi token, MT5 credentials) are read from the
environment only. They are never stored in the database or returned by the API.
"""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field, fields
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


_load_dotenv(ROOT / ".env")


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def _jwt_secret(data_dir: Path) -> str:
    env = os.environ.get("JWT_SECRET", "").strip()
    if env:
        return env
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / ".jwt_secret"
    if path.is_file():
        return path.read_text().strip()
    secret = secrets.token_urlsafe(48)
    path.write_text(secret)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return secret


@dataclass
class Settings:
    root: Path = ROOT
    data_dir: Path = ROOT / "data"
    sample_dir: Path = ROOT / "data" / "sample_ohlcv"
    models_dir: Path = ROOT / "models"
    frontend_dist: Path = ROOT / "frontend" / "dist"
    frontend_static: Path = ROOT / "frontend" / "dist"

    database_url: str = ""
    jwt_secret: str = ""
    jwt_expire_minutes: int = 720
    auth_rate_limit_per_minute: int = 12
    api_rate_limit_per_minute: int = 600

    market_data_provider: str = "auto"  # auto | yahoo | sample | synthetic
    market_poll_seconds: float = 20.0
    yahoo_timeout_seconds: float = 12.0
    candle_cache_seconds: float = 60.0

    allow_simulated_trading: bool = True
    allow_broker_demo_trading: bool = True
    allow_live_trading: bool = False

    metaapi_token: str = ""
    metaapi_account_id: str = ""
    metaapi_region: str = "new-york"
    metaapi_base_url: str = ""

    mt5_login: int = 0
    mt5_password: str = ""
    mt5_server: str = ""
    mt5_path: str = ""

    default_demo_balance: float = 10000.0
    cors_origins: str = "*"

    def __post_init__(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.sample_dir.mkdir(parents=True, exist_ok=True)
        self.models_dir.mkdir(parents=True, exist_ok=True)
        if not self.database_url:
            self.database_url = f"sqlite:///{self.data_dir / 'ibot.db'}"
        if not self.jwt_secret:
            self.jwt_secret = _jwt_secret(self.data_dir)
        if not self.metaapi_base_url:
            self.metaapi_base_url = (
                f"https://mt-client-api-v1.{self.metaapi_region}.agiliumtrade.ai"
            )

    def public_dict(self) -> dict:
        """Settings that are safe to expose to the frontend (no secrets)."""
        return {
            "market_data_provider": self.market_data_provider,
            "allow_live_trading": self.allow_live_trading,
            "allow_broker_demo_trading": self.allow_broker_demo_trading,
            "allow_simulated_trading": self.allow_simulated_trading,
            "metaapi_configured": bool(self.metaapi_token and self.metaapi_account_id),
            "metaapi_account_id": self.metaapi_account_id,
            "metaapi_region": self.metaapi_region,
            "metaapi_base_url": self.metaapi_base_url,
            "mt5_configured": bool(self.mt5_login and self.mt5_server),
            "mt5_login": self.mt5_login,
            "mt5_server": self.mt5_server,
            "default_demo_balance": self.default_demo_balance,
        }


def load_settings() -> Settings:
    root = ROOT
    data_dir = Path(os.environ.get("DATA_DIR", "").strip() or (ROOT / "data"))
    models_dir = Path(os.environ.get("MODELS_DIR", "").strip() or (ROOT / "models"))
    sample_dir = Path(os.environ.get("SAMPLE_DIR", "").strip() or (data_dir / "sample_ohlcv"))
    frontend_dist = Path(os.environ.get("FRONTEND_DIST", "").strip() or (ROOT / "frontend" / "dist"))
    s = Settings(
        root=root,
        data_dir=data_dir,
        sample_dir=sample_dir,
        models_dir=models_dir,
        frontend_dist=frontend_dist,
        frontend_static=frontend_dist,
        database_url=os.environ.get("DATABASE_URL", "").strip(),
        jwt_secret=os.environ.get("JWT_SECRET", "").strip(),
        jwt_expire_minutes=_int("JWT_EXPIRE_MINUTES", 720),
        auth_rate_limit_per_minute=_int("AUTH_RATE_LIMIT_PER_MINUTE", 12),
        api_rate_limit_per_minute=_int("API_RATE_LIMIT_PER_MINUTE", 600),
        market_data_provider=os.environ.get("MARKET_DATA_PROVIDER", "auto").strip().lower() or "auto",
        market_poll_seconds=max(5.0, _float("MARKET_POLL_SECONDS", 20.0)),
        yahoo_timeout_seconds=max(3.0, _float("YAHOO_TIMEOUT_SECONDS", 12.0)),
        candle_cache_seconds=max(5.0, _float("CANDLE_CACHE_SECONDS", 60.0)),
        allow_simulated_trading=_bool("ALLOW_SIMULATED_TRADING", True),
        allow_broker_demo_trading=_bool("ALLOW_BROKER_DEMO_TRADING", True),
        allow_live_trading=_bool("ALLOW_LIVE_TRADING", False),
        metaapi_token=os.environ.get("METAAPI_TOKEN", "").strip(),
        metaapi_account_id=os.environ.get("METAAPI_ACCOUNT_ID", "").strip(),
        metaapi_region=os.environ.get("METAAPI_REGION", "new-york").strip() or "new-york",
        metaapi_base_url=os.environ.get("METAAPI_BASE_URL", "").strip(),
        mt5_login=_int("MT5_LOGIN", 0),
        mt5_password=os.environ.get("MT5_PASSWORD", ""),
        mt5_server=os.environ.get("MT5_SERVER", "").strip(),
        mt5_path=os.environ.get("MT5_PATH", "").strip(),
        default_demo_balance=_float("DEMO_INITIAL_BALANCE", 10000.0),
        cors_origins=os.environ.get("CORS_ORIGINS", "*").strip(),
    )
    return s


settings = load_settings()


def reload_settings() -> Settings:
    """Re-read the environment (used by tests)."""
    global settings
    fresh = load_settings()
    for f in fields(Settings):
        setattr(settings, f.name, getattr(fresh, f.name))
    return settings


def reset_engine() -> None:
    """Drop the SQLAlchemy engine so the next call picks up a new DATABASE_URL."""
    from . import database

    database.reset_engine()


__all__ = ["Settings", "settings", "load_settings", "reload_settings", "field"]
