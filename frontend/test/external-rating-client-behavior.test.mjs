import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";
import test from "node:test";
import vm from "node:vm";

// BEL-83: behavioural coverage for client-drawn cards. The real card templates
// are lifted from the page sources and rendered, then the real
// external-ratings-client.js runs against a minimal DOM stand-in.

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const read = (...p) => readFile(path.join(root, ...p), "utf8");
const esc = (s) => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");

const CARDS = {
  index: { file: ["src", "pages", "index.astro"], scope: { item: { tmdb_id: 603 }, isSeries: false }, key: "m603" },
  "next-up": { file: ["src", "pages", "next-up.astro"], scope: { item: { show_tmdb_id: 1399 } }, key: "s1399" },
  list: { file: ["src", "pages", "list", "[id].astro"], scope: {}, key: "m550", card: { mediaType: "movie", tmdbId: "550" } },
};

// Evaluate the real `<div ... class="ext-rate ...">...</div>` template literal for a rating.
async function renderCard(name, rating) {
  const src = await read(...CARDS[name].file);
  const line = src.split("\n").find((l) => l.includes('class="ext-rate'));
  assert.ok(line, `${name}: ext-rate template present`);
  const tpl = line.slice(line.indexOf("<div"), line.lastIndexOf("</div>") + 6);
  const scope = { esc, rating, ...CARDS[name].scope };
  return new Function(...Object.keys(scope), "return `" + tpl + "`;")(...Object.values(scope));
}

class FakeEl {
  constructor(html, card) {
    const open = html.slice(0, html.indexOf(">") + 1);
    this.dataset = {};
    for (const [, k, v] of open.matchAll(/data-([\w-]+)="([^"]*)"/g)) this.dataset[k.replace(/-(\w)/g, (_, c) => c.toUpperCase())] = v;
    this.classes = new Set(open.match(/class="([^"]*)"/)[1].split(/\s+/).filter(Boolean));
    this.classList = { remove: (...c) => c.forEach((x) => this.classes.delete(x)), contains: (c) => this.classes.has(c) };
    this.innerHTML = html.slice(open.length, html.lastIndexOf("</div>"));
    this._card = card;
  }
  get textContent() { return this.innerHTML.replace(/<[^>]*>/g, ""); }
  get hidden() { return this.classes.has("hidden"); }
  querySelector(sel) { return sel === ".ext-rt" && this.innerHTML.includes('class="ext-rt') ? {} : null; }
  closest(sel) { return sel === "[data-card]" ? this._card ?? null : null; }
}

async function runClient(el, data, responses = {}) {
  const js = await read("public", "external-ratings-client.js");
  const fetched = [];
  const observed = [];
  let ioCb;
  let scan;
  const sandbox = {
    window: { __extRatings: data },
    document: { querySelectorAll: () => [el].filter((e) => !e.dataset.extSeen), addEventListener() {}, documentElement: {} },
    MutationObserver: class { constructor(cb) { scan = cb; } observe() {} },
    IntersectionObserver: class { constructor(cb) { ioCb = cb; } observe(t) { observed.push(t); } unobserve() {} },
    fetch: async (url) => {
      fetched.push(url);
      const body = responses[url];
      return { ok: body !== undefined, json: async () => body };
    },
    Promise, Math, Number, String, Set, Map,
  };
  vm.runInNewContext(js, sandbox);
  const reveal = async () => { for (const t of observed) await ioCb([{ isIntersecting: true, target: t }]); await new Promise((r) => setTimeout(r, 0)); await new Promise((r) => setTimeout(r, 0)); };
  return { fetched, observed, reveal, rescan: scan };
}

const meta = { name: "IMDb", fmt: "dec", prefix: "IMDb " };
const base = (over = {}) => ({ source: "imdb", showTmdb: true, values: {}, stale: [], missing: [], meta, ...over });

for (const name of Object.keys(CARDS)) {
  const { key, card } = CARDS[name];
  const mk = async (rating, tweak) => {
    const html = await renderCard(name, rating);
    const cardEl = card ? { dataset: card } : null;
    return new FakeEl(html, cardEl);
  };

  // Pages compute `rating = item.tmdb_rating ? formatRating(..) : null`, so null/0 TMDB scores reach the template as null.
for (const tmdb of [null, 0]) {
    const rating = tmdb ? String(tmdb) : null;
    test(`${name}: card with tmdb_rating ${JSON.stringify(tmdb)} shows cached external rating`, async () => {
      const el = await mk(rating);
      assert.ok(el.hidden, "starts hidden without TMDB score");
      await runClient(el, base({ values: { [key]: 8.7 } }));
      assert.ok(!el.hidden, "badge revealed");
      assert.match(el.innerHTML, /ext-rt/);
      assert.match(el.innerHTML, /IMDb 8\.7/);
      assert.doesNotMatch(el.innerHTML, /★/, "no TMDB star when there is no TMDB score");
    });
  }

  test(`${name}: uncached title is looked up, fetched on view and rendered`, async () => {
    const el = await mk(null);
    const kind = key[0] === "m" ? "movie" : "show";
    const url = `/api/proxy/external-ratings/${kind}/${key.slice(1)}`;
    const c = await runClient(el, base(), { [url]: { ratings: { imdb: { value: 7.2 } } } });
    assert.ok(!el.hidden);
    assert.match(el.innerHTML, /…/, "pending placeholder first");
    assert.equal(c.observed.length, 1, "observed for lazy fetch");
    await c.reveal();
    assert.deepEqual(c.fetched, [url]);
    assert.match(el.innerHTML, /IMDb 7\.2/);
    assert.doesNotMatch(el.innerHTML, /animate-pulse/);
  });

  test(`${name}: TMDB-only appearance keeps the star and no external badge when source missing`, async () => {
    const el = await mk("7.4");
    await runClient(el, base({ showTmdb: false, missing: [key] }));
    assert.ok(!el.hidden);
    assert.match(el.innerHTML, /★/);
    assert.match(el.innerHTML, /7\.4/);
    assert.doesNotMatch(el.innerHTML, /ext-rt/);
  });

  test(`${name}: failed lookup with no TMDB score falls back to dash, not endless pending`, async () => {
    const el = await mk(null);
    const c = await runClient(el, base());
    await c.reveal();
    assert.doesNotMatch(el.innerHTML, /animate-pulse/);
    assert.match(el.innerHTML, /–/);
  });
}

test("TMDB score shown alongside external value when showTmdb is on", async () => {
  const el = new FakeEl(await renderCard("index", "7.9"));
  await runClient(el, base({ values: { m603: 8.1 } }));
  assert.match(el.innerHTML, /★<\/span>7\.9/);
  assert.match(el.innerHTML, /IMDb 8\.1/);
});

// BEL-86: localized TMDB decimals must survive the client re-render.
for (const [label, rating] of [["comma", "8,5"], ["dot", "8.5"]]) {
  for (const showTmdb of [true, false]) {
    test(`TMDB ${label} decimal preserved (showTmdb=${showTmdb}, selected source missing)`, async () => {
      const el = new FakeEl(await renderCard("index", rating));
      await runClient(el, base({ showTmdb, missing: ["m603"] }));
      assert.match(el.innerHTML, new RegExp("★</span>" + rating.replace(".", "\\.")));
      assert.doesNotMatch(el.innerHTML, /★<\/span>8</);
    });
  }
  test(`TMDB ${label} decimal preserved alongside cached external value`, async () => {
    const el = new FakeEl(await renderCard("index", rating));
    await runClient(el, base({ values: { m603: 8.1 } }));
    assert.match(el.innerHTML, new RegExp("★</span>" + rating.replace(".", "\\.") + "</span>"));
    assert.match(el.innerHTML, /IMDb 8\.1/);
  });
}

test("TMDB rating is HTML-escaped when re-rendered", async () => {
  const el = new FakeEl(await renderCard("index", "8,5"));
  el.dataset.tmdbRating = '8,5"><img src=x>';
  await runClient(el, base({ missing: ["m603"] }));
  assert.doesNotMatch(el.innerHTML, /<img/);
});

// BEL-99: poster pills keep a dark background in both themes. Values and
// placeholders must use fixed foregrounds rather than theme-remapped zinc.
for (const state of ['cached', 'missing', 'pending']) {
  test(`poster ${state} foreground and repeated scans stay stable`, async () => {
    const el = new FakeEl(await renderCard('index', '7.9'));
    const data = base(state === 'cached' ? { values: { m603: 8.1 } } : state === 'missing' ? { missing: ['m603'] } : {});
    const client = await runClient(el, data);
    const initial = el.innerHTML;
    for (let i = 0; i < 10; i++) client.rescan();
    assert.equal(el.innerHTML, initial);
    assert.equal((el.innerHTML.match(/class="ext-rt /g) || []).length, 1);
    assert.match(el.innerHTML, state === 'pending' ? /text-white\/70 animate-pulse/ : /text-white/);
    assert.doesNotMatch(el.innerHTML, /text-zinc-/);
    if (state === 'pending') {
      await client.reveal();
      client.rescan();
      assert.equal((el.innerHTML.match(/class="ext-rt /g) || []).length, 1);
      assert.match(el.innerHTML, /text-white/);
      assert.doesNotMatch(el.innerHTML, /animate-pulse/);
    }
  });
}
