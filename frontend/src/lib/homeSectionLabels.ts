import { m } from "../paraglide/messages.js";
import type { HomeSectionKey } from "./homeSections";

export function homeSectionLabel(key: HomeSectionKey): string {
  switch (key) {
    case "next_up": return m.section_next_up();
    case "continue_watching": return m.section_continue_watching();
    case "recently_added_movies": return m.section_recently_added_movies();
    case "recently_added_episodes": return m.section_recently_added_episodes();
    case "discover": return m.nav_discover();
    case "trending_movies": return m.section_trending_movies();
    case "trending_shows": return m.section_trending_shows();
    case "airing_today": return m.section_airing_today();
  }
}
