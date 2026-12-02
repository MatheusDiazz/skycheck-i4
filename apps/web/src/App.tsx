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
import { ReplayBadge } from "./components/ReplayControls";
import { AccuracyTab } from "./components/AccuracyTab";

export function App() {
  const flights = useFlights();
  const cycle = useCycle();
  const selectedId = useUi((s) => s.selectedFlight);
  const select = useUi((s) => s.selectFlight);
  const view = useUi((s) => s.view);
  const setView = useUi((s) => s.setView);
  const lost = cycle.lost || flights.lost;
  const selected = flights.data?.find((d) => d.flight.id === selectedId);
  return (
    <div className="app">
      <PrototypeBanner />
      <ReplayBadge />
      <TopBar />
      {lost && (
        <div className="conn-lost" role="alert" data-testid="connection-lost">
          {LOST_MESSAGE}
        </div>
      )}
      <nav className="view-tabs" role="tablist" aria-label="Screens">
        <button type="button" role="tab" aria-selected={view === "monitor"} data-testid="tab-monitor" onClick={() => setView("monitor")}>
          Monitor
        </button>
        <button type="button" role="tab" aria-selected={view === "accuracy"} data-testid="tab-accuracy" onClick={() => setView("accuracy")}>
          Accuracy
        </button>
      </nav>
      {view === "accuracy" ? (
        <main className="main main-accuracy">
          <AccuracyTab />
        </main>
      ) : (
      <main className="main">
        <section className="map-pane" aria-label="Corridor map">
          <CorridorMap />
        </section>
        <aside className="side-pane" aria-label="Flights and decisions">
          <div className={`side-queue${selected ? " compact" : ""}`} data-testid="side-queue">
            <FlightQueue flights={flights.data} error={flights.isError} lost={flights.lost} />
          </div>
          <div className="side-main" data-testid="side-main">
            {selected && (
              <FlightPanel detail={selected} lost={flights.lost} facts={cycle.data?.facts ?? []} onClose={() => select(null)} />
            )}
            {!!cycle.data?.pireps?.length && <PirepPanel pireps={cycle.data.pireps} />}
            <LogTabs flightId={selected?.flight.id ?? null} />
          </div>
        </aside>
      </main>
      )}
      <Footer />
    </div>
  );
}
