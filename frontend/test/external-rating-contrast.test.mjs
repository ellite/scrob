import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { stripTypeScriptTypes } from 'node:module';
import test from 'node:test';

const source = await readFile(new URL('../src/lib/externalRatings.ts', import.meta.url), 'utf8');
const js = stripTypeScriptTypes(source
  .replace('import { api } from "./api";', 'const api = {};')
  .replace('import { ratingSourceIconHtml } from "./ratingSourceIcons";', 'const ratingSourceIconHtml = (source) => source;'));
const { extPartHtml, SOURCE_META } = await import('data:text/javascript;base64,' + Buffer.from(js).toString('base64'));

for (const source of Object.keys(SOURCE_META)) {
  test(`${source}: SSR poster values, missing and loading states use fixed light foregrounds`, () => {
    for (const value of [87, null]) {
      const html = extPartHtml(source, value);
      assert.match(html, /text-white/);
      assert.doesNotMatch(html, /text-zinc-/);
      assert.equal((html.match(/class="ext-rt /g) || []).length, 1);
    }
    assert.match(extPartHtml(source, null, true), /text-white\/70 animate-pulse/);
  });
}
