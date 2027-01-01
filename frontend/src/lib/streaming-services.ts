// Streaming services a profile can pick in User Settings, keyed by TMDB
// watch-provider id. Discover's streaming rows, the 404 page's "pick something"
// hint and the Explore streaming filter all read them from here. No UI text
// in this file, so it loads without the generated paraglide messages.
export const STREAMING_SERVICES: { id: string; name: string }[] = [
  { id: "8",    name: "Netflix" },
  { id: "9",    name: "Prime Video" },
  { id: "337",  name: "Disney+" },
  { id: "350",  name: "Apple TV+" },
  { id: "1899", name: "Max" },
  { id: "15",   name: "Hulu" },
];

export const STREAMING_SERVICE_NAMES: Record<string, string> = Object.fromEntries(
  STREAMING_SERVICES.map(({ id, name }) => [id, name]),
);

// Own keys only: a plain `in` check would also accept "toString" and friends.
export function isStreamingService(id: string): boolean {
  return Object.hasOwn(STREAMING_SERVICE_NAMES, id);
}

// Explore streaming filter: provider = watch-provider ids or "mine" (the
// services saved in the profile), offer = how the title is offered. The
// backend matches both in the profile's country via TMDB discover.
export const OFFER_TYPES = ["flatrate", "free", "rent", "buy"];

export function parseStreamingFilter(url: URL): { provider: string[]; offer: string[] } {
  const provider = url.searchParams.getAll("provider").filter((v) => v === "mine" || isStreamingService(v));
  const offer = url.searchParams.getAll("offer").filter((v) => OFFER_TYPES.includes(v));
  return { provider, offer };
}
