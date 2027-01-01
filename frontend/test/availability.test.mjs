import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import { availabilityTitle, fetchAvailability } from "../src/lib/availability.ts";

test("movies, shows, seasons and episodes are asked the way TMDB knows them", () => {
  assert.deepEqual(availabilityTitle({ type: "movie", tmdbId: "5", season: "" }), { media_type: "movie", tmdb_id: 5, season_number: null });
  assert.deepEqual(availabilityTitle({ type: "series", tmdbId: "7", season: "" }), { media_type: "series", tmdb_id: 7, season_number: null });
  assert.deepEqual(availabilityTitle({ type: "series", tmdbId: "7", season: "0" }), { media_type: "series", tmdb_id: 7, season_number: 0 });
  assert.deepEqual(availabilityTitle({ type: "episode", tmdbId: "7", season: "2" }), { media_type: "series", tmdb_id: 7, season_number: 2 });
});

test("people and titles only TheTVDB knows are not asked", () => {
  assert.equal(availabilityTitle({ type: "person", tmdbId: "5" }), null);
  assert.equal(availabilityTitle({ type: "series", tmdbId: "" }), null);
});

test("a failed request is unknown, not unavailable", async (t) => {
  const answer = { services_selected: true, results: [] };
  const fetchMock = t.mock.method(globalThis, "fetch", async () => new Response(JSON.stringify(answer)));
  assert.deepEqual(await fetchAvailability([], "token"), answer);
  assert.equal(fetchMock.mock.calls[0].arguments[0], "/api/proxy/media/availability");
  fetchMock.mock.mockImplementation(async () => new Response("", { status: 502 }));
  assert.equal(await fetchAvailability([], "token"), null);
  fetchMock.mock.mockImplementation(async () => { throw new TypeError("offline"); });
  assert.equal(await fetchAvailability([], "token"), null);
});

test("the list page offers the filter only with a login and a TMDB key", async () => {
  const page = await readFile(new URL("../src/pages/list/[id].astro", import.meta.url), "utf8");
  assert.match(page, /const canFilterAvailable = !!user && !!Astro\.locals\.settings\?\.has_effective_tmdb_key;/);
  assert.match(page, /\{canFilterAvailable && \(\s*<button/);
});

test("an episode only TheTVDB knows is asked by its show, not by TheTVDB's season number", async () => {
  const page = await readFile(new URL("../src/pages/list/[id].astro", import.meta.url), "utf8");
  assert.match(page, /data-season=\{\(entry\.media\.tvdb_sourced \? null : entry\.media\.season_number\)/);
});

test("the filter applies while the lookup is still running", async () => {
  const page = await readFile(new URL("../src/pages/list/[id].astro", import.meta.url), "utf8");
  const lookup = page.slice(page.indexOf("async function loadAvailability()"), page.indexOf("await fetchAvailability("));
  assert.match(lookup, /availabilityLookups\+\+;\s*applyItemsFilter\(\);/);
});
