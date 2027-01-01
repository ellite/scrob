import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";
import test from "node:test";

const frontendRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const read = async () =>
  (await readFile(path.join(frontendRoot, "src", "components", "HistoryView.astro"), "utf8")).replace(/\r\n/g, "\n");

// #406: the "Change date" button of the history multi-select bar.
test("the Change date button announces the row it opens", async () => {
  const src = await read();
  const button = src.match(/<button id="history-select-redate"[^>]*>/)?.[0] ?? "";
  assert.match(button, /aria-expanded="false"/);
  assert.match(button, /aria-controls="history-redate-panel"/);
  assert.match(src, /id="history-redate-panel"/);
  // The state follows the row: set in the one function that shows and hides it.
  assert.match(src, /function showRedate\(on: boolean\) \{[\s\S]*?redateBtn\?\.setAttribute\('aria-expanded', String\(on\)\);/);
});

test("Escape in the date row closes only the row and returns focus to the button", async () => {
  const src = await read();
  const handler = src.match(/redatePanel\?\.addEventListener\('keydown', \(e\) => \{([\s\S]*?)\n  \}\);/)?.[1] ?? "";
  assert.match(handler, /e\.key !== 'Escape'/);
  assert.match(handler, /showRedate\(false\)/);
  // The document-level Escape leaves select mode; it must not also fire here.
  assert.match(handler, /e\.stopPropagation\(\)/);
  assert.match(handler, /redateBtn\?\.focus\(\)/);
});

test("the selection bar wraps instead of overflowing a 390 px screen in fr and pt-PT", async () => {
  const src = await read();
  const bar = src.match(/<div\s+id="history-select-bar"\s+class="([^"]*)"/)?.[1] ?? "";
  assert.match(bar, /\bflex-wrap\b/);
  assert.match(bar, /\bw-max\b/);
  assert.match(bar, /max-w-\[calc\(100vw-1rem\)\]/);
});
