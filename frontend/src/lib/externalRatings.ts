// Selectable rating source (Settings -> Display -> Rating source).
//
// "tmdb" keeps everything exactly as before. Any other source comes from
// MDBList through the backend (/external-ratings), which caches one row per
// title in the external_ratings table. Pages render the badges server-side
// from a per-request map of cached values, and /external-ratings-client.js
// fills in titles that aren't cached yet (and badges drawn by client-side
// scripts) as they scroll into view.
import { api } from "./api";
import { ratingSourceIconHtml } from "./ratingSourceIcons";

export type RatingSource = "tmdb" | "imdb" | "tomatometer" | "popcornmeter" | "metacritic" | "letterboxd" | "trakt";
export type ExtSource = Exclude<RatingSource, "tmdb">;
type Fmt = "pct" | "dec1" | "int";

export const SOURCE_META: Record<ExtSource, { name: string; fmt: Fmt }> = {
  imdb:         { name: "IMDb", fmt: "dec1" },
  tomatometer:  { name: "Rotten Tomatoes Tomatometer", fmt: "pct" },
  popcornmeter: { name: "Rotten Tomatoes Popcornmeter", fmt: "pct" },
  metacritic:   { name: "Metacritic", fmt: "int" },
  letterboxd:   { name: "Letterboxd", fmt: "dec1" },
  trakt:        { name: "Trakt", fmt: "pct" },
};

export const SOURCE_OPTIONS: { value: RatingSource; label: string }[] = [
  { value: "tmdb", label: "TMDB (default)" },
  { value: "imdb", label: "IMDb" },
  { value: "tomatometer", label: "Rotten Tomatoes – Tomatometer (critics)" },
  { value: "popcornmeter", label: "Rotten Tomatoes – Popcornmeter (audience)" },
  { value: "metacritic", label: "Metacritic" },
  { value: "letterboxd", label: "Letterboxd" },
  { value: "trakt", label: "Trakt" },
];

export function formatValue(source: ExtSource, value: number): string {
  const fmt = SOURCE_META[source].fmt;
  if (fmt === "pct") return `${Math.round(value)}%`;
  if (fmt === "int") return String(Math.round(value));
  return value.toFixed(1);
}

/** Trusted inline marks shared by detail pages, SSR badges and client bootstrap. */
export function prefixHtml(source: ExtSource): string {
  return ratingSourceIconHtml(source);
}

const escapeHtml = (s: string) =>
  s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");

export const TMDB_STAR_HTML = (rating: string) =>
  `<span class="text-yellow-400 inline-flex items-center gap-1"><span class="leading-none">★</span>${escapeHtml(String(rating))}</span>`;

/** Keys are "m"/"s" + numeric TMDB id; anything else must never reach a fetch path. */
export const isValidRatingKey = (key: unknown): key is string => typeof key === "string" && /^[ms]\d{1,12}$/.test(key);
export const SEPARATOR_HTML = `<span class="ext-sep w-px h-3 bg-zinc-600 mx-0.5"></span>`;

/** Inner HTML of the external part of a badge: value, "–" when MDBList has none, "…" while loading. */
export function extPartHtml(source: ExtSource, value: number | null, pending = false): string {
  const meta = SOURCE_META[source];
  const text = pending ? "…" : value == null ? "–" : formatValue(source, value);
  const cls = pending ? "text-white/70 animate-pulse" : "text-white";
  return `<span class="ext-rt inline-flex items-center gap-1 ${cls}" title="${meta.name}"><span class="sr-only">${meta.name} </span>${prefixHtml(source)}${text}</span>`;
}

export interface RatingContext {
  source: ExtSource;
  showTmdb: boolean;
  values: Record<string, number>;
  stale: string[];
  missing: Set<string>;
}

// Share one lookup across posters in a request. Never reuse user preferences
// across navigations: Settings can change either source or TMDB visibility.
const mapCache = new WeakMap<App.Locals, Promise<RatingContext | null>>();

/** Null when the user shows TMDB (the default) - callers then render exactly as before. */
export function ratingContext(locals: App.Locals): Promise<RatingContext | null> {
  const source: string | undefined = locals.settings?.rating_source;
  const token: string | undefined = locals.token;
  if (!token || !source || source === "tmdb") return Promise.resolve(null);
  const hit: Promise<RatingContext | null> | undefined = mapCache.get(locals);
  if (hit) return hit;
  const ctx: Promise<RatingContext | null> = api.externalRatings.map(token)
    .then((m) => (m.source === "tmdb" ? null : {
      source: m.source as ExtSource, showTmdb: m.show_tmdb, values: m.values, stale: m.stale, missing: new Set(m.missing),
    }))
    .catch(() => null);
  mapCache.set(locals, ctx);
  return ctx;
}

/** "m123" / "s45" - the key format of the map. */
export function shortKey(kind: "movie" | "show", id: number | string): string {
  return (kind === "movie" ? "m" : "s") + id;
}

/** Which title a poster's rating belongs to: shows, seasons and episodes use the show. */
export function cardTarget(item: { type?: string; tmdb_id?: number | null; show_tmdb_id?: number | null }):
  { kind: "movie" | "show"; id: number } | null {
  if (item.type === "movie" && item.tmdb_id) return { kind: "movie", id: item.tmdb_id };
  if (item.type === "series" || item.type === "episode") {
    const id = item.show_tmdb_id || (item.type === "series" ? item.tmdb_id : null);
    return id ? { kind: "show", id } : null;
  }
  return null;
}

/** Inner HTML for a poster badge, or null to keep the original TMDB badge. */
export function cardBadgeHtml(ctx: RatingContext, tmdbRating: string | null, key: string | null): string | null {
  if (!key) return null;
  const value = ctx.values[key];
  if (value !== undefined) {
    const ext = extPartHtml(ctx.source, value);
    return ctx.showTmdb && tmdbRating ? TMDB_STAR_HTML(tmdbRating) + SEPARATOR_HTML + ext : ext;
  }
  if (ctx.missing.has(key)) {
    // MDBList has no value for this source: TMDB alone, or "src –" when there's no TMDB rating either.
    if (!tmdbRating) return extPartHtml(ctx.source, null);
    return ctx.showTmdb ? TMDB_STAR_HTML(tmdbRating) + SEPARATOR_HTML + extPartHtml(ctx.source, null) : TMDB_STAR_HTML(tmdbRating);
  }
  // Not cached yet: a placeholder that /external-ratings-client.js fills in when the poster is visible.
  const pending = extPartHtml(ctx.source, null, true);
  return ctx.showTmdb && tmdbRating ? TMDB_STAR_HTML(tmdbRating) + SEPARATOR_HTML + pending : pending;
}
