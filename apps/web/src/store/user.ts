import { create } from "zustand";
import type { RosterUser } from "../api";

const KEY = "skycheck.user";

function load(): RosterUser | null {
  try {
    const raw = sessionStorage.getItem(KEY);
    if (!raw) return null;
    const v = JSON.parse(raw) as Partial<RosterUser>;
    if (typeof v.name === "string" && (v.role === "dispatcher" || v.role === "supervisor")) {
      return { name: v.name, role: v.role };
    }
  } catch {
    /* ignore */
  }
  return null;
}

interface UserState {
  user: RosterUser | null;
  setUser: (u: RosterUser | null) => void;
}

/** "Who are you": a demo picker, not authentication (AGENTS.md §9). */
export const useUser = create<UserState>((set) => ({
  user: load(),
  setUser: (user) => {
    try {
      if (user) sessionStorage.setItem(KEY, JSON.stringify(user));
      else sessionStorage.removeItem(KEY);
    } catch {
      /* ignore */
    }
    set({ user });
  },
}));
