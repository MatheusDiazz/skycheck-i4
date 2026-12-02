import { create } from "zustand";

export type LayerKey = "storm" | "traffic" | "airspace" | "troutes" | "entry_exit" | "corridor";
export const LAYER_LABELS: Record<LayerKey, string> = {
  storm: "Storm cells",
  traffic: "Traffic",
  airspace: "Controlled airspace",
  troutes: "T-routes",
  entry_exit: "Entry/exit points",
  corridor: "Corridor",
};
export const DEFAULT_LAYERS: Record<LayerKey, boolean> = {
  storm: true,
  traffic: false,
  airspace: false,
  troutes: false,
  entry_exit: true,
  corridor: true,
};

export type ViewTab = "monitor" | "accuracy" | "feeds";

interface UiState {
  view: ViewTab;
  setView: (v: ViewTab) => void;
  horizonMin: number;
  setHorizon: (m: number) => void;
  selectedSegment: string | null;
  selectSegment: (id: string | null) => void;
  selectedFlight: string | null;
  selectFlight: (id: string | null) => void;
  layers: Record<LayerKey, boolean>;
  toggleLayer: (k: LayerKey) => void;
}

export const useUi = create<UiState>((set) => ({
  view: "monitor",
  setView: (view) => set({ view }),
  horizonMin: 0,
  setHorizon: (m) => set({ horizonMin: m }),
  selectedSegment: null,
  selectSegment: (id) => set({ selectedSegment: id }),
  selectedFlight: null,
  selectFlight: (id) => set({ selectedFlight: id }),
  layers: DEFAULT_LAYERS,
  toggleLayer: (k) => set((s) => ({ layers: { ...s.layers, [k]: !s.layers[k] } })),
}));
