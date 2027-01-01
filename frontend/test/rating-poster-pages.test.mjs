import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";
import test from "node:test";

import { ratingPosterUrl } from "../src/lib/posters.ts";

const frontendRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const SHOW = { type: "series", tmdb_id: 42 };

test("builds the rating-poster route from an already proxied poster", () => {
  assert.equal(
    ratingPosterUrl("/api/proxy/media/image/w500/a.jpg", SHOW, true),
    "/api/proxy/media/rating-poster/tmdb/series-42?fallback=%2Fapi%2Fproxy%2Fmedia%2Fimage%2Fw500%2Fa.jpg",
  );
});

// The backend hands detail pages the full TMDB URL. ratingPosterUrl only
// rewrites proxied paths (the backend accepts nothing else as fallback), so a
// raw URL silently means "no RPDB poster" - callers must run tmdbImageUrl first.
test("leaves a raw TMDB URL unchanged", () => {
  const raw = "https://image.tmdb.org/t/p/w500/a.jpg";
  assert.equal(ratingPosterUrl(raw, SHOW, true), raw);
});

// Show, TVDB show and movie pages and the requests page passed the raw
// poster_path and never showed an RPDB poster, while the cards did (they proxy
// first).
for (const page of [
  "show/[id].astro",
  "show/tvdb/[id].astro",
  "media/[type]/[id].astro",
  "requests.astro",
]) {
  test(`${page} proxies the poster before ratingPosterUrl, like the cards`, async () => {
    const source = await readFile(path.join(frontendRoot, "src", "pages", page), "utf8");
    const firstArgs = [...source.matchAll(/ratingPosterUrl\(\s*([^,]+),/g)].map((c) => c[1]);
    assert.ok(firstArgs.length > 0, "page calls ratingPosterUrl");
    for (const first of firstArgs) assert.match(first, /^tmdbImageUrl\(/);
  });
}
