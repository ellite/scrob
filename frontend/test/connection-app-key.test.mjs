import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { appKeyPatchFields, appKeyRequestFields } from "../src/lib/appKey.ts";

const card = (typed, remove = false, connectionId = 4) => ({ typed, remove, connectionId });

test("sign-in/test: a typed key is sent trimmed", () => {
  assert.deepEqual(appKeyRequestFields(card("  new-key ")), { app_key: "new-key" });
});

test("sign-in/test: without a typed key the stored one is used via the connection", () => {
  assert.deepEqual(appKeyRequestFields(card("   ")), { connection_id: 4 });
  assert.deepEqual(appKeyRequestFields(card("", false, null)), {});
});

test("sign-in/test: 'Remove saved key' sends neither a key nor the connection", () => {
  assert.deepEqual(appKeyRequestFields(card("", true)), {});
  assert.deepEqual(appKeyRequestFields(card("typed", true)), {});
});

test("PATCH: a typed key replaces, 'Remove' clears, empty keeps", () => {
  assert.deepEqual(appKeyPatchFields(card(" new-key ")), { app_key: "new-key" });
  assert.deepEqual(appKeyPatchFields(card("", true)), { app_key: null });
  assert.deepEqual(appKeyPatchFields(card("typed", true)), { app_key: null });
  assert.deepEqual(appKeyPatchFields(card("  ")), {});
});

test("every PATCH that saves a sign-in or test result carries the card's key", () => {
  // Test and "sign in again" redeem the single-use refresh token with the
  // typed key; saving the new token without that key loses it (and Nuvio's
  // PATCH would re-validate with the old one).
  const page = readFileSync(new URL("../src/pages/connections.astro", import.meta.url), "utf8");
  const patches = page.match(/body: JSON\.stringify\(\{ token: [^\n]*\}\)/g) ?? [];
  assert.equal(patches.length, 2, patches.join("\n"));
  for (const body of patches) assert.match(body, /\.\.\.appKeyPatchFields\(/);
  const requests = page.match(/body: JSON\.stringify\(\{ (email, password, url: reauthUrl|url: u, token: t, profile_id)[^\n]*\}\)/g) ?? [];
  assert.equal(requests.length, 2, requests.join("\n"));
  for (const body of requests) assert.match(body, /\.\.\.appKeyRequestFields\(/);
});
