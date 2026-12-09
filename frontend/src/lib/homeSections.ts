// Homepage sections a user can reorder or hide (#114). The array order is
// the default layout, so a user who never touched the setting (null) sees
// the homepage exactly as before.
export const HOME_SECTION_KEYS = [
  "next_up",
  "continue_watching",
  "recently_added_movies",
  "recently_added_episodes",
  "discover",
  "trending_movies",
  "trending_shows",
  "airing_today",
] as const;

export type HomeSectionKey = (typeof HOME_SECTION_KEYS)[number];
export interface HomeSection { key: HomeSectionKey; visible: boolean }

/** Saved order first (unknown keys and repeats dropped), then any section
 *  the saved list doesn't mention yet, visible, in its default order. */
export function resolveHomeSections(saved: { key: string; visible: boolean }[] | null | undefined): HomeSection[] {
  const known = new Set<string>(HOME_SECTION_KEYS);
  const out: HomeSection[] = [];
  const seen = new Set<string>();
  for (const s of saved ?? []) {
    if (!known.has(s.key) || seen.has(s.key)) continue;
    seen.add(s.key);
    out.push({ key: s.key as HomeSectionKey, visible: s.visible !== false });
  }
  for (const key of HOME_SECTION_KEYS) {
    if (!seen.has(key)) out.push({ key, visible: true });
  }
  return out;
}
