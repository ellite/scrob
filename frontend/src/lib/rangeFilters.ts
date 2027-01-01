// Range sliders in the filter panel (year, TMDB rating, runtime, My Rating).
// A slider moves over a list of stops; each stop has a value (sent as
// <from>/<to> query param) and a label. An end sitting on its outer stop is
// open and is not sent, so a slider at both ends filters nothing. The backend
// applies the same rule (core/range_filter.py).

export interface RangeSlider {
  fromKey: string; // query param of the lower end, e.g. "year_from"
  toKey: string;
  legacyKeys?: string[]; // older params this slider replaces (chip removal drops them too)
  values: number[]; // one per stop, ascending
  labels: string[];
  fromIndex: number;
  toIndex: number;
}

export interface RangeSection {
  key: string;
  label: string;
  selected: string[]; // one entry (the chip text) while the range is active
  range: RangeSlider;
}

export interface RangeValue {
  from?: number;
  to?: number;
}

/** Whole numbers from the URL; anything else counts as not set. */
export function readRange(params: URLSearchParams, fromKey: string, toKey: string): RangeValue {
  const read = (key: string) => {
    const raw = params.get(key);
    if (raw === null || raw.trim() === "") return undefined;
    const n = Number(raw);
    return Number.isInteger(n) ? n : undefined;
  };
  return { from: read(fromKey), to: read(toKey) };
}

/** Index of the stop for a value: the nearest stop, clamped to the slider. */
function stopIndex(values: number[], value: number | undefined, fallback: number): number {
  if (value === undefined) return fallback;
  let best = 0;
  values.forEach((v, i) => {
    if (Math.abs(v - value) < Math.abs(values[best] - value)) best = i;
  });
  return best;
}

/**
 * A slider section. `openTop` adds one stop above the last value that means
 * "no upper limit" (runtime "240+"); its label comes from `topLabel`.
 */
export function rangeSection(opts: {
  key: string;
  label: string;
  fromKey: string;
  toKey: string;
  legacyKeys?: string[]; // older params this slider replaces (chip removal drops them too)
  values: number[];
  format: (value: number) => string;
  current: RangeValue;
  topLabel?: string;
}): RangeSection {
  const values = [...opts.values];
  const labels = values.map(opts.format);
  if (opts.topLabel !== undefined) {
    // The extra stop has no value of its own; it is never sent.
    values.push(values[values.length - 1] + 1);
    labels.push(opts.topLabel);
  }
  const last = values.length - 1;
  // A reversed pair (hand-edited URL) is read the friendly way round, like the backend.
  let { from, to } = opts.current;
  if (from !== undefined && to !== undefined && from > to) [from, to] = [to, from];
  let fromIndex = stopIndex(values, from, 0);
  let toIndex = stopIndex(values, to, last);
  // A given upper bound is a real limit, so it never lands on the open stop
  // (to=300 on a 0-240+ slider reads as 240; pages send what the slider shows).
  if (opts.topLabel !== undefined && to !== undefined && toIndex === last) toIndex = last - 1;
  // The open stop is no lower bound either ("≥ 240+ min" would mean nothing new).
  if (opts.topLabel !== undefined && fromIndex === last) fromIndex = last - 1;
  if (fromIndex > toIndex) fromIndex = toIndex;
  const active = fromIndex > 0 || toIndex < last;
  return {
    key: opts.key,
    label: opts.label,
    selected: active ? [rangeText(labels, fromIndex, toIndex, last)] : [],
    range: { fromKey: opts.fromKey, toKey: opts.toKey, legacyKeys: opts.legacyKeys, values, labels, fromIndex, toIndex },
  };
}

/** "6 – 8", "≥ 6" or "≤ 8" from the stop labels. */
export function rangeText(labels: string[], fromIndex: number, toIndex: number, last: number): string {
  if (fromIndex > 0 && toIndex < last) return `${labels[fromIndex]} – ${labels[toIndex]}`;
  if (fromIndex > 0) return `≥ ${labels[fromIndex]}`;
  return `≤ ${labels[toIndex]}`;
}

/** The params a slider position sends: nothing for an end on its outer stop. */
export function rangeParams(slider: Pick<RangeSlider, "fromKey" | "toKey" | "values">, fromIndex: number, toIndex: number): [string, string][] {
  const last = slider.values.length - 1;
  const out: [string, string][] = [];
  if (fromIndex > 0) out.push([slider.fromKey, String(slider.values[fromIndex])]);
  if (toIndex < last) out.push([slider.toKey, String(slider.values[toIndex])]);
  return out;
}

/** Same params from the server-side section, for pagination links. */
export function appendRange(params: URLSearchParams, section: RangeSection): void {
  for (const [k, v] of rangeParams(section.range, section.range.fromIndex, section.range.toIndex)) params.set(k, v);
}

/** API params of several sliders, e.g. { year_from: 1990, runtime_to: 120 }. */
export function rangeApiParams(...sections: RangeSection[]): Record<string, number> {
  const out: Record<string, number> = {};
  for (const s of sections) {
    for (const [k, v] of rangeParams(s.range, s.range.fromIndex, s.range.toIndex)) out[k] = Number(v);
  }
  return out;
}

// Saved filters from before the sliders hold the older single-value params.
// min_rating=N becomes the lower end of the rating slider; year=/my_rating=
// values become the span from the smallest to the largest (one value = exactly
// that value; several values = everything between them).
const LEGACY_SAVED: Record<string, { key: string; span: boolean }> = {
  rating_from: { key: "min_rating", span: false },
  year_from: { key: "year", span: true },
  my_rating_from: { key: "my_rating", span: true },
};

/** Slider position for a saved filter's params, older params included. */
export function savedRangeValues(params: Record<string, string[]>, fromKey: string, toKey: string): RangeValue {
  const nums = (key: string) => (params[key] ?? []).filter((raw) => raw.trim() !== "").map(Number).filter(Number.isFinite);
  const [from] = nums(fromKey);
  const [to] = nums(toKey);
  if (from !== undefined || to !== undefined) return { from, to };
  const legacy = LEGACY_SAVED[fromKey];
  const old = legacy ? nums(legacy.key) : [];
  if (!legacy || old.length === 0) return {};
  return legacy.span ? { from: Math.min(...old), to: Math.max(...old) } : { from: old[0] };
}

export const steps =(from: number, to: number, step = 1): number[] =>
  Array.from({ length: Math.floor((to - from) / step) + 1 }, (_, i) => from + i * step);

/** Runtime stops: movies 0-240 min in 10-minute steps, episodes 0-120 in 5. */
export const RUNTIME_STOPS = {
  movie: steps(0, 240, 10),
  episode: steps(0, 120, 5),
} as const;

export const RATING_STOPS = steps(1, 10);
