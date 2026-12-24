import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";
import test from "node:test";

const frontendRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const repoRoot = path.resolve(frontendRoot, "..");
const pagePath = path.join(frontendRoot, "src", "pages", "list", "[id].astro");

// The list page sends a selection in chunks; a chunk larger than the bulk
// endpoint accepts would fail with 422 for big lists.
test("list select mode chunks at the bulk endpoint's item_ids limit", async () => {
  const page = await readFile(pagePath, "utf8");
  const router = await readFile(path.join(repoRoot, "backend", "routers", "lists.py"), "utf8");
  const chunk = /const BULK_CHUNK = (\d+);/.exec(page);
  const limit = /item_ids: list\[int\] = Field\(min_length=1, max_length=(\d+)\)/.exec(router);
  assert.ok(chunk, "page defines BULK_CHUNK");
  assert.ok(limit, "ListItemsBulk limits item_ids");
  assert.equal(chunk[1], limit[1]);
  assert.match(page, /cards\.slice\(i, i \+ BULK_CHUNK\)/);
});

// A move or remove drops only the cards the backend reports as deleted, so a
// card is never hidden for an item that is still on the list.
test("list select mode removes only cards listed in removed_ids", async () => {
  const page = await readFile(pagePath, "utf8");
  assert.match(page, /r\.removed_ids \|\| \[\]\)\.forEach/);
  assert.match(page, /doneCards\.filter\(\(c\) => removedIds\.has\(Number\(c\.dataset\.itemId\)\)\)/);
});

test("every list_* message the select mode uses exists in en, fr and pt-PT", async () => {
  const page = await readFile(pagePath, "utf8");
  const start = page.indexOf("// --- Select mode");
  assert.ok(start > 0, "select mode script block");
  const used = new Set([...page.slice(start).matchAll(/m\.(list_[a-z_]+)\(/g)].map((x) => x[1]));
  used.add("list_select");
  used.add("list_select_all");
  assert.ok(used.size > 10);
  for (const lang of ["en", "fr", "pt-PT"]) {
    const messages = JSON.parse(await readFile(path.join(frontendRoot, "messages", `${lang}.json`), "utf8"));
    for (const key of used) assert.ok(key in messages, `${lang}.json has ${key}`);
  }
});
