import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";
import test from "node:test";

import { companyLinks } from "../src/lib/companies.ts";

const frontendRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

test("every company is kept, in API order, not only the first three", () => {
  const entries = [1, 2, 3, 4, 5].map((id) => ({ id, name: `Studio ${id}`, logo_path: `/logo${id}.png` }));
  assert.deepEqual(companyLinks(entries, "studio").map((c) => c.name), ["Studio 1", "Studio 2", "Studio 3", "Studio 4", "Studio 5"]);
});

test("a company without a logo is kept and shown by name", () => {
  const out = companyLinks([
    { id: 7, name: "No Logo Pictures", logo_path: null },
    { id: 8, name: "Logo Films", logo_path: "/l.png" },
    { id: 9, name: "Empty Logo", logo_path: "" },
  ], "studio");
  assert.deepEqual(out, [
    { name: "No Logo Pictures", logo: null, href: "/studio/7" },
    { name: "Logo Films", logo: "/l.png", href: "/studio/8" },
    { name: "Empty Logo", logo: null, href: "/studio/9" },
  ]);
});

test("networks link to the network page", () => {
  assert.equal(companyLinks([{ id: 49, name: "HBO", logo_path: "/hbo.png" }], "network")[0].href, "/network/49");
});

test("no link without a real id", () => {
  const out = companyLinks([
    { id: null, name: "Null Id" },
    { name: "Missing Id" },
    { id: 0, name: "Zero Id" },
    { id: -3, name: "Negative Id" },
    { id: 1.5, name: "Fraction Id" },
  ], "network");
  assert.deepEqual(out.map((c) => c.href), [null, null, null, null, null]);
  assert.equal(out.length, 5);
});

test("entries without a name are dropped and names are trimmed", () => {
  const out = companyLinks([null, undefined, { id: 1, name: "" }, { id: 2, name: "   " }, { id: 3, name: null }, { id: 4, name: "  NDR " }], "network");
  assert.deepEqual(out, [{ name: "NDR", logo: null, href: "/network/4" }]);
});

test("a missing list gives no companies", () => {
  assert.deepEqual(companyLinks(null, "studio"), []);
  assert.deepEqual(companyLinks(undefined, "network"), []);
});

const pages = {
  "media/[type]/[id].astro": /<CompanyLinks entries=\{item\.production_companies\} kind="studio" \/>/,
  "show/[id].astro": /<CompanyLinks entries=\{show\.networks\} kind="network" \/>/,
  "show/tvdb/[id].astro": /<CompanyLinks entries=\{show\.networks\?\.length \? show\.networks : \[\{ name: show\.network \}\]\} kind="network" \/>/,
};

for (const [page, usage] of Object.entries(pages)) {
  test(`${page} shows all studios or networks through CompanyLinks`, async () => {
    const source = await readFile(path.join(frontendRoot, "src", "pages", page), "utf8");
    assert.match(source, usage);
    assert.doesNotMatch(source, /filter\(\w+ => \w+\.logo_path\)\.slice\(0, 3\)/);
  });
}

test("CompanyLinks renders the logo when there is one, else the name, and links only with an href", async () => {
  const source = await readFile(path.join(frontendRoot, "src", "components", "CompanyLinks.astro"), "utf8");
  assert.match(source, /companyLinks\(entries, kind\)/);
  assert.match(source, /c\.logo\s*\n?\s*\? <div class="logo-swatch[^]*<img src=\{c\.logo\}/);
  assert.match(source, /: <div class="bg-zinc-900\/40[^]*\{c\.name\}<\/span>/);
  assert.match(source, /c\.href\s*\n?\s*\? <a href=\{c\.href\}/);
});
