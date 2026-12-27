"""Everything that runs yt-dlp. Always a subprocess, always argv (never a shell),
always `--` before the URL."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

from .canonical import is_safe_media_url
from .config import Config, parse_size

log = logging.getLogger(__name__)

# Options a profile's "extra args" may not contain: they could run commands,
# load other configs, or write outside the download root.
DENIED_OPTIONS = {
    "--exec", "--exec-before-download", "--config-location", "--config-locations", "--batch-file", "-a",
    "-o", "--output", "-P", "--paths", "--download-archive", "--load-info-json", "--cookies",
    "--netrc-cmd", "--plugin-dirs", "--print-to-file", "--write-link", "-U", "--update", "--update-to",
    "--use-postprocessor", "--alias",  # both can run --exec under another name
}
# A denied short option with its value or other flags attached: -oNAME, -xoNAME.
_DENIED_SHORT = re.compile(r"-[46CFJceghijknqsvwx]*([oPaU])")
# yt-dlp accepts the start of a long option (--exe), so those are denied too, except these options in their own right.
_NOT_SHORTENED = {"--print", "--netrc"}
# The value after these is meant for another program, so "-ac 2" there isn't yt-dlp's -a.
_PASSED_ON = {"--postprocessor-args", "--ppa", "--downloader-args", "--external-downloader-args"}

# Error categories, most specific first (spec 6.6, extended):
#   auth       the video exists but needs a signed-in account (18+, members-only, private).
#              Fixable with "cookies from browser"; never retried blindly.
#   blocked    the site is refusing us (bot check, 429; or two 403s in a row). Pauses the whole host.
#   permanent  retrying can't help (removed, unsupported, missing ffmpeg...).
#   transient  anything else (network, 5xx, timeouts): retried with backoff.
AUTH, BLOCKED, PERMANENT, TRANSIENT = "auth", "blocked", "permanent", "transient"

AUTH_PATTERNS = [
    r"Sign in to confirm your age", r"age[- ]restricted", r"inappropriate for some users",
    r"members[- ]only", r"Join this channel", r"available to this channel's members", r"Private video",
    r"This video is private", r"requires (?:a )?(?:login|authentication|payment)", r"--cookies(?:-from-browser)?",
]
BLOCKED_PATTERNS = [
    r"confirm you(?:'|’)?re not a bot", r"HTTP Error 429", r"Too Many Requests", r"rate[- ]limit",
    r"This content isn(?:'|’)t available, try again later",
    r"temporarily blocked", r"unusual traffic",
]
PERMANENT_PATTERNS = [
    r"Video unavailable", r"This video (?:has been|is no longer) (?:removed|available)",
    r"not available in your country", r"geo[- ]?restrict",
    r"account associated with this video has been terminated", r"copyright", r"Unsupported URL",
    r"This video is unavailable", r"is not a valid URL", r"HTTP Error 404", r"HTTP Error 410",
    r"module \w+ was not found", r"ffmpeg not found", r"ffprobe and ffmpeg not found",
]
_CATEGORY_RES = [(cat, re.compile("|".join(pats), re.I))
                 # Blocked first: YouTube's bot check also says "use --cookies".
                 for cat, pats in ((BLOCKED, BLOCKED_PATTERNS), (AUTH, AUTH_PATTERNS), (PERMANENT, PERMANENT_PATTERNS))]


def is_403(message: str) -> bool:
    """A lone 403 is often a stale URL and worth a normal retry; two in a row from a host count as a block."""
    return bool(re.search(r"HTTP Error 403|403[:\s]+Forbidden", message, re.I))


def is_unreachable(message: str) -> bool:
    """The network itself refused: what forcing IPv6 gives on a network without it."""
    return bool(re.search(r"Network is unreachable|No route to host|Failed to establish a new connection|"
                          r"Name or service not known|No address associated|Address family .*not supported|timed out",
                          message, re.I))


def ip_families() -> list[int]:
    """Which of IPv6 and IPv4 this computer can reach the internet with, the one it uses by default
    first. Connecting a UDP socket only looks up a route; nothing is sent."""
    found = []
    for version, family, addr in ((6, socket.AF_INET6, "2001:4860:4860::8888"), (4, socket.AF_INET, "8.8.8.8")):
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as s:
                s.connect((addr, 53))
            found.append(version)
        except OSError:
            pass
    return found


class YtDlpError(RuntimeError):
    def __init__(self, message: str, category: str = TRANSIENT):
        super().__init__(message)
        self.category = category

    @property
    def permanent(self) -> bool:
        return self.category == PERMANENT


_UNIT_SECONDS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 7 * 86400}
# YouTube's words for a stream or premiere that hasn't started: "Premieres in 10 hours",
# "This live event will begin in 3 days", "Premiere will begin shortly".
_STARTS_IN = re.compile(r"\b(?:premieres?|live event will begin|will begin|begins|starts?)\s+in\s+"
                        r"(\d+|an?|one)\s+(second|minute|hour|day|week)s?\b", re.I)
_STARTS_SOON = re.compile(r"\b(?:will begin|begins|starts?) (?:shortly|in a few moments|soon)\b|"
                          r"\bwaiting for (?:the )?(?:stream|premiere) to start\b", re.I)
STARTS_SOON_S = 5 * 60


def scheduled_start_delay(message: str) -> float | None:
    """Seconds until a scheduled stream or premiere starts, from yt-dlp's error; None if the
    error isn't about that."""
    m = _STARTS_IN.search(message)
    if m:
        n = 1 if m.group(1).lower() in ("a", "an", "one") else int(m.group(1))
        return float(n * _UNIT_SECONDS[m.group(2).lower()])
    if _STARTS_SOON.search(message):
        return float(STARTS_SOON_S)
    return None


def classify_error(stderr: str) -> tuple[str, str]:
    """(short message, category) from yt-dlp's stderr."""
    lines = [ln.strip() for ln in stderr.splitlines() if ln.strip()]
    errors = [ln for ln in lines if ln.startswith("ERROR:")]
    msg = (errors[-1] if errors else (lines[-1] if lines else "yt-dlp failed")).removeprefix("ERROR:").strip()
    haystack = "\n".join(errors) or msg
    for category, rx in _CATEGORY_RES:
        if rx.search(haystack):
            return msg[:500], category
    return msg[:500], TRANSIENT


def join_passed_on(args: list[str]) -> list[str]:
    """["--ppa", "-ac 2"] -> ["--ppa=-ac 2"], so yt-dlp can't take the value for an option of its own,
    which it would if "--ppa" were itself the value of the option before it."""
    out: list[str] = []
    for a in args:
        if out and out[-1] in _PASSED_ON:
            out[-1] += "=" + a
        else:
            out.append(a)
    return out


def validate_extra_args(args: list[str]) -> list[str]:
    """Return the problems with a profile's extra args (empty list = OK)."""
    problems = []
    for a in join_passed_on(args):
        name = a.split("=", 1)[0]
        if short := _DENIED_SHORT.match(a):
            name = f"-{short.group(1)}"
        shortened = name.startswith("--") and name not in _NOT_SHORTENED and \
            any(d.startswith(name) for d in DENIED_OPTIONS)
        if name in DENIED_OPTIONS or shortened:
            problems.append(f"{name} is not allowed in a profile")
    return problems


def check_output_template(template: str) -> None:
    if template.startswith(("/", "~")) or ".." in Path(template).parts:
        raise ValueError("output template must stay inside the download folder")


def safe_dirname(name: str, limit: int = 100, max_bytes: int = 255) -> str:
    """Folder or file name: no slashes, no leading dots, no yt-dlp template markers.
    Cut to `limit` characters and `max_bytes` bytes: file systems count bytes, and kana take 3 each."""
    name = re.sub(r"[/\\\x00-\x1f]", "_", name).strip().lstrip(".")
    name = re.sub(r"\s{2,}", " ", name)[:limit]
    name = name.encode()[:max_bytes].decode(errors="ignore").rstrip()
    return (name or "Unknown").replace("%", "%%")


_OPTION_CACHE: dict[tuple[Any, str], bool] = {}


class YtDlp:
    def __init__(self, config: Config):
        self.config = config
        self._local = threading.local()

    @contextmanager
    def over(self, ip_version: int | None) -> Iterator[None]:
        """Within this block (and thread), run yt-dlp over IPv4 (4) or IPv6 (6) only; None = either."""
        before = getattr(self._local, "ip_version", None)
        self._local.ip_version = ip_version
        try:
            yield
        finally:
            self._local.ip_version = before

    # ------------------------------------------------------------ plumbing
    @property
    def binary(self) -> str:
        return self.config.get("ytdlp", "binary") or "yt-dlp"

    def available(self) -> bool:
        return shutil.which(self.binary) is not None or Path(self.binary).is_file()

    def base_argv(self) -> list[str]:
        argv = [self.binary]
        if not self.config.get("ytdlp", "use_user_config"):
            argv.append("--ignore-config")
        argv += ["--no-warnings", "--no-progress"]
        browser = self.config.get("ytdlp", "cookies_from_browser")
        if browser:
            argv += ["--cookies-from-browser", str(browser)]
        argv += self.js_runtime_args()
        ip_version = getattr(self._local, "ip_version", None)
        if ip_version:
            argv.append(f"-{ip_version}")
        return argv

    def js_runtime_args(self) -> list[str]:
        """YouTube needs a JavaScript runtime to solve its challenges; without one some formats are
        missing and downloads 403 more often. yt-dlp only looks for deno by default, so enable
        node or bun when that's what is installed (and this yt-dlp knows the option)."""
        if self.config.get("ytdlp", "use_user_config") or shutil.which("deno"):
            return []
        for name in ("node", "bun"):
            path = shutil.which(name)
            if path:
                return ["--js-runtimes", f"{name}:{path}"] if self._has_option("--js-runtimes") else []
        return []

    def _has_option(self, option: str) -> bool:
        """Whether this yt-dlp's --help lists `option`, cached until the binary changes."""
        path = shutil.which(self.binary) or self.binary
        try:
            stamp = (path, os.stat(path).st_mtime)
        except OSError:
            return False
        cached = _OPTION_CACHE.get((stamp, option))
        if cached is None:
            try:
                out = subprocess.run([path, "--help"], capture_output=True, text=True, timeout=30,
                                     stdin=subprocess.DEVNULL).stdout
            except (OSError, subprocess.SubprocessError):
                out = ""
            cached = _OPTION_CACHE[(stamp, option)] = option in out
        return cached

    def _run(self, args: list[str], url: str | None = None, timeout: int = 120) -> str:
        argv = self.base_argv() + args
        if url is not None:
            if not is_safe_media_url(url):
                raise YtDlpError(f"refusing non-http URL: {url!r}", PERMANENT)
            argv += ["--", url]
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                                  stdin=subprocess.DEVNULL)
        except FileNotFoundError:
            raise YtDlpError(f"yt-dlp not found ({self.binary})", PERMANENT) from None
        except subprocess.TimeoutExpired:
            raise YtDlpError("yt-dlp timed out") from None
        if proc.returncode != 0:
            msg, category = classify_error(proc.stderr)
            raise YtDlpError(msg, category)
        return proc.stdout

    def run_json(self, url: str, args: list[str], timeout: int = 120) -> dict[str, Any]:
        out = self._run(["-J", "--skip-download"] + args, url, timeout)
        try:
            return json.loads(out)
        except json.JSONDecodeError as e:
            raise YtDlpError(f"yt-dlp returned invalid JSON: {e}") from None

    # ---------------------------------------------------------------- queries
    def version(self) -> str | None:
        try:
            return subprocess.run([self.binary, "--version"], capture_output=True, text=True, timeout=30).stdout.strip() or None
        except (OSError, subprocess.SubprocessError):
            return None

    def resolve_channel(self, url: str) -> dict[str, Any]:
        """Any YouTube channel/handle/video URL -> {channel_id, title}. No HTML parsing on our side."""
        info = self.run_json(url, ["--flat-playlist", "--playlist-items", "0"], timeout=90)
        channel_id = info.get("channel_id")
        if not channel_id and str(info.get("id", "")).startswith("UC"):
            channel_id = info["id"]
        if not channel_id:
            raise YtDlpError("could not find a channel for this URL", PERMANENT)
        return {
            "channel_id": channel_id,
            "title": info.get("channel") or info.get("uploader") or info.get("title") or channel_id,
            "playlist_id": info.get("id") if info.get("_type") == "playlist" and str(info.get("id", "")).startswith(("PL", "UU", "OL", "FL")) else None,
            "playlist_title": info.get("title"),
        }

    def probe(self, url: str) -> dict[str, Any]:
        """Metadata for one item: live status, duration, extractor id (for alias keys)."""
        # A scheduled stream or premiere has no formats yet. Without this yt-dlp fails ("Premieres in
        # 10 hours"); with it, it reports live_status "is_upcoming" and the start time.
        info = self.run_json(url, ["--no-playlist", "--ignore-no-formats-error"], timeout=120)
        keep = ("id", "extractor_key", "title", "duration", "live_status", "release_timestamp", "timestamp",
                "webpage_url", "channel_id", "uploader", "thumbnail", "description", "media_type")
        return {k: info.get(k) for k in keep}

    def flat_playlist(self, url: str, limit: int = 100) -> list[dict[str, Any]]:
        info = self.run_json(url, ["--flat-playlist", "--playlist-items", f"1:{limit}"], timeout=180)
        return [e for e in info.get("entries") or [] if e and e.get("id")]

    def selftest(self) -> tuple[bool, str, str]:
        """(ok, message, error category): fetch one known video's metadata, then the first few KB of
        its media. YouTube breakage often lets metadata through and 403s the media itself."""
        url = self.config.get("ytdlp", "selftest_url")
        try:
            info = self.probe(url)
        except YtDlpError as e:
            return False, f"metadata: {e}", e.category
        with tempfile.TemporaryDirectory(prefix="rssa-selftest-") as tmp:
            try:
                # --test: download only the first bytes (yt-dlp's own test-suite switch).
                self._run(["--no-playlist", "--test", "-f", "worst*", "-P", tmp, "-o", "selftest.%(ext)s"],
                          url, timeout=120)
            except YtDlpError as e:
                if "no such option" in str(e).lower():
                    return True, f"OK: fetched metadata for “{info.get('title')}” (media test unsupported)", ""
                return False, f"metadata OK, but the media download fails: {e}", e.category
        return True, f"OK: fetched metadata and media for “{info.get('title')}”", ""


@dataclass
class DownloadResult:
    ok: bool
    filepath: str | None = None
    already_archived: bool = False
    error: str | None = None
    category: str = TRANSIENT
    cancelled: bool = False
    exit_code: int | None = None


@dataclass
class DownloadJob:
    """One running yt-dlp download. `run()` blocks; `cancel()` may be called from another thread."""

    argv: list[str]
    log_path: Path
    temp_dir: Path
    on_progress: Callable[[float, str, str], None] = lambda pct, speed, eta: None
    proc: subprocess.Popen | None = None
    _cancelled: threading.Event = field(default_factory=threading.Event)
    keep_partials: bool = False
    dismiss: bool = False  # once cancelled, dismiss the item instead of returning it to Review

    def cancel(self, keep_partials: bool = False) -> None:
        """Stop the download. keep_partials=True (daemon shutdown) leaves the temp files so it can resume."""
        self.keep_partials = keep_partials
        self._cancelled.set()
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    def run(self) -> DownloadResult:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        filepath = None
        stderr_lines: list[str] = []
        with open(self.log_path, "w") as logf:
            logf.write("$ " + " ".join(self.argv) + "\n")
            try:
                self.proc = subprocess.Popen(
                    self.argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                    text=True, bufsize=1, start_new_session=True,
                )
            except FileNotFoundError:
                return DownloadResult(False, error="yt-dlp not found", category=PERMANENT)

            def pump_stderr() -> None:
                assert self.proc and self.proc.stderr
                for line in self.proc.stderr:
                    stderr_lines.append(line)
                    logf.write(line)

            t = threading.Thread(target=pump_stderr, daemon=True)
            t.start()
            assert self.proc.stdout
            for line in self.proc.stdout:
                line = line.rstrip("\n")
                if line.startswith("PROG "):
                    pct_s, speed, eta, _status = (line[5:].split("|") + ["", "", "", ""])[:4]
                    try:
                        pct = float(pct_s.strip().rstrip("%"))
                    except ValueError:
                        pct = -1.0
                    self.on_progress(pct, speed.strip(), eta.strip())
                elif line.startswith("FILE "):
                    filepath = line[5:]
                    logf.write(line + "\n")
                else:
                    logf.write(line + "\n")
            code = self.proc.wait()
            t.join(timeout=5)
        if self._cancelled.is_set():
            if not self.keep_partials:
                self._cleanup_partials()
            return DownloadResult(False, cancelled=True, error="cancelled", exit_code=code)
        if code == 0:
            if filepath:
                return DownloadResult(True, filepath=filepath, exit_code=code)
            # Exit 0 with no file moved into place: the download archive already listed it.
            return DownloadResult(True, already_archived=True, exit_code=code)
        msg, category = classify_error("".join(stderr_lines))
        return DownloadResult(False, error=msg, category=category, exit_code=code)

    def _cleanup_partials(self) -> None:
        shutil.rmtree(self.temp_dir, ignore_errors=True)


def build_download_argv(ytdlp: YtDlp, url: str, *, root: Path, folder: str, profile: dict[str, Any],
                        temp_dir: Path, archive: Path | None, rate_limit: str = "",
                        channel_folders: bool = True, title: str | None = None,
                        live_from_start: bool = False, file_id: str | None = None,
                        published: float | None = None) -> list[str]:
    """`title` replaces yt-dlp's own title in the file name: for a bare file link (a podcast
    episode) yt-dlp only knows the file name, while the feed has the real title."""
    if not is_safe_media_url(url):
        raise YtDlpError(f"refusing non-http URL: {url!r}", PERMANENT)
    argv = ytdlp.base_argv()
    argv.remove("--no-progress")
    argv += [
        "--newline", "--progress", "--quiet",
        "--progress-template", "download:PROG %(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s|%(progress.status)s",
        "--print", "after_move:FILE %(filepath)s",
        "--no-playlist", "--no-overwrites", "--continue",
        "-P", str(root), "-P", f"temp:{temp_dir}",
    ]
    template = profile.get("output_template") or ""
    if template:
        check_output_template(template)
    else:
        from .db import DEFAULT_OUTPUT_TEMPLATE
        template = DEFAULT_OUTPUT_TEMPLATE
    if not channel_folders:
        # Everything straight into the library folder; the channel name moves into the filename.
        template = template.replace("{feed}/", "{feed} - ")
    # Without folders the channel name shares the file name's 255 bytes with the date, title and id.
    template = template.replace("{feed}", safe_dirname(folder, max_bytes=255 if channel_folders else 50))
    if title and title.strip():
        literal = safe_dirname(title, 150, max_bytes=150 if channel_folders else 120)
        template = re.sub(r"%\(title\)[-#0+ .\d]*[a-zA-Z]", lambda _m: literal, template)
    if published:
        # A bare link has no upload_date (the file name would say "NA"): use the feed's date.
        day = time.strftime("%Y-%m-%d", time.localtime(published))
        template = re.sub(r"%\(upload_date(>[^)]*)?\)[-#0+ .\d]*[a-zA-Z]", lambda _m: day, template)
    if file_id and file_id.strip():
        # A bare link's yt-dlp id is its file name, query string and all (a signed stream URL's token
        # can be hundreds of characters): use a short id from the item instead.
        literal_id = safe_dirname(file_id, 40)
        template = re.sub(r"%\(id\)[-#0+ .\d]*[a-zA-Z]", lambda _m: literal_id, template)
    argv += ["-o", template]
    if live_from_start:
        # Record a stream that's live now from its beginning, not from the moment we join.
        argv.append("--live-from-start")
    if profile.get("audio_only"):
        argv += ["-f", profile.get("format") or "ba/b", "-x", "--audio-format", profile.get("audio_format") or "opus"]
    else:
        if profile.get("format"):
            argv += ["-f", profile["format"]]
        if profile.get("merge_format"):
            argv += ["--merge-output-format", profile["merge_format"]]
    if profile.get("embed_metadata"):
        argv.append("--embed-metadata")
    if profile.get("embed_thumbnail"):
        argv.append("--embed-thumbnail")
    if profile.get("embed_chapters"):
        argv.append("--embed-chapters")
    if profile.get("embed_subs") and not profile.get("audio_only"):
        argv += ["--sub-langs", profile.get("sub_langs") or "en.*", "--embed-subs"]
    if profile.get("write_info_json"):
        argv.append("--write-info-json")
    if profile.get("write_thumbnail"):
        argv.append("--write-thumbnail")
    if profile.get("write_description"):
        argv.append("--write-description")
    if profile.get("sponsorblock"):
        argv += ["--sponsorblock-mark", profile["sponsorblock"]]
    if rate_limit:
        argv += ["--limit-rate", str(parse_size(rate_limit))]  # yt-dlp itself refuses "5MB"
    if archive is not None:
        argv += ["--download-archive", str(archive)]
    extra = json.loads(profile.get("extra_args_json") or "[]")
    problems = validate_extra_args(extra)
    if problems:
        raise YtDlpError("; ".join(problems), PERMANENT)
    argv += join_passed_on(extra)
    argv += ["--", url]
    return argv
