import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";
import test from "node:test";

import { allowedRedirectLocation, redirectHeaders } from "../src/lib/proxyRedirect.ts";

const REQ = "https://scrob.example/api/proxy/media/rating-poster/tmdb/series-1?fallback=x";

test("passes a redirect to TMDB through", () => {
  const loc = "https://image.tmdb.org/t/p/w500/a.jpg";
  assert.equal(allowedRedirectLocation(loc, REQ), loc);
});

test("passes a redirect to TheTVDB through", () => {
  const loc = "https://artworks.thetvdb.com/banners/posters/1.jpg";
  assert.equal(allowedRedirectLocation(loc, REQ), loc);
});

// The rating-poster route (#377) falls back with a relative redirect to the
// plain proxied poster; refusing it turned every RPDB miss into a broken image.
test("passes the rating-poster fallback (relative image-proxy path) through", () => {
  const loc = "/api/proxy/media/image/w500/abc.jpg";
  assert.equal(allowedRedirectLocation(loc, REQ), loc);
});

test("passes a TheTVDB image-proxy fallback through", () => {
  const loc = "/api/proxy/media/image/tvdb/banners/posters/1.jpg";
  assert.equal(allowedRedirectLocation(loc, REQ), loc);
});

test("refuses an unexpected absolute host", () => {
  assert.equal(allowedRedirectLocation("https://evil.test/x.jpg", REQ), null);
});

test("refuses a protocol-relative location", () => {
  assert.equal(allowedRedirectLocation("//evil.test/api/proxy/media/image/w500/x.jpg", REQ), null);
});

test("refuses a relative location outside the image proxy", () => {
  assert.equal(allowedRedirectLocation("/login", REQ), null);
  assert.equal(allowedRedirectLocation("/api/proxy/auth/me", REQ), null);
});

test("refuses a relative path that only normalises into the image proxy", () => {
  assert.equal(allowedRedirectLocation("/api/proxy/media/image/../../auth/me", REQ), null);
});

test("refuses backslash and percent-encoded dot escapes out of the image proxy", () => {
  assert.equal(allowedRedirectLocation("/api/proxy/media/image/..\\..\\auth/me", REQ), null);
  assert.equal(allowedRedirectLocation("/api/proxy/media/image/%2e%2e/%2e%2e/auth/me", REQ), null);
});

test("refuses an absolute same-origin URL outside the image proxy", () => {
  assert.equal(allowedRedirectLocation("https://scrob.example/settings", REQ), null);
});

// The backend marks the RPDB fallback cacheable for an hour. Without that
// header the browser asked the rating-poster route again on every page load,
// and each RPDB miss waited up to 10 s on RPDB again.
test("redirect headers carry the backend's Cache-Control and nothing else", () => {
  const backend = new Headers({ "Cache-Control": "public, max-age=3600", "Set-Cookie": "a=b" });
  const h = redirectHeaders("/api/proxy/media/image/w500/a.jpg", backend);
  assert.equal(h.get("Location"), "/api/proxy/media/image/w500/a.jpg");
  assert.equal(h.get("Cache-Control"), "public, max-age=3600");
  assert.equal(h.get("Set-Cookie"), null);
});

test("redirect headers without a backend Cache-Control set none", () => {
  const h = redirectHeaders("https://image.tmdb.org/t/p/w500/a.jpg", new Headers());
  assert.equal(h.get("Location"), "https://image.tmdb.org/t/p/w500/a.jpg");
  assert.equal(h.has("Cache-Control"), false);
});

// The helpers above only matter if the catch-all proxy really uses them; an
// Astro route cannot be imported here, so check its source instead.
test("the catch-all proxy forwards redirects through both helpers", async () => {
  const frontendRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
  const source = await readFile(path.join(frontendRoot, "src", "pages", "api", "proxy", "[...path].ts"), "utf8");
  assert.match(source, /const allowed = allowedRedirectLocation\(location, request\.url\);/);
  assert.match(source, /headers: redirectHeaders\(allowed, res\.headers\)/);
  assert.doesNotMatch(source, /new URL\(location\)/);
});
