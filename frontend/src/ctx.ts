import { createContext, useContext } from "react";
import type { AccountSnapshot, SystemStatus, Tone, User, UserSettings } from "./types";

export type EventHandler = (type: string, data: any) => void;

export interface AppContextValue {
  user: User;
  settings: UserSettings;
  account: AccountSnapshot | null;
  wsStatus: "connecting" | "open" | "closed";
  system: SystemStatus | null;
  subscribe: (fn: EventHandler) => () => void;
  toast: (text: string, tone?: Tone) => void;
  reloadAccount: () => Promise<void>;
  reloadSettings: () => Promise<void>;
  reloadSystem: () => Promise<void>;
  logout: () => Promise<void>;
}

export const AppContext = createContext<AppContextValue | null>(null);

export function useApp(): AppContextValue {
  const v = useContext(AppContext);
  if (!v) throw new Error("AppContext is missing");
  return v;
}
