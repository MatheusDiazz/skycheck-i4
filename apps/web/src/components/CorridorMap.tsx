import { useEffect, useMemo, useRef, useState } from "react";
import {
  LngLatBounds,
  Map,
  NavigationControl,
  type FilterSpecification,
  type GeoJSONSource,
  type IControl,
  type StyleSpecification,
} from "maplibre-gl";
import { useLayer } from "../hooks/useLayer";
import { allCoords, offRouteStations, segmentIds, splitCorridor, ROUTES } from "../lib/corridorGeo";
import { useCycle } from "../hooks/useCycle";
import { useFlights } from "../hooks/useFlights";
import { flightSegmentIds } from "../lib/flightView";
import {
  CASING_WIDTH,
  COLOR_DASH,
  COLOR_HEX,
  COLOR_ICON,
  COLOR_LABEL,
  COLOR_TEXT_HEX,
  LINE_CAP,
  LINE_WIDTH,
  SELECT_RIM_WIDTH,
  TRACK_OPACITY,
  colorFeatures,
} from "../lib/segmentView";
import { fitPadding } from "../lib/mapView";
import { useUi } from "../store/ui";
import { SegmentList } from "./SegmentList";
import { TimeSlider } from "./TimeSlider";
import { cycleAtHorizon, horizonLabel, replayLabel } from "../lib/horizon";
import { SegmentDetail } from "./SegmentDetail";
import type { Color } from "../api";
import { SourcesInUse } from "./ThresholdSource";
import { LayerPanel } from "./LayerPanel";
import { stormGeoJson, trafficGeoJson, visibleAircraft } from "../lib/traffic";

/**
 * OpenFreeMap "positron": no API key, a muted light basemap so status lines stand out.
 * Style BSD/MIT; data (c) OpenStreetMap contributors (ODbL), schema by OpenMapTiles.
 * Attribution comes in the style.
 */
export const MAP_STYLE_URL = "https://tiles.openfreemap.org/styles/positron";
/** Give the remote style this long before falling back to the local one (docs/decisions/0013). */
export const STYLE_TIMEOUT_MS = 3000;
/** VITE_OFFLINE=1 at build time, or ?offline=1 at runtime: never contact a tile server. */
export const isOffline = (): boolean =>
  import.meta.env.VITE_OFFLINE === "1" || new URLSearchParams(window.location.search).get("offline") === "1";
/** [lng, lat]: central Florida, about 28.2 N, 81.6 W. */
export const MAP_CENTER: [number, number] = [-81.6, 28.2];
export const MAP_ZOOM = 8;
/** A press that moves less than this many pixels is a click; more is a drag (pan). */
export const CLICK_TOLERANCE_PX = 5;

const INK = "#0d1a2c"; // route nodes and labels
const SELECT = "#2b63d9"; // segment selection only; never a status color
const STATION = "#4b5a70"; // supporting weather stations: neutral
const ENTRY = "#8692a4"; // entry/exit points: lightest weight
const NONE: FilterSpecification = ["==", ["get", "id"], "__none__"];
const byId = (id: string | null): FilterSpecification => (id ? ["==", ["get", "id"], id] : NONE);
const notId = (id: string | null): FilterSpecification => (id ? ["!=", ["get", "id"], id] : ["has", "id"]);
const byIcao = (icaos: string[]): FilterSpecification => ["in", ["get", "icao"], ["literal", icaos]];
/** Every corridor layer, for the Corridor toggle. */
const CORRIDOR_LAYERS = [
  "segments-selected",
  "segments-casing",
  "segments-track",
  "segments-line-green",
  "segments-line-yellow",
  "segments-line-red",
  "segments-hit",
  "segments-label",
  "stations-circle",
  "stations-label",
  "route-nodes-circle",
  "route-nodes-label",
  "segments-label-selected",
];
const COLORS: Color[] = ["green", "yellow", "red"];
const FONT = ["Noto Sans Regular"];
const EMPTY: GeoJSON.FeatureCollection = { type: "FeatureCollection", features: [] };

/**
 * Fully local basemap: a flat background plus bundled glyphs (public/fonts), so every label
 * and overlay renders with no network. Corridor, airspace and traffic come from our own API.
 */
export function localStyle(): StyleSpecification {
  return {
    version: 8,
    glyphs: `${window.location.origin}/fonts/{fontstack}/{range}.pbf`,
    sources: {},
    layers: [{ id: "local-background", type: "background", paint: { "background-color": "#e9eef1" } }],
  };
}

/** A heading-up arrow (points north before icon-rotate), drawn on a canvas. */
function planeImage(fill: string): ImageData {
  const c = document.createElement("canvas");
  c.width = c.height = 40;
  const g = c.getContext("2d")!;
  g.fillStyle = fill;
  g.strokeStyle = "#fff";
  g.lineWidth = 3;
  g.beginPath();
  g.moveTo(20, 3);
  g.lineTo(34, 36);
  g.lineTo(20, 28);
  g.lineTo(6, 36);
  g.closePath();
  g.stroke();
  g.fill();
  return g.getImageData(0, 0, 40, 40);
}

const PATTERN: Record<Color, string> = { green: "solid", yellow: "dashed", red: "dotted" };

/** Legend sample drawn from the same constants as the map layers (track + status pattern). */
function StatusSwatch({ color }: { color: Color }) {
  const w = LINE_WIDTH[color];
  const dash = COLOR_DASH[color];
  return (
    <svg width="40" height="14" aria-hidden="true" className="status-swatch">
      <line x1="5" y1="7" x2="35" y2="7" stroke={COLOR_HEX[color]} strokeOpacity={TRACK_OPACITY} strokeWidth={w} strokeLinecap="round" />
      <line
        x1="5"
        y1="7"
        x2="35"
        y2="7"
        stroke={COLOR_HEX[color]}
        strokeWidth={w}
        strokeLinecap={LINE_CAP[color]}
        strokeDasharray={dash ? dash.map((d) => d * w).join(" ") : undefined}
      />
    </svg>
  );
}

/** Pixels of the map hidden by the open left rail and segment detail (0 when they sit outside it). */
function panelCover(mapEl: HTMLElement): { left: number; right: number } {
  const stage = mapEl.parentElement;
  const m = mapEl.getBoundingClientRect();
  const covered = (sel: string, side: "left" | "right"): number => {
    const el = stage?.querySelector<HTMLElement>(sel);
    if (!el || getComputedStyle(el).position !== "absolute") return 0;
    const r = el.getBoundingClientRect();
    if (r.width === 0 || r.bottom <= m.top || r.top >= m.bottom) return 0;
    return Math.max(0, side === "left" ? r.right - m.left : m.right - r.left);
  };
  return { left: covered('[data-testid="map-rail"]', "left"), right: covered('[data-testid="segment-detail"]', "right") };
}

/** "Reset map view" button, in its own group under the zoom buttons. */
class ResetViewControl implements IControl {
  private el: HTMLDivElement | null = null;
  constructor(private readonly onReset: () => void) {}
  onAdd(): HTMLElement {
    const el = document.createElement("div");
    el.className = "maplibregl-ctrl maplibregl-ctrl-group";
    const b = document.createElement("button");
    b.type = "button";
    b.className = "map-reset-btn";
    b.title = "Reset map view: whole corridor, north up";
    b.setAttribute("aria-label", "Reset map view");
    b.dataset.testid = "reset-view";
    // A "fit to frame" glyph: four corners around a dot.
    b.innerHTML =
      '<svg width="18" height="18" viewBox="0 0 18 18" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">' +
      '<path d="M2.5 6.5v-4h4M11.5 2.5h4v4M15.5 11.5v4h-4M6.5 15.5h-4v-4"/><circle cx="9" cy="9" r="1.6" fill="currentColor" stroke="none"/></svg>';
    b.addEventListener("click", this.onReset);
    el.appendChild(b);
    this.el = el;
    return el;
  }
  onRemove(): void {
    this.el?.remove();
    this.el = null;
  }
}

export function CorridorMap() {
  const container = useRef<HTMLDivElement>(null);
  const mapRef = useRef<Map | null>(null);
  const [ready, setReady] = useState(false);
  const [styleGen, setStyleGen] = useState(0); // bumps when a new style re-installs the overlays
  const corridor = useLayer("corridor");
  const entryExit = useLayer("entry_exit");
  const layers = useUi((s) => s.layers);
  const airspace = useLayer("airspace", layers.airspace);
  const troutes = useLayer("troutes", layers.troutes);
  const { segments, airports, routeNodes, stationPoints } = useMemo(() => splitCorridor(corridor.data), [corridor.data]);
  const fitted = useRef(false);
  const corridorBounds = useRef<LngLatBounds | null>(null);
  const ids = segmentIds(corridor.data);
  const cycleNow = useCycle();
  const horizon = useUi((s) => s.horizonMin);
  const shown = useMemo(() => cycleAtHorizon(cycleNow.data, horizon), [cycleNow.data, horizon]);
  const cycle = { ...cycleNow, data: shown };
  const atLabel = horizonLabel(cycleNow.data, horizon);
  const replay = replayLabel(cycleNow.data);
  const selected = useUi((s) => s.selectedSegment);
  const select = useUi((s) => s.selectSegment);
  const flights = useFlights();
  const selectedFlight = useUi((s) => s.selectedFlight);
  const flightSegs = useMemo(() => {
    const d = flights.data?.find((x) => x.flight.id === selectedFlight);
    return d ? flightSegmentIds(d) : [];
  }, [flights.data, selectedFlight]);
  const colored = useMemo(() => colorFeatures(segments, cycle.data), [segments, cycle.data]);
  // Off-route stations the backend assigns to the selected segment (KGIF, KBOW, KORL); none without a status.
  const assigned = cycle.data?.statuses?.find((s) => s.segment_id === selected)?.stations ?? [];
  const stationKey = selected ? offRouteStations(stationPoints, assigned).join(",") : "";
  const shownStations = useMemo(() => (stationKey ? stationKey.split(",") : []), [stationKey]);

  useEffect(() => {
    if (!container.current) return;
    const offline = isOffline();
    const map = new Map({
      container: container.current,
      style: offline ? localStyle() : MAP_STYLE_URL,
      center: MAP_CENTER,
      zoom: MAP_ZOOM,
      attributionControl: { compact: false },
      // North-up and flat: no rotation or pitch from mouse, keyboard or touch. Zoom and pan stay.
      dragRotate: false,
      pitchWithRotate: false,
      touchPitch: false,
      rollEnabled: false,
      maxPitch: 0,
      clickTolerance: CLICK_TOLERANCE_PX,
    });
    map.keyboard.disableRotation();
    map.touchZoomRotate.disableRotation();
    mapRef.current = map;
    // Dev/test only: lets Playwright project a segment to pixels and read the camera.
    if (import.meta.env.DEV) (window as unknown as { __skycheckMap?: Map }).__skycheckMap = map;
    map.addControl(new NavigationControl({ showCompass: false }), "top-right");
    // Whole corridor, north up, clear of open panels. Selection, layers and time are untouched.
    const resetView = () => {
      const b = corridorBounds.current;
      if (!b) return;
      const el = map.getContainer();
      const padding = fitPadding({ width: el.clientWidth, height: el.clientHeight }, panelCover(el));
      map.fitBounds(b, { padding, bearing: 0, pitch: 0, duration: 450 });
    };
    map.addControl(new ResetViewControl(resetView), "top-right");
    // A press that turned into a drag never selects, even if it ends back where it started.
    let dragged = false;
    map.on("mousedown", () => (dragged = false));
    map.on("touchstart", () => (dragged = false));
    map.on("dragstart", () => (dragged = true));
    // Grabbing cursor only while the map is really panning (MapLibre's own :active rule would show
    // it on any press, right-click included). The class goes on the drag start and off on release.
    const mapEl = map.getContainer();
    const stopPanning = () => mapEl.classList.remove("is-panning");
    map.on("dragstart", () => mapEl.classList.add("is-panning"));
    map.on("dragend", stopPanning);
    window.addEventListener("mouseup", stopPanning);
    window.addEventListener("touchend", stopPanning);

    // MapLibre pans with the primary button. Give the secondary button the same movement
    // without enabling MapLibre's rotate handler or intercepting clicks on map controls.
    const rightPanEvents = new AbortController();
    const { signal } = rightPanEvents;
    let rightPan: { pointerId: number; x: number; y: number; dragging: boolean } | undefined;
    const stopRightPan = () => {
      if (!rightPan) return;
      rightPan = undefined;
      stopPanning();
    };
    mapEl.addEventListener("pointerdown", (event) => {
      if (event.button !== 2 || event.pointerType !== "mouse" || !(event.target instanceof HTMLCanvasElement)) return;
      map.stop();
      rightPan = { pointerId: event.pointerId, x: event.clientX, y: event.clientY, dragging: false };
    }, { signal });
    window.addEventListener("pointermove", (event) => {
      if (!rightPan || event.pointerId !== rightPan.pointerId) return;
      if (!(event.buttons & 2)) {
        stopRightPan();
        return;
      }
      const dx = event.clientX - rightPan.x;
      const dy = event.clientY - rightPan.y;
      if (!rightPan.dragging && Math.hypot(dx, dy) < CLICK_TOLERANCE_PX) return;
      rightPan.dragging = true;
      rightPan.x = event.clientX;
      rightPan.y = event.clientY;
      mapEl.classList.add("is-panning");
      map.panBy([-dx, -dy], { duration: 0 });
    }, { signal });
    const endRightPan = (event: PointerEvent) => {
      if (event.pointerId === rightPan?.pointerId) stopRightPan();
    };
    window.addEventListener("pointerup", endRightPan, { signal });
    window.addEventListener("pointercancel", endRightPan, { signal });
    window.addEventListener("blur", stopRightPan, { signal });
    mapEl.addEventListener("contextmenu", (event) => {
      if (event.target instanceof HTMLCanvasElement) event.preventDefault();
    }, { signal });
    // The browser must work with no internet: if the remote style does not load in time
    // (or errors), swap in a local style. Overlays are re-installed on every style.load.
    let styleLoaded = false;
    let usingLocal = offline;
    const fallBackToLocal = () => {
      if (usingLocal || mapRef.current !== map) return;
      usingLocal = true;
      map.setStyle(localStyle());
    };
    const timer = setTimeout(() => {
      if (!styleLoaded) fallBackToLocal();
    }, STYLE_TIMEOUT_MS);
    map.on("error", () => {
      if (!styleLoaded) fallBackToLocal();
    });
    map.on("style.load", () => {
      styleLoaded = true;
      if (map.getSource("segments")) return;
      map.addSource("segments", { type: "geojson", data: EMPTY });
      map.addSource("route_nodes", { type: "geojson", data: EMPTY });
      map.addSource("stations", { type: "geojson", data: EMPTY });
      map.addSource("entry_exit", { type: "geojson", data: EMPTY });
      const lineLayout = { "line-cap": "round", "line-join": "round" } as const;
      // Selection: a thin blue rim outside a white casing, so the status color stays visible on top.
      map.addLayer({
        id: "segments-selected",
        type: "line",
        source: "segments",
        filter: NONE,
        layout: lineLayout,
        paint: { "line-color": SELECT, "line-width": SELECT_RIM_WIDTH },
      });
      map.addLayer({
        id: "segments-casing",
        type: "line",
        source: "segments",
        layout: lineLayout,
        paint: { "line-color": "#ffffff", "line-width": CASING_WIDTH, "line-opacity": 0.92 },
      });
      // A faint solid track in the status color, so gaps in a dashed or dotted line still read as one route.
      map.addLayer({
        id: "segments-track",
        type: "line",
        source: "segments",
        layout: lineLayout,
        paint: {
          "line-color": ["match", ["get", "state"], "green", COLOR_HEX.green, "yellow", COLOR_HEX.yellow, COLOR_HEX.red],
          "line-width": ["match", ["get", "state"], "green", LINE_WIDTH.green, "yellow", LINE_WIDTH.yellow, LINE_WIDTH.red],
          "line-opacity": TRACK_OPACITY,
        },
      });
      for (const c of COLORS) {
        const dash = COLOR_DASH[c];
        map.addLayer({
          id: `segments-line-${c}`,
          type: "line",
          source: "segments",
          filter: ["==", ["get", "state"], c],
          layout: { "line-cap": LINE_CAP[c], "line-join": "round" },
          paint: { "line-color": COLOR_HEX[c], "line-width": LINE_WIDTH[c], ...(dash ? { "line-dasharray": dash } : {}) },
        });
      }
      // Wide invisible line: a generous click target for every segment.
      map.addLayer({
        id: "segments-hit",
        type: "line",
        source: "segments",
        layout: lineLayout,
        paint: { "line-color": "#000000", "line-width": 28, "line-opacity": 0 },
      });
      map.on("click", "segments-hit", (e) => {
        if (dragged) return;
        const id = e.features?.[0]?.properties?.id;
        if (id) useUi.getState().selectSegment(String(id));
      });
      map.on("mouseenter", "segments-hit", () => (map.getCanvas().style.cursor = "pointer"));
      map.on("mouseleave", "segments-hit", () => (map.getCanvas().style.cursor = ""));
      map.addLayer(
        {
          id: "flight-highlight",
          type: "line",
          source: "segments",
          filter: ["in", ["get", "id"], ["literal", []]],
          paint: { "line-color": "#0b5cad", "line-width": 16, "line-opacity": 0.3 },
        },
        "segments-selected",
      );
      // Entry/exit points: small and light, under the route nodes they often sit beside.
      map.addLayer({
        id: "entry-exit-circle",
        type: "circle",
        source: "entry_exit",
        paint: {
          "circle-radius": ["interpolate", ["linear"], ["zoom"], 7, 1.8, 10, 3.2],
          "circle-color": "#ffffff",
          "circle-stroke-color": ENTRY,
          "circle-stroke-width": 1.2,
        },
      });
      // Supporting stations: hollow neutral ring, only for the selected segment.
      map.addLayer({
        id: "stations-circle",
        type: "circle",
        source: "stations",
        filter: byIcao([]),
        paint: { "circle-radius": 4.5, "circle-color": "#ffffff", "circle-stroke-color": STATION, "circle-stroke-width": 2 },
      });
      // Route nodes: one consistent marker for every segment endpoint.
      map.addLayer({
        id: "route-nodes-circle",
        type: "circle",
        source: "route_nodes",
        paint: { "circle-radius": 6, "circle-color": INK, "circle-stroke-color": "#ffffff", "circle-stroke-width": 2 },
      });
      // Labels: later layers are placed first, so this order sets priority (lowest first).
      // Only Noto Sans Regular is bundled for the offline map (ADR 0013), so weight comes from size and halo.
      map.addLayer({
        id: "segments-label",
        type: "symbol",
        source: "segments",
        filter: notId(null),
        layout: {
          "symbol-placement": "line-center", // one label mid-segment, away from the waypoints
          "text-field": ["get", "label"],
          "text-font": FONT,
          "text-size": 11,
          "text-offset": [0, -1.15],
          "text-padding": 8,
          "text-letter-spacing": 0.02,
        },
        // Status-colored text (the dark, AA-contrast shade) ties each label to its line.
        paint: {
          "text-color": ["match", ["get", "state"], "green", COLOR_TEXT_HEX.green, "yellow", COLOR_TEXT_HEX.yellow, COLOR_TEXT_HEX.red],
          "text-halo-color": "#fff",
          "text-halo-width": 2,
          "text-halo-blur": 0.5,
        },
      });
      map.addLayer({
        id: "stations-label",
        type: "symbol",
        source: "stations",
        filter: byIcao([]),
        layout: {
          "text-field": ["get", "icao"],
          "text-font": FONT,
          "text-size": 11,
          "text-variable-anchor": ["right", "left", "bottom", "top"],
          "text-radial-offset": 0.8,
          "text-padding": 2,
        },
        paint: { "text-color": STATION, "text-halo-color": "#fff", "text-halo-width": 2 },
      });
      map.addLayer({
        id: "route-nodes-label",
        type: "symbol",
        source: "route_nodes",
        layout: {
          // SunTrax's position is approximate: say so under the ident.
          "text-field": [
            "case",
            ["boolean", ["get", "approx"], false],
            ["format", ["get", "label"], {}, "\napprox.", { "font-scale": 0.75 }],
            ["get", "label"],
          ],
          "text-font": FONT,
          "text-size": 13,
          "text-variable-anchor": ["top", "bottom", "right", "left"],
          "text-radial-offset": 0.95,
          "text-padding": 3,
        },
        paint: { "text-color": INK, "text-halo-color": "#fff", "text-halo-width": 2.5 },
      });
      // The selected segment's label wins every collision.
      map.addLayer({
        id: "segments-label-selected",
        type: "symbol",
        source: "segments",
        filter: NONE,
        layout: {
          "symbol-placement": "line-center",
          "text-field": ["get", "label"],
          "text-font": FONT,
          "text-size": 12,
          "text-offset": [0, -1.25],
          "text-letter-spacing": 0.02,
        },
        paint: { "text-color": INK, "text-halo-color": "#fff", "text-halo-width": 2.5 },
      });
      map.addSource("storm_areas", { type: "geojson", data: EMPTY });
      map.addSource("storm_stations", { type: "geojson", data: EMPTY });
      map.addSource("airspace", { type: "geojson", data: EMPTY });
      map.addSource("troutes", { type: "geojson", data: EMPTY });
      map.addSource("traffic_circles", { type: "geojson", data: EMPTY });
      map.addSource("traffic_paths", { type: "geojson", data: EMPTY });
      map.addSource("traffic_points", { type: "geojson", data: EMPTY });
      // Context layers sit under the whole corridor (casing, track, lines, labels), so stacked fills never
      // hide a status; storm markers sit above the lines but under the waypoints; aircraft stay on top.
      const BELOW_CORRIDOR = "flight-highlight";
      map.addLayer({ id: "airspace-fill", type: "fill", source: "airspace", paint: { "fill-color": ["match", ["get", "CLASS"], "B", "#1f5fbf", "C", "#8e44ad", "D", "#2a9d8f", "E", "#999999", "#cccccc"], "fill-opacity": 0.12 } }, BELOW_CORRIDOR);
      map.addLayer({ id: "airspace-line", type: "line", source: "airspace", paint: { "line-color": ["match", ["get", "CLASS"], "B", "#1f5fbf", "C", "#8e44ad", "D", "#2a9d8f", "E", "#777777", "#aaaaaa"], "line-width": 1.5, "line-dasharray": [2, 2] } }, BELOW_CORRIDOR);
      map.addLayer({ id: "troutes-line", type: "line", source: "troutes", paint: { "line-color": "#6b4e16", "line-width": 2, "line-dasharray": [4, 2] } }, BELOW_CORRIDOR);
      map.addLayer({ id: "storm-fill", type: "fill", source: "storm_areas", paint: { "fill-color": "#d1006f", "fill-opacity": 0.25, "fill-outline-color": "#7a0040" } }, BELOW_CORRIDOR);
      map.addLayer({ id: "storm-stations", type: "circle", source: "storm_stations", paint: { "circle-radius": 9, "circle-color": "#d1006f", "circle-opacity": 0.6, "circle-stroke-color": "#7a0040", "circle-stroke-width": 2 } }, "route-nodes-circle");
      map.addLayer({ id: "traffic-circles", type: "fill", source: "traffic_circles", paint: { "fill-color": "#444", "fill-opacity": 0.15 } }, BELOW_CORRIDOR);
      map.addLayer({ id: "traffic-paths", type: "line", source: "traffic_paths", paint: { "line-color": "#444", "line-width": 2, "line-opacity": 0.6, "line-dasharray": [1, 2] } }, BELOW_CORRIDOR);
      map.addImage("plane", planeImage("#222"), { pixelRatio: 2 });
      map.addImage("plane-sim", planeImage("#0b5cad"), { pixelRatio: 2 });
      map.addLayer({
        id: "traffic-points",
        type: "symbol",
        source: "traffic_points",
        layout: {
          "icon-image": ["case", ["get", "sim"], "plane-sim", "plane"],
          "icon-rotate": ["get", "heading"],
          "icon-rotation-alignment": "map",
          "icon-allow-overlap": true,
          "text-field": ["get", "label"],
          "text-font": FONT,
          "text-size": 11,
          "text-offset": [0, 1.4],
          "text-anchor": "top",
          "text-allow-overlap": true,
        },
        paint: { "text-color": "#1a202c", "text-halo-color": "#fff", "text-halo-width": 2 },
      });
      setReady(true);
      setStyleGen((g) => g + 1);
    });
    // Follow layout changes; skip zero sizes while the monitor is hidden behind another tab.
    const el = container.current;
    const ro =
      typeof ResizeObserver === "undefined"
        ? null
        : new ResizeObserver(() => {
            if (el.clientWidth > 0 && el.clientHeight > 0) map.resize();
          });
    ro?.observe(el);
    return () => {
      rightPanEvents.abort();
      ro?.disconnect();
      window.removeEventListener("mouseup", stopPanning);
      window.removeEventListener("touchend", stopPanning);
      clearTimeout(timer);
      mapRef.current = null;
      map.remove();
    };
  }, []);

  useEffect(() => {
    const map = mapRef.current;
    if (!map || !ready) return;
    const set = (id: string, data: GeoJSON.FeatureCollection) => {
      const src = map.getSource(id);
      if (src) (src as GeoJSONSource).setData(data);
    };
    set("segments", colored);
    set("route_nodes", routeNodes);
    set("stations", stationPoints);
    set("entry_exit", entryExit.data ?? EMPTY);
    const coords = allCoords([segments, airports, entryExit.data]);
    if (coords.length === 0) return;
    const b = new LngLatBounds(coords[0], coords[0]);
    coords.forEach((c) => b.extend(c));
    corridorBounds.current = b;
    // Fit the whole corridor once. Background refreshes and style fallbacks keep the user's view.
    if (fitted.current) return;
    const el = map.getContainer();
    map.fitBounds(b, { padding: fitPadding({ width: el.clientWidth, height: el.clientHeight }, panelCover(el)), duration: 0 });
    fitted.current = true;
  }, [ready, styleGen, colored, segments, airports, routeNodes, stationPoints, entryExit.data]);

  // Segment selection: rim, label priority and its supporting stations.
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !ready) return;
    map.setFilter("segments-selected", byId(selected));
    map.setFilter("segments-label-selected", byId(selected));
    map.setFilter("segments-label", notId(selected));
    map.setFilter("stations-circle", byIcao(shownStations));
    map.setFilter("stations-label", byIcao(shownStations));
  }, [ready, styleGen, selected, shownStations]);

  useEffect(() => {
    const map = mapRef.current;
    if (!map || !ready) return;
    map.setFilter("flight-highlight", ["in", ["get", "id"], ["literal", flightSegs]]);
    if (flightSegs.length === 0) return;
    const coords = allCoords([
      {
        type: "FeatureCollection",
        features: segments.features.filter((f) => flightSegs.includes(String(f.properties?.id))),
      },
    ]);
    if (coords.length === 0) return;
    const b = new LngLatBounds(coords[0], coords[0]);
    coords.forEach((c) => b.extend(c));
    map.fitBounds(b, { padding: 80, duration: 600 });
  }, [ready, styleGen, flightSegs, segments]);

  const nowMs = cycleNow.dataUpdatedAt || 0;
  const aircraft = useMemo(
    () => visibleAircraft(cycleNow.data, (flights.data ?? []).map((d) => d.flight), segments, horizon, nowMs),
    [cycleNow.data, flights.data, segments, horizon, nowMs],
  );
  const stationPos = useMemo(() => {
    const out: Record<string, [number, number]> = {};
    for (const f of airports.features)
      if (f.geometry.type === "Point") out[`K${String(f.properties?.ident)}`] = f.geometry.coordinates as [number, number];
    return out;
  }, [airports]);
  const storm = useMemo(() => stormGeoJson(cycleNow.data, stationPos), [cycleNow.data, stationPos]);
  const traffic = useMemo(() => trafficGeoJson(aircraft), [aircraft]);

  useEffect(() => {
    const map = mapRef.current;
    if (!map || !ready) return;
    const set = (id: string, data: GeoJSON.FeatureCollection) => (map.getSource(id) as GeoJSONSource | undefined)?.setData(data);
    set("storm_areas", storm.areas);
    set("storm_stations", storm.stations);
    set("airspace", airspace.data ?? EMPTY);
    set("troutes", troutes.data ?? EMPTY);
    set("traffic_points", traffic.points);
    set("traffic_paths", traffic.paths);
    set("traffic_circles", traffic.circles);
    const vis = (ids: string[], on: boolean) =>
      ids.forEach((id) => map.getLayer(id) && map.setLayoutProperty(id, "visibility", on ? "visible" : "none"));
    vis(["storm-fill", "storm-stations"], layers.storm);
    vis(["traffic-points", "traffic-paths", "traffic-circles"], layers.traffic);
    vis(["airspace-fill", "airspace-line"], layers.airspace);
    vis(["troutes-line"], layers.troutes);
    vis(["entry-exit-circle"], layers.entry_exit);
    vis(CORRIDOR_LAYERS, layers.corridor);
  }, [ready, styleGen, storm, traffic, airspace.data, troutes.data, layers]);

  const failed = corridor.isError || entryExit.isError;
  return (
    <>
      <div
        ref={container}
        className="map"
        data-testid="corridor-map"
        data-ready={ready}
        data-stations={shownStations.join(" ")}
      />
      {failed && (
        <div className="map-error" role="status">
          Map layers unavailable
        </div>
      )}
      {/* One left rail: when (replay label, time), what is drawn (layers), and the key + segment list.
          Stacked in normal flow so none of them can cover another. */}
      <div className="map-rail" data-testid="map-rail">
        {replay && (
          <div className="replay-badge" data-testid="replay-badge">
            {replay}
          </div>
        )}
        <TimeSlider cycle={cycleNow.data} />
        <LayerPanel cycle={cycleNow.data} aircraft={aircraft} />
        {/* testid "legend" covers routes, segments and the key, as before. */}
        <div className="rail-stack" data-testid="legend">
          <section className="rail-card" aria-label="Routes and segments">
            <h2 className="rail-title">Routes</h2>
            <ul className="route-list">
              {ROUTES.map((r) => (
                <li key={r}>{r}</li>
              ))}
            </ul>
            <h2 className="rail-title">Segments</h2>
            <SegmentList ids={ids} cycle={cycle.data} />
          </section>
          <section className="rail-card legend-card" aria-labelledby="legend-title">
            <h2 className="rail-title" id="legend-title">
              Legend
            </h2>
            <ul className="legend-symbols legend-lines" aria-label="Segment status lines">
              {COLORS.map((c) => (
                <li key={c}>
                  <StatusSwatch color={c} />
                  <span className="legend-status" style={{ color: COLOR_TEXT_HEX[c] }}>
                    <span aria-hidden="true">{COLOR_ICON[c]} </span>
                    {COLOR_LABEL[c]}
                  </span>
                  <span className="legend-pattern">{PATTERN[c]}</span>
                </li>
              ))}
            </ul>
            <p className="legend-note">No status = red NO DATA (dotted).</p>
            <ul className="legend-symbols" aria-label="Map symbols">
              <li>
                <svg width="40" height="14" aria-hidden="true">
                  <line x1="7" y1="7" x2="33" y2="7" stroke={SELECT} strokeWidth={SELECT_RIM_WIDTH} strokeLinecap="round" />
                  <line x1="7" y1="7" x2="33" y2="7" stroke="#fff" strokeWidth={CASING_WIDTH} strokeLinecap="round" />
                  <line x1="7" y1="7" x2="33" y2="7" stroke={INK} strokeWidth="3" strokeLinecap="round" />
                </svg>
                Selected segment
              </li>
              <li>
                <svg width="40" height="14" aria-hidden="true"><circle cx="20" cy="7" r="5" fill={INK} stroke="#fff" strokeWidth="2" /></svg>
                Route waypoint
              </li>
              <li>
                <svg width="40" height="14" aria-hidden="true"><circle cx="20" cy="7" r="4" fill="#fff" stroke={STATION} strokeWidth="2" /></svg>
                Supporting weather station (selected segment)
              </li>
              <li>
                <svg width="40" height="14" aria-hidden="true"><circle cx="20" cy="7" r="2.6" fill="#fff" stroke={ENTRY} strokeWidth="1.2" /></svg>
                Corridor entry/exit point
              </li>
            </ul>
            <p className="legend-note">STX: SunTrax, approximate location; borrows KLAL/KGIF/KBOW</p>
            <div className="legend-note">
              <SourcesInUse statuses={cycle.data?.statuses} />
            </div>
          </section>
        </div>
      </div>
      {selected && (
        <SegmentDetail
          segmentId={selected}
          cycle={cycle.data}
          fetchedAtMs={cycle.dataUpdatedAt}
          onClose={() => select(null)}
          atLabel={atLabel}
        />
      )}
    </>
  );
}
