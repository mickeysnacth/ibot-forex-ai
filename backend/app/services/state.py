from __future__ import annotations

from dataclasses import dataclass

from ..config import Settings
from ..market.service import MarketService
from ..trading.engine import TradingEngine
from ..trading.gateways import BrokerManager
from .hub import Hub


@dataclass
class AppContext:
    settings: Settings
    hub: Hub
    market: MarketService
    brokers: BrokerManager
    engine: TradingEngine
