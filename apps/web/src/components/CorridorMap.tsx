import { useEffect, useMemo, useRef, useState } from "react";
import { LngLatBounds, Map, NavigationControl, type GeoJSONSource } from "maplibre-gl";
import { useLayer } from "../hooks/useLayer";
import { allCoords, segmentIds, splitCorridor, ROUTES } from "../lib/corridorGeo";

/**
 * OpenFreeMap "liberty": no API key. Style MIT; data (c) OpenStreetMap
 * contributors (ODbL), schema by OpenMapTiles. Attribution comes in the style.
 */
export const MAP_STYLE_URL = "https://tiles.openfreemap.org/styles/liberty";
/** [lng, lat]: central Florida, about 28.2 N, 81.6 W. */
export const MAP_CENTER: [number, number] = [-81.6, 28.2];
export const MAP_ZOOM = 8;

const NEUTRAL = "#4a5568"; // no go/no-go color until a status exists (M2)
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
      map.addLayer({
        id: "segments-line",
        type: "line",
        source: "segments",
        paint: { "line-color": NEUTRAL, "line-width": 4 },
      });
      map.addLayer({
        id: "segments-label",
        type: "symbol",
        source: "segments",
        layout: { "symbol-placement": "line", "text-field": ["get", "id"], "text-font": FONT, "text-size": 12 },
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
    set("segments", segments);
    set("airports", airports);
    set("entry_exit", entryExit.data ?? EMPTY);
    const coords = allCoords([segments, airports, entryExit.data]);
    if (coords.length > 0) {
      const b = new LngLatBounds(coords[0], coords[0]);
      coords.forEach((c) => b.extend(c));
      map.fitBounds(b, { padding: 60, duration: 0 });
    }
  }, [ready, segments, airports, entryExit.data]);

  const failed = corridor.isError || entryExit.isError;
  return (
    <>
      <div ref={container} className="map" data-testid="corridor-map" data-ready={ready} />
      <ul hidden data-testid="segment-list">
        {ids.map((id) => (
          <li key={id}>{id}</li>
        ))}
      </ul>
      {failed && (
        <div className="map-error" role="status">
          Map layers unavailable
        </div>
      )}
      <div className="legend" data-testid="legend" aria-label="Routes">
        <strong>Routes</strong>
        <ul>
          {ROUTES.map((r) => (
            <li key={r}>{r}</li>
          ))}
        </ul>
        <div className="legend-note">Segment color arrives with weather status. Gray = no status.</div>
        <div className="legend-note">STX: borrows KLAL/KGIF/KBOW</div>
      </div>
    </>
  );
}
