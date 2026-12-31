import assert from "node:assert/strict";
import test from "node:test";

import { nextEpisodeHref } from "../src/lib/nextEpisode.ts";

const seasons = [
  { season_number: 0, episode_count: 3 },
  { season_number: 1, episode_count: 3 },
  { season_number: 2, episode_count: 0 },
  { season_number: 3, episode_count: 8 },
];

test("goes to the next episode in the same season", () => {
  assert.equal(nextEpisodeHref("/show/1", 1, 1, [3, 1, 2], seasons), "/show/1/season/1/2");
});

test("skips gaps in episode numbering", () => {
  assert.equal(nextEpisodeHref("/show/1", 1, 2, [1, 2, 5], seasons), "/show/1/season/1/5");
});

test("rolls into the next season that has episodes", () => {
  assert.equal(nextEpisodeHref("/show/1", 1, 3, [1, 2, 3], seasons), "/show/1/season/3/1");
});

test("returns null at the end of the show", () => {
  assert.equal(nextEpisodeHref("/show/1", 3, 8, [1, 2, 3, 4, 5, 6, 7, 8], seasons), null);
});

test("never rolls over from or into specials", () => {
  assert.equal(nextEpisodeHref("/show/1", 0, 3, [1, 2, 3], seasons), null);
  assert.equal(nextEpisodeHref("/show/1", 0, 1, [1, 2, 3], seasons), "/show/1/season/0/2");
});

test("without a season list it stays within the season", () => {
  assert.equal(nextEpisodeHref("/show/tvdb/9", 2, 4, [1, 2, 3, 4]), null);
  assert.equal(nextEpisodeHref("/show/tvdb/9", 2, 3, [1, 2, 3, 4]), "/show/tvdb/9/season/2/4");
});

test("only a mark of this page's episode triggers navigation", async () => {
  const { isSameEpisode } = await import("../src/lib/autoNextEpisode.ts");
  const marker = { tmdbId: "100", mediaId: "7" };
  assert.equal(isSameEpisode(marker, { mediaType: "episode", tmdbId: "100" }), true);
  assert.equal(isSameEpisode({ tmdbId: "", mediaId: "7" }, { mediaType: "episode", tmdbId: "", mediaId: "7" }), true);
  assert.equal(isSameEpisode(marker, { mediaType: "episode", tmdbId: "101", mediaId: "8" }), false);
  assert.equal(isSameEpisode(marker, { mediaType: "movie", tmdbId: "100" }), false);
  assert.equal(isSameEpisode({ tmdbId: "", mediaId: "" }, { mediaType: "episode", tmdbId: "", mediaId: "" }), false);
});
