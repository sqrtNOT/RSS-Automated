# RSS-automated

A Linux desktop feed reader that also downloads. It refreshes your feeds on a schedule like any RSS client, and for each feed you choose what happens to new items:

| Policy | What happens to a new item |
|---|---|
| **Auto-download** | Downloaded right away with yt-dlp (unless a filter holds it for review) |
| **Manual review** | Waits in the **Review** inbox with Download and Dismiss buttons |
| **Read only** | A normal feed entry; download it yourself if you want |

Items are deduplicated by their real content URL. `youtu.be/X`, `/shorts/X` and `watch?v=X` are one video. A video that shows up in two channels' feeds is stored once and downloaded once. If one of those channels is Auto, Auto wins.

YouTube is followed through its official feed (`feeds/videos.xml`). There is no scraping and no API key. Any other site yt-dlp supports works too, as do podcasts with audio enclosures and ordinary blogs.

Version 2 is a ground-up rewrite. It replaces the original Airflow + MySQL + FastAPI stack (still on the [`legacy`](https://github.com/sqrtNOT/RSS-Automated/tree/legacy) branch) with one user service and SQLite. See [SPEC.md](SPEC.md) for the design.

## Install

You need Python 3.11+, yt-dlp, ffmpeg, GTK 4 and libadwaita. On Ubuntu/Debian:

```bash
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 ffmpeg
git clone https://github.com/sqrtNOT/RSS-Automated.git && cd RSS-Automated
./install.sh
```

`install.sh` does the following, all without root:
- puts the app in a virtualenv under `~/.local/share/rss-automated/venv`
- links `rss-automated`, `rssa` and `rssa-daemon` into `~/.local/bin`
- adds the app to your menu
- enables a **systemd user service**, so feeds keep refreshing and downloading with the window closed

`./install.sh --uninstall` removes it all but keeps your feeds and settings.

## Using it

- **Add a feed:** press **+** (Ctrl+N) and paste any of these:
  - a YouTube `@handle`, channel, video or playlist URL
  - an RSS/Atom URL
  - a website that advertises a feed

  For YouTube channels you can choose **Exclude Shorts**. Videos already in the feed are marked as seen, so a new Auto subscription doesn't download its whole backlog. Use "Also download the latest N" if you want some of them.
- **Review:** the default view. Press `d` to download, `x` to dismiss, `j`/`k` to move, `o` to open in the browser, and `Enter` to play a downloaded file.
- **Feed settings:** right-click a feed → Settings. Options include:
  - policy, folder and tags
  - refresh interval
  - filters: Shorts, live streams and premieres, title regex, length, max age
  - output profile
  - retention, which keeps the newest N downloads or deletes watched ones after N days (always to the trash)
  - **Check for Missed Videos**

  YouTube feeds only list the latest 15 uploads. If you were offline for a long time, Check for Missed Videos pages through the channel with yt-dlp.
- **Substack** publications work as ordinary feeds (`https://NAME.substack.com/feed`). A podcast feed there only links the audio, so for each new episode the app asks Substack's post API whether there's a video too; if so the item is a Video (up to 1080p) and that's what downloads, otherwise the MP3. Text-only posts show up to read and are never auto-downloaded.
- **Low disk space** (below *Keep at least this much disk free*, 5G by default) or a metered connection holds queued downloads; a banner says why and a desktop notification goes out once.
- **YouTube's JavaScript challenge:** yt-dlp needs a JavaScript runtime for some YouTube formats. It only looks for deno by default, so when node or bun is installed instead the app passes `--js-runtimes` for you.
- **Live streams and premieres** show when they start (*Upcoming · starts in 1:57:12*). They are checked with yt-dlp before downloading. A scheduled one ("Premieres in 10 hours") doesn't fail: it waits in Downloading, labelled *Downloads in 10 hours*, and downloads by itself once it's on. By default a stream that's live waits in Downloading (rechecked every 30 minutes) and downloads once it ends and YouTube posts the recording. **Record Now** on a waiting stream (`rssa record ID`), or *Record while live* in a channel's settings, records it while live, from the start of the stream (`--live-from-start`).
- **Preferences:**
  - download folder
  - parallel downloads, speed limit, pausing on metered connections, minimum free space
  - output profiles (the yt-dlp format and options)
  - yt-dlp status and self-test
  - import: OPML, YouTube Takeout `subscriptions.csv`, Claws Mail `folderlist.xml`, an existing yt-dlp `--download-archive` file
  - export: OPML

Files go to `~/Videos/RSS/<feed>/<date> - <title> [<id>].<ext>` by default. Turn off **Put each channel in its own folder** (Preferences → Downloads, or `rssa config downloads.channel_folders false`) to save everything straight into the library folder as `<feed> - <date> - <title> [<id>].<ext>`.

### yt-dlp config

The app runs yt-dlp with `--ignore-config`, so your personal yt-dlp config can't send downloads to another folder or filename. Every option comes from the app's output profiles. If you want your own config applied, turn on **Use my yt-dlp config file** under Preferences → yt-dlp.

### When a download fails

- **🔒 Needs sign-in**: the video is age-restricted, members-only or private. Set **Preferences → yt-dlp → Cookies from browser** to a browser where you're signed in (e.g. `firefox`). Everything waiting for sign-in is then retried automatically.
- **Site blocking**: sites often block only one of a computer's two addresses (IPv4 or IPv6), so on a bot check, a 429 or a 403 the app first retries over the other one (yt-dlp's `-4` / `-6`) and keeps using it if it works. If both are blocked, or the network has only one, the app pauses that one site for 30 minutes, then 1 h, 2 h and so on, up to 12 h. Other sites keep downloading. Blocked videos keep their place in the queue and don't use up their retries. A banner shows when it'll try again; **Try Now** lifts the pause. The app also runs the yt-dlp self-test, because an outdated yt-dlp gets 403s that look like a block. If yt-dlp is the problem, the banner says to update it.
- **Failed**: gone for good (removed, region-locked, unsupported), or still failing after 3 retries (5 min, 30 min, 2 h). **Retry All** in the Failed view queues them all again; **Dismiss** (x) clears one and **Clear All** clears the list (`rssa dismiss --all-failed`). Dismissed items stay in All Items and their channel.
- **Pause between downloads from one site** (Preferences → Downloads, default 5 s) spaces out long queues.

### Videos, Shorts and live streams

Each YouTube channel's settings have **Show from this channel: Videos / Shorts / Live streams** switches. Switch a type off and that channel's uploads of that type are hidden from the channel, Review, All Items and search, and never download. Turn it back on and they come back. The app tells the types apart with YouTube's per-type upload feeds (`UULF…`, `UUSH…`, `UULV…`), which it reads whenever a channel has new uploads (and every refresh for channels with something switched off). The same types label each item in the list, e.g. *The PrimeTime · Livestream · 1h ago*, and drive the Video / Short / Live filter. Uploads older than those feeds reach stay visible, and a stream that slips through is still caught by yt-dlp's live check before downloading. A video stays visible if another channel you follow shows it. From the command line: `rssa show 12 video` (only videos), `rssa show 12 all`.

### Search

Press Ctrl+F (or the magnifier) and type. Search covers everything the app knows: video titles, descriptions, links and channel names, across every view. The list shows all matching videos, and the sidebar narrows to the channels involved, with match counts. Searching a creator's name finds their own channel and every channel whose videos mention or link to them. Click a channel or a view such as Review to narrow the results; clear the search to go back to where you were.

**Zoom:** Ctrl+Plus and Ctrl+Minus (or Ctrl+scroll) make the whole window bigger or smaller, and Ctrl+0 resets it. The main menu has the same controls at the top (− 100% +). The level is kept between runs (`general.zoom` in the config).

### Download queue order

Downloads run in queue order. Ones you start yourself go after your other manual downloads and ahead of automatic ones. In the Downloading view, drag a queued item by its handle to reorder it, or use the ⤒ ↑ ↓ ⤓ buttons in the detail pane (Alt+↑/↓ also work).

## Command line

The `rssa` CLI talks to the same background service:

```bash
rssa add https://www.youtube.com/@3blue1brown --policy auto --no-shorts --folder Math
rssa list review            # also: downloads, downloaded, failed, all
rssa download 42 --profile "Audio only"
rssa status
rssa import takeout ~/Downloads/subscriptions.csv --policy manual
rssa config downloads.max_parallel 3
rssa list downloads         # the queue, in order
rssa queue up 42            # also: down, top, bottom; `rssa queue move 42 --before 17`
rssa retry --all-failed
rssa queue unblock          # lift a site's block cooldown now
```

Run `rssa --help` for everything else (refresh, dismiss, retry, cancel, queue, backfill, policy, export, selftest).

## Where things are

| What | Where |
|---|---|
| Settings | `~/.config/rss-automated/config.toml` |
| Database | `~/.local/share/rss-automated/rssa.db` |
| Download archive (yt-dlp format) | `~/.local/share/rss-automated/download-archive.txt` |
| Thumbnails, partial downloads, per-download logs | `~/.cache/rss-automated/` |
| Service logs | `journalctl --user -u rss-automated` |

## Development

```bash
uv venv --system-site-packages .venv && uv pip install --python .venv/bin/python -e '.[test]'
.venv/bin/python -m pytest
.venv/bin/rssa-daemon -v          # run the service in the foreground
.venv/bin/rss-automated           # run the window
```

Set `RSSA_HOME=/some/dir` to keep config, data and cache under one throwaway directory.

### Layout

- `rss_automated/canonical.py`: canonical keys for deduplication
- `feeds.py`: fetching, parsing, YouTube and feed-URL resolution
- `service.py`: subscribing, refreshing, ingesting, item actions
- `downloads.py`: the download queue (probe, live handling, retries)
- `ytdlp.py`: every yt-dlp subprocess call
- `daemon.py` and `dbus_api.py`: the background service and its D-Bus interface
- `cli.py`
- `gui/`: GTK 4 / libadwaita app
