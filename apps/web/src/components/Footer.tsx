import { useCycle } from "../hooks/useCycle";
import { trafficAttribution } from "../lib/traffic";

export function Footer() {
  const { data } = useCycle();
  const a = trafficAttribution(data?.traffic_label, data?.source === "replay");
  return (
    <footer className="footer">
      {a.opensky && <span>Traffic: OpenSky Network</span>}
      {a.adsblol && <span data-testid="adsblol-attribution"> · &copy; adsb.lol contributors, ODbL</span>}
      <span> · Map: &copy; OpenFreeMap / OpenStreetMap contributors</span>
    </footer>
  );
}
