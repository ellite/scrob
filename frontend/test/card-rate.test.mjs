import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";
import test from "node:test";

import { applyRateButtonState, canRateFromCard, cardRateHeader, RATE_VALUE_CLASS } from "../src/lib/cardRateHeader.ts";

const frontendRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const source = (file) => readFile(path.join(frontendRoot, "src", file), "utf8");

// ── Which cards get a Rate button ────────────────────────────────────────────

test("movies and whole shows are rateable with a TMDB or local id", () => {
  assert.equal(canRateFromCard({ type: "movie", title: "M", tmdb_id: 603 }), true);
  assert.equal(canRateFromCard({ type: "movie", title: "M", id: 7 }), true);
  assert.equal(canRateFromCard({ type: "series", title: "S", tmdb_id: 1399 }), true);
  assert.equal(canRateFromCard({ type: "series", title: "S", id: 9, tmdb_id: null }), true);
});

test("a card without any usable id gets no Rate button", () => {
  assert.equal(canRateFromCard({ type: "movie", title: "M" }), false);
  for (const id of [0, -1, 1.5, NaN, Infinity]) {
    assert.equal(canRateFromCard({ type: "movie", title: "M", id, tmdb_id: id }), false);
  }
});

test("season cards get no Rate button (they carry the show's rating)", () => {
  assert.equal(canRateFromCard({ type: "series", title: "S", tmdb_id: 1399, season_number: 2 }), false);
  assert.equal(canRateFromCard({ type: "series", title: "S", tmdb_id: 1399, season_number: 0 }), false);
});

test("an episode needs its own id", () => {
  assert.equal(canRateFromCard({ type: "episode", title: "E", id: 21 }), true);
  assert.equal(canRateFromCard({ type: "episode", title: "E", tmdb_id: 63056, show_tmdb_id: 1399, season_number: 1 }), true);
  // Without a season the card shows the show, and tmdb_id isn't the episode's.
  assert.equal(canRateFromCard({ type: "episode", title: "E", tmdb_id: 63056, show_tmdb_id: 1399 }), false);
  assert.equal(canRateFromCard({ type: "episode", title: "E", season_number: 1 }), false);
});

test("an episode row carrying its show's TMDB id is not rateable", () => {
  // /media/airing-today/collected: id null, tmdb_id = the show's, season set.
  assert.equal(canRateFromCard({ type: "episode", title: "E", id: null, tmdb_id: 1399, show_tmdb_id: 1399, season_number: 8 }), false);
  // Show unknown: can't tell whose id it is, so no button either.
  assert.equal(canRateFromCard({ type: "episode", title: "E", tmdb_id: 63056, season_number: 1 }), false);
  // Its own local id is enough.
  assert.equal(canRateFromCard({ type: "episode", title: "E", id: 21, tmdb_id: 1399, show_tmdb_id: 1399, season_number: 8 }), true);
});

test("people and collections are never rateable", () => {
  assert.equal(canRateFromCard({ type: "person", title: "P", tmdb_id: 1 }), false);
  assert.equal(canRateFromCard({ type: "collection", title: "C", tmdb_id: 1 }), false);
});

// ── Popover header ───────────────────────────────────────────────────────────

test("an episode header names the show, with SxxExx and the episode title", () => {
  assert.deepEqual(
    cardRateHeader({ type: "episode", title: "Pilot", show_title: "Lost" }, "S01E01", "/api/proxy/p.jpg"),
    { title: "Lost", subtitle: "S01E01 · Pilot", poster: "/api/proxy/p.jpg" },
  );
});

test("an episode without its show title falls back to the episode and SxxExx", () => {
  assert.deepEqual(
    cardRateHeader({ type: "episode", title: "Pilot", show_title: null }, "S01E01", null),
    { title: "Pilot", subtitle: "S01E01", poster: "" },
  );
  assert.deepEqual(cardRateHeader({ type: "episode", title: "Pilot" }, null, null), { title: "Pilot", subtitle: "", poster: "" });
});

test("a movie or show header is just its title", () => {
  assert.deepEqual(cardRateHeader({ type: "movie", title: "Heat" }, null, "/p.jpg"), { title: "Heat", subtitle: "", poster: "/p.jpg" });
});

// ── Updating the button and badge after rating ───────────────────────────────

// Just enough DOM for applyRateButtonState.
class FakeEl {
  constructor(tag, attrs = {}) {
    this.tagName = tag;
    this.attrs = { ...attrs };
    this.dataset = {};
    this.children = [];
    this.parent = null;
    this.textContent = "";
    this.title = "";
    this.classes = new Set();
    this.ownerDocument = { createElement: (t) => new FakeEl(t) };
    const self = this;
    this.classList = {
      add: (...c) => c.forEach((x) => self.classes.add(x)),
      remove: (...c) => c.forEach((x) => self.classes.delete(x)),
      toggle: (c, force) => (force ? self.classes.add(c) : self.classes.delete(c)),
      contains: (c) => self.classes.has(c),
    };
  }
  set className(v) { this.classes = new Set(v.split(/\s+/).filter(Boolean)); }
  get className() { return [...this.classes].join(" "); }
  appendChild(el) { el.parent = this; this.children.push(el); return el; }
  remove() { if (this.parent) this.parent.children = this.parent.children.filter((c) => c !== this); this.parent = null; }
  setAttribute(k, v) { this.attrs[k] = v; }
  matches(sel) {
    if (sel === "svg" || sel === "span") return this.tagName === sel;
    const attr = /^\[([\w-]+)\]$/.exec(sel)?.[1];
    return attr ? attr in this.attrs : false;
  }
  all(sel) { return this.children.flatMap((c) => [...(c.matches(sel) ? [c] : []), ...c.all(sel)]); }
  querySelector(sel) { return this.all(sel)[0] ?? null; }
  querySelectorAll(sel) { return this.all(sel); }
  closest(sel) { let n = this; while (n && !n.matches(sel)) n = n.parent; return n; }
}

function cardWithRateButton({ compact, rated = false, badge = true }) {
  const card = new FakeEl("div", { "data-card": "" });
  let badgeEl = null;
  if (badge) {
    badgeEl = card.appendChild(new FakeEl("div", { "data-user-rating-badge": "" }));
    if (!rated) badgeEl.classList.add("hidden");
    badgeEl.appendChild(new FakeEl("span", { "data-user-rating-value": "" })).textContent = rated ? "6" : "";
  }
  const bar = card.appendChild(new FakeEl("div"));
  const btn = bar.appendChild(new FakeEl("button"));
  if (compact) btn.dataset.rateCompact = "true";
  btn.className = rated ? "bg-amber-500/20 text-amber-400" : compact ? "bg-zinc-900 text-zinc-400" : "bg-zinc-800 text-zinc-500";
  btn.appendChild(new FakeEl("svg"));
  btn.appendChild(new FakeEl("span")).textContent = rated ? "6.0" : "Rate";
  if (rated) btn.appendChild(new FakeEl("span")).textContent = "6.0";
  return { btn, badgeEl };
}

const SET = { label: "8.0", title: "Your rating: 8.0/10", badge: "8" };
const CLEAR = { label: "Rate", title: "Rate this", badge: "" };

test("rating from a card fills its button and shows the poster badge", () => {
  const { btn, badgeEl } = cardWithRateButton({ compact: true });
  applyRateButtonState(btn, 8, SET);
  assert.equal(btn.dataset.userRating, "8");
  assert.equal(btn.dataset.state, "active");
  assert.ok(btn.classList.contains("bg-amber-500/20"));
  assert.ok(!btn.classList.contains("bg-zinc-900"));
  assert.ok(!btn.classList.contains("hover:bg-amber-500/40"), "card buttons keep their own hover");
  assert.equal(btn.querySelector("svg").attrs.fill, "currentColor");
  assert.equal(btn.title, SET.title);
  const spans = btn.querySelectorAll("span");
  assert.equal(spans.length, 2, "hidden word label plus a visible value");
  assert.equal(spans[0].textContent, "8.0");
  assert.equal(spans[1].textContent, "8.0");
  assert.equal(spans[1].className, RATE_VALUE_CLASS.card);
  assert.ok(!badgeEl.classList.contains("hidden"));
  assert.equal(badgeEl.querySelector("[data-user-rating-value]").textContent, "8");
});

test("removing the rating on a card empties its button and hides the badge", () => {
  const { btn, badgeEl } = cardWithRateButton({ compact: true, rated: true });
  applyRateButtonState(btn, null, CLEAR);
  assert.equal(btn.dataset.userRating, "");
  assert.equal(btn.dataset.state, "inactive");
  assert.ok(btn.classList.contains("bg-zinc-900"));
  assert.ok(!btn.classList.contains("bg-amber-500/20"));
  assert.equal(btn.querySelector("svg").attrs.fill, "none");
  assert.equal(btn.querySelector("span").textContent, "Rate");
  assert.equal(btn.querySelectorAll("span").length, 1, "the visible value goes with the rating");
  assert.ok(badgeEl.classList.contains("hidden"));
  assert.equal(badgeEl.querySelector("[data-user-rating-value]").textContent, "");
});

test("the detail page's button keeps its own look and mobile label", () => {
  const { btn } = cardWithRateButton({ compact: false, badge: false });
  applyRateButtonState(btn, 8, SET);
  assert.ok(btn.classList.contains("hover:bg-amber-500/40"));
  assert.ok(!btn.classList.contains("bg-zinc-800"));
  const spans = btn.querySelectorAll("span");
  assert.equal(spans.length, 2);
  assert.equal(spans[1].textContent, "8.0");

  applyRateButtonState(btn, 7, { ...SET, label: "7.0" });
  assert.equal(btn.querySelectorAll("span").length, 2, "re-rating reuses the mobile label");
  assert.equal(btn.querySelectorAll("span")[1].textContent, "7.0");

  applyRateButtonState(btn, null, CLEAR);
  assert.ok(btn.classList.contains("bg-zinc-800"));
  assert.equal(btn.querySelectorAll("span").length, 1, "the mobile label goes with the rating");
});

// ── Wiring in the components ─────────────────────────────────────────────────

test("the card action bar renders a compact Rate button only when rateable", async () => {
  const bar = await source("components/CardActionBar.astro");
  assert.match(bar, /\{rateable && \(\s*<button\s+data-action="rate"\s+data-rate-compact="true"/);
  assert.match(bar, /grid \$\{rateable \? "grid-cols-4" : "grid-cols-\[auto_auto_auto\]"\}/);
});

test("with four buttons the word labels become screen-reader text, numbers stay", async () => {
  const bar = await source("components/CardActionBar.astro");
  assert.match(bar, /const wordCls = rateable \? "sr-only" : labelCls;/);
  assert.match(bar, /<span class=\{isSeries \? labelCls : wordCls\}>\{isSeries \? `\$\{watchPct\}%` : m\.card_watched\(\)\}/);
  assert.match(bar, /<span class=\{wordCls\}>\{m\.card_lists\(\)\}/);
  assert.match(bar, /<span class=\{isSeries \? labelCls : wordCls\}>\{isSeries \? `\$\{collectionPct\}%` : m\.card_collected\(\)\}/);
  assert.match(bar, /<span class="sr-only">\{ratingLabel\}<\/span>\s*\{rated && <span class=\{RATE_VALUE_CLASS\.card\}>\{ratingLabel\}<\/span>\}/);
});

for (const card of ["components/MediaCard.astro", "components/EpisodeCard.astro"]) {
  test(`${card} passes the Rate button and the popover header`, async () => {
    const src = await source(card);
    assert.match(src, /canRateFromCard\(item\)/);
    assert.match(src, /rateable=\{rateable\}\s+userRating=\{item\.user_rating \?\? null\}/);
    for (const attr of ["title", "subtitle", "poster"]) {
      assert.match(src, new RegExp(`data-rate-${attr}=\\{rateHeader\\?\\.${attr}\\}`));
    }
  });
}

test("MediaCard keeps a hidden badge on rateable cards so a new rating can show", async () => {
  const src = await source("components/MediaCard.astro");
  assert.equal(src.match(/\{\(userRating \|\| rateable\) && \(/g)?.length, 2);
  assert.equal(src.match(/data-user-rating-badge>/g)?.length, 2);
  assert.equal(src.match(/data-user-rating-value>/g)?.length, 2);
});

test("the rating popover updates the button after saving and after removing", async () => {
  const base = await source("layouts/Base.astro");
  assert.match(base, /await apiFetch\('\/ratings', 'POST', ratingBody\);\s+if \(btn\) setRateButtonState\(btn, i\);/);
  assert.match(base, /'DELETE'\);\s+if \(btn\) setRateButtonState\(btn, null\);/);
});
