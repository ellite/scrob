import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import test from "node:test";

// With a filter set, the button row can be wider than a phone: it has to wrap instead of widening the page.
const pages = new URL("../src/pages/", import.meta.url);
const files = readdirSync(pages, { recursive: true }).filter((f) => f.endsWith(".astro"));

// Class of the innermost <div> still open at the <FilterPanel>.
function rowClass(source) {
  const at = source.search(/<FilterPanel\b/);
  if (at < 0) return null;
  const open = [];
  for (const [tag] of source.slice(0, at).matchAll(/<div\b[^>]*>|<\/div>/g)) {
    if (tag === "</div>") open.pop();
    else if (!tag.endsWith("/>")) open.push(tag);
  }
  return open.at(-1)?.match(/class="([^"]*)"/)?.[1] ?? "";
}

test("every row with a filter button may wrap", () => {
  const rows = files.map((f) => [f, rowClass(readFileSync(new URL(f, pages), "utf8"))]).filter(([, c]) => c !== null);
  assert.ok(rows.length >= 8, `found only ${rows.length} pages with a filter button`);
  assert.deepEqual(rows.filter(([, c]) => !c.split(" ").includes("flex-wrap")), []);
  // A row that must not shrink never wraps next to the page title (calendar at 640 px).
  assert.deepEqual(rows.filter(([, c]) => /(^|[\s:])(flex-)?shrink-0(\s|$)/.test(c)), []);
});
