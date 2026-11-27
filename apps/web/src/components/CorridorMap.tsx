import { useEffect, useMemo, useRef, useState } from "react";
import { LngLatBounds, Map, NavigationControl, type GeoJSONSource } from "maplibre-gl";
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

/**
 * OpenFreeMap "liberty": no API key. Style MIT; data (c) OpenStreetMap
 * contributors (ODbL), schema by OpenMapTiles. Attribution comes in the style.
 */
export const MAP_STYLE_URL = "https://tiles.openfreemap.org/styles/liberty";
/** [lng, lat]: central Florida, about 28.2 N, 81.6 W. */
export const MAP_CENTER: [number, number] = [-81.6, 28.2];
export const MAP_ZOOM = 8;

const NEUTRAL = "#4a5568"; // airport and entry/exit outlines only, never a segment status
const COLORS: Color[] = ["green", "yellow", "red"];
const WIDTH: Record<Color, number> = { green: 4, yellow: 5, red: 7 };
const FONT = ["Noto Sans Regular"];
const EMPTY: GeoJSON.FeatureCollection = { type: "FeatureCollection", features: [] };

export function CorridorMap() {
  const container = useRef<HTMLDivElement>(null);
  const mapRef = useRef<Map | null>(null);
  const [ready, setReady] = useState(false);
  const corridor = useLayer("corridor");
  const entryExit = useLayer("entry_exit");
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
    const map = new Map({
      container: container.current,
      style: MAP_STYLE_URL,
      center: MAP_CENTER,
      zoom: MAP_ZOOM,
      attributionControl: { compact: false },
    });
    mapRef.current = map;
    map.addControl(new NavigationControl({ showCompass: false }), "top-right");
    map.on("load", () => {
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
      setReady(true);
    });
    return () => {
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
  }, [ready, colored, segments, airports, entryExit.data]);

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
  }, [ready, flightSegs, segments]);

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
      </div>
    </>
  );
}
