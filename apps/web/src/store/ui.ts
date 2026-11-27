import { create } from "zustand";

interface UiState {
  horizonMin: number;
  setHorizon: (m: number) => void;
  selectedSegment: string | null;
  selectSegment: (id: string | null) => void;
  selectedFlight: string | null;
  selectFlight: (id: string | null) => void;
}

export const useUi = create<UiState>((set) => ({
  horizonMin: 0,
  setHorizon: (m) => set({ horizonMin: m }),
  selectedSegment: null,
  selectSegment: (id) => set({ selectedSegment: id }),
  selectedFlight: null,
  selectFlight: (id) => set({ selectedFlight: id }),
}));
