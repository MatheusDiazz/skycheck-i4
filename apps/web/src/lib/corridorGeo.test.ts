import { allCoords, offRouteStations, segmentIds, splitCorridor } from "./corridorGeo";

const pt = (props: Record<string, unknown>, lon: number, lat: number): GeoJSON.Feature => ({
  type: "Feature",
  properties: props,
  geometry: { type: "Point", coordinates: [lon, lat] },
});

const fc: GeoJSON.FeatureCollection = {
  type: "FeatureCollection",
  features: [
    { type: "Feature", properties: { id: "LAL-TPA", a: "LAL", b: "TPA" }, geometry: { type: "LineString", coordinates: [[-82, 28], [-82.5, 27.9]] } },
    { type: "Feature", properties: { id: "LAL-STX", a: "LAL", b: "STX" }, geometry: { type: "LineString", coordinates: [[-82, 28], [-81.8, 28.1]] } },
    pt({ ident: "TPA", stations: ["KTPA"] }, -82.5, 27.9),
    pt({ ident: "LAL", stations: ["KLAL"] }, -82, 28),
    pt({ ident: "STX", approx: true, stations: ["KLAL", "KGIF", "KBOW"] }, -81.8, 28.1),
    pt({ ident: "GIF", stations: ["KGIF"] }, -81.75, 28.06),
    pt({ ident: "BOW", stations: ["KBOW"] }, -81.78, 27.94),
  ],
};

describe("corridorGeo", () => {
  it("keeps every waypoint in airports (storm-cell positions) with short ident labels", () => {
    const { segments, airports } = splitCorridor(fc);
    expect(segments.features).toHaveLength(2);
    expect(airports.features.map((f) => f.properties?.label)).toEqual(["TPA", "LAL", "STX", "GIF", "BOW"]);
  });

  it("makes route nodes only from segment endpoints and flags SunTrax as approximate", () => {
    const { routeNodes } = splitCorridor(fc);
    expect(routeNodes.features.map((f) => f.properties?.ident)).toEqual(["TPA", "LAL", "STX"]);
    expect(routeNodes.features.find((f) => f.properties?.ident === "STX")?.properties?.approx).toBe(true);
  });

  it("turns off-route waypoints into station points and keeps only assigned ones", () => {
    const { stationPoints } = splitCorridor(fc);
    expect(stationPoints.features.map((f) => f.properties?.icao)).toEqual(["KGIF", "KBOW"]);
    expect(offRouteStations(stationPoints, ["KLAL", "KGIF", "KBOW"])).toEqual(["KGIF", "KBOW"]);
    expect(offRouteStations(stationPoints, ["KLAL", "KTPA"])).toEqual([]);
  });

  it("lists segment ids and coordinates, and tolerates undefined", () => {
    expect(segmentIds(fc)).toEqual(["LAL-TPA", "LAL-STX"]);
    expect(allCoords([fc])).toHaveLength(9);
    expect(segmentIds(undefined)).toEqual([]);
    expect(splitCorridor(undefined).stationPoints.features).toEqual([]);
  });
});
