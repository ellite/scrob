// Client side of "Go to next episode after marking watched". An episode page
// renders a hidden #auto-next-episode marker (only when the setting is on and
// there is a next episode); when Base.astro reports that this same episode was
// just marked watched, navigate to the next one.

interface MarkedWatchedDetail {
  mediaType?: string;
  tmdbId?: string;
  mediaId?: string;
}

export function isSameEpisode(marker: { tmdbId?: string; mediaId?: string }, detail: MarkedWatchedDetail): boolean {
  if (detail.mediaType !== "episode") return false;
  if (marker.tmdbId && detail.tmdbId && marker.tmdbId === detail.tmdbId) return true;
  if (marker.mediaId && detail.mediaId && marker.mediaId === detail.mediaId) return true;
  return false;
}

export function followNextEpisodeOnWatched(): void {
  const marker = document.getElementById("auto-next-episode");
  const href = marker?.dataset.href;
  if (!marker || !href) return;
  document.addEventListener("scrob:marked-watched", (e) => {
    const detail = ((e as CustomEvent).detail ?? {}) as MarkedWatchedDetail;
    if (isSameEpisode(marker.dataset, detail)) window.location.href = href;
  });
}
