import { allCoords, segmentIds, splitCorridor } from "./corridorGeo";

const fc: GeoJSON.FeatureCollection = {
  type: "FeatureCollection",
  features: [
    { type: "Feature", properties: { id: "LAL-TPA" }, geometry: { type: "LineString", coordinates: [[-82, 28], [-82.5, 27.9]] } },
    { type: "Feature", properties: { ident: "STX" }, geometry: { type: "Point", coordinates: [-81.8, 28.1] } },
    { type: "Feature", properties: { ident: "TPA" }, geometry: { type: "Point", coordinates: [-82.5, 27.9] } },
  ],
};

describe("corridorGeo", () => {
  it("splits segments and airports and flags SunTrax as borrowing", () => {
    const { segments, airports } = splitCorridor(fc);
    expect(segments.features).toHaveLength(1);
    expect(airports.features.map((f) => f.properties?.label)).toEqual([
      "STX (borrows KLAL/KGIF/KBOW)",
      "TPA",
    ]);
  });
  it("lists segment ids and coordinates, and tolerates undefined", () => {
    expect(segmentIds(fc)).toEqual(["LAL-TPA"]);
    expect(allCoords([fc])).toHaveLength(4);
    expect(segmentIds(undefined)).toEqual([]);
  });
});
