import { useEffect, useMemo, useRef, useState } from "react";
import { api, errText } from "../api";
import { LineChart } from "../charts";
import { useApp } from "../ctx";
import { useApi } from "../hooks";
import { fmtDate, fmtFrac, fmtIso, fmtNum, fmtPct, fmtPrice, fmtUsd, sourceLabel, toneForPnl } from "../format";
import type { BacktestResult, BacktestSymbolResult } from "../types";
import { Button, Card, Empty, ErrorLine, Field, Notice, Pill, Spinner, Stat, TableWrap } from "../ui";

const STRATEGY_INFO: Record<string, string> = {
  ai: "AI model only: calibrated probability above the confidence threshold and above trading-cost deadband; no technical filter.",
  ai_trend: "AI direction must agree with the EMA20/50/200 trend (with slope confirmation).",
  ai_strict: "AI direction + trend + MACD momentum + RSI not extreme.",
  ma_rsi: "Non-ML baseline: EMA trend + MACD momentum + RSI above/below 50. Does not use the AI model.",
  buy_hold: "Buy and hold one position across the test window — a benchmark for the other strategies.",
};

const ALGO_LABEL: Record<string, string> = {
  hist_gradient_boosting: "Gradient boosting (trees)",
  logistic: "Logistic regression (baseline)",
};

export default function Backtest() {
  const { settings, system, toast } = useApp();
  const symbols = useMemo(() => system?.options?.symbols || [], [system]);
  const timeframes = useMemo(() => system?.options?.timeframes || [], [system]);
  const strategies = system?.options?.strategies || ["ai", "ai_trend", "ai_strict", "ma_rsi", "buy_hold"];
  const algorithms = system?.options?.algorithms || ["hist_gradient_boosting", "logistic"];

  const [sel, setSel] = useState<string[]>(() => settings.pairs || ["EURUSD"]);
  const [timeframe, setTimeframe] = useState(settings.timeframe || "H1");
  const [strategy, setStrategy] = useState("ai");
  const [algorithm, setAlgorithm] = useState(settings.model_algorithm || "hist_gradient_boosting");
  const [balance, setBalance] = useState("10000");
  const [testFrac, setTestFrac] = useState("35");
  const [running, setRunning] = useState(false);
  const [elapsed, setElapsed] = useState(0);
  const [result, setResult] = useState<BacktestResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loadingRun, setLoadingRun] = useState<number | null>(null);
  const history = useApi<any>("/api/backtest/history?limit=20");
  const timer = useRef<number | undefined>(undefined);

  useEffect(() => {
    if (!running) {
      if (timer.current) window.clearInterval(timer.current);
      return;
    }
    const started = Date.now();
    setElapsed(0);
    timer.current = window.setInterval(() => setElapsed(Math.floor((Date.now() - started) / 1000)), 1000);
    return () => {
      if (timer.current) window.clearInterval(timer.current);
    };
  }, [running]);

  const toggleSymbol = (code: string) => {
    setSel((cur) => (cur.includes(code) ? cur.filter((c) => c !== code) : [...cur, code]));
  };

  const run = async () => {
    if (sel.length === 0) {
      setError("Select at least one instrument.");
      return;
    }
    const bal = Number(balance);
    if (!Number.isFinite(bal) || bal <= 100) {
      setError("Initial balance must be greater than 100.");
      return;
    }
    const tf = Number(testFrac);
    if (!Number.isFinite(tf) || tf < 15 || tf > 60) {
      setError("Test segment must be between 15% and 60% of the data.");
      return;
    }
    setRunning(true);
    setError(null);
    try {
      const res = await api<any>("/api/backtest/run", {
        method: "POST",
        body: { symbols: sel, timeframe, strategy, initial_balance: bal, test_frac: tf / 100, algorithm },
      });
      setResult(res.result);
      toast(`Backtest finished: net ${fmtUsd(res.result?.portfolio?.net_pnl)} over ${res.result?.portfolio?.trades} trades`, (res.result?.portfolio?.net_pnl ?? 0) >= 0 ? "good" : "warn");
      history.reload();
    } catch (e) {
      const msg = errText(e);
      setError(msg);
      toast(`Backtest failed: ${msg}`, "bad");
    } finally {
      setRunning(false);
    }
  };

  const openHistory = async (id: number) => {
    setLoadingRun(id);
    setError(null);
    try {
      const d = await api<any>(`/api/backtest/${id}`);
      setResult(d.result);
      window.scrollTo({ top: 0, behavior: "smooth" });
    } catch (e) {
      setError(errText(e));
    } finally {
      setLoadingRun(null);
    }
  };

  const usesMl = strategy.startsWith("ai");
  const symbolsRes: Record<string, BacktestSymbolResult> = result?.symbols || {};
  const usesSampleData = Object.values(symbolsRes).some((s) => String(s.data_source || "").includes("sample"));
  const usesSynthetic = Object.values(symbolsRes).some((s) => String(s.data_source || "").includes("synthetic"));

  return (
    <div className="stack">
      <Card title="Backtest" subtitle="Walk-forward, cost-aware backtests on closed candles. Signals are computed on closed bars and filled at the next bar's open.">
        <div className="form-grid cols-3">
          <Field label="Strategy">
            <select value={strategy} onChange={(e) => setStrategy(e.target.value)}>
              {strategies.map((s: string) => (
                <option key={s} value={s}>
                  {s}
                </option>
              ))}
            </select>
          </Field>
          <Field label="Timeframe">
            <select value={timeframe} onChange={(e) => setTimeframe(e.target.value)}>
              {(timeframes.length ? timeframes : ["M5", "M15", "H1", "H4", "D1"].map((c) => ({ code: c, label: c }))).map((t: any) => (
                <option key={t.code} value={t.code}>
                  {t.code} — {t.label}
                </option>
              ))}
            </select>
          </Field>
          <Field label="ML algorithm" hint={usesMl ? undefined : "Not used by this strategy."}>
            <select value={algorithm} onChange={(e) => setAlgorithm(e.target.value)} disabled={!usesMl}>
              {algorithms.map((a: string) => (
                <option key={a} value={a}>
                  {ALGO_LABEL[a] || a}
                </option>
              ))}
            </select>
          </Field>
          <Field label="Initial balance (USD)">
            <input type="number" inputMode="decimal" min="101" step="100" value={balance} onChange={(e) => setBalance(e.target.value)} />
          </Field>
          <Field label="Out-of-sample test segment (%)" hint="The remaining earlier part is used for training / warm-up. 15–60%.">
            <input type="number" inputMode="decimal" min="15" max="60" step="1" value={testFrac} onChange={(e) => setTestFrac(e.target.value)} />
          </Field>
          <Field label="Instruments">
            <div className="checks">
              {(symbols.length ? symbols : sel.map((c) => ({ code: c, display: c }))).map((s: any) => (
                <label key={s.code} className="check">
                  <input type="checkbox" checked={sel.includes(s.code)} onChange={() => toggleSymbol(s.code)} />
                  <span>{s.code}</span>
                </label>
              ))}
            </div>
          </Field>
        </div>
        <p className="fine-print">
          <b>{strategy}:</b> {STRATEGY_INFO[strategy] || ""} Backtest uses the saved risk configuration (risk per trade {fmtNum(settings.risk?.risk_per_trade_pct ?? 0, 2)}%, SL {fmtNum(settings.risk?.stop_loss_atr_mult ?? 0, 2)}×ATR, TP {fmtNum(settings.risk?.take_profit_atr_mult ?? 0, 2)}×ATR) and modeled spread + commission costs.
        </p>
        <div className="btn-row">
          <Button tone="primary" onClick={run} busy={running}>
            {running ? `Running backtest… ${elapsed}s` : "Run backtest"}
          </Button>
          {result && (
            <Button tone="ghost" onClick={() => setResult(null)} disabled={running}>
              Clear result
            </Button>
          )}
        </div>
        {running && (
          <Notice tone="info">
            <Spinner label={`Backtesting ${sel.join(", ")} on ${timeframe} with ${strategy}… (${elapsed}s elapsed)`} />
            <div className="fine-print">AI strategies train walk-forward models across several blocks; this can take from several seconds to a few minutes on a phone. Only one backtest runs at a time on the server.</div>
          </Notice>
        )}
        {error && <Notice tone="bad">Backtest error: {error}</Notice>}
      </Card>

      {result && (
        <>
          <Card
            title={`Result: ${result.strategy} on ${result.timeframe}`}
            subtitle={`${result.requested_symbols?.join(", ") || Object.keys(symbolsRes).join(", ")} · initial ${fmtNum(result.initial_balance, 2)} USD · out-of-sample test segment ${fmtNum((result.test_frac ?? 0) * 100, 0)}% · ${result.algorithm ? `algorithm ${ALGO_LABEL[result.algorithm] || result.algorithm}` : "no ML model"}`}
          >
            {(usesSampleData || usesSynthetic) && (
              <Notice tone="warn">
                Data source: {[usesSampleData ? "bundled sample history (Yahoo Finance, delayed)" : null, usesSynthetic ? "synthetic generated prices" : null].filter(Boolean).join(" + ")}. {usesSynthetic ? "Synthetic results test mechanics only and say nothing about real markets." : "Free historical data is delayed and uses modeled spreads; treat results as indicative research, not a promise of broker execution."}
              </Notice>
            )}
            <div className="stats-grid">
              <Stat label="Net P&L" value={fmtUsd(result.portfolio.net_pnl)} tone={toneForPnl(result.portfolio.net_pnl)} hint={`Final equity ${fmtNum(result.portfolio.final_equity, 2)}`} />
              <Stat label="Return" value={fmtPct(result.portfolio.return_pct)} tone={toneForPnl(result.portfolio.return_pct)} />
              <Stat label="Trades" value={fmtNum(result.portfolio.trades, 0)} hint={`${result.portfolio.win_rate !== null ? `win rate ${fmtFrac(result.portfolio.win_rate)}` : "no trades"}`} />
              <Stat label="Profit factor" value={result.portfolio.profit_factor !== null && result.portfolio.profit_factor !== undefined ? fmtNum(result.portfolio.profit_factor, 2) : "—"} />
            </div>
            {result.errors && Object.keys(result.errors).length > 0 && (
              <Notice tone="warn">
                Some symbols were skipped:{" "}
                {Object.entries(result.errors)
                  .map(([k, v]) => `${k}: ${v}`)
                  .join("; ")}
              </Notice>
            )}
            {result.notes && result.notes.length > 0 && (
              <details className="details" open>
                <summary>Method &amp; limitations</summary>
                <ul className="reason-list">
                  {result.notes.map((n, i) => (
                    <li key={i}>{n}</li>
                  ))}
                </ul>
              </details>
            )}
          </Card>

          {Object.values(symbolsRes).map((r) => {
            if (r.error || !r.summary) {
              return (
                <Card key={r.symbol} title={`${r.symbol} — skipped`}>
                  <Notice tone="warn">{r.error || "No result for this symbol."}</Notice>
                </Card>
              );
            }
            const s = r.summary;
            const curve: { x: number; y: number }[] = (s.equity_curve || []).map((p: any) => ({ x: p.t, y: p.equity }));
            return (
              <Card
                key={r.symbol}
                title={`${r.symbol} · ${r.strategy} · ${r.timeframe}`}
                subtitle={`${r.bars} bars · ${fmtIso(r.data_start)} → ${fmtIso(r.data_end)} · source: ${sourceLabel(r.data_source)}`}
              >
                <div className="stats-grid compact">
                  <Stat label="Net P&L" value={fmtUsd(s.net_pnl)} tone={toneForPnl(s.net_pnl)} />
                  <Stat label="Return" value={fmtPct(s.return_pct)} tone={toneForPnl(s.return_pct)} />
                  <Stat label="Trades" value={s.trades} hint={`${s.wins}W / ${s.losses}L`} />
                  <Stat label="Win rate" value={s.win_rate !== null && s.win_rate !== undefined ? fmtFrac(s.win_rate) : "—"} />
                  <Stat label="Max drawdown" value={`${fmtNum(s.max_drawdown_pct, 2)}%`} />
                  <Stat label="Profit factor" value={s.profit_factor !== null && s.profit_factor !== undefined ? fmtNum(s.profit_factor, 2) : "—"} />
                  <Stat label="Expectancy / trade" value={s.expectancy !== null && s.expectancy !== undefined ? fmtUsd(s.expectancy) : "—"} tone={toneForPnl(s.expectancy)} />
                  <Stat label="Total costs" value={fmtNum(s.total_costs, 2)} hint={r.cost_model} />
                  <Stat label="Sharpe (per trade)" value={s.sharpe_per_trade !== null && s.sharpe_per_trade !== undefined ? fmtNum(s.sharpe_per_trade, 2) : "—"} />
                  <Stat label="Buy &amp; hold (same window)" value={r.benchmark?.buy_hold_return_pct !== null && r.benchmark?.buy_hold_return_pct !== undefined ? fmtPct(r.benchmark.buy_hold_return_pct) : "—"} tone={toneForPnl(r.benchmark?.buy_hold_return_pct)} hint={r.benchmark?.signals_generated !== undefined ? `${r.benchmark.signals_generated} signals generated` : undefined} />
                </div>
                <LineChart points={curve} baseline={r.initial_balance ?? result.initial_balance} color={(s.net_pnl ?? 0) >= 0 ? "#22c55e" : "#ef4444"} height={210} valueFormatter={(v) => fmtNum(v, 2)} xFormatter={(x) => fmtDate(x)} emptyText="No equity curve (no trades?)" />
                {s.trade_list && s.trade_list.length > 0 && (
                  <details className="details">
                    <summary>Trade list ({s.trade_list.length}{s.trades > s.trade_list.length ? ` of ${s.trades}` : ""})</summary>
                    <TableWrap>
                      <table className="tbl">
                        <thead>
                          <tr>
                            <th>Side</th>
                            <th>Lots</th>
                            <th>Entry time</th>
                            <th>Entry</th>
                            <th>Exit time</th>
                            <th>Exit</th>
                            <th>P&amp;L</th>
                            <th>Costs</th>
                            <th>Reason</th>
                            <th>SL</th>
                            <th>TP</th>
                            <th>Conf.</th>
                            <th>Bars</th>
                            <th>Equity after</th>
                          </tr>
                        </thead>
                        <tbody>
                          {s.trade_list.map((t: any, i: number) => (
                            <tr key={i}>
                              <td className={t.side === "buy" ? "tone-good" : "tone-bad"}>{String(t.side).toUpperCase()}</td>
                              <td>{fmtNum(t.lots, 2)}</td>
                              <td>{fmtIso(t.entry_time)}</td>
                              <td>{fmtPrice(t.entry_price, 5)}</td>
                              <td>{fmtIso(t.exit_time)}</td>
                              <td>{fmtPrice(t.exit_price, 5)}</td>
                              <td className={`tone-${toneForPnl(t.pnl)}`}>{fmtUsd(t.pnl)}</td>
                              <td>{fmtNum(t.costs, 2)}</td>
                              <td>{t.exit_reason}</td>
                              <td>{t.stop_loss !== null && t.stop_loss !== undefined ? fmtPrice(t.stop_loss, 5) : "—"}</td>
                              <td>{t.take_profit !== null && t.take_profit !== undefined ? fmtPrice(t.take_profit, 5) : "—"}</td>
                              <td>{t.confidence !== null && t.confidence !== undefined ? fmtFrac(t.confidence, 1) : "—"}</td>
                              <td>{t.bars_held ?? "—"}</td>
                              <td>{fmtNum(t.equity_after, 2)}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </TableWrap>
                  </details>
                )}
              </Card>
            );
          })}
        </>
      )}

      <Card title="Backtest history" subtitle="Your stored runs (newest first)" actions={<Button tone="ghost" onClick={() => history.reload()} busy={history.loading}>Refresh</Button>}>
        {history.error && <ErrorLine error={history.error} />}
        <TableWrap>
          <table className="tbl">
            <thead>
              <tr>
                <th>When</th>
                <th>Strategy</th>
                <th>TF</th>
                <th>Symbols</th>
                <th>Trades</th>
                <th>Win rate</th>
                <th>Net P&amp;L</th>
                <th>Return</th>
                <th>Data</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {(history.data?.runs || []).map((h: any) => (
                <tr key={h.id}>
                  <td>{fmtIso(h.created_at)}</td>
                  <td>{h.strategy}</td>
                  <td>{h.timeframe}</td>
                  <td>{(h.symbols || []).join(", ")}</td>
                  <td>{h.portfolio?.trades ?? "—"}</td>
                  <td>{h.portfolio?.win_rate !== null && h.portfolio?.win_rate !== undefined ? fmtFrac(h.portfolio.win_rate) : "—"}</td>
                  <td className={`tone-${toneForPnl(h.portfolio?.net_pnl)}`}>{h.portfolio?.net_pnl !== undefined ? fmtUsd(h.portfolio.net_pnl) : "—"}</td>
                  <td className={`tone-${toneForPnl(h.portfolio?.return_pct)}`}>{h.portfolio?.return_pct !== undefined ? fmtPct(h.portfolio.return_pct) : "—"}</td>
                  <td>{sourceLabel(h.data_source)}</td>
                  <td className="cell-actions">
                    <Button tone="ghost" onClick={() => openHistory(h.id)} busy={loadingRun === h.id}>
                      Open
                    </Button>
                  </td>
                </tr>
              ))}
              {(history.data?.runs || []).length === 0 && (
                <tr>
                  <td colSpan={10}>
                    <Empty>{history.loading ? "Loading history…" : "No backtests stored yet."}</Empty>
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </TableWrap>
      </Card>
    </div>
  );
}
