# RSS-automated 2.0: Specification

**Status:** Draft, for review · **Date:** 2026-12-11
**Scope:** A Linux desktop RSS client that refreshes feeds on a schedule, like any feed reader. It can also download the content locally with `yt-dlp`, and it deduplicates on the real media URL. You choose per channel whether new items download automatically or wait for manual review.

---

## 1. Background: what the existing project does

The original version (now on the [`legacy`](https://github.com/sqrtNOT/RSS-Automated/tree/legacy) branch) has had no commits since May 2023. It is about 300 lines in four parts:

| Upstream piece | What it does | What carries into 2.0 |
|---|---|---|
| `rssyl_parser.py` | One-off import from Claws Mail's `folderlist.xml` into MySQL. It turns the folder path into **tags** (`/important/academic/3Blue1Brown/...` gives the tags `important` and `academic`) | Tags and folders as the way to organize feeds. Import from other clients (OPML now, Claws Mail as a bonus) |
| `dags/rss_dag.py` | An Airflow DAG runs every 4 h. It parses each feed tagged `video`/`audio` with `feedparser`, skips livestreams (`media:statistics views == 0`), picks an enclosure link when the GUID isn't a link, and runs `INSERT IGNORE` into `videos` | Scheduled refresh. **Uniqueness on the video URL** (that is the dedup idea). Livestream handling. Picking the enclosure URL |
| `API/main.py` + `subs.jinja` | A FastAPI web page lists unwatched videos (`status IS NULL`) as `yt-dlp <url>` lines for you to copy. Adding a channel turns a YouTube `/channel/UC…` URL into `feeds/videos.xml?channel_id=…`. Niconico is handled too. "Clear" marks everything watched | Unread/inbox model. Turning a channel URL into its feed URL. Several sites. A bulk "mark all seen" |
| MySQL `rss` DB (schema not in repo) | Inferred tables: `channels(channel_id, url, channel_name, alt_name)`, `tags(channel_id, tag)`, `videos(video_url UNIQUE, channel_id, video_title, video_date, status)` | The same three ideas: sources, tags, items with a status |

**What 2.0 replaces or fixes:**

- **Airflow, MySQL and FastAPI** need three services for a single-user desktop job. 2.0 replaces them with one local process and SQLite.
- **Nothing ever downloads.** The web page only prints `yt-dlp <url>`. Downloading is the main new feature.
- **Database passwords are hardcoded** in three files and committed to a public repo. 2.0 needs no credentials for its own storage.
- **The "mutating GET" endpoints** (`/clear`, `/add/*`) have no auth. 2.0 has no network listener by default.
- **Bugs:** `canonical_name` is undefined when `official_title` is missing (it assigns `title` instead). `form.jinja` is referenced but missing. `INSERT IGNORE` on the raw URL means `youtu.be/X`, `/shorts/X` and `watch?v=X` count as three different videos.
- **Livestream detection by `views == 0`** is fragile. 2.0 asks yt-dlp for `live_status` instead.

---

## 2. Goals and non-goals

### Goals
1. A native-feeling Linux desktop app (GNOME/KDE friendly) that works as a normal RSS/Atom reader: subscribe, refresh, read, mark read, folders/tags.
2. It refreshes on a schedule even when the main window is closed.
3. **A download policy per feed**: *Auto-download*, *Manual review* or *Read only*.
4. Downloads run through `yt-dlp`, with a queue, progress, retries and an output layout you can configure.
5. **Deduplication on the canonical content URL** across all feeds, so the same video coming from two feeds, or as two URL forms, is one item and downloads once.
6. YouTube uses its **official RSS endpoint**. There is no scraping and no YouTube Data API key.
7. Any site yt-dlp supports works (Niconico, Vimeo, PeerTube, podcasts with enclosures, and others).

### Non-goals (v1)
- Playing video inside the app. The app hands files to the system player (`xdg-open`/mpv).
- Syncing across devices, accounts or cloud.
- Getting around paywalls or DRM, or redistributing content.
- A web UI or remote API. This could be a later add-on (section 12).
- Windows or macOS.

---

## 3. YouTube feed facts (checked 2026-12-11)

These checks were run against the live endpoint, and the design depends on them:

| Fact | Effect on the design |
|---|---|
| Channel feed: `https://www.youtube.com/feeds/videos.xml?channel_id=UC…` | The main feed URL to store |
| Playlist feed: `…/videos.xml?playlist_id=…` works, including the uploads-without-Shorts playlist `UULF` + channel id without `UC` | **Offer an "exclude Shorts" choice by subscribing to the `UULF…` feed** instead of filtering after the fact. A `UUSH…` (Shorts-only) probe returned 503, so treat those variants as best-effort |
| Each feed returns **only the latest 15 entries**. Confirmed on 3 large channels; adding `max-results` broke the feed (0 entries) instead of returning more | If the app is offline longer than 15 uploads' worth of time, items are missed. There is an optional backfill (section 6.5) |
| Response has `Cache-Control: public, max-age=900` and **no ETag or Last-Modified** | Polling more often than every 15 min is pointless. Conditional GET does nothing for YouTube, so dedup has to happen on the client |
| Shorts entries link as `https://www.youtube.com/shorts/<id>`, normal videos as `watch?v=<id>` | Shorts can be detected from the feed alone. Canonicalization has to fold both into one key |
| Entries carry `yt:videoId`, `yt:channelId`, `published`, `updated`, `media:thumbnail`, `media:description`, `media:statistics views`, `media:starRating` | Enough for the list view with no extra requests. Use `yt:videoId` as the main dedup source when present |
| The endpoint occasionally returns 5xx | Don't mark a feed dead on a few failures. Use exponential backoff (section 6.2) |

**Resolving a channel:** you might paste `@handle`, `/c/name`, `/user/name`, a video URL or a `/channel/UC…` URL. The app turns any of these into a `channel_id` by asking **yt-dlp** for the playlist/channel metadata (fetching a single item without downloading). The app itself never parses HTML.

---

## 4. Architecture

```
┌─────────────────────────── user session ────────────────────────────┐
│                                                                      │
│  ┌──────────────┐     D-Bus (session bus)      ┌──────────────────┐  │
│  │  GUI app     │ ◄──────────────────────────► │  rssa-daemon     │  │
│  │ (GTK4/Adw)   │   commands + change signals  │ (systemd --user) │  │
│  └──────┬───────┘                              └───┬───────┬──────┘  │
│         │ read-only queries                        │       │         │
│         ▼                                          ▼       ▼         │
│   ┌───────────────────────────┐          ┌──────────┐ ┌───────────┐  │
│   │ SQLite (WAL)              │◄─────────│Scheduler │ │ Download  │  │
│   │ ~/.local/share/rssa/db    │  writes  │+ Fetcher │ │ manager   │  │
│   └───────────────────────────┘          └────┬─────┘ └─────┬─────┘  │
│                                               │ HTTP        │ spawn  │
│                                               ▼             ▼        │
│                                         feeds (RSS/Atom)  yt-dlp     │
│                                                          subprocess  │
└──────────────────────────────────────────────────────────────────────┘
```

### 4.1 Components

| Component | Responsibility | Upstream equivalent |
|---|---|---|
| **core** (library) | Data model, canonical-URL logic, feed parsing, policy rules, DB access. The daemon and GUI share it | (scattered) |
| **rssa-daemon** | Long-running background process run as a **systemd user service**. Owns the scheduler, fetcher and download queue. **The only process that writes to the DB.** Exposes a D-Bus API | Airflow DAG |
| **GUI** | A GTK4 + libadwaita window. Reads the DB directly for fast list views and sends every change to the daemon over D-Bus. If the daemon isn't running, the GUI starts it | FastAPI + Jinja page |
| **yt-dlp** | An external binary, run as a subprocess for each job | (not run upstream) |
| **CLI** (`rssa`) | A thin D-Bus client: `rssa add <url>`, `rssa refresh`, `rssa import opml`, `rssa status`. Useful for scripts and over SSH | `/add/*` endpoints |

### 4.2 Why this split
- **Refresh keeps going with the window closed.** GTK4 has no tray API, so a background daemon is the reliable way to get this. The systemd user service starts at login and restarts on crash. `loginctl enable-linger` keeps it running headless.
- **One writer** avoids SQLite lock contention and race conditions in dedup.
- **yt-dlp as a subprocess**, not an imported library:
  - It can be updated on its own schedule. yt-dlp ships breaking-site fixes often.
  - A crash or hang in an extractor can't take down the daemon.
  - Jobs can be killed cleanly on cancel.

### 4.3 Recommended stack
- **Python 3.12+, PyGObject, GTK4 + libadwaita.** This fits GNOME best, the yt-dlp ecosystem is Python, and it's fast to build. Alternative: Rust + relm4 (smaller footprint, more work).
- Feed parsing: `feedparser` (the upstream choice; handles RSS, Atom and broken feeds).
- HTTP: `httpx` (async, HTTP/2, timeouts).
- D-Bus: `dbus-fast` or GIO's GDBus.
- Notifications: `GNotification` through the portal.
- Packaging: **pipx/distro package first**. Flatpak later, because the sandbox complicates three things: reaching a host yt-dlp, a JS runtime, and `--cookies-from-browser` (section 11).

### 4.4 Paths (XDG)
| What | Default |
|---|---|
| Config (TOML) | `~/.config/rss-automated/config.toml` |
| Database | `~/.local/share/rss-automated/rssa.db` |
| Thumbnails / feed icons cache | `~/.cache/rss-automated/` |
| Download root | `$(xdg-user-dir VIDEOS)/RSS` (configurable per feed) |
| Logs | journald (daemon), plus per-download yt-dlp logs in the cache dir |

---

## 5. Data model

The tables follow the upstream ideas: channels become `feeds`, tags stay `tags`, and videos become `items`, now separate from `entries`.

```
feeds
  id                PK
  url               UNIQUE      -- the feed URL that gets fetched
  kind              youtube_channel | youtube_playlist | generic
  source_id         nullable    -- e.g. YouTube channel_id / playlist_id
  title             -- from feed
  alt_name          nullable    -- user nickname (upstream alt_name)
  folder_id         FK nullable
  policy            auto | manual | read_only
  refresh_interval  nullable    -- seconds; null = global default
  filters_json      -- see 6.4
  output_profile_id FK nullable -- null = global default
  enabled           bool
  last_fetch_at, last_success_at, next_fetch_at
  consecutive_failures, last_error
  etag, last_modified           -- for generic feeds

folders                     -- one level of nesting is enough for v1
  id, name, parent_id, sort_order

tags / feed_tags            -- many-to-many, as upstream

items                       -- ONE row per unique piece of content
  id                PK
  canonical_key     UNIQUE      -- the dedup key, see 6.3
  canonical_url
  title, author, description, thumbnail_url
  published_at, duration_s (nullable, from probe)
  media_kind        video | short | live | upcoming | audio | article
  state             see 7
  read              bool
  local_path        nullable
  download_bytes, downloaded_at
  error             nullable
  first_seen_at

item_sources               -- which feeds an item appeared in (many-to-many)
  item_id, feed_id, entry_guid, raw_url, seen_at
  UNIQUE(feed_id, entry_guid)

downloads                  -- job history; one item may have several attempts
  id, item_id, status, started_at, finished_at,
  attempt, exit_code, log_path, profile_snapshot_json

output_profiles             -- reusable yt-dlp option sets
  id, name, format, output_template, extra_args_json,
  embed_subs, embed_thumbnail, sponsorblock, audio_only, ...
```

**Main change from upstream:** a *feed entry* and a *piece of content* are now separate things. `item_sources` records every feed that carried an item. `items` holds exactly one row per real video. Dedup works because of this split.

---

## 6. Core behaviour

### 6.1 Adding a feed
1. You paste **any URL** (or a list of URLs) into "Add feed".
2. The app classifies it:
   - **YouTube** (`youtube.com`, `youtu.be`, `m.`, `music.`): resolve to `channel_id` or `playlist_id` with yt-dlp (section 3), then build the `feeds/videos.xml` URL. Offer a choice between **All uploads** (`channel_id=`) and **Exclude Shorts** (`playlist_id=UULF…`).
   - **A URL that is itself an RSS/Atom document**: subscribe directly.
   - **An HTML page**: look for `<link rel="alternate" type="application/rss+xml|atom+xml">` autodiscovery tags. This is the standard feed-reader mechanism, not scraping content.
   - **Niconico**: keep the upstream conversion (`?rss=2.0`).
3. A dialog shows the preview (title, icon, latest 5 entries). You set the **policy**, folder, tags and output profile.
4. **Initial-sync rule:** entries that exist when you subscribe are marked *seen/backlog* and **not** auto-downloaded. This stops a new Auto feed from pulling 15 videos at once. A checkbox offers "Also download the latest N now" (default 0).
5. Duplicate check: if the normalized feed URL already exists, open the existing feed (the upstream "Value already in database" behaviour).

### 6.2 Refresh scheduling
- Global default interval: **30 min**. Per-feed override. **Floor of 15 min for YouTube feeds** (the server cache makes faster polling pointless).
- Each feed gets ±10 % **jitter** so they don't all fire at once.
- Concurrency: at most 4 feed fetches at a time, and at most 1 per host every few seconds.
- Generic feeds use **conditional GET** (`ETag` / `If-Modified-Since`). A `304` counts as success with no new entries.
- **Failure backoff:** `next_fetch = now + interval × 2^failures`, capped at 24 h. The feed shows a warning badge after 3 failures. It is **never** disabled automatically.
- Honour `Retry-After` on 429/503.
- **Resume and wake:** listen for systemd-logind `PrepareForSleep` and NetworkManager connectivity. Refresh overdue feeds when the machine wakes or comes back online.
- Manual triggers: refresh all, a folder or one feed (`F5` / `Ctrl+R`).

### 6.3 Deduplication (canonical URL)
For each entry, compute a **canonical key** and upsert into `items` on it:

1. **YouTube:** get the 11-character video id from `yt:videoId` first. Failing that, parse the URL. Recognise `watch?v=`, `youtu.be/`, `/shorts/`, `/live/`, `/embed/`, `/v/`, `m.`/`music.` hosts and `youtube-nocookie.com`.
   - Key: `youtube:<id>`
   - Canonical URL: `https://www.youtube.com/watch?v=<id>`
   - `/shorts/` sets `media_kind=short` but does **not** change the key.
2. **Other sites yt-dlp knows:** once an item has been probed or downloaded, record yt-dlp's `extractor_key` + `id` as an **alias key**. If a later entry resolves to the same alias, merge it into the existing item. This is the same key format as yt-dlp's `--download-archive` (`youtube dQw4w9WgXcQ`).
3. **Generic URLs** (articles, podcast enclosures) are normalized:
   - Lowercase the scheme and host; drop default ports and `#fragment`.
   - Strip tracking params: `utm_*`, `fbclid`, `gclid`, `si`, `feature`, `ref`.
   - Sort the remaining query params; remove a trailing `/`.
   - Prefer the **enclosure URL** over the page link when an enclosure has a `video/*` or `audio/*` type (the upstream rule).
4. Within one feed, `entry_guid` dedups repeated entries even when the URL changes. Across feeds, `canonical_key` dedups.
5. When an existing item is seen again from a new feed, add an `item_sources` row only. Its state, read flag and download stay as they are.
6. **Policy conflict:** if one item comes from both an *auto* feed and a *manual* feed, **auto wins**. It is downloaded once, and the manual feed shows it as already downloaded.
7. **Interop:** you can optionally import an existing yt-dlp `--download-archive` file. Ids listed there become items with state `downloaded (external)`, so old downloads aren't fetched again.

### 6.4 Per-feed policy and filters

| Policy | New item goes to | Typical use |
|---|---|---|
| **Auto-download** | `queued` straight away (if it passes the filters) | Channels you always want offline |
| **Manual review** | `pending_review`, shown in the **Review** inbox with Download / Dismiss buttons | Channels you only sometimes want |
| **Read only** | `new` (unread), no download offered unless you start one | Blogs, news, normal RSS |

**Filters** (an AND of the rules set; an item that fails any of them is demoted to `pending_review`, not dropped):
- Media kind: include or exclude Shorts, livestreams, premieres.
- Title regex: include and exclude.
- Duration min/max. This needs a **metadata probe** (`yt-dlp -J --skip-download`, run lazily only for feeds with a duration filter), because the feed carries no duration.
- Max age: ignore entries older than N days. This catches old entries a feed republishes.

**Start times.** The feed only says when a stream or premiere was announced, so the daemon asks yt-dlp for its start (`items.starts_at`): at once for a new one, then every 6 h (they get moved), and every 15 min once it's due or live, until it's over. Items are given up on 14 days after their start or announcement. The list shows "Upcoming · starts in 1:57:12", or "announced 7h ago" while the start isn't known.

**Live and premiere handling** (replaces upstream's `views == 0`): before downloading, probe `live_status`.
- `is_upcoming`: state `waiting`, re-check at `release_timestamp` + 10 min (at least 5 min from now, so a stream that's late to start isn't probed in a loop). The probe passes `--ignore-no-formats-error` so yt-dlp reports a scheduled stream's `live_status` and start time instead of failing; if a step still fails with YouTube's "Premieres in 10 hours" / "This live event will begin in 3 days" / "will begin shortly", the delay is read from the message and the item waits the same way, without spending a retry. The GUI shows "Downloads in N hours" for it; `rssa list` shows `dl in Nh`.
- `is_live`: wait until the stream becomes `was_live` or `post_live`. This is configurable; you can choose "record live" instead.
- `not_live` or `was_live`: download.

### 6.5 Backfill (optional, per feed)
The feed only has the latest 15 entries. If a feed's `last_success_at` gap is longer than it can cover, the app offers a **"Check for missed videos"** action. It runs yt-dlp `--flat-playlist` on the channel's uploads list, takes entries newer than `last_success_at`, and puts them through the normal pipeline. You trigger it yourself or it runs when the gap is detected; it is never part of routine refresh.

### 6.5b Upload types (YouTube channels)
- `filters.show` lists the types a channel shows: `video`, `short`, `live` (absent = all).
- Types come from YouTube's per-type upload playlists, each with its own RSS feed: `UULF` + id (videos), `UUSH` (Shorts), `UULV` (live streams). These are disjoint and cover the uploads; a 404 means the channel has none of that type. They're fetched on every refresh for channels with a type switched off and when the switches change; for other channels, when a refresh finds new uploads, and for still-unlabelled items at most once a day per channel (meta `types_checked:<feed>`). `items.content_type` stores the result (NULL = unknown, shown). Item rows and the detail pane show it after the channel name (Video / Short / Livestream, or Upcoming / Audio); an unclassified YouTube item shows no label rather than a guess.
- `items.hidden` = the type is known and every feed carrying the item has it switched off. It's recomputed when types, switches or sources change. Hidden items are left out of Review, All Items, feed/folder/tag views, search and badge counts; Downloading, Downloaded and Failed still show them. New hidden items are stored as `new` and read, never queued. A hidden item reaching the queue is skipped unless the user started it, and yt-dlp's `live_status` labels unclassified streams before download.

### 6.6 Download manager
- A user-ordered **queue** (`items.queue_pos`). An item you start by hand goes after your other manual items and ahead of automatic ones. You can drag to reorder, or move items up, down, to the top or to the end. Global concurrency defaults to **2**, plus a per-host cap of 1 and an optional pause between two downloads from the same host (`downloads.host_delay`, default 5 s).
- Each job runs `yt-dlp` as a subprocess:
  - The URL is passed as an argv element after `--`. Never use a shell.
  - The options come from the item's output profile.
  - It adds `--newline --progress-template` with machine-readable output for the progress bar, and `--print after_move:filepath` to record `local_path`.
  - `--download-archive` points at an app-managed file as a second safety net against duplicate downloads.
  - Temporary files go to `--paths temp:` inside the cache dir, so partial files never land in the library.
- **Errors** are sorted into four categories from yt-dlp's stderr:
  - *auth* (age-restricted, members-only, private) goes to the `needs_auth` state ("Needs sign-in") with a hint to set *cookies from browser*. Setting that option re-queues every `needs_auth` item.
  - *blocked* (bot check, HTTP 429, or a 403) first switches **that host** to the other IP version (`-4` / `-6`), if the computer has a route for it, and requeues the item at once without spending a retry. The working version is kept in `meta.host_ip` and used until it's refused too. When every available version has been refused since the last success (or two 403s in a row with only one version), it pauses **that host** for 30 min, doubling up to 12 h. The level resets after a successful download from that host, and the state is persisted in `meta.host_blocks`. Items go back to `queued`, keep their place, and don't spend retries. Other hosts continue. On the first block, the installed yt-dlp is compared with the latest **stable and nightly** releases (GitHub release API, cached for 6 h). A YouTube change breaks every version except the newest, so age alone means nothing. The self-test also runs; it fetches metadata and the first few KB of media (`--test`), because breakage often 403s the media while metadata still works. Together these tell "update yt-dlp", "switch to nightly", "broken upstream, no fix yet" and "real IP block" apart. A writable standalone yt-dlp can be updated from the app; otherwise the exact update command is shown. A changed yt-dlp binary lifts blocks blamed on it at once. Every 6 h the daemon checks for a new stable release and notifies once per version. The GUI shows the result in a banner with a **Try Now** button.
  - *permanent* (removed, geo-blocked, unsupported, missing ffmpeg) goes straight to `failed` with the yt-dlp message shown.
  - *transient* (anything else, including a single 403) gets up to 3 retries with backoff (5 min, 30 min, 2 h).
  - **Retry All** re-queues everything in Failed, `needs_auth` included.
  - **Dismiss** (x) on a failed or `needs_auth` item, or **Clear All** (`DismissAllFailed`, `rssa dismiss --all-failed`), moves it to `dismissed` and removes its partial download.
- Cancel kills the process group and deletes temporary files.
- Optional global **bandwidth limit** (`--limit-rate`) and a **"pause downloads on metered connection"** setting (NetworkManager `Metered` property).
- Disk guard: refuse to start a job if free space on the target is below a threshold (default 5 GB).
- On finish: write `local_path`, send a desktop notification (can be grouped or turned off), and optionally write sidecar `.info.json`, thumbnail and subtitles.

### 6.7 Output profiles (defaults)
| Profile | Key yt-dlp settings |
|---|---|
| **Default video** | `-f "bv*[height<=1080]+ba/b"`, `--merge-output-format mkv`, `--embed-metadata --embed-thumbnail --embed-chapters`, `--sub-langs en.* --embed-subs` |
| **Audio only** | `-x --audio-format opus`, `--embed-metadata --embed-thumbnail` |
| **Archive** | best quality, `--write-info-json --write-description --write-thumbnail` |

Default output template: `<root>/<feed alt_name or uploader>/%(upload_date>%Y-%m-%d)s - %(title).150B [%(id)s].%(ext)s`. A raw "extra args" field is available for advanced users. It is checked against a denylist (`--exec`, `-o`, `--config-locations` and others, including shortened and combined forms such as `--exe` or `-xoNAME`) so a profile can't run arbitrary commands.

### 6.8 Local library tracking
- On startup, and every 24 h, check that `local_path` files still exist. Missing files move the item to `deleted_local`, with an option to download again.
- Optional retention per feed: "keep the last N downloads" or "delete after watched + N days" (counted from when it was marked watched, or from the download if that is later). Deletion goes to the **trash** (`gio trash`), never permanent.

---

## 7. Item lifecycle

```
              ┌──────── (policy=read_only) ─────────► new ──read──► read
              │
 entry seen ──┼──── (policy=manual or filter fail) ──► pending_review ──dismiss──► dismissed
              │                                              │
              └──── (policy=auto & passes filters) ──┐   download
                                                     ▼       ▼
                    waiting (upcoming/live) ◄──── queued ◄───┘
                           │  release + 10min        │
                           └────────────────────────►│
                                                     ▼
                                               downloading ──fail(permanent / retries exhausted)──► failed
                                                     │                                              │
                                                     ▼                                         retry ┘
                                                downloaded ──file missing──► deleted_local
                                                     │
                                                   watched
```
`read` (seen in the list) and `watched` (opened or played) are separate flags, as in podcast clients. The upstream `status='Watched'` and "clear subscriptions" become **Mark all as read** for each view.

---

## 8. User interface

A three-pane layout in the standard feed-reader style, built with libadwaita (`AdwNavigationSplitView` that collapses on narrow windows).

### 8.1 Sidebar
- **Smart views** (with counts):
  - **Review** (pending_review): the main manual inbox.
  - **Downloading** (with total progress).
  - **Downloaded**.
  - **Failed**.
  - **All items**.
- **Folders**, then **feeds** (feed icon/avatar, unread badge, warning icon for failing feeds, small icon for the policy: ⬇ auto, 👁 manual, 📰 read-only).
- **Tags** as a collapsible section. These match upstream's folder-as-tag idea.
- Right-click on a feed: Refresh, Mark all read, Change policy, Edit, Check for missed videos, Unsubscribe.

### 8.2 Item list
- Rows show thumbnail, title, feed name, age, duration (if known), and a state chip (Queued, 43 %, ✓ Downloaded, ⚠ Failed).
- Filter bar: search (title and description, using SQLite FTS5), media kind, state.
- Multi-select and bulk actions: Download, Dismiss, Mark read, Delete local file.
- Keyboard: `j/k` move, `Space` open details, `d` download, `x` dismiss, `m` toggle read, `o` open in browser, `Enter` play local file, `Delete` move a downloaded file to the trash.
- Downloaded rows have Play and Move to Trash buttons, so the Downloaded view works as a watch list: play a video, then trash it. Trashing asks first, names the video, and selects the next one. If the file can't be trashed the item stays Downloaded and an error is shown.

### 8.3 Detail pane
- Large thumbnail, title, channel, publish date and description, with links made clickable.
- Actions depend on state:
  - **Download** (with a profile dropdown) or **Dismiss**.
  - **Play** (`xdg-open`, or a configured player such as `mpv`).
  - **Show in Files** and **Move to Trash** (when downloaded).
  - **Open in browser**.
  - **Retry** (when failed), with an expandable yt-dlp log.
- A "Seen in" list shows every feed that carried this item, which makes dedup visible.

### 8.4 Other windows
- **Add feed dialog** (section 6.1).
- **Feed settings:** URL, nickname, folder, tags, policy, filters, interval, output profile, retention, backfill.
- **Downloads page:** the active queue with progress, speed and ETA, plus pause, cancel, reorder and global pause.
- **Preferences:**
  - General: default interval, start at login, notifications.
  - Downloads: root folder, concurrency, rate limit, metered behaviour, disk threshold.
  - Profiles: editor.
  - yt-dlp: binary path and version, "Update yt-dlp", JS runtime check, cookies source.
  - Import and export.
- **Import / export:**
  - OPML import and export (with the policy stored in a namespaced attribute so it survives a round trip).
  - YouTube Takeout `subscriptions.csv`.
  - Claws Mail `folderlist.xml`, a direct port of `rssyl_parser.py`.
  - yt-dlp download archive.

### 8.5 Notifications
- "N new videos to review" (grouped, with an **Open Review** action).
- "Downloaded: <title>" (with a **Play** action; can be turned off).
- A feed has been failing for more than 24 h.
- yt-dlp needs updating (section 11).

---

## 9. D-Bus interface (daemon)

Bus name `io.github.rss_automated.Daemon`, object `/io/github/rss_automated/Daemon`.

| Methods | Signals |
|---|---|
| `AddFeed(url, options) → feed_id` | `ItemsChanged(item_ids)` |
| `UpdateFeed(feed_id, options)` / `RemoveFeed(feed_id)` | `FeedChanged(feed_id)` |
| `Refresh(feed_ids[])` (empty = all) | `DownloadProgress(item_id, pct, speed, eta)` |
| `SetItemState(item_ids[], action)` (download, dismiss, read, unread, watched, delete_local) | `DownloadFinished(item_id, ok, error)` |
| `QueueControl(action)` (pause, resume, cancel item, reorder) | `RefreshStarted / RefreshFinished(stats)` |
| `Import(kind, path)` / `Export(kind, path)` | |
| `GetStatus() → {queue, next_refresh, ytdlp_version, …}` | |

Only the session bus is used. No TCP listener.

---

## 10. Configuration (`config.toml`)

Global defaults are stored in TOML. Everything set per feed lives in the DB, so the GUI is the source of truth for feeds. Example keys:

```toml
[refresh]
default_interval = "30m"
youtube_min_interval = "15m"
max_parallel = 4

[downloads]
root = "~/Videos/RSS"
max_parallel = 2
rate_limit = ""            # e.g. "5M"
pause_on_metered = true
min_free_space = "5G"
default_profile = "Default video"

[ytdlp]
binary = "yt-dlp"          # or absolute path
cookies_from_browser = ""  # e.g. "firefox" — opt-in only
check_updates = true
```

---

## 11. Dependencies and environment checks

The daemon runs these checks at startup and lists the results under Preferences → yt-dlp:

- **yt-dlp present, with its version.** Warn when it is older than ~60 days; YouTube breaks old versions often. yt-dlp 2026.10.26 is on this machine now. Offer an "Update" button only if yt-dlp was installed by the app (pipx or a self-managed venv). For distro-packaged copies, show the command to run instead.
- **yt-dlp self-test.** Rather than check for each dependency yt-dlp might need (an external JS runtime, for example), run a cheap metadata probe against a known video. If it fails, show yt-dlp's own error message instead of letting downloads fail later with obscure errors.
- **ffmpeg** is needed for merging, embedding and audio extraction. Warn if it's missing and fall back to a format that needs no merge.
- **Cookies** (for age-restricted or members-only content) are **opt-in** with `--cookies-from-browser`. The app never stores or copies browser credentials.

---

## 12. Security and privacy
- No credentials in the source or config. SQLite needs none. This fixes the upstream hardcoded MySQL passwords (already dead, so nothing to rotate).
- No network listener. IPC goes over the per-user session bus only.
- Feed content is untrusted. Descriptions are rendered as plain text with links detected; no HTML or JS runs. Thumbnails are fetched through the app's own HTTP client, with size limits.
- yt-dlp is called with an argv list, `--` before the URL, and only `http`/`https` URLs. User extra-args go through the denylist.
- Filenames are sanitized by yt-dlp (`%(title).150B`, `--restrict-filenames` available) and checked to stay within the download root.
- The User-Agent is generic and carries no personal identifiers.

---

## 13. Possible later work
- An optional local web UI or REST API, a follow-on to upstream's FastAPI, for phone access on the LAN with auth.
- Media server integration: write `.nfo` files for Jellyfin or Kodi, or start a library rescan.
- Treat a podcast enclosure feed as an audio-only auto feed. This works already through generic feeds; it would just get a preset.
- SponsorBlock chapter marking or removal (yt-dlp `--sponsorblock-*`) as a profile toggle.
- Flatpak packaging with a bundled yt-dlp, ffmpeg and Deno.

---

## 14. Milestones

| # | Deliverable | Done when |
|---|---|---|
| M1 | Core and daemon, no GUI: DB schema, feed add/refresh, canonicalization, dedup, policies, CLI | `rssa add`/`refresh`/`status` work. The same video from 2 feeds and 3 URL forms gives 1 item |
| M2 | Download manager: queue, yt-dlp subprocess, progress, retries, profiles, live handling | An auto feed downloads a new upload on its own. A manual one waits in Review |
| M3 | GUI: three panes, Review inbox, detail pane, Add feed and Feed settings dialogs, Downloads page | Daily use is possible without the CLI |
| M4 | Import/export (OPML, Takeout, Claws Mail, yt-dlp archive), notifications, environment checks, retention | Migrating from upstream or another reader takes minutes |
| M5 | Polish: backfill, suspend/resume, metered handling, packaging | Ready to release |

---

## 15. Open questions
1. **Toolkit:** GTK4/libadwaita (recommended) or Qt6? This depends on whether you are mainly on GNOME or KDE.
2. **Live streams:** wait for the VOD (recommended default) or record while live?
3. **Shorts default:** for new YouTube subscriptions, should "Exclude Shorts" be on by default?
4. **Retention:** keep everything by default, or set a global "delete after watched + 30 days"?
5. **Niconico and other sites:** is Niconico still in use? If not, drop the special case and rely on generic and yt-dlp handling.
6. **Project relationship:** fork upstream and rewrite in place, or start a new repo that credits it?
