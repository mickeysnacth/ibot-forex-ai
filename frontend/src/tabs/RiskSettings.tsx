import { useEffect, useMemo, useState } from "react";
import { api, errText } from "../api";
import { useApp } from "../ctx";
import { useApi } from "../hooks";
import { fmtNum } from "../format";
import { Button, Card, ErrorLine, Field, Notice, Pill, Spinner } from "../ui";

const RISK_FIELDS: { key: string; label: string; unit?: string; step: number }[] = [
  { key: "risk_per_trade_pct", label: "Risk per trade", unit: "% of equity", step: 0.05 },
  { key: "max_daily_loss_pct", label: "Max daily loss", unit: "% of day-start equity", step: 0.5 },
  { key: "max_drawdown_pct", label: "Max drawdown", unit: "% from peak equity", step: 0.5 },
  { key: "max_open_positions", label: "Max open positions", step: 1 },
  { key: "max_exposure_lots_per_currency", label: "Max exposure per currency", unit: "lots", step: 0.1 },
  { key: "max_consecutive_losses", label: "Max consecutive losses", unit: "before cooldown", step: 1 },
  { key: "cooldown_minutes", label: "Cooldown after losses", unit: "minutes", step: 1 },
  { key: "stop_loss_atr_mult", label: "Stop loss distance", unit: "× ATR(14)", step: 0.1 },
  { key: "take_profit_atr_mult", label: "Take profit distance", unit: "× ATR(14)", step: 0.1 },
  { key: "max_spread_pips", label: "Max spread to trade", unit: "pips", step: 0.1 },
  { key: "min_confidence", label: "Min AI confidence", unit: "0–1", step: 0.01 },
  { key: "max_lots_per_trade", label: "Max lots per trade", step: 0.01 },
  { key: "retrain_every_trades", label: "Adaptive retrain every", unit: "closed trades", step: 1 },
  { key: "retrain_cooldown_minutes", label: "Min minutes between retrains", step: 1 },
  { key: "retrain_after_hours", label: "Retrain at least every", unit: "hours", step: 1 },
];

interface FormState {
  pairs: string[];
  timeframe: string;
  strategy: string;
  model_algorithm: string;
  gateway: string;
  symbol_prefix: string;
  symbol_suffix: string;
  risk: Record<string, string>;
}

function formFromSettings(s: any): FormState {
  const risk: Record<string, string> = {};
  for (const f of RISK_FIELDS) risk[f.key] = String(s?.risk?.[f.key] ?? "");
  return {
    pairs: [...(s?.pairs || [])],
    timeframe: s?.timeframe || "H1",
    strategy: s?.strategy || "ai",
    model_algorithm: s?.model_algorithm || "hist_gradient_boosting",
    gateway: s?.gateway || "simulated",
    symbol_prefix: s?.symbol_prefix || "",
    symbol_suffix: s?.symbol_suffix || "",
    risk,
  };
}

export default function RiskSettings() {
  const { settings, toast, reloadSettings, reloadSystem, reloadAccount } = useApp();
  const res = useApi<any>("/api/settings");
  const [form, setForm] = useState<FormState | null>(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [warnings, setWarnings] = useState<string[]>([]);

  useEffect(() => {
    if (res.data?.settings) {
      setForm(formFromSettings(res.data.settings));
      setWarnings([]);
    }
  }, [res.data]);

  const symbols: any[] = res.data?.options?.symbols || [];
  const timeframes: any[] = res.data?.options?.timeframes || [];
  const strategies: { code: string; label: string }[] = res.data?.options?.strategies || [];
  const algorithms: { code: string; label: string }[] = res.data?.options?.algorithms || [];
  const gateways: { code: string; label: string }[] = res.data?.options?.gateways || [];
  const limits: Record<string, number[]> = res.data?.risk_limits || {};
  const defaults: Record<string, number> = res.data?.risk_defaults || {};
  const server = res.data?.server;

  const dirty = useMemo(() => {
    if (!form || !res.data?.settings) return false;
    return JSON.stringify(form) !== JSON.stringify(formFromSettings(res.data.settings));
  }, [form, res.data]);

  if (res.error) {
    return (
      <Card title="Risk & settings">
        <ErrorLine error={res.error} />
        <Button tone="ghost" onClick={() => res.reload()}>
          Retry
        </Button>
      </Card>
    );
  }
  if (!form || !res.data) {
    return (
      <Card title="Risk & settings">
        <Spinner label="Loading settings…" />
      </Card>
    );
  }

  const patch = (p: Partial<FormState>) => setForm((f) => (f ? { ...f, ...p } : f));
  const patchRisk = (key: string, value: string) => setForm((f) => (f ? { ...f, risk: { ...f.risk, [key]: value } } : f));
  const togglePair = (code: string) =>
    setForm((f) => {
      if (!f) return f;
      const pairs = f.pairs.includes(code) ? f.pairs.filter((c) => c !== code) : [...f.pairs, code];
      return { ...f, pairs };
    });

  const save = async () => {
    setError(null);
    setWarnings([]);
    if (form.pairs.length === 0) {
      setError("Select at least one instrument.");
      return;
    }
    const riskPatch: Record<string, number> = {};
    for (const f of RISK_FIELDS) {
      const raw = (form.risk[f.key] ?? "").trim();
      const val = Number(raw);
      if (raw === "" || !Number.isFinite(val)) {
        setError(`Enter a valid number for "${f.label}".`);
        return;
      }
      const lim = limits[f.key];
      if (lim && (val < lim[0] || val > lim[1])) {
        setError(`"${f.label}" must be between ${lim[0]} and ${lim[1]} (got ${val}).`);
        return;
      }
      riskPatch[f.key] = val;
    }
    if (form.gateway !== settings.gateway) {
      const ok = window.confirm(
        `Switch the broker gateway from "${settings.gateway}" to "${form.gateway}"?\n\nChanging the gateway pauses auto trading, clears live arming, and invalidates cached broker data.`,
      );
      if (!ok) return;
    }
    setSaving(true);
    try {
      const out = await api<any>("/api/settings", {
        method: "PUT",
        body: {
          pairs: form.pairs,
          timeframe: form.timeframe,
          strategy: form.strategy,
          model_algorithm: form.model_algorithm,
          gateway: form.gateway,
          symbol_prefix: form.symbol_prefix,
          symbol_suffix: form.symbol_suffix,
          risk: riskPatch,
        },
      });
      setWarnings(out.warnings || []);
      toast("Settings saved", "good");
      await reloadSettings();
      await reloadSystem();
      await reloadAccount();
      res.reload();
    } catch (e) {
      const msg = errText(e);
      setError(msg);
      toast(`Save failed: ${msg}`, "bad");
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="stack">
      <Card
        title="Strategy & broker gateway"
        subtitle="These settings control what the auto-trading engine evaluates and which account receives orders."
        actions={<Pill tone={dirty ? "warn" : "neutral"}>{dirty ? "Unsaved changes" : "Saved"}</Pill>}
      >
        <div className="form-grid cols-3">
          <Field label="Trading timeframe" hint="The engine evaluates each pair on closed bars of this timeframe.">
            <select value={form.timeframe} onChange={(e) => patch({ timeframe: e.target.value })}>
              {timeframes.map((t: any) => (
                <option key={t.code} value={t.code}>
                  {t.code} — {t.label}
                </option>
              ))}
            </select>
          </Field>
          <Field label="Strategy">
            <select value={form.strategy} onChange={(e) => patch({ strategy: e.target.value })}>
              {strategies.map((s) => (
                <option key={s.code} value={s.code}>
                  {s.code} — {s.label}
                </option>
              ))}
            </select>
          </Field>
          <Field label="Model algorithm for new training">
            <select value={form.model_algorithm} onChange={(e) => patch({ model_algorithm: e.target.value })}>
              {algorithms.map((a) => (
                <option key={a.code} value={a.code}>
                  {a.label}
                </option>
              ))}
            </select>
          </Field>
        </div>
        <Field label="Broker gateway" hint="Changing the gateway pauses auto trading and clears live arming. Simulated = internal demo account (no broker). MetaApi = MT4/MT5 via MetaApi.cloud (needs METAAPI_TOKEN and METAAPI_ACCOUNT_ID on the server). MT5 native = Windows only.">
          <select value={form.gateway} onChange={(e) => patch({ gateway: e.target.value })}>
            {gateways.map((g) => (
              <option key={g.code} value={g.code}>
                {g.label}
              </option>
            ))}
          </select>
        </Field>
        <div className="form-grid cols-2">
          <Field label="Broker symbol prefix (optional)" hint="Prepended to app symbols when talking to a broker, e.g. prefix 'FX_'.">
            <input type="text" value={form.symbol_prefix} onChange={(e) => patch({ symbol_prefix: e.target.value })} placeholder="none" maxLength={16} />
          </Field>
          <Field label="Broker symbol suffix (optional)" hint="Appended to app symbols for brokers with suffixed names, e.g. '.a' or 'pro'.">
            <input type="text" value={form.symbol_suffix} onChange={(e) => patch({ symbol_suffix: e.target.value })} placeholder="none" maxLength={16} />
          </Field>
        </div>
        {server && (
          <div className="pill-row">
            <Pill tone={server.allow_live_trading ? "warn" : "neutral"}>Server live trading: {server.allow_live_trading ? "ENABLED" : "disabled"}</Pill>
            <Pill tone={server.allow_broker_demo_trading ? "good" : "warn"}>Server broker-demo trading: {server.allow_broker_demo_trading ? "allowed" : "disabled"}</Pill>
            <Pill tone={server.allow_simulated_trading ? "good" : "warn"}>Server simulated trading: {server.allow_simulated_trading ? "allowed" : "disabled"}</Pill>
            <Pill tone="neutral">Market data mode: {server.market_data_provider}</Pill>
          </div>
        )}
      </Card>

      <Card title="Instrument selection" subtitle="Pairs the auto-trading engine evaluates. You can select any subset of the supported instruments.">
        <div className="pair-grid">
          {symbols.map((s) => {
            const on = form.pairs.includes(s.code);
            return (
              <label key={s.code} className={`pair-card ${on ? "pair-on" : ""}`}>
                <input type="checkbox" checked={on} onChange={() => togglePair(s.code)} />
                <div>
                  <div className="pair-name">
                    {s.display} <span className="muted">({s.code})</span>
                  </div>
                  <div className="pair-meta">
                    spread {fmtNum(s.spread_pips, 1)} pips · commission ${fmtNum(s.commission_per_lot, 2)}/lot · min {s.min_lots} lots · digits {s.digits} · data {s.data_ticker}
                  </div>
                  {s.note && <div className="pair-note">{s.note}</div>}
                </div>
              </label>
            );
          })}
        </div>
      </Card>

      <Card
        title="Risk & capital protection"
        subtitle="All limits are enforced server-side for automatic and manual orders."
        actions={
          <Button tone="ghost" onClick={() => setForm((f) => (f ? { ...f, risk: Object.fromEntries(RISK_FIELDS.map((rf) => [rf.key, String(defaults[rf.key] ?? "")])) } : f))}>
            Reset risk fields to defaults
          </Button>
        }
      >
        <div className="form-grid cols-3">
          {RISK_FIELDS.map((f) => {
            const lim = limits[f.key] || [];
            return (
              <Field
                key={f.key}
                label={
                  <>
                    {f.label} {f.unit ? <span className="muted">({f.unit})</span> : null}
                  </>
                }
                hint={`Range ${lim[0] ?? "?"} – ${lim[1] ?? "?"} · default ${defaults[f.key] ?? "—"}`}
              >
                <input
                  type="number"
                  inputMode="decimal"
                  step={f.step}
                  min={lim[0]}
                  max={lim[1]}
                  value={form.risk[f.key] ?? ""}
                  onChange={(e) => patchRisk(f.key, e.target.value)}
                />
              </Field>
            );
          })}
        </div>
        <p className="fine-print">
          Stop-loss and take-profit distances are multiples of ATR(14) at entry. Risk-based lot sizing divides the risk budget (equity × risk per trade %) by the stop distance and rounds down to the instrument's lot step. Daily loss and drawdown limits halt new entries; the drawdown halt must be acknowledged by resuming auto trading.
        </p>
      </Card>

      {error && <Notice tone="bad">{error}</Notice>}
      {warnings.length > 0 && (
        <Notice tone="warn">
          {warnings.map((w, i) => (
            <div key={i}>{w}</div>
          ))}
        </Notice>
      )}
      <div className="sticky-actions">
        <Button tone="primary" onClick={save} busy={saving} disabled={!dirty}>
          Save settings
        </Button>
        <Button tone="ghost" onClick={() => setForm(formFromSettings(res.data?.settings))} disabled={!dirty || saving}>
          Discard changes
        </Button>
        {dirty && <span className="muted">You have unsaved changes.</span>}
      </div>
    </div>
  );
}
