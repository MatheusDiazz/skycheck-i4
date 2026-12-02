export const ROUTES = ["ORL-TPA", "ORL-SPC", "ORL-STX", "TPA-STX"] as const;

/** SunTrax has no station of its own (AGENTS.md section 4): the flag is always shown. */
export const BORROWS: Record<string, string> = { STX: "borrows KLAL/KGIF/KBOW" };

type FC = GeoJSON.FeatureCollection;
type Feat = GeoJSON.Feature;

const fcOf = (features: Feat[]): FC => ({ type: "FeatureCollection", features });

/** Both idents of a segment: properties a/b, else the id "LAL-TPA" split. */
function endsOf(f: Feat): [string, string] {
  const p = f.properties ?? {};
  const [fa, fb] = String(p.id ?? "").split("-");
  return [String(p.a ?? fa ?? ""), String(p.b ?? fb ?? "")];
}

/**
 * The corridor layer holds segment LineStrings (properties.id) and waypoint Points
 * (properties.ident, name, approx, stations).
 * - `airports`: every waypoint (station positions for storm cells, map bounds).
 * - `routeNodes`: only waypoints that end a segment, labelled by their short ident.
 * - `stationPoints`: the other waypoints (GIF, BOW, ORL), one point per weather station.
 */
export function splitCorridor(fc: FC | undefined): { segments: FC; airports: FC; routeNodes: FC; stationPoints: FC } {
  const feats = fc?.features ?? [];
  const segments = feats.filter((f) => f.geometry.type === "LineString" && f.properties?.id);
  const endpoints = new Set(segments.flatMap(endsOf));
  const airports: Feat[] = feats
    .filter((f) => f.geometry.type === "Point" && f.properties?.ident)
    .map((f) => ({
      ...f,
      properties: { ...f.properties, label: String(f.properties?.ident), approx: Boolean(f.properties?.approx) },
    }));
  const routeNodes = airports.filter((f) => endpoints.has(String(f.properties?.ident)));
  const stationPoints = airports
    .filter((f) => !endpoints.has(String(f.properties?.ident)))
    .flatMap((f) => {
      const stations = Array.isArray(f.properties?.stations) ? (f.properties?.stations as unknown[]) : [];
      return stations.map((icao) => ({ ...f, properties: { icao: String(icao), ident: String(f.properties?.ident) } }));
    });
  return { segments: fcOf(segments), airports: fcOf(airports), routeNodes: fcOf(routeNodes), stationPoints: fcOf(stationPoints) };
}

/** The assigned stations that have an off-route location on the map (KGIF, KBOW, KORL…). */
export function offRouteStations(stationPoints: FC, assigned: string[]): string[] {
  const located = new Set(stationPoints.features.map((f) => String(f.properties?.icao)));
  return assigned.filter((icao) => located.has(icao));
}

export function segmentIds(fc: FC | undefined): string[] {
  return splitCorridor(fc).segments.features.map((f) => String(f.properties?.id));
}

export function allCoords(fcs: (FC | undefined)[]): [number, number][] {
  const out: [number, number][] = [];
  for (const fc of fcs)
    for (const f of fc?.features ?? []) {
      const g = f.geometry;
      if (g.type === "LineString") out.push(...(g.coordinates as [number, number][]));
      else if (g.type === "Point") out.push(g.coordinates as [number, number]);
    }
  return out;
}
