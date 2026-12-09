import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { stripTypeScriptTypes } from 'node:module';
import test from 'node:test';

// Execute the production helper with a controlled backend; no TTL waits.
const source = await readFile(new URL('../src/lib/externalRatings.ts', import.meta.url), 'utf8');
const js = stripTypeScriptTypes(source
  .replace('import { api } from "./api";', 'const api = globalThis.__ratingContextApi;')
  .replace('import { ratingSourceIconHtml } from "./ratingSourceIcons";', 'const ratingSourceIconHtml = (source) => source;'));

test('fresh navigations immediately reflect source and TMDB visibility, with one lookup per request', async () => {
  let calls = 0;
  let source = 'imdb';
  let showTmdb = false;
  globalThis.__ratingContextApi = { externalRatings: { map: async () => {
    calls++;
    return { source, show_tmdb: showTmdb, values: { m1726: source === 'imdb' ? 7.9 : 94 }, stale: [], missing: [] };
  } } };
  const { ratingContext, cardBadgeHtml } = await import('data:text/javascript;base64,' + Buffer.from(js).toString('base64'));
  const locals = () => ({ token: 'same-token', settings: { rating_source: source, rating_show_tmdb: showTmdb } });
  try {
    const first = locals();
    const pending = ratingContext(first);
    assert.equal(ratingContext(first), pending);
    assert.equal((await pending).source, 'imdb');
    assert.equal(calls, 1);
    source = 'tomatometer';
    const changed = await ratingContext(locals());
    assert.equal(changed.source, 'tomatometer');
    assert.match(cardBadgeHtml(changed, '7.6', 'm1726'), /94%/);
    assert.doesNotMatch(cardBadgeHtml(changed, '7.6', 'm1726'), /★|IMDb/);
    showTmdb = true;
    const dual = await ratingContext(locals());
    assert.equal(dual.showTmdb, true);
    assert.match(cardBadgeHtml(dual, '7.6', 'm1726'), /★/);
    showTmdb = false;
    assert.equal((await ratingContext(locals())).showTmdb, false);
    source = 'tmdb';
    assert.equal(await ratingContext(locals()), null);
    source = 'imdb';
    assert.equal((await ratingContext(locals())).source, 'imdb');
    assert.equal(calls, 5);
  } finally {
    delete globalThis.__ratingContextApi;
  }
});
