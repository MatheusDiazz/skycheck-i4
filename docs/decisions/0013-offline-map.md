# 0013: Offline-safe map

Status: accepted (M10, front end)

## Context
The demo may run on venue Wi-Fi or none. The default basemap is OpenFreeMap "liberty", which loads its style JSON, vector tiles, glyphs and sprites from `tiles.openfreemap.org`. The corridor, airspace, storm and traffic overlays all come from our own API, so only the basemap needs the internet.

## Decision
- `apps/web/src/components/CorridorMap.tsx` uses a **local style** (`localStyle()`: flat background, glyphs from `/fonts/{fontstack}/{range}.pbf`) when:
  - `VITE_OFFLINE=1` at build time, or `?offline=1` in the URL: the browser never contacts a tile server; or
  - the remote style errors, or has not loaded within 3 s (`STYLE_TIMEOUT_MS`): it swaps to the local style with `map.setStyle`.
- All overlays are (re)installed on every `style.load`, and data is re-pushed (`styleGen`), so corridor colors, labels, traffic and storm layers look the same on either basemap.
- Glyphs for "Noto Sans Regular" range 0-255 are bundled in `apps/web/public/fonts/` (copied from OpenFreeMap, OFL font). Overlay icons are drawn on a canvas; no sprites are used.
- Other browser calls go only to same-origin `/api/*`. There are no CDN fonts or scripts.

## Consequences
- Offline, the basemap is a plain background (no roads or coastline); the corridor and airports still show.
- If the remote style loads but its tiles later fail, the basemap stays blank while overlays keep working.
- Guarded by `apps/web/e2e/m10.spec.ts` (all non-localhost requests aborted; `?offline=1` makes zero external requests).
