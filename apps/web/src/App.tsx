import { PrototypeBanner } from "./components/PrototypeBanner";
import { TopBar } from "./components/TopBar";
import { CorridorMap } from "./components/CorridorMap";
import { Footer } from "./components/Footer";
import { FlightQueue } from "./components/FlightQueue";
import { FlightPanel } from "./components/FlightPanel";
import { useFlights } from "./hooks/useFlights";
import { useCycle } from "./hooks/useCycle";
import { useUi } from "./store/ui";

export function App() {
  const flights = useFlights();
  const cycle = useCycle();
  const selectedId = useUi((s) => s.selectedFlight);
  const select = useUi((s) => s.selectFlight);
  const selected = flights.data?.find((d) => d.flight.id === selectedId);
  return (
    <div className="app">
      <PrototypeBanner />
      <TopBar />
      <main className="main">
        <section className="map-pane" aria-label="Corridor map">
          <CorridorMap />
        </section>
        <aside className="side-pane" aria-label="Flights and decisions">
          <FlightQueue flights={flights.data} error={flights.isError} />
          {selected && (
            <FlightPanel detail={selected} facts={cycle.data?.facts ?? []} onClose={() => select(null)} />
          )}
        </aside>
      </main>
      <Footer />
    </div>
  );
}
