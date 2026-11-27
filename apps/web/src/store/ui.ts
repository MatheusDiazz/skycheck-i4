import { create } from "zustand";

interface UiState {
  selectedSegment: string | null;
  selectSegment: (id: string | null) => void;
}

export const useUi = create<UiState>((set) => ({
  selectedSegment: null,
  selectSegment: (id) => set({ selectedSegment: id }),
}));
