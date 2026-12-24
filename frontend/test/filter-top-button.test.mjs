import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";
import test from "node:test";

import { topButtonHidden, topButtonLeft, topScrollBehavior } from "../src/lib/filterTop.ts";

const frontendRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const read = (...p) => readFile(path.join(frontendRoot, ...p), "utf8");

test("the Top button stays hidden while the filters are still below the nav", () => {
  assert.equal(topButtonHidden(300, 64, true), true);
});

test("the Top button stays hidden when the filter panel is not rendered", () => {
  assert.equal(topButtonHidden(40, 64, false), true);
});

test("the Top button appears once the filters reach the nav", () => {
  assert.equal(topButtonHidden(64, 64, true), false);
  assert.equal(topButtonHidden(-500, 64, true), false);
});

test("the Top button sits next to the content column on wide screens", () => {
  assert.equal(topButtonLeft(1200, 1600, 80), 1212);
});

test("the Top button never leaves the viewport on the right", () => {
  // Phone: the controls row spans the whole width.
  assert.equal(topButtonLeft(374, 390, 57), 317);
});

test("the Top button never leaves the viewport on the left", () => {
  assert.equal(topButtonLeft(0, 60, 80), 16);
});

test("scrolling back honours reduced motion", () => {
  assert.equal(topScrollBehavior(true), "instant");
  assert.equal(topScrollBehavior(false), "smooth");
});

test("every FilterPanel renders the Top button for its own panel", async () => {
  const panel = await read("src", "components", "FilterPanel.astro");
  assert.match(panel, /import FilterTopButton from "\.\/FilterTopButton\.astro"/);
  assert.match(panel, /<FilterTopButton filterId=\{id\} \/>/);
  const button = await read("src", "components", "FilterTopButton.astro");
  assert.match(button, /data-filter-top=\{filterId\}/);
});

test("the Top button stays readable in the light theme", async () => {
  // global.css remaps zinc-900 to the light card background; white text vanished on it.
  const button = await read("src", "components", "FilterTopButton.astro");
  const cls = button.match(/class="([^"]*)"/)[1];
  assert.match(cls, /\bbg-zinc-900\b/);
  assert.match(cls, /\btext-zinc-200\b/);
  assert.doesNotMatch(cls, /\btext-white\b/);
});

test("the Top button is measured only after it is shown", async () => {
  // A hidden button has no width, so measuring it first pushed it past the
  // right edge on phones.
  const button = await read("src", "components", "FilterTopButton.astro");
  const unhide = button.indexOf("up.hidden = topButtonHidden(");
  const bail = button.indexOf("if (up.hidden) return;");
  const measure = button.indexOf("up.offsetWidth");
  assert.ok(unhide > 0 && unhide < bail && bail < measure, "hide/show first, then measure");
});

test("the Top button is translated in every UI language", async () => {
  const button = await read("src", "components", "FilterTopButton.astro");
  assert.match(button, /aria-label=\{m\.filters_back_to_top_label\(\)\}/);
  assert.match(button, /\{m\.filters_back_to_top\(\)\}/);
  for (const lang of ["en", "fr", "pt-PT"]) {
    const messages = JSON.parse(await read("messages", `${lang}.json`));
    assert.ok(messages.filters_back_to_top, `${lang}: filters_back_to_top`);
    assert.ok(messages.filters_back_to_top_label, `${lang}: filters_back_to_top_label`);
  }
});

test("the accessible name contains the visible label (WCAG 2.5.3)", async () => {
  const button = await read("src", "components", "FilterTopButton.astro");
  // The arrow is decoration; the visible text is the translated label alone.
  assert.match(button, /<span aria-hidden="true">↑<\/span> \{m\.filters_back_to_top\(\)\}/);
  for (const lang of ["en", "fr", "pt-PT"]) {
    const messages = JSON.parse(await read("messages", `${lang}.json`));
    assert.ok(
      messages.filters_back_to_top_label.startsWith(messages.filters_back_to_top),
      `${lang}: "${messages.filters_back_to_top_label}" starts with "${messages.filters_back_to_top}"`,
    );
  }
});

test("the scroll target clears the pinned nav only once", async () => {
  // html already reserves the nav height via scroll-padding-top; adding --nav-h
  // to the scroll margin as well landed the filters one nav height too low.
  const css = await read("src", "styles", "global.css");
  assert.match(css, /scroll-padding-top:\s*var\(--nav-h/);
  const button = await read("src", "components", "FilterTopButton.astro");
  assert.match(button, /controls\.style\.scrollMarginTop = "1rem";/);
  assert.doesNotMatch(button, /scrollMarginTop[^;\n]*--nav-h/);
});
