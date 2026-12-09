// Spoiler protection (#150). A page marks spoiler-prone parts of something
// the user hasn't watched with data-spoiler="<kind>"; Base.astro puts a
// `spoil-<kind>` class on <html> for each kind the user chose to hide, and
// the global CSS there blurs the marked parts until clicked.

export const SPOILER_SETTINGS = ["titles", "overviews", "images", "ratings", "runtime", "comments"] as const;
export type SpoilerSetting = (typeof SPOILER_SETTINGS)[number];
export type SpoilerKind = "title" | "overview" | "image" | "rating" | "runtime" | "comments";

const KIND_FOR: Record<SpoilerSetting, SpoilerKind> = {
  titles: "title",
  overviews: "overview",
  images: "image",
  ratings: "rating",
  runtime: "runtime",
  comments: "comments",
};

/** data-spoiler value for an element, or undefined (no attribute) once watched. */
export function spoiler(watched: boolean | null | undefined, kind: SpoilerKind): SpoilerKind | undefined {
  return watched ? undefined : kind;
}

/** Classes for <html>, one per enabled setting. */
export function spoilerClasses(settings: Partial<Record<string, boolean>> | null | undefined): string {
  return SPOILER_SETTINGS.filter((k) => settings?.[k]).map((k) => `spoil-${KIND_FOR[k]}`).join(" ");
}
