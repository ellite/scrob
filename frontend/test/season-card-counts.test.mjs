import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";
import test from "node:test";

const frontendRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const read = (...parts) => readFile(path.join(frontendRoot, ...parts), "utf8");

for (const page of ["show/[id].astro", "show/tvdb/[id].astro"]) {
  test(`${page} shows the real collected episode count next to the season's episode count`, async () => {
    const source = await read("src", "pages", page);
    // Only for a signed-in user and only when the backend sent the count -
    // never derived from collection_pct.
    assert.match(
      source,
      /\{user && seasonState\.collected_count != null && <span data-season-collected[^>]*>· \{m\.show_season_collected_count\(\{ count: seasonState\.collected_count \}\)\}<\/span>\}/,
    );
    const label = source.indexOf("m.show_episode_count_label(");
    const count = source.indexOf("data-season-collected");
    assert.ok(label > 0 && count > label, "collected count follows the episode count label");
    assert.ok(source.indexOf("</span>", label) > count, "collected count sits inside the episode count badge");
  });
}

test("SeasonState carries the optional collected_count", async () => {
  const source = await read("src", "lib", "api.ts");
  const block = source.slice(source.indexOf("export interface SeasonState"));
  assert.match(block.slice(0, block.indexOf("}")), /collected_count\?: number;/);
});

test("MediaCard shows the airing status only on whole-show cards", async () => {
  const source = await read("src", "components", "MediaCard.astro");
  assert.match(source, /import \{ showStatusLabel \} from "\.\.\/lib\/labels";/);
  assert.match(
    source,
    /const showStatus = item\.type === "series" && item\.season_number == null && item\.status \? showStatusLabel\(item\.status\) : null;/,
  );
  // Both info variants (linked and unlinked card) render it.
  const lines = source.match(/\{showStatus && <p data-show-status[^>]*>\{showStatus\}<\/p>\}/g) ?? [];
  assert.equal(lines.length, 2);
});

test("every language file has the collected count text with its placeholder", async () => {
  for (const lang of ["en", "fr", "pt-PT"]) {
    const messages = JSON.parse(await read("messages", `${lang}.json`));
    assert.match(messages.show_season_collected_count ?? "", /\{count\}/, lang);
  }
});
