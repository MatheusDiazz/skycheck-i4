import { useEffect, useRef } from "react";
import { Map, NavigationControl } from "maplibre-gl";

/**
 * OpenFreeMap "liberty": no API key. Style MIT; data (c) OpenStreetMap
 * contributors (ODbL), schema by OpenMapTiles. Attribution comes in the style.
 */
export const MAP_STYLE_URL = "https://tiles.openfreemap.org/styles/liberty";
/** [lng, lat]: central Florida, about 28.2 N, 81.6 W. */
export const MAP_CENTER: [number, number] = [-81.6, 28.2];
export const MAP_ZOOM = 8;

export function CorridorMap() {
  const container = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!container.current) return;
    const map = new Map({
      container: container.current,
      style: MAP_STYLE_URL,
      center: MAP_CENTER,
      zoom: MAP_ZOOM,
      attributionControl: { compact: false },
    });
    map.addControl(new NavigationControl({ showCompass: false }), "top-right");
    return () => map.remove();
  }, []);

  return <div ref={container} className="map" data-testid="corridor-map" />;
}
