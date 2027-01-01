import { useCallback, useEffect, useMemo, useState } from "react";
import { api, errText } from "../api";
import { CandlestickChart } from "../charts";
import { useApp } from "../ctx";
import { useApi } from "../hooks";
import { fmtAgo, fmtNum, fmtPct, fmtPrice, fmtTs, sourceLabel } from "../format";
import type { Candle, TimeframeInfo } from "../types";
import { Button, Card, Empty, ErrorLine, Notice, Pill, Spinner, TableWrap } from "../ui";

export default function Market(props: { onTrade: (symbol: string) => void }) {
  const { settings, toast, account } = useApp();
  const symbolsRes = useApi<any>("/api/market/symbols");
  const symbols: any[] = symbolsRes.data?.symbols || [];
  const timeframes: TimeframeInfo[] = symbolsRes.data?.timeframes || [];
  const [symbol, setSymbol] = useState<string>(() => (settings.pairs && settings.pairs[0]) || "EURUSD");
  const [timeframe, setTimeframe] = useState<string>(settings.timeframe || "H1");
  const [limit, setLimit] = useState<number>(240);
  const [quote, setQuote] = useState<any | null>(null);
  const [quoteErr, setQuoteErr] = useState<string | null>(null);
  const [quoteLoading, setQuoteLoading] = useState(false);

  const candlesRes = useApi<any>(`/api/market/candles?symbol=${symbol}&timeframe=${timeframe}&limit=${limit}`, [symbol, timeframe, limit]);
  const analysisRes = useApi<any>(`/api/market/analysis?symbol=${symbol}&timeframe=${timeframe}`, [symbol, timeframe]);

  const loadQuote = useCallback(async () => {
    setQuoteLoading(true);
    try {
      const d = await api<any>(`/api/market/quote?symbol=${symbol}&timeframe=${timeframe}`);
      setQuote(d.quote);
      setQuoteErr(null);
    } catch (e) {
      setQuoteErr(errText(e));
    } finally {
      setQuoteLoading(false);
    }
  }, [symbol, timeframe]);

  useEffect(() => {
    setQuote(null);
    loadQuote();
    const t = window.setInterval(loadQuote, 20000);
    return () => window.clearInterval(t);
  }, [loadQuote]);

  const spec = symbols.find((s) => s.code === symbol);
  const digits = candlesRes.data?.digits ?? spec?.digits ?? 5;
  const candles: Candle[] = candlesRes.data?.candles || [];
  const an = analysisRes.data;
  const analysis = an?.analysis;
  const prediction = an?.prediction;
  const decision = an?.decision;
  const modelMeta = an?.model;

  const verdict = useMemo(() => {
    if (!decision) return null;
    const dir = decision.direction;
    if (!dir) return { label: "NO SIGNAL", tone: "neutral" as const, text: "No active model" };
    if (dir === "neutral") return { label: "NEUTRAL", tone: "neutral" as const, text: "Model sees no edge above costs" };
    if (decision.actionable) return { label: dir === "buy" ? "BUY SIGNAL" : "SELL SIGNAL", tone: dir === "buy" ? ("good" as const) : ("bad" as const), text: "Model + strategy filters agree" };
    return { label: `${String(dir).toUpperCase()} (FILTERED OUT)`, tone: "warn" as const, text: "Model direction rejected by strategy filter" };
  }, [decision]);

  const sourceText = (s: string | null | undefined) => sourceLabel(s);
  const isRealBroker = String(candlesRes.data?.source || "").startsWith("broker_");

  return (
    <div className="stack">
      <Card title="Market & technical analysis" subtitle="Closed bars only. Free sources are delayed; spreads are modeled unless a broker feed is connected.">
        <div className="form-grid cols-3">
          <label className="field">
            <span className="field-label">Instrument</span>
            <select value={symbol} onChange={(e) => setSymbol(e.target.value)}>
              {symbols.map((s) => (
                <option key={s.code} value={s.code}>
                  {s.display} ({s.code})
                </option>
              ))}
            </select>
          </label>
          <label className="field">
            <span className="field-label">Timeframe</span>
            <select value={timeframe} onChange={(e) => setTimeframe(e.target.value)}>
              {timeframes.map((t) => (
                <option key={t.code} value={t.code}>
                  {t.code} — {t.label}
                </option>
              ))}
            </select>
          </label>
          <label className="field">
            <span className="field-label">Bars on chart</span>
            <select value={limit} onChange={(e) => setLimit(Number(e.target.value))}>
              {[120, 240, 400, 600, 1000].map((n) => (
                <option key={n} value={n}>
                  {n} bars
                </option>
              ))}
            </select>
          </label>
        </div>
        {spec?.note && <Notice tone="info">{spec.note}</Notice>}
        <div className="quote-bar">
          <div className="quote-main">
            {quote ? (
              <>
                <span className="quote-price">{fmtPrice(quote.mid, digits)}</span>
                <span className="quote-sub">
                  bid {fmtPrice(quote.bid, digits)} · ask {fmtPrice(quote.ask, digits)} · spread {fmtNum(quote.spread_pips, 2)} pips
                </span>
              </>
            ) : quoteErr ? (
              <span className="quote-sub">Quote unavailable</span>
            ) : (
              <Spinner label="Loading quote…" />
            )}
          </div>
          <div className="quote-meta">
            {quote && (
              <>
                <Pill tone={isRealBroker || String(quote.source || "").startsWith("broker_") ? "good" : String(quote.source || "").includes("synthetic") ? "warn" : "info"}>{sourceText(quote.source)}</Pill>
                {quote.stale && <Pill tone="warn">STALE / DELAYED</Pill>}
                {quote.modeled_spread && <Pill tone="info">MODELED SPREAD</Pill>}
                <span className="muted">
                  {quote.ts ? `${fmtTs(quote.ts)} (${fmtAgo(new Date(quote.ts * 1000).toISOString())})` : ""}
                </span>
              </>
            )}
            <Button tone="ghost" onClick={() => { loadQuote(); candlesRes.reload(); analysisRes.reload(); }} busy={quoteLoading || candlesRes.loading || analysisRes.loading}>
              Refresh
            </Button>
          </div>
        </div>
        {quoteErr && <ErrorLine error={quoteErr} />}
      </Card>

      <Card
        title={`${candlesRes.data?.display || symbol} · ${timeframe}`}
        subtitle={candlesRes.data ? `${candlesRes.data.total_bars} bars cached · source: ${sourceText(candlesRes.data.source)} · last bar ${candlesRes.data.candles?.length ? fmtTs(candlesRes.data.candles[candlesRes.data.candles.length - 1].t) : "—"}` : undefined}
        actions={<Button tone="primary" onClick={() => props.onTrade(symbol)}>Open order ticket</Button>}
      >
        {candlesRes.error && <ErrorLine error={candlesRes.error} />}
        {candlesRes.loading && !candles.length ? <Spinner label="Loading candles…" /> : candles.length ? <CandlestickChart candles={candles} digits={digits} /> : !candlesRes.error ? <Empty>No candles returned.</Empty> : null}
        {candlesRes.data?.note && <p className="fine-print">{candlesRes.data.note}</p>}
      </Card>

      <Card
        title="AI decision"
        subtitle={modelMeta ? `Active model v${modelMeta.version} (${modelMeta.algorithm}), trained ${fmtAgo(modelMeta.trained_at)}, horizon ${modelMeta.horizon_bars} bars` : "No active model for this instrument/timeframe"}
        actions={
          verdict && (
            <Pill tone={verdict.tone}>
              {verdict.label}
            </Pill>
          )
        }
      >
        {analysisRes.error && <ErrorLine error={analysisRes.error} />}
        {analysisRes.loading && !an ? (
          <Spinner label="Computing analysis…" />
        ) : !an ? null : (
          <>
            {an.source && (
              <p className="fine-print">
                Data source: {sourceText(an.source)} · analysis of last closed bar {an.last_bar_time_iso ? fmtAgo(an.last_bar_time_iso) : ""}
              </p>
            )}
            {verdict && (
              <Notice tone={verdict.tone === "good" ? "good" : verdict.tone === "bad" ? "warn" : verdict.tone}>
                <b>{verdict.label}</b> — {verdict.text}. {an.source && !String(an.source).startsWith("broker_") ? "This is a research signal on delayed/modeled data, not an execution-grade quote." : ""}
              </Notice>
            )}
            {!prediction && (
              <Notice tone="warn">
                No active calibrated model for {symbol} {timeframe}. The technical analysis below is available, but the AI prediction needs a trained model. Go to <b>AI Models</b> to train one.
              </Notice>
            )}
            {prediction && (
              <div className="prob-block">
                <div className="prob-head">
                  <span>
                    Model call: <b>{String(prediction.direction).toUpperCase()}</b> at <b>{fmtPct(prediction.confidence * 100, 1, false)}</b> confidence
                  </span>
                  <span className="muted">horizon {prediction.horizon} bars · model v{prediction.model_version}</span>
                </div>
                <div className="probs">
                  {(["sell", "neutral", "buy"] as const).map((k) => (
                    <div key={k} className={`prob-row prob-${k}`}>
                      <span className="prob-label">{k}</span>
                      <div className="prob-track">
                        <div className="prob-fill" style={{ width: `${Math.round((prediction.probs[k] || 0) * 100)}%` }} />
                      </div>
                      <span className="prob-val">{fmtPct((prediction.probs[k] || 0) * 100, 1, false)}</span>
                    </div>
                  ))}
                </div>
              </div>
            )}
            {modelMeta && (
              <div className="model-meta muted">
                Out-of-sample accuracy {modelMeta.oos_accuracy !== null && modelMeta.oos_accuracy !== undefined ? fmtPct(modelMeta.oos_accuracy * 100, 1, false) : "—"} vs majority-class baseline {modelMeta.baseline_accuracy !== null && modelMeta.baseline_accuracy !== undefined ? fmtPct(modelMeta.baseline_accuracy * 100, 1, false) : "—"} · calibration error (ECE) {modelMeta.oos_ece !== null && modelMeta.oos_ece !== undefined ? fmtNum(modelMeta.oos_ece, 3) : "—"}
              </div>
            )}
            {decision?.reasons?.length > 0 && (
              <>
                <h4 className="sub-head">Strategy check ({decision.strategy})</h4>
                <ul className="reason-list">
                  {decision.reasons.map((r: string, i: number) => (
                    <li key={i}>{r}</li>
                  ))}
                </ul>
              </>
            )}
            {analysis?.ok && (
              <>
                <h4 className="sub-head">Technical picture</h4>
                <div className="pill-row">
                  <Pill tone={analysis.trend === "bullish" ? "good" : analysis.trend === "bearish" ? "bad" : "neutral"}>Trend: {analysis.trend}</Pill>
                  <Pill tone={analysis.momentum === "bullish" ? "good" : analysis.momentum === "bearish" ? "bad" : "neutral"}>Momentum: {analysis.momentum}</Pill>
                  <Pill tone={analysis.volatility === "high" ? "warn" : "neutral"}>Volatility: {analysis.volatility}</Pill>
                  <Pill tone={analysis.risk_level === "high" ? "warn" : "neutral"}>Risk: {analysis.risk_level}</Pill>
                  <Pill tone="info">RSI state: {analysis.rsi_state}</Pill>
                  <Pill tone="neutral">Condition: {analysis.condition}</Pill>
                  <Pill tone="neutral">Session: {analysis.session} (UTC)</Pill>
                </div>
                <div className="stats-grid compact">
                  {Object.entries(analysis.indicators || {}).map(([k, v]) => (
                    <div className="mini-stat" key={k}>
                      <span className="mini-label">{k}</span>
                      <span className="mini-value">{typeof v === "number" ? fmtNum(v as number, Math.abs(v as number) < 1 ? 5 : 2) : String(v)}</span>
                    </div>
                  ))}
                </div>
                {analysis.patterns?.length > 0 && (
                  <p className="fine-print">
                    Candle patterns: {(analysis.patterns as string[]).map((p) => p.replace(/_/g, " ")).join(", ")}
                  </p>
                )}
                <details className="details">
                  <summary>Full technical reasons ({analysis.reasons?.length || 0})</summary>
                  <ul className="reason-list">
                    {(analysis.reasons || []).map((r: string, i: number) => (
                      <li key={i}>{r}</li>
                    ))}
                  </ul>
                </details>
              </>
            )}
            {analysis && analysis.ok === false && <Notice tone="warn">{analysis.error || "Technical analysis unavailable."}</Notice>}
          </>
        )}
      </Card>

      {analysis?.ok && analysis.indicators && (
        <Card title="Indicator reference" subtitle="Values at the last closed bar, computed by the backend indicator library">
          <TableWrap>
            <table className="tbl">
              <thead>
                <tr>
                  <th>Indicator</th>
                  <th>Value</th>
                  <th>Reading</th>
                </tr>
              </thead>
              <tbody>
                <tr>
                  <td>EMA 20 / 50 / 200</td>
                  <td>
                    {fmtPrice(analysis.indicators.ema20, digits)} / {fmtPrice(analysis.indicators.ema50, digits)} / {fmtPrice(analysis.indicators.ema200, digits)}
                  </td>
                  <td>{analysis.trend}</td>
                </tr>
                <tr>
                  <td>RSI(14)</td>
                  <td>{fmtNum(analysis.indicators.rsi14, 2)}</td>
                  <td>{analysis.rsi_state}</td>
                </tr>
                <tr>
                  <td>MACD line / signal / histogram</td>
                  <td>
                    {fmtNum(analysis.indicators.macd_line, digits + 1)} / {fmtNum(analysis.indicators.macd_signal, digits + 1)} / {fmtNum(analysis.indicators.macd_hist, digits + 1)}
                  </td>
                  <td>{analysis.momentum}</td>
                </tr>
                <tr>
                  <td>ATR(14) / % of price / vs 100-bar average</td>
                  <td>
                    {fmtNum(analysis.indicators.atr14, digits + 1)} / {fmtNum(analysis.indicators.atr_pct, 3)}% / {fmtNum(analysis.indicators.atr_ratio, 2)}x
                  </td>
                  <td>{analysis.volatility} volatility</td>
                </tr>
                <tr>
                  <td>ADX(14) / DI+ / DI−</td>
                  <td>
                    {fmtNum(analysis.indicators.adx14, 2)} / {fmtNum(analysis.indicators.di_plus, 2)} / {fmtNum(analysis.indicators.di_minus, 2)}
                  </td>
                  <td>{analysis.indicators.adx14 >= 20 ? "trending" : "weak trend"}</td>
                </tr>
                <tr>
                  <td>Stochastic %K / %D</td>
                  <td>
                    {fmtNum(analysis.indicators.stoch_k, 2)} / {fmtNum(analysis.indicators.stoch_d, 2)}
                  </td>
                  <td>—</td>
                </tr>
                <tr>
                  <td>Bollinger upper / mid / lower</td>
                  <td>
                    {fmtPrice(analysis.indicators.bb_upper, digits)} / {fmtPrice(analysis.indicators.bb_mid, digits)} / {fmtPrice(analysis.indicators.bb_lower, digits)}
                  </td>
                  <td>—</td>
                </tr>
                <tr>
                  <td>Support / resistance (50 bars)</td>
                  <td>
                    {fmtPrice(analysis.indicators.support, digits)} / {fmtPrice(analysis.indicators.resistance, digits)}
                  </td>
                  <td>—</td>
                </tr>
                <tr>
                  <td>Trading cost</td>
                  <td>
                    spread {fmtNum(analysis.indicators.spread_pips, 2)} pips = {fmtNum(analysis.indicators.spread_vs_atr, 3)} ATR
                  </td>
                  <td>{analysis.indicators.spread_vs_atr > 0.25 ? "high vs volatility" : "normal"}</td>
                </tr>
              </tbody>
            </table>
          </TableWrap>
          <p className="fine-print">Account currently pricing on gateway: {account?.gateway || settings.gateway}. {isRealBroker ? "Chart data comes from your broker feed." : "Chart data is delayed/modeled, not tick-accurate broker data."}</p>
        </Card>
      )}
    </div>
  );
}
