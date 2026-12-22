import assert from "node:assert/strict";
import { readFile, readdir } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";
import test from "node:test";

// #187: hide single titles from Explore.
const frontendRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const source = (...parts) => readFile(path.join(frontendRoot, "src", ...parts), "utf8");

for (const page of ["movies.astro", "shows.astro"]) {
  test(`${page} sends the hidden filter, keeps it in pagination and offers it`, async () => {
    const src = await source("pages", page);
    assert.match(src, /const hidden = Astro\.url\.searchParams\.getAll\("hidden"\)/);
    assert.match(src, /token && hidden\.length \? \{ hidden \} : \{\}/);
    assert.match(src, /hidden\.forEach\(\(v\) => baseParams\.append\("hidden", v\)\)/);
    assert.match(src, /key: "hidden", label: m\.filter_explore_hidden\(\), multi: false, options: \[\{ value: "in", label: m\.filter_explore_hidden_option\(\) \}\]/);
  });
}

test("detail pages pass the hidden state to the action bar", async () => {
  assert.match(await source("pages", "media", "[type]", "[id].astro"), /exploreHidden=\{item\.explore_hidden \?\? false\}/);
  assert.match(await source("pages", "show", "[id].astro"), /exploreHidden=\{show\.explore_hidden \?\? false\}/);
  const bar = await source("components", "ActionBar.astro");
  assert.match(bar, /data-explore-hidden=\{exploreHidden === undefined \? undefined : String\(exploreHidden\)\}/);
});

test("the drop options modal hides and shows titles in Explore", async () => {
  const base = await source("layouts", "Base.astro");
  assert.match(base, /id="drop-modal-explore"/);
  // Offered only where the action bar passes the state, never for TVDB-only shows.
  assert.match(base, /exploreBtn\.classList\.toggle\('hidden', exploreHidden === undefined \|\| !tmdbId \|\| tvdbOnly\)/);
  assert.match(base, /apiFetch\(`\/media\/explore\/hide\?tmdb_id=\$\{tmdbId\}&media_type=\$\{mediaType\}`, 'DELETE'\)/);
  assert.match(base, /apiFetch\('\/media\/explore\/hide', 'POST', \{ tmdb_id: Number\(tmdbId\), media_type: mediaType \}\)/);
  assert.match(base, /openDropModal\(mediaType, showId, mediaId, tmdbId, btn\.dataset\.exploreHidden, card\.dataset\.tvdbOnly === 'true'\)/);
});

test("every language file has the new texts", async () => {
  const dir = path.join(frontendRoot, "messages");
  const keys = [
    "drop_hide_from_explore", "drop_show_in_explore", "drop_explore_failed",
    "filter_explore_hidden", "filter_explore_hidden_option",
  ];
  for (const file of await readdir(dir)) {
    const messages = JSON.parse(await readFile(path.join(dir, file), "utf8"));
    for (const key of keys) assert.ok(messages[key], `${file} lacks ${key}`);
  }
});
