// Which backend redirects the generic API proxy may pass on to the browser.
//
// The proxy is a catch-all for every backend path, so a passed-through
// Location must be pinned to targets we actually expect - otherwise a bug (or
// a future endpoint) returning an unexpected Location would have the browser
// follow it unchecked. Two kinds of redirect are expected today:
//  - image serving, straight to TMDB or TheTVDB when the local image cache is
//    disabled or misses (absolute URL);
//  - the RPDB rating-poster route (#377), which falls back to the plain
//    proxied poster with a relative `/api/proxy/media/image/...` redirect
//    whenever RPDB has no image (no key, RPDB error, rating missing).

const ALLOWED_REDIRECT_HOSTS = new Set(["image.tmdb.org", "artworks.thetvdb.com"]);
const IMAGE_PROXY_PREFIX = "/api/proxy/media/image/";

// Returns the Location to forward, or null when it must be refused.
export function allowedRedirectLocation(location: string, requestUrl: string): string | null {
  // Same-origin image-proxy path. Checked on the raw string *and* after
  // resolving, so a protocol-relative "//host/..." or a "../" escape that only
  // normalises out of the prefix is refused.
  if (location.startsWith(IMAGE_PROXY_PREFIX)) {
    try {
      const base = new URL(requestUrl);
      const resolved = new URL(location, base);
      if (resolved.origin === base.origin && resolved.pathname.startsWith(IMAGE_PROXY_PREFIX)) {
        return location;
      }
    } catch {
      // Unparseable - refuse below.
    }
    return null;
  }
  try {
    const url = new URL(location);
    if (ALLOWED_REDIRECT_HOSTS.has(url.hostname)) return location;
  } catch {
    // Other relative or unparseable Location - not one of ours.
  }
  return null;
}

// Response headers for an allowed redirect: the Location plus the backend's
// Cache-Control. Without it the browser re-requested the rating-poster route
// on every page load, and each RPDB miss waited up to 10 s on RPDB again
// before falling back (the backend marks that fallback cacheable for 1 h).
// Nothing else is copied - a redirect needs no body or cookie headers.
export function redirectHeaders(location: string, backend: Headers): Headers {
  const headers = new Headers({ Location: location });
  const cacheControl = backend.get("Cache-Control");
  if (cacheControl) headers.set("Cache-Control", cacheControl);
  return headers;
}
