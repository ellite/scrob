import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";
import test from "node:test";

const frontendRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const pagePath = path.join(
  frontendRoot, "src", "pages", "show", "tvdb", "[id]", "season", "[season_number]", "[episode_number].astro",
);

// Since #581 the TVDB episode page also renders TVDB-only episodes of
// TMDB-linked shows. There `seriesId` is the TVDB id; with tvdbOnly=false the
// button would send it as series_tmdb_id (a different show). So the button may
// only appear for shows without a TMDB id, and then always as tvdbOnly.
test("watch-through button on the TVDB episode page is limited to shows without a TMDB id", async () => {
  const page = await readFile(pagePath, "utf8");
  const buttons = page.match(/<WatchThroughButton\b[^>]*\/>/g) ?? [];
  assert.equal(buttons.length, 1, "exactly one watch-through button on the page");
  assert.match(buttons[0], /tvdbOnly=\{true\}/);
  const line = page.split(/\r?\n/).find((l) => l.includes("<WatchThroughButton"));
  assert.match(line, /!episode\.show\.tmdb_id\s*&&\s*<WatchThroughButton\b/);
  // Specials stay excluded as before.
  assert.match(line, /Number\(season_number\)\s*>\s*0\s*&&/);
});
