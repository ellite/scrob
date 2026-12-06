<div align="center">
  <img src="frontend/public/scrob.png" alt="Scrob Logo" width="120" />
  <h1>Scrob</h1>
  <p>Open-source, self-hosted media tracking - your personal Letterboxd + Trakt.</p>

  [![GitHub Stars](https://img.shields.io/github/stars/ellite/scrob?style=flat-square)](https://github.com/ellite/scrob/stargazers)
  [![Docker Pulls](https://img.shields.io/docker/pulls/bellamy/scrob?style=flat-square)](https://hub.docker.com/r/bellamy/scrob)
  [![GitHub Contributors](https://img.shields.io/github/contributors/ellite/scrob?style=flat-square)](https://github.com/ellite/scrob/graphs/contributors)
  [![GitHub Sponsors](https://img.shields.io/github/sponsors/ellite?style=flat-square)](https://github.com/sponsors/ellite)
  [![Latest Release](https://img.shields.io/github/v/release/ellite/scrob?style=flat-square)](https://github.com/ellite/scrob/releases/latest)
  [![Build](https://github.com/ellite/scrob/actions/workflows/release.yml/badge.svg?branch=main)](https://github.com/ellite/scrob/actions/workflows/release.yml)
</div>

---

Scrob syncs your libraries from **Jellyfin**, **Plex**, **Emby**, **Nuvio**, **ARVIO**, and **Stremio**, tracks your watch history, ratings, and personal lists, and can push watched activity back to connected providers - all from a clean, app-like web interface that installs as a PWA on any device.

## Seerr media requests

Administrators can configure Seerr in **Connections → Media Managers → Seerr**. Enter the base URL without `/api/v1` and the API key, then use **Test and retrieve** to select each Scrob user's Seerr account by name. Testing does not save settings or send a request. Saving verifies the mapped accounts. Leaving the key blank preserves the existing key. Users without a mapping cannot submit requests.

Movie and TV show requests from Scrob Web and compatible clients use the mapped Seerr account, preserving Seerr permissions, quotas and approval rules. The API key remains on the server. TV requests default to all seasons; the API also accepts a season selection. TVDB-only shows are not supported by this connector. Existing services configured in Seerr, including compatible SeerrCatalog endpoints, continue to handle approved requests.

Manage Seerr requests in Seerr. The Scrob Requests screen continues to display the local Radarr/Sonarr approval queue. A Seerr failure never falls back to another request service. Disable Seerr to restore the usual Radarr/Sonarr behavior. Seerr is disabled by default; the database migration only adds configuration columns. Back up the database before upgrading.

## Direct SeerrCatalog requests

In **Connections → Media Managers → SeerrCatalog**, enter the instance base URL and API key, then use **Test and retrieve** to select the SeerrCatalog account for each Scrob user. The key can be copied from **SeerrCatalog Settings → Connect to Scrob**. Use SeerrCatalog with the `/api/integrations/scrob/v1` integration API (Aerya/Stremio-Seerr-Catalog PR #40 or later).

[SeerrCatalog](https://github.com/Aerya/Stremio-Seerr-Catalog) connects Seerr catalogs to Stremio and [Ether-Remix](https://github.com/Remix-Media/Ether-Remix). This optional Scrob destination adds whole movies or series directly to the mapped personal catalog, without Seerr approvals. Catalog membership does not guarantee stream availability. Seerr and SeerrCatalog cannot be enabled simultaneously; there is no fallback to another destination on failure. TVDB-only titles and partial-season requests are not supported.

## Table of Contents

- [Features](#features)
- [Screenshots](#screenshots)
- [Getting Started](#getting-started)
  - [Docker Compose](#docker-compose)
  - [Omnibus (single container)](#omnibus-single-container)
  - [Docker Run](#docker-run)
  - [First Setup](#first-setup)
  - [Updating](#updating)
- [Configuration](#configuration)
  - [TheTVDB metadata](#thetvdb-metadata)
  - [RPDB rating posters](#rpdb-rating-posters)
- [ARVIO Cloud Synchronization](#arvio-cloud-synchronization)
- [Nuvio Cloud Synchronization](#nuvio-cloud-synchronization)
  - [Connect Nuvio](#connect-nuvio)
  - [Synchronization Directions](#synchronization-directions)
  - [Scheduling and Limitations](#scheduling-and-limitations)
- [Trakt Synchronization](#trakt-synchronization)
- [Yamtrack / Floppy Import](#yamtrack--floppy-import)
- [Stremio Synchronization](#stremio-synchronization)
  - [Connect Stremio](#connect-stremio)
  - [Stremio Synchronization Directions](#stremio-synchronization-directions)
  - [Scheduling, Full Resync, and Limitations](#scheduling-full-resync-and-limitations)
- [Simkl Synchronization](#simkl-synchronization)
- [MDBList Synchronization](#mdblist-synchronization)
- [Watchlist](#watchlist)
- [Webhooks](#webhooks-real-time-scrobbling)
  - [Jellyfin](#jellyfin)
  - [Plex](#plex)
  - [Emby](#emby)
  - [Kodi](#kodi)
- [OIDC / Single Sign-On](#oidc--single-sign-on)
- [Email Validation & SMTP](#email-validation--smtp)
- [Contributing](#contributing)
- [Contributors](#contributors)
- [Development](#development)
- [License](#license)

## Features

- **Multi-source sync**: Import libraries, watched status, and playback progress from Jellyfin, Plex, Emby, Nuvio, and Stremio.
- **Keep providers in sync**: Keep collection membership, watched status, and playback progress synchronized between media servers, Nuvio, and Stremio. Supports multiple server instances and Nuvio profiles.
- **Real-time scrobbling**: Webhooks from Jellyfin, Plex, Emby, and Kodi update your watch state as you play - no manual sync needed.
- **Manual scrobble**: Start a watching session directly from any movie or episode page. Pause, resume, stop, or mark as watched - session progress shows live on the home screen.
- **Trakt integration**: Sync your watched history, ratings, and lists from Trakt, and push Scrob activity back to Trakt automatically. Connecting live needs your own Trakt API app, which is free to create. You can also import a Trakt data export instead. See [Trakt Synchronization](#trakt-synchronization).
- **Simkl integration**: Sync your watched history and ratings from Simkl, and push Scrob activity back to Simkl automatically.
- **MDBList integration**: Pull watched history, ratings, and watchlist items from MDBList, and optionally push Scrob changes back using an MDBList API key.
- **Bingebase integration**: Push watch history and live scrobbles to your Bingebase account via personal Webhook URL.
- **Watch history & ratings**: Track every movie and episode you've watched, including multiple plays with individual timestamps. Log plays manually with a custom date, or remove individual entries - all from the watched button on any movie or episode page. Turn on **One-click watched** in Settings to log a play with a single click instead. Every show, season and list has its own history page. Rate them on a 10-point scale with optional reviews.
- **Season ratings**: Rate individual seasons separately from the overall show.
- **Rewatches**: Start a rewatch on any show and Scrob tracks progress for that cycle separately, without touching your original watch history.
- **Watchlist**: One watchlist that Plex, Trakt, MDBList and Simkl all sync with, so a title added on any of them shows up once and reaches the others. See [Watchlist](#watchlist).
- **Personal lists**: Create and curate lists of movies and shows. Mark them public to share with other users on the same instance.
- **Comments**: Leave comments on movies, shows, seasons, and episodes.
- **Social**: Follow other users and see their activity.
- **Release schedule**: Movie pages show the full release schedule - theatrical, digital, and physical dates - sourced from TMDB.
- **TMDB integration**: Rich metadata for every title - posters, backdrops, cast, crew, trailers, collections, and more.
- **RPDB rating posters**: Optionally use RatingPosterDB movie and show posters with embedded ratings. Configure your own key and customize the artwork and rating sources through RPDB.
- **Metadata language**: Set a preferred display language per profile - titles, overviews, and episode names show translated where available, independent of the rest of the UI's language.
- **Search**: Search TMDB across movies, shows, people, and collections, merged with your local library data.
- **Pick a Movie / Pick a Show**: Get a suggestion on what to watch next from your library or your streaming services based on your preferences.
- **Trending & Airing Today**: Daily trending movies and shows from TMDB, plus episodes airing today filtered to your collection.
- **Episode calendar**: A 15-day episode-by-episode schedule for shows you've collected, are watching, or have on your watchlist.
- **Continue Watching & Next Up**: Dashboard cards showing in-progress items and the next episode to watch in each series, with quick Watched, Lists and Collected actions on the Next Up banner.
- **Your homepage, your way**: Reorder or hide the homepage sections in Settings, and switch Next Up, Shows and Movies between the poster grid and a compact list.
- **Spoiler protection (opt-in)**: Blur episode titles, descriptions, images, ratings, runtime or comments on episodes you haven't watched yet. Click a blurred part to reveal it.
- **Statistics**: A per-user stats page - watch time, activity charts, ratings breakdown, and most-watched people/networks - filterable by all-time, year, month, week, or a custom period.
- **Season & episode tracking**: Detailed season views with per-episode watched state and progress.
- **Episode ordering**: Watch a show in an alternate episode order - DVD, absolute, alternate or regional order from TheTVDB, or any TMDB episode group (story arc, production, digital). Chosen per show from the **Episode order** control on the show page; every surface the show's episodes appear on - show, season and episode pages, Next Up, Now Playing, the calendar, history and cards - renumbers to match. Season navigation follows the selected order, including shows outside the local library and shows whose first display season is greater than 1. Unique distinctive episode titles can match across different TMDB and TVDB broadcast dates. Forcing an episode-order refresh rebuilds both the TMDB–TVDB mapping and the selected order’s display positions. TheTVDB-sourced orders need a TheTVDB key; TMDB episode groups don't.
- **Cast & crew pages**: Full filmography for any person, linked to your library.
- **Radarr & Sonarr integration**: Add movies and shows to Radarr/Sonarr directly from the Scrob UI.
- **Plex watchlist automation**: Automatically send items from your Plex watchlist (and selected friends' watchlists) to Radarr or Sonarr.
- **Two-Factor Authentication**: TOTP-based 2FA with backup codes, managed from the settings page.
- **OIDC / SSO**: Authenticate with any OpenID Connect provider (Authelia, Authentik, Keycloak, etc.).
- **Logged-out browsing (opt-in)**: Public profiles and lists require an account to view by default. An admin can enable **Allow browsing without an account** in the admin panel to let visitors browse without signing in.
- **Progressive Web App**: Install Scrob on any device - Android, iOS, or desktop - for a native app feel.
- **Single container**: Frontend and backend ship as one image on one port. No separate services to manage.
- **API documentation**: Full interactive OpenAPI docs at `/docs` (Swagger UI) and `/redoc` (ReDoc), useful if you're scripting against Scrob directly.

## Screenshots

<img src="docs/screenshots/scrobss.png" alt="Scrob" width="800">

<details>
<summary>View more screenshots</summary>

**Dashboard**
<img src="docs/screenshots/scrob-dashboard-dark.png" alt="Dashboard" width="800" />

**Explore**
<img src="docs/screenshots/scrob-explore-light.png" alt="Explore" width="800" />

**Movie**
<img src="docs/screenshots/scrob-movie-light.png" alt="Movie" width="800" />

**Show**
<img src="docs/screenshots/scrob-show-dark.png" alt="Show" width="800" />

**Season**
<img src="docs/screenshots/scrob-season-dark.png" alt="Season" width="800" />

**Episode**
<img src="docs/screenshots/scrob-episode-dark.png" alt="Episode" width="800" />

**Search**
<img src="docs/screenshots/scrob-search-light.png" alt="Search" width="800" />

**History (mobile)**
<img src="docs/screenshots/scrob-history-dark-mobile.png" alt="History mobile" width="800" />

**Lists (mobile)**
<img src="docs/screenshots/scrob-lists-light-mobile.png" alt="Lists mobile" width="800" />

**Settings**
<img src="docs/screenshots/scrob-settings-dark.png" alt="Settings" width="800" />


</details>

## Getting Started

### Prerequisites

- [Docker](https://docs.docker.com/get-docker/) and [Docker Compose](https://docs.docker.com/compose/install/)
- A [TMDB Read Access Token](https://www.themoviedb.org/settings/api) (free) - used for metadata, search, and images

### Docker Compose

> Images are hosted on **Docker Hub** (`bellamy/scrob`). A mirror is also available on GHCR (`ghcr.io/ellite/scrob`) if you prefer.

1. Download the compose file:

```bash
curl -o docker-compose.yaml https://raw.githubusercontent.com/ellite/scrob/main/docker-compose.yaml
```

2. Edit `docker-compose.yaml` and replace the required values:

```yaml
services:
  scrob-db:
    container_name: scrob-db
    image: postgres:16-alpine
    restart: unless-stopped
    environment:
      POSTGRES_USER: scrob
      POSTGRES_PASSWORD: changeme        # ← change this
      POSTGRES_DB: scrob
    volumes:
      - db_data:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U scrob -d scrob"]
      interval: 5s
      timeout: 5s
      retries: 10

  scrob:
    container_name: scrob
    image: bellamy/scrob:latest
    restart: unless-stopped
    depends_on:
      scrob-db:
        condition: service_healthy
    ports:
      - "7330:7330"
    environment:
      DATABASE_URL: postgresql+asyncpg://scrob:changeme@scrob-db:5432/scrob   # ← match password above
      SECRET_KEY: changeme               # ← generate with: openssl rand -hex 32
      TZ: UTC
    volumes:
      - scrob_data:/app/backend/data

volumes:
  db_data:
  scrob_data:
```

3. Start:

```bash
docker compose up -d
```

### Omnibus (single container)

The omnibus image bundles PostgreSQL inside the container - no separate database service needed. It's the simplest way to get started, especially on platforms like Unraid or Portainer where managing multiple containers is cumbersome.

> **Image tags:** `bellamy/scrob:latest-omnibus` / `ghcr.io/ellite/scrob:latest-omnibus`

1. Download the omnibus compose file:

```bash
curl -o docker-compose.yml https://raw.githubusercontent.com/ellite/scrob/main/docker-compose.omnibus.yml
```

2. Edit it and set your `SECRET_KEY`:

```yaml
SECRET_KEY: changeme   # ← generate with: openssl rand -hex 32
```

3. Start:

```bash
docker compose up -d
```

That's it - no database container, no `DATABASE_URL` to configure. PostgreSQL is initialised automatically on first run and persisted in the `scrob_db` volume.

**Switching to an external database later:** set `DATABASE_URL` in the environment and the embedded PostgreSQL will be skipped entirely. The omnibus image behaves identically to the standard image when `DATABASE_URL` is provided.

> **Note:** The embedded PostgreSQL major version is pinned by the image (currently PostgreSQL 17, from Alpine's `postgresql17` package). Major version upgrades of the bundled database require a manual data migration. If you anticipate needing to control the database version independently, use the standard two-container setup instead.

### Docker Run

**Standard image** (requires a separate PostgreSQL container):

```bash
# Create a dedicated network
docker network create scrob-net

# Start the database
docker run -d \
  --name scrob-db \
  --network scrob-net \
  --restart unless-stopped \
  -e POSTGRES_USER=scrob \
  -e POSTGRES_PASSWORD=changeme \
  -e POSTGRES_DB=scrob \
  -v scrob_db:/var/lib/postgresql/data \
  postgres:16-alpine

# Start Scrob
docker run -d \
  --name scrob \
  --network scrob-net \
  --restart unless-stopped \
  -p 7330:7330 \
  -e DATABASE_URL="postgresql+asyncpg://scrob:changeme@scrob-db:5432/scrob" \
  -e SECRET_KEY="$(openssl rand -hex 32)" \
  -e TZ=UTC \
  -v scrob_data:/app/backend/data \
  bellamy/scrob:latest
```

**Omnibus image** (PostgreSQL included - no separate container needed):

```bash
docker run -d \
  --name scrob \
  --restart unless-stopped \
  -p 7330:7330 \
  -e SECRET_KEY="$(openssl rand -hex 32)" \
  -e TZ=UTC \
  -v scrob_data:/app/backend/data \
  -v scrob_db:/app/postgres/data \
  bellamy/scrob:latest-omnibus
```

### First Setup

1. Open `http://localhost:7330` and create your account. The first account becomes admin and needs the **setup token**: Scrob prints it to the server log on startup (`docker compose logs scrob`) and stores it in `DATA_DIR/setup-token`, or you can set your own with `SETUP_TOKEN`.
2. Go to **Settings → General** to add your TMDB Read Access Token, then open **Connections → Media Players** to connect Jellyfin, Plex, Emby, Nuvio, or Stremio.
3. Select which libraries and synchronization directions to enable, then trigger your first sync.

For Nuvio, sign in and select one of the returned profiles. For Stremio, select **Connect Stremio**, then authorize the generated Link code or QR code in your Stremio account. See [Nuvio Cloud Synchronization](#nuvio-cloud-synchronization) and [Stremio Synchronization](#stremio-synchronization) for provider-specific behavior and limitations.

### Updating

```bash
docker compose pull && docker compose up -d
```

Database migrations run automatically on startup - no manual steps required.

## Configuration

| Variable | Default | Description |
|---|---|---|
| `SECRET_KEY` | - | **Required.** JWT signing key. Generate with `openssl rand -hex 32`. |
| `DATABASE_URL` | - | **Required** (standard image). PostgreSQL connection string (`postgresql+asyncpg://...`). Optional on the omnibus image - if omitted, the embedded database is used. |
| `ENABLE_REGISTRATIONS` | `false` | Allow new users to register. The first user can always register regardless of this setting, using the setup token (see `SETUP_TOKEN`). |
| `SETUP_TOKEN` | *(generated)* | Token required to create the first (admin) account or restore a backup while the instance has no users. When unset, one is generated, printed to the server log and stored in `DATA_DIR/setup-token` until the first account exists. |
| `REGISTRATION_MAX_ALLOWED_USERS` | `0` | Maximum number of registered users. `0` = unlimited. |
| `SESSION_REMEMBER_DAYS` | `30` | How long a login lasts when **Stay logged in** is ticked on the login page, for password and SSO logins. Without it a login lasts 7 days. |
| `LIST_IMPORT_MAX_ITEMS` | `10000` | Maximum number of items imported from a TMDB, TVDB, IMDb or MDBList list. Imports run in the background; a list longer than this is cut off and the import dialog says so. |
| `TZ` | `UTC` | Container timezone (e.g. `Europe/Lisbon`). |
| `PUID` | `1000` | User ID to run the process as. |
| `PGID` | `1000` | Group ID to run the process as. |
| `BACKEND_PORT` | `7331` | Internal port the backend binds to. Override only if `7331` conflicts on bare metal. |
| `LOG_LEVEL` | `INFO` | Log verbosity: `DEBUG`, `INFO`, `WARNING`, `ERROR` or `CRITICAL`. Setting `WARNING` or higher hides the per-request access log entirely. |
| `ACCESS_LOG_EXCLUDE` | webhooks and polled endpoints | Comma-separated path prefixes whose successful requests (status below 400) are not access-logged. Failed requests are always logged. Defaults to `/webhooks/,/auth/me,/auth/settings,/auth/session/renew,/sync/status,/history/now-playing,/admin/requests/pending-count`. Set it to an empty value to log every request. |
| `OIDC_ENABLED` | `false` | Enable OIDC login. |
| `OIDC_DISCOVERY_URL` | - | OpenID discovery document URL. When set, Scrob validates `id_token` signatures (JWKS), issuer, audience, and nonce. |
| `OIDC_DISABLE_PASSWORD_LOGIN` | `false` | Enforce OIDC-only login (disables username/password). |

#### Reducing log noise

By default Scrob does not log the successful webhook calls (media servers post on every playback progress tick) or the endpoints the web UI polls. To go further:

```yaml
environment:
  LOG_LEVEL: WARNING                                   # no per-request lines at all
  # ACCESS_LOG_EXCLUDE: "/webhooks/,/history/"         # or choose your own noisy prefixes
  # ACCESS_LOG_EXCLUDE: ""                             # or log every request again
```

See `docker-compose.yaml` for the full list of OIDC variables and other variables.

### Docker secrets

Any setting can be read from a file instead of an environment variable by adding the `_FILE` suffix to its name, which is how Docker Compose secrets are mounted under `/run/secrets`. This works for every variable in the table above, including `SECRET_KEY`, `POSTGRES_PASSWORD`, `SMTP_PASSWORD` and `OIDC_CLIENT_SECRET`. If both `NAME` and `NAME_FILE` are set, `NAME` wins. A trailing newline in the file is ignored, and Scrob refuses to start if a `_FILE` path cannot be read.

```yaml
services:
  scrob:
    environment:
      SECRET_KEY_FILE: /run/secrets/scrob_secret_key
      POSTGRES_PASSWORD_FILE: /run/secrets/scrob_db_password
    secrets:
      - scrob_secret_key
      - scrob_db_password

secrets:
  scrob_secret_key:
    file: ./secrets/scrob_secret_key.txt
  scrob_db_password:
    file: ./secrets/scrob_db_password.txt
```

### Reverse proxy

Scrob listens on port `7330`. Place a reverse proxy (Caddy, Nginx, Traefik) in front for HTTPS - required for the PWA install prompt on non-localhost addresses.

```
# Caddyfile
scrob.yourdomain.com {
    reverse_proxy localhost:7330
}
```

### External PostgreSQL

Remove the `scrob-db` service and set `DATABASE_URL` to your existing instance:

```yaml
DATABASE_URL: postgresql+asyncpg://user:password@your-db-host:5432/scrob
```

### TheTVDB metadata

TMDB covers the great majority of titles. A **TheTVDB** key is optional and only affects TVDB-specific paths:

- shows and episodes that exist on TheTVDB but not on TMDB;
- alternate episode orderings from TheTVDB - DVD, absolute (common for anime), alternate, regional - plus TVDB season metadata, selectable per show under **Episode order** (TMDB episode groups work without a key);
- matching otherwise-unmatched local episodes through TheTVDB.

With no key configured, all of the above fall back to TMDB-only behaviour; nothing else is affected.

**Which credential to get.** TheTVDB v4 has two key types:

| Type | Where | Auth | Notes |
|---|---|---|---|
| Free **project** key | [thetvdb.com/api-information](https://thetvdb.com/api-information) | API key only | Free for projects under the revenue threshold in TheTVDB's terms. Requires attribution - Scrob displays a "Metadata provided by TheTVDB" link on every TVDB-sourced page and in **About**. |
| **Subscriber-supported** key | TheTVDB dashboard | API key **+ subscriber PIN** | Enter both the key and the PIN in Scrob. |

Configure it per-user in **Settings → General → TVDB API Key** (with the **Subscriber PIN** field for a subscriber key), or server-wide in **Admin → Settings → TVDB** as a fallback for all users. Use **Test key** to verify the pair before saving.

**Rotation / revocation.** Scrob caches the TheTVDB login token in memory for up to 29 days per key. After changing or removing the key or PIN in settings, the new credential takes effect on the next lookup; a stale token for the old credential is discarded on restart.

### RPDB rating posters

To enable [RatingPosterDB](https://ratingposterdb.com/) posters, enter your RPDB API key in **Settings → General → RPDB API Key**, test it, and save. This is a personal display preference: it applies only to your browsing, including when viewing another user's public profile or list. Clear the key and save to return to the original artwork.

Choose poster styles and rating sources in the [RPDB manager](https://manager.ratingposterdb.com/); available customizations depend on your RPDB plan. Scrob uses RPDB's account-default posters and falls back to the original artwork when an RPDB image cannot load. Movie and show portraits, including parent-show portraits in history and Next Up, can use RPDB. Episode stills, season-specific artwork, backdrops, people and collection artwork stay unchanged.

Rating posters are fetched server-side through the same image proxy as TMDB and TheTVDB artwork, so your key stays on the server and is never placed in the page. It is not written into shared media metadata, and data exports include it only when you explicitly select **API Keys**. Existing metadata and the server's image cache are unchanged.

## ARVIO Cloud Synchronization

Scrob supports pull synchronization from **ARVIO Cloud** (`https://auth.arvio.tv/.netlify/functions`), importing watched movies, watched episodes, and continue watching playback progress per profile.

### Connect ARVIO

1. Go to **Connections → Media Players** and select **ARVIO**.
2. Sign in with your ARVIO Cloud email and password (or enter an existing ARVIO refresh token directly).
3. Select the ARVIO profile to synchronize.

### Configuration

| Variable | Default | Description |
|---|---|---|
| `ARVIO_APP_ANON_KEY` | *(Official embedded key)* | Public anon API key for `auth.arvio.tv`. The official key is embedded by default. |

### CI Key Verification Guardrail

The GitHub Actions workflow (`.github/workflows/docker-x64.yml`) automatically validates the embedded `ARVIO_APP_ANON_KEY` against `auth.arvio.tv` during every container build, ensuring builds fail immediately with a GitHub workflow error if the public key is ever rotated.

## Nuvio Cloud Synchronization

Scrob connects to the [Nuvio public Cloud API](https://nuvio.tv/docs) at `https://api.nuvio.tv` by default and also supports self-hosted Nuvio backends. A TMDB Read Access Token must be configured in Scrob so Nuvio content identifiers can be matched to movies and shows.

### Connect Nuvio

1. Open **Connections → Media Players** and select **Add Connection**.
2. Choose **Nuvio**, then enter a connection name, your Nuvio email, and your Nuvio password. To use a self-hosted backend, replace the default Cloud API URL with its Supabase project URL.
3. Select **Test** to authenticate and load the profiles attached to the account.
4. Select the Nuvio profile to synchronize, choose the pull and push options, then select **Add**.

Scrob exchanges the email and password for a refresh token. The password is never persisted. Refresh-token rotation is handled automatically during connection checks and synchronization.

Each connection targets one Nuvio profile. Add another connection if you need to synchronize another profile from the same account.

### Self-hosted Backends

Set `NUVIO_APP_ANON_KEY` to the anon/public key for your self-hosted Nuvio Supabase project, then enter that project's URL in the editable **Cloud API URL** field when adding the connection. If the variable is unset, Scrob continues to use the official Nuvio publishable key.

### Synchronization Directions

| Direction | Setting | Behavior |
|---|---|---|
| Nuvio → Scrob | **Collection status** | Imports the profile's library movies and series. |
| Nuvio → Scrob | **Watched status** | Imports watched movies and episodes with their latest watch timestamps. |
| Nuvio → Scrob | **Playback progress** | Imports position and duration into Continue Watching. |
| Scrob → Nuvio | **Collection status** | Adds or removes library membership while preserving unrelated Nuvio items. |
| Scrob → Nuvio | **Watched status** | Pushes watched and unwatched changes made in Scrob or imported from another connected provider. |
| Scrob → Nuvio | **Playback progress** | Pushes current playback positions into Nuvio's Continue Watching state as non-destructive upserts. |

**Sync now** runs an inbound synchronization using the enabled Nuvio → Scrob settings. **Push** sends the enabled collection, watched-history, and playback-progress data from Scrob to Nuvio. Pushes use merge semantics and preserve unrelated remote items.

Ratings are not synchronized with Nuvio.

### Scheduling and Limitations

**Auto Pull** and **Auto Push** can run independently every 15 minutes, 30 minutes, 1 hour, 3 hours, 6 hours, 12 hours, 24 hours, or 48 hours. Nuvio synchronization is polling-based; Nuvio does not use the media-server webhook URLs documented below.

For Plex, Jellyfin, Emby and Nuvio, an Auto Push only sends what changed since the previous push: ratings and watched status the server already received with the same value are skipped, and items that were not found on the server are not searched for again for 24 hours. The **Push** button always reconciles everything, and Auto Push does the same once a week, so a value edited directly on the server is put back within a week at most.

Inbound Nuvio identifiers are normalized to TMDB for Scrob's internal matching. Before an outbound push, Scrob resolves those TMDB identifiers to Nuvio-compatible bare IMDb identifiers (`tt...`) and caches the mapping. Unsupported identifiers are skipped rather than attached to the wrong title.

## Trakt Synchronization

There are two ways to get your Trakt data into Scrob:

| | Needs | Imports | Pushes Scrob → Trakt |
|---|---|---|---|
| **OAuth connection** | Your own Trakt API app (free) | Watched history, ratings, lists - kept in sync automatically | Yes - watched status, ratings, collection, lists, live "now watching" |
| **Export import** | Nothing | Watched history, ratings (including per-episode), lists - one-time snapshot per upload | No - pull only |

### OAuth connection

Creating a Trakt API app no longer needs VIP: Trakt asks for a GitHub account linked in its developer portal instead. Since October 1, 2026, new apps get a Client ID but no Client Secret. Scrob works either way: without a secret it signs in with PKCE, and an older app that still has a secret keeps working as before.

1. Go to [trakt.tv/oauth/applications/new](https://trakt.tv/oauth/applications/new) and create an application. Use `urn:ietf:wg:oauth:2.0:oob` as the redirect URI.
2. Open **Connections → Media Trackers → Trakt**, paste the Client ID (and the Client Secret, only if your app has one), and select **Connect Trakt**.
3. Enter the code shown at the provided URL to authorize, on trakt.tv.
4. Choose what to import under **Trakt → Scrob**, then select **Pull** (incremental) or **Full resync**.
5. Enable the desired **Scrob → Trakt** options to push watched status, ratings, collection, lists, or live scrobbling back to Trakt.

### Export import

1. On trakt.tv, go to **Settings → Data** and select **Export now** to download your export zip.
2. In Scrob, open **Connections → Import**, select the **Trakt** tab, then drop the zip on the upload box (or click it to browse).
3. Choose what to import - Watched History, Ratings (including per-episode), and/or Lists, all preselected by default - then confirm. This is a one-shot, per-upload choice, independent of the **Trakt → Scrob** preferences used by the OAuth pull.

Re-uploading a newer export is safe to do any time you want to catch up on new activity - imported watch plays and ratings are deduplicated, so nothing is imported twice.

**Auto Pull** and **Auto Push** apply only to the OAuth connection and can run independently every 15 minutes, 30 minutes, 1 hour, 3 hours, 6 hours, 12 hours, 24 hours, or 48 hours.

## Yamtrack / Floppy Import

Scrob can import a one-time CSV export from [Yamtrack](https://github.com/FuzzyGrim/Yamtrack) or its fork [Floppy](https://github.com/dannyvfilms/Floppy).

1. Export your data from Yamtrack or Floppy (their respective **Export** page).
2. In Scrob, open **Connections → Import**, select the **Yamtrack** tab, then drop the `.csv` file on the upload box.
3. Choose what to import - watched history, ratings, and comments are always available. Collection and lists are only populated by a **Floppy** export; a vanilla Yamtrack export doesn't include them, so those options add nothing.

This is a pull-only, one-shot import, like the Trakt export path above - there's no ongoing sync or connection left behind afterward. Re-uploading a newer export is safe; imported items are deduplicated. Requires a TMDB Read Access Token configured in Scrob.

## Stremio Synchronization

Scrob uses Stremio's account datastore API at `https://api.strem.io`, the official Link flow at `https://link.stremio.com`, and Cinemeta episode metadata. Configure a TMDB Read Access Token in Scrob before synchronizing so Stremio IMDb identifiers can be mapped to Scrob media.

### Connect Stremio

1. Open **Connections → Media Players** and select **Add Connection**.
2. Choose **Stremio**, enter a connection name, and select **Connect Stremio**.
3. Open the generated authorization link or scan its QR code, then approve the connection in Stremio.
4. Return to Scrob. The page detects the authorization and creates the connection automatically.

Scrob never asks for or stores your Stremio password. The Link flow returns an account authorization key, which is stored server-side and redacted from frontend API responses. Deleting the connection logs out that Stremio session. Each Scrob user can have one Stremio connection.

Authorization links expire in the Scrob interface after 10 minutes. Select **Connect Stremio** again to generate a fresh code.

### Stremio Synchronization Directions

| Direction | Setting | Behavior |
|---|---|---|
| Stremio → Scrob | **Collection status** | Imports active Stremio library movies and series. |
| Stremio → Scrob | **Watched status** | Imports watched movies and episodes. Series episode state is decoded from Stremio's watched bitfield using Cinemeta episode order. |
| Stremio → Scrob | **Playback progress** | Imports the current movie or episode position and duration into Continue Watching. |
| Scrob → Stremio | **Collection status** | Adds local collection items and removes only items previously pushed by this Scrob connection. Items created directly in Stremio are preserved. |
| Scrob → Stremio | **Watched status** | Merges movie and episode watched state into the existing Stremio record. |
| Scrob → Stremio | **Playback progress** | Merges the current playback position, duration, and episode identifier into Stremio. |

**Sync now** performs an inbound pull. The first pull reads the complete Stremio library; later pulls use Stremio modification metadata with a five-minute overlap window. **Push** sends the complete set of enabled outbound data. Changes imported from another provider are also forwarded to Stremio when the corresponding outbound option is enabled.

Outbound writes first fetch the current Stremio record and preserve unknown fields, addon metadata, and unrelated remote items. No-op records are skipped. Ratings and Stremio addons are not synchronized.

### Scheduling, Full Resync, and Limitations

**Auto Pull** and **Auto Push** use separate schedules and can run every 15 minutes, 30 minutes, 1 hour, 3 hours, 6 hours, 12 hours, 24 hours, or 48 hours.

Use **Full resync** when the incremental cursor must be rebuilt. It reads the complete Stremio library and reconciles only collection sources owned by that Stremio connection; collection entries still backed by Jellyfin, Plex, Emby, Nuvio, or another source remain in Scrob.

Stremio exposes a current watched state rather than Scrob's complete per-play history. For series, Stremio stores a watched-episode bitfield and one `lastWatched` timestamp for the item, so repeated episode plays and their individual timestamps cannot be reconstructed exactly. Playback progress represents one current movie or episode per library item.

## Simkl Synchronization

1. Open **Connections → Media Trackers → Simkl** and select **Connect Simkl**. There is no app to register or Client ID to enter.
2. Go to the shown URL and enter the displayed PIN to authorize, on simkl.com.
3. Choose what to import under **Simkl → Scrob**, then select **Pull**.
4. Enable the desired **Scrob → Simkl** options to push watched status, ratings, or live scrobbling back to Simkl.

Scrob signs in with Simkl's AUTH V2 device flow through its own Simkl app, and refreshes the short-lived tokens automatically in the background. Connections made earlier through Simkl's retiring AUTH V1 keep working until Simkl switches it off (expected around April 2027); disconnect and connect again to move to V2.

| Direction | Setting | Behavior |
|---|---|---|
| Simkl → Scrob | **Watched history** | Imports watched movies and episodes. |
| Simkl → Scrob | **Ratings** | Imports ratings. |
| Simkl → Scrob | **Lists / Watchlist** | Syncs "plan to watch" items into the [Watchlist](#watchlist): new ones are added, ones removed on Simkl are removed. |
| Simkl → Scrob | **Dropped shows** | Marks shows you dropped on Simkl as dropped in Scrob. Only shows Scrob already knows are marked, and a show un-dropped on Simkl is not un-dropped in Scrob. Off by default. |
| Scrob → Simkl | **Watched status** | Pushes watched and unwatched changes made in Scrob or imported from another connected provider. |
| Scrob → Simkl | **Ratings** | Pushes rating changes. |
| Scrob → Simkl | **Dropped shows** | Moves shows you drop in Scrob to Simkl's Dropped list, and the manual **Push** or **Auto Push** adds any that are missing. Un-dropping in Scrob moves a show that is still in Simkl's Dropped list to **Completed** (ended and fully watched), **Watching** (some episodes watched) or **On Hold** (nothing watched). A show you have since moved to another list on Simkl is left alone. Off by default. |
| Scrob → Simkl | **Live scrobbling** | Pushes playback start/stop events from webhooks and manual scrobble sessions in real time. |

The manual **Push** action sends the complete enabled watched-history and ratings snapshot, in batches of 50 items per request. Collection membership and the Simkl watchlist are not pushed back to Simkl.

**Auto Pull** and **Auto Push** can run independently every 15 minutes, 30 minutes, 1 hour, 3 hours, 6 hours, 12 hours, 24 hours, or 48 hours.

## MDBList Synchronization

1. Open **Connections → Media Trackers → MDBList**.
2. Copy the API key from [MDBList Preferences](https://mdblist.com/preferences), paste it into Scrob, and select **Save Changes**.
3. Choose the data to import under **MDBList → Scrob**, then select **Pull**. MDBList pulls run only when this button is selected.
4. To send changes back, enable the required **Scrob → MDBList** options. Watched-state and rating edits are pushed as they happen; edits to the [Watchlist](#watchlist) are pushed to the MDBList watchlist.

The manual **Push** action sends the complete enabled watched or ratings snapshot and reconciles the watchlist. MDBList pagination follows `next_cursor` and requests the documented maximum of 1,000 items per page.

**Auto Pull** and **Auto Push** can run independently every 15 minutes, 30 minutes, 1 hour, 3 hours, 6 hours, 12 hours, 24 hours, or 48 hours.

## Watchlist

Every user has one **Watchlist**, shown first under **Lists**. It can't be deleted. Plex, Trakt, MDBList and Simkl all sync their watchlist with it, instead of each filling a list of its own, so Scrob works as the hub between them:

- A title added on one service lands on the Watchlist once, and goes out to every other service with watchlist push enabled on its next sync.
- A title removed on a service is removed from the Watchlist, and then from the other services with push enabled.
- A title added or removed in Scrob is pushed to those services right away.

Each service remembers what its watchlist looked like after its last sync, so it can tell a removal from a title that was never there. A service that only pulls (Simkl, or any service with push off) adds and removes only what changed on that service, and never removes titles that came from somewhere else. A sync that would remove more than half of a watchlist of 10 or more titles is skipped as a probably broken fetch.

| Service | Pull setting | Push setting |
|---|---|---|
| Plex | **Watchlist** under the connection's import options | **Watchlist** under its push options |
| Trakt | **Lists** | **Lists** |
| MDBList | **Watchlist** | **Watchlist** |
| Simkl | **Lists / Watchlist** | none (Simkl has no watchlist push) |

Only whole movies and shows take part. Seasons added to the Watchlist stay in Scrob.

API clients use `GET /api/proxy/lists/watchlist` to get the Watchlist's id, then the usual `/api/proxy/lists/{id}/items` endpoints.

When upgrading from a version with per-service lists, the "Trakt - Watchlist", "Plex - Watchlist", "MDBList - Watchlist" and "Simkl - Watchlist" lists are merged into the Watchlist, without duplicates. The old lists are kept, renamed with "(old)", and no longer sync. Delete them once you've checked the Watchlist. The first sync of each service after the upgrade only adds titles and never removes any.

## Webhooks (Real-time Scrobbling)

Webhooks update your watch history and Continue Watching in real time. Each user's webhook URL is shown in **Connections** next to the relevant integration.

Items Scrob can't match to TMDB (home videos, unmatched library items) are tracked without metadata by default. Turn on **Ignore unmatched items** on a Jellyfin, Plex or Emby connection to skip them in webhooks and syncs instead.

```
# Jellyfin, Plex, Emby - connection_id is shown in Connections next to each server
https://your-scrob-url/api/proxy/webhooks/{jellyfin|plex|emby}/{connection_id}?api_key=YOUR_API_KEY

# Kodi - no connection, just the API key
https://your-scrob-url/api/proxy/webhooks/kodi?api_key=YOUR_API_KEY
```

### Jellyfin

1. In Jellyfin, go to **Dashboard → Plugins → Catalogue**, install **Webhook**, then restart.
2. Go to **Dashboard → Plugins → Webhook → Add Generic Destination**.
3. Paste your Scrob Jellyfin webhook URL.
4. Enable notification types: `Playback Start`, `Playback Progress`, `Playback Stop`, `User Data Saved` (this is what fires when you manually mark something watched/unwatched - the plugin has no separate "Mark Played" event), `Item Added`, and `Item Deleted` (keeps your Scrob collection in sync with your library without waiting for playback or a full resync).
5. Enable item types: `Movies` and `Episodes`.
6. **Leave the Template field blank** and check **"Send all properties (ignore templates)"**.

> Do not use a custom template - Jellyfin's template engine produces invalid JSON. "Send all properties" sends a well-formed payload that Scrob parses correctly.

### Plex

Plex webhooks require a **Plex Pass** subscription.

1. Go to [plex.tv/account](https://www.plex.tv/account/) → **Webhooks → Add Webhook**.
2. Paste your Scrob Plex webhook URL.
3. In Scrob → Connections, enter your **Plex username** so events are attributed to the right account.

#### Playback progress to Plex

Turn on **Scrob → Plex → Playback progress** on a Plex connection to send Scrob's Continue Watching to Plex, so a movie or episode you stopped part way on another player (Kodi, Jellyfin, Emby, or an app using Scrob's player webhook) shows as in progress in Plex and resumes there.

- **Push** and **Auto Push** write every resume point to Plex, looking titles up in the Plex libraries when Scrob hasn't seen them on that server yet. Auto Push skips positions it already sent.
- A stop from a player other than Plex is sent right away, without waiting for Auto Push, for titles Scrob has already seen on that Plex server. Others follow on the next push.
- Scrob never moves Plex backwards: a title Plex played more recently than Scrob recorded its position is left alone.

Like the other Plex pushes, this uses the connection's token, so it sets the resume point of the Plex account that token belongs to.

### Emby

1. In Emby, go to **Dashboard → Notifications → Add Notification → Webhook**.
2. Paste your Scrob Emby webhook URL.
3. Enable events: `Playback Start`, `Playback Stop`, `Item Added`, `Item Deleted`.

> Emby's webhook plugin has no separate "playback progress" event, so the Now Playing bar's live progress instead comes from Scrob polling Emby's own Sessions API in the background - no extra configuration needed.

### Kodi

Kodi scrobbling uses the **[scrob-kodi](https://github.com/ellite/scrob-kodi)** add-on - no manual webhook configuration needed.

1. Install the **scrob-kodi** add-on from the [scrob-kodi repository](https://github.com/ellite/scrob-kodi).
2. In the add-on settings, enter your Scrob URL, then either:
   - **Authorize with Scrob** (recommended) - the add-on shows a short code; open `your-scrob-url/link` in a browser, sign in, and approve. This works with 2FA accounts, never exposes your password, and the device can be revoked on its own from **Connections → Connected Apps**.
   - or paste your **API key** (found in **Connections → API Key**) - still fully supported, and the only option if your Scrob instance predates device linking.
3. The add-on will automatically send playback events to Scrob as you watch.

The `POST /api/proxy/webhooks/kodi` endpoint (and the `kodi/history`, `kodi/ratings`, `kodi/rating` helpers the add-on uses for library sync) accept either an `Authorization: Bearer` device token or the `?api_key=` query parameter.

## OIDC / Single Sign-On

Scrob supports any standards-compliant OpenID Connect provider (Authelia, Authentik, Keycloak, Google, etc.). Login flow is authorization-code with PKCE; when discovery is configured the `id_token` is signature-verified (JWKS) and identity is bound on the IdP's stable `(issuer, sub)` pair so a changed email never breaks the account.

### Prerequisites

- Register Scrob as a client at your IdP with redirect URI `https://scrob.yourdomain.com/oidc-callback`.

### Minimal config

Add these to the `environment:` section of the `scrob` service in your `docker-compose.yaml` (or `docker-compose.yml` for the omnibus image), or to your `.env` file if you run from source - same place as `DATABASE_URL`, `SECRET_KEY`, and the SMTP vars.

```yaml
OIDC_ENABLED: "true"
OIDC_PROVIDER_NAME: "Authentik"
OIDC_CLIENT_ID: "scrob"
OIDC_CLIENT_SECRET: "your-secret"
OIDC_AUTH_URL: "https://auth.yourdomain.com/application/o/authorize/"
OIDC_TOKEN_URL: "https://auth.yourdomain.com/application/o/token/"
OIDC_USERINFO_URL: "https://auth.yourdomain.com/application/o/userinfo/"
OIDC_REDIRECT_URL: "https://scrob.yourdomain.com/oidc-callback"
# Recommended - enables id_token signature verification and (issuer, sub) binding:
OIDC_DISCOVERY_URL: "https://auth.yourdomain.com/application/o/scrob/.well-known/openid-configuration"
# Optional - enables RP-initiated SSO logout (populated from discovery when unset):
# OIDC_LOGOUT_URL: "https://auth.yourdomain.com/application/o/scrob/end-session/"
# OIDC_SCOPES: "openid email profile"     # default shown
# OIDC_IDENTIFIER_FIELD: "email"          # userinfo field used only in compat mode
# OIDC_ISSUER / OIDC_JWKS_URL             # explicit fallbacks when discovery isn't available
OIDC_AUTO_CREATE_USERS: "true"
# OIDC_DISABLE_PASSWORD_LOGIN: "true"  # uncomment to enforce SSO-only
```

### What users see

- The login page shows a **Login with {OIDC_PROVIDER_NAME}** button. If `OIDC_DISABLE_PASSWORD_LOGIN=true`, the password form is hidden and the registration link is removed.
- First SSO login creates a Scrob account automatically unless `OIDC_AUTO_CREATE_USERS=false`. In that case only pre-existing accounts (matched by verified email) can sign in via SSO.
- Settings → Security shows the linked SSO provider and offers an **Unlink** button. Unlink is refused when it would lock the user out (no password set, SSO-only mode on, and the identity is the only one).

### MFA, logout, and account linking

- SSO uses the IdP's MFA (number-matching push, passkey, TOTP, etc.). Scrob's own TOTP only runs on password logins.
- If `OIDC_LOGOUT_URL` is set (or `end_session_endpoint` is present in your discovery document), logging out of Scrob also ends the IdP session. Otherwise Scrob just clears its own cookie - leave it unset for providers that don't offer RP-initiated logout (e.g. Google).
- Existing local accounts with the same **verified** email as the SSO user are linked automatically on first SSO login - the account, library, and TOTP all stay. Scrob never links to an account whose IdP marks `email_verified: false`.

### Notes

- Setting `OIDC_DISCOVERY_URL` (or both `OIDC_ISSUER` and `OIDC_JWKS_URL`) enables `id_token` signature verification and `(issuer, sub)` identity binding. Without them, Scrob matches users by the `OIDC_IDENTIFIER_FIELD` userinfo claim and logs a warning on first login.
- The first account created on an empty Scrob instance becomes admin, whether that happens via local registration or SSO. Local registration needs the setup token (see `SETUP_TOKEN`); SSO relies on your IdP to decide who may sign in. Group and role claims from the IdP are ignored.

## Email Validation & SMTP

Scrob can require new users to verify their email address before logging in. Providing SMTP settings also enables the **forgot password** link on the login page.

```yaml
REQUIRE_EMAIL_VALIDATION: "true"
SERVER_URL: "https://scrob.yourdomain.com"
SMTP_ADDRESS: "smtp.gmail.com"
SMTP_PORT: "587"
SMTP_ENCRYPTION: "tls"
SMTP_USERNAME: "myemail@gmail.com"
SMTP_PASSWORD: "your-app-password"
FROM_EMAIL: "myemail@gmail.com"
```

| Variable | Default | Description |
|---|---|---|
| `REQUIRE_EMAIL_VALIDATION` | `false` | Require new users to verify their email before logging in. |
| `SERVER_URL` | - | Public URL of your Scrob instance, used to build the validation link in emails. |
| `SMTP_ADDRESS` | - | SMTP server hostname. |
| `SMTP_PORT` | `587` | SMTP server port. |
| `SMTP_ENCRYPTION` | `tls` | Encryption method - `tls` or `ssl`. |
| `SMTP_USERNAME` | - | SMTP login username. |
| `SMTP_PASSWORD` | - | SMTP login password (use an app password if using Gmail). |
| `FROM_EMAIL` | - | Address emails are sent from. |

## Contributing

Contributions are welcome - whether it's a bug report, a feature request, or a pull request.

- **Issues**: Open an issue for bugs, questions, or feature ideas.
- **Pull Requests**: Fork the repo, create a branch, and submit a PR. Please follow the existing code style (Astro components for UI, FastAPI for backend) and make sure all browser-initiated API calls go through `/api/proxy/`.

Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/) - `feat:`, `fix:`, `chore:` - as releases and changelogs are generated automatically from them.

## Contributors

<a href="https://github.com/ellite/scrob/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=ellite/scrob" />
</a>

## Development

<details>
<summary>View instructions</summary>

### Requirements

- Python 3.12+, [uv](https://docs.astral.sh/uv/)
- Node.js 22+
- PostgreSQL 16 (via Docker is easiest)

### Setup

```bash
git clone https://github.com/ellite/scrob.git
cd scrob

# Start a local database
docker compose -f docker-compose-test-db.yaml up -d

# Copy and fill in the environment file
cp .env.example .env
# Edit .env - set POSTGRES_* and SECRET_KEY at minimum
```

### Backend

```bash
cd backend
uv sync
uv run alembic upgrade head
uv run uvicorn main:app --reload --port 7331
```

### Frontend

```bash
cd frontend
npm install
npm run dev
```

The frontend dev server starts on `http://localhost:4321` and proxies API calls to the backend on `7331`.

### UI text and translations

User-facing text lives in message catalogs in `frontend/messages/`, compiled by [Paraglide JS](https://inlang.com/m/gerre34r/library-inlang-paraglideJs). New text goes into `en.json`; the other catalogs hold its translations, and a string missing from one shows in English.

1. Add a key to `frontend/messages/en.json`, prefixed with the page or area (`history_empty`). Reuse a `common_*` key when one fits.
2. Call it in frontmatter or in a `<script>`: `import { m } from "../paraglide/messages.js"`, then `m.history_empty()`, or `m.episodes_left({ count })` with parameters. A key that doesn't exist fails `npm run build`.
3. Format dates and numbers with the helpers in `frontend/src/lib/format.ts` (`formatDate`, `formatNumber`, ...) rather than `toLocaleString()`, so they follow the UI language and the viewer's region.

In VS Code, the [Sherlock](https://marketplace.visualstudio.com/items?itemName=inlang.vs-code-extension) extension shows each message's English text next to its `m.*()` call, and extracts selected text into a new key.

Plurals use the variant format (see `episodes_left` in `en.json`), with a `=*` catch-all. A message rendered with `set:html` may contain markup: pass every interpolated value through `escapeHtml` from `format.ts`.

#### Adding a language

1. Add its code to `locales` in `frontend/project.inlang/settings.json`, for example `["en", "fr", "de"]`. A regional variant is a tag such as `pt-PT` (European Portuguese, shipped); the file is then `pt-PT.json`.
2. Create `frontend/messages/<code>.json` (copy `en.json` as a starting point) and translate the values. A key left out shows in English, so a partial translation works.
3. Rebuild the frontend (restart the dev server if it is running).

The language shows up in the pickers (Settings and the signed-out pages) on its own: English comes first, the rest follow in order of language code, and each is labelled in its own language ("Deutsch", "Français"), generated from the browser's built-in language data. The backend needs no change: it only checks that a saved code looks like a language code, and a code that isn't shipped falls back to English. English is the default, so a user only sees another language after picking it.

</details>

## License

Scrob is licensed under the [GNU General Public License v3.0](LICENSE.md).

You are free to use, modify, and distribute Scrob, provided that any derivative works are also released under the GPLv3.

## Links

- The author: [henrique.pt](https://henrique.pt)
- Scrob Landingpage: [scrob.app](https://scrob.app)
- Join the conversation: [Discord Server](https://discord.gg/anex9GUrPW)

## Connecteur direct SeerrCatalog

Dans **Connexions → Gestionnaires de médias → SeerrCatalog**, renseigner l'adresse de base et la clé API de SeerrCatalog. **Tester et récupérer** vérifie la connexion et charge les comptes sans modifier de réglage ni créer de demande. Associer chaque compte Scrob au compte SeerrCatalog souhaité, puis enregistrer. La clé reste sur le serveur et un champ vide conserve la valeur enregistrée pour cette adresse.

SeerrCatalog est un connecteur Seerr pour Stremio et [Ether-Remix](https://github.com/Remix-Media/Ether-Remix) : [dépôt SeerrCatalog](https://github.com/Aerya/Stremio-Seerr-Catalog). Ce connecteur Scrob ajoute directement les films et séries au catalogue personnel, sans validation ni quota Seerr. SeerrCatalog continue ses vérifications de disponibilité et applique ses propres réglages de sources et d'intégration Ether-Remix. Un titre ajouté n'est pas nécessairement disponible.

Une seule destination peut être activée : Seerr ou SeerrCatalog. Désactiver et enregistrer l'ancienne destination avant d'activer l'autre. Aucun repli automatique n'est effectué en cas d'erreur. L'absence d'association interdit les ajouts pour cet utilisateur. Les routes de demande communes au Web et aux clients mobiles compatibles sont utilisées ; les séries sont ajoutées comme titres entiers, sans sélection de saisons. Les séries sans identifiant TMDB sont refusées.

**Compatibilité :** SeerrCatalog doit disposer de l'API `/api/integrations/scrob/v1` ; ses anciens endpoints compatibles Radarr/Sonarr ne suffisent pas. Une mise à jour des deux applications est donc nécessaire pour cette fonctionnalité. Le test signale une erreur si l'API n'est pas présente.
