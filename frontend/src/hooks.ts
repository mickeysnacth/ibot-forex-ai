import { useCallback, useEffect, useRef, useState } from "react";
import { api, errText } from "./api";
import type { EventHandler } from "./ctx";
import { useApp } from "./ctx";

export interface UseApiResult<T> {
  data: T | null;
  error: string | null;
  loading: boolean;
  reload: () => void;
  setData: (d: T | null) => void;
}

export function useApi<T = any>(path: string | null, deps: unknown[] = [], events: string[] = []): UseApiResult<T> {
  const { subscribe } = useApp();
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState<boolean>(false);
  const [nonce, setNonce] = useState(0);
  const reload = useCallback(() => setNonce((n) => n + 1), []);
  const eventsKey = events.join(",");
  useEffect(() => {
    if (!path) {
      setData(null);
      setLoading(false);
      return;
    }
    const ctrl = new AbortController();
    setLoading(true);
    api<T>(path, { signal: ctrl.signal })
      .then((d) => {
        setData(d);
        setError(null);
      })
      .catch((e) => {
        if ((e as any)?.name !== "AbortError") setError(errText(e));
      })
      .finally(() => {
        if (!ctrl.signal.aborted) setLoading(false);
      });
    return () => ctrl.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [path, nonce, ...deps]);
  useEffect(() => {
    if (!eventsKey) return;
    const list = eventsKey.split(",");
    return subscribe((type) => {
      if (list.includes(type) || list.includes("*")) reload();
    });
  }, [subscribe, eventsKey, reload]);
  return { data, error, loading, reload, setData };
}

export function useSubscription(handler: EventHandler, events?: string[]): void {
  const { subscribe } = useApp();
  const ref = useRef(handler);
  ref.current = handler;
  const eventsKey = events ? events.join(",") : "";
  useEffect(() => {
    return subscribe((type, data) => {
      if (!eventsKey || eventsKey.split(",").includes(type) || eventsKey.split(",").includes("*")) ref.current(type, data);
    });
  }, [subscribe, eventsKey]);
}

export function useNow(intervalMs = 15000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const t = window.setInterval(() => setNow(Date.now()), intervalMs);
    return () => window.clearInterval(t);
  }, [intervalMs]);
  return now;
}
