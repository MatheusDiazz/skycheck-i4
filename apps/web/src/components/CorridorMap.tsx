import { useEffect, useMemo, useRef, useState } from "react";
import { LngLatBounds, Map, NavigationControl, type GeoJSONSource, type StyleSpecification } from "maplibre-gl";
import { useLayer } from "../hooks/useLayer";
import { allCoords, segmentIds, splitCorridor, ROUTES } from "../lib/corridorGeo";
import { useCycle } from "../hooks/useCycle";
import { useFlights } from "../hooks/useFlights";
import { flightSegmentIds } from "../lib/flightView";
import { COLOR_DASH, COLOR_HEX, COLOR_LABEL, colorFeatures } from "../lib/segmentView";
import { useUi } from "../store/ui";
import { SegmentList } from "./SegmentList";
import { TimeSlider } from "./TimeSlider";
import { cycleAtHorizon, horizonLabel, replayLabel } from "../lib/horizon";
import { SegmentDetail } from "./SegmentDetail";
import type { Color } from "../api";
import { SourcesInUse } from "./ThresholdSource";
import { LayerPanel } from "./LayerPanel";
import { TrafficBanner } from "./TrafficBanner";
import { stormGeoJson, trafficGeoJson, visibleAircraft } from "../lib/traffic";

/**
 * OpenFreeMap "liberty": no API key. Style MIT; data (c) OpenStreetMap
 * contributors (ODbL), schema by OpenMapTiles. Attribution comes in the style.
 */
export const MAP_STYLE_URL = "https://tiles.openfreemap.org/styles/liberty";
/** Give the remote style this long before falling back to the local one (docs/decisions/0013). */
export const STYLE_TIMEOUT_MS = 3000;
/** VITE_OFFLINE=1 at build time, or ?offline=1 at runtime: never contact a tile server. */
export const isOffline = (): boolean =>
  import.meta.env.VITE_OFFLINE === "1" || new URLSearchParams(window.location.search).get("offline") === "1";
/** [lng, lat]: central Florida, about 28.2 N, 81.6 W. */
export const MAP_CENTER: [number, number] = [-81.6, 28.2];
export const MAP_ZOOM = 8;

const NEUTRAL = "#4a5568"; // airport and entry/exit outlines only, never a segment status
const COLORS: Color[] = ["green", "yellow", "red"];
const WIDTH: Record<Color, number> = { green: 4, yellow: 5, red: 7 };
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
  const { segments, airports } = useMemo(() => splitCorridor(corridor.data), [corridor.data]);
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

  useEffect(() => {
    if (!container.current) return;
    const offline = isOffline();
    const map = new Map({
      container: container.current,
      style: offline ? localStyle() : MAP_STYLE_URL,
      center: MAP_CENTER,
      zoom: MAP_ZOOM,
      attributionControl: { compact: false },
    });
    mapRef.current = map;
    map.addControl(new NavigationControl({ showCompass: false }), "top-right");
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
      map.addSource("airports", { type: "geojson", data: EMPTY });
      map.addSource("entry_exit", { type: "geojson", data: EMPTY });
      for (const c of COLORS) {
        map.addLayer({
          id: `segments-line-${c}`,
          type: "line",
          source: "segments",
          filter: ["==", ["get", "state"], c],
          paint: { "line-color": COLOR_HEX[c], "line-width": WIDTH[c], "line-dasharray": COLOR_DASH[c] },
        });
        map.on("click", `segments-line-${c}`, (e) => {
          const id = e.features?.[0]?.properties?.id;
          if (id) useUi.getState().selectSegment(String(id));
        });
        map.on("mouseenter", `segments-line-${c}`, () => (map.getCanvas().style.cursor = "pointer"));
        map.on("mouseleave", `segments-line-${c}`, () => (map.getCanvas().style.cursor = ""));
      }
      map.addLayer(
        {
          id: "flight-highlight",
          type: "line",
          source: "segments",
          filter: ["in", ["get", "id"], ["literal", []]],
          paint: { "line-color": "#0b5cad", "line-width": 16, "line-opacity": 0.3 },
        },
        "segments-line-green",
      );
      map.addLayer({
        id: "segments-label",
        type: "symbol",
        source: "segments",
        layout: { "symbol-placement": "line", "text-field": ["get", "label"], "text-font": FONT, "text-size": 12 },
        paint: { "text-color": "#1a202c", "text-halo-color": "#fff", "text-halo-width": 2 },
      });
      map.addLayer({
        id: "entry-exit-circle",
        type: "circle",
        source: "entry_exit",
        paint: {
          "circle-radius": 3,
          "circle-color": "#fff",
          "circle-stroke-color": NEUTRAL,
          "circle-stroke-width": 1.5,
        },
      });
      map.addLayer({
        id: "airports-circle",
        type: "circle",
        source: "airports",
        paint: {
          "circle-radius": 6,
          "circle-color": "#2d3748",
          "circle-stroke-color": "#fff",
          "circle-stroke-width": 2,
        },
      });
      map.addLayer({
        id: "airports-label",
        type: "symbol",
        source: "airports",
        layout: {
          "text-field": ["get", "label"],
          "text-font": FONT,
          "text-size": 12,
          "text-offset": [0, 1.2],
          "text-anchor": "top",
          "text-allow-overlap": true,
        },
        paint: { "text-color": "#1a202c", "text-halo-color": "#fff", "text-halo-width": 2 },
      });
      map.addSource("storm_areas", { type: "geojson", data: EMPTY });
      map.addSource("storm_stations", { type: "geojson", data: EMPTY });
      map.addSource("airspace", { type: "geojson", data: EMPTY });
      map.addSource("troutes", { type: "geojson", data: EMPTY });
      map.addSource("traffic_circles", { type: "geojson", data: EMPTY });
      map.addSource("traffic_paths", { type: "geojson", data: EMPTY });
      map.addSource("traffic_points", { type: "geojson", data: EMPTY });
      map.addLayer({ id: "airspace-fill", type: "fill", source: "airspace", paint: { "fill-color": ["match", ["get", "CLASS"], "B", "#1f5fbf", "C", "#8e44ad", "D", "#2a9d8f", "E", "#999999", "#cccccc"], "fill-opacity": 0.12 } }, "segments-line-green");
      map.addLayer({ id: "airspace-line", type: "line", source: "airspace", paint: { "line-color": ["match", ["get", "CLASS"], "B", "#1f5fbf", "C", "#8e44ad", "D", "#2a9d8f", "E", "#777777", "#aaaaaa"], "line-width": 1.5, "line-dasharray": [2, 2] } }, "segments-line-green");
      map.addLayer({ id: "troutes-line", type: "line", source: "troutes", paint: { "line-color": "#6b4e16", "line-width": 2, "line-dasharray": [4, 2] } }, "segments-line-green");
      map.addLayer({ id: "storm-fill", type: "fill", source: "storm_areas", paint: { "fill-color": "#d1006f", "fill-opacity": 0.25, "fill-outline-color": "#7a0040" } }, "segments-line-green");
      map.addLayer({ id: "storm-stations", type: "circle", source: "storm_stations", paint: { "circle-radius": 9, "circle-color": "#d1006f", "circle-opacity": 0.6, "circle-stroke-color": "#7a0040", "circle-stroke-width": 2 } });
      map.addLayer({ id: "traffic-circles", type: "line", source: "traffic_circles", paint: { "line-color": "#444", "line-width": 1, "line-opacity": 0.35 } });
      map.addLayer({ id: "traffic-paths", type: "line", source: "traffic_paths", paint: { "line-color": "#444", "line-width": 2, "line-opacity": 0.6, "line-dasharray": [1, 2] } });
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
    return () => {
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
    set("airports", airports);
    set("entry_exit", entryExit.data ?? EMPTY);
    const coords = allCoords([segments, airports, entryExit.data]);
    if (coords.length > 0) {
      const b = new LngLatBounds(coords[0], coords[0]);
      coords.forEach((c) => b.extend(c));
      map.fitBounds(b, { padding: 60, duration: 0 });
    }
  }, [ready, styleGen, colored, segments, airports, entryExit.data]);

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
    vis(["segments-line-green", "segments-line-yellow", "segments-line-red", "segments-label", "airports-circle", "airports-label"], layers.corridor);
  }, [ready, styleGen, storm, traffic, airspace.data, troutes.data, layers]);

  const failed = corridor.isError || entryExit.isError;
  return (
    <>
      <div ref={container} className="map" data-testid="corridor-map" data-ready={ready} />
      {failed && (
        <div className="map-error" role="status">
          Map layers unavailable
        </div>
      )}
      {selected && (
        <SegmentDetail
          segmentId={selected}
          cycle={cycle.data}
          fetchedAtMs={cycle.dataUpdatedAt}
          onClose={() => select(null)}
          atLabel={atLabel}
        />
      )}
      <LayerPanel cycle={cycleNow.data} aircraft={aircraft} />
      <TrafficBanner />
      {replay && (
        <div className="replay-badge" data-testid="replay-badge">
          {replay}
        </div>
      )}
      <TimeSlider cycle={cycleNow.data} />
      <div className="legend" data-testid="legend" aria-label="Routes">
        <strong>Routes</strong>
        <ul>
          {ROUTES.map((r) => (
            <li key={r}>{r}</li>
          ))}
        </ul>
        <strong>Segments</strong>
        <SegmentList ids={ids} cycle={cycle.data} />
        <div className="legend-note">
          {COLORS.map((c) => COLOR_LABEL[c]).join(" / ")}: solid / dashed / dotted. No status = red NO DATA.
        </div>
        <div className="legend-note">STX: borrows KLAL/KGIF/KBOW</div>
        <div className="legend-note">
          <SourcesInUse statuses={cycle.data?.statuses} />
        </div>
      </div>
    </>
  );
}
