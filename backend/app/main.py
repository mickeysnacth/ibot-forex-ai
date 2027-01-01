"""iBOT FOREX AI backend application."""
from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .api import routes_ai, routes_auth, routes_backtest, routes_broker, routes_ea, routes_market, routes_settings, routes_system, routes_trading
from .config import settings
from .database import init_db
from .market.service import MarketService
from .services.hub import Hub
from .services.rate_limit import rate_limiter
from .services.state import AppContext
from .trading.engine import TradingEngine
from .trading.gateways import BrokerManager

VERSION = "1.0.0"
CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; connect-src 'self' ws: wss:; font-src 'self' data:; base-uri 'self'; frame-ancestors 'none'"
)


def create_app() -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        init_db()
        hub = Hub()
        hub.bind_loop(asyncio.get_running_loop())
        market = MarketService()
        brokers = BrokerManager()
        engine = TradingEngine(market, brokers, hub)
        app.state.ctx = AppContext(settings=settings, hub=hub, market=market, brokers=brokers, engine=engine)
        background = os.environ.get("IBOT_DISABLE_BACKGROUND", "").lower() not in ("1", "true", "yes")
        if background:
            engine.start_background()
        try:
            yield
        finally:
            engine.stop_background()
            brokers.invalidate()

    app = FastAPI(
        title="iBOT FOREX AI",
        version=VERSION,
        description="AI-assisted forex analysis and demo/live trading platform with MT4/MT5 broker access.",
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )

    origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
    if origins and origins != ["*"]:
        app.add_middleware(CORSMiddleware, allow_origins=origins, allow_credentials=True, allow_methods=["*"], allow_headers=["*"], expose_headers=["Retry-After"])
    else:
        app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=False, allow_methods=["*"], allow_headers=["*"], expose_headers=["Retry-After"])

    @app.middleware("http")
    async def guard_requests(request: Request, call_next):
        path = request.url.path
        if request.method != "OPTIONS" and path.startswith("/api/") and path != "/api/health":
            fwd = request.headers.get("x-forwarded-for")
            ip = fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "unknown")
            is_auth = path.startswith("/api/auth/") or path.endswith("/arm-live")
            limit = settings.auth_rate_limit_per_minute if is_auth else settings.api_rate_limit_per_minute
            allowed, retry = rate_limiter.check(f"{'auth' if is_auth else 'api'}:{ip}", limit, 60.0)
            if not allowed:
                return JSONResponse(status_code=429, content={"detail": "Too many requests. Please slow down and try again shortly."}, headers={"Retry-After": str(retry)})
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        if path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        if path == "/" or path.startswith("/assets/") or "." not in path.split("/")[-1]:
            response.headers.setdefault("Content-Security-Policy", CSP)
        return response

    app.include_router(routes_system.router)
    app.include_router(routes_auth.router)
    app.include_router(routes_settings.router)
    app.include_router(routes_market.router)
    app.include_router(routes_ai.router)
    app.include_router(routes_trading.router)
    app.include_router(routes_broker.router)
    app.include_router(routes_ea.router)
    app.include_router(routes_backtest.router)

    dist = Path(settings.frontend_dist)
    index_file = dist / "index.html"
    if index_file.is_file():
        assets = dist / "assets"
        if assets.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets)), name="assets")

        @app.get("/{full_path:path}", include_in_schema=False)
        async def spa(full_path: str):
            if full_path.startswith("api/") or full_path == "ws":
                return JSONResponse(status_code=404, content={"detail": "Not found"})
            candidate = dist / full_path
            try:
                resolved = candidate.resolve()
                if full_path and resolved.is_file() and str(resolved).startswith(str(dist.resolve())):
                    return FileResponse(str(resolved))
            except (OSError, ValueError):
                pass
            return FileResponse(str(index_file))
    else:

        @app.get("/", include_in_schema=False)
        async def root_notice():
            return JSONResponse(
                {
                    "service": "iBOT FOREX AI",
                    "version": VERSION,
                    "message": "Backend is running. The frontend has not been built yet: run `npm install && npm run build` in frontend/, or use the Vite dev server on http://127.0.0.1:5173 (proxying /api and /ws here).",
                    "api_docs": "/api/docs",
                }
            )

    return app


app = create_app()
