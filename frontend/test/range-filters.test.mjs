import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";
import test from "node:test";

import { appendRange, rangeApiParams, rangeParams, rangeSection, readRange, savedRangeValues, steps } from "../src/lib/rangeFilters.ts";
import { activeFilterChips } from "../src/lib/activeFilterChips.ts";
import { ratingRangeSection, runtimeRangeSection, yearRangeSection } from "../src/lib/rangeSections.ts";

const frontendRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const params = (qs) => new URLSearchParams(qs);
const rating = (current) => rangeSection({
  key: "rating_range", label: "Rating", fromKey: "rating_from", toKey: "rating_to",
  values: steps(1, 10), format: String, current,
});
const runtime = (current) => rangeSection({
  key: "runtime_range", label: "Runtime", fromKey: "runtime_from", toKey: "runtime_to",
  values: steps(0, 240, 10), format: (v) => `${v} min`, topLabel: "240+ min", current,
});

test("readRange keeps whole numbers only", () => {
  assert.deepEqual(readRange(params("a=3&b=x"), "a", "b"), { from: 3, to: undefined });
  assert.deepEqual(readRange(params("a=2.5&b="), "a", "b"), { from: undefined, to: undefined });
});

test("a slider at both ends filters nothing", () => {
  const s = rating({});
  assert.deepEqual(s.selected, []);
  assert.equal(s.range.fromIndex, 0);
  assert.equal(s.range.toIndex, 9);
  assert.deepEqual(rangeParams(s.range, 0, 9), []);
});

test("one or both ends set: chip text and sent params", () => {
  assert.deepEqual(rating({ from: 6, to: 8 }).selected, ["6 – 8"]);
  assert.deepEqual(rating({ from: 6 }).selected, ["≥ 6"]);
  assert.deepEqual(rating({ to: 8 }).selected, ["≤ 8"]);
  const s = rating({ from: 6, to: 8 });
  assert.deepEqual(rangeParams(s.range, s.range.fromIndex, s.range.toIndex), [["rating_from", "6"], ["rating_to", "8"]]);
});

test("an end on its outer stop is open, a reversed pair is swapped, values snap to stops", () => {
  assert.deepEqual(rating({ from: 1, to: 10 }).selected, []);
  assert.deepEqual(rating({ from: 8, to: 3 }).selected, ["3 – 8"]);
  assert.deepEqual(rating({ from: 0 }).selected, []);
  assert.deepEqual(runtime({ from: 84 }).selected, ["≥ 80 min"]);
});

test("runtime: the top stop means no limit, a given upper bound never lands on it", () => {
  const open = runtime({});
  assert.equal(open.range.labels.at(-1), "240+ min");
  assert.deepEqual(open.selected, []);
  assert.deepEqual(runtime({ to: 240 }).selected, ["≤ 240 min"]);
  const above = runtime({ to: 300 });
  assert.deepEqual(above.selected, ["≤ 240 min"]);
  assert.deepEqual(rangeApiParams(above), { runtime_to: 240 });
});

test("the open top stop is never a lower bound either", () => {
  assert.deepEqual(runtime({ from: 300 }).selected, ["≥ 240 min"]);
  assert.deepEqual(rangeApiParams(runtime({ from: 300 })), { runtime_from: 240 });
});

test("saved filters: new params win, older ones map onto the sliders", () => {
  assert.deepEqual(savedRangeValues({ rating_from: ["5"], min_rating: ["7"] }, "rating_from", "rating_to"), { from: 5, to: undefined });
  assert.deepEqual(savedRangeValues({ min_rating: ["7"] }, "rating_from", "rating_to"), { from: 7 });
  assert.deepEqual(savedRangeValues({ year: ["1994"] }, "year_from", "year_to"), { from: 1994, to: 1994 });
  assert.deepEqual(savedRangeValues({ year: ["2001", "1994"] }, "year_from", "year_to"), { from: 1994, to: 2001 });
  assert.deepEqual(savedRangeValues({ my_rating: ["8"] }, "my_rating_from", "my_rating_to"), { from: 8, to: 8 });
  assert.deepEqual(savedRangeValues({ min_rating: ["7"] }, "runtime_from", "runtime_to"), {});
  assert.deepEqual(savedRangeValues({ year: ["", "x"] }, "year_from", "year_to"), {});
});

test("appendRange and rangeApiParams send only the active ends", () => {
  const p = new URLSearchParams("sort=title");
  appendRange(p, rating({ from: 6 }));
  appendRange(p, runtime({}));
  assert.equal(p.toString(), "sort=title&rating_from=6");
  assert.deepEqual(rangeApiParams(rating({ to: 7 }), runtime({ from: 60, to: 90 })), { rating_to: 7, runtime_from: 60, runtime_to: 90 });
});

test("a slider chip removes both ends, older params it replaces, and page", () => {
  const section = ratingRangeSection(new URL("http://x/movies?category=popular&min_rating=7&rating_to=9&page=2"));
  assert.deepEqual(section.selected, ["7 – 9"]);
  const chips = activeFilterChips([section], new URL("http://x/movies?category=popular&min_rating=7&rating_to=9&page=2"));
  assert.equal(chips.length, 1);
  assert.equal(chips[0].value, "7 – 9");
  assert.equal(chips[0].href, "/movies?category=popular");
});

test("rating_from wins over an older min_rating", () => {
  assert.deepEqual(ratingRangeSection(new URL("http://x/m?min_rating=7&rating_from=5")).selected, ["≥ 5"]);
});

test("the year slider has at least two stops", () => {
  const s = yearRangeSection(new URL("http://x/c"), 2020, 2020);
  assert.deepEqual(s.range.values, [2020, 2021]);
});

test("episode runtime ends at 120+", () => {
  const s = runtimeRangeSection(new URL("http://x/s?runtime_from=45"), "episode");
  assert.equal(s.range.values.at(-2), 120);
  assert.match(s.range.labels.at(-1), /120\+/);
  assert.deepEqual(rangeApiParams(s), { runtime_from: 45 });
});

for (const [page, kind] of [["movies.astro", "movie"], ["shows.astro", "episode"], ["collection/movies.astro", "movie"], ["collection/shows.astro", "episode"]]) {
  test(`${page} shows the four sliders and sends them to the API and pagination`, async () => {
    const source = await readFile(path.join(frontendRoot, "src", "pages", page), "utf8");
    for (const s of ["yearRange", "ratingRange", "runtimeRange", "myRatingRange"]) {
      assert.match(source, new RegExp(`^  (  )?${s},`, "m"), `${s} in filterSections`);
    }
    assert.match(source, new RegExp(`runtimeRangeSection\\(Astro\\.url, "${kind}"\\)`));
    assert.match(source, /rangeApiParams\(yearRange, ratingRange, runtimeRange/);
    assert.match(source, /\[yearRange, ratingRange, runtimeRange, myRatingRange\]\.forEach\(\(r\) => appendRange\(baseParams, r\)\)/);
    assert.doesNotMatch(source, /baseParams\.set\("min_rating"/);
  });
}

test("the filter panel sends, clears, saves and restores slider positions", async () => {
  const source = await readFile(path.join(frontendRoot, "src", "components", "FilterPanel.astro"), "utf8");
  assert.match(source, /rangeContainers\.forEach\(\(c\) => rangeSelection\(c\)\.forEach\(\(\[k, v\]\) => add\(k, v\)\)\)/);
  assert.match(source, /rangeContainers\.forEach\(\(c\) => setRange\(c\)\)/);
  assert.match(source, /savedRangeValues\(f\.params, c\.dataset\.rangeFromKey!, c\.dataset\.rangeToKey!\)/);
  // Screen readers get the stop label, kept in step while dragging.
  assert.match(source, /aria-valuetext=\{section\.range\.labels\[section\.range\.fromIndex\]\}/);
  assert.match(source, /from\.setAttribute\("aria-valuetext", labels\[Number\(from\.value\)\]/);
});

test("slider texts exist in every UI language", async () => {
  // Take the languages from the inlang project, so a newly added one is checked too.
  const settings = JSON.parse(await readFile(path.join(frontendRoot, "project.inlang", "settings.json"), "utf8"));
  assert.ok(settings.locales.length > 1, "no UI languages found");
  for (const file of settings.locales.map((locale) => `${locale}.json`)) {
    const messages = JSON.parse(await readFile(path.join(frontendRoot, "messages", file), "utf8"));
    for (const key of ["filters_range_from", "filters_range_to", "filter_runtime", "filter_episode_runtime"]) {
      assert.ok(messages[key], `${file} lacks ${key}`);
    }
  }
});
