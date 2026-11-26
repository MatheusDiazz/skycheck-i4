import { PrototypeBanner } from "./components/PrototypeBanner";
import { TopBar } from "./components/TopBar";
import { CorridorMap } from "./components/CorridorMap";
import { Footer } from "./components/Footer";

export function App() {
  return (
    <div className="app">
      <PrototypeBanner />
      <TopBar />
      <main className="main">
        <section className="map-pane" aria-label="Corridor map">
          <CorridorMap />
        </section>
        <aside className="side-pane" aria-label="Flights and decisions" />
      </main>
      <Footer />
    </div>
  );
}
