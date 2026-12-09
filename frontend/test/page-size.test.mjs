import assert from "node:assert/strict";
import test from "node:test";
import { readFile } from "node:fs/promises";
import { resolvePageSize, pageSizeUrl } from "../src/lib/page-size.js";

test("explicit sizes override the default and invalid sizes fall back", () => {
  for (const size of [20, 30, 40, 50, 100]) {
    assert.equal(resolvePageSize(String(size), 30), size);
  }
  for (const invalid of [null, "", "0", "101", "20.5", "abc"]) {
    assert.equal(resolvePageSize(invalid, 50), 50);
  }
});

test("changing size resets pagination and preserves repeated filters", () => {
  const url = new URL(pageSizeUrl("https://scrob.example/collection/movies?page=7&genre=Drama&genre=Comedy&sort=title", 100));
  assert.equal(url.searchParams.has("page"), false);
  assert.equal(url.searchParams.get("page_size"), "100");
  assert.deepEqual(url.searchParams.getAll("genre"), ["Drama", "Comedy"]);
  assert.equal(url.searchParams.get("sort"), "title");
});

test("Explore caps explicit and account sizes at fifty", () => {
  assert.equal(resolvePageSize("100", 20, 50), 50);
  assert.equal(resolvePageSize(null, 100, 50), 50);
  assert.equal(resolvePageSize(null, 20, 50), 20);
  assert.equal(resolvePageSize("40", 100, 50), 40);
});

// History pages render through components/HistoryView.astro.
for (const page of ["pages/movies.astro", "pages/shows.astro", "pages/collection/movies.astro", "pages/collection/shows.astro", "components/HistoryView.astro"]) {
  test(`${page} sends and preserves the selected page size`, async () => {
    const source = await readFile(new URL(`../src/${page}`, import.meta.url), "utf8");
    assert.match(source, /page_size: pageSize/);
    assert.match(source, /<PageSizeSelect value=\{pageSize\}/);
    assert.match(source, /page_size/);
  });
}

// HistoryView sets the size on its own line, apart from other optional filters (#316).
test("HistoryView sends the selected page size with the list request", async () => {
  const source = await readFile(new URL("../src/components/HistoryView.astro", import.meta.url), "utf8");
  assert.match(source, /historyQuery\.page_size = pageSize;/);
  assert.match(source, /api\.history\.list\(historyQuery, token\)/);
});

for (const page of ["movies.astro", "shows.astro"]) {
  test(`${page} limits the selector and preserves size with filter parameters`, async () => {
    const source = await readFile(new URL(`../src/pages/${page}`, import.meta.url), "utf8");
    assert.match(source, /maximum=\{50\}/);
    assert.match(source, /extraParams=\{\{ category, page_size: String\(pageSize\) \}\}/);
    assert.match(source, /baseParams.set\("page_size", String\(pageSize\)\)/);
  });
}
