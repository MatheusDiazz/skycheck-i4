import { render, screen } from "@testing-library/react";
import { PrototypeBanner, PROTOTYPE_BANNER_TEXT } from "./PrototypeBanner";

describe("PrototypeBanner", () => {
  it("renders the prototype text as an alert", () => {
    render(<PrototypeBanner />);
    expect(screen.getByRole("alert")).toHaveTextContent(PROTOTYPE_BANNER_TEXT);
  });

  it("has no close or dismiss control", () => {
    render(<PrototypeBanner />);
    expect(screen.queryByRole("button")).toBeNull();
    expect(screen.queryByLabelText(/close|dismiss/i)).toBeNull();
  });
});
