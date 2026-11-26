export const ROUTES = ["ORL-TPA", "ORL-SPC", "ORL-STX", "TPA-STX"] as const;

/** SunTrax has no station of its own (AGENTS.md section 4): the flag is always shown. */
export const BORROWS: Record<string, string> = { STX: "borrows KLAL/KGIF/KBOW" };

type FC = GeoJSON.FeatureCollection;

/**
 * The corridor layer holds segment LineStrings (properties.id) and airport
 * Points (properties.ident).
 */
export function splitCorridor(fc: FC | undefined): { segments: FC; airports: FC } {
  const feats = fc?.features ?? [];
  const segments = feats.filter((f) => f.geometry.type === "LineString" && f.properties?.id);
  const airports = feats
    .filter((f) => f.geometry.type === "Point" && f.properties?.ident)
    .map((f) => {
      const ident = String(f.properties?.ident);
      const note = BORROWS[ident];
      return { ...f, properties: { ...f.properties, label: note ? `${ident} (${note})` : ident } };
    });
  return {
    segments: { type: "FeatureCollection", features: segments },
    airports: { type: "FeatureCollection", features: airports },
  };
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
