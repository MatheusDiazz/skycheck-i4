import { create } from "zustand";
import type { AlternativeChoice } from "../api";

interface AltState {
  flightId: string | null;
  choice: AlternativeChoice | null;
  choose: (flightId: string, choice: AlternativeChoice) => void;
  clear: () => void;
}

/** The option the dispatcher picked; it rides along on the next decision request. */
export const useAlternative = create<AltState>((set) => ({
  flightId: null,
  choice: null,
  choose: (flightId, choice) => set({ flightId, choice }),
  clear: () => set({ flightId: null, choice: null }),
}));
