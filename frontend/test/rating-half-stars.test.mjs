import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";
import test from "node:test";

import { isLeftHalf, ratingSteps, starHalfClass, starHalfSvg } from "../src/lib/ratingStars.ts";
import { ratingBars } from "../src/lib/stats/ratingBars.ts";

const frontendRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const source = (file) => readFile(path.join(frontendRoot, "src", file), "utf8");

test("the popover offers 0.5 to 10 in half steps", () => {
  const steps = ratingSteps();
  assert.equal(steps.length, 20);
  assert.equal(steps[0], 0.5);
  assert.equal(steps[13], 7);
  assert.equal(steps[14], 7.5);
  assert.equal(steps.at(-1), 10);
});

test("x.5 is the left half of a star, whole numbers the right half", () => {
  assert.equal(isLeftHalf(7.5), true);
  assert.equal(isLeftHalf(0.5), true);
  assert.equal(isLeftHalf(8), false);
  assert.equal(isLeftHalf(10), false);
});

test("every half up to the shown rating lights up", () => {
  assert.match(starHalfClass(7, 7.5), /text-amber-400/);
  assert.match(starHalfClass(7.5, 7.5), /text-amber-400/);
  assert.match(starHalfClass(8, 7.5), /text-zinc-400/);
  // A stored rating between steps (e.g. 7.3 from a media server) lights the halves below it.
  assert.match(starHalfClass(7, 7.3), /text-amber-400/);
  assert.match(starHalfClass(7.5, 7.3), /text-zinc-400/);
  assert.match(starHalfClass(0.5, 0), /text-zinc-400/);
});

test("the gap between stars sits before each left half except the first", () => {
  assert.doesNotMatch(starHalfClass(0.5, 0), /ml-/);
  assert.match(starHalfClass(1.5, 0), /ml-1\.5/);
  assert.doesNotMatch(starHalfClass(2, 0), /ml-/);
});

test("each half draws its side of the star", () => {
  assert.match(starHalfSvg(7.5), /viewBox="0 0 12 24"/);
  assert.match(starHalfSvg(8), /viewBox="12 0 12 24"/);
});

test("the rating popover builds its stars from the half steps", async () => {
  const base = await source("layouts/Base.astro");
  assert.match(base, /import \{ ratingSteps, starHalfClass, starHalfSvg \} from '\.\.\/lib\/ratingStars';/);
  assert.match(base, /for \(const i of ratingSteps\(\)\)/);
  assert.match(base, /half\.className = starHalfClass\(i, currentRating \?\? 0\);/);
  assert.match(base, /half\.innerHTML = starHalfSvg\(i\);/);
  assert.match(base, /half\.setAttribute\('aria-label', formatRating\(i\)\);/);
  // The click still posts the step value itself, so 7.5 reaches /ratings.
  assert.match(base, /rating: i \}/);
  assert.doesNotMatch(base, /for \(let i = 1; i <= 10; i\+\+\)/);
});

test("the stats chart counts a half point towards its whole star", () => {
  const bars = ratingBars([{ rating: 7, count: 2 }, { rating: 7.5, count: 3 }, { rating: 10, count: 1 }, { rating: 0.5, count: 1 }]);
  assert.equal(bars.length, 10);
  assert.deepEqual(bars.map((b) => b.rating), [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]);
  assert.equal(bars[6].count, 5);
  assert.equal(bars[9].count, 1);
  assert.equal(bars[0].count, 1);
});

test("the stats chart uses the whole-star bars", async () => {
  const charts = await source("lib/stats/charts.ts");
  assert.match(charts, /const fullDist = ratingBars\(data\.rating_distribution\);/);
});

test("star numbers print only under the right halves", async () => {
  const css = await source("styles/global.css");
  assert.match(css, /#rating-stars > button\[data-value\]:nth-child\(even\)::after \{/);
  assert.doesNotMatch(css, /#rating-stars > button\[data-value\]::after \{/);
});
