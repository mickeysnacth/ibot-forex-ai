import { useEffect, useState } from "react";
import { api, errText } from "../api";
import { useApp } from "../ctx";
import { useApi } from "../hooks";
import { fmtAgo, fmtIso, fmtNum, fmtUsd, toneForPnl } from "../format";
import { Button, Card, Empty, ErrorLine, Field, Notice, Pill, Spinner, TableWrap } from "../ui";

export default function Broker() {
  const { settings, toast, reloadAccount, reloadSettings, reloadSystem } = useApp();
  const status = useApi<any>("/api/broker/status", [], ["auto_status", "risk_halt", "account", "trade_open", "trade_close"]);
  const audit = useApi<any>("/api/account/audit?limit=60", [], ["auto_status", "risk_halt", "trade_open", "trade_close"]);
  const [busy, setBusy] = useState<string | null>(null);
  const [confirmText, setConfirmText] = useState("");
  const [lastTest, setLastTest] = useState<any | null>(null);
  const [eaInfo, setEaInfo] = useState<any | null>(null);
  const [eaError, setEaError] = useState<string | null>(null);
  const [eaLoading, setEaLoading] = useState(false);

  const loadEa = async () => {
    setEaLoading(true);
    try {
      const res = await api<any>("/api/ea/info");
      setEaInfo(res);
      setEaError(null);
    } catch (e) {
      setEaError(errText(e));
    } finally {
      setEaLoading(false);
    }
  };

  useEffect(() => {
    loadEa();
    const t = window.setInterval(() => {
      status.reload();
      audit.reload();
      loadEa();
    }, 15000);
    return () => window.clearInterval(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const data = status.data;
  const active = data?.active_gateway || settings.gateway;
  const conn = data?.connection;
  const eaConn = data?.ea;
  const acct = conn?.account;
  const isDemo = acct?.is_demo === true;
  const isLive = acct && acct.is_demo !== true;

  const test = async (kind: string) => {
    setBusy(`test:${kind}`);
    setLastTest(null);
    try {
      const res = await api<any>("/api/broker/test", { method: "POST", body: { gateway: kind } });
      setLastTest(res);
      if (res.ok) toast(`Connection test OK (${kind}) in ${res.elapsed_ms} ms${res.account ? `: ${res.account.platform} ${res.account.login ?? ""}@${res.account.server ?? ""}` : ""}`, "good");
      else toast(`Connection test failed (${kind}): ${res.error}`, "bad");
      status.reload();
    } catch (e) {
      toast(`Connection test failed: ${errText(e)}`, "bad");
    } finally {
      setBusy(null);
    }
  };

  const disconnect = async () => {
    if (!window.confirm("Clear the cached broker session and pause auto trading? Open positions at the broker are NOT closed.")) return;
    setBusy("disconnect");
    try {
      await api("/api/broker/disconnect", { method: "POST", body: {} });
      toast("Broker session cache cleared; auto trading paused if it was running.", "good");
      status.reload();
      await reloadSettings();
      await reloadAccount();
    } catch (e) {
      toast(`Disconnect failed: ${errText(e)}`, "bad");
    } finally {
      setBusy(null);
    }
  };

  const arm = async () => {
    if (confirmText !== "LIVE") {
      toast("Type LIVE exactly into the confirmation field.", "warn");
      return;
    }
    if (!window.confirm("Arm LIVE trading? While armed, automatic signals WILL place real orders on this live account.")) return;
    setBusy("arm");
    try {
      await api("/api/trading/arm-live", { method: "POST", body: { confirm: confirmText } });
      toast("LIVE trading armed for this live account.", "warn");
      setConfirmText("");
      status.reload();
      await reloadSettings();
      await reloadAccount();
      await reloadSystem();
    } catch (e) {
      toast(`Arming failed: ${errText(e)}`, "bad");
    } finally {
      setBusy(null);
    }
  };

  const disarm = async () => {
    setBusy("disarm");
    try {
      await api("/api/trading/disarm-live", { method: "POST", body: {} });
      toast("Live trading disarmed; auto trading paused if it was running.", "good");
      status.reload();
      await reloadSettings();
      await reloadAccount();
    } catch (e) {
      toast(`Disarm failed: ${errText(e)}`, "bad");
    } finally {
      setBusy(null);
    }
  };

  const createKey = async () => {
    if (eaInfo?.has_key && !window.confirm("Rotate the bridge key? The currently connected EA will be disconnected until you paste the new key into its inputs.")) return;
    setBusy("ea:key");
    try {
      await api("/api/ea/key", { method: "POST", body: {} });
      toast("Bridge key ready. Paste it into InpBridgeKey in the EA.", "good");
      await loadEa();
      status.reload();
    } catch (e) {
      toast(`Could not save the bridge key: ${errText(e)}`, "bad");
    } finally {
      setBusy(null);
    }
  };

  const revokeKey = async () => {
    if (!window.confirm("Revoke the bridge key? The EA will be rejected and disconnected until you create a new key.")) return;
    setBusy("ea:revoke");
    try {
      await api("/api/ea/key", { method: "DELETE" });
      toast("Bridge key revoked; EA disconnected.", "good");
      await loadEa();
      status.reload();
    } catch (e) {
      toast(`Could not revoke the bridge key: ${errText(e)}`, "bad");
    } finally {
      setBusy(null);
    }
  };

  const copyEaKey = async () => {
    const key = eaInfo?.key;
    if (!key) return;
    try {
      await navigator.clipboard.writeText(key);
      toast("Bridge key copied to the clipboard.", "good");
    } catch {
      toast("Clipboard unavailable — select the key text and copy it manually.", "warn");
    }
  };

  return (
    <div className="stack">
      <Card
        title="Broker gateways"
        subtitle="Connect your own MT4/MT5 terminal with the free iBOT bridge EA (pairing below), through MetaApi.cloud (paid cloud service, works from Android/Linux), or the native MetaTrader5 Python package (Windows only). The simulated account is always available."
        actions={<Button tone="ghost" onClick={() => { status.reload(); audit.reload(); }} busy={status.loading}>Refresh</Button>}
      >
        {status.error && <ErrorLine error={status.error} />}
        <div className="gw-grid">
          {(data?.gateways || []).map((g: any) => (
            <div key={g.code} className={`gw-card ${active === g.code ? "gw-active" : ""}`}>
              <div className="gw-head">
                <b>{g.label}</b>
                {active === g.code && <Pill tone="info">ACTIVE</Pill>}
                <Pill tone={g.configured ? "good" : "warn"}>{g.configured ? "configured" : "not configured"}</Pill>
              </div>
              <div className="gw-platforms">Platforms: {(g.platforms || []).join(", ")}</div>
              <div className="gw-reason">
                {g.configured
                  ? g.reason || (g.code === "ea_bridge" ? "Pair your MT4/MT5 terminal with the bridge EA below — free, uses your own MetaTrader terminal." : "")
                  : `Not ready: ${g.reason}`}
              </div>
              <div className="btn-row">
                <Button tone="ghost" onClick={() => test(g.code)} busy={busy === `test:${g.code}`}>
                  Test connection
                </Button>
                {active !== g.code && (
                  <span className="muted">
                    Switch to this gateway in <b>Risk &amp; Settings</b>
                  </span>
                )}
              </div>
            </div>
          ))}
        </div>
        {lastTest && (
          <Notice tone={lastTest.ok ? "good" : "bad"}>
            Last test — {lastTest.gateway}: {lastTest.ok ? `OK in ${lastTest.elapsed_ms} ms` : `FAILED in ${lastTest.elapsed_ms} ms: ${lastTest.error}`}
            {lastTest.account && (
              <div className="fine-print">
                {lastTest.account.platform} · login {lastTest.account.login} · server {lastTest.account.server} · type {lastTest.account.account_type} · balance {fmtNum(lastTest.account.balance, 2)} {lastTest.account.currency} · positions reported: {lastTest.positions ?? 0}
              </div>
            )}
          </Notice>
        )}
        <div className="btn-row">
          <Button tone="warn" onClick={disconnect} busy={busy === "disconnect"} disabled={active === "simulated"}>
            Disconnect / clear broker session
          </Button>
        </div>
        {data && (
          <p className="fine-print">
            Server policy: live trading {data.allow_live_trading ? "ENABLED" : "disabled"} (ALLOW_LIVE_TRADING) · broker demo trading {data.allow_broker_demo_trading ? "allowed" : "disabled"} (ALLOW_BROKER_DEMO_TRADING). MetaApi and native MT5 credentials are configured in the server's <code>.env</code> (METAAPI_TOKEN, METAAPI_ACCOUNT_ID, METAAPI_REGION; MT5_LOGIN, MT5_PASSWORD, MT5_SERVER, MT5_PATH). The EA bridge needs no server credentials: it uses the per-user key created above (stored in the iBOT database, only shown to your account).
          </p>
        )}
      </Card>

      <Card
        title="EA bridge — free MT4/MT5 pairing"
        subtitle="Connect your own MetaTrader 4 or 5 terminal with the free iBOT bridge Expert Advisor. No third-party service and no broker credentials on this server: the EA polls this server with your personal bridge key."
        actions={
          <Button tone="ghost" onClick={() => { loadEa(); status.reload(); }} busy={eaLoading}>
            Refresh
          </Button>
        }
      >
        {eaError && <ErrorLine error={eaError} />}
        {!eaInfo ? (
          eaError ? null : <Spinner label="Loading EA bridge status…" />
        ) : (
          <>
            <div className="pill-row">
              <Pill tone={eaInfo.has_key ? "good" : "warn"}>{eaInfo.has_key ? "Key created" : "No key yet"}</Pill>
              <Pill tone={eaConn?.connected ? "good" : "neutral"}>{eaConn?.connected ? `EA connected (${eaConn.platform || "MT4/MT5"})` : "EA not connected"}</Pill>
              {eaConn?.account && (
                <>
                  <Pill tone="info">
                    {eaConn.account.login}@{eaConn.account.server}
                  </Pill>
                  <Pill tone={eaConn.account.trade_mode === "real" ? "bad" : "good"}>
                    {eaConn.account.trade_mode === "real" ? "LIVE account" : `${String(eaConn.account.trade_mode || "demo")} account`}
                  </Pill>
                </>
              )}
            </div>
            {eaConn?.last_seen_at && (
              <p className="fine-print">
                Last poll from the EA: {fmtAgo(eaConn.last_seen_at)} ({eaConn.age_s ?? "?"}s ago, {eaConn.poll_count} polls, {eaConn.positions ?? 0} positions, {eaConn.quotes ?? 0} quotes cached)
              </p>
            )}
            {eaConn?.terminal_connected === false && (
              <Notice tone="warn">The bridge EA is reaching this server, but the MetaTrader terminal is not connected/logged in to a trade server (or AutoTrading is off). Log in to your broker account and enable AutoTrading.</Notice>
            )}
            {eaConn?.terminal_connected && !eaConn?.connected && (
              <Notice tone="warn">The bridge EA was polling but stopped {eaConn?.age_s ?? "?"}s ago. Check that MetaTrader is running with the EA attached.</Notice>
            )}
            {eaInfo.has_key ? (
              <>
                <dl className="kv">
                  <dt>Server URL (InpServerUrl)</dt>
                  <dd>
                    <code>{eaInfo.server_url}</code>
                  </dd>
                  <dt>Bridge key (InpBridgeKey)</dt>
                  <dd>
                    <input className="ea-key" type="text" readOnly value={eaInfo.key || ""} onFocus={(e) => e.currentTarget.select()} />{" "}
                    <Button tone="ghost" onClick={copyEaKey}>
                      Copy
                    </Button>
                  </dd>
                  <dt>Magic number (InpMagic)</dt>
                  <dd>
                    <code>{eaInfo.magic}</code>
                  </dd>
                </dl>
                <div className="btn-row">
                  <Button tone="ghost" onClick={createKey} busy={busy === "ea:key"}>
                    Rotate key
                  </Button>
                  <Button tone="warn" onClick={revokeKey} busy={busy === "ea:revoke"}>
                    Revoke key
                  </Button>
                </div>
              </>
            ) : (
              <>
                <Notice tone="info">Create a bridge key to get started. The key is stored in the iBOT database and can be rotated or revoked here at any time.</Notice>
                <div className="btn-row">
                  <Button onClick={createKey} busy={busy === "ea:key"}>
                    Create bridge key
                  </Button>
                </div>
              </>
            )}
            <p className="fine-print">
              Android app:{" "}
              <a href="/download/iBOT-FOREX-AI-1.0.0.apk" download>
                download the iBOT FOREX AI APK
              </a>{" "}
              (opens this web app full-screen; EA and APK downloads go to your phone's Downloads folder).
            </p>
            <h4 className="sub-head">Setup steps</h4>
            <ol className="gate-list">
              <li>
                Download the bridge EA for your platform:{" "}
                <a href={eaInfo.files.mt4} download>
                  IBotBridge.mq4 (MT4)
                </a>{" "}
                or{" "}
                <a href={eaInfo.files.mt5} download>
                  IBotBridge.mq5 (MT5)
                </a>
                .
              </li>
              <li>
                On the Windows PC/VPS that runs MetaTrader: in the terminal use <b>File → Open Data Folder</b>, copy the file into <code>MQL4\Experts\</code> (MT4) or <code>MQL5\Experts\</code> (MT5) and compile it in MetaEditor (F7).
              </li>
              <li>
                In MetaTrader open <b>Tools → Options → Expert Advisors</b>, tick <b>Allow WebRequest for listed URL</b> and add exactly <code>{eaInfo.server_url}</code>.
              </li>
              <li>
                Attach <b>IBotBridge</b> to any chart, enable <b>Allow Algo Trading</b> (MT4: also <b>Allow live trading</b>), set <code>InpServerUrl</code> to <code>{eaInfo.server_url}</code>, paste your <code>InpBridgeKey</code>
                {eaInfo.has_key ? "" : " (create a key first)"} and keep <code>InpMagic</code> = {eaInfo.magic}. Leave <code>InpEnableTrading</code> = true when you want iBOT to place orders.
              </li>
              <li>
                Turn <b>AutoTrading ON</b> in the terminal toolbar. Once the EA polls, this page shows “EA connected”; then switch the gateway to <b>iBOT bridge EA</b> in <b>Risk &amp; Settings</b> (or use the simulated account until then).
              </li>
            </ol>
            <p className="fine-print">
              The EA must run on a Windows machine (PC or VPS) with MetaTrader installed and network access to <code>{eaInfo.server_url}</code>; it polls about every {eaInfo.poll_hint_ms} ms. All trading decisions, risk limits, live-trading arming gates and audit entries stay on this server — the EA only reports account state and executes the commands it receives. The bridge key is only shown to your logged-in account; rotate or revoke it at any time. Demo accounts are recommended; live accounts additionally require <code>ALLOW_LIVE_TRADING=true</code> and live arming below.
            </p>
          </>
        )}
      </Card>

      <Card
        title={`Connection: ${active}`}
        subtitle={conn?.ok ? "Connected and authenticated through the active gateway" : "Not connected"}
      >
        {!conn ? (
          <Spinner label="Checking connection…" />
        ) : !conn.ok ? (
          <Notice tone="bad">Connection error: {conn.error || "unknown error"}</Notice>
        ) : acct ? (
          <>
            <div className="pill-row">
              <Pill tone={acct.kind === "simulated" ? "info" : isDemo ? "info" : "bad"}>{acct.platform}</Pill>
              <Pill tone={isDemo ? "good" : "bad"}>{isDemo ? "DEMO ACCOUNT — no real money" : "LIVE ACCOUNT — real money at risk"}</Pill>
              <Pill tone="neutral">Gateway: {acct.kind}</Pill>
            </div>
            <dl className="kv">
              <dt>Broker</dt>
              <dd>{acct.broker || "—"}</dd>
              <dt>Account name</dt>
              <dd>{acct.name || "—"}</dd>
              <dt>Login</dt>
              <dd>{String(acct.login ?? "—")}</dd>
              <dt>Server</dt>
              <dd>{acct.server || "—"}</dd>
              <dt>Account type</dt>
              <dd>{acct.account_type}</dd>
              <dt>Balance</dt>
              <dd>
                {fmtNum(acct.balance, 2)} {acct.currency || "USD"}
              </dd>
              <dt>Equity</dt>
              <dd>
                {fmtNum(acct.equity, 2)} {acct.currency || "USD"}
              </dd>
              <dt>Free margin</dt>
              <dd>{acct.free_margin !== null && acct.free_margin !== undefined ? `${fmtNum(acct.free_margin, 2)} ${acct.currency || "USD"}` : "—"}</dd>
              <dt>Leverage</dt>
              <dd>{acct.leverage ? `1:${acct.leverage}` : "—"}</dd>
              <dt>Margin level</dt>
              <dd>{acct.margin_level !== null && acct.margin_level !== undefined ? `${fmtNum(acct.margin_level, 2)}%` : "—"}</dd>
            </dl>
          </>
        ) : (
          <Empty>No account information.</Empty>
        )}
        {data?.positions && data.positions.length >= 0 && (
          <>
            <h4 className="sub-head">Positions reported by this gateway ({data.positions.length})</h4>
            <TableWrap>
              <table className="tbl">
                <thead>
                  <tr>
                    <th>Symbol</th>
                    {active !== "simulated" && <th>App symbol</th>}
                    <th>Side</th>
                    <th>Lots</th>
                    <th>{active === "simulated" ? "Entry" : "Open price"}</th>
                    <th>SL</th>
                    <th>TP</th>
                    <th>P&amp;L</th>
                    {active !== "simulated" && <th>Comment</th>}
                    <th>Bot-managed</th>
                  </tr>
                </thead>
                <tbody>
                  {(data.positions || []).map((p: any) => (
                    <tr key={String(p.id)}>
                      <td>{p.symbol}</td>
                      {active !== "simulated" && <td>{p.app_symbol || "—"}</td>}
                      <td className={p.side === "buy" ? "tone-good" : "tone-bad"}>{String(p.side).toUpperCase()}</td>
                      <td>{fmtNum(p.lots, 2)}</td>
                      <td>{fmtNum(p.open_price ?? p.entry_price, 5)}</td>
                      <td>{p.stop_loss !== null && p.stop_loss !== undefined ? fmtNum(p.stop_loss, 5) : "—"}</td>
                      <td>{p.take_profit !== null && p.take_profit !== undefined ? fmtNum(p.take_profit, 5) : "—"}</td>
                      <td className={`tone-${toneForPnl(p.pnl ?? p.unrealized_pnl)}`}>{fmtUsd(p.pnl ?? p.unrealized_pnl)}</td>
                      {active !== "simulated" && <td>{p.comment || "—"}</td>}
                      <td>{p.bot_managed ? <Pill tone="info">yes</Pill> : <Pill tone="neutral">no</Pill>}</td>
                    </tr>
                  ))}
                  {(data.positions || []).length === 0 && (
                    <tr>
                      <td colSpan={active === "simulated" ? 8 : 10}>
                        <Empty>No open positions at this gateway.</Empty>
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
        title="Live trading arming"
        subtitle="Real orders require every gate below. Demo broker accounts never need arming and never place live orders."
      >
        <ol className="gate-list">
          <li>
            Server setting <code>ALLOW_LIVE_TRADING=true</code> — currently <b>{data?.allow_live_trading ? "enabled" : "DISABLED"}</b>.
          </li>
          <li>
            Active gateway is a broker gateway (EA bridge, MetaApi or native MT5) and the connection check succeeds — currently <b>{active === "simulated" ? "simulated (no broker)" : conn?.ok ? "connected" : "not connected"}</b>.
          </li>
          <li>
            The broker account is a live account (not demo/contest) — currently <b>{active === "simulated" ? "n/a" : acct ? (isDemo ? "demo account" : acct.is_demo === false ? "live account" : "unknown (treated as live)") : "unknown"}</b>.
          </li>
          <li>
            Live trading is armed here by typing LIVE — currently <b>{data?.live_armed ? "ARMED" : "not armed"}</b>. Changing gateway or disarming clears this.
          </li>
        </ol>
        {data && active === "simulated" && <Notice tone="info">You are on the simulated account. Live arming is not applicable; switch the gateway to a broker account in Risk &amp; Settings.</Notice>}
        {data && active !== "simulated" && conn?.ok && isDemo && <Notice tone="good">This broker account is a DEMO account. Auto and manual trades are routed to the broker's demo server; no live arming is needed and live orders are not allowed on a demo account.</Notice>}
        {data && active !== "simulated" && conn?.ok && isLive && !data.allow_live_trading && (
          <Notice tone="warn">This is a LIVE account but the server has live trading disabled (ALLOW_LIVE_TRADING=false), so orders will be refused. Set ALLOW_LIVE_TRADING=true in the server's .env and restart the backend to enable live trading.</Notice>
        )}
        {data && active !== "simulated" && conn?.ok && isLive && (
          <>
            {data.live_armed ? (
              <Notice tone="bad">
                <b>LIVE TRADING IS ARMED.</b> Automatic signals can now open real-money orders on {acct?.platform} account {acct?.login} @ {acct?.server} while auto trading is running (or manual orders with the LIVE confirmation field).{" "}
                <div className="btn-row">
                  <Button tone="danger" onClick={disarm} busy={busy === "disarm"}>
                    Disarm live trading
                  </Button>
                </div>
              </Notice>
            ) : (
              <div className="arm-box">
                <Field label="Type LIVE to arm live trading" hint="Exact text required: LIVE. This is an additional confirmation on top of the server setting.">
                  <input type="text" value={confirmText} onChange={(e) => setConfirmText(e.target.value)} placeholder="LIVE" autoComplete="off" />
                </Field>
                <Button tone="danger" onClick={arm} busy={busy === "arm"} disabled={confirmText !== "LIVE" || !data.allow_live_trading}>
                  Arm live trading
                </Button>
              </div>
            )}
          </>
        )}
        {data && active !== "simulated" && !conn?.ok && <Notice tone="warn">Connect and test the broker gateway first (see above).</Notice>}
        <p className="fine-print">
          Manual orders on a live account additionally require typing LIVE into the order ticket's confirmation field. Every arming event and gateway change is written to the audit log below.
        </p>
      </Card>

      <Card title="Audit log" subtitle="Recent security- and trading-relevant events for your account" actions={<Button tone="ghost" onClick={() => audit.reload()} busy={audit.loading}>Refresh</Button>}>
        {audit.error && <ErrorLine error={audit.error} />}
        <TableWrap>
          <table className="tbl">
            <thead>
              <tr>
                <th>When</th>
                <th>Action</th>
                <th>Detail</th>
                <th>IP</th>
              </tr>
            </thead>
            <tbody>
              {(audit.data?.logs || []).map((l: any) => (
                <tr key={l.id}>
                  <td title={fmtIso(l.created_at)}>{fmtAgo(l.created_at)}</td>
                  <td>
                    <Pill
                      tone={
                        l.action === "live_armed" || l.action === "emergency_stop" || l.action === "order_rejected"
                          ? "bad"
                          : l.action.endsWith("_failed") || l.action === "broker_test_failed"
                            ? "warn"
                            : l.action === "trade_open"
                              ? "info"
                              : "neutral"
                      }
                    >
                      {l.action}
                    </Pill>
                  </td>
                  <td className="cell-wrap">{l.detail}</td>
                  <td>{l.ip || "—"}</td>
                </tr>
              ))}
              {(audit.data?.logs || []).length === 0 && (
                <tr>
                  <td colSpan={4}>
                    <Empty>{audit.loading ? "Loading audit log…" : "No audit events yet."}</Empty>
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
