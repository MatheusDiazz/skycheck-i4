import { describe, expect, it } from "vitest";
import { fitPadding } from "./mapView";

describe("fitPadding", () => {
  it("keeps the corridor clear of open panels", () => {
    const p = fitPadding({ width: 1200, height: 700 }, { left: 262, right: 446 });
    expect(p.left).toBe(286);
    expect(p.right).toBe(470);
    expect(p.top).toBe(40);
    expect(p.bottom).toBe(40);
  });

  it("uses plain margins when no panel covers the map", () => {
    expect(fitPadding({ width: 1200, height: 700 }, { left: 0, right: 0 })).toEqual({ top: 40, right: 40, bottom: 40, left: 40 });
  });

  it("drops the detail panel's allowance first when both panels leave too little room", () => {
    const p = fitPadding({ width: 896, height: 600 }, { left: 262, right: 456 });
    expect(p.left).toBe(286);
    expect(p.right).toBe(40);
  });

  it("ignores both panels when even the rail leaves too little room", () => {
    const p = fitPadding({ width: 500, height: 500 }, { left: 262, right: 446 });
    expect(p.left).toBe(40);
    expect(p.right).toBe(40);
  });

  it("shrinks margins on a small map so fitBounds always has room", () => {
    const p = fitPadding({ width: 120, height: 90 }, { left: 0, right: 0 });
    expect(p.left).toBe(20);
    expect(p.top).toBe(15);
    expect(120 - p.left - p.right).toBeGreaterThan(0);
  });
});
