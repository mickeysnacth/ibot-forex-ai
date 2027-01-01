import type { ReactNode } from "react";
import type { Tone } from "./types";

export function Card(props: {
  title?: ReactNode;
  subtitle?: ReactNode;
  actions?: ReactNode;
  children?: ReactNode;
  className?: string;
}) {
  const { title, subtitle, actions, children, className = "" } = props;
  return (
    <section className={`card ${className}`}>
      {(title || actions) && (
        <header className="card-head">
          <div className="card-title-wrap">
            {title && <h3 className="card-title">{title}</h3>}
            {subtitle && <p className="card-sub">{subtitle}</p>}
          </div>
          {actions && <div className="card-actions">{actions}</div>}
        </header>
      )}
      <div className="card-body">{children}</div>
    </section>
  );
}

export function Stat(props: { label: ReactNode; value: ReactNode; hint?: ReactNode; tone?: Tone }) {
  const { label, value, hint, tone = "neutral" } = props;
  return (
    <div className="stat">
      <div className="stat-label">{label}</div>
      <div className={`stat-value tone-${tone}`}>{value}</div>
      {hint !== undefined && hint !== null && <div className="stat-hint">{hint}</div>}
    </div>
  );
}

export function Pill(props: { tone?: Tone; children: ReactNode }) {
  return <span className={`pill tone-${props.tone || "neutral"}`}>{props.children}</span>;
}

export function Spinner(props: { label?: string }) {
  return (
    <span className="spinner-wrap">
      <span className="spinner" aria-hidden="true" />
      {props.label && <span>{props.label}</span>}
    </span>
  );
}

export function Notice(props: { tone?: Tone; children: ReactNode }) {
  return <div className={`notice tone-${props.tone || "info"}`}>{props.children}</div>;
}

export function Button(props: {
  children: ReactNode;
  onClick?: () => void;
  tone?: "default" | "primary" | "danger" | "good" | "warn" | "ghost";
  disabled?: boolean;
  busy?: boolean;
  type?: "button" | "submit";
  title?: string;
  className?: string;
}) {
  const { children, onClick, tone = "default", disabled, busy, type = "button", title, className = "" } = props;
  return (
    <button
      type={type}
      title={title}
      className={`btn btn-${tone} ${className}`}
      onClick={onClick}
      disabled={disabled || busy}
    >
      {busy && <span className="spinner spinner-sm" aria-hidden="true" />}
      {children}
    </button>
  );
}

export function Field(props: { label: ReactNode; hint?: ReactNode; children: ReactNode; className?: string }) {
  const { label, hint, children, className = "" } = props;
  return (
    <label className={`field ${className}`}>
      <span className="field-label">{label}</span>
      {children}
      {hint && <span className="field-hint">{hint}</span>}
    </label>
  );
}

export function Empty(props: { children: ReactNode }) {
  return <div className="empty">{props.children}</div>;
}

export function ErrorLine(props: { error: string | null | undefined }) {
  if (!props.error) return null;
  return <div className="error-line">{props.error}</div>;
}

export function TableWrap(props: { children: ReactNode }) {
  return <div className="table-wrap">{props.children}</div>;
}

export function Toggle(props: { checked: boolean; onChange: (v: boolean) => void; label: ReactNode }) {
  return (
    <label className="toggle">
      <input type="checkbox" checked={props.checked} onChange={(e) => props.onChange(e.target.checked)} />
      <span>{props.label}</span>
    </label>
  );
}

export function StatusPill(props: { status: string }) {
  const s = props.status;
  const tone: Tone = s === "running" ? "good" : s === "paused" ? "warn" : s === "stopped" ? "neutral" : "info";
  return <Pill tone={tone}>{s.toUpperCase()}</Pill>;
}
