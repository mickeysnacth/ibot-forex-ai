import { useEffect, useMemo, useState } from "react";
import { api, errText } from "../api";
import { useApp } from "../ctx";
import { useApi } from "../hooks";
import { fmtAgo, fmtDuration, fmtIso, fmtNum, fmtPct, fmtUsd, sourceLabel, toneForPnl } from "../format";
import { Button, Card, ErrorLine, Notice, Pill, Spinner, Stat, StatusPill } from "../ui";

const GATEWAY_LABEL: Record<string, string> = {
  simulated: "Simulated demo account",
  metaapi: "MT4/MT5 via MetaApi.cloud",
  mt5_native: "MT5 desktop terminal (native)",
};

export default function Overview() {
  const { account, settings, system, toast, reloadAccount, reloadSystem, reloadSettings } = useApp();
  const status = useApi<any>("/api/trading/status", [], ["trade_open", "trade_close", "auto_status", "risk_halt", "account", "model", "training"]);
  const [busy, setBusy] = useState<string | null>(null);

  useEffect(() => {
    const t = window.setInterval(() => {
      status.reload();
      reloadSystem();
    }, 15000);
    return () => window.clearInterval(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const snap = account || status.data?.account || null;
  const acct = snap?.account || null;
  const halt = snap?.halt || status.data?.halt || null;
  const autoStatus: string = snap?.auto_status || settings.auto_status || "stopped";
  const gateway: string = settings.gateway;
  const openCount = status.data?.open_trades?.length ?? null;

  const disclosures: string[] = useMemo(() => system?.disclosures || [], [system]);

  const act = async (label: string, path: string, confirmText?: string) => {
    if (confirmText && !window.confirm(confirmText)) return;
    setBusy(label);
    try {
      const res = await api<any>(path, { method: "POST", body: {} });
      const extra = res && res.auto_status ? ` (${res.auto_status})` : res && res.closed_positions !== undefined ? ` (closed ${res.closed_positions} positions)` : "";
      toast(`${label} done${extra}`, "good");
      status.reload();
      await reloadAccount();
      await reloadSettings();
    } catch (e) {
      toast(`${label} failed: ${errText(e)}`, "bad");
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="stack">
      <Card
        title="Trading status"
        subtitle={`Gateway: ${GATEWAY_LABEL[gateway] || gateway}`}
        actions={
          <div className="row wrap gap-sm">
            <StatusPill status={autoStatus} />
            {gateway !== "simulated" && acct && (
              <Pill tone={acct.is_demo === true ? "info" : acct.is_demo === false ? "bad" : "warn"}>
                {acct.is_demo === true ? "BROKER DEMO ACCOUNT" : acct.is_demo === false ? "LIVE ACCOUNT" : "ACCOUNT TYPE UNKNOWN (TREATED AS LIVE)"}
              </Pill>
            )}
            {snap?.live_armed && <Pill tone="bad">LIVE ARMED</Pill>}
            <Button tone="ghost" onClick={() => { status.reload(); reloadAccount(); reloadSystem(); reloadSettings(); }} busy={status.loading}>
              Refresh
            </Button>
          </div>
        }
      >
        {status.error && <ErrorLine error={status.error} />}
        {snap?.error && <Notice tone="bad">Broker connection error: {snap.error}</Notice>}
        {halt && (
          <Notice tone={halt.type === "manual_pause" ? "warn" : "bad"}>
            <b>Halt: {halt.type}</b> — {halt.reason}
            {halt.until ? ` (until ${fmtIso(halt.until)})` : ""}
            {halt.since ? ` · since ${fmtIso(halt.since)}` : ""}
          </Notice>
        )}
        <div className="stats-grid">
          <Stat label="Balance" value={snap?.balance !== null && snap?.balance !== undefined ? `${fmtNum(snap.balance, 2)} ${acct?.currency || "USD"}` : "—"} hint={acct?.account_type ? `Account type: ${acct.account_type}` : undefined} />
          <Stat label="Equity" value={snap?.equity !== null && snap?.equity !== undefined ? `${fmtNum(snap.equity, 2)} ${acct?.currency || "USD"}` : "—"} hint={snap?.floating_pnl !== null && snap?.floating_pnl !== undefined ? `Floating P&L ${fmtUsd(snap.floating_pnl)}` : undefined} tone={toneForPnl(snap?.floating_pnl)} />
          <Stat
            label="Daily P&L"
            value={snap?.daily_pnl !== null && snap?.daily_pnl !== undefined ? fmtUsd(snap.daily_pnl) : "—"}
            hint={snap?.daily_pnl_pct !== null && snap?.daily_pnl_pct !== undefined ? `${fmtPct(snap.daily_pnl_pct)} today (limit ${fmtPct(-(settings.risk?.max_daily_loss_pct ?? 0), 1, false)})` : undefined}
            tone={toneForPnl(snap?.daily_pnl)}
          />
          <Stat
            label="Drawdown"
            value={snap?.drawdown_pct !== null && snap?.drawdown_pct !== undefined ? `${fmtNum(snap.drawdown_pct, 2)}%` : "—"}
            hint={`Limit ${fmtNum(settings.risk?.max_drawdown_pct ?? 0, 1)}% from peak equity`}
            tone={snap?.drawdown_pct !== null && snap?.drawdown_pct !== undefined && snap.drawdown_pct >= (settings.risk?.max_drawdown_pct ?? 100) * 0.7 ? "warn" : "neutral"}
          />
          <Stat label="Open positions" value={openCount === null ? "—" : fmtNum(openCount, 0)} hint={`Max ${settings.risk?.max_open_positions ?? "—"}`} />
          <Stat label="Engine" value={status.data?.engine?.running ? "RUNNING" : "STOPPED"} hint={status.data?.engine?.last_tick_at ? `Last tick ${fmtAgo(status.data.engine.last_tick_at)}` : "No tick yet"} tone={status.data?.engine?.running ? "good" : "warn"} />
        </div>
        {status.data?.engine?.last_error && <Notice tone="warn">Engine last error: {status.data.engine.last_error}</Notice>}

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
            onClick={() => act("Emergency stop", "/api/trading/auto/emergency-stop", "EMERGENCY STOP: pause auto trading and close ALL open positions now?")}
            busy={busy === "Emergency stop"}
          >
            Emergency stop (close all)
          </Button>
          {gateway === "simulated" && (
            <Button
              tone="ghost"
              onClick={() => act("Reset simulated account", "/api/account/reset-demo", "Reset the simulated account to its starting balance? All simulated open positions will be closed and simulated trade history will be kept.")}
              busy={busy === "Reset simulated account"}
            >
              Reset simulated account
            </Button>
          )}
        </div>
        {halt?.type === "drawdown_limit" && (
          <Notice tone="info">
            A drawdown halt persists until you acknowledge it by pressing <b>Start / Acknowledge halt</b>. That resets the high-water mark to your current equity.
          </Notice>
        )}
        {halt?.type === "manual_pause" && <Notice tone="info">Auto trading is paused by you. Press "Start / Acknowledge halt" to resume, or Stop to clear the pause.</Notice>}
      </Card>

      <div className="two-col">
        <Card title="Account details" subtitle={acct ? `${acct.broker || ""}` : undefined}>
          {!acct ? (
            <Notice tone="warn">{snap?.error ? `Account unavailable: ${snap.error}` : "Account information is not available yet."}</Notice>
          ) : (
            <dl className="kv">
              <dt>Platform</dt>
              <dd>{acct.platform}</dd>
              <dt>Login</dt>
              <dd>{String(acct.login ?? "—")}</dd>
              <dt>Server</dt>
              <dd>{acct.server || "—"}</dd>
              <dt>Broker</dt>
              <dd>{acct.broker || "—"}</dd>
              <dt>Type</dt>
              <dd>{acct.account_type || (acct.is_demo === true ? "demo" : acct.is_demo === false ? "live" : "unknown")}</dd>
              <dt>Leverage</dt>
              <dd>{acct.leverage ? `1:${acct.leverage}` : "—"}</dd>
              <dt>Free margin</dt>
              <dd>{acct.free_margin !== null && acct.free_margin !== undefined ? fmtNum(acct.free_margin, 2) : "—"}</dd>
              <dt>Currency</dt>
              <dd>{acct.currency || "USD"}</dd>
              <dt>Peak equity</dt>
              <dd>{snap?.peak_equity !== null && snap?.peak_equity !== undefined ? fmtNum(snap.peak_equity, 2) : "—"}</dd>
              <dt>Day start equity</dt>
              <dd>{snap?.day_start_equity !== null && snap?.day_start_equity !== undefined ? fmtNum(snap.day_start_equity, 2) : "—"}</dd>
              {acct.initial_balance !== null && acct.initial_balance !== undefined && (
                <>
                  <dt>Starting balance</dt>
                  <dd>{fmtNum(acct.initial_balance, 2)}</dd>
                </>
              )}
              {acct.last_reset_at && (
                <>
                  <dt>Last reset</dt>
                  <dd>{fmtIso(acct.last_reset_at)}</dd>
                </>
              )}
            </dl>
          )}
        </Card>

        <Card title="System" subtitle={system ? `Version ${system.version}` : undefined}>
          {!system ? (
            <Spinner label="Loading system status…" />
          ) : (
            <dl className="kv">
              <dt>Uptime</dt>
              <dd>{fmtDuration(system.uptime_seconds)}</dd>
              <dt>Server started</dt>
              <dd>{fmtIso(system.started_at)}</dd>
              <dt>Engine loop</dt>
              <dd>{system.engine.running ? "running" : "not running"}</dd>
              <dt>Last engine tick</dt>
              <dd>{system.engine.last_tick_at ? `${fmtIso(system.engine.last_tick_at)} (${fmtAgo(system.engine.last_tick_at)})` : "—"}</dd>
              <dt>Adaptive learning</dt>
              <dd>{system.engine.adaptive_enabled ? "enabled" : "disabled"}</dd>
              <dt>Market data chain</dt>
              <dd>{Array.isArray(system.market?.chain) ? system.market.chain.join(" → ") : String(system.market?.provider_mode || "—")}</dd>
              <dt>WebSocket clients</dt>
              <dd>{system.hub.clients}</dd>
              <dt>Users / trades / models</dt>
              <dd>
                {system.counts.users} / {system.counts.trades} / {system.counts.models}
              </dd>
              <dt>Live trading (server)</dt>
              <dd>
                <Pill tone={system.config.allow_live_trading ? "warn" : "neutral"}>{system.config.allow_live_trading ? "ALLOWED by server" : "disabled by server"}</Pill>
              </dd>
              <dt>Broker demo (server)</dt>
              <dd>
                <Pill tone={system.config.allow_broker_demo_trading ? "good" : "warn"}>{system.config.allow_broker_demo_trading ? "allowed" : "disabled"}</Pill>
              </dd>
            </dl>
          )}
        </Card>
      </div>

      <Card title="Data & disclosures" subtitle="Read this before relying on any number in this app">
        {disclosures.length === 0 ? (
          <Spinner label="Loading disclosures…" />
        ) : (
          <ul className="disclosure-list">
            {disclosures.map((d, i) => (
              <li key={i}>{d}</li>
            ))}
          </ul>
        )}
        {system?.market?.sources && Object.keys(system.market.sources).length > 0 && (
          <details className="details">
            <summary>Current data sources per instrument ({Object.keys(system.market.sources).length})</summary>
            <ul className="disclosure-list small">
              {Object.entries(system.market.sources).map(([k, v]) => (
                <li key={k}>
                  <b>{k}</b>: {sourceLabel(String(v))}
                </li>
              ))}
            </ul>
          </details>
        )}
      </Card>
    </div>
  );
}
