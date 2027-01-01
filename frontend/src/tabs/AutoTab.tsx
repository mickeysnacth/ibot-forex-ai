import { useEffect, useState } from "react";
import { api, errText } from "../api";
import { useApp } from "../ctx";
import { useApi } from "../hooks";
import { fmtAgo, fmtFrac, fmtIso, fmtNum, fmtPrice } from "../format";
import { Button, Card, Empty, ErrorLine, Notice, Pill, Spinner, Stat, StatusPill, TableWrap } from "../ui";

const GATEWAY_LABEL: Record<string, string> = {
  simulated: "Simulated demo account",
  metaapi: "MT4/MT5 via MetaApi.cloud",
  mt5_native: "MT5 desktop terminal (native)",
};

export default function AutoTab(props: { goTo: (tab: string) => void }) {
  const { settings, toast, reloadAccount, reloadSettings } = useApp();
  const status = useApi<any>("/api/trading/status", [], ["trade_open", "trade_close", "auto_status", "risk_halt", "account", "signal"]);
  const signals = useApi<any>("/api/trading/signals?limit=60", [], ["signal"]);
  const [busy, setBusy] = useState<string | null>(null);

  useEffect(() => {
    const t = window.setInterval(() => {
      status.reload();
      signals.reload();
    }, 10000);
    return () => window.clearInterval(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const data = status.data;
  const policy = data?.policy;
  const autoStatus: string = data?.auto_status || settings.auto_status || "stopped";
  const halt = data?.halt || data?.account?.halt || null;
  const liveArmed: boolean = Boolean(data?.account?.live_armed ?? settings.live_armed);

  const act = async (label: string, path: string, body?: any, confirmText?: string) => {
    if (confirmText && !window.confirm(confirmText)) return;
    setBusy(label);
    try {
      const res = await api<any>(path, { method: "POST", body: body ?? {} });
      toast(`${label} done${res?.auto_status ? ` (${res.auto_status})` : ""}`, "good");
      status.reload();
      await reloadAccount();
      await reloadSettings();
    } catch (e) {
      toast(`${label} failed: ${errText(e)}`, "bad");
    } finally {
      setBusy(null);
    }
  };

  const risk = policy?.risk || settings.risk;
  const sigRows: any[] = signals.data?.signals || [];

  return (
    <div className="stack">
      <Card
        title="Auto trading control"
        subtitle="The engine evaluates each configured pair once per new closed bar (and monitors open positions each tick)."
        actions={
          <div className="row wrap gap-sm">
            <StatusPill status={autoStatus} />
            <Pill tone={data?.server?.allow_live_trading ? "warn" : "neutral"}>Live orders {data?.server?.allow_live_trading ? "allowed by server" : "disabled by server"}</Pill>
            <Button tone="ghost" onClick={() => status.reload()} busy={status.loading}>
              Refresh
            </Button>
          </div>
        }
      >
        {status.error && <ErrorLine error={status.error} />}
        {data?.account?.error && <Notice tone="bad">Broker/account error: {data.account.error}</Notice>}
        {data?.engine?.last_error && <Notice tone="warn">Engine last error: {data.engine.last_error}</Notice>}
        {halt ? (
          <Notice tone={halt.type === "manual_pause" ? "warn" : "bad"}>
            <b>Halt: {halt.type}</b> — {halt.reason}
            {halt.until ? ` (until ${fmtIso(halt.until)})` : ""}
          </Notice>
        ) : (
          <Notice tone={autoStatus === "running" ? "good" : "info"}>
            {autoStatus === "running"
              ? "Auto trading is RUNNING. Signals are generated when a new bar closes, checked against the AI strategy, risk limits, spread cap and live-trading gates, then executed."
              : autoStatus === "paused"
                ? "Auto trading is PAUSED. Open positions are still managed (SL/TP checks and broker sync continue), but no new entries are opened until you resume."
                : "Auto trading is STOPPED. Start it to let the engine look for entries. Positions opened manually are still monitored for SL/TP while the engine loop runs."}
          </Notice>
        )}
        <div className="btn-row">
          <Button tone="good" onClick={() => act("Start auto trading", "/api/trading/auto/start")} busy={busy === "Start auto trading"}>
            {halt ? "Start / Acknowledge halt" : "Start auto trading"}
          </Button>
          <Button tone="warn" onClick={() => act("Pause auto trading", "/api/trading/auto/pause")} busy={busy === "Pause auto trading"} disabled={autoStatus !== "running"}>
            Pause
          </Button>
          <Button onClick={() => act("Stop auto trading", "/api/trading/auto/stop")} busy={busy === "Stop auto trading"} disabled={autoStatus === "stopped"}>
            Stop
          </Button>
          <Button
            tone="danger"
            onClick={() => act("Emergency stop", "/api/trading/auto/emergency-stop", undefined, "EMERGENCY STOP: pause auto trading and close ALL open positions now?")}
            busy={busy === "Emergency stop"}
          >
            Emergency stop (close all)
          </Button>
          {settings.gateway !== "simulated" && liveArmed && (
            <Button tone="danger" onClick={() => act("Disarm live trading", "/api/trading/disarm-live", undefined, "Disarm live trading? Auto trading will be paused and no live orders will be sent until you arm again.")} busy={busy === "Disarm live trading"}>
              Disarm live
            </Button>
          )}
        </div>
        <div className="pill-row">
          <Pill tone={settings.gateway === "simulated" ? "info" : data?.account?.account?.is_demo === true ? "info" : "bad"}>
            Gateway: {GATEWAY_LABEL[data?.policy?.gateway || settings.gateway] || settings.gateway}
          </Pill>
          {settings.gateway !== "simulated" && (
            <Pill tone={liveArmed ? "bad" : "neutral"}>{liveArmed ? "LIVE ARMED" : data?.account?.account?.is_demo === true ? "broker demo account" : "live arming not set"}</Pill>
          )}
          <Pill tone="neutral">Strategy: {policy?.strategy || settings.strategy}</Pill>
          <Pill tone="neutral">Timeframe: {policy?.timeframe || settings.timeframe}</Pill>
          <Pill tone="neutral">Pairs: {(policy?.pairs || settings.pairs || []).join(", ") || "none"}</Pill>
        </div>
        <div className="btn-row">
          <Button tone="ghost" onClick={() => props.goTo("risk")}>
            Change pairs / strategy / risk limits
          </Button>
          <Button tone="ghost" onClick={() => props.goTo("broker")}>
            Broker &amp; live trading
          </Button>
          <Button tone="ghost" onClick={() => props.goTo("ai")}>
            AI models
          </Button>
        </div>
      </Card>

      <Card title="Active risk configuration" subtitle="Applied to every automatic and manual order through this account">
        {!risk ? (
          <Spinner label="Loading policy…" />
        ) : (
          <div className="stats-grid compact">
            <Stat label="Risk per trade" value={`${fmtNum(risk.risk_per_trade_pct, 2)}%`} hint="of equity at stop distance" />
            <Stat label="Max daily loss" value={`${fmtNum(risk.max_daily_loss_pct, 2)}%`} hint="halts new trades until next UTC day" />
            <Stat label="Max drawdown" value={`${fmtNum(risk.max_drawdown_pct, 2)}%`} hint="halts until acknowledged" />
            <Stat label="Max open positions" value={fmtNum(risk.max_open_positions, 0)} />
            <Stat label="Max lots per trade" value={fmtNum(risk.max_lots_per_trade, 2)} />
            <Stat label="Exposure per currency" value={`${fmtNum(risk.max_exposure_lots_per_currency, 2)} lots`} />
            <Stat label="Stop loss" value={`${fmtNum(risk.stop_loss_atr_mult, 2)} × ATR`} />
            <Stat label="Take profit" value={`${fmtNum(risk.take_profit_atr_mult, 2)} × ATR`} />
            <Stat label="Max spread" value={`${fmtNum(risk.max_spread_pips, 2)} pips`} />
            <Stat label="Min AI confidence" value={fmtFrac(risk.min_confidence, 0)} />
            <Stat label="Consecutive losses cooldown" value={`${risk.max_consecutive_losses} losses → ${risk.cooldown_minutes} min`} />
            <Stat label="Adaptive retrain" value={`${risk.retrain_every_trades} trades / ${fmtNum(risk.retrain_after_hours, 1)}h`} hint={`min ${risk.retrain_cooldown_minutes} min between attempts`} />
          </div>
        )}
      </Card>

      <Card
        title="Signal log"
        subtitle="Every evaluated signal is recorded, including skipped ones and the reason. Newest first."
        actions={<Button tone="ghost" onClick={() => signals.reload()} busy={signals.loading}>Refresh</Button>}
      >
        {signals.error && <ErrorLine error={signals.error} />}
        <TableWrap>
          <table className="tbl">
            <thead>
              <tr>
                <th>Time</th>
                <th>Symbol</th>
                <th>TF</th>
                <th>Dir</th>
                <th>Conf.</th>
                <th>Status</th>
                <th>Entry</th>
                <th>SL</th>
                <th>TP</th>
                <th>Lots</th>
                <th>Strategy</th>
                <th>Reason</th>
              </tr>
            </thead>
            <tbody>
              {sigRows.map((s: any) => (
                <tr key={s.id}>
                  <td>{fmtAgo(s.created_at)}</td>
                  <td>{s.symbol}</td>
                  <td>{s.timeframe}</td>
                  <td className={s.direction === "buy" ? "tone-good" : s.direction === "sell" ? "tone-bad" : "muted"}>{s.direction}</td>
                  <td>{s.confidence ? fmtFrac(s.confidence, 1) : "—"}</td>
                  <td>
                    <Pill tone={s.status === "executed" ? "good" : s.status === "rejected" ? "bad" : "neutral"}>{s.status}</Pill>
                  </td>
                  <td>{s.entry !== null && s.entry !== undefined ? fmtNum(s.entry, 5) : "—"}</td>
                  <td>{s.stop_loss !== null && s.stop_loss !== undefined ? fmtNum(s.stop_loss, 5) : "—"}</td>
                  <td>{s.take_profit !== null && s.take_profit !== undefined ? fmtNum(s.take_profit, 5) : "—"}</td>
                  <td>{s.lots !== null && s.lots !== undefined ? fmtNum(s.lots, 2) : "—"}</td>
                  <td>{s.strategy}</td>
                  <td className="cell-wrap">{s.reason || "—"}</td>
                </tr>
              ))}
              {sigRows.length === 0 && (
                <tr>
                  <td colSpan={12}>
                    <Empty>
                      {signals.loading ? "Loading signals…" : "No signals yet. Signals are recorded when auto trading is running, or once you start it after training models for your pairs."}
                    </Empty>
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </TableWrap>
        <p className="fine-print">
          "skipped" means the signal was filtered out (no active model, confidence below threshold, spread cap, position already open, risk limit, stale quote…). "rejected" means the broker refused the order or live trading was blocked by a gate. "executed" means a trade was opened (see Trades). Price fields use app-level precision; server rounding follows each instrument's digits.
        </p>
      </Card>
    </div>
  );
}
