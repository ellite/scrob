import assert from "node:assert/strict";
import test from "node:test";

import { HOME_SECTION_KEYS, resolveHomeSections } from "../src/lib/homeSections.ts";

test("no saved layout keeps the default order, all visible", () => {
  const out = resolveHomeSections(null);
  assert.deepEqual(out.map((s) => s.key), [...HOME_SECTION_KEYS]);
  assert.ok(out.every((s) => s.visible));
});

test("saved order wins, unknown and repeated keys are dropped", () => {
  const out = resolveHomeSections([
    { key: "airing_today", visible: true },
    { key: "bogus", visible: true },
    { key: "next_up", visible: false },
    { key: "airing_today", visible: false },
  ]);
  assert.deepEqual(out.slice(0, 2), [
    { key: "airing_today", visible: true },
    { key: "next_up", visible: false },
  ]);
  assert.equal(out.length, HOME_SECTION_KEYS.length);
});

test("sections missing from an older saved list are appended visible", () => {
  const out = resolveHomeSections([{ key: "discover", visible: false }]);
  assert.equal(out[0].key, "discover");
  assert.deepEqual(
    out.slice(1).map((s) => s.key),
    HOME_SECTION_KEYS.filter((k) => k !== "discover"),
  );
  assert.ok(out.slice(1).every((s) => s.visible));
});
