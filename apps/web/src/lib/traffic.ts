import type { CycleResult, Flight, PredictedPoint, TrackPoint, TrafficTrack } from "../api";

type FC = GeoJSON.FeatureCollection;
type LngLat = [number, number];

/** Bearing in degrees clockwise from north, from the last two observed positions. Null with fewer than two or no movement. */
export function headingDeg(positions: Pick<TrackPoint, "lat" | "lon">[]): number | null {
  if (positions.length < 2) return null;
  const a = positions[positions.length - 2]!;
  const b = positions[positions.length - 1]!;
  if (a.lat === b.lat && a.lon === b.lon) return null;
  const p1 = (a.lat * Math.PI) / 180;
  const p2 = (b.lat * Math.PI) / 180;
  const dl = ((b.lon - a.lon) * Math.PI) / 180;
  const y = Math.sin(dl) * Math.cos(p2);
  const x = Math.cos(p1) * Math.sin(p2) - Math.sin(p1) * Math.cos(p2) * Math.cos(dl);
  return ((((Math.atan2(y, x) * 180) / Math.PI) % 360) + 360) % 360;
}

/** The traffic prediction exists only for the Now slider position (ADR 0001): no invented positions later. */
export const predictionOnlyAtNow = (horizonMin: number): boolean => horizonMin !== 0;
export const PREDICTION_NOTICE = "Traffic prediction only at Now";

export interface Aircraft {
  key: string;
  icao24: string;
  callsign: string;
  sim: boolean;
  lat: number;
  lon: number;
  alt_ft: number | null;
  heading: number | null;
  predicted: PredictedPoint[];
  source: string;
}

export function lastPosition(t: TrafficTrack): TrackPoint | null {
  return t.positions.length ? t.positions[t.positions.length - 1]! : null;
}

/** Aircraft from the feed at Now. At later horizons none: SIM taxis then come from the schedule (simAircraft). */
export function aircraftFromTracks(tracks: TrafficTrack[] | undefined, horizonMin: number): Aircraft[] {
  if (predictionOnlyAtNow(horizonMin)) return [];
  const out: Aircraft[] = [];
  for (const t of tracks ?? []) {
    const p = lastPosition(t);
    if (!p) continue;
    out.push({
      key: t.icao24,
      icao24: t.icao24,
      callsign: t.callsign ?? t.icao24,
      sim: t.sim,
      lat: p.lat,
      lon: p.lon,
      alt_ft: p.alt_ft,
      heading: headingDeg(t.positions),
      predicted: t.sim ? [] : (t.predicted ?? []),
      source: t.source,
    });
  }
  return out;
}

interface Seg {
  id: string;
  coords: LngLat[];
}

function lineLength(c: LngLat[]): number {
  let n = 0;
  for (let i = 1; i < c.length; i++) n += Math.hypot(c[i]![0] - c[i - 1]![0], c[i]![1] - c[i - 1]![1]);
  return n;
}

/** Point at fraction f (0..1) along a polyline (planar interpolation: segments are short). */
export function pointAlong(c: LngLat[], f: number): { pos: LngLat; heading: number } | null {
  if (c.length < 2) return null;
  let want = Math.min(1, Math.max(0, f)) * lineLength(c);
  for (let i = 1; i < c.length; i++) {
    const a = c[i - 1]!;
    const b = c[i]!;
    const len = Math.hypot(b[0] - a[0], b[1] - a[1]);
    if (want <= len || i === c.length - 1) {
      const u = len === 0 ? 0 : Math.min(1, want / len);
      const heading = headingDeg([
        { lon: a[0], lat: a[1] },
        { lon: b[0], lat: b[1] },
      ]);
      return { pos: [a[0] + (b[0] - a[0]) * u, a[1] + (b[1] - a[1]) * u], heading: heading ?? 0 };
    }
    want -= len;
  }
  return null;
}

const near = (a: LngLat, b: LngLat) => Math.hypot(a[0] - b[0], a[1] - b[1]) < 1e-6;

/**
 * Orient each timed segment in flight order. Segment i starts where i-1 ended. The first one
 * starts at the end that is not shared with segment 2 (or at the origin ident for a single segment).
 */
export function orientedSegments(flight: Flight, segments: FC | undefined): (Seg | null)[] {
  const byId = new Map<string, LngLat[]>();
  for (const f of segments?.features ?? [])
    if (f.geometry.type === "LineString") byId.set(String(f.properties?.id), f.geometry.coordinates as LngLat[]);
  const res: (Seg | null)[] = [];
  let cursor: LngLat | null = null;
  flight.timings.forEach((t, i) => {
    const raw = byId.get(t.segment_id);
    if (!raw || raw.length < 2) {
      res.push(null);
      cursor = null;
      return;
    }
    let coords = raw;
    const first = raw[0]!;
    const last = raw[raw.length - 1]!;
    if (cursor) {
      if (near(cursor, last) && !near(cursor, first)) coords = [...raw].reverse();
    } else {
      const nextRaw = flight.timings[i + 1] ? byId.get(flight.timings[i + 1]!.segment_id) : undefined;
      const ends: LngLat[] = nextRaw && nextRaw.length > 1 ? [nextRaw[0]!, nextRaw[nextRaw.length - 1]!] : [];
      const lastShared = ends.some((e) => near(e, last));
      const firstShared = ends.some((e) => near(e, first));
      if (firstShared && !lastShared) coords = [...raw].reverse();
      else if (!lastShared && !firstShared && t.segment_id.split("-")[1] === flight.origin) coords = [...raw].reverse();
    }
    res.push({ id: t.segment_id, coords });
    cursor = coords[coords.length - 1]!;
  });
  return res;
}

/** Scheduled position of a SIM flight at `atMs`, interpolated along its route segments between enter_at and exit_at. */
export function simPosition(flight: Flight, segments: FC | undefined, atMs: number): Aircraft | null {
  const oriented = orientedSegments(flight, segments);
  for (let i = 0; i < flight.timings.length; i++) {
    const t = flight.timings[i]!;
    const s = oriented[i];
    const a = Date.parse(t.enter_at);
    const b = Date.parse(t.exit_at);
    if (!s || atMs < a || atMs > b) continue;
    const p = pointAlong(s.coords, b === a ? 0 : (atMs - a) / (b - a));
    if (!p) return null;
    return {
      key: flight.id,
      icao24: flight.id,
      callsign: flight.id,
      sim: true,
      lat: p.pos[1],
      lon: p.pos[0],
      alt_ft: flight.cruise_alt_ft,
      heading: p.heading,
      predicted: [],
      source: "SIM schedule",
    };
  }
  return null;
}

export function simAircraft(flights: Flight[], segments: FC | undefined, atMs: number): Aircraft[] {
  return flights.flatMap((f) => {
    const a = simPosition(f, segments, atMs);
    return a ? [a] : [];
  });
}

/** Aircraft for the slider position. SIM flights always come from their schedule; real ones only at Now. */
export function visibleAircraft(
  cycle: CycleResult | undefined,
  flights: Flight[],
  segments: FC | undefined,
  horizonMin: number,
  nowMs: number,
): Aircraft[] {
  const base = cycle?.valid_at ? Date.parse(cycle.valid_at) : nowMs;
  const real = aircraftFromTracks(cycle?.traffic, horizonMin);
  const have = new Set(real.map((r) => r.key));
  const sims = simAircraft(flights, segments, base + horizonMin * 60_000).filter((s) => !have.has(s.key));
  return [...real, ...sims];
}

/** Polygon approximating a circle of `radiusMi` around a point (for uncertainty circles). */
export function circlePolygon(lon: number, lat: number, radiusMi: number, steps = 32): GeoJSON.Polygon {
  const dLat = radiusMi / 69;
  const dLon = radiusMi / (69 * Math.cos((lat * Math.PI) / 180));
  const ring: LngLat[] = [];
  for (let i = 0; i <= steps; i++) {
    const a = (2 * Math.PI * i) / steps;
    ring.push([lon + dLon * Math.cos(a), lat + dLat * Math.sin(a)]);
  }
  return { type: "Polygon", coordinates: [ring] };
}

export function trafficGeoJson(aircraft: Aircraft[]): { points: FC; paths: FC; circles: FC } {
  const points: GeoJSON.Feature[] = [];
  const paths: GeoJSON.Feature[] = [];
  const circles: GeoJSON.Feature[] = [];
  for (const a of aircraft) {
    points.push({
      type: "Feature",
      properties: {
        key: a.key,
        sim: a.sim,
        heading: a.heading ?? 0,
        label: `${a.sim ? "SIM " : ""}${a.callsign}${a.alt_ft == null ? "" : ` ${Math.round(a.alt_ft)} ft`}`,
      },
      geometry: { type: "Point", coordinates: [a.lon, a.lat] },
    });
    if (a.predicted.length) {
      paths.push({
        type: "Feature",
        properties: { key: a.key },
        geometry: { type: "LineString", coordinates: [[a.lon, a.lat], ...a.predicted.map((p) => [p.lon, p.lat])] },
      });
      for (const p of a.predicted)
        circles.push({ type: "Feature", properties: { key: a.key }, geometry: circlePolygon(p.lon, p.lat, p.radius_mi) });
    }
  }
  const fc = (features: GeoJSON.Feature[]): FC => ({ type: "FeatureCollection", features });
  return { points: fc(points), paths: fc(paths), circles: fc(circles) };
}

/** Footer credits: adsb.lol when the traffic label names it (or replaying); OpenSky always. */
export function trafficAttribution(
  label: string | null | undefined,
  replaying: boolean,
): { opensky: boolean; adsblol: boolean } {
  return { opensky: true, adsblol: replaying || /adsb\.lol/i.test(label ?? "") };
}

/** Storm cells: thunderstorm CWA / G-AIRMET polygons and METAR stations reporting TS (position by icao, when known). */
export function stormGeoJson(
  cycle: CycleResult | undefined,
  stationPos: Record<string, LngLat>,
): { areas: FC; stations: FC; tsStations: string[] } {
  const areas: GeoJSON.Feature[] = [];
  for (const h of cycle?.hazards ?? []) {
    if (!/ts|thunder|convect/i.test(h.hazard)) continue;
    areas.push({
      type: "Feature",
      properties: { hazard: h.hazard, feed: h.feed },
      geometry: h.geometry as unknown as GeoJSON.Geometry,
    });
  }
  const stations: GeoJSON.Feature[] = [];
  const tsStations: string[] = [];
  for (const s of cycle?.stations ?? []) {
    if (s.missing || !(s.present_weather ?? []).some((w) => w.includes("TS"))) continue;
    tsStations.push(s.icao);
    const pos = stationPos[s.icao];
    if (pos)
      stations.push({ type: "Feature", properties: { icao: s.icao, label: `${s.icao} TS` }, geometry: { type: "Point", coordinates: pos } });
  }
  return {
    areas: { type: "FeatureCollection", features: areas },
    stations: { type: "FeatureCollection", features: stations },
    tsStations,
  };
}
