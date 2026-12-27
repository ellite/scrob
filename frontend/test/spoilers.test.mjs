import assert from "node:assert/strict";
import test from "node:test";

import { spoiler, spoilerClasses } from "../src/lib/spoilers.ts";

test("only unwatched items are marked", () => {
  assert.equal(spoiler(false, "overview"), "overview");
  assert.equal(spoiler(undefined, "title"), "title");
  assert.equal(spoiler(true, "overview"), undefined);
});

test("html classes follow the enabled settings", () => {
  assert.equal(spoilerClasses(null), "");
  assert.equal(spoilerClasses({ overviews: true, images: false, comments: true }), "spoil-overview spoil-comments");
});
