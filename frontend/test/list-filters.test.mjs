import assert from "node:assert/strict";
import test from "node:test";

import { filterValues, listFilter } from "../src/lib/list-filters.ts";

const movie = { type: "movie", runtime: 95, year: 1999, rating: 7.5, myRating: 8, genres: ["Action"], status: "Released", language: "fr" };
const show = { ...movie, type: "series", runtime: null, status: "Ended" };
const person = { type: "person", runtime: null, year: null, rating: null, myRating: null, genres: [], status: null, language: null };
const passes = (card, query, watched = false) => listFilter(new URLSearchParams(query))(card, watched);

test("without filters everything passes", () => {
  for (const card of [movie, show, person]) assert.equal(passes(card, "sort=title"), true);
});

test("a range includes both of its ends", () => {
  for (const query of ["runtime_from=95&runtime_to=95", "year_from=1999", "year_to=1999", "rating_from=7&rating_to=8", "my_rating_from=8"]) {
    assert.equal(passes(movie, query), true, query);
  }
  for (const query of ["runtime_from=96", "runtime_to=94", "year_from=2000", "rating_from=8", "my_rating_to=7"]) {
    assert.equal(passes(movie, query), false, query);
  }
});

test("a range reads like the slider shows it", () => {
  assert.equal(passes(movie, "year_from=2010&year_to=1990"), true);
  // 241 is the open stop of the slider, "240+ min".
  assert.equal(passes({ ...movie, runtime: 240 }, "runtime_from=241"), true);
});

test("runtime leaves shows alone and status leaves movies alone", () => {
  assert.equal(passes(show, "runtime_to=90"), true);
  assert.equal(passes(movie, "status=Canceled"), true);
  assert.equal(passes(show, "status=Canceled"), false);
  assert.equal(passes(show, "status=Canceled&status=Ended"), true);
});

test("an active filter hides titles without a value", () => {
  assert.equal(passes({ ...movie, runtime: null }, "runtime_to=90"), false);
  assert.equal(passes({ ...show, rating: null }, "rating_from=2"), false);
  assert.equal(passes({ ...movie, language: null }, "lang=fr"), false);
  for (const query of ["year_from=1900", "genre=Action", "watched=unwatched"]) assert.equal(passes(person, query), false, query);
});

test("one of several choices is enough, excluded ones never pass, and filters add up", () => {
  assert.equal(passes(movie, "genre=Drama&genre=Action"), true);
  assert.equal(passes(movie, "genre=Drama"), false);
  assert.equal(passes(movie, "exclude_genre=Action"), false);
  assert.equal(passes(movie, "exclude_genre=Drama&lang=fr"), true);
  assert.equal(passes({ ...movie, language: null }, "exclude_lang=fr"), true);
  assert.equal(passes(movie, "genre=Action&year_from=2005"), false);
});

test("watched or not comes from the card, not from the list", () => {
  assert.equal(passes(movie, "watched=watched", true), true);
  assert.equal(passes(movie, "watched=unwatched", true), false);
  assert.equal(passes(movie, "watched=unwatched&watched=watched", true), true);
});

test("a card's values come from the list item", () => {
  const values = filterValues({ type: "series", release_date: "2019-05-01", tmdb_rating: 8.1, user_rating: 7.5, genres: ["Action & Adventure", "Adventure", "Drama"], status: "Ended", original_language: "ko" });
  assert.deepEqual(values, { type: "series", runtime: null, year: 2019, rating: 8.1, myRating: 8, genres: ["Action", "Adventure", "Drama"], status: "Ended", language: "ko" });
  assert.equal(filterValues({ type: "person" }).year, null);
});
