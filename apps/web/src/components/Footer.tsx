import { useCycle } from "../hooks/useCycle";

export function Footer() {
  const { data } = useCycle();
  // The 2026-06-18 replay's traffic comes from adsb.lol (ODbL); keep the credit whenever replaying.
  const replaying = data?.source === "replay";
  return (
    <footer className="footer">
      <span>Traffic: OpenSky Network</span>
      {replaying && <span data-testid="adsblol-attribution"> · &copy; adsb.lol contributors, ODbL</span>}
      <span> · Map: &copy; OpenFreeMap / OpenStreetMap contributors</span>
    </footer>
  );
}
