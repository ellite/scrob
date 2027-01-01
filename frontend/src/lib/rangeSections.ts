// The range-slider sections Explore and My Collection share. Each reads its
// current position from the page URL; pages pass the section to FilterPanel
// and the chip row, and rangeApiParams(...) to the API.
import { m } from "../paraglide/messages.js";
import { RATING_STOPS, RUNTIME_STOPS, rangeSection, readRange, steps, type RangeSection } from "./rangeFilters.ts";

export function yearRangeSection(url: URL, min: number, max: number): RangeSection {
  return rangeSection({
    key: "year_range", label: m.filter_year(), fromKey: "year_from", toKey: "year_to",
    // At least two stops, so the slider always has a track.
    values: steps(min, Math.max(max, min + 1)), format: String,
    current: readRange(url.searchParams, "year_from", "year_to"),
  });
}

/** TMDB rating 1-10. Explore's older min_rating=N reads as the lower end. */
export function ratingRangeSection(url: URL): RangeSection {
  const current = readRange(url.searchParams, "rating_from", "rating_to");
  const legacy = Number(url.searchParams.get("min_rating"));
  if (current.from === undefined && Number.isInteger(legacy) && legacy > 0) current.from = legacy;
  return rangeSection({
    key: "rating_range", label: m.filter_rating(), fromKey: "rating_from", toKey: "rating_to",
    legacyKeys: ["min_rating"], values: RATING_STOPS, format: String, current,
  });
}

/** Runtime in minutes; the top stop ("240+" / "120+") means no limit. */
export function runtimeRangeSection(url: URL, kind: "movie" | "episode"): RangeSection {
  const values = [...RUNTIME_STOPS[kind]];
  const minutes = (v: number | string) => m.media_runtime_minutes({ minutes: v });
  return rangeSection({
    key: "runtime_range", label: kind === "movie" ? m.filter_runtime() : m.filter_episode_runtime(),
    fromKey: "runtime_from", toKey: "runtime_to", values, format: minutes,
    topLabel: minutes(`${values[values.length - 1]}+`),
    current: readRange(url.searchParams, "runtime_from", "runtime_to"),
  });
}

export function myRatingRangeSection(url: URL): RangeSection {
  return rangeSection({
    key: "my_rating_range", label: m.filter_my_rating(), fromKey: "my_rating_from", toKey: "my_rating_to",
    values: RATING_STOPS, format: String,
    current: readRange(url.searchParams, "my_rating_from", "my_rating_to"),
  });
}
