import { create } from "zustand";

/** True while a decision modal is open; the briefing refetch pauses so the snapshot hash stays put. */
export const useDecisionModal = create<{ open: boolean; setOpen: (o: boolean) => void }>((set) => ({
  open: false,
  setOpen: (open) => set({ open }),
}));
