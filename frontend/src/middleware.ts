import { defineMiddleware } from "astro:middleware";
import { api } from "./lib/api";
import { paraglideMiddleware } from "./paraglide/server.js";
import { cookieMaxAge, cookieName, isLocale } from "./paraglide/runtime.js";
import { setAccountLocale, withRequestRegion } from "./lib/ui-locale";
import { hasProxyCredentials } from "./lib/proxyCredentials";

const PUBLIC_ROUTES = ["/login", "/register", "/logout", "/oidc-callback", "/oidc-start", "/link", "/site.webmanifest", "/favicon.ico", "/favicon.svg", "/apple-touch-icon.png", "/sw.js", "/offline.html"];
// /api/proxy/auth/device/code and /device/token are the RFC 8628 endpoints a
// third-party client hits with no Scrob session at all (#331) — the backend
// leaves them unauthenticated by design, so the cookie gate must let them
// through. Approve/pending/grants are NOT listed: those require a real login.
const PUBLIC_PREFIXES = ["/auth/activate/", "/forgot-password", "/reset-password/", "/api/proxy/webhooks/", "/api/proxy/auth/has-users", "/api/proxy/auth/bootstrap-restore", "/api/proxy/auth/device/code", "/api/proxy/auth/device/token", "/api/proxy/media/stream/", "/api/proxy/radarr-compat/", "/api/proxy/sonarr-compat/"];
// Matches /profile/{id} (someone else's public profile page) but not the bare
// /profile page (the logged-in user's own profile management), which must stay gated.
const PUBLIC_PROFILE_PAGE_RE = /^\/profile\/\d+\/?$/;
// The profile page's <img> tag hits this proxy path directly. It has no file
// extension, so it doesn't fall under isStaticAsset below like TMDB poster
// URLs do, and needs the same admin-gated anonymous allowance as the page itself.
const PUBLIC_AVATAR_PROXY_RE = /^\/api\/proxy\/profile\/avatar\/\d+$/;
// Matches /list/{id} (someone else's public/friends-only list page). The list
// itself still enforces its own privacy_level server-side; this only decides
// whether a logged-out visitor gets past the gate at all.
const PUBLIC_LIST_PAGE_RE = /^\/list\/\d+\/?$/;
// The profile page's "See All" links for Top Rated Movies/Shows and Recently
// Watched Movies/Shows - same privacy model as PUBLIC_PROFILE_PAGE_RE above
// (the endpoint re-checks privacy itself).
const PUBLIC_TOP_RATED_PAGE_RE = /^\/top-rated-(?:movies|shows)\/\d+\/?$/;
const PUBLIC_RECENTLY_WATCHED_PAGE_RE = /^\/recently-watched-(?:movies|shows)\/\d+\/?$/;
// The read-only browse pages, allowed anonymously only when the admin has
// enabled logged-out navigation (Admin Settings) and a global TMDB key is set.
const PUBLIC_EXPLORE_PAGE_RE = /^\/(?:(?:movies|shows|search|lists|airing-today|discover)?|trending\/(?:movies|shows))\/?$/;
// Movie/episode and show/season/episode detail pages (TMDB- and TVDB-numbered
// variants), gated the same way as PUBLIC_EXPLORE_PAGE_RE above.
const PUBLIC_MEDIA_DETAIL_PAGE_RE =
  /^\/(?:media\/(?:movie|episode)\/\d+|show\/(?:tvdb\/)?\d+(?:\/season\/\d+(?:\/\d+)?)?|person\/\d+|network\/\d+|studio\/\d+)\/?$/;
// The detail pages' "More like this" row and the person page's credits
// pagination are loaded client-side from these partials - same admin+
// global-key gate as the pages above, otherwise an anonymous fetch() here
// gets redirected to /login and its HTML gets injected into the page
// (fetch() follows redirects, so it looks like a normal 200 response).
const PUBLIC_RECOMMENDATIONS_PARTIAL_RE = /^\/partials\/recommendations\/?$/;
const PUBLIC_PERSON_CREDITS_PARTIAL_RE = /^\/partials\/person-credits\/?$/;
// The Trailer button on the detail pages resolves its YouTube link client-side.
const PUBLIC_TRAILER_PROXY_RE = /^\/api\/proxy\/media\/(?:movie|series)\/\d+\/trailer\/?$/;
// The search page's "Try TheTVDB" fallback button fetches this client-side -
// same admin+global-key gate as PUBLIC_EXPLORE_PAGE_RE ("/search" itself)
// above, otherwise the fetch() gets redirected to /login (see the matching
// comment on PUBLIC_MEDIA_ROWS_PROXY_RE below for why that looks like a
// silent failure instead of an obvious one).
const PUBLIC_TVDB_SEARCH_PROXY_RE = /^\/api\/proxy\/media\/search-tvdb\/?$/;
// The homepage's and /discover's data rows are loaded client-side straight
// from the backend proxy (not a same-origin partial), so the proxy path
// itself needs the same allowance - otherwise the fetch() gets redirected to
// /login and the section silently disappears (JSON.parse on the login page's
// HTML throws, caught by each row's own error handling).
const PUBLIC_MEDIA_ROWS_PROXY_RE =
  /^\/api\/proxy\/media\/(trending\/(movies|shows|trailers)|airing-today\/collected|on-air-today|now-playing|upcoming|top-rated-(movies|shows)|on-air-this-week|hidden-gems|streaming)\/?$/;
// API docs reveal the full endpoint surface and exact app version - admin-only,
// never public, regardless of the isStaticAsset check below (which would
// otherwise treat /openapi.json as a public static file just from its extension).
const ADMIN_ONLY_ROUTES = ["/docs", "/redoc", "/openapi.json"];

// Security headers added to every response.
// CSP is intentionally omitted — Astro's define:vars emits inline <script>
// blocks whose hashes change every build, making a static policy impractical.
const SECURITY_HEADERS: Record<string, string> = {
  "X-Frame-Options": "DENY",
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "strict-origin-when-cross-origin",
  "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
};

export const onRequest = defineMiddleware(async (context, next) => {
  const token = context.cookies.get("token")?.value;
  const { pathname } = context.url;

  // Requests to the backend proxy carrying a Scrob API key or a Bearer access
  // token (e.g. a device-code grant token, #331) skip the cookie/JWT gate
  // below — the proxy forwards the credential as-is (see api/proxy/[...path].ts)
  // and the backend's own per-endpoint auth dependency decides whether it is
  // accepted for the route.
  const hasProxyCredential = hasProxyCredentials(context.url, context.request.headers);

  // Skip auth for static assets and public routes
  const isStaticAsset = /\.(js|css|woff2?|ico|png|svg|webp|jpg|jpeg|webmanifest|json|xml)$/.test(pathname);
  const isAdminOnlyRoute = ADMIN_ONLY_ROUTES.includes(pathname);
  const isPublicRoute =
    !isAdminOnlyRoute &&
    (hasProxyCredential || isStaticAsset || PUBLIC_ROUTES.includes(pathname) || PUBLIC_PREFIXES.some(p => pathname.startsWith(p)));

  // Anonymous access to any of these read-only pages is allowed only when the
  // admin has enabled logged-out navigation (Admin Settings) and a global
  // TMDB key is set. Profile/list pages still enforce their own privacy
  // (public/friends/private) server side - this only decides whether a
  // logged-out visitor gets past the gate at all. Fails closed (redirects to
  // login) if the check errors.
  const isAllowedAnonymousPublicPage = async () => {
    const isGatedPage =
      PUBLIC_PROFILE_PAGE_RE.test(pathname) ||
      PUBLIC_AVATAR_PROXY_RE.test(pathname) ||
      PUBLIC_LIST_PAGE_RE.test(pathname) ||
      PUBLIC_TOP_RATED_PAGE_RE.test(pathname) ||
      PUBLIC_RECENTLY_WATCHED_PAGE_RE.test(pathname) ||
      PUBLIC_EXPLORE_PAGE_RE.test(pathname) ||
      PUBLIC_MEDIA_DETAIL_PAGE_RE.test(pathname) ||
      PUBLIC_RECOMMENDATIONS_PARTIAL_RE.test(pathname) ||
      PUBLIC_PERSON_CREDITS_PARTIAL_RE.test(pathname) ||
      PUBLIC_TRAILER_PROXY_RE.test(pathname) ||
      PUBLIC_TVDB_SEARCH_PROXY_RE.test(pathname) ||
      PUBLIC_MEDIA_ROWS_PROXY_RE.test(pathname);
    if (!isGatedPage) return false;
    try {
      const status = await api.profile.publicAccessStatus();
      return status.enable_logged_out_navigation;
    } catch {
      return false;
    }
  };

  // The user lookup, the session renewal and the settings each need only the token, not one
  // another's answer, so they are asked together instead of one after the other: three backend
  // round trips in a row were the floor under the first byte of every page. Each answer is used
  // where it was before; a request whose token turns out to be bad has made two calls it did not
  // need (the backend answers them 401).
  const isPageLoad =
    context.request.method === "GET" &&
    !isStaticAsset &&
    !pathname.startsWith("/api/") &&
    (context.request.headers.get("accept") ?? "").includes("text/html");
  const renewal = token && isPageLoad ? api.auth.renewSession(token) : null;
  const settingsLookup =
    token && !isStaticAsset && !pathname.startsWith("/api/")
      ? api.auth.getSettings(token).catch(() => undefined)
      : null;
  // Handled at once so that one nobody awaits (the user lookup failed first) is not an
  // unhandled rejection; the await below still sees the failure.
  renewal?.catch(() => {});

  if (token) {
    try {
      // Verify token and get user info
      const user = await api.auth.me(token);
      context.locals.user = user;
      context.locals.token = token;

      // Sliding session: on a page load, swap the token for one with a fresh
      // expiry and re-set the cookie, so an active user never gets logged out.
      // Best effort - a failure here must never break the page.
      if (renewal) {
        try {
          const renewed = await renewal;
          if (renewed.access_token && renewed.expires_in) {
            context.cookies.set("token", renewed.access_token, {
              path: "/",
              httpOnly: true,
              sameSite: "lax",
              secure:
                context.url.protocol === "https:" ||
                context.request.headers.get("x-forwarded-proto") === "https",
              maxAge: renewed.expires_in,
            });
            context.locals.token = renewed.access_token;
          }
        } catch {
          // keep the current token; the next page load tries again
        }
      }

      // If logged in and trying to access login/register, redirect to home
      if (pathname === "/login" || pathname === "/register") {
        return context.redirect("/", 302);
      }

      // API docs are admin-only, even for logged-in non-admin users
      if (isAdminOnlyRoute && !user.is_admin) {
        return context.redirect("/", 302);
      }
    } catch (e) {
      // Only clear the session on a genuine auth rejection (bad/expired
      // token). Any other failure here - the backend restarting, a network
      // blip, a timeout - is transient and unrelated to whether this token
      // is valid; clearing the cookie for those silently logs the user out
      // and (now that /movies and /shows are reachable anonymously) does so
      // without even an obvious redirect to explain why. Treat this one
      // request as unauthenticated and let the next request re-verify.
      const isAuthRejected = e instanceof Error && /^API 401\b/.test(e.message);
      if (isAuthRejected) {
        context.cookies.delete("token", { path: "/" });
      }
      if (!isPublicRoute && !(await isAllowedAnonymousPublicPage())) {
        return context.redirect("/login", 302);
      }
    }
  } else {
    // No token, redirect to login if not a public route
    if (!isPublicRoute && !(await isAllowedAnonymousPublicPage())) {
      return context.redirect("/login", 302);
    }
  }

  // Resolve the viewer's settings once per page (reused by the layout and the
  // pages that need them, e.g. the RPDB rating-poster toggle - #377). One
  // failed lookup just leaves the normal artwork and session intact.
  if (context.locals.user && settingsLookup) {
    context.locals.settings = await settingsLookup;
    context.locals.hasRpdbKey = !!context.locals.settings?.has_rpdb_key;
  }

  // UI language. Paraglide keeps it per-request (AsyncLocalStorage) for every
  // m.*() call made while rendering; see astro.config.mjs for the resolution
  // order. The account preference (user_settings.ui_language) is the source of
  // truth for signed-in users, so hand it to the custom-account strategy, which
  // renders this very request in it - a new device or browser has no cookie yet
  // and should not have to wait for a visit to /settings. A null preference
  // falls through to the cookie (e.g. one picked on the login page) and then
  // English.
  const accountLocale = context.locals.settings?.ui_language;
  if (accountLocale && isLocale(accountLocale)) {
    setAccountLocale(context.request, accountLocale);
    // Client-side <script>s resolve the locale on their own, from the cookie -
    // they can't see locals - so mirror the preference into it or the SSR HTML
    // and anything rendered in the browser would disagree.
    if (context.cookies.get(cookieName)?.value !== accountLocale) {
      context.cookies.set(cookieName, accountLocale, { path: "/", sameSite: "lax", maxAge: cookieMaxAge });
    }
  }

  // The backend proxy renders no UI text, so it skips both wrappers below.
  // paraglideMiddleware clones the request it wraps, and for an upload (a
  // backup restore, a Trakt export) that clone keeps a second copy of the whole
  // body in memory until the request ends.
  const response = pathname.startsWith("/api/")
    ? await next()
    : await withRequestRegion(context.request, () =>
        // Dates and numbers also follow the viewer's region (lib/format.ts).
        paraglideMiddleware(context.request, () => next()),
      );
  for (const [header, value] of Object.entries(SECURITY_HEADERS)) {
    response.headers.set(header, value);
  }
  // The same URL now renders differently depending on the ui_language cookie and
  // Accept-Language (the latter only picks the date and number region). Paraglide only sets Vary on its own redirects (which the
  // cookie strategy never triggers), so declare it here: a shared cache in front
  // of Scrob - nginx, a CDN - would otherwise serve one user's language to the
  // next. Merged rather than overwritten so an upstream Vary survives.
  // HTML only: the proxy's JSON and images don't depend on either. Vary: Cookie
  // on a poster served `immutable` ties its cache entry to every cookie the
  // browser sends (session token, viewer_tz, ...): the browser refetches it
  // whenever one of them changes, and a shared cache keeps a copy per session.
  if (response.headers.get("content-type")?.includes("text/html")) {
    const vary = new Set((response.headers.get("vary") ?? "").split(",").map(v => v.trim()).filter(Boolean));
    vary.add("Cookie");
    vary.add("Accept-Language");
    response.headers.set("Vary", [...vary].join(", "));
  }
  return response;
});
