// Remembers the filters, sort and category last used on a listing page
// (#376) and brings them back when the page is opened again without any.
// Like the collection sort (#459) this lives in a cookie, so the server can
// redirect before rendering: no flash of the unfiltered page, and no second
// TMDB request.

export interface FilterMemoryOptions {
  // Params the page already remembers in another way (e.g. the collection
  // sort cookie) and that this memory must leave alone.
  ignore?: string[];
  // Values equal to the page's default (category=popular) are not filters.
  defaults?: Record<string, string>;
}

export type FilterMemoryAction =
  | { type: "save"; query: string }
  | { type: "clear" }
  | { type: "restore"; location: string }
  | { type: "reset"; location: string }
  | { type: "none" };

// Minimal slice of the Astro global, so the logic can be tested without it.
export interface FilterMemoryContext {
  url: URL;
  request: Request;
  cookies: {
    get(name: string): { value: string } | undefined;
    set(name: string, value: string, options: Record<string, unknown>): void;
    delete(name: string, options: Record<string, unknown>): void;
  };
  redirect(location: string, status?: number): Response;
}

export const RESET_PARAM = "reset_filters";
export const FILTERS_RESTORED_COOKIE = "filters_restored";
const COOKIE_MAX_AGE = 60 * 60 * 24 * 365;

export function rememberedQuery(params: URLSearchParams, { ignore = [], defaults = {} }: FilterMemoryOptions = {}): string {
  const kept = new URLSearchParams();
  params.forEach((value, key) => {
    if (key === "page" || key === RESET_PARAM || ignore.includes(key)) return;
    if (value === "" || defaults[key] === value) return;
    kept.append(key, value);
  });
  return kept.toString();
}

// Cookies travel in a request header; proxies commonly cap headers at a few
// KB, so an unusually long filter set is simply not remembered.
export const MAX_QUERY_LENGTH = 1500;

const samePath = (a: string, b: string) => a.replace(/\/+$/, "") === b.replace(/\/+$/, "");

function parseReferer(referer: string | null): URL | null {
  if (!referer) return null;
  try {
    return new URL(referer);
  } catch {
    return null;
  }
}

export function filterMemoryAction(
  url: URL,
  referer: string | null,
  saved: string | undefined,
  options: FilterMemoryOptions = {},
): FilterMemoryAction {
  if (url.searchParams.has(RESET_PARAM)) return { type: "reset", location: url.pathname };

  const bare = [...url.searchParams.keys()].length === 0;
  // Compare only the path: behind a reverse proxy the origin the server sees
  // differs from the browser's, and a cross-origin referer carries no path.
  const from = parseReferer(referer);
  if (!bare && from && samePath(from.pathname, url.pathname)) {
    // Apply, Clear filters, the category button: the filters chosen on this
    // page become the memory (empty = forget). Paging or re-sorting keeps the
    // filters as they were, so a deep link followed by page 2 is not saved.
    const query = rememberedQuery(url.searchParams, options);
    if (query === rememberedQuery(from.searchParams, options)) return { type: "none" };
    if (query.length > MAX_QUERY_LENGTH) return { type: "none" };
    if (query) return query === saved ? { type: "none" } : { type: "save", query };
    return saved ? { type: "clear" } : { type: "none" };
  }

  // A link from another page (a genre chip, "see all", a bookmark) shows its
  // own filters but does not overwrite the memory.
  if (!bare || !saved) return { type: "none" };
  const restored = rememberedQuery(new URLSearchParams(saved), options);
  return restored ? { type: "restore", location: `${url.pathname}?${restored}` } : { type: "none" };
}

// Call from the page frontmatter; return `redirect` when it is set.
// `restored` is true on the first render after a restore, for the hint.
export function applyFilterMemory(
  astro: FilterMemoryContext,
  key: string,
  options: FilterMemoryOptions = {},
): { redirect?: Response; restored: boolean } {
  const cookie = `filters_${key}`;
  const restored = astro.cookies.get(FILTERS_RESTORED_COOKIE)?.value === key;
  if (restored) astro.cookies.delete(FILTERS_RESTORED_COOKIE, { path: "/" });

  const action = filterMemoryAction(astro.url, astro.request.headers.get("referer"), astro.cookies.get(cookie)?.value, options);
  // Only the server reads these cookies, so scripts never need to see them.
  switch (action.type) {
    case "save":
      astro.cookies.set(cookie, action.query, { path: "/", maxAge: COOKIE_MAX_AGE, sameSite: "lax", httpOnly: true });
      break;
    case "clear":
      astro.cookies.delete(cookie, { path: "/" });
      break;
    case "reset":
      astro.cookies.delete(cookie, { path: "/" });
      return { redirect: uncachedRedirect(astro, action.location), restored: false };
    case "restore":
      astro.cookies.set(FILTERS_RESTORED_COOKIE, key, { path: "/", sameSite: "lax", httpOnly: true });
      return { redirect: uncachedRedirect(astro, action.location), restored: false };
  }
  return { restored };
}

// The target depends on a cookie, so no cache may keep the redirect.
function uncachedRedirect(astro: FilterMemoryContext, location: string): Response {
  const response = astro.redirect(location, 302);
  response.headers.set("Cache-Control", "no-store");
  return response;
}
