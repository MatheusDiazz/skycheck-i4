import { useEffect, useRef } from "react";

export const PROTOTYPE_BANNER_TEXT =
  "Prototype. Not for real flight decisions. Air taxi flights are simulated (SIM).";

/** Fixed on every route. Deliberately has no close control. */
export function PrototypeBanner() {
  const ref = useRef<HTMLDivElement>(null);
  // Publishes the banner's height (--banner-h) so other sticky headers can sit just below it.
  useEffect(() => {
    const el = ref.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const root = document.documentElement;
    const ro = new ResizeObserver(() => root.style.setProperty("--banner-h", `${el.offsetHeight}px`));
    ro.observe(el);
    return () => ro.disconnect();
  }, []);
  return (
    <div ref={ref} className="banner" role="alert" data-testid="prototype-banner">
      {PROTOTYPE_BANNER_TEXT}
    </div>
  );
}
