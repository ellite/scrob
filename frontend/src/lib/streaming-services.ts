import type { WatchProvider } from "./api";

// The best-known services, keyed by TMDB watch-provider id. They stand in for
// TMDB's list of a country's services when that isn't available. No UI text in
// this file, so it loads without the generated paraglide messages.
export const STREAMING_SERVICES: WatchProvider[] = [
  { id: "8",    name: "Netflix",     logo: null },
  { id: "9",    name: "Prime Video", logo: null },
  { id: "337",  name: "Disney+",     logo: null },
  { id: "350",  name: "Apple TV+",   logo: null },
  { id: "1899", name: "Max",         logo: null },
  { id: "15",   name: "Hulu",        logo: null },
];

/** Whether a service has a name here, so TMDB needn't be asked for it. */
export function isStreamingService(id: string): boolean {
  return STREAMING_SERVICES.some((s) => s.id === id);
}

/** Names by id: TMDB's own where it lists the service, else the ones above. */
export function serviceNames(services: WatchProvider[]): Record<string, string> {
  return Object.fromEntries([...STREAMING_SERVICES, ...services].map(({ id, name }) => [id, name]));
}

export interface ServiceChoice extends WatchProvider {
  /** False for a picked service that isn't in the list, so it can still be removed. */
  listed: boolean;
}

/** The services to choose from, picked ones first, narrowed to a search text. `seen` holds names from
 * lists loaded earlier, for picked services this list doesn't have. */
export function serviceChoices(services: WatchProvider[], picked: Set<string>, search = "", seen: Record<string, string> = {}): ServiceChoice[] {
  const names = { ...seen, ...serviceNames(services) };
  const listed = new Set(services.map((s) => s.id));
  // TMDB writes "Disney Plus" and "Apple TV" where the services write a plus sign.
  const query = search.trim().toLowerCase().replace(/\s*\+$/, "");
  return [
    ...[...picked].filter((id) => !listed.has(id)).map((id) => ({ id, name: names[id] ?? `#${id}`, logo: null, listed: false })),
    ...services.filter((s) => picked.has(s.id)).map((s) => ({ ...s, listed: true })),
    ...services.filter((s) => !picked.has(s.id)).map((s) => ({ ...s, listed: true })),
  ].filter((s) => s.name.toLowerCase().includes(query));
}
