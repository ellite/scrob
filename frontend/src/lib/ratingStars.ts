// Rating popover stars (#592): each of the 10 stars is two buttons, a left
// half (7.5) and a right half (8), so ratings can be picked in half points.

/** The values the popover offers: 0.5, 1, 1.5 ... 10. */
export function ratingSteps(): number[] {
  return Array.from({ length: 20 }, (_, n) => (n + 1) / 2);
}

/** True for the left half of a star (x.5); the right half carries the whole number. */
export function isLeftHalf(value: number): boolean {
  return value % 1 !== 0;
}

/**
 * Classes for one half-star button. `shown` is the rating to paint (the saved
 * one, or the hovered half): every half up to it lights up.
 */
export function starHalfClass(value: number, shown: number): string {
  return [
    "w-3 h-6 transition-colors cursor-pointer",
    // The space between stars sits before each left half, not between the halves.
    isLeftHalf(value) && value > 1 ? "ml-1.5" : "",
    value <= shown ? "text-amber-400" : "text-zinc-400",
  ].filter(Boolean).join(" ");
}

const STAR_POINTS = "12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2";

/** The left or right half of the star outline, cut at its centre line. */
export function starHalfSvg(value: number): string {
  const viewBox = isLeftHalf(value) ? "0 0 12 24" : "12 0 12 24";
  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="${viewBox}" fill="currentColor" class="w-3 h-6" aria-hidden="true"><polygon points="${STAR_POINTS}"/></svg>`;
}
