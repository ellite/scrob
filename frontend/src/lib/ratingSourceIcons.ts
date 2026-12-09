// Fixed inline artwork only: no remote assets or user-controlled SVG markup.
import type { ExtSource } from "./externalRatings";
import { connectionIconHtml } from "./connectionIcons";

const MARKS: Record<Exclude<ExtSource, "trakt">, string> = {
  imdb: '<rect width="36" height="24" rx="4" fill="#f5c518"/><text x="18" y="17" text-anchor="middle" font-family="Arial,sans-serif" font-size="14" font-weight="900" fill="#111">IMDb</text>',
  tomatometer: '<path fill="#ef302b" d="M12 7C0 2 0 23 12 23S24 2 12 7Z"/><path fill="#57b94c" d="m12 8-7-4 5 1 2-5 2 5 5-1-7 4Z"/>',
  popcornmeter: '<path fill="#fff" stroke="#b7791f" stroke-width=".8" d="M4 9C0 7 2 3 5 4 4 0 9 0 10 3c1-4 6-3 6 0 4-2 7 2 4 5l-1 3H5Z"/><path fill="#fff" d="m4 9 3 14h10l3-14Z"/><path fill="#ef302b" d="m4 9 3 14h3L8 9Zm7 0v14h3l1-14Zm7 0-3 14h2l3-14Z"/>',
  metacritic: '<circle cx="12" cy="12" r="11" fill="#171717" stroke="#fff" stroke-width="1"/><path fill="#ffcc33" d="m2 8 3-4 1 5-3 3Z"/><text x="13" y="17" text-anchor="middle" font-family="Arial,sans-serif" font-size="17" font-weight="bold" fill="#fff">m</text>',
  letterboxd: '<circle cx="9" cy="12" r="8" fill="#ff8000"/><circle cx="20" cy="12" r="8" fill="#00e054"/><circle cx="31" cy="12" r="8" fill="#40bcf4"/><path fill="#fff" d="M14.5 6.19a8 8 0 0 1 0 11.62 8 8 0 0 1 0-11.62Zm11 0a8 8 0 0 1 0 11.62 8 8 0 0 1 0-11.62Z"/>',
};

/** Decorative marks; the containing rating supplies the accessible source name. */
export function ratingSourceIconHtml(source: ExtSource): string {
  if (source === "trakt") {
    return '<span aria-hidden="true" class="inline-flex shrink-0">' + connectionIconHtml("trakt")
      .replace('width="36" height="36"', 'width="16" height="16"')
      .replace('<svg ', '<svg data-rating-source="trakt" ')
      .replace(/<title>[^<]*<\/title>/, "") + '</span>';
  }
  const width: number = source === "imdb" ? 27 : source === "letterboxd" ? 27 : 16;
  const viewWidth: number = source === "imdb" ? 36 : source === "letterboxd" ? 40 : 24;
  return `<svg xmlns="http://www.w3.org/2000/svg" data-rating-source="${source}" width="${width}" height="18" viewBox="0 0 ${viewWidth} 24" aria-hidden="true" focusable="false" class="shrink-0">${MARKS[source]}</svg>`;
}
