// Whether a request to the backend proxy carries its own Scrob credential: an
// API key (X-Api-Key header or api_key query param) or a Bearer access token,
// e.g. one issued to a third-party client by the device-code grant (#331).
// Such requests skip the frontend's cookie gate only; the proxy forwards the
// credential as-is (see pages/api/proxy/[...path].ts) and the backend's own
// per-endpoint auth dependency decides whether it is accepted for the route
// (a device token is rejected on account/security endpoints there).
export function hasProxyCredentials(url: URL, headers: Headers): boolean {
  if (!url.pathname.startsWith("/api/proxy/")) return false;
  const authorization = headers.get("Authorization") ?? "";
  return (
    headers.get("X-Api-Key") !== null ||
    url.searchParams.has("api_key") ||
    /^Bearer\s+\S+$/i.test(authorization)
  );
}
