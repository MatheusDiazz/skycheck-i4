/** Camera helpers for the corridor map. Pure: the component measures the DOM and passes numbers in. */

export interface Padding {
  top: number;
  right: number;
  bottom: number;
  left: number;
}

/**
 * Padding for fitting the corridor into the part of the map that panels do not cover.
 * `cover.left` / `cover.right` are how many pixels of the map an open panel hides on that side.
 * If both panels leave too little room, the right one (segment detail, closable) is ignored
 * first, then the left one: the corridor may sit under a panel, but it is never squeezed to
 * nothing or refused by fitBounds.
 */
export function fitPadding(
  size: { width: number; height: number },
  cover: { left: number; right: number },
  margin = 40,
): Padding {
  const v = Math.max(8, Math.min(margin, Math.floor(size.height / 6)));
  const edge = Math.max(8, Math.min(margin, Math.floor(size.width / 6)));
  const side = (px: number) => Math.max(edge, px > 0 ? px + 24 : 0);
  const minRoom = Math.min(260, size.width * 0.4);
  const fits = (l: number, r: number) => size.width - l - r >= minRoom;
  const options: [number, number][] = [
    [side(cover.left), side(cover.right)],
    [side(cover.left), edge],
    [edge, edge],
  ];
  const [left, right] = options.find(([l, r]) => fits(l, r)) ?? [edge, edge];
  return { top: v, right, bottom: v, left };
}
