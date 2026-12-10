import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import path from "node:path";
import test from "node:test";

// Only the paraglide-free module is imported, so this runs without a build.
import {
  OFFER_TYPES, STREAMING_SERVICES, isStreamingService, parseStreamingFilter,
} from "../src/lib/streaming-services.ts";

const frontendRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

async function source(...parts) {
  return readFile(path.join(frontendRoot, "src", ...parts), "utf8");
}

for (const page of ["movies.astro", "shows.astro"]) {
  test(`${page} keeps the streaming filter in the Explore request and pagination URL`, async () => {
    const src = await source("pages", page);

    assert.match(src, /import \{ parseStreamingFilter \} from "\.\.\/lib\/streaming-services"/);
    assert.match(src, /import \{ streamingOfferOptions, streamingProviderOptions \} from "\.\.\/lib\/streaming"/);
    assert.match(src, /const \{ provider, offer \} = parseStreamingFilter\(Astro\.url\)/);
    assert.match(src, /provider\.length \? \{ provider \}/);
    assert.match(src, /offer\.length \? \{ offer \}/);
    assert.match(src, /append\("provider", v\)/);
    assert.match(src, /append\("offer", v\)/);
    assert.match(src, /key: "provider", label: m\.filter_streaming_service\(\{ region: watchRegion \}\), options: streamingProviderOptions\(savedServices\)/);
    assert.match(src, /key: "offer", label: m\.filter_streaming_offer\(\), options: streamingOfferOptions\(\)/);
    // Same region as the backend uses: the profile's country, US without one.
    assert.match(src, /watchRegion = profileData\?\.country \|\| "US"/);
  });
}

test("the streaming services are defined once, in lib/streaming-services.ts", async () => {
  assert.deepEqual(STREAMING_SERVICES.map((s) => s.id), ["8", "9", "337", "350", "1899", "15"]);
  for (const page of ["user-settings.astro", "discover.astro", "404.astro", "movies.astro", "shows.astro"]) {
    const src = await source("pages", page);
    // 1899 is Max's watch-provider id (Discover's network row uses other ids).
    assert.doesNotMatch(src, /"1899"/, page);
    // Saved ids are checked with isStreamingService, not `in` (which accepts "toString").
    assert.doesNotMatch(src, /in (STREAMING_SERVICE_NAMES|PROVIDER_NAMES)\b/, page);
  }
});

test("only own service ids count as streaming services", () => {
  assert.equal(isStreamingService("337"), true);
  for (const id of ["42", "toString", "constructor", "__proto__", "hasOwnProperty"]) {
    assert.equal(isStreamingService(id), false, id);
  }
});

test("only known providers, \"mine\" and the offer types pass the URL parser", () => {
  const url = new URL("http://x/movies?provider=8&provider=mine&provider=netflix&provider=42&offer=free&offer=ads&offer=buy");
  assert.deepEqual(parseStreamingFilter(url), { provider: ["8", "mine"], offer: ["free", "buy"] });
  assert.deepEqual(parseStreamingFilter(new URL("http://x/movies")), { provider: [], offer: [] });
  // Inherited object keys are not services.
  const inherited = new URL("http://x/movies?provider=toString&provider=constructor&provider=__proto__&offer=toString");
  assert.deepEqual(parseStreamingFilter(inherited), { provider: [], offer: [] });
});

test("the filter options: \"My Services\" only with a known saved service, one option per offer type", async () => {
  // streaming.ts needs the generated paraglide messages, so it is read, not imported.
  const lib = await source("lib", "streaming.ts");
  assert.match(lib, /const hasSaved = savedServices\.some\(isStreamingService\)/);
  assert.match(lib, /hasSaved \? \[\{ value: "mine", label: m\.filter_streaming_my_services\(\) \}\]/);
  const offered = [...lib.matchAll(/\{ value: "(\w+)", label: m\.filter_offer_\w+\(\) \}/g)].map((x) => x[1]);
  assert.deepEqual(offered, OFFER_TYPES);
});

test("the API client sends the streaming filter to /media/tmdb/list", async () => {
  const api = await source("lib", "api.ts");
  assert.match(api, /tmdbList: \(params: \{[^}]*provider\?: string\[\]; offer\?: string\[\] \}/);
});

test("every UI language has the streaming filter labels", async () => {
  const keys = [
    "filter_streaming_service", "filter_streaming_my_services", "filter_streaming_offer",
    "filter_offer_subscription", "filter_offer_free", "filter_offer_rent", "filter_offer_buy",
  ];
  for (const lang of ["en", "fr", "pt-PT"]) {
    const messages = JSON.parse(await readFile(path.join(frontendRoot, "messages", `${lang}.json`), "utf8"));
    for (const key of keys) assert.equal(typeof messages[key], "string", `${lang}: ${key}`);
    assert.match(messages.filter_streaming_service, /\{region\}/, lang);
  }
});
