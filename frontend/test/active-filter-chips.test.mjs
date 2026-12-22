import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";
import test from "node:test";

import { activeFilterChips } from "../src/lib/activeFilterChips.ts";

const frontendRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

const genre = {
  key: "genre",
  label: "Genre",
  options: [{ value: "Drama", label: "Drama" }, { value: "Horror", label: "Horror" }, { value: "Science Fiction", label: "Sci-Fi" }],
  selected: ["Drama", "Science Fiction"],
  excluded: ["Horror"],
};

test("no active filter, no chips", () => {
  const url = new URL("http://x/movies?category=popular");
  assert.deepEqual(activeFilterChips([{ ...genre, selected: [], excluded: [] }], url), []);
});

test("one chip per selected value, labelled from the options, removing only that value", () => {
  const url = new URL("http://x/movies?category=popular&genre=Drama&genre=Science+Fiction&page=3");
  const chips = activeFilterChips([{ ...genre, excluded: [] }], url);
  assert.deepEqual(chips.map((c) => [c.filter, c.value, c.excluded]), [["Genre", "Drama", false], ["Genre", "Sci-Fi", false]]);
  // Other params (category, sort) stay; page always goes, the result set changes.
  assert.equal(chips[0].href, "/movies?category=popular&genre=Science+Fiction");
  assert.equal(chips[1].href, "/movies?category=popular&genre=Drama");
});

test("an excluded value gets its own chip and only drops exclude_<key>", () => {
  const url = new URL("http://x/movies?genre=Drama&exclude_genre=Horror&exclude_genre=Drama");
  const chips = activeFilterChips([{ ...genre, selected: ["Drama"], excluded: ["Horror"] }], url);
  assert.deepEqual(chips.map((c) => [c.value, c.excluded]), [["Drama", false], ["Horror", true]]);
  assert.equal(chips[0].href, "/movies?exclude_genre=Horror&exclude_genre=Drama");
  assert.equal(chips[1].href, "/movies?genre=Drama&exclude_genre=Drama");
});

test("an excluded chip shows the option label, not the raw value", () => {
  const url = new URL("http://x/movies?exclude_genre=Horror");
  const section = { key: "genre", label: "Genre", options: [{ value: "Horror", label: "Horreur" }], selected: [], excluded: ["Horror"] };
  const [chip] = activeFilterChips([section], url);
  assert.deepEqual([chip.value, chip.excluded, chip.href], ["Horreur", true, "/movies"]);
});

test("a section without static options (dynamic years) shows the raw value", () => {
  const url = new URL("http://x/collection/movies?sort=title&year=1999");
  const chips = activeFilterChips([{ key: "year", label: "Year", selected: ["1999"], dynamic: true }], url);
  assert.deepEqual(chips.map((c) => [c.value, c.href]), [["1999", "/collection/movies?sort=title"]]);
});

test("removing the last filter links to the bare path", () => {
  const url = new URL("http://x/collection/shows?status=Ended");
  const chips = activeFilterChips([{ key: "status", label: "Status", selected: ["Ended"] }], url);
  assert.equal(chips[0].href, "/collection/shows");
});

test("a value the page normalised (07 read as 7) still removes its param", () => {
  const url = new URL("http://x/movies?my_rating=07&category=popular");
  const chips = activeFilterChips([{ key: "my_rating", label: "My Rating", selected: ["7"] }], url);
  assert.equal(chips[0].href, "/movies?category=popular");
});

for (const page of ["movies.astro", "shows.astro", "collection/movies.astro", "collection/shows.astro"]) {
  test(`${page} feeds the filter panel and the chip row from one section list`, async () => {
    const source = await readFile(path.join(frontendRoot, "src", "pages", page), "utf8");
    assert.match(source, /import ActiveFilterChips from "(\.\.\/)+components\/ActiveFilterChips\.astro"/);
    assert.match(source, /const filterSections = \[/);
    assert.match(source, /<FilterPanel[\s\S]*?sections=\{filterSections\}/);
    assert.match(source, /<ActiveFilterChips sections=\{filterSections\}/);
  });
}

test("chip texts exist in every UI language", async () => {
  // Take the languages from the inlang project, so a newly added one is checked too.
  const settings = JSON.parse(await readFile(path.join(frontendRoot, "project.inlang", "settings.json"), "utf8"));
  assert.ok(settings.locales.length > 1, "no UI languages found");
  for (const file of settings.locales.map((locale) => `${locale}.json`)) {
    const messages = JSON.parse(await readFile(path.join(frontendRoot, "messages", file), "utf8"));
    for (const key of ["filters_active", "filters_chip_label", "filters_chip_remove", "filters_excluded_prefix"]) {
      assert.ok(messages[key], `${file} lacks ${key}`);
    }
  }
});
