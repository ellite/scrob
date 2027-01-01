// Placement of the floating "Top" button that FilterPanel renders on every
// filter page. Kept free of DOM access so the decisions can be tested directly.

const EDGE = 16; // keep the button this far from both viewport edges
const GAP = 12; // gap between the controls row and the button

/**
 * Only offer the button once the filters have scrolled away under the pinned
 * nav, and never for a panel without a box (e.g. inside a hidden tab).
 */
export function topButtonHidden(panelBottom: number, navBottom: number, panelRendered: boolean): boolean {
  return !panelRendered || panelBottom > navBottom;
}

/**
 * Left edge for the button: just right of the controls row, but never off
 * screen. `buttonWidth` must be measured while the button is shown — a hidden
 * button measures 0 and would be pushed past the right edge.
 */
export function topButtonLeft(controlsRight: number, viewportWidth: number, buttonWidth: number): number {
  return Math.max(EDGE, Math.min(controlsRight + GAP, viewportWidth - buttonWidth - EDGE));
}

export function topScrollBehavior(reducedMotion: boolean): ScrollBehavior {
  return reducedMotion ? "instant" : "smooth";
}
