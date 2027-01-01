import assert from "node:assert/strict";
import test from "node:test";

import { STREAMING_SERVICES, serviceChoices, serviceNames } from "../src/lib/streaming-services.ts";

const netflix = { id: "8", name: "Netflix", logo: "/n.jpg" };
const prime = { id: "9", name: "Amazon Prime Video", logo: null };
const arte = { id: "234", name: "Arte", logo: null };

test("picked services come first, the rest keep their order", () => {
  const choices = serviceChoices([netflix, prime, arte], new Set(["234"]));
  assert.deepEqual(choices.map((s) => s.name), ["Arte", "Netflix", "Amazon Prime Video"]);
  assert.ok(choices.every((s) => s.listed));
});

test("a picked service missing from the list stays removable, by name if it is known", () => {
  const choices = serviceChoices([netflix], new Set(["15", "219"]));
  assert.deepEqual(choices.map(({ id, name, listed }) => [id, name, listed]), [
    ["15", "Hulu", false], ["219", "#219", false], ["8", "Netflix", true],
  ]);
});

test("a picked service keeps the name it had in another country's list", () => {
  assert.equal(serviceChoices([netflix], new Set(["234"]), "", serviceNames([arte]))[0].name, "Arte");
});

test("the search ignores case and surrounding spaces", () => {
  assert.deepEqual(serviceChoices([netflix, prime, arte], new Set(["8"]), " AR ").map((s) => s.name), ["Arte"]);
});

test("a plus sign at the end finds services TMDB spells without it", () => {
  const services = [netflix, { id: "337", name: "Disney Plus", logo: null }, { id: "350", name: "Apple TV", logo: null }];
  assert.deepEqual(serviceChoices(services, new Set(), "disney+").map((s) => s.id), ["337"]);
  assert.deepEqual(serviceChoices(services, new Set(), "Apple TV+").map((s) => s.id), ["350"]);
});

test("TMDB's names win, and the best-known services have one without TMDB", () => {
  assert.equal(serviceNames([prime])["9"], "Amazon Prime Video");
  assert.equal(serviceNames([])["9"], "Prime Video");
  assert.equal(Object.keys(serviceNames([])).length, STREAMING_SERVICES.length);
});
