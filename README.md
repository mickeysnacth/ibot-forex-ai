# iBOT FOREX AI

A self-hosted, full-stack AI-assisted forex analysis and trading platform:

- **Backend** — Python 3, FastAPI, SQLAlchemy (SQLite by default), NumPy ML (no PyTorch / scikit-learn needed), JWT auth, WebSocket realtime hub.
- **Frontend** — React 19 + TypeScript + Vite SPA (8 sections: Overview, Market, AI Models, Auto Trading, Trades, Backtest, Risk & Settings, Broker). Served by the backend or via the Vite dev server.
- **Trading** — simulated account (default, zero setup), broker **demo** and **live** trading on **MT4 and MT5** through the **free iBOT bridge EA** (you run the Expert Advisor in your own MetaTrader terminal) or the MetaApi.cloud gateway, plus native MetaTrader 5 on Windows. Live trading is disabled server-side by default and requires explicit per-user arming.
- **AI** — self-contained gradient-boosted trees and logistic regression with walk-forward validation, probability calibration, and strict promotion rules (a model that does not beat a naive baseline is **rejected** and never used for decisions).

> **Risk warning.** Trading leveraged FX/CFDs carries a high risk of loss. Everything in this app — AI predictions, signals, backtests, performance statistics — is probabilistic research output, **not financial advice** and **not a guarantee** of future results. Only trade with money you can afford to lose. Backtest results are hypothetical.

---

## Quick start

Requirements: Python 3.11+ (tested on 3.14), and Node 20+ only if you want to rebuild the frontend.

```sh
cd ibot-forex-ai
sh run.sh
```

`run.sh` creates `.venv`, installs `backend/requirements.txt`, builds the frontend if `frontend/dist` is missing, then starts the server on `http://0.0.0.0:8000` (override with `HOST=127.0.0.1 PORT=8000 sh run.sh`).

Manual setup:

```sh
python3 -m venv .venv
.venv/bin/pip install -r backend/requirements.txt
cd frontend && npm install && npm run build && cd ..
cd backend && ../.venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Frontend development (hot reload, proxies `/api` and `/ws` to port 8000):

```sh
cd backend && ../.venv/bin/python -m uvicorn app.main:app --port 8000   # terminal 1
cd frontend && npm run dev                                             # terminal 2 -> http://127.0.0.1:5173
```

Open the URL, create an account (email + password, at least 8 characters with upper/lower case and a digit), and you land in a working **simulated** account with 10,000 USD.

### Android app (APK)

`frontend/public/download/iBOT-FOREX-AI-1.0.0.apk` is a small Android app (package `com.ibot.forexai`, minSdk 26, signed release build) that wraps the web UI in a full-screen WebView. Install it manually on the phone (allow "install unknown apps" for your browser/file manager).

- It loads `http://127.0.0.1:8000` by default — the server started by `run.sh` on the same phone (keep the server process running).
- Tap **Server** in the app's top bar to point it at a cloud/tunnel URL instead (e.g. an HTTPS reverse proxy or Cloudflare tunnel); the address is remembered.
- **Reload** reloads the page; the Android back button navigates WebView history.
- EA file links (`.mq4`/`.mq5`) and the APK link download through Android's DownloadManager into the phone's Downloads folder.
- The APK contains no Python backend: the FastAPI server must be reachable (on the phone or in the cloud).
- Source lives in the companion project `/workspace/ibot-android` (`tools/build.sh` -> `out/iBOT-FOREX-AI-1.0.0.apk`); copy the built APK here when you change it.
- Served locally at `http://127.0.0.1:8000/download/iBOT-FOREX-AI-1.0.0.apk` (also linked from the login screen and the Broker tab).

## First steps in the UI

1. **Market** — pick a symbol and timeframe; live quote (or clearly tagged fallback) plus candles, structural analysis (trend, momentum, RSI, patterns, session, support/resistance) and, once a model is active, the AI prediction with class probabilities and the trade decision with reasons.
2. **AI Models** — train a model for a symbol/timeframe (histogram gradient boosting or logistic regression). Watch the training run and the promotion/rejection verdict. Rejected candidates are kept for inspection but never used. You can roll back to a previous active version.
3. **Backtest** — walk-forward-style backtest of `ma_rsi`, `buy_hold` or one of the `ai` strategies on real bundled history, with the same cost model as live simulation (spread + commission), risk rules, equity curve, per-symbol stats and a warning when the data source is not real market history.
4. **Overview / Auto Trading** — start auto trading on the simulated account. The engine scans enabled pairs on your chosen timeframe, asks the active model for a signal, applies risk sizing and account-level risk guards, and simulates fills with costs. Emergency stop pauses auto trading and closes all open positions.
5. **Trades** — manual tickets (risk-based sizing or fixed lots, SL/TP), open/closed trades, close and close-all.
6. **Risk & Settings** — pairs, timeframe, strategy, algorithm, gateway, broker symbol prefix/suffix, and the full risk profile. Changing the gateway pauses auto trading and clears live arming.
7. **Broker** — gateway status, connection test, EA bridge pairing (bridge key, server URL, EA downloads and setup steps), MetaApi / MT5 configuration help, live-arming panel.

## Data sources and how to read the labels

The data provider chain is chosen by `MARKET_DATA_PROVIDER` (`auto` by default):

| Source label | Meaning |
| --- | --- |
| `yahoo_live` / `yahoo_delayed` | Yahoo Finance quote/candles. **Delayed and indicative**; spreads are modeled from the symbol spec, not real broker spreads. Fine for research, not for execution-sensitive decisions. |
| `broker_mt4` / `broker_mt5` / `broker_metaapi` | Real quotes from your connected broker via a gateway. |
| `mt4_ea_bridge` / `mt5_ea_bridge` | Live quotes streamed from your own MetaTrader terminal by the bridge EA (spread is the broker's real spread). Candles/AI analysis still use the provider chain above. |
| `simulated` | Internal simulated account fills, marked from the quote source above. |
| `sample_historical` | Bundled real daily/hourly history in `data/sample_ohlcv/` (see below). |
| `resampled from H1` | H4 is aggregated from H1 candles. |
| `synthetic_simulated` / `synthetic` | Deterministic generated candles. Only for tests/demos, always labelled as synthetic in the UI and blocked from misleading presentation. |

The UI never hides the source: every quote, candle view, analysis and backtest shows a source pill, and backtests with non-live data carry an explicit warning.

### Bundled sample history

`data/sample_ohlcv/` contains 16 CSVs (8 symbols × H1 + D1, ~9.3 MB):

- H1: EURUSD, GBPUSD, USDJPY, USDCHF, AUDUSD, USDCAD, NZDUSD, XAUUSD — from 2025-01-01 to 2027-01-01 (~11.5k–12.4k bars each).
- D1: same symbols — from 2022-01-03 to 2026-12-31 (~1,250–1,300 bars each).
- **Provenance:** downloaded from Yahoo Finance (`EURUSD=X … NZDUSD=X`, `GC=F` for XAUUSD). XAUUSD therefore reflects **COMEX gold futures (GC=F)** as a proxy, not spot XAUUSD — this is noted in the UI. Yahoo data is indicative/delayed and may contain gaps or differences from any particular broker's feed. Weekend gaps are expected and kept.

Refresh or extend the files (needs network access to Yahoo):

```sh
cd backend
../.venv/bin/python tools/fetch_sample_data.py            # 8 symbols, H1 + D1
../.venv/bin/python tools/fetch_sample_data.py --symbols EURUSD XAUUSD --timeframes H1
```

The tool uses polite pacing and exponential backoff; Yahoo may rate-limit (HTTP 429) — wait and retry later if some files fail.

## AI methodology (honest edition)

- **Features (38):** returns over multiple horizons, EMA distances, RSI, MACD, ATR/volatility, Bollinger position, candle structure, range/position, and UTC session encoding. Warm-up 210 bars.
- **Labels:** future move over a horizon of 2 bars net of round-trip cost; moves smaller than a deadband stay `neutral` (3 classes: sell / neutral / buy). The deadband is proportional to the symbol's cost, so the model is not rewarded for predicting moves that costs would eat.
- **Models:** `hist_gradient_boosting` (own NumPy implementation of trees with shrinkage, row/column subsampling) and `logistic` (standardized multinomial logistic regression). Implemented in `backend/app/ai/numpy_ml.py` so the stack runs on small devices without PyTorch/scikit-learn (~200 MB saved).
- **Validation:** walk-forward folds (expanding window, 4 folds) with probability calibration (temperature scaling + reliability/ECE on the out-of-sample fold). Metrics reported: OOS accuracy, log loss, balanced accuracy, per-class precision/recall, ECE, calibration curve.
- **Promotion gate:** a candidate is promoted only if OOS accuracy **and** log loss beat the majority-class baseline. If an active model exists, the candidate must show a material improvement over the active model (higher accuracy, lower log loss; near-ties are rejected). Otherwise the candidate is stored with status `rejected` and its notes explain why. The Market tab then truthfully says "No active calibrated model" instead of inventing a direction.
- **Adaptive learning:** the engine tracks closed trades attached to AI signals. After `retrain_every_trades` closed trades (with a cooldown and a maximum-age trigger), it retrains in the background with fresh data; the new model only replaces the active one through the same promotion gate. Learning statistics are shown only when enough samples exist.
- **Backtests:** simulate the same decision function and risk rules on the tested segment (default 30 %) after a training split. Costs are charged per trade (spread × lot value + commission), and results include trade list, equity curve, win rate, profit factor, max drawdown, per-symbol breakdown.

In practice many H1 candidates are **rejected** because hourly FX is close to a random walk after costs. That is the system working as intended, not a bug.

## Trading modes and broker gateways

| Gateway | Platform | What it does | Requirements |
| --- | --- | --- | --- |
| `simulated` | internal | Full trading loop with simulated fills, cost model, risk controls and an internal account. Always a demo account. | None |
| `metaapi` | **MT4 and MT5** | Real orders (`market`), positions, quotes and historical candles through MetaApi.cloud REST API. Demo accounts are detected from the account `tradeMode` (`demo`/`contest` → demo, `real` → live; unknown is treated as **live**). | `METAAPI_TOKEN`, `METAAPI_ACCOUNT_ID` |
| `ea_bridge` | **MT4 and MT5 (free)** | The user runs the bundled `IBotBridge.mq4` / `.mq5` Expert Advisor in their own MetaTrader terminal. The EA polls this server (`POST /api/ea/poll`) with a per-user bridge key, reports account state, quotes and positions and executes the queued `open` / `close` commands. No third-party service, no broker credentials on the server, no fees. | Windows PC/VPS with MT4 or MT5 terminal; bridge key created in the Broker tab |
| `mt5_native` | MT5 (Windows only) | Calls the `MetaTrader5` Python package directly in the MT5 terminal. Not available on Linux/Android; the gateway reports a clear reason instead of faking a connection. MT4 is not supported natively — use the EA bridge or MetaApi for MT4. | Windows + MT5 terminal + `pip install MetaTrader5` + `MT5_LOGIN/PASSWORD/SERVER` |

Broker symbol naming is configurable per user (`symbol_prefix` / `symbol_suffix`, e.g. `EURUSD.m`) and the engine resolves the broker's symbol list during connection tests.

### EA bridge (free MT4 and MT5 connectivity)

The EA bridge lets you trade your own MetaTrader 4 or 5 account without paying for a cloud service and without putting broker credentials on the iBOT server:

1. In **Broker → EA bridge**, click **Create bridge key**. The page shows the bridge key (`InpBridgeKey`), the server URL (`InpServerUrl`) and the magic number (`InpMagic`, default `260101`).
2. Download **`IBotBridge.mq4`** (MT4) or **`IBotBridge.mq5`** (MT5) from the links on that page (served from `/ea/`). On the Windows PC/VPS running MetaTrader, copy the file into the terminal's data folder under `MQL4\Experts\` or `MQL5\Experts\` and compile it in MetaEditor (F7).
3. In MetaTrader: **Tools → Options → Expert Advisors → Allow WebRequest for listed URL** and add the exact iBOT server URL (e.g. `http://192.168.1.10:8000`).
4. Attach **IBotBridge** to any chart, enable **Allow Algo Trading** (MT4: also *Allow live trading*), set `InpServerUrl`, paste `InpBridgeKey`, keep `InpMagic = 260101`. `InpEnableTrading` controls whether the EA may execute orders; leave it `true` when you want iBOT to trade. `InpSymbols` can list extra symbols to stream quotes for; normally the server tells the EA which broker symbols it needs (`track`).
5. Turn **AutoTrading ON** in the terminal toolbar. The Broker tab shows **EA connected** with platform, login, server and account type. Then choose **iBOT bridge EA** as the gateway in **Risk & Settings**.

How it works and what it guarantees:

- The EA is a **transport only**: it polls `POST /api/ea/poll` (default every 1 s, request body carries the bridge key) and posts account state, quotes for tracked symbols, open positions and the results of previous commands. The backend replies with at most one delivery of each queued command (`open` with symbol/side/volume/SL/TP/comment/magic, `close` by position ticket). Duplicate execution is not possible because commands are never re-delivered; a command the EA does not confirm within 15 s is reported as failed to the engine.
- Account type is taken from the terminal (`demo`/`contest` → demo, `real` → live, anything else → unknown which the engine treats as **live**). All live trading gates (`ALLOW_LIVE_TRADING`, arming with `LIVE`, risk limits, audit log) apply exactly as for the other gateways. `InpEnableTrading=false`, AutoTrading OFF or an investor password makes the EA refuse commands with a clear message.
- If the EA stops polling for more than 8 s, the gateway reports **“EA bridge is not connected …”**, auto trading halts with `broker_unavailable`, and no orders are queued.
- Candles and AI analysis still come from the server's market-data provider chain; broker quotes come from the EA (`source: mt4_ea_bridge` / `mt5_ea_bridge`), so real spreads are used for entries and the spread guard.
- Bridge keys are stored in the database (`ea_bridge_keys`, one per user), shown only to the logged-in user, and can be rotated or revoked at any time; rotating/revoking immediately disconnects the EA and fails in-flight commands. Every key creation/rotation/revocation is audited.
- The EA source files are in `frontend/public/ea/` and are also served by the running app at `/ea/IBotBridge.mq4` and `/ea/IBotBridge.mq5`.

### Going live (deliberately hard)

1. Server operator must set `ALLOW_LIVE_TRADING=true` in `.env` (default `false`). With the default, live accounts are refused before any order could be sent (this includes live accounts attached through the EA bridge).
2. The user must select a broker gateway and **arm live trading** in the Broker tab, which requires typing `LIVE` exactly. Arming is stored per user, audited, and cleared by gateway changes or server restarts of the policy.
3. Demo broker accounts do not need arming, but can be globally disabled with `ALLOW_BROKER_DEMO_TRADING=false`.
4. If the broker connection is unavailable, auto trading pauses with a `broker_unavailable` halt; the engine also refuses to substitute simulated prices for live orders.
5. Every order, close, gateway switch, arming, settings change and halt is written to the audit log.

Simulated trading can be disabled with `ALLOW_SIMULATED_TRADING=false`.

## Risk controls

Configured per user in **Risk & Settings** and enforced in both auto trading and backtests:

- Risk per trade (% of equity), max lots per trade, max open positions, max exposure lots per currency (aggregated over base/quote legs).
- Stop loss / take profit as multiples of ATR(14).
- Max spread (pips) — entries are skipped when the quote spread is too wide.
- Max daily loss (% of day-start equity), max drawdown (% from peak equity).
- Max consecutive losses and cooldown minutes.
- Minimum AI confidence (0–1) and strategy (`ai`, `ai_trend`, `ai_strict`).
- Retraining cadence: every N closed trades, minimum minutes between retrains, and at least every N hours.

Halts: `daily_loss_limit`, `consecutive_losses`, `drawdown_limit`, `emergency_stop`, `manual_pause`, `broker_unavailable`, `live_not_armed`, `live_not_allowed`, `broker_demo_disabled`. Daily-loss and loss cooldowns clear automatically; drawdown/emergency/manual halts stay until auto trading is explicitly started again.

## API and realtime

All `/api/*` routes except `/api/health`, `/api/auth/register`, `/api/auth/login` and `/api/disclosures` require `Authorization: Bearer <token>`. Rate limits: 12 auth requests/min and 600 API requests/min per IP.

- Auth: `POST /api/auth/register`, `POST /api/auth/login`, `GET /api/auth/me`, `POST /api/auth/logout` (revokes the token server-side; revoked tokens are rejected on both REST and WebSocket).
- Account: `GET /api/account`, `POST /api/account/reset-demo`, `GET /api/account/performance`, `GET /api/account/audit`.
- Settings: `GET/PUT /api/settings` (validation ranges, warnings).
- Market: `GET /api/market/symbols`, `/candles`, `/quote`, `/analysis`, `/status`.
- AI: `GET /api/ai/status`, `POST /api/ai/train`, `GET /api/ai/models`, `GET /api/ai/models/{id}`, `POST /api/ai/rollback`, `GET /api/ai/training-runs`, `GET /api/ai/predictions`, `GET /api/ai/learning`, `GET /api/ai/adaptive`.
- Trading: `GET /api/trading/status`, `POST /api/trading/auto/{start,pause,stop,emergency-stop}`, `GET/POST /api/trading/trades`, `POST /api/trading/trades/{id}/close`, `POST /api/trading/close-all`, `POST /api/trading/arm-live`, `POST /api/trading/disarm-live`.
- Broker: `GET /api/broker/status`, `POST /api/broker/test`, `POST /api/broker/disconnect`.
- EA bridge: `GET /api/ea/info` (bridge key, suggested server URL, live connection snapshot), `POST /api/ea/key` (create/rotate), `DELETE /api/ea/key` (revoke), `POST /api/ea/poll` (called by the EA; authenticated with the bridge key in the JSON body, `X-Bridge-Key` header or `?key=` query).
- Backtest: `POST /api/backtest/run`, `GET /api/backtest/history`, `GET /api/backtest/{id}`.
- System: `GET /api/system/status`, `GET /api/disclosures`, `GET /api/health`.
- WebSocket `GET /ws?token=<jwt>`: sends `hello` (account + settings snapshot), answers `ping` with `pong`, and pushes `account`, `auto_status`, `risk_halt`, `signal`, `analysis`, `trade_open`, `trade_close`, `training`, `model` events. Each event carries `user_id`; the browser ignores other users' events.

Interactive API docs are available at `/api/docs` while the server runs.

## Project layout

```
ibot-forex-ai/
├─ run.sh / .env.example
├─ backend/
│  ├─ requirements.txt
│  ├─ app/
│  │  ├─ main.py            FastAPI app, safety headers/CSP, SPA static serving
│  │  ├─ config.py          env settings (.env supported), secrets never exposed
│  │  ├─ symbols.py         symbol & timeframe specs
│  │  ├─ market/            provider chain (Yahoo, sample CSVs, synthetic), indicators
│  │  ├─ ai/                NumPy ML, features/labels, walk-forward training, promotion, analysis
│  │  ├─ trading/           engine, risk, gateways (simulated/MetaApi/MT5/EA bridge), backtests
│  │  ├─ api/               route modules, schemas, auth deps
│  │  └─ services/          security (PBKDF2 + JWT), hub, rate limiter
│  ├─ tools/fetch_sample_data.py
│  └─ tests/                82 pytest tests (auth, market, AI, backtests, trading, gateways, EA bridge, API, WS)
├─ frontend/                Vite + React + TS SPA (charts are dependency-free SVG)
│  ├─ public/ea/            IBotBridge.mq4 / IBotBridge.mq5 (bridge EA source, served at /ea/)
│  └─ public/download/      iBOT-FOREX-AI-1.0.0.apk (Android WebView shell, served at /download/)
├─ data/sample_ohlcv/       16 real historical CSV files
└─ models/                  trained artifacts (created at runtime)
```

## Tests

```sh
cd backend && ../.venv/bin/python -m pytest -q
```

The suite runs offline against a temporary SQLite database and synthetic/sample fixtures; it covers password hashing and JWT (including logout revocation), register/login/profile, settings validation, market/analysis endpoints, walk-forward training and promotion/rejection, backtests on synthetic trends, simulated trading lifecycle, risk halts, live-arming gates, gateway HTTP behaviour against a local mock MetaApi server, the EA bridge (key lifecycle, poll auth, account/position/quote mapping, command round trips, timeouts, offline handling, an engine open/close trade cycle driven by a simulated EA thread), and WebSocket auth/hello/ping.

## Configuration

Copy `.env.example` to `.env` (repository root) and edit. Highlights:

| Variable | Default | Notes |
| --- | --- | --- |
| `MARKET_DATA_PROVIDER` | `auto` | `auto` / `yahoo` / `sample` / `synthetic` |
| `ALLOW_LIVE_TRADING` | `false` | Master switch for real-money orders |
| `ALLOW_BROKER_DEMO_TRADING` | `true` | Broker demo orders (e.g. MetaApi demo) |
| `ALLOW_SIMULATED_TRADING` | `true` | Internal simulated account |
| `METAAPI_TOKEN`, `METAAPI_ACCOUNT_ID` | — | MetaApi.cloud gateway (MT4/MT5) |
| `METAAPI_REGION` | `new-york` | MetaApi region |
| `MT5_LOGIN`, `MT5_PASSWORD`, `MT5_SERVER` | — | Native MT5 gateway (Windows only) |
| `DATA_DIR`, `MODELS_DIR`, `SAMPLE_DIR`, `FRONTEND_DIST`, `DATABASE_URL` | repo dirs | Storage paths |
| `JWT_SECRET` | auto-generated | Stored in `$DATA_DIR/.jwt_secret` (chmod 600) if unset |
| `JWT_EXPIRE_MINUTES` | `720` | Token lifetime |
| `DEMO_INITIAL_BALANCE` | `10000` | Simulated account starting balance |

Broker credentials and secrets from `.env` are read from the environment only; they are never stored in the database or returned by the API. The Broker status endpoint exposes only whether each gateway is configured and its public configuration hints. The EA bridge needs no `.env` credentials — its per-user bridge key is generated in the Broker tab (stored as `ea_bridge_keys.api_key` and returned only to the authenticated owner through `GET /api/ea/info`).

## Deploying beyond localhost

The server speaks plain HTTP. If you expose it beyond your machine or LAN, put it behind HTTPS (reverse proxy with TLS) so passwords and tokens are not sent in clear text. The built-in CSP allows only same-origin scripts and API/WebSocket connections, and `style-src 'unsafe-inline'` (needed for inline SVG chart styles).

### Docker

`Dockerfile` builds the frontend with Node and runs the FastAPI server (serving the built UI) on Python 3.13 with `uvicorn --proxy-headers`:

```sh
docker build -t ibot-forex-ai .
docker run -p 8000:8000 -v ibot-data:/var/data -e JWT_SECRET="$(openssl rand -base64 48)" ibot-forex-ai
# -> http://127.0.0.1:8000
```

The image writes its SQLite DB, `.jwt_secret` fallback and trained models under `/var/data` (env `DATA_DIR=/var/data`, `MODELS_DIR=/var/data/models`); mount a volume there to persist accounts and models. Set `PORT` to change the listen port. Secrets (`JWT_SECRET`, any `METAAPI_*`/`MT5_*`) are read from the environment only. `.dockerignore` keeps `.env`, the local DB, venv and `node_modules` out of the image.

### Render (one-click blueprint)

`render.yaml` defines a Docker web service (`plan: free`, region Frankfurt, health check `/api/health`, generated `JWT_SECRET`, `ALLOW_LIVE_TRADING=false`). In Render: **New → Blueprint**, pick this GitHub repo, Apply. Render builds the Dockerfile and gives you an `https://ibot-forex-ai.onrender.com` URL (or similar).

Free-plan caveats: the service sleeps after ~15 minutes without traffic (first request takes ~30–60 s to wake), and there is no persistent disk on the free plan — accounts, trades and trained models are lost whenever the service restarts/redeploys. To keep them, upgrade the instance and add a Render Disk mounted at `/var/data` (the env vars in `render.yaml` already point the DB/models there). The free instance has 512 MB RAM; the bundled NumPy ML training runs within that but avoid large parallel requests. Live trading stays disabled unless you explicitly set `ALLOW_LIVE_TRADING=true`.

### Cloudflare Tunnel (no cloud server)

To expose the server running on your own machine without opening ports, run a tunnel such as `cloudflared tunnel --url http://127.0.0.1:8000` (quick tunnel, random `https://*.trycloudflare.com` URL that changes on restart) or a named tunnel with your own domain. The machine must stay online and the tunnel must be running; Cloudflare does not run the Python backend itself on the free plan.

### Running on the phone with Termux (free, no cloud, no PC)

The server can run on the Android phone itself, independent of AndCode, using [Termux](https://f-droid.org/packages/com.termux/) (install from **F-Droid**, not the Play Store):

```sh
# inside the Termux app
curl -fsSL -o termux-setup.sh https://raw.githubusercontent.com/mickeysnacth/ibot-forex-ai/main/deploy/termux-setup.sh
bash termux-setup.sh
~/start-ibot.sh
```

`deploy/termux-setup.sh` installs `proot-distro` + git in Termux, creates an Ubuntu rootfs, installs Python 3 + requirements inside it, clones `https://github.com/mickeysnacth/ibot-forex-ai` to `/root/ibot-forex-ai`, and writes `~/start-ibot.sh` (which takes a wake-lock, pulls the latest code and runs `run.sh` on port 8000). The frontend is committed under `frontend/dist/`, so Node is not needed on the phone.

Notes:
- Stop any other iBOT server on port 8000 first (e.g. the AndCode session). Use `PORT=8001 ~/start-ibot.sh` and set the APK's **Server** to `http://127.0.0.1:8001` if you need another port.
- Disable Android battery optimization for Termux and keep the wake-lock notification; closing Termux or rebooting stops the server.
- Data (SQLite DB, JWT secret, models) lives in `/root/ibot-forex-ai/data` and `/root/ibot-forex-ai/models` inside the Ubuntu rootfs and persists across restarts.
- The iBOT Android APK (`com.ibot.forexai`) defaults to `http://127.0.0.1:8000` and works with the Termux server; for public access run `cloudflared` inside Termux and paste the HTTPS URL in the app's **Server** dialog.
- To update later, `~/start-ibot.sh` pulls `main` automatically (or run `proot-distro login ubuntu -- bash -lc 'cd /root/ibot-forex-ai && git pull'`).
- The installer script is syntax-checked and its Python/import steps are verified in a Linux proot environment, but it has not been executed inside the Termux app itself in this environment; report any error line if a Termux/Android quirk shows up.

## Known limitations

- Yahoo quotes are delayed/indicative and spreads are modeled; do not treat them as tradable prices.
- H4 candles are resampled from H1; M5/M15 come from Yahoo when available (or sample data if you fetch them with the tool).
- The sample-set XAUUSD series is COMEX gold futures (`GC=F`), not spot gold.
- `mt5_native` only works on Windows with the MT5 terminal installed and is import-guarded elsewhere; it is covered by tests with a fake module, not against a real terminal.
- MetaApi integration is implemented against the documented REST API and verified with a local mock server; it needs your own token/account to run live.
- MT4 is supported through the free EA bridge (Windows MetaTrader 4 terminal required) or MetaApi.cloud; there is no native MT4 Python API.
- The bridge EA (`IBotBridge.mq4` / `IBotBridge.mq5`) is exercised in the test suite with a simulated EA speaking the exact poll protocol; it has **not** been compiled/run inside a real MetaTrader terminal in this environment. Review its log output on first attach and start with a demo account.
- AI accuracy on hourly FX is modest by nature; models that fail validation are rejected by design. Expect many rejections.
- No email/password reset, 2FA, or multi-tenant admin panel; it is a single-user-per-account research/trading tool intended to be self-hosted.
- News/sentiment and session breakout analysis beyond the listed indicators are not included.
- The Android APK is a WebView shell, not a self-contained port: it needs the FastAPI server reachable (on the same phone via `127.0.0.1:8000` while it runs, or on a cloud host/tunnel). The APK itself is built and signature-checked here (`aapt2`/`apksigner`), but it has not been side-loaded and exercised on a physical device in this environment.

## Disclaimer

This software is provided for educational and research purposes. It is not investment advice. Past performance, including simulated and backtested results, does not guarantee future results. You are solely responsible for any trading decisions and for complying with the regulations and broker terms applicable to you.
