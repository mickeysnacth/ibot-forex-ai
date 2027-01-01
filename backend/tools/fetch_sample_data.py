#!/usr/bin/env python3
"""Fetch real historical OHLCV from Yahoo Finance into data/sample_ohlcv/*.csv.

These files let iBOT FOREX AI run fully offline on genuine market history through
the "sample" market-data provider (label: ``sample_historical``).

Usage (from the backend directory):
    python tools/fetch_sample_data.py
    python tools/fetch_sample_data.py --symbols EURUSD,XAUUSD --timeframes H1,D1
    python tools/fetch_sample_data.py --force --out ../data/sample_ohlcv

Notes
-----
* H4 is produced automatically by the app by resampling the H1 file, so it does
  not need its own CSV.
* The last row returned by Yahoo's chart API is the still-forming bar and is
  dropped, exactly like the live YahooProvider does.
* Data is free/delayed Yahoo Finance chart data; it is historical, not tick data.
"""
from __future__ import annotations

import argparse
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import httpx  # noqa: E402

from app.config import settings  # noqa: E402
from app.market.providers import YAHOO_CHART_URL, YAHOO_HEADERS, SampleProvider  # noqa: E402
from app.symbols import SYMBOLS, TIMEFRAMES, resolve_symbol, resolve_timeframe  # noqa: E402

SUPPORTED = ("M5", "M15", "H1", "D1")
BACKOFF_SECONDS = (2.0, 5.0, 12.0, 25.0)


def fetch_yahoo(client: httpx.Client, ticker: str, interval: str, range_: str, retries: int = 4) -> list[dict]:
    quoted = urllib.parse.quote(ticker, safe="")
    url = YAHOO_CHART_URL.format(ticker=quoted) + f"?interval={interval}&range={range_}&includePrePost=false"
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            resp = client.get(url)
            if resp.status_code == 429 or resp.status_code == 999:
                last_err = RuntimeError(f"Yahoo rate limited (HTTP {resp.status_code})")
            elif resp.status_code != 200:
                last_err = RuntimeError(f"Yahoo HTTP {resp.status_code}: {resp.text[:120]}")
            else:
                payload = resp.json()
                result = payload["chart"]["result"][0]
                stamps = result.get("timestamp") or []
                quote = result["indicators"]["quote"][0]
                rows: list[dict] = []
                for i, ts in enumerate(stamps):
                    o, h, l, c = quote["open"][i], quote["high"][i], quote["low"][i], quote["close"][i]
                    if None in (o, h, l, c):
                        continue
                    vol = (quote.get("volume") or [None] * len(stamps))[i] or 0
                    rows.append({"ts": int(ts), "open": float(o), "high": float(h), "low": float(l), "close": float(c), "volume": float(vol)})
                rows.sort(key=lambda r: r["ts"])
                if not rows:
                    raise RuntimeError("no rows returned")
                # drop the still-forming bar, as the live provider does
                rows = rows[:-1]
                return rows
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
            last_err = exc
        if attempt < retries - 1:
            time.sleep(BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)])
    raise RuntimeError(str(last_err))


def _range_label(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch Yahoo Finance history into the sample CSV directory.")
    parser.add_argument("--symbols", default=",".join(SYMBOLS), help="Comma-separated app symbols (default: all)")
    parser.add_argument("--timeframes", default="H1,D1", help="Comma-separated timeframes from: M5, M15, H1, D1")
    parser.add_argument("--out", default=str(settings.sample_dir), help="Output directory (default: %(default)s)")
    parser.add_argument("--force", action="store_true", help="Re-download files that already exist")
    parser.add_argument("--sleep", type=float, default=1.5, help="Pause between requests in seconds (default: 1.5)")
    args = parser.parse_args(argv)

    try:
        codes = [resolve_symbol(s.strip()).code for s in args.symbols.split(",") if s.strip()]
    except KeyError as exc:
        print(f"error: {exc.args[0] if exc.args else exc}", file=sys.stderr)
        return 2
    try:
        timeframes = [resolve_timeframe(t.strip()) for t in args.timeframes.split(",") if t.strip()]
    except KeyError as exc:
        print(f"error: {exc.args[0] if exc.args else exc}", file=sys.stderr)
        return 2
    bad = [t for t in timeframes if t not in SUPPORTED]
    if bad:
        print(f"error: unsupported timeframe(s) {bad}. Use: {', '.join(SUPPORTED)} (H4 is resampled from H1 automatically).", file=sys.stderr)
        return 2
    # de-duplicate while preserving order
    codes = list(dict.fromkeys(codes))
    timeframes = list(dict.fromkeys(timeframes))

    outdir = Path(args.out)
    provider = SampleProvider(outdir)
    failures: list[str] = []
    saved: list[str] = []
    t0 = time.monotonic()

    with httpx.Client(headers=YAHOO_HEADERS, follow_redirects=True, timeout=60.0) as client:
        for code in codes:
            spec = SYMBOLS[code]
            for tf in timeframes:
                meta = TIMEFRAMES[tf]
                path = outdir / f"{code}_{tf}.csv"
                if path.is_file() and not args.force:
                    print(f"skip  {path.name}: already exists (use --force to refresh)")
                    continue
                label = f"{code} ({spec.yahoo}) {tf} [{meta['yahoo_interval']}/{meta['yahoo_range']}]"
                print(f"fetch {label} ...", end=" ", flush=True)
                try:
                    rows = fetch_yahoo(client, spec.yahoo, meta["yahoo_interval"], meta["yahoo_range"])
                except Exception as exc:  # network / API failures are reported, not fatal for other files
                    print(f"FAILED: {exc}")
                    failures.append(f"{code} {tf}: {exc}")
                    continue
                if len(rows) < 50:
                    print(f"FAILED: only {len(rows)} rows returned")
                    failures.append(f"{code} {tf}: insufficient rows ({len(rows)})")
                    continue
                path_out = provider.save_csv(code, tf, rows)
                saved.append(path_out.name)
                size_kb = path_out.stat().st_size / 1024.0
                print(f"ok {len(rows)} bars {_range_label(rows[0]['ts'])} .. {_range_label(rows[-1]['ts'])} ({size_kb:.0f} KB)")
                if args.sleep > 0:
                    time.sleep(args.sleep)

    print()
    print(f"Saved {len(saved)} file(s) to {outdir} in {time.monotonic() - t0:.1f}s")
    if saved:
        print("Files: " + ", ".join(sorted(saved)))
    if failures:
        print(f"{len(failures)} failure(s):", file=sys.stderr)
        for f in failures:
            print(f"  - {f}", file=sys.stderr)
        return 1
    if not saved:
        print("Nothing downloaded.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
