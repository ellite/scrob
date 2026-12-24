import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";
import test from "node:test";

const frontendRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

// A-Z on a list must use the backend's sort key ("The Wire" under W), not the
// raw title, and still work for cards that carry no key.
test("list A-Z sorts by the sort_title key and falls back to the title", async () => {
  const source = await readFile(path.join(frontendRoot, "src", "pages", "list", "[id].astro"), "utf8");
  assert.match(source, /data-sort-title=\{entry\.media\.sort_title\}/);
  assert.match(
    source,
    /title: \(card\) => card\.getAttribute\('data-sort-title'\) \?\? card\.getAttribute\('data-title'\) \?\? ''/,
  );
});
