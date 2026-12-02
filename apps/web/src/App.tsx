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
import { TrafficBanner } from "./components/TrafficBanner";
import { AccuracyTab } from "./components/AccuracyTab";
import { FeedHealth } from "./components/FeedHealth";
import { useFreshness } from "./hooks/useFreshness";
import { useEffect, useRef } from "react";

export function App() {
  const flights = useFlights();
  const cycle = useCycle();
  const selectedId = useUi((s) => s.selectedFlight);
  const select = useUi((s) => s.selectFlight);
  const view = useUi((s) => s.view);
  const setView = useUi((s) => s.setView);
  const lost = cycle.lost || flights.lost;
  const selected = flights.data?.find((d) => d.flight.id === selectedId);
  const { chips } = useFreshness();
  const feedsRed = chips.filter((c) => c.red).length;
  const feedHeading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if (view === "feeds") feedHeading.current?.focus();
  }, [view]);
  return (
    <div className="app">
      <PrototypeBanner />
      <TopBar>
        <nav className="view-tabs" role="tablist" aria-label="Screens">
          <button type="button" role="tab" className="nav-tab" aria-selected={view === "monitor"} data-testid="tab-monitor" onClick={() => setView("monitor")}>
            Monitor
          </button>
          <button type="button" role="tab" className="nav-tab" aria-selected={view === "accuracy"} data-testid="tab-accuracy" onClick={() => setView("accuracy")}>
            Accuracy
          </button>
          <button type="button" role="tab" className="nav-tab" aria-selected={view === "feeds"} data-testid="tab-feeds" onClick={() => setView("feeds")}>
            Feed health
            {feedsRed > 0 && (
              <span className="tab-count nav-count">
                {feedsRed}
                <span className="sr-only"> need attention</span>
              </span>
            )}
          </button>
        </nav>
      </TopBar>
      {lost && (
        <div className="conn-lost" role="alert" data-testid="connection-lost">
          {LOST_MESSAGE}
        </div>
      )}
      {view === "accuracy" && (
        <main className="main main-accuracy">
          <AccuracyTab />
        </main>
      )}
      {view === "feeds" && (
        <main className="main main-accuracy">
          <FeedHealth ref={feedHeading} chips={chips} onBack={() => setView("monitor")} />
        </main>
      )}
      {/* The monitor stays mounted while another tab is open: map position and selection survive. */}
      <main className="main" hidden={view !== "monitor"} data-testid="monitor">
        <section className="map-pane" aria-label="Corridor map">
          {/* Alerts get their own strip above the map, so a long list never covers the segment detail. */}
          <TrafficBanner />
          <div className="map-stage">
            <CorridorMap />
          </div>
        </section>
        <aside className="side-pane" aria-label="Flights and decisions">
          <div className={`side-queue${selected ? " compact" : ""}`} data-testid="side-queue">
            <FlightQueue flights={flights.data} error={flights.isError} lost={flights.lost} />
          </div>
          <div className="side-main" data-testid="side-main">
            {selected && (
              <FlightPanel detail={selected} lost={flights.lost} facts={cycle.data?.facts ?? []} onClose={() => select(null)} />
            )}
            <PirepPanel pireps={cycle.data?.pireps} />
            <LogTabs />
          </div>
        </aside>
      </main>
      <Footer />
    </div>
  );
}
