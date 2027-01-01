import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { FormEvent } from "react";
import { api, errText, getToken, setToken } from "./api";
import { AppContext } from "./ctx";
import type { AppContextValue, EventHandler } from "./ctx";
import type { AccountSnapshot, SystemStatus, Tone, User, UserSettings } from "./types";
import { Button, Spinner, StatusPill } from "./ui";
import Overview from "./tabs/Overview";
import Market from "./tabs/Market";
import AITab from "./tabs/AITab";
import AutoTab from "./tabs/AutoTab";
import Trades from "./tabs/Trades";
import Backtest from "./tabs/Backtest";
import RiskSettings from "./tabs/RiskSettings";
import Broker from "./tabs/Broker";

const TABS = [
  { id: "overview", label: "Overview" },
  { id: "market", label: "Market" },
  { id: "ai", label: "AI Models" },
  { id: "auto", label: "Auto Trading" },
  { id: "trades", label: "Trades" },
  { id: "backtest", label: "Backtest" },
  { id: "risk", label: "Risk & Settings" },
  { id: "broker", label: "Broker" },
] as const;
type TabId = (typeof TABS)[number]["id"];

interface AuthState {
  user: User;
  settings: UserSettings;
}

function Login(props: { onAuth: (a: AuthState) => void }) {
  const [mode, setMode] = useState<"login" | "register">("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setError(null);
    if (mode === "register") {
      if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email.trim())) {
        setError("Enter a valid email address.");
        return;
      }
      if (password.length < 8) {
        setError("Password must be at least 8 characters long.");
        return;
      }
    }
    setBusy(true);
    try {
      const d = await api<any>(`/api/auth/${mode}`, { method: "POST", body: { email: email.trim(), password } });
      setToken(d.access_token);
      props.onAuth({ user: d.user, settings: d.settings });
    } catch (err) {
      setError(errText(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="login-page">
      <div className="login-card">
        <div className="login-brand">
          <img src="/favicon.svg" alt="" width={40} height={40} />
          <div>
            <h1>iBOT FOREX AI</h1>
            <p>AI-assisted forex analysis, backtesting and demo/live trading via MT4/MT5 brokers.</p>
          </div>
        </div>
        <div className="seg login-seg">
          <button type="button" className={`seg-btn ${mode === "login" ? "seg-active" : ""}`} onClick={() => { setMode("login"); setError(null); }}>
            Sign in
          </button>
          <button type="button" className={`seg-btn ${mode === "register" ? "seg-active" : ""}`} onClick={() => { setMode("register"); setError(null); }}>
            Create account
          </button>
        </div>
        <form onSubmit={submit} className="login-form">
          <label className="field">
            <span className="field-label">Email</span>
            <input type="email" value={email} onChange={(e) => setEmail(e.target.value)} autoComplete="email" required placeholder="you@example.com" />
          </label>
          <label className="field">
            <span className="field-label">Password</span>
            <input type="password" value={password} onChange={(e) => setPassword(e.target.value)} autoComplete={mode === "login" ? "current-password" : "new-password"} required minLength={mode === "register" ? 8 : 1} placeholder={mode === "register" ? "At least 8 characters" : "Your password"} />
          </label>
          {error && <div className="error-line">{error}</div>}
          <Button tone="primary" type="submit" busy={busy} className="btn-block">
            {mode === "login" ? "Sign in" : "Create account"}
          </Button>
        </form>
        <p className="fine-print login-disclaimer">
          Trading leveraged FX/CFDs involves substantial risk of loss. AI outputs are probabilistic research estimates, not financial advice, and historical/backtest results do not guarantee future performance. You start with an internal simulated account; no broker
          credentials are needed to explore, and live trading is disabled on the server by default.
        </p>
        <p className="fine-print login-disclaimer">
          <a href="/download/iBOT-FOREX-AI-1.0.0.apk" download>
            Download the Android app (APK)
          </a>{" "}
          — installs manually, opens this web app full-screen, and can point to the on-phone server or any cloud/tunnel URL.
        </p>
      </div>
    </div>
  );
}

function Shell(props: { auth: AuthState; onSignedOut: () => void }) {
  const [user, setUser] = useState<User>(props.auth.user);
  const [settings, setSettings] = useState<UserSettings>(props.auth.settings);
  const [account, setAccount] = useState<AccountSnapshot | null>(null);
  const [system, setSystem] = useState<SystemStatus | null>(null);
  const [wsStatus, setWsStatus] = useState<"connecting" | "open" | "closed">("connecting");
  const [tab, setTab] = useState<TabId>("overview");
  const [prefillSymbol, setPrefillSymbol] = useState<string>("");
  const [toasts, setToasts] = useState<{ id: number; text: string; tone: Tone }[]>([]);
  const listeners = useRef<Set<EventHandler>>(new Set());
  const toastSeq = useRef(1);

  const toast = useCallback((text: string, tone: Tone = "info") => {
    const id = toastSeq.current++;
    setToasts((cur) => [...cur.slice(-3), { id, text, tone }]);
    window.setTimeout(() => setToasts((cur) => cur.filter((t) => t.id !== id)), 6500);
  }, []);

  const subscribe = useCallback((fn: EventHandler) => {
    listeners.current.add(fn);
    return () => {
      listeners.current.delete(fn);
    };
  }, []);

  const reloadAccount = useCallback(async () => {
    try {
      const d = await api<AccountSnapshot>("/api/account");
      setAccount(d);
    } catch {
      /* errors surface in the tabs that need the data */
    }
  }, []);

  const reloadSettings = useCallback(async () => {
    try {
      const d = await api<any>("/api/auth/me");
      setUser(d.user);
      setSettings(d.settings);
    } catch {
      /* ignore */
    }
  }, []);

  const reloadSystem = useCallback(async () => {
    try {
      const d = await api<SystemStatus>("/api/system/status");
      setSystem(d);
    } catch {
      /* ignore */
    }
  }, []);

  const logout = useCallback(async () => {
    try {
      await api("/api/auth/logout", { method: "POST" });
    } catch {
      /* ignore network errors on logout */
    }
    setToken(null);
    props.onSignedOut();
  }, [props]);

  const handleEvent = useCallback(
    (type: string, data: any) => {
      if (type === "pong") return;
      if (type === "hello") {
        if (data?.account) setAccount(data.account);
        if (data?.settings) setSettings(data.settings);
        return;
      }
      if (!data) return;
      const uid = data.user_id;
      if (uid !== undefined && uid !== null && uid !== user.id) return;
      if (["account", "auto_status", "risk_halt", "trade_open", "trade_close", "model", "training"].includes(type)) {
        window.setTimeout(() => {
          void reloadAccount();
        }, 200);
      }
      if (type === "trade_open" && data.trade) {
        const t = data.trade;
        toast(`Trade opened: ${String(t.side).toUpperCase()} ${t.symbol} ${t.lots} lots @ ${t.entry_price}`, "good");
      } else if (type === "trade_close" && data.trade) {
        const t = data.trade;
        const pnl = Number(t.pnl ?? 0);
        toast(`Trade closed: ${t.symbol} ${String(t.side).toUpperCase()} ${pnl >= 0 ? "+" : ""}${pnl.toFixed(2)} USD (${t.exit_reason || "closed"})`, pnl >= 0 ? "good" : "bad");
      } else if (type === "risk_halt") {
        toast(`Risk halt (${data.type}): ${data.reason}`, "warn");
      } else if (type === "signal" && data.signal && data.signal.status === "rejected") {
        toast(`Signal rejected: ${data.signal.symbol} ${data.signal.direction} — ${data.signal.reason}`, "warn");
      } else if (type === "training") {
        if (data.status === "started") toast(`Training started: ${data.symbol} ${data.timeframe} (${data.trigger})`, "info");
        else if (data.status === "finished") toast(`Training finished: ${data.symbol} ${data.timeframe}${data.result?.promoted === true ? " — promoted" : data.result?.promoted === false ? " — candidate rejected" : ""}`, data.result?.promoted === false ? "warn" : "info");
      } else if (type === "model" && data.model) {
        toast(`New model v${data.model.version} for ${data.symbol} ${data.timeframe} (${data.model.algorithm})`, "good");
      }
      listeners.current.forEach((fn) => {
        try {
          fn(type, data);
        } catch {
          /* listener errors must not break the socket */
        }
      });
    },
    [toast, reloadAccount, user.id],
  );

  useEffect(() => {
    void reloadAccount();
    void reloadSystem();
  }, [reloadAccount, reloadSystem]);

  useEffect(() => {
    const t = window.setInterval(() => {
      void reloadSystem();
    }, 30000);
    return () => window.clearInterval(t);
  }, [reloadSystem]);

  useEffect(() => {
    let closed = false;
    let ws: WebSocket | null = null;
    let retry = 0;
    let reconnectTimer: number | undefined;
    let pingTimer: number | undefined;
    const connect = () => {
      const tok = getToken();
      if (!tok || closed) return;
      setWsStatus("connecting");
      const proto = window.location.protocol === "https:" ? "wss" : "ws";
      try {
        ws = new WebSocket(`${proto}://${window.location.host}/ws?token=${encodeURIComponent(tok)}`);
      } catch {
        setWsStatus("closed");
        return;
      }
      ws.onopen = () => {
        if (closed) return;
        retry = 0;
        setWsStatus("open");
        pingTimer = window.setInterval(() => {
          if (ws && ws.readyState === WebSocket.OPEN) ws.send("ping");
        }, 25000);
      };
      ws.onmessage = (ev) => {
        let msg: any;
        try {
          msg = JSON.parse(ev.data);
        } catch {
          return;
        }
        handleEvent(msg.type, msg.data);
      };
      ws.onclose = () => {
        if (pingTimer) {
          window.clearInterval(pingTimer);
          pingTimer = undefined;
        }
        if (closed) return;
        setWsStatus("closed");
        retry = Math.min(retry + 1, 4);
        reconnectTimer = window.setTimeout(connect, Math.min(12000, 1200 * 2 ** retry));
      };
      ws.onerror = () => {
        try {
          ws?.close();
        } catch {
          /* ignore */
        }
      };
    };
    connect();
    return () => {
      closed = true;
      if (reconnectTimer) window.clearTimeout(reconnectTimer);
      if (pingTimer) window.clearInterval(pingTimer);
      try {
        ws?.close();
      } catch {
        /* ignore */
      }
    };
  }, [handleEvent]);

  const goToTab = useCallback((id: string) => {
    if (TABS.some((t) => t.id === id)) setTab(id as TabId);
  }, []);

  const openTradeTicket = useCallback((symbol: string) => {
    setPrefillSymbol(symbol);
    setTab("trades");
    window.scrollTo({ top: 0 });
  }, []);

  const value = useMemo<AppContextValue>(
    () => ({ user, settings, account, wsStatus, system, subscribe, toast, reloadAccount, reloadSettings, reloadSystem, logout }),
    [user, settings, account, wsStatus, system, subscribe, toast, reloadAccount, reloadSettings, reloadSystem, logout],
  );

  const autoStatus = account?.auto_status || settings.auto_status || "stopped";
  const halt = account?.halt || null;
  const acct = account?.account || null;

  return (
    <AppContext.Provider value={value}>
      <div className="app">
        <header className="topbar">
          <div className="brand">
            <img src="/favicon.svg" alt="" width={28} height={28} />
            <div>
              <div className="brand-name">iBOT FOREX AI</div>
              <div className="brand-sub">
                {acct ? `${acct.platform} · ${acct.is_demo === false ? "LIVE" : acct.is_demo === true ? "DEMO" : (acct.account_type || "").toUpperCase()}` : settings.gateway} · {user.email}
              </div>
            </div>
          </div>
          <div className="topbar-right">
            {account && <span className="topbar-equity">{account.equity !== null && account.equity !== undefined ? `${Number(account.equity).toLocaleString(undefined, { maximumFractionDigits: 2 })} ${acct?.currency || "USD"}` : ""}</span>}
            {account && <StatusPill status={autoStatus} />}
            <span className={`ws-dot ws-${wsStatus}`} title={`Realtime connection: ${wsStatus}`} />
            <button type="button" className="btn btn-ghost btn-sm" onClick={logout}>
              Sign out
            </button>
          </div>
        </header>
        <nav className="tabs" aria-label="Sections">
          {TABS.map((t) => (
            <button type="button" key={t.id} className={`tab ${tab === t.id ? "active" : ""}`} onClick={() => setTab(t.id)}>
              {t.label}
            </button>
          ))}
        </nav>
        {halt && tab !== "overview" && tab !== "auto" && (
          <div className="halt-banner">
            <b>Halt: {halt.type}</b> — {halt.reason}
          </div>
        )}
        <main className="content">
          {tab === "overview" && <Overview />}
          {tab === "market" && <Market onTrade={openTradeTicket} />}
          {tab === "ai" && <AITab />}
          {tab === "auto" && <AutoTab goTo={goToTab} />}
          {tab === "trades" && <Trades prefillSymbol={prefillSymbol} />}
          {tab === "backtest" && <Backtest />}
          {tab === "risk" && <RiskSettings />}
          {tab === "broker" && <Broker />}
        </main>
        <div className="toasts" aria-live="polite">
          {toasts.map((t) => (
            <div key={t.id} className={`toast tone-${t.tone}`}>
              {t.text}
            </div>
          ))}
        </div>
      </div>
    </AppContext.Provider>
  );
}

export default function App() {
  const [booting, setBooting] = useState(true);
  const [auth, setAuth] = useState<AuthState | null>(null);

  useEffect(() => {
    const onUnauthorized = () => setAuth(null);
    window.addEventListener("ibot:unauthorized", onUnauthorized);
    return () => window.removeEventListener("ibot:unauthorized", onUnauthorized);
  }, []);

  useEffect(() => {
    if (!getToken()) {
      setBooting(false);
      return;
    }
    api<any>("/api/auth/me")
      .then((d) => setAuth({ user: d.user, settings: d.settings }))
      .catch(() => setAuth(null))
      .finally(() => setBooting(false));
  }, []);

  const onSignedOut = useCallback(() => {
    setAuth(null);
  }, []);

  if (booting) {
    return (
      <div className="boot">
        <Spinner label="Loading iBOT FOREX AI…" />
      </div>
    );
  }
  if (!auth) return <Login onAuth={setAuth} />;
  return <Shell auth={auth} onSignedOut={onSignedOut} />;
}
