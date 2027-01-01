// Where titles stream on the viewer's services (POST /media/availability), for
// pages that look it up in the browser after rendering their cards.

export interface AvailabilityTitle {
  media_type: "movie" | "series";
  tmdb_id: number;
  season_number: number | null;
}

export interface AvailabilityResponse {
  services_selected: boolean;
  /** In the order asked; `available` is null when it couldn't be checked. */
  results: { available: boolean | null; sources: { name: string; logo: string | null }[] }[];
}

// The backend asks TMDB about every title, so long lists go in batches.
export const AVAILABILITY_BATCH = 50;

/** What to ask for a list card, or null when TMDB doesn't know it. An episode is
 * asked by its show and season, as TMDB has no offers for single episodes. */
export function availabilityTitle(card: { type?: string; tmdbId?: string; season?: string }): AvailabilityTitle | null {
  if (!card.tmdbId || !["movie", "series", "episode"].includes(card.type ?? "")) return null;
  return {
    media_type: card.type === "movie" ? "movie" : "series",
    tmdb_id: Number(card.tmdbId),
    season_number: card.type !== "movie" && card.season ? Number(card.season) : null,
  };
}

/** null when the request failed. */
export async function fetchAvailability(titles: AvailabilityTitle[], token: string): Promise<AvailabilityResponse | null> {
  try {
    const res = await fetch("/api/proxy/media/availability", {
      method: "POST",
      headers: { "Authorization": `Bearer ${token}`, "Content-Type": "application/json" },
      body: JSON.stringify({ titles }),
    });
    return res.ok ? await res.json() : null;
  } catch {
    return null;
  }
}

/** The services' logos, as a row for the bottom of a card. */
export function sourceRow(sources: AvailabilityResponse["results"][number]["sources"]): HTMLElement {
  const row = document.createElement("div");
  row.className = "flex flex-wrap items-center gap-1 px-3 pb-3 bg-zinc-950";
  row.append(...sources.map(({ name, logo }) => {
    const el = document.createElement(logo ? "img" : "span");
    if (el instanceof HTMLImageElement) {
      el.src = logo!;
      el.alt = name;
      el.className = "w-6 h-6 rounded";
    } else {
      el.textContent = name;
      el.className = "text-[10px] font-bold text-zinc-300";
    }
    el.title = name;
    return el;
  }));
  return row;
}
