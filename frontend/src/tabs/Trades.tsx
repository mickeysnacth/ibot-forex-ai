import { useEffect, useMemo, useState } from "react";
import type { FormEvent } from "react";
import { api, errText } from "../api";
import { LineChart } from "../charts";
import { useApp } from "../ctx";
import { useApi } from "../hooks";
import { fmtAgo, fmtDate, fmtFrac, fmtIso, fmtNum, fmtPrice, fmtUsd, toneForPnl } from "../format";
import type { Trade } from "../types";
import { Button, Card, Empty, ErrorLine, Field, Notice, Pill, Spinner, Stat, TableWrap } from "../ui";

function SidePill({ side }: { side: string }) {
  return <Pill tone={side === "buy" ? "good" : "bad"}>{side.toUpperCase()}</Pill>;
}

export default function Trades(props: { prefillSymbol: string }) {
  const { settings, toast, system, reloadAccount, reloadSettings } = useApp();
  const status = useApi<any>("/api/trading/status", [], ["trade_open", "trade_close", "auto_status", "risk_halt", "account"]);
  const [filter, setFilter] = useState<"all" | "open" | "closed">("all");
  const tradesRes = useApi<any>(`/api/trading/trades?status=${filter}&limit=200`, [filter], ["trade_open", "trade_close"]);
  const perf = useApi<any>("/api/account/performance", [], ["trade_close"]);
  const [busy, setBusy] = useState<string | null>(null);
  const [closingId, setClosingId] = useState<string | null>(null);

  const symbols = useMemo(() => system?.options?.symbols || [], [system]);
  const pairCodes = settings.pairs?.length ? settings.pairs : ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "XAUUSD"];
  const [symbol, setSymbol] = useState<string>(props.prefillSymbol || pairCodes[0] || "EURUSD");
  const [side, setSide] = useState<"buy" | "sell">("buy");
  const [sizing, setSizing] = useState<"risk" | "lots">("risk");
  const [lots, setLots] = useState("0.10");
  const [sl, setSl] = useState("");
  const [tp, setTp] = useState("");
  const [liveConfirm, setLiveConfirm] = useState("");

  useEffect(() => {
    if (props.prefillSymbol) setSymbol(props.prefillSymbol);
  }, [props.prefillSymbol]);

  const quoteRes = useApi<any>(`/api/market/quote?symbol=${symbol}`, [symbol]);
  const spec = symbols.find((s) => s.code === symbol);
  const digits = spec?.digits ?? 5;
  const quote = quoteRes.data?.quote;

  const policy = status.data?.policy;
  const acct = status.data?.account?.account;
  const needsLiveConfirm = (policy?.gateway || settings.gateway) !== "simulated" && acct?.is_demo !== true;
  const openTrades: Trade[] = status.data?.open_trades || [];
  const brokerPositions: any[] = status.data?.broker_positions || [];

  const reloadAll = () => {
    status.reload();
    tradesRes.reload();
    perf.reload();
    quoteRes.reload();
  };

  useEffect(() => {
    const t = window.setInterval(() => {
      status.reload();
      if (filter === "all") tradesRes.reload();
    }, 12000);
    return () => window.clearInterval(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filter]);

  const openTrade = async (e: FormEvent) => {
    e.preventDefault();
    setBusy("open");
    try {
      const body: any = { symbol, side, use_risk_sizing: sizing === "risk" };
      if (sizing === "lots") body.lots = Number(lots);
      if (sl.trim() !== "") body.stop_loss = Number(sl);
      if (tp.trim() !== "") body.take_profit = Number(tp);
      if (needsLiveConfirm) body.live_confirm = liveConfirm;
      const res = await api<any>("/api/trading/trades", { method: "POST", body });
      const t = res.trade;
      toast(`Opened ${String(t.side).toUpperCase()} ${t.symbol} ${t.lots} lots @ ${t.entry_price}${t.stop_loss ? ` (SL ${t.stop_loss}, TP ${t.take_profit})` : ""}`, "good");
      setSl("");
      setTp("");
      setLiveConfirm("");
      reloadAll();
      await reloadAccount();
      await reloadSettings();
    } catch (err) {
      toast(`Order rejected: ${errText(err)}`, "bad");
    } finally {
      setBusy(null);
    }
  };

  const closeTrade = async (t: Trade) => {
    setClosingId(t.id);
    try {
      const res = await api<any>(`/api/trading/trades/${encodeURIComponent(t.id)}/close`, { method: "POST", body: {} });
      const tr = res.trade || {};
      const pnl = Number(tr.pnl ?? 0);
      toast(`Closed ${t.symbol} ${t.side}: ${pnl >= 0 ? "+" : ""}${pnl.toFixed(2)} USD (${tr.exit_reason || "manual"})`, pnl >= 0 ? "good" : "bad");
      reloadAll();
      await reloadAccount();
    } catch (err) {
      toast(`Close failed: ${errText(err)}`, "bad");
    } finally {
      setClosingId(null);
    }
  };

  const closeAll = async () => {
    if (!window.confirm("Close ALL open positions for this account now? (Broker positions not managed by the bot are not touched.)")) return;
    setBusy("close-all");
    try {
      const res = await api<any>("/api/trading/close-all", { method: "POST", body: {} });
      toast(`Closed ${res.closed?.length || 0} position(s)${res.errors?.length ? `, ${res.errors.length} error(s)` : ""}`, res.errors?.length ? "warn" : "good");
      if (res.errors?.length) res.errors.forEach((e: any) => toast(typeof e === "string" ? e : e.error || JSON.stringify(e), "warn"));
      reloadAll();
      await reloadAccount();
    } catch (err) {
      toast(`Close all failed: ${errText(err)}`, "bad");
    } finally {
      setBusy(null);
    }
  };

  const summary = tradesRes.data?.summary;
  const curve: { x: number; y: number }[] = (perf.data?.equity_curve || []).map((p: any) => ({ x: p.t, y: p.pnl }));

  return (
    <div className="stack">
      <Card title="Manual order ticket" subtitle="Orders go through the same risk checks (spread cap, exposure, lot step, max lots, stop distance, drawdown/daily-loss limits, live gates) as automatic trades.">
        {needsLiveConfirm && (
          <Notice tone="bad">
            This is a LIVE broker account. Place the order only if you intend to trade real money. Type <b>LIVE</b> below to confirm this individual order.
          </Notice>
        )}
        <form onSubmit={openTrade} className="order-form">
          <div className="form-grid cols-3">
            <Field label="Instrument">
              <select value={symbol} onChange={(e) => setSymbol(e.target.value)}>
                {(symbols.length ? symbols : pairCodes.map((c) => ({ code: c, display: c }))).map((s: any) => (
                  <option key={s.code} value={s.code}>
                    {s.display || s.code}
                  </option>
                ))}
              </select>
            </Field>
            <Field label="Direction">
              <div className="seg">
                <button type="button" className={`seg-btn ${side === "buy" ? "seg-buy" : ""}`} onClick={() => setSide("buy")}>
                  BUY
                </button>
                <button type="button" className={`seg-btn ${side === "sell" ? "seg-sell" : ""}`} onClick={() => setSide("sell")}>
                  SELL
                </button>
              </div>
            </Field>
            <Field label="Position size">
              <div className="seg">
                <button type="button" className={`seg-btn ${sizing === "risk" ? "seg-active" : ""}`} onClick={() => setSizing("risk")}>
                  Risk-based
                </button>
                <button type="button" className={`seg-btn ${sizing === "lots" ? "seg-active" : ""}`} onClick={() => setSizing("lots")}>
                  Fixed lots
                </button>
              </div>
            </Field>
          </div>
          <div className="quote-strip">
            {quote ? (
              <>
                <span>
                  <b>{symbol}</b> bid {fmtPrice(quote.bid, digits)} · ask {fmtPrice(quote.ask, digits)} · mid {fmtPrice(quote.mid, digits)} · spread {fmtNum(quote.spread_pips, 2)} pips
                </span>
                {quote.stale && <Pill tone="warn">STALE</Pill>}
                {quote.delayed && <Pill tone="info">DELAYED</Pill>}
                <Pill tone="neutral">{quote.source}</Pill>
              </>
            ) : quoteRes.error ? (
              <span className="tone-bad">Quote unavailable: {quoteRes.error}</span>
            ) : (
              <Spinner label="Loading quote…" />
            )}
          </div>
          <div className="form-grid cols-3">
            <Field
              label="Lots"
              hint={sizing === "risk" ? "Risk-based sizing computes lots from equity, risk % and the stop distance; this field is ignored." : `Min ${spec?.min_lots ?? 0.01}, step ${spec?.lot_step ?? 0.01}, max ${settings.risk?.max_lots_per_trade ?? "—"} per trade.`}
            >
              <input type="number" inputMode="decimal" step="0.01" min="0.01" value={lots} onChange={(e) => setLots(e.target.value)} disabled={sizing === "risk"} />
            </Field>
            <Field label="Stop loss (optional)" hint={`Leave empty to place the ATR-based stop (${fmtNum(settings.risk?.stop_loss_atr_mult ?? 0, 2)}×ATR). Price, e.g. ${fmtPrice(quote?.mid, digits)}`}>
              <input type="number" inputMode="decimal" step="any" value={sl} onChange={(e) => setSl(e.target.value)} placeholder="auto (ATR)" />
            </Field>
            <Field label="Take profit (optional)" hint={`Leave empty to place the ATR-based target (${fmtNum(settings.risk?.take_profit_atr_mult ?? 0, 2)}×ATR). Price.`}>
              <input type="number" inputMode="decimal" step="any" value={tp} onChange={(e) => setTp(e.target.value)} placeholder="auto (ATR)" />
            </Field>
          </div>
          {needsLiveConfirm && (
            <Field label="Live confirmation" hint="Type LIVE exactly to confirm this live order.">
              <input type="text" value={liveConfirm} onChange={(e) => setLiveConfirm(e.target.value)} placeholder="LIVE" autoComplete="off" />
            </Field>
          )}
          <div className="btn-row">
            <Button tone={side === "buy" ? "good" : "danger"} type="submit" busy={busy === "open"}>
              {side === "buy" ? "Buy" : "Sell"} {symbol} {sizing === "risk" ? "(risk-sized)" : `${lots} lots`}
            </Button>
            <Button tone="ghost" onClick={() => { setSl(""); setTp(""); }}>
              Clear SL/TP
            </Button>
          </div>
          {spec && (
            <p className="fine-print">
              Contract size {spec.contract_size}, pip {spec.pip}, modeled spread {spec.spread_pips} pips, commission ${spec.commission_per_lot}/lot round turn, digits {spec.digits}.
              {spec.note ? ` ${spec.note}` : ""}
            </p>
          )}
        </form>
      </Card>

      <Card
        title={`Open positions (${openTrades.length})`}
        subtitle={acct ? `${acct.broker || ""} ${acct.platform || ""} · ${String(acct.login ?? "")}` : undefined}
        actions={
          <div className="row wrap gap-sm">
            <Button tone="ghost" onClick={reloadAll} busy={status.loading}>
              Refresh
            </Button>
            <Button tone="danger" onClick={closeAll} busy={busy === "close-all"} disabled={openTrades.length === 0 && !brokerPositions.some((p) => p.bot_managed)}>
              Close all bot positions
            </Button>
          </div>
        }
      >
        {status.error && <ErrorLine error={status.error} />}
        {status.data?.account?.error && <Notice tone="bad">Account error: {status.data.account.error}</Notice>}
        <TableWrap>
          <table className="tbl">
            <thead>
              <tr>
                <th>Symbol</th>
                <th>Side</th>
                <th>Lots</th>
                <th>Entry</th>
                <th>SL</th>
                <th>TP</th>
                <th>Unrealized P&amp;L</th>
                <th>Opened</th>
                <th>Gateway</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {openTrades.map((t) => (
                <tr key={t.id}>
                  <td>{t.symbol}</td>
                  <td>
                    <SidePill side={t.side} />
                  </td>
                  <td>{fmtNum(t.lots, 2)}</td>
                  <td>{fmtPrice(t.entry_price, 5)}</td>
                  <td>{t.stop_loss !== null && t.stop_loss !== undefined ? fmtPrice(t.stop_loss, 5) : "—"}</td>
                  <td>{t.take_profit !== null && t.take_profit !== undefined ? fmtPrice(t.take_profit, 5) : "—"}</td>
                  <td className={`tone-${toneForPnl(t.unrealized_pnl)}`}>{t.unrealized_pnl !== null && t.unrealized_pnl !== undefined ? fmtUsd(t.unrealized_pnl) : "—"}</td>
                  <td>{fmtAgo(t.entry_time)}</td>
                  <td>{t.gateway}</td>
                  <td className="cell-actions">
                    <Button tone="warn" onClick={() => closeTrade(t)} busy={closingId === t.id}>
                      Close
                    </Button>
                  </td>
                </tr>
              ))}
              {openTrades.length === 0 && (
                <tr>
                  <td colSpan={10}>
                    <Empty>No open positions managed by the bot on the {settings.gateway} gateway.</Empty>
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </TableWrap>
        {settings.gateway !== "simulated" && (
          <>
            <h4 className="sub-head">Broker positions ({brokerPositions.length})</h4>
            <p className="fine-print">Every position currently reported by the broker, including ones opened outside this app. Positions not marked as bot-managed are left untouched by Close all / Emergency stop.</p>
            <TableWrap>
              <table className="tbl">
                <thead>
                  <tr>
                    <th>Broker symbol</th>
                    <th>App symbol</th>
                    <th>Side</th>
                    <th>Lots</th>
                    <th>Open price</th>
                    <th>SL</th>
                    <th>TP</th>
                    <th>P&amp;L</th>
                    <th>Comment</th>
                    <th>Managed by bot</th>
                  </tr>
                </thead>
                <tbody>
                  {brokerPositions.map((p) => (
                    <tr key={String(p.id)}>
                      <td>{p.symbol}</td>
                      <td>{p.app_symbol || "—"}</td>
                      <td>
                        <SidePill side={p.side} />
                      </td>
                      <td>{fmtNum(p.lots, 2)}</td>
                      <td>{p.open_price}</td>
                      <td>{p.stop_loss ?? "—"}</td>
                      <td>{p.take_profit ?? "—"}</td>
                      <td className={`tone-${toneForPnl(p.pnl)}`}>{fmtUsd(p.pnl)}</td>
                      <td>{p.comment || "—"}</td>
                      <td>{p.bot_managed ? <Pill tone="info">yes</Pill> : <Pill tone="neutral">no</Pill>}</td>
                    </tr>
                  ))}
                  {brokerPositions.length === 0 && (
                    <tr>
                      <td colSpan={10}>
                        <Empty>No positions reported by the broker.</Empty>
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </TableWrap>
          </>
        )}
      </Card>

      <Card
        title="Trade history"
        subtitle={summary ? `${summary.total_trades} trades · ${summary.closed_trades} closed · ${summary.open_trades} open` : undefined}
        actions={
          <div className="row wrap gap-sm">
            <select value={filter} onChange={(e) => setFilter(e.target.value as any)} aria-label="Filter trades">
              <option value="all">All</option>
              <option value="open">Open</option>
              <option value="closed">Closed</option>
            </select>
            <Button tone="ghost" onClick={() => tradesRes.reload()} busy={tradesRes.loading}>
              Refresh
            </Button>
          </div>
        }
      >
        {tradesRes.error && <ErrorLine error={tradesRes.error} />}
        {summary && (
          <div className="stats-grid compact">
            <Stat label="Net P&amp;L (closed)" value={fmtUsd(summary.net_pnl)} tone={toneForPnl(summary.net_pnl)} />
            <Stat label="Win rate" value={summary.win_rate !== null && summary.win_rate !== undefined ? fmtFrac(summary.win_rate) : "—"} hint={`${summary.wins}W / ${summary.losses}L`} />
            <Stat label="Profit factor" value={summary.profit_factor !== null && summary.profit_factor !== undefined ? fmtNum(summary.profit_factor, 2) : "—"} />
            <Stat label="Avg win / avg loss" value={summary.avg_win !== null && summary.avg_win !== undefined ? fmtNum(summary.avg_win, 2) : "—"} hint={summary.avg_loss !== null && summary.avg_loss !== undefined ? `avg loss ${fmtNum(summary.avg_loss, 2)}` : undefined} />
            <Stat label="AI prediction accuracy" value={summary.prediction_accuracy !== null && summary.prediction_accuracy !== undefined ? fmtFrac(summary.prediction_accuracy) : "—"} hint={summary.prediction_samples ? `${summary.prediction_samples} scored trades` : "no scored trades yet"} />
          </div>
        )}
        <TableWrap>
          <table className="tbl">
            <thead>
              <tr>
                <th>Status</th>
                <th>Symbol</th>
                <th>Side</th>
                <th>Lots</th>
                <th>Entry time</th>
                <th>Entry</th>
                <th>Exit time</th>
                <th>Exit</th>
                <th>P&amp;L</th>
                <th>Costs</th>
                <th>Exit reason</th>
                <th>Gateway</th>
              </tr>
            </thead>
            <tbody>
              {(tradesRes.data?.trades || []).map((t: Trade) => (
                <tr key={t.id}>
                  <td>
                    <Pill tone={t.status === "open" ? "info" : "neutral"}>{t.status}</Pill>
                  </td>
                  <td>{t.symbol}</td>
                  <td>
                    <SidePill side={t.side} />
                  </td>
                  <td>{fmtNum(t.lots, 2)}</td>
                  <td>{fmtIso(t.entry_time)}</td>
                  <td>{fmtPrice(t.entry_price, 5)}</td>
                  <td>{t.exit_time ? fmtIso(t.exit_time) : "—"}</td>
                  <td>{t.exit_price !== null && t.exit_price !== undefined ? fmtPrice(t.exit_price, 5) : "—"}</td>
                  <td className={`tone-${t.status === "open" ? toneForPnl(t.unrealized_pnl) : toneForPnl(t.pnl)}`}>
                    {t.status === "open"
                      ? t.unrealized_pnl !== null && t.unrealized_pnl !== undefined
                        ? `${fmtUsd(t.unrealized_pnl)} (unrealized)`
                        : "—"
                      : t.pnl !== null && t.pnl !== undefined
                        ? fmtUsd(t.pnl)
                        : "—"}
                  </td>
                  <td>{t.costs !== null && t.costs !== undefined ? fmtNum(t.costs, 2) : "—"}</td>
                  <td>{t.exit_reason || "—"}</td>
                  <td>{t.gateway}</td>
                </tr>
              ))}
              {(tradesRes.data?.trades || []).length === 0 && (
                <tr>
                  <td colSpan={12}>
                    <Empty>{tradesRes.loading ? "Loading trades…" : "No trades recorded for this filter yet."}</Empty>
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </TableWrap>
      </Card>

      <Card title="Realized performance" subtitle="Cumulative realized P&L of closed trades (all gateways, including simulated)">
        {perf.error && <ErrorLine error={perf.error} />}
        <LineChart points={curve} baseline={0} color="#22c55e" height={220} valueFormatter={(v) => fmtNum(v, 2)} xFormatter={(x) => fmtDate(x)} emptyText="No closed trades yet — the realized P&L curve appears after your first closed trade." />
        <h4 className="sub-head">By symbol (closed trades)</h4>
        <TableWrap>
          <table className="tbl">
            <thead>
              <tr>
                <th>Symbol</th>
                <th>Trades</th>
                <th>Wins</th>
                <th>Win rate</th>
                <th>Net P&amp;L</th>
              </tr>
            </thead>
            <tbody>
              {Object.entries(perf.data?.by_symbol || {}).map(([sym, b]: [string, any]) => (
                <tr key={sym}>
                  <td>{sym}</td>
                  <td>{b.trades}</td>
                  <td>{b.wins}</td>
                  <td>{b.trades ? fmtFrac(b.wins / b.trades) : "—"}</td>
                  <td className={`tone-${toneForPnl(b.net_pnl)}`}>{fmtUsd(b.net_pnl)}</td>
                </tr>
              ))}
              {Object.keys(perf.data?.by_symbol || {}).length === 0 && (
                <tr>
                  <td colSpan={5}>
                    <Empty>No closed trades yet.</Empty>
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </TableWrap>
        {perf.data?.summary && (
          <p className="fine-print">
            Realized across {perf.data.summary.closed_trades} closed trades: net {fmtUsd(perf.data.summary.net_pnl)}. Prediction accuracy is only computed on trades that had an AI direction attached when opened.
          </p>
        )}
      </Card>
    </div>
  );
}
