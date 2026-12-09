import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";
import test from "node:test";
import vm from "node:vm";

// BEL-90: SSR badge HTML escapes the TMDB rating; dynamic keys are validated before fetch paths.

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const read = (...p) => readFile(path.join(root, ...p), "utf8");

async function loadLib() {
  const src = await read("src", "lib", "externalRatings.ts");
  const grab = (re) => {
    const m = src.match(re);
    assert.ok(m, `missing ${re}`);
    return m[0];
  };
  const code = [
    grab(/const escapeHtml = [\s\S]*?;\n/),
    grab(/export const TMDB_STAR_HTML = [\s\S]*?<\/span>`;/),
    grab(/export const isValidRatingKey = [^\n]*/),
  ].join("\n")
    .replace(/\(s: string\)/, "(s)").replace(/\(rating: string\)/, "(rating)")
    .replace(/\(key: unknown\): key is string/, "(key)")
    .replace(/export const /g, "const ") + "\n({ TMDB_STAR_HTML, isValidRatingKey });";
  return vm.runInNewContext(code);
}

test("TMDB star html escapes the rating", async () => {
  const { TMDB_STAR_HTML } = await loadLib();
  const html = TMDB_STAR_HTML('<img src=x onerror=alert(1)>"\'&');
  assert.ok(!html.includes("<img"));
  assert.match(html, /&lt;img src=x onerror=alert\(1\)&gt;&quot;&#39;&amp;/);
  assert.match(TMDB_STAR_HTML("7.8"), /★<\/span>7\.8<\/span>$/);
});

test("rating keys must be m/s plus digits", async () => {
  const { isValidRatingKey } = await loadLib();
  for (const ok of ["m603", "s1399"]) assert.equal(isValidRatingKey(ok), true, ok);
  for (const bad of ["", "m", "x12", "m12/../../admin", "m12?x=1", "m1 2", "s-1", "m1e5", "M5", null, undefined, 5]) {
    assert.equal(isValidRatingKey(bad), false, String(bad));
  }
});

test("client script refuses invalid keys before fetching", async () => {
  const src = await read("public", "external-ratings-client.js");
  assert.match(src, /const validKey = \(k\) => typeof k === "string" && \/\^\[ms\]\\d\{1,12\}\$\/\.test\(k\);/);
  assert.match(src, /function fetchTitle\(key\) \{\n\s+if \(!validKey\(key\)\) return Promise\.resolve\(\);/);
  assert.match(src, /if \(!validKey\(key\)\) return;/);
});
