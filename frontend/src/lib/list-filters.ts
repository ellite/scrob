// The filters of the list page. A list isn't paginated, so they work on the
// cards already on the page. They read the same query params as the filters of
// Explore and My Collection.
import type { MediaItem } from "./api";
import { readRange, RUNTIME_STOPS } from "./rangeFilters.ts";

/** What a card can be filtered by; null where it isn't known. */
export interface FilterValues {
  type: string;
  runtime: number | null;
  year: number | null;
  rating: number | null;
  myRating: number | null;
  genres: string[];
  status: string | null;
  language: string | null;
}

// TMDB files shows under combined genres; split, one choice finds movies and shows alike.
const COMBINED_GENRES: Record<string, string[]> = {
  "Action & Adventure": ["Action", "Adventure"],
  "Sci-Fi & Fantasy": ["Science Fiction", "Fantasy"],
};

export function filterValues(media: MediaItem): FilterValues {
  return {
    type: media.type,
    runtime: media.runtime || null,
    year: Number(media.release_date?.slice(0, 4)) || null,
    rating: media.tmdb_rating || null,
    // A whole number, like the filter of the other pages compares it.
    myRating: media.user_rating ? Math.round(media.user_rating) : null,
    genres: [...new Set((media.genres ?? []).flatMap((genre) => (Object.hasOwn(COMBINED_GENRES, genre) ? COMBINED_GENRES[genre] : [genre])))],
    status: media.status ?? null,
    language: media.original_language ?? null,
  };
}

const RANGES = ["runtime", "year", "rating", "my_rating"];
const CHOICES = ["genre", "status", "lang", "watched"];

/** Every query param the filters use. */
export const FILTER_PARAMS = [
  ...RANGES.flatMap((name) => [`${name}_from`, `${name}_to`]),
  ...CHOICES.flatMap((key) => [key, `exclude_${key}`]),
];

/** Whether a card passes the filters in the page's query params. */
export function listFilter(params: URLSearchParams): (card: FilterValues, watched: boolean) => boolean {
  const range = (name: string) => {
    // Read like the slider and the backend do: a reversed pair the other way
    // round, and nothing beyond the last stop of the runtime.
    const most = name === "runtime" ? RUNTIME_STOPS.movie.at(-1)! : Infinity;
    const asked = readRange(params, `${name}_from`, `${name}_to`);
    let [from, to] = [asked.from, asked.to].map((end) => (end === undefined ? end : Math.min(end, most)));
    if (from !== undefined && to !== undefined && from > to) [from, to] = [to, from];
    // An active range never matches a title without a value.
    return (value: number | null) =>
      (from === undefined && to === undefined) || (value !== null && value >= (from ?? -Infinity) && value <= (to ?? Infinity));
  };
  const choice = (key: string) => {
    const wanted = params.getAll(key);
    const unwanted = params.getAll(`exclude_${key}`);
    return (values: (string | null)[]) =>
      (!wanted.length || values.some((value) => wanted.includes(value ?? ""))) && !values.some((value) => unwanted.includes(value ?? ""));
  };
  const [runtime, year, rating, myRating] = RANGES.map(range);
  const [genre, status, language, watchedState] = CHOICES.map(choice);
  return (card, watched) =>
    // Runtime is about movies and status about shows: each leaves the other type alone.
    (card.type !== "movie" || runtime(card.runtime)) &&
    (card.type !== "series" || status([card.status])) &&
    year(card.year) && rating(card.rating) && myRating(card.myRating) &&
    genre(card.genres) && language([card.language]) &&
    (card.type === "person" ? !params.has("watched") : watchedState([watched ? "watched" : "unwatched"]));
}
