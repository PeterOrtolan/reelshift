# Reelshift — Multi-Account Instagram Publishing for Marketing Agencies

Reelshift is a self-hosted control plane for marketing agencies that publish Instagram content across many client accounts. Each account is connected once through Instagram's official OAuth flow, and Reelshift handles the day-to-day work: ingesting approved media, preparing platform-ready Reels, distributing posts across accounts on a schedule, and reporting engagement back to a single Telegram dashboard.

Publishing runs on Instagram's official Content Publishing API (Instagram API with Instagram Login, or Facebook Login for Business), the supported integration path for Instagram Business and Creator accounts.

## Why agencies use it

- **One operator, many accounts** — manage a handful or hundreds of client accounts from one bot.
- **Approval-first workflow** — content enters a source folder or library, is reviewed, then scheduled.
- **Consistent publishing** — per-account posting windows, even 24-hour distribution, and per-account offsets so a large fleet never posts at the same second.
- **Resilient operations** — queues, tokens, and loop state persist across container restarts.
- **Client-friendly reporting** — read-only dashboard bot with password login for account owners.
- **Auditable state** — captions, covers, sources, and post history are tracked in local JSON/SQLite so nothing is posted twice.

## How publishing works

1. **Connect** — the account owner authorizes the app via OAuth (`/igconnect` + `/igauth`, or the optional Cloudflare Worker code poller). The account must be an Instagram Business or Creator account.
2. **Store token** — the long-lived token is saved per Instagram user ID and refreshed automatically before expiry (`/igrefresh`, plus a daily refresh job).
3. **Prepare media** — approved source video is normalized to Reels-compliant H.264/AAC with a per-variant speed/geometry/metadata profile (~6 Mbps video cap, 192k audio), then stored on Cloudflare R2 behind an unguessable URL.
4. **Publish** — Reelshift creates a `REELS` media container, polls until `FINISHED`, then calls `media_publish` on the official Graph endpoint.

Only OAuth tokens are used for publishing; account passwords are never stored.

## Features

- **Multi-account campaigns** — schedule `N` posts per account across a configurable timezone.
- **Scheduling modes** — fixed windows with jitter (`assign_post_times`) or evenly spaced slots over 24 hours with per-account offsets (`assign_post_times_even`).
- **Caption and cover pools** — no-repeat rotation with automatic cycle reset.
- **Content ingestion** — Google Drive (service account) and Dropbox (refresh-token OAuth) with SQLite deduplication, age embargo, and cutoff-date handling.
- **Media library** — optional local library and approval vault used by some agency deployments.
- **Insights cache** — likes, comments, and Reel views cached in SQLite and summarized via `/insights`, `/engagement`, and `/top`.
- **Operational safety** — atomic state writes, retry/backoff on transient Meta errors, auto-resume after restarts, and "day complete" reporting.
- **Telegram interface** — 60+ commands for accounts, captions, campaigns, scheduling, queue control, OAuth, proxies, and insights.
- **Read-only dashboard bot** — separate token and password-auth view for account owners.

## Variant generation

Every queued post gets its own ffmpeg pass (one re-encode), with fresh random settings:

- speed 0.97–1.03 with matching audio tempo; target trim 0.20–0.40s, compensated for speed
- zoom/crop/rotate, light temporal grain, optional mild unsharp
- output 1078/1080×1918/1920; 23.976/24/25/29.97/30 fps
- H.264 High, ~6 Mbps cap, 192k AAC, faststart
- phone-style metadata: `Core Media` handlers, `H.264` encoder, `FFMP` vendor, `qt` brand, randomized `creation_time`
- optional mirror/mono, off by default (`SPOOF_MIRROR_PROB`, `SPOOF_MONO_PROB`)

For a fixed recycled source pool, add `pull_count` and `recycle` to `state/source_config.json`. `pull_count` limits how many sources are pulled; `recycle` lets the queue reuse them across accounts and campaigns (for example, 63 sources for 66 accounts × 5 PPA).

## Architecture

```
Telegram operator
      |
      v
bot_worker.py  ──> accounts / captions / sources
      |                    |
      |                    v
      |            Google Drive / Dropbox / library
      v                    |
scheduler.py  <── queue ───┘
      |
      v
APScheduler ──> post_queue_item ──> Instagram Graph API
      |                                  |
      v                                  v
 today.json / loop_state.json       R2-hosted media
      |
      v
 campaign_loop.py  ──> next campaign iteration
```

## Repository layout

| Path | Purpose |
| --- | --- |
| `app/` | Base application: bot, scheduler, sources, OAuth, insights |
| `app-agency_a/`, `app-neneagency/` | Client-specific forks of the base app |
| `app-anna2/` | No auto-loop; vault, covers, and content discovery |
| `app-bindilondon/` | Vault/library fork with `/sync` and multiple discovery providers |
| `elvie-app/` | Fork that uploads originals without media processing |
| `deployments/` | Per-client runtime data: captions, state, compose files |
| `deployments-template-cristiano/` | Scrubbed template for a new deployment |
| `increase_n_ann.py` | Small utility to raise a campaign's N over time |

Each deployment mounts its own directory at `/data` (`REELSHIFT_DATA_DIR`), so a single VPS can host many isolated agency accounts.

## Quick start

1. Clone the repository.
2. Create a deployment directory, for example `deployments/myagency/`.
3. Copy the template files:
   - `deployments-template-cristiano/configs/bot.json.example` → `configs/bot.json`
   - create `.env` alongside `configs/` and fill in credentials
4. Build and run:

   ```bash
   docker compose -f deployments/myagency/docker-compose.yml up -d --build
   ```

5. In Telegram:
   - `/igadd` or `/igconnect` to add authorized accounts
   - `/setsource <Drive or Dropbox folder>` to point at approved content
   - `/igcaption` to load the caption pool
   - `/igcampaign 3` to pull, prepare, schedule, and start the loop
   - `/today` to monitor progress

## Configuration

`configs/bot.json`:

```json
{
  "telegram_bot_token": "...",
  "allowed_telegram_user_ids": [123456789],
  "timezone": "America/New_York",
  "windows": [
    { "name": "morning", "start": "09:00", "end": "11:00" },
    { "name": "evening", "start": "14:00", "end": "19:00" }
  ]
}
```

Key environment variables (`.env`):

| Variable | Purpose |
| --- | --- |
| `REELSHIFT_DATA_DIR` | Deployment data root, usually `/data` |
| `IG_ACCESS_TOKEN` | Default Facebook Login token for accounts without their own |
| `INSTAGRAM_APP_ID`, `INSTAGRAM_APP_SECRET`, `INSTAGRAM_REDIRECT_URI` | Instagram Login OAuth app |
| `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_ENDPOINT`, `R2_BUCKET`, `R2_PUBLIC_URL` | Cloudflare R2 media storage |
| `GDRIVE_SA_JSON` | Service account JSON for Drive ingestion |
| `DROPBOX_APP_KEY`, `DROPBOX_APP_SECRET`, `DROPBOX_REFRESH_TOKEN` | Dropbox ingestion |
| `TELEGRAM_API_BASE_URL` | Optional local Telegram Bot API server |
| `AGENCY_BOT_TOKEN`, `AGENCY_BOT_PASSWORD` | Optional read-only dashboard bot |
| `SKIP_VARIANTS`, `UNIQUE_CONTENT_PER_ACCOUNT` | Content-processing options for specific forks |
| `SOURCES_MIN_AGE_DAYS`, `SOURCES_CUTOFF_DATE` | Ingestion age embargo and fallback cutoff |
| `SPOOF_MAXRATE`, `SPOOF_BUFSIZE` | Variant bitrate cap (default `6M` / `12M`) |
| `SPOOF_CRF`, `SPOOF_PRESET` | x264 quality/preset (default `22` / `fast`) |
| `SPOOF_AUDIO_BITRATE` | Variant audio bitrate (default `192k`) |
| `SPOOF_TARGET_TRIM_MIN`, `SPOOF_TARGET_TRIM_MAX` | Target source trim range in seconds (default `0.20`–`0.40`) |
| `SPOOF_MIRROR_PROB`, `SPOOF_MONO_PROB` | Optional mirror/mono probabilities (default `0`) |

Per-account files live in `configs/accounts/<username>.json` and hold `model_name`, `ig_user_id`, optional `share_to_feed`, `ig_access_token`, `proxy_url`, and optional source folders.

`state/source_config.json` can also set `pull_count` (exact number of sources to pull) and `recycle` (reuse the same source pool across accounts/campaigns).

## Telegram commands

**Accounts**
`/myig`, `/igadd <json>`, `/igremove <name>`, `/igremovebulk @a @b`, `/igtoken`, `/igsetproxy`, `/igclearproxy`, `/igproxies`

**Captions and content pools**
`/igcaption`, `/captions`, `/removecaption <idx>`, `/poolstatus`, `/resetpool`

**Campaigns and scheduling**
`/igcampaign [N]`, `/igcampaigngo`, `/igschedule`, `/igforceschedule [N]`, `/igqueuestatus`, `/igqueueclear`, `/today [verbose]`, `/postnow`

**Sources**
`/setsource <url>`, `/showsource`, `/clearsource`, `/addlink <url>`, `/resetfallback`

**Loop control**
`/loopstatus`, `/stoploop`, `/setn <N>`, `/looptrigger`

**Instagram OAuth**
`/igconnect`, `/igauth <code>`, `/iglogintokens`, `/igrefresh`, `/igconnectstatus`, `/igconnectstop`

**Insights**
`/insights [@user] [N]`, `/insightsrefresh`, `/engagement`, `/top [days]`

## Operational notes

- State lives in `state/` (`today.json`, `loop_state.json`, `sources.db`, `insights.db`, caption/cover usage).
- `today.json` is the posting queue; every item moves through `pending` → `variant_ready` → `scheduled` → `posted`/`failed`.
- On restart, pending schedules are rehydrated, interrupted media preparation resumes, and an active loop whose queue drained is re-triggered.
- Container images run as a non-root user with a per-deployment UID/GID, and `/app` is mounted read-only.
- Media is stored on R2 only for the life of a post; variants are deleted after publishing.

## Compliance

Reelshift is intended for agencies managing accounts they are authorized to operate. Before deploying:

- Use Instagram Business or Creator accounts and complete Meta app review for the `instagram_business_content_publish` permission.
- Obtain explicit client authorization for every connected account and every piece of content.
- Follow the Meta Platform Terms, Instagram Community Guidelines, and applicable copyright law.
- Keep credentials out of version control; deployment `.env`, `bot.json`, token files, and account configs are git-ignored.

## Roadmap

- YouTube and TikTok publishing adapters.
- Richer approval workflows in the dashboard bot.
- More granular per-client reporting.
