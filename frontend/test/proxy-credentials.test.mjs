import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";
import test from "node:test";

import { hasProxyCredentials } from "../src/lib/proxyCredentials.ts";

const frontendRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const check = (href, headers = {}) => hasProxyCredentials(new URL(href), new Headers(headers));

// #331: a device-code grant token is sent as a Bearer header by a client that
// has no Scrob session cookie; the backend accepts it outside account endpoints.
test("a Bearer token on a proxy route passes the cookie gate", () => {
  assert.equal(check("https://scrob.example/api/proxy/ratings", { Authorization: "Bearer device-access-token" }), true);
  assert.equal(check("https://scrob.example/api/proxy/lists", { Authorization: "bearer  device-access-token " }), true);
});

test("a malformed or non-Bearer Authorization header does not", () => {
  assert.equal(check("https://scrob.example/api/proxy/lists", { Authorization: "Bearer" }), false);
  assert.equal(check("https://scrob.example/api/proxy/lists", { Authorization: "Bearer   " }), false);
  assert.equal(check("https://scrob.example/api/proxy/lists", { Authorization: "Basic dXNlcjpwYXNz" }), false);
  assert.equal(check("https://scrob.example/api/proxy/lists"), false);
});

test("credentials never open pages outside the backend proxy", () => {
  assert.equal(check("https://scrob.example/connections", { Authorization: "Bearer device-access-token" }), false);
  assert.equal(check("https://scrob.example/docs", { "X-Api-Key": "key" }), false);
  assert.equal(check("https://scrob.example/api/proxyx/lists", { Authorization: "Bearer device-access-token" }), false);
});

test("API keys keep working as header and query param", () => {
  assert.equal(check("https://scrob.example/api/proxy/lists", { "X-Api-Key": "key" }), true);
  assert.equal(check("https://scrob.example/api/proxy/lists?api_key=key"), true);
});

test("the middleware gate uses the shared credential check", async () => {
  const source = await readFile(path.join(frontendRoot, "src", "middleware.ts"), "utf8");
  assert.match(source, /hasProxyCredentials\(context\.url, context\.request\.headers\)/);
  assert.match(source, /\(hasProxyCredential \|\| isStaticAsset/);
});
