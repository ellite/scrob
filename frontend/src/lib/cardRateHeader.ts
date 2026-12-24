// Rating straight from a poster card: which cards get a Rate button, the
// header the shared rating popover shows for them, and the button's look
// before and after rating.

export interface CardRateItem {
  type: string;
  title: string;
  show_title?: string | null;
  id?: number | null;
  tmdb_id?: number | null;
  show_tmdb_id?: number | null;
  season_number?: number | null;
}

export interface RateHeader {
  title: string;
  subtitle: string;
  poster: string;
}

const validId = (id: number | null | undefined) => Number.isSafeInteger(id) && id! > 0;

// Movies, whole shows and episodes can be rated from their card. Seasons are
// left out: a season card carries its show's rating (state is keyed by the
// show's TMDB id), so its button would show and change the wrong value.
// An episode needs an id of its own: its local id, or a TMDB id that is
// known not to be its show's. Some episode rows carry the show's TMDB id in
// tmdb_id (e.g. /media/airing-today/collected); rating with that would hit
// whatever episode has that number as its TMDB id, or fail.
export function canRateFromCard(item: CardRateItem): boolean {
  if (item.type === "movie") return validId(item.id) || validId(item.tmdb_id);
  if (item.type === "series") return item.season_number == null && (validId(item.id) || validId(item.tmdb_id));
  if (item.type === "episode") {
    if (validId(item.id)) return true;
    return item.season_number != null && validId(item.tmdb_id) && validId(item.show_tmdb_id) && item.tmdb_id !== item.show_tmdb_id;
  }
  return false;
}

// Same header as the detail page's ActionBar passes: the show as title and
// "SxxExx · episode" as subtitle for episodes, the plain title otherwise.
export function cardRateHeader(item: CardRateItem, sxe: string | null, posterUrl: string | null): RateHeader {
  if (item.type === "episode" && item.show_title) {
    return {
      title: item.show_title,
      subtitle: [sxe, item.title].filter(Boolean).join(" · "),
      poster: posterUrl ?? "",
    };
  }
  return {
    title: item.title,
    subtitle: item.type === "episode" ? (sxe ?? "") : "",
    poster: posterUrl ?? "",
  };
}

// The Rate button comes in two looks: the detail page's ActionBar and the
// compact card bar (data-rate-compact). Classes to swap when the rating is
// set or removed.
export function rateButtonClasses(compact: boolean): { idle: string[]; active: string[] } {
  return compact
    ? {
        idle: ["bg-zinc-900", "text-zinc-400", "hover:bg-amber-500/10", "hover:text-amber-400"],
        active: ["bg-amber-500/20", "text-amber-400"],
      }
    : {
        idle: ["bg-zinc-800", "text-zinc-500", "hover:bg-amber-500/10", "hover:text-amber-400"],
        active: ["bg-amber-500/20", "text-amber-400", "hover:bg-amber-500/40"],
      };
}

// The visible rating value on a Rate button.
export const RATE_VALUE_CLASS = {
  card: "text-[8px] font-bold tracking-wider leading-none",
  detail: "md:hidden text-[9px] font-bold leading-none",
};

export interface RateButtonText {
  label: string; // button label: the formatted rating, or "Rate"
  title: string; // tooltip
  badge: string; // value for the card's "your rating" poster badge
}

// Shows a set (value) or removed (null) rating on the Rate button that opened
// the popover - the detail page's or a card's - and on the card's "your rating"
// poster badge, so the change is visible without a reload.
export function applyRateButtonState(btn: HTMLElement, value: number | null, text: RateButtonText): void {
  const compact = btn.dataset.rateCompact === "true";
  const on = value != null;
  const { idle, active } = rateButtonClasses(compact);
  btn.dataset.userRating = on ? String(value) : "";
  btn.dataset.state = on ? "active" : "inactive";
  btn.classList.remove(...(on ? idle : active));
  btn.classList.add(...(on ? active : idle));
  btn.querySelector("svg")?.setAttribute("fill", on ? "currentColor" : "none");
  btn.title = text.title;
  const spans = btn.querySelectorAll("span");
  if (spans[0]) spans[0].textContent = text.label;
  // Where the word label is hidden (the detail page on mobile, cards always),
  // a second label shows just the value while there is one.
  let valueEl: HTMLElement | undefined = spans[1];
  if (on && !valueEl) {
    valueEl = btn.ownerDocument.createElement("span");
    valueEl.className = compact ? RATE_VALUE_CLASS.card : RATE_VALUE_CLASS.detail;
    btn.appendChild(valueEl);
  }
  if (on) valueEl!.textContent = text.label;
  else valueEl?.remove();
  const badge = btn.closest("[data-card]")?.querySelector<HTMLElement>("[data-user-rating-badge]");
  if (badge) {
    badge.classList.toggle("hidden", !on);
    const badgeValue = badge.querySelector<HTMLElement>("[data-user-rating-value]");
    if (badgeValue) badgeValue.textContent = text.badge;
  }
}
