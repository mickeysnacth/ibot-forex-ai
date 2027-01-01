import { useEffect, useMemo, useState } from "react";
import { api, errText } from "../api";
import { useApp } from "../ctx";
import { useApi } from "../hooks";
import { fmtAgo, fmtFrac, fmtIso, fmtNum, fmtPct } from "../format";
import { Button, Card, Empty, ErrorLine, Notice, Pill, Spinner, TableWrap } from "../ui";

const ALGO_LABELS: Record<string, string> = {
  hist_gradient_boosting: "Gradient boosting (trees, recommended)",
  logistic: "Logistic regression (baseline)",
};

const TRIGGER_LABELS: Record<string, string> = {
  manual: "manual",
  adaptive: "adaptive",
  auto: "automatic",
};

export default function AITab() {
  const { settings, system, toast, reloadSystem } = useApp();
  const status = useApi<any>("/api/ai/status", [], ["model", "training"]);
  const learning = useApi<any>("/api/ai/learning", [], ["model", "training", "trade_close"]);
  const [models, setModels] = useState<any[]>([]);
  const [modelsErr, setModelsErr] = useState<string | null>(null);
  const [modelsLoading, setModelsLoading] = useState(false);
  const [preds, setPreds] = useState<any[]>([]);
  const [predsErr, setPredsErr] = useState<string | null>(null);
  const [predsLoading, setPredsLoading] = useState(false);
  const [runs, setRuns] = useState<any[]>([]);

  const symbols: any[] = system?.options?.symbols || [];
  const timeframes: any[] = system?.options?.timeframes || [];
  const pairCodes: string[] = settings.pairs?.length ? settings.pairs : symbols.map((s) => s.code);

  const [symbol, setSymbol] = useState<string>(pairCodes[0] || "EURUSD");
  const [timeframe, setTimeframe] = useState<string>(settings.timeframe || "H1");
  const [algorithm, setAlgorithm] = useState<string>(settings.model_algorithm || "hist_gradient_boosting");
  const [training, setTraining] = useState(false);
  const [trainResult, setTrainResult] = useState<any | null>(null);
  const [rolling, setRolling] = useState(false);
  const [detail, setDetail] = useState<any | null>(null);
  const [detailId, setDetailId] = useState<number | null>(null);

  useEffect(() => {
    if (!symbols.length) return;
    if (!symbols.some((s) => s.code === symbol) && pairCodes[0]) setSymbol(pairCodes[0]);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [symbols.length]);

  const loadModels = async () => {
    setModelsLoading(true);
    try {
      const d = await api<any>("/api/ai/models?limit=60");
      setModels(d.models || []);
      setModelsErr(null);
    } catch (e) {
      setModelsErr(errText(e));
    } finally {
      setModelsLoading(false);
    }
  };
  const loadPreds = async () => {
    setPredsLoading(true);
    try {
      const d = await api<any>("/api/ai/predictions?limit=40");
      setPreds(d.predictions || []);
      setPredsErr(null);
    } catch (e) {
      setPredsErr(errText(e));
    } finally {
      setPredsLoading(false);
    }
  };
  const loadRuns = async () => {
    try {
      const d = await api<any>("/api/ai/training-runs?limit=20");
      setRuns(d.runs || []);
    } catch {
      /* handled by status endpoint */
    }
  };
  const reloadAll = () => {
    status.reload();
    learning.reload();
    loadModels();
    loadPreds();
    loadRuns();
  };

  useEffect(() => {
    reloadAll();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const train = async () => {
    setTraining(true);
    setTrainResult(null);
    setTrainResult({ pending: true, message: `Training ${symbol} ${timeframe} with ${ALGO_LABELS[algorithm] || algorithm}. Walk-forward validation may take a while on a phone — please keep this screen open.` });
    try {
      const res = await api<any>("/api/ai/train", { method: "POST", body: { symbol, timeframe, algorithm } });
      setTrainResult(res);
      toast(res.promoted ? `Model v${res.model?.version} promoted to active for ${symbol} ${timeframe}` : `Candidate model v${res.model?.version} was not promoted (it did not pass the out-of-sample gate)`, res.promoted ? "good" : "warn");
      reloadAll();
    } catch (e) {
      const msg = errText(e);
      setTrainResult({ error: msg });
      toast(`Training failed: ${msg}`, "bad");
    } finally {
      setTraining(false);
    }
  };

  const rollback = async (m: any) => {
    if (!window.confirm(`Roll back the active model for ${m.symbol} ${m.timeframe} to the previous archived model?`)) return;
    setRolling(true);
    try {
      const res = await api<any>("/api/ai/rollback", { method: "POST", body: { symbol: m.symbol, timeframe: m.timeframe } });
      toast(`Rolled back ${m.symbol} ${m.timeframe}: v${res.previous_active?.version} → v${res.active?.version}`, "good");
      reloadAll();
    } catch (e) {
      toast(`Rollback failed: ${errText(e)}`, "bad");
    } finally {
      setRolling(false);
    }
  };

  const openDetail = async (id: number) => {
    if (detailId === id) {
      setDetailId(null);
      setDetail(null);
      return;
    }
    setDetailId(id);
    setDetail(null);
    try {
      const d = await api<any>(`/api/ai/models/${id}`);
      setDetail(d.model);
    } catch (e) {
      toast(`Could not load model: ${errText(e)}`, "bad");
      setDetailId(null);
    }
  };

  const activeByKey = useMemo(() => {
    const map: Record<string, any> = {};
    for (const m of status.data?.models || []) {
      if (m.active) map[`${m.symbol}:${m.timeframe}`] = m;
    }
    return map;
  }, [status.data]);

  const canRollback = (m: any) => {
    if (!models.some((x) => x.id === m.id)) return false;
    return models.some((x) => x.symbol === m.symbol && x.timeframe === m.timeframe && x.status === "archived");
  };

  const learningSummary = learning.data?.summary;

  return (
    <div className="stack">
      <Card
        title="AI models & training"
        subtitle={`Active strategy: ${status.data?.strategy || settings.strategy} · timeframe: ${status.data?.timeframe || settings.timeframe} · preferred algorithm: ${ALGO_LABELS[status.data?.algorithm || settings.model_algorithm] || status.data?.algorithm || settings.model_algorithm}`}
        actions={<Button tone="ghost" onClick={reloadAll} busy={status.loading || modelsLoading}>Refresh</Button>}
      >
        <p className="fine-print">
          Models are trained on historical closed bars using an expanding walk-forward split; probabilities are temperature-calibrated. A newly trained candidate is promoted to "active" only if it passes out-of-sample checks (accuracy above the majority-class baseline,
          calibrated probabilities, and positive cost-aware historical return). Out-of-sample numbers are estimates on past data, not guarantees.
        </p>
        <div className="form-grid cols-3">
          <label className="field">
            <span className="field-label">Instrument</span>
            <select value={symbol} onChange={(e) => setSymbol(e.target.value)}>
              {(symbols.length ? symbols : pairCodes.map((c) => ({ code: c, display: c }))).map((s: any) => (
                <option key={s.code} value={s.code}>
                  {s.display || s.code}
                </option>
              ))}
            </select>
          </label>
          <label className="field">
            <span className="field-label">Timeframe</span>
            <select value={timeframe} onChange={(e) => setTimeframe(e.target.value)}>
              {(timeframes.length ? timeframes : ["M5", "M15", "H1", "H4", "D1"].map((c) => ({ code: c, label: c }))).map((t: any) => (
                <option key={t.code} value={t.code}>
                  {t.code} — {t.label}
                </option>
              ))}
            </select>
          </label>
          <label className="field">
            <span className="field-label">Algorithm</span>
            <select value={algorithm} onChange={(e) => setAlgorithm(e.target.value)}>
              {Object.entries(ALGO_LABELS).map(([code, label]) => (
                <option key={code} value={code}>
                  {label}
                </option>
              ))}
            </select>
          </label>
        </div>
        <div className="btn-row">
          <Button tone="primary" onClick={train} busy={training}>
            {training ? "Training…" : `Train model for ${symbol} ${timeframe}`}
          </Button>
        </div>
        {training && <Notice tone="info"><Spinner label={`Training ${symbol} ${timeframe}…`} /> This runs walk-forward folds in the backend; it can take from several seconds to a few minutes on a phone.</Notice>}
        {trainResult && !trainResult.pending && trainResult.error && <Notice tone="bad">Training error: {trainResult.error}</Notice>}
        {trainResult && !trainResult.pending && trainResult.ok && (
          <Notice tone={trainResult.promoted ? "good" : "warn"}>
            <b>{trainResult.promoted ? "Promoted to active" : "Candidate rejected (not promoted)"}</b> — {symbol} {timeframe} v{trainResult.model?.version} ({trainResult.model?.algorithm}).
            {trainResult.model?.accuracy !== null && trainResult.model?.accuracy !== undefined ? ` Out-of-sample accuracy ${fmtFrac(trainResult.model.accuracy)} vs baseline ${fmtFrac(trainResult.model.baseline_accuracy)}.` : ""}
            {trainResult.notes ? <div className="notes-text">{trainResult.notes}</div> : null}
          </Notice>
        )}
      </Card>

      <Card title="Active models for your selected pairs" subtitle={status.data ? `Timeframe ${status.data.timeframe}` : undefined}>
        {status.error && <ErrorLine error={status.error} />}
        {status.loading && !status.data ? (
          <Spinner label="Loading models…" />
        ) : (
          <TableWrap>
            <table className="tbl">
              <thead>
                <tr>
                  <th>Symbol</th>
                  <th>Model</th>
                  <th>OOS accuracy</th>
                  <th>Baseline</th>
                  <th>ECE</th>
                  <th>Cost-aware net return</th>
                  <th>Horizon</th>
                  <th>Trained</th>
                </tr>
              </thead>
              <tbody>
                {(status.data?.models || []).map((m: any) => (
                  <tr key={m.symbol}>
                    <td>{m.symbol}</td>
                    {m.active ? (
                      <>
                        <td>
                          v{m.version} · {ALGO_LABELS[m.algorithm] || m.algorithm}
                        </td>
                        <td>{fmtFrac(m.oos_accuracy)}</td>
                        <td>{fmtFrac(m.baseline_accuracy)}</td>
                        <td>{m.ece !== null && m.ece !== undefined ? fmtNum(m.ece, 3) : "—"}</td>
                        <td className={(m.net_return_pct || 0) >= 0 ? "tone-good" : "tone-bad"}>{m.net_return_pct !== null && m.net_return_pct !== undefined ? fmtPct(m.net_return_pct) : "—"}</td>
                        <td>{m.horizon_bars} bars</td>
                        <td>{fmtAgo(m.trained_at)}</td>
                      </>
                    ) : (
                      <td colSpan={7}>
                        <span className="muted">No active model — train one above or from the Backtest findings.</span>
                      </td>
                    )}
                  </tr>
                ))}
                {(!status.data?.models || status.data.models.length === 0) && (
                  <tr>
                    <td colSpan={8}>
                      <Empty>No pairs configured. Select pairs in Risk &amp; Settings.</Empty>
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </TableWrap>
        )}
      </Card>

      <Card title="Model version history" subtitle="Every trained candidate is stored as a versioned artifact. Only one version per symbol/timeframe is active.">
        {modelsErr && <ErrorLine error={modelsErr} />}
        <TableWrap>
          <table className="tbl">
            <thead>
              <tr>
                <th>ID</th>
                <th>Symbol</th>
                <th>TF</th>
                <th>Version</th>
                <th>Algorithm</th>
                <th>Status</th>
                <th>OOS acc.</th>
                <th>Eligibility</th>
                <th>Net ret.</th>
                <th>Artifact</th>
                <th>Created</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {models.map((m: any) => {
                const isActive = m.status === "active";
                const rollbackable = !isActive && canRollback(m) && activeByKey[`${m.symbol}:${m.timeframe}`];
                return (
                  <tr key={m.id} className={isActive ? "row-active" : ""}>
                    <td>{m.id}</td>
                    <td>{m.symbol}</td>
                    <td>{m.timeframe}</td>
                    <td>v{m.version}</td>
                    <td>{m.algorithm}</td>
                    <td>
                      <Pill tone={m.status === "active" ? "good" : m.status === "rejected" ? "warn" : "neutral"}>{m.status}</Pill>
                    </td>
                    <td>{fmtFrac(m.accuracy)}</td>
                    <td>
                      {m.signals !== null && m.signals !== undefined ? `${m.signals} signals` : "—"}
                      {m.accuracy_gap !== null && m.accuracy_gap !== undefined ? ` · gap ${fmtNum(m.accuracy_gap, 3)}` : ""}
                    </td>
                    <td>{m.net_return_pct !== null && m.net_return_pct !== undefined ? fmtPct(m.net_return_pct) : "—"}</td>
                    <td>{m.has_artifact ? "present" : "missing"}</td>
                    <td>{fmtAgo(m.trained_at)}</td>
                    <td className="cell-actions">
                      <Button tone="ghost" onClick={() => openDetail(m.id)}>
                        {detailId === m.id ? "Hide" : "Details"}
                      </Button>
                      {rollbackable && (
                        <Button tone="warn" onClick={() => rollback(m)} busy={rolling}>
                          Roll back to this
                        </Button>
                      )}
                    </td>
                  </tr>
                );
              })}
              {models.length === 0 && (
                <tr>
                  <td colSpan={12}>
                    <Empty>{modelsLoading ? "Loading model versions…" : "No model versions yet. Train your first model above."}</Empty>
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </TableWrap>
      </Card>

      {detailId !== null && (
        <Card
          title={`Model #${detailId} details`}
          actions={
            <Button tone="ghost" onClick={() => { setDetailId(null); setDetail(null); }}>
              Close
            </Button>
          }
        >
          {!detail ? (
            <Spinner label="Loading model details…" />
          ) : (
            <>
              <div className="pill-row">
                <Pill tone={detail.status === "active" ? "good" : "neutral"}>{detail.status}</Pill>
                <Pill tone="info">
                  {detail.symbol} {detail.timeframe} v{detail.version}
                </Pill>
                <Pill tone="neutral">{detail.algorithm}</Pill>
                <Pill tone="neutral">{detail.n_samples} samples</Pill>
                <Pill tone="neutral">{detail.n_features} features</Pill>
              </div>
              <dl className="kv">
                <dt>Trained</dt>
                <dd>{fmtIso(detail.trained_at)}</dd>
                <dt>Promoted</dt>
                <dd>{fmtIso(detail.promoted_at)}</dd>
                <dt>Data range</dt>
                <dd>
                  {fmtIso(detail.data_start)} → {fmtIso(detail.data_end)}
                </dd>
                <dt>Parent version ID</dt>
                <dd>{detail.parent_id ?? "—"}</dd>
                <dt>Notes</dt>
                <dd>{detail.notes || "—"}</dd>
              </dl>
              <h4 className="sub-head">Metrics (out-of-sample walk-forward)</h4>
              <pre className="code-block">{JSON.stringify(detail.metrics ?? {}, null, 2)}</pre>
              <details className="details">
                <summary>Training configuration</summary>
                <pre className="code-block">{JSON.stringify(detail.config ?? {}, null, 2)}</pre>
              </details>
            </>
          )}
        </Card>
      )}

      <Card title="Training runs" subtitle="Recent manual and adaptive training attempts">
        <TableWrap>
          <table className="tbl">
            <thead>
              <tr>
                <th>When</th>
                <th>Symbol</th>
                <th>TF</th>
                <th>Algorithm</th>
                <th>Trigger</th>
                <th>Status</th>
                <th>Message</th>
              </tr>
            </thead>
            <tbody>
              {(runs.length ? runs : status.data?.training_runs || []).map((r: any) => (
                <tr key={r.id}>
                  <td>{fmtAgo(r.created_at)}</td>
                  <td>{r.symbol}</td>
                  <td>{r.timeframe}</td>
                  <td>{r.algorithm}</td>
                  <td>{TRIGGER_LABELS[r.trigger] || r.trigger}</td>
                  <td>
                    <Pill tone={r.status === "completed" || r.status === "ok" ? "good" : r.status === "failed" || r.status === "error" ? "bad" : "info"}>{r.status}</Pill>
                  </td>
                  <td className="cell-wrap">{(r.message || "").slice(0, 220)}</td>
                </tr>
              ))}
              {!(runs.length || (status.data?.training_runs || []).length) && (
                <tr>
                  <td colSpan={7}>
                    <Empty>No training runs yet.</Empty>
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </TableWrap>
      </Card>

      <Card
        title="Learning & adaptive retraining"
        subtitle="Measured outcomes only — no simulated improvements are invented."
        actions={<Button tone="ghost" onClick={() => { learning.reload(); loadPreds(); }} busy={learning.loading || predsLoading}>Refresh</Button>}
      >
        {learning.error && <ErrorLine error={learning.error} />}
        {learningSummary ? (
          <>
            <div className="stats-grid compact">
              <div className="mini-stat">
                <span className="mini-label">Learning records</span>
                <span className="mini-value">{learningSummary.records}</span>
              </div>
              <div className="mini-stat">
                <span className="mini-label">Scored predictions</span>
                <span className="mini-value">{learningSummary.scored_predictions}</span>
              </div>
              <div className="mini-stat">
                <span className="mini-label">Direction accuracy</span>
                <span className="mini-value">{learningSummary.direction_accuracy !== null ? fmtFrac(learningSummary.direction_accuracy, 1) : "—"}</span>
              </div>
              <div className="mini-stat">
                <span className="mini-label">Closed trade outcomes</span>
                <span className="mini-value">
                  {learningSummary.wins}W / {learningSummary.losses}L
                </span>
              </div>
              <div className="mini-stat">
                <span className="mini-label">Win rate</span>
                <span className="mini-value">{learningSummary.win_rate !== null ? fmtFrac(learningSummary.win_rate, 1) : "—"}</span>
              </div>
            </div>
            <p className="fine-print">{learningSummary.note}</p>
          </>
        ) : (
          <Spinner label="Loading learning stats…" />
        )}

        <h4 className="sub-head">Adaptive retraining state</h4>
        <p className="fine-print">Models retrain automatically after enough closed trades, after a cooldown/time interval, and when new bars accumulate. Retrained candidates only replace the active model if they pass the out-of-sample promotion gate.</p>
        <TableWrap>
          <table className="tbl">
            <thead>
              <tr>
                <th>Symbol</th>
                <th>TF</th>
                <th>Closed trades counted</th>
                <th>Last train</th>
                <th>Last attempt</th>
                <th>Last promoted</th>
                <th>Last error</th>
              </tr>
            </thead>
            <tbody>
              {(learning.data?.adaptive_states || []).map((s: any) => (
                <tr key={`${s.symbol}:${s.timeframe}`}>
                  <td>{s.symbol}</td>
                  <td>{s.timeframe}</td>
                  <td>{s.completed_trades}</td>
                  <td>{s.last_train_at ? fmtAgo(s.last_train_at) : "—"}</td>
                  <td>{s.last_attempt_at ? fmtAgo(s.last_attempt_at) : "—"}</td>
                  <td>{s.last_promoted_at ? fmtAgo(s.last_promoted_at) : "—"}</td>
                  <td className="cell-wrap">{s.last_error || "—"}</td>
                </tr>
              ))}
              {(!learning.data?.adaptive_states || learning.data.adaptive_states.length === 0) && (
                <tr>
                  <td colSpan={7}>
                    <Empty>No adaptive retraining has run yet.</Empty>
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </TableWrap>

        <h4 className="sub-head">Direction accuracy by symbol</h4>
        <TableWrap>
          <table className="tbl">
            <thead>
              <tr>
                <th>Symbol</th>
                <th>Scored</th>
                <th>Correct</th>
                <th>Accuracy</th>
              </tr>
            </thead>
            <tbody>
              {(learning.data?.by_symbol || []).map((b: any) => (
                <tr key={b.symbol}>
                  <td>{b.symbol}</td>
                  <td>{b.scored}</td>
                  <td>{b.correct}</td>
                  <td>{b.accuracy !== null && b.accuracy !== undefined ? fmtFrac(b.accuracy, 1) : "—"}</td>
                </tr>
              ))}
              {(!learning.data?.by_symbol || learning.data.by_symbol.length === 0) && (
                <tr>
                  <td colSpan={4}>
                    <Empty>No scored predictions yet — accuracy appears once trades with an AI direction have closed.</Empty>
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </TableWrap>

        <h4 className="sub-head">Recent learning records</h4>
        <TableWrap>
          <table className="tbl">
            <thead>
              <tr>
                <th>When</th>
                <th>Symbol</th>
                <th>TF</th>
                <th>Predicted</th>
                <th>Confidence</th>
                <th>Actual</th>
                <th>Outcome</th>
                <th>Correct?</th>
                <th>Return</th>
              </tr>
            </thead>
            <tbody>
              {(learning.data?.recent || []).map((r: any) => (
                <tr key={r.id}>
                  <td>{fmtAgo(r.created_at)}</td>
                  <td>{r.symbol}</td>
                  <td>{r.timeframe}</td>
                  <td>{r.predicted_direction || "—"}</td>
                  <td>{r.confidence !== null && r.confidence !== undefined ? fmtFrac(r.confidence, 1) : "—"}</td>
                  <td>{r.actual_direction || "—"}</td>
                  <td>{r.outcome || "—"}</td>
                  <td>{r.prediction_correct === true ? "yes" : r.prediction_correct === false ? "no" : "—"}</td>
                  <td>{r.actual_return_pct !== null && r.actual_return_pct !== undefined ? fmtPct(r.actual_return_pct) : "—"}</td>
                </tr>
              ))}
              {(!learning.data?.recent || learning.data.recent.length === 0) && (
                <tr>
                  <td colSpan={9}>
                    <Empty>No learning records yet. They are created when trades close and predictions are scored.</Empty>
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </TableWrap>
      </Card>

      <Card title="Stored AI predictions" subtitle="Every evaluated bar with an active model is logged (newest first)">
        {predsErr && <ErrorLine error={predsErr} />}
        <TableWrap>
          <table className="tbl">
            <thead>
              <tr>
                <th>When</th>
                <th>Symbol</th>
                <th>TF</th>
                <th>Direction</th>
                <th>Confidence</th>
                <th>P sell / neutral / buy</th>
                <th>Strategy</th>
                <th>Model</th>
                <th>Condition</th>
              </tr>
            </thead>
            <tbody>
              {preds.map((p: any) => (
                <tr key={p.id}>
                  <td>{fmtIso(p.created_at)}</td>
                  <td>{p.symbol}</td>
                  <td>{p.timeframe}</td>
                  <td>{p.direction}</td>
                  <td>{fmtFrac(p.confidence, 1)}</td>
                  <td>
                    {p.probs ? `${fmtFrac(p.probs.sell)} / ${fmtFrac(p.probs.neutral)} / ${fmtFrac(p.probs.buy)}` : "—"}
                  </td>
                  <td>{p.strategy}</td>
                  <td>#{p.model_version_id}</td>
                  <td>{p.condition || "—"}</td>
                </tr>
              ))}
              {preds.length === 0 && (
                <tr>
                  <td colSpan={9}>
                    <Empty>{predsLoading ? "Loading predictions…" : "No predictions stored yet. Start auto trading with an active model, or use Market analysis."}</Empty>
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
