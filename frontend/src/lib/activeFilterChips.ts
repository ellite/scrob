// Active filter chips: one chip per active filter value above the results,
// each linking to the current URL without just that value. Reads the same
// section list the page passes to FilterPanel, so the panel and the chip row
// always agree.

export interface ChipSection {
  key: string; // query param name
  label: string; // section heading, e.g. "Genre"
  options?: { value: string; label: string }[];
  selected: string[];
  excluded?: string[]; // tristate sections: values sent as `exclude_<key>`
  // Slider: one chip that removes both ends (and any older param it replaces).
  range?: { fromKey: string; toKey: string; legacyKeys?: string[] };
}

export interface ActiveFilterChip {
  filter: string; // section label
  value: string; // option label, or the raw value when the section has no static options
  excluded: boolean;
  href: string; // current URL without this value (and without `page`)
}

export function activeFilterChips(sections: ChipSection[], url: URL): ActiveFilterChip[] {
  const hrefWithout = (param: string, value: string): string => {
    const entries = [...url.searchParams].filter(([key]) => key !== "page");
    let kept = entries.filter(([key, v]) => !(key === param && v === value));
    // The page may have normalised the value (e.g. "07" read as 7); if nothing
    // matched literally, drop the whole param so the chip never links to itself.
    if (kept.length === entries.length) kept = entries.filter(([key]) => key !== param);
    const qs = new URLSearchParams(kept).toString();
    return qs ? `${url.pathname}?${qs}` : url.pathname;
  };

  const chips: ActiveFilterChip[] = [];
  for (const section of sections) {
    if (section.range) {
      const drop = new Set([section.range.fromKey, section.range.toKey, ...(section.range.legacyKeys ?? [])]);
      const kept = [...url.searchParams].filter(([key]) => key !== "page" && !drop.has(key));
      const qs = new URLSearchParams(kept).toString();
      for (const value of section.selected) {
        chips.push({ filter: section.label, value, excluded: false, href: qs ? `${url.pathname}?${qs}` : url.pathname });
      }
      continue;
    }
    const labelOf = (value: string) => section.options?.find((o) => o.value === value)?.label ?? value;
    for (const value of section.selected) {
      chips.push({ filter: section.label, value: labelOf(value), excluded: false, href: hrefWithout(section.key, value) });
    }
    for (const value of section.excluded ?? []) {
      chips.push({ filter: section.label, value: labelOf(value), excluded: true, href: hrefWithout(`exclude_${section.key}`, value) });
    }
  }
  return chips;
}
