export const PROTOTYPE_BANNER_TEXT =
  "Prototype. Not for real flight decisions. Air taxi flights are simulated (SIM).";

/** Fixed on every route. Deliberately has no close control. */
export function PrototypeBanner() {
  return (
    <div className="banner" role="alert" data-testid="prototype-banner">
      {PROTOTYPE_BANNER_TEXT}
    </div>
  );
}
