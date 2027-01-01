const BACKEND_PORT = (import.meta.env.BACKEND_PORT as string | undefined) ?? "7331";
const BASE = `http://localhost:${BACKEND_PORT}`;

type ParamValue = string | number | boolean | undefined;

async function request<T>(
  path: string,
  method: string = "GET",
  params?: Record<string, ParamValue | ParamValue[]>,
  body?: unknown,
  token?: string
): Promise<T> {
  const url = new URL(path.startsWith("/") ? path.slice(1) : path, BASE.endsWith("/") ? BASE : BASE + "/");
  if (params) {
    Object.entries(params).forEach(([k, v]) => {
      if (v === undefined) return;
      if (Array.isArray(v)) {
        v.forEach((item) => { if (item !== undefined) url.searchParams.append(k, String(item)); });
      } else {
        url.searchParams.set(k, String(v));
      }
    });
  }

  const headers: Record<string, string> = {};
  if (token) {
    headers["Authorization"] = `Bearer ${token}`;
  }

  let finalBody: BodyInit | undefined;
  if (body instanceof FormData) {
    finalBody = body;
  } else if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    finalBody = JSON.stringify(body);
  }

  const res = await fetch(url.toString(), {
    method,
    headers,
    body: finalBody,
  });

  if (!res.ok) {
    let errorDetail = "";
    try {
      const errorJson = await res.json();
      errorDetail = errorJson.detail || JSON.stringify(errorJson);
    } catch (e) {}
    throw new Error(`API ${res.status}: ${path} ${errorDetail}`);
  }
  return res.json();
}

async function get<T>(path: string, params?: Record<string, ParamValue | ParamValue[]>, token?: string): Promise<T> {
  return request<T>(path, "GET", params, undefined, token);
}

async function post<T>(path: string, body?: unknown, token?: string): Promise<T> {
  return request<T>(path, "POST", undefined, body, token);
}

async function put<T>(path: string, body?: unknown, token?: string): Promise<T> {
  return request<T>(path, "PUT", undefined, body, token);
}

async function patch<T>(path: string, body?: unknown, token?: string): Promise<T> {
  return request<T>(path, "PATCH", undefined, body, token);
}

async function del<T>(path: string, token?: string): Promise<T> {
  return request<T>(path, "DELETE", undefined, undefined, token);
}

// Shared sub-types

export interface CastMember {
  tmdb_id: number;
  name: string;
  character: string;
  profile_path: string | null;
}

export interface CrewMember {
  tmdb_id: number;
  name: string;
  job: string;
  profile_path: string | null;
}

export interface TvdbCrewMember {
  tmdb_id: null;
  person_id: number | null;
  name: string;
  job: string;
  profile_path: string | null;
}

export interface Network {
  id: number;
  name: string;
  logo_path: string | null;
}

export interface ProductionCompany {
  id: number;
  name: string;
  logo_path: string | null;
}

export interface SeasonMeta {
  season_number: number;
  name: string;
  overview: string | null;
  poster_path: string | null;
  episode_count: number;
  air_date: string | null;
  tmdb_season_id?: number | null;
  tmdb_rating?: number | null;
}

export interface SeasonState {
  watched: boolean;
  in_library: boolean;
  collection_pct: number;
  watch_pct: number;
  watch_started?: boolean;
  user_rating: number | null;
}

export interface EpisodeItem {
  last_watched_at?: string | null;
  id: number | null;
  // null for a TVDB-only episode (no TMDB counterpart); use `id` then.
  tmdb_id: number | null;
  tvdb_id?: number | null;
  episode_number: number;
  season_number?: number;
  canonical_season_number?: number;
  canonical_episode_number?: number;
  title: string;
  overview: string | null;
  air_date: string | null;
  poster_path: string | null;
  tmdb_rating: number;
  runtime: number | null;
  in_library: boolean;
  watched: boolean;
  user_rating: number | null;
  in_lists: number[];
}

export interface ShowSummary {
  tmdb_id: number;
  tvdb_id?: number | null;
  title: string;
  poster_path: string | null;
  backdrop_path: string | null;
  seasons_meta: SeasonMeta[];
}

export interface Season {
  show: ShowSummary;
  name: string;
  overview: string | null;
  poster_path: string | null;
  backdrop_path: string | null;
  air_date: string | null;
  tmdb_rating?: number | null;
  episodes: EpisodeItem[];
  season_number: number;
  play_count: number;
  watch_time_minutes: number;
  last_watched_at?: string | null;
  episode_order?: string;
  show_watched: boolean;
  season_watched: boolean;
  season_watch_pct: number;
  season_watch_started?: boolean;
  season_in_library: boolean;
  season_collection_pct: number;
  season_user_rating: number | null;
  show_in_lists: number[];
  show_in_library: boolean;
  show_collection_pct: number;
  show_request_enabled: boolean;
  show_is_monitored: boolean;
}

export interface EpisodeDetail {
  show: ShowSummary;
  title: string;
  overview: string | null;
  still_path: string | null;
  air_date: string | null;
  episode_number: number;
  season_number: number;
  episode_order?: string;
  canonical_season_number?: number;
  canonical_episode_number?: number;
  runtime: number | null;
  tmdb_rating: number | null;
  // null for a TVDB-only episode (no TMDB counterpart); use `id` then.
  tmdb_id: number | null;
  tvdb_id?: number | null;
  id: number | null;
  in_library: boolean;
  watched: boolean;
  in_lists: number[];
  collection_pct: number;
  user_rating?: number | null;
  play_count?: number;
  watch_time_minutes?: number;
  last_watched_at?: string | null;
  cast: CastMember[];
  crew: CrewMember[];
  guest_stars: CastMember[];
  episodes: EpisodeItem[];
  season?: {
    name: string;
    season_number: number;
    poster_path: string | null;
  };
  library: {
    resolution: string;
    video_codec: string;
    audio_codec: string;
    audio_channels: string;
    audio_languages: string[];
    subtitle_languages: string[];
  } | null;
}

export interface PersonCredit {
  tmdb_id: number;
  type: "movie" | "series";
  title: string;
  poster_path: string | null;
  release_date: string | null;
  character: string | null;
  jobs?: string[];
  watched?: boolean;
  in_lists?: number[];
  in_library?: boolean;
  collection_pct?: number;
}

export interface PersonCreditGroup {
  kind: "movie" | "series";
  job: string; // credit group, e.g. "Actor" or "Directing"
  total_credits: number;
  credits: PersonCredit[];
}

export interface PersonDetail {
  tmdb_id: number;
  name: string;
  profile_path: string | null;
  known_for_department: string | null;
  biography: string | null;
  birthday: string | null;
  place_of_birth: string | null;
  credits: PersonCredit[];
  credit_groups?: PersonCreditGroup[];
  available_jobs?: string[];
  total_credits: number;
  page: number;
  page_size: number;
  in_lists: number[];
  collection: "in" | "out" | null;
}

export interface WatchEvent {
  id: number;
  media: MediaItem;
  user_id: number;
  watched_at: string | null;
  completed: boolean;
  progress_percent: number | null;
  source?: string | null;
}

export interface SyncJob {
  id: number;
  source: string;
  status: string;
  total_items: number;
  processed_items: number;
  error_message: string | null;
  updated_at: string;
}

export interface ShowSeasonOverride {
  id: number;
  source_show_tmdb_id: number;
  source_season_number: number;
  source_show_title: string | null;
  target_show_tmdb_id: number | null;
  target_show_tvdb_id: number | null;
  target_source: "tmdb" | "tvdb";
  target_season_number: number;
  target_show_title: string | null;
}

// An item automatic removal took off a list, restorable for seven days (#338).
export interface ListRemoval {
  id: number;
  list_id: number;
  list_name: string | null;
  season_number: number | null;
  removed_at: string;
  media: { id: number; title: string; media_type: string; year: string | null; poster_path: string | null };
}

export interface UserList {
  auto_remove_watched: boolean;
  auto_remove_include_earlier: boolean;
  id: number;
  name: string;
  description: string | null;
  privacy_level: PrivacyLevel;
  // The user's native watchlist: every service's watchlist syncs with it,
  // and it can't be deleted.
  is_watchlist?: boolean;
  item_count: number;
  created_at: string;
  updated_at: string;
  preview_posters: { url: string; adult: boolean }[];
}

export interface PublicList extends UserList {
  username: string;
}

export interface ListItemEntry {
  id: number;
  list_id: number;
  added_at: string;
  sort_order: number;
  notes: string | null;
  media: MediaItem;
}

export interface ListDetail extends UserList {
  items: ListItemEntry[];
  is_owner: boolean;
}

// Main types

export type MediaType = "movie" | "series" | "episode" | "person" | "collection" | "network" | "studio";

export interface UserProfile {
  id: number;
  email: string;
  username: string;
  display_name: string;
  role: string;
  is_admin: boolean;
  api_key: string;
  totp_enabled: boolean;
  has_password: boolean;
  created_at: string;
}

export interface AdminUser {
  id: number;
  username: string;
  email: string;
  is_admin: boolean;
  api_key: string;
  created_at: string;
  avatar_url: string | null;
  totp_enabled?: boolean;
}

export interface GlobalSettings {
  tmdb_api_key: string | null;
  mdblist_api_key: string | null;
  tvdb_api_key: string | null;
  tvdb_subscriber_pin: string | null;
  radarr_url: string | null;
  radarr_token: string | null;
  radarr_root_folder: string | null;
  radarr_quality_profile: number | null;
  radarr_tags: number[] | null;
  sonarr_url: string | null;
  sonarr_token: string | null;
  sonarr_root_folder: string | null;
  sonarr_quality_profile: number | null;
  sonarr_tags: number[] | null;
  sonarr_season_folder: boolean;
  radarr_require_approval: boolean;
  sonarr_require_approval: boolean;
  default_episode_order: string | null;
  image_cache_enabled: boolean;
  image_cache_limit_gb: number | null;
  enable_logged_out_navigation: boolean;
  disable_comments: boolean;
}

export interface MediaRequestItem {
  id: number;
  tmdb_id: number;
  media_type: string;
  title: string;
  poster_path: string | null;
  status: "pending" | "approved" | "rejected";
  reviewed_by: number | null;
  created_at: string;
  updated_at: string;
  user: { id: number; username: string; display_name: string };
}

export interface LoginResponse {
  access_token: string | null;
  token_type: string;
  requires_2fa: boolean;
  temp_token: string | null;
  expires_in?: number | null;
}

export interface TotpSetupData {
  provisioning_uri: string;
  secret: string;
}

export interface DevicePending {
  client_name: string;
  scope: string;
  requested_at: string;
}

export interface DeviceGrant {
  id: number;
  client_name: string;
  scope: string;
  created_at: string;
  approved_at: string | null;
  last_seen_at: string | null;
}

export interface TotpBackupCode {
  id: number;
  code: string;
  used: boolean;
}

export interface TotpBackupCodesResponse {
  codes: TotpBackupCode[];
}

export interface OidcConfig {
  enabled: boolean;
  provider_name: string;
  disable_password_login: boolean;
  sso_logout_available: boolean;
  logout_url: string | null;
  pkce_enabled: boolean;
  id_token_validation: boolean;
}

export interface OidcAuthorizeResponse {
  auth_url: string;
  state: string;
  code_verifier: string | null;
  nonce: string | null;
}

export interface OidcIdentity {
  issuer: string;
  provider_name: string | null;
  created_at: string;
  last_login_at: string | null;
}

export interface OidcExchangeResponse {
  access_token: string;
  expires_in?: number;
}

export type PrivacyLevel = "public" | "friends_only" | "private";

export interface UserPreferences {
  display_name: string | null;
  bio: string | null;
  country: string | null;
  movie_genres: string[];
  show_genres: string[];
  disliked_genres: string[];
  streaming_services: string[];
  content_language: string | null;
  metadata_language: string | null;
  privacy_level: PrivacyLevel;
  avatar_url: string | null;
}

export interface UserSettings {
  tmdb_api_key: string | null;
  has_effective_tmdb_key: boolean;
  has_global_tmdb_key: boolean;

  tvdb_api_key: string | null;
  tvdb_subscriber_pin: string | null;
  has_effective_tvdb_key: boolean;
  has_global_tvdb_key: boolean;

  rpdb_api_key: string | null;
  has_rpdb_key: boolean;

  radarr_url: string | null;
  radarr_token: string | null;
  radarr_root_folder: string | null;
  radarr_quality_profile: number | null;
  radarr_tags: number[] | null;
  has_effective_radarr: boolean;

  sonarr_url: string | null;
  sonarr_token: string | null;
  sonarr_root_folder: string | null;
  sonarr_quality_profile: number | null;
  sonarr_tags: number[] | null;
  has_effective_sonarr: boolean;

  // Trakt
  trakt_connected: boolean;
  trakt_sync_watched: boolean;
  trakt_sync_ratings: boolean;
  trakt_sync_lists: boolean;
  trakt_watchlist_split: boolean;
  trakt_push_watched: boolean;
  trakt_push_ratings: boolean;
  trakt_push_lists: boolean;
  trakt_scrobble: boolean;
  trakt_show_comments: boolean;

  // Simkl
  simkl_client_id: string | null;
  simkl_connected: boolean;
  simkl_auth_v1?: boolean;
  simkl_sync_watched: boolean;
  simkl_sync_ratings: boolean;
  simkl_sync_lists: boolean;
  simkl_sync_dropped: boolean;
  simkl_push_watched: boolean;
  simkl_push_ratings: boolean;
  simkl_push_dropped: boolean;
  simkl_scrobble: boolean;

  // WeTrakr — no client_id field: Scrob ships a single app-owned key server-side
  wetrakr_connected: boolean;
  wetrakr_sync_watched: boolean;
  wetrakr_sync_ratings: boolean;
  wetrakr_push_watched: boolean;
  wetrakr_push_ratings: boolean;
  wetrakr_sync_lists: boolean;
  wetrakr_push_lists: boolean;
  wetrakr_sync_comments: boolean;
  wetrakr_push_comments: boolean;
  wetrakr_auto_sync_interval: number | null;
  wetrakr_auto_push_interval: number | null;

  // MDBList
  mdblist_api_key: string | null;
  mdblist_connected: boolean;
  has_global_mdblist_key: boolean;
  mdblist_sync_watched: boolean;
  mdblist_sync_ratings: boolean;
  mdblist_sync_watchlist: boolean;
  mdblist_push_watched: boolean;
  mdblist_push_ratings: boolean;
  mdblist_push_watchlist: boolean;

  preferences: UserPreferences | null;
  blur_explicit: boolean;
  time_format_24h: boolean;
  // Web UI language, one of the locales listed in project.inlang/settings.json;
  // null = follow the browser.
  ui_language: string | null;
  use_hls_player: boolean;
  show_play_button: boolean;
  shuffle_next_up: boolean;
  minimalist_next_up: boolean;
  next_up_by_recent_watch: boolean;
  rate_prompt_movies: boolean;
  rate_prompt_episodes: boolean;
  duplicate_watch_window_minutes: number | null;
  condense_history_by_show: boolean;
  one_click_watched?: boolean;
  home_sections?: { key: string; visible: boolean }[] | null;
  view_modes?: Partial<Record<"next_up" | "movies" | "shows", "grid" | "list">> | null;
  spoiler_protection?: Partial<Record<"titles" | "overviews" | "images" | "ratings" | "runtime" | "comments", boolean>> | null;
  rating_source: 'tmdb' | 'imdb' | 'tomatometer' | 'popcornmeter' | 'metacritic' | 'letterboxd' | 'trakt';
  rating_show_tmdb: boolean;
  /** Order key, or null to inherit server_episode_order. */
  default_episode_order: string | null;
  /** What default_episode_order = null resolves to (admin-configured). */
  server_episode_order: string;
}

export interface MediaServerConnection {
  id: number;
  user_id: number;
  type: "jellyfin" | "emby" | "plex" | "nuvio" | "stremio" | "arvio" | "silo";
  name: string;
  url: string;
  token: string;
  server_user_id: string | null;
  server_username: string | null;
  sync_collection: boolean;
  sync_watched: boolean;
  sync_ratings: boolean;
  sync_playback: boolean;
  ignore_unmatched?: boolean;
  push_watched: boolean;
  push_collection: boolean;
  push_playback: boolean;
  push_ratings: boolean;
  auto_sync_interval: number | null;
  auto_push_interval: number | null;
  plex_sync_watchlist?: boolean;
  plex_push_watchlist?: boolean;
  created_at: string;
}

export interface MediaServerConnectionCreate {
  type: "jellyfin" | "emby" | "plex" | "nuvio" | "stremio" | "arvio" | "silo";
  name: string;
  url: string;
  token: string;
  server_user_id?: string | null;
  server_username?: string | null;
  sync_collection?: boolean;
  sync_watched?: boolean;
  sync_ratings?: boolean;
  sync_playback?: boolean;
  ignore_unmatched?: boolean;
  push_watched?: boolean;
  push_collection?: boolean;
  push_playback?: boolean;
  push_ratings?: boolean;
  auto_sync_interval?: number | null;
  auto_push_interval?: number | null;
  plex_auth_token?: string | null;
  plex_account_id?: string | null;
  plex_machine_identifier?: string | null;
}

export type MediaServerConnectionUpdate = Partial<Omit<MediaServerConnectionCreate, "type">>;

export interface PlexPinStart {
  pin_id: number;
  auth_url: string;
  interval: number;
}

export interface PlexLoginConnection {
  uri: string;
  local: boolean;
  relay: boolean;
  protocol: string | null;
  reachable: boolean;
  label: string;
}

export interface PlexLoginServer {
  name: string;
  machine_identifier: string;
  owned: boolean;
  url: string;
  token: string;
  connections: PlexLoginConnection[];
}

export type PlexPinPoll =
  | { status: "pending" }
  | {
      status: "connected";
      account: { id: string; username: string; title: string; email: string };
      auth_token: string;
      servers: PlexLoginServer[];
    };

export interface ScrobbleConnection {
  id: number;
  user_id: number;
  type: "jellyfin" | "emby" | "plex";
  name: string;
  server_user_id: string | null;
  server_username: string | null;
  sync_collection: boolean;
  sync_watched: boolean;
  sync_playback: boolean;
  ignore_unmatched?: boolean;
  created_at: string;
}

export interface ScrobbleConnectionCreate {
  type: "jellyfin" | "emby" | "plex";
  name: string;
  server_user_id?: string | null;
  server_username?: string | null;
  sync_collection?: boolean;
  sync_watched?: boolean;
  sync_playback?: boolean;
  ignore_unmatched?: boolean;
}

export type ScrobbleConnectionUpdate = Pick<ScrobbleConnectionCreate, "sync_collection" | "sync_watched" | "sync_playback" | "ignore_unmatched">;

/** Narrows /history to one show, one season of it, or one list's titles (#321). */
export interface HistoryScopeParams {
  show_tmdb_id?: number;
  show_tvdb_id?: number;
  season?: number;
  list_id?: number;
}

export type HistoryScope =
  | { kind: "show"; title: string | null; poster_path: string | null; show_tmdb_id: number | null; show_tvdb_id: number | null; season: number | null; seasons: number[] }
  | { kind: "list"; title: string; list_id: number; is_watchlist: boolean };

export interface ServiceStatus {
  configured: boolean;
  connected: boolean;
  quality_profiles?: { id: number; name: string }[];
  root_folders?: { path: string; freeSpace: number }[];
  tags?: { id: number; label: string }[];
}

export interface ConnectionStatus {
  radarr: ServiceStatus;
  sonarr: ServiceStatus;
  trakt: ServiceStatus;
  simkl: ServiceStatus;
  wetrakr: ServiceStatus;
  mdblist: ServiceStatus;
}

export interface MediaItem {
  id: number | null;
  tmdb_id: number | null;
  tvdb_id?: number | null;
  type: MediaType;
  title: string;
  original_title?: string | null;
  overview?: string | null;
  poster_path: string | null;
  backdrop_path?: string | null;
  release_date?: string | null;
  tmdb_rating?: number | null;
  season_number?: number | null;
  episode_number?: number | null;
  runtime?: number | null;
  genres?: string[];
  cast?: CastMember[];
  crew?: CrewMember[];
  tagline?: string | null;
  status?: string | null;
  original_language?: string | null;
  age_rating?: string | null;
  imdb_id?: string | null;
  adult?: boolean;
  // Movie-only (#319) - TMDB tags these via community-added keywords rather
  // than a dedicated field, so they're derived server-side from the movie's
  // keyword list.
  has_mid_credits_scene?: boolean;
  has_post_credits_scene?: boolean;
  show_id?: number | null;
  show_title?: string | null;
  show_tmdb_id?: number | null;
  show_tvdb_id?: number | null;
  show_poster_path?: string | null;
  show_backdrop_path?: string | null;
  // The item's own provider ids besides tmdb_id. For an episode, tvdb_id is
  // the TVDB *episode* id. A TVDB-only episode has tvdb_id and no tmdb_id;
  // actions on it go through its local `id` (media_id) instead.
  tvdb_id?: number | null;
  imdb_id?: string | null;
  // True when this episode has no real TMDB counterpart and was enriched
  // from TVDB instead (see #101) — its season/episode numbers are TVDB's
  // raw numbers, not TMDB's, regardless of whether show_tmdb_id is set.
  tvdb_sourced?: boolean;
  // The show's episode-ordering preference (#174) and, when it's a non-aired
  // order, this item's position in that order - see lib/episodeHref.ts and
  // lib/media-format.ts's episodeCode/displaySeasonEpisode, which card and
  // link builders should go through rather than re-deriving.
  show_episode_order?: string | null;
  display_season_number?: number | null;
  display_episode_number?: number | null;
  next_up_hidden?: boolean;
  // Next Up only (#195): episode 1 of a later season, or a season's last episode.
  next_up_label?: "new_season" | "season_finale" | null;
  // Next Up remaining-content estimate (#170) — released unwatched episodes
  // for the show and their estimated total runtime in minutes.
  episodes_left?: number | null;
  remaining_runtime?: number | null;
  // Next Up only (#237) - the show's most recent watch (or, mid-rewatch, that
  // rewatch's own progress/start time), for interleaving this feed with
  // /continue-watching's own watched_at into one activity-sorted list.
  last_watched_at?: string | null;
  known_for_department?: string | null;
  // network / studio search results only
  logo_path?: string | null;
  origin_country?: string | null;
  in_library?: boolean;
  playable?: boolean;
  // Card action state
  watched?: boolean;
  in_lists?: number[];
  collection_pct?: number;
  watch_pct?: number;
  watch_started?: boolean;
  is_monitored?: boolean;
  request_enabled?: boolean;
  user_rating?: number | null;
  play_count?: number;
  watch_time_minutes?: number;
  library: {
    resolution: string;
    video_codec: string;
    audio_codec: string;
    audio_channels: string;
    audio_languages: string[];
    subtitle_languages: string[];
  } | null;
  where_to_watch?: { type: string; name: string; logo: string | null }[];
  collection?: {
    id: number;
    name: string;
    poster_path: string | null;
    backdrop_path: string | null;
    parts: MediaItem[];
  };
  production_companies?: ProductionCompany[];
  recommendations?: MediaItem[];
  release_dates?: { digital?: string | null; physical?: string | null } | null;
}

export interface SubtitleTrack {
  index: number;
  language: string | null;
  label: string | null;
  codec: string | null;
}

export interface PlaybackSource {
  connection_id: number;
  source: string;
  name: string;
  resolution: string | null;
  subtitles: SubtitleTrack[];
}

export interface NowPlayingMedia {
  id: number;
  tmdb_id: number;
  type: MediaType;
  title: string;
  poster_path: string | null;
  backdrop_path: string | null;
  season_number: number | null;
  episode_number: number | null;
  runtime: number | null;
  show_title?: string;
  show_tmdb_id?: number;
  show_tvdb_id?: number | null;
  show_poster_path?: string | null;
  tvdb_id?: number | null;
  imdb_id?: string | null;
  tvdb_sourced?: boolean;
  show_episode_order?: string | null;
  display_season_number?: number | null;
  display_episode_number?: number | null;
}

export interface NowPlayingSession {
  session_key: string;
  source: string;
  state: "playing" | "paused";
  progress_percent: number;
  progress_seconds: number;
  started_at: string;
  updated_at: string;
  media: NowPlayingMedia;
}

export interface ContinueWatchingItem {
  id: number;
  media: MediaItem;
  user_id: number;
  watched_at: string;
  progress_seconds: number | null;
  progress_percent: number | null;
  completed: boolean;
}

export interface DroppedShow {
  id: number;
  tmdb_id: number | null;
  tvdb_id: number | null;
  title: string;
  poster_path: string | null;
  year: string | null;
  status: string | null;
}

export interface ShowProgress {
  show_id: number;
  tmdb_id: number | null;
  tvdb_id: number | null;
  title: string;
  poster_path: string | null;
  status: string | null;
  episodes_total: number;
  episodes_watched: number;
  episodes_collected: number;
  watch_pct: number;
  collection_pct: number;
  last_watched_at: string | null;
}

export interface DroppedMovie {
  id: number;
  tmdb_id: number | null;
  title: string;
  poster_path: string | null;
  year: string | null;
}

export interface CollectionDetail {
  id: number;
  name: string;
  overview: string | null;
  poster_path: string | null;
  backdrop_path: string | null;
  genres: string[];
  cast: { tmdb_id: number; name: string; profile_path: string | null; appearances: number }[];
  parts: MediaItem[];
}

export interface StudioHeader {
  id: number;
  name: string;
  logo_path: string | null;
  origin_country: string | null;
  homepage: string | null;
}

export interface TvdbEpisode {
  last_watched_at?: string | null;
  tvdb_id: number | null;
  tmdb_id: number | null;
  show_tmdb_id: number | null;
  tmdb_season_number: number;
  tmdb_episode_number: number;
  unmatched: boolean;
  season_number: number;
  episode_number: number;
  name: string | null;
  overview: string | null;
  air_date: string | null;
  runtime: number | null;
  image_url: string | null;
  id: number | null;
  in_library: boolean;
  watched: boolean;
  user_rating: number | null;
  in_lists: number[];
}

export interface TvdbEpisodeDetail {
  tvdb_id: number | null;
  tmdb_id: number | null;
  show_tmdb_id: number | null;
  tmdb_season_number: number;
  tmdb_episode_number: number;
  unmatched: boolean;
  season_number: number;
  episode_number: number;
  name: string | null;
  overview: string | null;
  air_date: string | null;
  runtime: number | null;
  image_url: string | null;
  id: number | null;
  in_library: boolean;
  watched: boolean;
  user_rating: number | null;
  play_count: number;
  watch_time_minutes: number;
  last_watched_at?: string | null;
  in_lists: number[];
  library: {
    resolution: string | null;
    video_codec: string | null;
    audio_codec: string | null;
    audio_channels: string | null;
    audio_languages: string[] | null;
    subtitle_languages: string[] | null;
  } | null;
  cast: { tmdb_id: null; person_id: number | null; name: string; character: string; profile_path: string | null }[];
  crew: TvdbCrewMember[];
  episodes: { episode_number: number; name: string | null }[];
  show: { id: number | null; tvdb_id: number; tmdb_id: number | null; episode_order: "tvdb"; title: string; poster_path: string | null; backdrop_path: string | null };
  season: { name: string; season_number: number; poster_path: string | null };
}

export interface TvdbSeason {
  tvdb_id: number;
  season_number: number;
  name: string;
  overview: string | null;
  tmdb_rating: number | null;
  poster_path: string | null;
  backdrop_path: string | null;
  air_date: string | null;
  episodes: TvdbEpisode[];
  play_count: number;
  watch_time_minutes: number;
  last_watched_at?: string | null;
  season_in_library: boolean;
  season_watch_pct: number;
  season_watch_started?: boolean;
  season_watched: boolean;
  season_collection_pct: number;
  season_user_rating: number | null;
  show_in_library: boolean;
  show: {
    id: number | null;
    tvdb_id: number;
    tmdb_id: number | null;
    episode_order: "tvdb";
    title: string;
    poster_path: string | null;
    backdrop_path: string | null;
    seasons_meta: TvdbSeasonMeta[];
  };
}

export interface TvdbSeasonMeta {
  season_number: number;
  name: string;
  overview: string | null;
  tmdb_rating: number | null;
  poster_path: string | null;
  episode_count: number;
  air_date: string | null;
}

export interface ShowRewatch {
  started_at: string;
  watched: number;
  total: number;
}

export interface TvdbShow {
  id: number | null;
  tvdb_id: number;
  tmdb_id: number | null;
  type: string;
  title: string;
  original_title: string | null;
  overview: string | null;
  poster_path: string | null;
  backdrop_path: string | null;
  first_air_date: string | null;
  last_air_date: string | null;
  status: string | null;
  tagline: null;
  tmdb_rating: number | null;
  age_rating: string | null;
  original_language: string | null;
  imdb_id: string | null;
  tmdb_id_cross: number | null;
  episode_order: "tvdb";
  genres: string[];
  network: string | null;
  // TMDB networks (id + logo) when the show has a TMDB counterpart; the
  // name-only entries ({ id: null, logo_path: null }) are the TVDB fallback.
  networks: { id: number | null; name: string; logo_path: string | null; origin_country: string | null }[];
  seasons: TvdbSeasonMeta[];
  seasons_meta: TvdbSeasonMeta[];
  cast: { tmdb_id: null; person_id: number | null; name: string; character: string; profile_path: string | null }[];
  crew: TvdbCrewMember[];
  in_library: boolean;
  watched: boolean;
  watch_pct?: number;
  watch_started?: boolean;
  dropped: boolean;
  in_lists: number[];
  collection_pct: number;
  is_monitored: boolean;
  request_enabled: boolean;
  request_status: string | null;
  user_rating: number | null;
  play_count: number;
  watch_time_minutes: number;
  last_watched_at?: string | null;
  season_states: Record<number, SeasonState>;
  where_to_watch: { type: string; name: string; logo: string | null }[];
  rewatch?: ShowRewatch | null;
}

export interface EpisodeOrderOption {
  key: string;
  label: string;
  provider: "tmdb" | "tvdb";
}

export interface Show {
  id: number | null;
  tmdb_id: number;
  tvdb_id?: number | null;
  // Order key: "tmdb:aired" (default), "tvdb:official", "tvdb:dvd",
  // "tmdb:group:<id>", ... (#174). Legacy "tmdb"/"tvdb" no longer sent.
  episode_order: string;
  episode_order_label?: string | null;
  title: string;
  original_title: string | null;
  overview: string;
  poster_path: string | null;
  backdrop_path: string | null;
  tmdb_rating: number;
  genres: string[];
  in_library: boolean;
  watched: boolean;
  watch_pct?: number;
  watch_started?: boolean;
  in_lists: number[];
  collection_pct: number;
  is_monitored?: boolean;
  request_enabled?: boolean;
  seasons: Record<string, MediaItem[]>;
  seasons_meta: SeasonMeta[];
  season_states: Record<number, SeasonState>;
  cast: CastMember[];
  crew: CrewMember[];
  networks: Network[];
  recommendations: MediaItem[];
  tagline: string | null;
  status: string | null;
  original_language?: string | null;
  age_rating?: string | null;
  imdb_id?: string | null;
  adult?: boolean;
  user_rating?: number | null;
  play_count?: number;
  watch_time_minutes?: number;
  last_watched_at?: string | null;
  first_air_date: string | null;
  last_air_date: string | null;
  where_to_watch?: { type: string; name: string; logo: string | null }[];
  rewatch?: ShowRewatch | null;
}

export interface ProfileWatchedItem {
  tmdb_id: number;
  media_type: string;
  title: string;
  poster_path: string | null;
  backdrop_path: string | null;
  watched_at: string;
  show_title: string | null;
  show_tmdb_id: number | null;
  show_tvdb_id: number | null;
  show_poster_path: string | null;
  season_number: number | null;
  episode_number: number | null;
}

export interface ProfileRatedItem {
  tmdb_id: number;
  media_type: string;
  title: string;
  poster_path: string | null;
  backdrop_path: string | null;
  user_rating: number;
}

export interface UserSearchResult {
  id: number;
  username: string;
  display_name: string;
  avatar_url: string | null;
  country: string | null;
  movies_watched: number;
  shows_watched: number;
  total_collected: number;
  total_rated: number;
  follower_count: number;
  is_following: boolean;
  is_self: boolean;
}

export interface ProfileFollowEntry {
  id: number;
  display_name: string;
  avatar_url: string | null;
}

export interface ProfileListItem {
  id: number;
  name: string;
  description: string | null;
  privacy_level: PrivacyLevel;
  item_count: number;
  updated_at: string;
  preview_posters: { url: string; adult: boolean }[];
}

export interface ProfileCommentItem {
  id: number;
  content: string;
  media_type: string;
  tmdb_id: number | null;
  tvdb_id: number | null;
  season_number: number | null;
  episode_number: number | null;
  title: string | null;
  poster_path: string | null;
  created_at: string;
  wetrakr_comment_id?: number | null;
  wetrakr_source?: string | null;
}

export interface PublicProfile {
  id: number;
  username: string;
  display_name: string;
  bio: string | null;
  country: string | null;
  movie_genres: string[];
  show_genres: string[];
  created_at: string;
  total_watched: number;
  total_collected: number;
  movies_watched: number;
  shows_watched: number;
  total_rated: number;
  avatar_url: string | null;
  recently_watched_movies: ProfileWatchedItem[];
  recently_watched_shows: ProfileWatchedItem[];
  top_rated_movies: ProfileRatedItem[];
  top_rated_shows: ProfileRatedItem[];
  recent_comments: ProfileCommentItem[];
  lists: ProfileListItem[];
  follower_count: number;
  following_count: number;
  followers: ProfileFollowEntry[];
  following: ProfileFollowEntry[];
  is_following: boolean;
}

export interface UserStats {
  movies_watched: number;
  shows_watched: number;
  episodes_watched: number;
  total_watch_minutes: number;
  watch_activity: { month: string; movies: number; episodes: number }[];
  rating_distribution: { rating: number; count: number }[];
  avg_movie_rating: number | null;
  avg_show_rating: number | null;
  movies_collected: number;
  shows_collected: number;
  episodes_collected: number;
  movies_watched_collected: number;
  movies_unwatched_collected: number;
  shows_watched_collected: number;
  shows_unwatched_collected: number;
  weekday_activity: { day: string; avg: number }[];
}

export interface Comment {
  id: number;
  user_id: number;
  username: string;
  display_name: string;
  avatar_url: string | null;
  user_is_public: boolean;
  content: string;
  is_spoiler: boolean;
  created_at: string;
  updated_at?: string | null;
  wetrakr_comment_id?: number | null;
  wetrakr_source?: string | null;
}

export interface TraktComment {
  id: number;
  comment: string;
  spoiler: boolean;
  review: boolean;
  replies: number;
  likes: number;
  created_at: string;
  user: {
    username: string;
    private: boolean;
    name: string | null;
    vip: boolean;
    ids: { slug: string };
  };
}

export interface TraktCommentsResponse {
  enabled: boolean;
  resolved: boolean;
  comments: TraktComment[];
  trakt_url?: string;
}

export interface CalendarEntry {
  air_date: string;
  show_tmdb_id?: number | null;
  show_tvdb_id?: number | null;
  show_title: string;
  poster_path: string | null;
  season_number: number | null;
  episode_number: number | null;
  episode_name: string | null;
  collected: boolean;
  watched: boolean;
  // On the calendar only because the show is on the watchlist (#396).
  from_watchlist?: boolean;
}

export interface CalendarPayload {
  schema?: number;
  generated_at?: string;
  today: string;
  shows_checked?: number;
  entries: CalendarEntry[];
}

export interface CalendarResponse {
  sonarr_configured?: boolean;
  computed_at: string | null;
  cached: boolean;
  calendar: CalendarPayload;
}

// API calls
export const api = {
  externalRatings: {
    map: (token: string) =>
      get<{ source: string; show_tmdb: boolean; values: Record<string, number>; stale: string[]; missing: string[] }>("/external-ratings/map", undefined, token),
    get: (mediaType: string, tmdbId: number, token?: string) =>
      get<{ source: string; show_tmdb: boolean; has_api_key: boolean; ratings: Record<string, { value: number; votes: number | null; url: string | null }> }>(`/external-ratings/${mediaType}/${tmdbId}`, undefined, token),
  },
  auth: {
    login: (body: FormData) =>
      post<LoginResponse>("/auth/login", body),
    register: (body: unknown) =>
      post<{ id: number; email: string; username: string }>("/auth/register", body),
    registrationStatus: () =>
      get<{ enabled: boolean; smtp_configured: boolean }>("/auth/registration-status"),
    hasUsers: () =>
      get<{ has_users: boolean }>("/auth/has-users"),
    activateEmail: (token: string) =>
      post<{ success: boolean }>(`/auth/activate/${token}`, undefined),
    forgotPassword: (email: string) =>
      post<{ message: string }>("/auth/forgot-password", { email }),
    resetPassword: (token: string, new_password: string) =>
      post<{ message: string }>(`/auth/reset-password/${token}`, { new_password }),
    renewSession: (token: string) =>
      post<{ access_token: string | null; expires_in: number | null }>("/auth/session/renew", undefined, token),
    me: (token: string) =>
      get<UserProfile>("/auth/me", undefined, token),
    devicePending: (userCode: string, token: string) =>
      get<DevicePending>("/auth/device/pending", { user_code: userCode }, token),
    deviceGrants: (token: string) =>
      get<DeviceGrant[]>("/auth/device/grants", undefined, token),
    getSettings: (token: string) =>
      get<UserSettings>("/auth/settings", undefined, token),
    updateSettings: (settings: Partial<UserSettings>, token: string) =>
      patch<UserSettings>("/auth/settings", settings, token),
    changePassword: (body: unknown, token: string) =>
      post<{ message: string }>("/auth/change-password", body, token),
    deleteAccount: (token: string) =>
      del<{ message: string }>("/auth/me", token),
    regenerateApiKey: (token: string) =>
      post<UserProfile>("/auth/api-key/regenerate", undefined, token),
    getConnections: (token: string) =>
      get<MediaServerConnection[]>("/auth/connections", undefined, token),
    createConnection: (body: MediaServerConnectionCreate, token: string) =>
      post<MediaServerConnection>("/auth/connections", body, token),
    updateConnection: (id: number, body: MediaServerConnectionUpdate, token: string) =>
      patch<MediaServerConnection>(`/auth/connections/${id}`, body, token),
    deleteConnection: (id: number, token: string) =>
      del<{ status: string }>(`/auth/connections/${id}`, token),
    plexPinStart: (token: string) =>
      post<PlexPinStart>("/auth/plex/pin/start", undefined, token),
    plexPinPoll: (token: string) =>
      post<PlexPinPoll>("/auth/plex/pin/poll", undefined, token),
    startStremioLink: (token: string) =>
      post<{ code: string; link: string; qrcode: string }>("/auth/stremio/link/start", undefined, token),
    pollStremioLink: (body: { code: string; name: string }, token: string) =>
      post<{ status: "pending" | "connected"; connection?: MediaServerConnection }>("/auth/stremio/link/poll", body, token),
    getScrobbleConnections: (token: string) =>
      get<ScrobbleConnection[]>("/auth/scrobble-connections", undefined, token),
    createScrobbleConnection: (body: ScrobbleConnectionCreate, token: string) =>
      post<ScrobbleConnection>("/auth/scrobble-connections", body, token),
    updateScrobbleConnection: (id: number, body: ScrobbleConnectionUpdate, token: string) =>
      patch<ScrobbleConnection>(`/auth/scrobble-connections/${id}`, body, token),
    deleteScrobbleConnection: (id: number, token: string) =>
      del<{ status: string }>(`/auth/scrobble-connections/${id}`, token),
    testJellyfin: (url: string, token: string, jellyfinUserId: string | null, userToken: string) =>
      post<{ success: boolean; message: string }>("/auth/test-jellyfin", { url, token, user_id: jellyfinUserId }, userToken),
    testEmby: (url: string, token: string, embyUserId: string | null, userToken: string) =>
      post<{ success: boolean; message: string }>("/auth/test-emby", { url, token, user_id: embyUserId }, userToken),
    testPlex: (url: string, token: string, userToken: string) =>
      post<{ success: boolean; message: string }>("/auth/test-plex", { url, token }, userToken),
    testRadarr: (url: string, token: string, userToken: string) =>
      post<{ success: boolean; message: string }>("/auth/test-radarr", { url, token }, userToken),
    getRadarrProfiles: (url: string, token: string, userToken: string) =>
      post<{ quality_profiles: any[]; root_folders: any[] }>("/auth/radarr/profiles", { url, token }, userToken),
    testSonarr: (url: string, token: string, userToken: string) =>
      post<{ success: boolean; message: string }>("/auth/test-sonarr", { url, token }, userToken),
    getSonarrProfiles: (url: string, token: string, userToken: string) =>
      post<{ quality_profiles: any[]; root_folders: any[]; language_profiles: any[] }>("/auth/sonarr/profiles", { url, token }, userToken),
    testTmdb: (key: string, userToken: string) =>
      post<{ success: boolean; message: string }>("/auth/test-tmdb", { key }, userToken),
    getConnectionStatus: (token: string) =>
      get<ConnectionStatus>("/auth/connection-status", undefined, token),
    totp2faSetup: (token: string) =>
      post<TotpSetupData>("/auth/2fa/setup", undefined, token),
    totp2faEnable: (body: { secret: string; code: string }, token: string) =>
      post<TotpBackupCodesResponse>("/auth/2fa/enable", body, token),
    totp2faDisable: (body: { code: string }, token: string) =>
      post<{ status: string }>("/auth/2fa/disable", body, token),
    totp2faBackupCodes: (token: string) =>
      get<TotpBackupCodesResponse>("/auth/2fa/backup-codes", undefined, token),
    totp2faVerifyLogin: (body: { temp_token: string; code: string }) =>
      post<LoginResponse>("/auth/2fa/verify-login", body),
    oidcConfig: () =>
      get<OidcConfig>("/auth/oidc/config"),
    oidcAuthorize: () =>
      get<OidcAuthorizeResponse>("/auth/oidc/authorize"),
    oidcExchange: (body: { code: string; code_verifier?: string; nonce?: string; remember?: boolean }) =>
      post<OidcExchangeResponse>("/auth/oidc/exchange", body),
    oidcIdentities: (token: string) =>
      get<OidcIdentity[]>("/auth/oidc/identities", undefined, token),
    oidcUnlink: (body: { issuer: string }, token: string) =>
      post<{ status: string }>("/auth/oidc/unlink", body, token),
  },

  trakt: {
    deviceStart: (token: string) =>
      post<{ user_code: string; verification_url: string; expires_in: number; interval: number }>("/trakt/auth/device/start", undefined, token),
    devicePoll: (token: string) =>
      post<{ status: "pending" | "connected" }>("/trakt/auth/device/poll", undefined, token),
    disconnect: (token: string) =>
      del<{ status: string }>("/trakt/auth/disconnect", token),
    sync: (token: string) =>
      post<{ status: string; job_id: number; message: string }>("/trakt/sync", undefined, token),
  },

  simkl: {
    pinStart: (token: string) =>
      post<{ user_code: string; url: string; expires_in: number; interval: number }>("/simkl/auth/pin/start", undefined, token),
    pinPoll: (token: string) =>
      post<{ status: "pending" | "connected" }>("/simkl/auth/pin/poll", undefined, token),
    disconnect: (token: string) =>
      del<{ status: string }>("/simkl/auth/disconnect", token),
    sync: (token: string) =>
      post<{ status: string; job_id: number; message: string }>("/simkl/sync", undefined, token),
    push: (token: string) =>
      post<{ status: string; message: string }>("/simkl/push", undefined, token),
  },

  mdblist: {
    sync: (token: string) =>
      post<{ status: string; job_id: number; message: string }>("/mdblist/sync", undefined, token),
    push: (token: string) =>
      post<{ status: string; job_id: number; message: string }>("/mdblist/push", undefined, token),
  },

  media: {
    list: (params?: { type?: string; sort?: string; page?: number; genre?: string[]; year?: number[]; watched?: string[]; in_list?: string; my_rating?: number[] }, token?: string) =>
      get<{ page: number; page_size: number; total_pages: number; total_results: number; results: MediaItem[] }>("/media", params, token),

    years: (type: string, token?: string) =>
      get<{ years: number[] }>("/media/years", { type }, token),

    get: (type: string, tmdbId: number, token?: string) =>
      get<MediaItem>(`/media/${type}/${tmdbId}`, undefined, token),

    getRecommendations: (type: string, tmdbId: number, token?: string) =>
      get<{ results: MediaItem[] }>(`/media/${type}/${tmdbId}/recommendations`, undefined, token),

    getPerson: (
      personId: number,
      page: number = 1,
      token?: string,
      filters?: { collection?: "in" | "out" | ""; genre?: string[]; year?: number[]; minRating?: string; grouped?: boolean; creditKind?: "movie" | "series"; creditJob?: string; creditActivity?: string },
    ) =>
      get<PersonDetail>(`/media/person/${personId}`, {
        page,
        grouped: filters?.grouped || undefined,
        credit_kind: filters?.creditKind || undefined,
        credit_job: filters?.creditJob || undefined,
        credit_activity: filters?.creditActivity || undefined,
        collection: filters?.collection || undefined,
        genre: filters?.genre?.length ? filters.genre : undefined,
        year: filters?.year?.length ? filters.year : undefined,
        min_rating: filters?.minRating || undefined,
      }, token),

    getCollection: (collectionId: number, token?: string) =>
      get<CollectionDetail>(`/media/collection/${collectionId}`, undefined, token),

    getNetwork: (networkId: number, token?: string) =>
      get<StudioHeader>(`/media/network/${networkId}`, undefined, token),

    getCompany: (companyId: number, token?: string) =>
      get<StudioHeader>(`/media/company/${companyId}`, undefined, token),

    tmdbList: (params: { type: string; category?: string; page?: number; genre?: string[]; exclude_genre?: string[]; year?: number[]; min_rating?: number; status?: string; collection?: string[]; watch?: string[]; arr?: string[]; my_rating?: number[]; original_language?: string; exclude_language?: string[]; in_list?: string[]; dropped?: string[]; network?: number; company?: number }, token?: string) =>
      get<{ results: MediaItem[]; page: number; total_pages: number; total_results: number }>("/media/tmdb/list", params, token),

    search: (q: string, type?: string, page: number = 1, year?: number, token?: string, inLibrary?: boolean) =>
      get<{ results: MediaItem[]; page: number; total_pages: number; total_results: number }>("/media/search", { q, ...(type ? { type } : {}), page, ...(year ? { year } : {}), ...(inLibrary ? { in_library: true } : {}) }, token),

    searchTvdb: (q: string, token?: string) =>
      get<{ tvdb_id: number; title: string; overview: string | null; year: string | null; image_url: string | null; status: string | null; network: string | null }[]>("/media/search-tvdb", { q }, token),

    recentlyAdded: (type?: string, token?: string) =>
      get<{ results: MediaItem[] }>("/media/recently-added", type ? { type } : {}, token),

    onAirToday: (page: number = 1, token?: string) =>
      get<{ results: MediaItem[]; page: number; total_pages: number; total_results: number }>("/media/on-air-today", { page }, token),

    airingTodayCollected: (token?: string) =>
      get<{ results: MediaItem[] }>("/media/airing-today/collected", {}, token),

    publicPosterWall: () =>
      get<{ posters: { poster_path: string; title: string | null; media_type: "movie" | "series" }[] }>("/media/public/poster-wall"),

    trendingMovies: (page: number = 1, token?: string) =>
      get<{ results: MediaItem[]; page: number; total_pages: number; total_results: number }>("/media/trending/movies", { page }, token),

    trendingShows: (page: number = 1, token?: string) =>
      get<{ results: MediaItem[]; page: number; total_pages: number; total_results: number }>("/media/trending/shows", { page }, token),

    nowPlaying: (token?: string) =>
      get<{ results: MediaItem[] }>("/media/now-playing", {}, token),

    upcomingMovies: (token?: string) =>
      get<{ results: MediaItem[] }>("/media/upcoming", {}, token),

    onAirThisWeek: (token?: string) =>
      get<{ results: MediaItem[] }>("/media/on-air-this-week", {}, token),

    hiddenGems: (type: string = "movie", token?: string) =>
      get<{ results: MediaItem[] }>("/media/hidden-gems", { type }, token),

    recommended: (token?: string) =>
      get<{ results: MediaItem[] }>("/media/recommended", {}, token),

    forYou: (token?: string) =>
      get<{ results: MediaItem[] }>("/media/for-you", {}, token),

    collect: (body: { tmdb_id: number; media_type: string }, token: string) =>
      post<{ status: string; message: string }>("/media/collect", body, token),

    request: (type: string, tmdbId: number, token: string) =>
      post<{ status: string; movie?: any; series?: any }>(`/media/${type}/${tmdbId}/request`, undefined, token),

    uncollect: (tmdbId: number, mediaType: string, token: string) =>
      del<{ status: string }>(`/media/collect?tmdb_id=${tmdbId}&media_type=${mediaType}`, token),

    refreshMovie: (tmdbId: number, token: string) =>
      post<{ message: string }>(`/media/movie/${tmdbId}/refresh`, undefined, token),

    playbackSources: (type: string, tmdbId: number, token: string) =>
      get<PlaybackSource[]>(`/media/playback/${type}/${tmdbId}`, undefined, token),
  },

  shows: {
    list: (params?: { sort?: string; page?: number; page_size?: number; genre?: string[]; year?: number[]; status?: string[]; watched?: string[]; in_list?: string; my_rating?: number[] }, token?: string) =>
      get<{ page: number; page_size: number; total_results: number; total_pages: number; results: any[] }>("/shows", params, token),

    years: (token?: string) =>
      get<{ years: number[] }>("/shows/years", undefined, token),

    // The active episode ordering is the user's stored per-show preference,
    // resolved server-side (#174) - no query param needed.
    get: (seriesTmdbId: number, token?: string) =>
      get<Show>(`/shows/${seriesTmdbId}`, undefined, token),

    getRecommendations: (seriesTmdbId: number, token?: string) =>
      get<{ results: MediaItem[] }>(`/shows/${seriesTmdbId}/recommendations`, undefined, token),

    getSeason: (seriesTmdbId: number, seasonNumber: number, token?: string) =>
      get<Season>(`/shows/${seriesTmdbId}/season/${seasonNumber}`, undefined, token),

    getEpisode: (seriesTmdbId: number, seasonNumber: number, episodeNumber: number, token?: string) =>
      get<EpisodeDetail>(`/shows/${seriesTmdbId}/season/${seasonNumber}/${episodeNumber}`, undefined, token),

    refreshMetadata: (seriesTmdbId: number, token: string) =>
      post<{ message: string }>(`/shows/${seriesTmdbId}/refresh`, undefined, token),

    getEpisodeOrders: (seriesTmdbId: number, token?: string) =>
      get<{ orders: EpisodeOrderOption[]; selected: string }>(
        `/shows/${seriesTmdbId}/episode-orders`, undefined, token,
      ),

    setEpisodeOrder: (
      seriesTmdbId: number, orderKey: string, token: string,
      opts?: { label?: string | null; forceRefresh?: boolean },
    ) =>
      post<{
        status?: "started";
        job_id?: number;
        episode_order?: string;
        series_tmdb_id?: number;
        redirect?: string;
      }>(
        `/shows/${seriesTmdbId}/episode-order`,
        { episode_order: orderKey, order_label: opts?.label ?? null, force_refresh: opts?.forceRefresh ?? false },
        token,
      ),

    applyDefaultEpisodeOrder: (episodeOrder: "tmdb" | "tvdb", token: string) =>
      post<{
        status: "started" | "noop";
        job_id?: number;
        shows: number;
        episode_order: "tmdb" | "tvdb";
      }>(`/shows/episode-order/apply-default`, { order: episodeOrder }, token),

    getEpisodeOrderJob: (jobId: number, token: string) =>
      get<{
        status: string;
        total_items: number | null;
        processed_items: number | null;
        stats: { episode_order?: string; switched?: number; failed?: number } | null;
      }>(`/shows/episode-order/jobs/${jobId}`, undefined, token),

    getTvdb: (tvdbId: number, token?: string) =>
      get<TvdbShow>(`/shows/tvdb/${tvdbId}`, undefined, token),

    getTvdbSeason: (tvdbId: number, seasonNumber: number, token?: string) =>
      get<TvdbSeason>(`/shows/tvdb/${tvdbId}/season/${seasonNumber}`, undefined, token),

    getTvdbEpisode: (tvdbId: number, seasonNumber: number, episodeNumber: number, token?: string) =>
      get<TvdbEpisodeDetail>(`/shows/tvdb/${tvdbId}/season/${seasonNumber}/episode/${episodeNumber}`, undefined, token),
  },

  history: {
    list: (params?: HistoryScopeParams & { page?: number; page_size?: number; type?: string; q?: string }, token?: string) =>
      get<{ page: number; page_size: number; total_pages: number; total_results: number; results: WatchEvent[]; scope?: HistoryScope }>("/history", params, token),

    markAsWatched: (body: { tmdb_id: number; media_type: string; watched_at?: string | null; completed?: boolean }, token: string) =>
      post<{ message: string }>("/history", body, token),

    unwatchItem: (tmdbId: number, mediaType: string, token: string) =>
      del<{ status: string }>(`/history/item?tmdb_id=${tmdbId}&media_type=${mediaType}`, token),

    markSeasonWatched: (body: { series_tmdb_id: number; season_number: number }, token: string) =>
      post<{ status: string; count: number }>("/history/season", body, token),

    unmarkSeasonWatched: (seriesTmdbId: number, seasonNumber: number, token: string) =>
      del<{ status: string }>(`/history/season?series_tmdb_id=${seriesTmdbId}&season_number=${seasonNumber}`, token),

    markShowWatched: (body: { series_tmdb_id: number }, token: string) =>
      post<{ status: string; count: number }>("/history/show-all", body, token),

    unmarkShowWatched: (seriesTmdbId: number, token: string) =>
      del<{ status: string }>(`/history/show-all?series_tmdb_id=${seriesTmdbId}`, token),

    continueWatching: (token?: string) =>
      get<{ continue_watching: ContinueWatchingItem[] }>("/history/continue-watching", undefined, token),

    nextUp: (token?: string, limit?: number, includeHidden?: boolean) =>
      get<{ next_up: MediaItem[] }>("/history/next-up", { ...(limit ? { limit } : {}), ...(includeHidden ? { include_hidden: true } : {}) }, token),

    hideNextUp: (showId: number, token: string) =>
      post<{ status: string }>("/history/next-up/hide", { show_id: showId }, token),

    unhideNextUp: (showId: number, token: string) =>
      del<{ status: string }>(`/history/next-up/hide?show_id=${showId}`, token),

    nowPlaying: (token: string) =>
      get<{ now_playing: NowPlayingSession[] }>("/history/now-playing", undefined, token),

    dropped: (token?: string) =>
      get<{ shows: DroppedShow[]; movies: DroppedMovie[] }>("/history/dropped", undefined, token),

    progress: (
      params: { type?: "watched" | "collection"; sort?: string; hide_complete?: boolean; page?: number },
      token?: string,
    ) =>
      get<{ shows: ShowProgress[]; page: number; page_size: number; total: number; total_pages: number }>(
        "/history/progress", params, token,
      ),
  },

  lists: {
    getAll: (token: string) =>
      get<{ lists: UserList[] }>("/lists", undefined, token),
    getSummary: (token: string) =>
      get<{ lists: Pick<UserList, "id" | "name" | "is_watchlist" | "auto_remove_watched" | "auto_remove_include_earlier">[] }>(
        "/lists", { summary: "true" }, token),
    getRemovals: (token: string) =>
      get<{ removals: ListRemoval[] }>("/lists/removals", undefined, token),
    getPublic: (token?: string) =>
      get<{ lists: PublicList[] }>("/lists/public", undefined, token),
    create: (body: { name: string; description?: string; privacy_level?: PrivacyLevel }, token: string) =>
      post<UserList>("/lists", body, token),
    get: (id: number, token?: string) =>
      get<ListDetail>(`/lists/${id}`, undefined, token),
    update: (id: number, body: { name?: string; description?: string; privacy_level?: PrivacyLevel }, token: string) =>
      patch<UserList>(`/lists/${id}`, body, token),
    delete: (id: number, token: string) =>
      del<{ message: string }>(`/lists/${id}`, token),
    addItem: (listId: number, body: { tmdb_id: number; media_type: string }, token: string) =>
      post<ListItemEntry>(`/lists/${listId}/items`, body, token),
    removeItem: (listId: number, itemId: number, token: string) =>
      del<{ message: string }>(`/lists/${listId}/items/${itemId}`, token),
  },

  sync: {
    jellyfin: (params?: { movie_limit?: number; show_limit?: number }, token?: string) =>
      post<{ status: string; job_id: number; message: string }>("/sync/jellyfin", params, token),
    emby: (params?: { movie_limit?: number; show_limit?: number }, token?: string) =>
      post<{ status: string; job_id: number; message: string }>("/sync/emby", params, token),
    plex: (params?: { movie_limit?: number; show_limit?: number }, token?: string) =>
      post<{ status: string; job_id: number; message: string }>("/sync/plex", params, token),
    syncConnection: (connectionId: number, params?: { movie_limit?: number; show_limit?: number }, token?: string) =>
      post<{ status: string; job_id: number; message: string }>(`/sync/connection/${connectionId}`, params, token),
    fullResyncConnection: (connectionId: number, token: string) =>
      post<{ status: string; job_id: number; message: string }>(`/sync/connection/${connectionId}?full=true`, undefined, token),
    status: (token: string) =>
      get<SyncJob[]>("/sync/status", undefined, token),
    getConnectionLibraries: (connectionId: number, token: string) =>
      get<{ libraries: { id?: string; key?: string; name: string; type: string; selected: boolean }[]; all_selected: boolean }>(`/sync/connection/${connectionId}/libraries`, undefined, token),
    saveConnectionLibraries: (connectionId: number, body: { library_ids?: string[]; library_keys?: string[] }, token: string) =>
      put<{ saved: number }>(`/sync/connection/${connectionId}/libraries`, body, token),
    scanLibraries: (connectionId: number, token: string) =>
      post<{ status: string; message: string }>(`/sync/connection/${connectionId}/scan`, undefined, token),
    getSeasonOverrides: (token: string) =>
      get<ShowSeasonOverride[]>("/sync/season-overrides", undefined, token),
  },

  profile: {
    get: (token: string) =>
      get<UserPreferences>("/profile/me", undefined, token),
    getPublic: (userId: number, token?: string) =>
      get<PublicProfile>(`/profile/${userId}`, undefined, token),
    publicAccessStatus: () =>
      get<{ enable_logged_out_navigation: boolean; disable_comments: boolean; has_global_tvdb_key: boolean }>("/profile/public-access-status"),
    update: (body: Partial<UserPreferences>, token: string) =>
      patch<UserPreferences>("/profile/me", body, token),
    uploadAvatar: (formData: FormData, token: string) =>
      request<{ avatar_url: string }>("/profile/me/avatar", "POST", undefined, formData, token),
    deleteAvatar: (token: string) =>
      del<{ status: string }>("/profile/me/avatar", token),
    follow: (userId: number, token: string) =>
      post<{ status: string }>(`/profile/${userId}/follow`, undefined, token),
    unfollow: (userId: number, token: string) =>
      del<{ status: string }>(`/profile/${userId}/follow`, token),
    searchUsers: (q: string, token?: string) =>
      get<{ results: UserSearchResult[] }>("/profile/search", { q }, token),
    getStats: (userId: number, token?: string) =>
      get<UserStats>(`/profile/${userId}/stats`, undefined, token),
    topRatedMovies: (userId: number, page: number = 1, token?: string) =>
      get<{ results: ProfileRatedItem[]; page: number; total_pages: number; total_results: number }>(`/profile/${userId}/top-rated-movies`, { page }, token),
    topRatedShows: (userId: number, page: number = 1, token?: string) =>
      get<{ results: ProfileRatedItem[]; page: number; total_pages: number; total_results: number }>(`/profile/${userId}/top-rated-shows`, { page }, token),
    recentlyWatchedMovies: (userId: number, page: number = 1, token?: string) =>
      get<{ results: ProfileWatchedItem[]; page: number; total_pages: number; total_results: number }>(`/profile/${userId}/recently-watched-movies`, { page }, token),
    recentlyWatchedShows: (userId: number, page: number = 1, token?: string) =>
      get<{ results: ProfileWatchedItem[]; page: number; total_pages: number; total_results: number }>(`/profile/${userId}/recently-watched-shows`, { page }, token),
  },

  comments: {
    list: (params: { media_type: string; tmdb_id?: number; tvdb_id?: number; season_number?: number; episode_number?: number }, token?: string) =>
      get<Comment[]>("/comments", params, token),
    create: (body: { media_type: string; tmdb_id?: number; tvdb_id?: number; season_number?: number; episode_number?: number; content: string }, token: string) =>
      post<Comment>("/comments", body, token),
    update: (id: number, content: string, token: string) =>
      patch<{ id: number; content: string; updated_at: string | null }>(`/comments/${id}`, { content }, token),
    delete: (id: number, token: string) =>
      del<{ message: string }>(`/comments/${id}`, token),
  },

  traktComments: {
    list: (params: { media_type: "movie" | "show"; tmdb_id?: number; tvdb_id?: number; season_number?: number; episode_number?: number }, token?: string) =>
      get<TraktCommentsResponse>("/trakt/comments", params, token),
  },

  calendar: {
    get: (token?: string, cachedOnly?: boolean, days?: number, sonarrOnly?: boolean, sonarrMonitored?: boolean) =>
      get<CalendarResponse>("/calendar", { ...(cachedOnly ? { cached_only: true } : {}), ...(days ? { days } : {}), ...(sonarrOnly ? { sonarr_only: true } : {}), ...(sonarrMonitored ? { sonarr_monitored: true } : {}) }, token),
    refresh: (token?: string) =>
      post<CalendarResponse>("/calendar/refresh", undefined, token),
  },

  admin: {
    getSettings: (token: string) =>
      get<GlobalSettings>("/admin/settings", undefined, token),
    updateSettings: (body: Partial<GlobalSettings>, token: string) =>
      patch<GlobalSettings>("/admin/settings", body, token),
    listUsers: (token: string) =>
      get<AdminUser[]>("/admin/users", undefined, token),
    toggleAdmin: (userId: number, token: string) =>
      patch<AdminUser>(`/admin/users/${userId}/toggle-admin`, undefined, token),
    deleteUser: (userId: number, token: string) =>
      del<{ status: string }>(`/admin/users/${userId}`, token),
    getPendingCount: (token: string) =>
      get<{ pending: number }>("/admin/requests/pending-count", undefined, token),
    getRequests: (token: string) =>
      get<MediaRequestItem[]>("/admin/requests", undefined, token),
    approveRequest: (requestId: number, token: string) =>
      post<{ status: string }>(`/admin/requests/${requestId}/approve`, undefined, token),
    rejectRequest: (requestId: number, token: string) =>
      post<{ status: string }>(`/admin/requests/${requestId}/reject`, undefined, token),
  },
};

// Route TMDB and TheTVDB images through the backend image proxy (which serves
// a locally cached copy when the admin has enabled the image cache, or 302s to
// the origin otherwise). TheTVDB artwork has no size variants, so it uses the
// synthetic "tvdb" size bucket.
export function tmdbImageUrl(path: string | null | undefined, size: string = "w500"): string | null {
  if (!path) return null;
  if (path.startsWith("http://") || path.startsWith("https://")) {
    const tmdb = /image\.tmdb\.org\/t\/p\/([^/]+)(\/.+)$/.exec(path);
    if (tmdb) return `/api/proxy/media/image/${tmdb[1]}${tmdb[2]}`;
    const tvdb = /artworks\.thetvdb\.com(\/.+)$/.exec(path);
    if (tvdb) return `/api/proxy/media/image/tvdb${tvdb[1]}`;
    return path;
  }
  const cleanPath = path.startsWith("/") ? path : `/${path}`;
  return `/api/proxy/media/image/${size}${cleanPath}`;
}
