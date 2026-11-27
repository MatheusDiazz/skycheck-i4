import { PrototypeBanner } from "./components/PrototypeBanner";
import { TopBar } from "./components/TopBar";
import { CorridorMap } from "./components/CorridorMap";
import { Footer } from "./components/Footer";
import { FlightQueue } from "./components/FlightQueue";
import { FlightPanel } from "./components/FlightPanel";
import { PirepPanel } from "./components/PirepList";
import { LogTabs } from "./components/LogTabs";
import { useFlights } from "./hooks/useFlights";
import { useCycle } from "./hooks/useCycle";
import { LOST_MESSAGE } from "./lib/liveness";
import { useUi } from "./store/ui";

export function App() {
  const flights = useFlights();
  const cycle = useCycle();
  const selectedId = useUi((s) => s.selectedFlight);
  const select = useUi((s) => s.selectFlight);
  const lost = cycle.lost || flights.lost;
  const selected = flights.data?.find((d) => d.flight.id === selectedId);
  return (
    <div className="app">
      <PrototypeBanner />
      <TopBar />
      {lost && (
        <div className="conn-lost" role="alert" data-testid="connection-lost">
          {LOST_MESSAGE}
        </div>
      )}
      <main className="main">
        <section className="map-pane" aria-label="Corridor map">
          <CorridorMap />
        </section>
        <aside className="side-pane" aria-label="Flights and decisions">
          <FlightQueue flights={flights.data} error={flights.isError} lost={flights.lost} />
          {selected && (
            <FlightPanel detail={selected} lost={flights.lost}facts={cycle.data?.facts ?? []} onClose={() => select(null)} />
          )}
          <PirepPanel pireps={cycle.data?.pireps} />
          <LogTabs />
        </aside>
      </main>
      <Footer />
    </div>
  );
}
