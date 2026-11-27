import { render, screen } from "@testing-library/react";
import { ThresholdSource } from "./ThresholdSource";

describe("ThresholdSource", () => {
  it("renders an UNCONFIRMED badge with a tooltip", () => {
    render(<ThresholdSource source="FAA VFR/MVFR – CONFIRM" />);
    const el = screen.getByTestId("threshold-source");
    expect(el).toHaveTextContent("UNCONFIRMED");
    expect(el.getAttribute("title")).toContain("not yet confirmed against FAA text");
    expect(el.getAttribute("title")).toContain("FAA VFR/MVFR – CONFIRM");
  });
  it("renders the demo label", () => {
    render(<ThresholdSource source="TEAM DEMO SETTING" />);
    expect(screen.getByTestId("threshold-source")).toHaveTextContent("team demo setting (not an FAA standard)");
  });
  it("renders a cited source as text", () => {
    render(<ThresholdSource source="FDOT plan p.26" />);
    expect(screen.getByTestId("threshold-source")).toHaveTextContent("FDOT plan p.26");
  });
});
