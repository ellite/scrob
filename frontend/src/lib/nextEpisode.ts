// Where "Go to next episode after marking watched" sends the user from an
// episode page: the next episode in the same season, or else the first
// episode of the next regular season that has any episodes. Specials
// (season 0) are never a rollover target.

export interface NextEpisodeSeason {
  season_number: number;
  episode_count?: number | null;
}

/**
 * @param showPath  "/show/123" or "/show/tvdb/456"
 * @param season    current season number, as used in the page URL
 * @param episode   current episode number, as used in the page URL
 * @param episodes  episode numbers of the current season
 * @param seasons   the show's seasons; omit to never roll into the next season
 *                  (e.g. when the URL uses a numbering the season list doesn't)
 */
export function nextEpisodeHref(
  showPath: string,
  season: number,
  episode: number,
  episodes: number[],
  seasons?: NextEpisodeSeason[] | null,
): string | null {
  const later = episodes.filter((n) => n > episode).sort((a, b) => a - b);
  if (later.length > 0) return `${showPath}/season/${season}/${later[0]}`;
  if (season <= 0 || !seasons) return null;
  const nextSeason = seasons
    .filter((s) => s.season_number > season && (s.episode_count ?? 0) > 0)
    .sort((a, b) => a.season_number - b.season_number)[0];
  return nextSeason ? `${showPath}/season/${nextSeason.season_number}/1` : null;
}
