"""Market data provider and MarketService tests (no external network)."""
from __future__ import annotations

import asyncio
import csv
import time

import pytest
from sqlalchemy import select

from app import database
from app.config import settings
from app.market.providers import (
    ProviderRouter,
    ProviderUnavailable,
    SampleProvider,
    SyntheticProvider,
    YahooProvider,
    normalize_candles,
    resample_candles,
)
from app.market.service import MarketService, load_candles, load_candle_source
from app.models import Candle
from app.symbols import SYMBOLS


def test_normalize_candles_sorts_dedupes_and_repairs():
    rows = [
        {"ts": 200, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": -5},  # high/low repaired, volume floored
        {"ts": 100, "open": 1.0, "high": 1.2, "low": 0.9, "close": 1.1, "volume": 10},
        {"ts": 100, "open": 1.0, "high": 1.3, "low": 0.8, "close": 1.2, "volume": 11},  # duplicate ts -> last wins
        {"ts": 150, "open": -1, "high": 1, "low": 1, "close": 1},  # invalid negative price
        {"ts": "bad", "open": 1, "high": 1, "low": 1, "close": 1},
        {"ts": 250, "open": float("nan"), "high": 1, "low": 1, "close": 1},
    ]
    out = normalize_candles(rows)
    assert [r["ts"] for r in out] == [100, 200]
    assert out[0]["close"] == 1.2 and out[0]["volume"] == 11
    assert out[1]["high"] == 1.0 and out[1]["low"] == 1.0 and out[1]["volume"] == 0.0


def test_resample_hourly_to_h4_buckets_by_time_not_bar_count():
    # 8 hourly candles: two complete 4-hour buckets
    base = 1_700_000_000 - (1_700_000_000 % 3600)
    rows = []
    for i in range(8):
        rows.append({"ts": base + i * 3600, "open": 1.0 + i * 0.01, "high": 1.05 + i * 0.01, "low": 0.95 + i * 0.01, "close": 1.02 + i * 0.01, "volume": 10.0 + i})
    out = resample_candles(rows, 4)
    assert len(out) == 2
    first, second = out
    assert first["ts"] == base and second["ts"] == base + 4 * 3600
    assert first["open"] == rows[0]["open"] and first["close"] == rows[3]["close"]
    assert first["high"] == max(r["high"] for r in rows[:4]) and first["low"] == min(r["low"] for r in rows[:4])
    assert first["volume"] == sum(r["volume"] for r in rows[:4])
    assert second["open"] == rows[4]["open"] and second["close"] == rows[7]["close"]
    # incomplete last bucket is dropped
    out2 = resample_candles(rows[:7], 4)
    assert len(out2) == 1
    # factor 1 and empty input are pass-through
    assert resample_candles(rows, 1) == rows
    assert resample_candles([], 4) == []
    # gaps (weekend) don't crash; partial middle bucket is still emitted
    gapped = rows[:4] + [dict(r, ts=r["ts"] + 2 * 86400) for r in rows[4:]]
    out3 = resample_candles(gapped, 4)
    assert len(out3) == 2


def test_synthetic_provider_is_deterministic_and_labelled():
    spec = SYMBOLS["EURUSD"]
    p = SyntheticProvider()
    a = asyncio.run(p.fetch_candles(spec, "H1"))
    b = asyncio.run(p.fetch_candles(spec, "H1"))
    assert a.source == "synthetic_simulated"
    assert len(a.candles) == 2600 == len(b.candles)
    assert [c["close"] for c in a.candles] == [c["close"] for c in b.candles]
    ts = [c["ts"] for c in a.candles]
    assert ts == sorted(ts) and len(set(ts)) == len(ts)
    assert ts[1] - ts[0] == 3600
    assert ts[-1] < time.time()  # only closed bars
    for c in a.candles[:50]:
        assert c["low"] <= min(c["open"], c["close"]) <= max(c["open"], c["close"]) <= c["high"]
    # other timeframes have different spacing
    m15 = asyncio.run(p.fetch_candles(spec, "M15"))
    assert m15.candles[1]["ts"] - m15.candles[0]["ts"] == 900
    q = asyncio.run(p.fetch_quote(spec, "H1"))
    last = a.candles[-1]
    assert q["mid"] == last["close"] and q["bid"] < q["mid"] < q["ask"]
    assert q["source"] == "synthetic_simulated" and q["delayed"] is True


def test_sample_provider_roundtrip_and_h4_resample(tmp_path):
    sp = SampleProvider(directory=tmp_path)
    spec = SYMBOLS["GBPUSD"]
    with pytest.raises(ProviderUnavailable):
        asyncio.run(sp.fetch_candles(spec, "H1"))
    base = 1_700_000_000 - (1_700_000_000 % 3600)
    rows = [{"ts": base + i * 3600, "open": 1.2 + i * 1e-4, "high": 1.201 + i * 1e-4, "low": 1.199 + i * 1e-4, "close": 1.2005 + i * 1e-4, "volume": 5.0} for i in range(12)]
    path = sp.save_csv("GBPUSD", "H1", rows)
    assert path.is_file()
    with path.open() as fh:
        header = next(csv.reader(fh))
    assert header == ["ts", "open", "high", "low", "close", "volume"]
    got = asyncio.run(sp.fetch_candles(spec, "H1"))
    assert got.source == "sample_historical" and len(got.candles) == 12
    assert got.candles[0]["open"] == pytest.approx(rows[0]["open"])
    # H4 is produced by resampling the stored H1 file
    h4 = asyncio.run(sp.fetch_candles(spec, "H4"))
    assert len(h4.candles) == 3
    assert "resampled" in h4.source
    assert h4.candles[0]["close"] == pytest.approx(rows[3]["close"])
    # a tiny file is rejected
    sp.save_csv("GBPUSD", "M15", rows[:3])
    with pytest.raises(ProviderUnavailable):
        asyncio.run(sp.fetch_candles(spec, "M15"))


def _yahoo_payload(n=16, price=1.0850):
    base = 1_700_000_000 - (1_700_000_000 % 3600)
    stamps = [base + i * 3600 for i in range(n)]
    o = [price + i * 0.0001 for i in range(n)]
    c = [v + 0.0001 for v in o]
    h = [max(a, b) + 0.0002 for a, b in zip(o, c)]
    l = [min(a, b) - 0.0002 for a, b in zip(o, c)]
    return {
        "chart": {
            "result": [{
                "meta": {"regularMarketPrice": price + 0.0007, "regularMarketTime": int(time.time()) - 30},
                "timestamp": stamps,
                "indicators": {"quote": [{"open": o, "high": h, "low": l, "close": c, "volume": [100] * n}]},
            }],
            "error": None,
        }
    }


def test_yahoo_provider_parses_drops_forming_bar_and_resamples(monkeypatch):
    spec = SYMBOLS["EURUSD"]
    payload_sizes = [16]
    calls = []

    async def fake_get_json(self, client, url):
        calls.append(url)
        return _yahoo_payload(n=payload_sizes[0])

    monkeypatch.setattr(YahooProvider, "_get_json", fake_get_json)
    yp = YahooProvider(timeout=1.2)
    series = asyncio.run(yp.fetch_candles(spec, "H1"))
    assert "EURUSD%3DX" in calls[0] and "interval=60m" in calls[0] and "range=2y" in calls[0]
    assert len(series.candles) == 15  # last (still forming) bar dropped
    assert series.source == "yahoo_delayed:EURUSD=X"
    # tiny history cannot produce a usable H4 series -> honest error rather than 3 bars
    with pytest.raises(ProviderUnavailable):
        asyncio.run(yp.fetch_candles(spec, "H4"))
    assert "interval=60m" in calls[1] and "range=2y" in calls[1]
    # with enough hourly bars, H4 is resampled by 4: 51 hourly -> 12 complete H4 bars (3 leftover dropped)
    payload_sizes[0] = 52
    h4 = asyncio.run(yp.fetch_candles(spec, "H4"))
    hourly_51 = asyncio.run(yp.fetch_candles(spec, "H1"))
    assert len(hourly_51.candles) == 51
    assert len(h4.candles) == 12
    assert "resampled" in h4.source
    assert h4.candles[0]["close"] == hourly_51.candles[3]["close"]
    assert h4.candles[1]["ts"] - h4.candles[0]["ts"] == 4 * 3600
    # quote uses the latest price from meta with modelled spread
    q = asyncio.run(yp.fetch_quote(spec, "H1"))
    assert q["mid"] == pytest.approx(1.0857) and q["bid"] < q["mid"] < q["ask"]
    assert q["source"] == "yahoo_delayed:EURUSD=X" and q["delayed"] is True
    # Gold uses the GC=F future ticker
    calls.clear()
    asyncio.run(yp.fetch_candles(SYMBOLS["XAUUSD"], "H1"))
    assert "GC%3DF" in calls[0]
    # a malformed payload raises a clear error instead of returning garbage
    async def bad_get_json(self, client, url):
        return {"chart": {"result": None, "error": {"description": "No data found"}}}

    monkeypatch.setattr(YahooProvider, "_get_json", bad_get_json)
    with pytest.raises(ProviderUnavailable) as exc:
        asyncio.run(yp.fetch_candles(spec, "H1"))
    assert "EURUSD" in str(exc.value)


def test_yahoo_provider_drops_rows_with_null_fields(monkeypatch):
    spec = SYMBOLS["EURUSD"]
    payload = _yahoo_payload(n=14)
    q = payload["chart"]["result"][0]["indicators"]["quote"][0]
    q["open"][3] = None
    q["close"][5] = None
    q["volume"] = None  # missing volume list is tolerated

    async def fake(self, client, url):
        return payload

    monkeypatch.setattr(YahooProvider, "_get_json", fake)
    series = asyncio.run(YahooProvider(timeout=1.0).fetch_candles(spec, "H1"))
    assert len(series.candles) == 14 - 1 - 2  # 1 forming + 2 null rows dropped


def test_provider_router_chain_and_source_labels(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "sample_dir", tmp_path)
    assert ProviderRouter(mode="synthetic").chain == ["synthetic"]
    assert ProviderRouter(mode="sample").chain == ["sample"]
    assert ProviderRouter(mode="auto").chain == ["yahoo", "sample", "synthetic"]
    router = ProviderRouter(mode="auto")
    router.chain = ["sample", "synthetic"]  # sample dir empty -> falls through to synthetic
    series = asyncio.run(router.fetch_candles("EURUSD", "H1"))
    assert series.source == "synthetic_simulated"
    router2 = ProviderRouter(mode="sample")
    with pytest.raises(ProviderUnavailable):
        asyncio.run(router2.fetch_candles("EURUSD", "H1"))
    assert router2.last_errors


def test_market_service_persists_candles_and_quotes():
    ms = MarketService(router=ProviderRouter(mode="synthetic"))
    rows, src = asyncio.run(ms.get_candles("EURUSD", "H1", limit=100))
    assert src == "synthetic_simulated" and len(rows) == 100
    with database.session_scope() as db:
        total = len(db.execute(select(Candle).where(Candle.symbol == "EURUSD", Candle.timeframe == "H1")).scalars().all())
        assert total == 2600
        assert load_candle_source(db, "EURUSD", "H1") == "synthetic_simulated"
        assert len(load_candles(db, "EURUSD", "H1", limit=5)) == 5
        # ascending order
        all_rows = load_candles(db, "EURUSD", "H1")
        assert [r["ts"] for r in all_rows] == sorted(r["ts"] for r in all_rows)
    # second call is served from the store, not the provider
    again, src2 = asyncio.run(ms.get_candles("EURUSD", "H1", limit=10))
    assert len(again) == 10 and src2 == "synthetic_simulated"
    # quote is normalized with spread and cached
    q = asyncio.run(ms.get_quote("EURUSD", "H1"))
    assert q["spread_pips"] == pytest.approx(1.0)
    assert ms.cached_quote("EURUSD")["mid"] == q["mid"]
    ms.put_quote({"symbol": "GBPUSD", "bid": 1.26, "ask": 1.2602, "mid": 1.2601, "ts": int(time.time()), "source": "test"})
    assert "GBPUSD" in ms.all_cached_quotes()
    st = asyncio.run(ms.status())
    assert st["provider_mode"] == "synthetic" and st["chain"] == ["synthetic"]
    assert "EURUSD/H1" in st["sources"]
