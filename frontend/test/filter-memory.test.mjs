import assert from "node:assert/strict";
import test from "node:test";
import { readFile } from "node:fs/promises";

import {
  FILTERS_RESTORED_COOKIE,
  applyFilterMemory,
  filterMemoryAction,
  rememberedQuery,
} from "../src/lib/filterMemory.ts";

const url = (path) => new URL(`http://scrob.local${path}`);
const EXPLORE = { defaults: { category: "popular" } };
const COLLECTION = { ignore: ["sort"] };

test("only real filters are remembered: no page, no ignored keys, no defaults", () => {
  assert.equal(
    rememberedQuery(new URLSearchParams("category=trending&genre=Drama&genre=Crime&page=3"), EXPLORE),
    "category=trending&genre=Drama&genre=Crime",
  );
  assert.equal(rememberedQuery(new URLSearchParams("category=popular&page=2"), EXPLORE), "");
  assert.equal(rememberedQuery(new URLSearchParams("sort=rating&watched=unwatched"), COLLECTION), "watched=unwatched");
  assert.equal(rememberedQuery(new URLSearchParams("genre="), {}), "");
});

test("a change made on the page itself is saved", () => {
  assert.deepEqual(
    filterMemoryAction(url("/shows?category=trending&page=2"), "https://scrob.example/shows?category=popular", undefined, EXPLORE),
    { type: "save", query: "category=trending" },
  );
});

test("only the path of the referer counts, so a proxy in front does not matter", () => {
  assert.equal(filterMemoryAction(url("/shows?genre=Drama"), "https://other.example/shows", undefined).type, "save");
  // A trailing slash on either side is the same page.
  assert.equal(filterMemoryAction(url("/shows?genre=Drama"), "http://scrob.local/shows/", undefined).type, "save");
  assert.equal(filterMemoryAction(url("/shows/?genre=Drama"), "http://scrob.local/shows", undefined).type, "save");
});

test("paging or re-sorting without changing the filters does not save", () => {
  // Deep link to Horror, then page 2: the referer is the page itself, but
  // nothing was chosen here, so the remembered Drama stays.
  assert.deepEqual(
    filterMemoryAction(url("/movies?genre=Horror&page=2"), "http://scrob.local/movies?genre=Horror", "genre=Drama", EXPLORE),
    { type: "none" },
  );
  assert.deepEqual(
    filterMemoryAction(url("/collection/movies?sort=rating&genre=Horror"), "http://scrob.local/collection/movies?sort=title&genre=Horror", "genre=Drama", COLLECTION),
    { type: "none" },
  );
});

test("a query too long for proxy header limits is not saved", () => {
  const many = Array.from({ length: 160 }, (_, i) => `lang=l${String(i).padStart(3, "0")}`).join("&");
  assert.ok(many.length > 1500);
  assert.deepEqual(filterMemoryAction(url(`/movies?${many}`), "http://scrob.local/movies", "genre=Drama", EXPLORE), { type: "none" });
  const fits = Array.from({ length: 140 }, (_, i) => `lang=l${String(i).padStart(3, "0")}`).join("&");
  assert.ok(fits.length <= 1500);
  assert.equal(filterMemoryAction(url(`/movies?${fits}`), "http://scrob.local/movies", undefined, EXPLORE).type, "save");
});

test("saving the state that is already remembered does nothing", () => {
  assert.deepEqual(
    filterMemoryAction(url("/shows?category=trending"), "http://scrob.local/shows", "category=trending", EXPLORE),
    { type: "none" },
  );
});

test("clearing all filters on the page forgets the remembered ones", () => {
  // FilterPanel's "Clear all" keeps sort/category, so the URL is not bare.
  assert.deepEqual(
    filterMemoryAction(url("/collection/movies?sort=title"), "http://scrob.local/collection/movies?sort=title&genre=Drama", "genre=Drama", COLLECTION),
    { type: "clear" },
  );
  assert.deepEqual(
    filterMemoryAction(url("/movies?category=popular"), "http://scrob.local/movies?category=popular", undefined, EXPLORE),
    { type: "none" },
  );
});

test("a link from another page shows its own filters without overwriting the memory", () => {
  assert.deepEqual(
    filterMemoryAction(url("/movies?genre=Horror"), "http://scrob.local/media/movie/1", "genre=Drama", EXPLORE),
    { type: "none" },
  );
  assert.deepEqual(filterMemoryAction(url("/movies?genre=Horror"), null, "genre=Drama", EXPLORE), { type: "none" });
});

test("a bare visit brings the remembered filters back", () => {
  assert.deepEqual(
    filterMemoryAction(url("/shows"), "http://scrob.local/", "category=trending&genre=Drama", EXPLORE),
    { type: "restore", location: "/shows?category=trending&genre=Drama" },
  );
  // Also when the bare page is opened from itself (nav link while filtered).
  assert.equal(filterMemoryAction(url("/shows"), "http://scrob.local/shows?genre=Drama", "genre=Drama", EXPLORE).type, "restore");
});

test("a bare visit without memory, or with an unusable one, stays as it is", () => {
  assert.deepEqual(filterMemoryAction(url("/shows"), null, undefined, EXPLORE), { type: "none" });
  assert.deepEqual(filterMemoryAction(url("/shows"), null, "category=popular&page=4", EXPLORE), { type: "none" });
  // Keys the page no longer remembers are dropped from an old cookie.
  assert.deepEqual(
    filterMemoryAction(url("/collection/movies"), null, "sort=rating&genre=Drama", COLLECTION),
    { type: "restore", location: "/collection/movies?genre=Drama" },
  );
});

test("reset forgets the memory and goes back to the bare page", () => {
  assert.deepEqual(
    filterMemoryAction(url("/movies?reset_filters=1"), "http://scrob.local/movies?genre=Drama", "genre=Drama", EXPLORE),
    { type: "reset", location: "/movies" },
  );
});

function fakeAstro(path, { referer = null, cookies = {} } = {}) {
  const jar = new Map(Object.entries(cookies));
  const log = [];
  return {
    jar,
    log,
    url: url(path),
    request: new Request(url(path), { headers: referer ? { referer } : {} }),
    cookies: {
      get: (name) => (jar.has(name) ? { value: jar.get(name) } : undefined),
      set: (name, value, options) => { jar.set(name, value); log.push(["set", name, value, options]); },
      delete: (name, options) => { jar.delete(name); log.push(["delete", name, options]); },
    },
    redirect: (location, status) => new Response(null, { status, headers: { Location: location } }),
  };
}

const redirectOf = (result) => result.redirect && {
  location: result.redirect.headers.get("location"),
  status: result.redirect.status,
  cache: result.redirect.headers.get("cache-control"),
};

test("applyFilterMemory stores a change in a year-long, server-only cookie per page", () => {
  const astro = fakeAstro("/movies?category=trending", { referer: "http://scrob.local/movies" });
  assert.deepEqual(applyFilterMemory(astro, "movies", EXPLORE), { restored: false });
  assert.equal(astro.jar.get("filters_movies"), "category=trending");
  assert.deepEqual(astro.log[0][3], { path: "/", maxAge: 60 * 60 * 24 * 365, sameSite: "lax", httpOnly: true });
});

test("applyFilterMemory redirects a bare visit and flags the restore for the next request", () => {
  const astro = fakeAstro("/movies", { cookies: { filters_movies: "genre=Drama" } });
  const result = applyFilterMemory(astro, "movies", EXPLORE);
  assert.deepEqual(redirectOf(result), { location: "/movies?genre=Drama", status: 302, cache: "no-store" });
  assert.equal(astro.jar.get(FILTERS_RESTORED_COOKIE), "movies");
  assert.deepEqual(astro.log.at(-1)[3], { path: "/", sameSite: "lax", httpOnly: true });

  const next = fakeAstro("/movies?genre=Drama", { cookies: Object.fromEntries(astro.jar) });
  assert.deepEqual(applyFilterMemory(next, "movies", EXPLORE), { restored: true });
  assert.equal(next.jar.has(FILTERS_RESTORED_COOKIE), false, "the hint shows once");
  assert.equal(next.jar.get("filters_movies"), "genre=Drama");
});

test("the restore flag of another page does not show the hint here", () => {
  const astro = fakeAstro("/shows?genre=Drama", { cookies: { [FILTERS_RESTORED_COOKIE]: "movies" } });
  assert.deepEqual(applyFilterMemory(astro, "shows", EXPLORE), { restored: false });
  assert.equal(astro.jar.get(FILTERS_RESTORED_COOKIE), "movies");
});

test("applyFilterMemory forgets on clear and on reset", () => {
  const cleared = fakeAstro("/collection/shows?sort=title", {
    referer: "http://scrob.local/collection/shows?sort=title&status=Ended",
    cookies: { filters_collection_shows: "status=Ended" },
  });
  assert.deepEqual(applyFilterMemory(cleared, "collection_shows", COLLECTION), { restored: false });
  assert.equal(cleared.jar.has("filters_collection_shows"), false);

  const reset = fakeAstro("/collection/shows?reset_filters=1", { cookies: { filters_collection_shows: "status=Ended" } });
  assert.deepEqual(redirectOf(applyFilterMemory(reset, "collection_shows", COLLECTION)), { location: "/collection/shows", status: 302, cache: "no-store" });
  assert.equal(reset.jar.has("filters_collection_shows"), false);
});

test("the four Movies/Shows pages use the memory and show the hint", async () => {
  const pages = {
    "../src/pages/movies.astro": 'applyFilterMemory(Astro, "movies", { defaults: { category: "popular" } })',
    "../src/pages/shows.astro": 'applyFilterMemory(Astro, "shows", { defaults: { category: "popular" } })',
    "../src/pages/collection/movies.astro": 'applyFilterMemory(Astro, "collection_movies", { ignore: ["sort"] })',
    "../src/pages/collection/shows.astro": 'applyFilterMemory(Astro, "collection_shows", { ignore: ["sort"] })',
  };
  for (const [file, call] of Object.entries(pages)) {
    const source = await readFile(new URL(file, import.meta.url), "utf8");
    assert.ok(source.includes(call), `${file} calls ${call}`);
    assert.ok(source.includes("if (filterMemory.redirect) return filterMemory.redirect;"), `${file} follows the redirect`);
    assert.ok(source.includes("<FilterMemoryHint restored={filterMemory.restored} />"), `${file} renders the hint`);
  }
});
