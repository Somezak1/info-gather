"""Zero-install yt-dlp adapter for subtitle-first video extraction and search."""

from __future__ import annotations

import html
import json
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

from tools.gather.adapters.base import AdapterResult, ErrorCode, decode_text, garbled_note, run_with_graceful_timeout

_DEFAULT_SUB_LANGS = "zh-Hans,zh-CN,zh,ai-zh,en,en-orig"
_AUTH_ERROR_MARKERS = (
    "sign in to confirm",
    "login required",
    "fresh cookies",
    "cookies are needed",
    "cookies-from-browser",
    "authentication failed",
    "this video requires login",
    "members-only",
)
_BENIGN_COOKIE_HINT_RE = re.compile(
    r"format\(s\).*are missing;.*premium member",
    re.IGNORECASE,
)
_SUB_EXTENSIONS = (".vtt", ".srt")
_VIDEO_EXTENSIONS = (".mp4", ".mkv", ".webm", ".mov")
_CLIP_TS_RE = re.compile(r"^(?:(\d{1,2}):)?(\d{1,2}):(\d{2}(?:\.\d+)?)$|^(\d+(?:\.\d+)?)$")
_DURATION_MD_RE = re.compile(r"(?mi)^\s*-\s*(?:\*\*)?Duration(?:\*\*)?:\s*([0-9:]+)\s*$")
_DURATION_S_MD_RE = re.compile(r"(?m)^\s*-\s*(?:\*\*)?duration_s(?:\*\*)?:\s*([0-9]+(?:\.[0-9]+)?)\s*$")
# Playlists and channel pages hold many videos; `/@name/live` is a single one.
_LIST_URL_RE = re.compile(
    r"^https?://(?:www\.|m\.|music\.)?youtube\.com/(?:playlist\?"
    r"|(?:@[^/?#]+|(?:channel|c|user)/[^/?#]+)(?:/(?:featured|videos|shorts|streams|playlists))?/?(?:[?#]|$))"
)
_MAX_LISTED = 200
_DEFAULT_MAX_HEIGHT = 480
_DEFAULT_MAX_MB = 50.0


def _parse_ts_seconds(token: str) -> float:
    m = _CLIP_TS_RE.match(token.strip())
    if not m:
        raise ValueError(f"Invalid timestamp '{token}' (expected SS, MM:SS, or HH:MM:SS)")
    if m.group(4) is not None:
        return float(m.group(4))
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2))
    seconds = float(m.group(3))
    if minutes >= 60 or seconds >= 60.0:
        raise ValueError(f"Invalid clock timestamp '{token}'")
    return hours * 3600.0 + minutes * 60.0 + seconds


def parse_clip_range(clip: str) -> tuple[float, float]:
    """Parse `'START-END'` clip specification into `(start_s, end_s)` seconds."""
    parts = [p.strip() for p in str(clip or "").split("-")]
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError(f"Invalid --clip format '{clip}' (expected START-END, e.g. 00:30-01:45)")
    start_s = _parse_ts_seconds(parts[0])
    end_s = _parse_ts_seconds(parts[1])
    if end_s <= start_s:
        raise ValueError(f"Invalid --clip range '{clip}': end must be greater than start")
    return start_s, end_s


def parse_duration_from_markdown(markdown: str) -> float | None:
    """Extract duration in seconds from yt-dlp or OpenCLI rendered Markdown metadata."""
    text = markdown or ""
    m_sec = _DURATION_S_MD_RE.search(text)
    if m_sec:
        try:
            return max(0.0, float(m_sec.group(1)))
        except ValueError:
            pass
    m_dur = _DURATION_MD_RE.search(text)
    if m_dur:
        raw = m_dur.group(1).strip()
        try:
            return _parse_ts_seconds(raw)
        except ValueError:
            pass
    return None


def _clip_video_ffmpeg(
    src: Path,
    dest: Path,
    start_s: float,
    end_s: float,
    max_height: int,
    *,
    runner: Any = subprocess.run,
    which: Any = shutil.which,
    timeout_sec: int = 180,
) -> str | None:
    """Trim and cap resolution of `src` into `dest`; return error message or None on success."""
    ffmpeg = which("ffmpeg")
    if not ffmpeg:
        return "ffmpeg executable not found on PATH (required for --clip)"
    cmd = [
        ffmpeg,
        "-y",
        "-ss",
        f"{start_s:.3f}",
        "-to",
        f"{end_s:.3f}",
        "-i",
        str(src),
        "-vf",
        f"scale=-2:'min({max(144, int(max_height))},ih)'",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "28",
        "-c:a",
        "aac",
        "-b:a",
        "64k",
        "-movflags",
        "+faststart",
        str(dest),
    ]
    try:
        if runner is subprocess.run:
            proc = run_with_graceful_timeout(cmd, timeout_sec=timeout_sec)
        else:
            proc = runner(cmd, capture_output=True, text=True, timeout=timeout_sec, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"ffmpeg clip failed: {exc}"
    nothing = "nothing was encoded" in (proc.stderr or "")  # e.g. a start time after the end of the video
    if nothing:
        return "ffmpeg clip failed: the requested range contains no video"
    if proc.returncode != 0 or not dest.is_file() or dest.stat().st_size == 0:
        msg = (proc.stderr or proc.stdout or f"ffmpeg exited {proc.returncode}").strip()
        return f"ffmpeg clip failed: {msg[:300]}"
    return None


def _persist_video(tmp_path: Path, video_dir: Any, *, suffix_tag: str = "") -> tuple[str | None, float]:
    video_files = sorted(
        p for p in tmp_path.iterdir() if p.is_file() and p.suffix.lower() in _VIDEO_EXTENSIONS
    )
    if not video_files:
        return None, 0.0
    src = video_files[0]
    size_mb = round(src.stat().st_size / (1024 * 1024), 2)
    dest_dir = (
        Path(str(video_dir)).expanduser()
        if video_dir
        else Path(tempfile.mkdtemp(prefix="gather_video_"))
    )
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = f"{src.stem}{suffix_tag}{src.suffix}" if suffix_tag else src.name
    dest = dest_dir / name
    shutil.copy2(src, dest)
    return str(dest), size_mb
_MAX_COMMENTS = 30
_TAG_RE = re.compile(r"<[^>]+>")
_CUE_NUM_RE = re.compile(r"^\d+$")
_XHS_SEARCH_RESULT_RE = re.compile(r"^/search_result/([A-Za-z0-9]+)/?$")
_DOUYIN_REFERER = "https://www.douyin.com/"
_DOUYIN_MEDIA_DOMAINS = (
    "douyin.com",
    "iesdouyin.com",
    "douyinvod.com",
    "zjcdn.com",
    "bytecdn.cn",
)
_BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def normalize_media_url(url: str, channel: str = "") -> str:
    """Normalize known platform URLs so yt-dlp resolves video streams directly.

    Rewrites Xiaohongshu ``/search_result/<id>`` URLs to ``/explore/<id>``
    while preserving ``xsec_token`` and other query parameters.
    """
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower().rstrip(".")
    is_xhs = channel.lower() == "xiaohongshu" or host == "xiaohongshu.com" or host.endswith(".xiaohongshu.com")
    if is_xhs:
        m = _XHS_SEARCH_RESULT_RE.match(parsed.path)
        if m:
            return urlunparse(parsed._replace(path=f"/explore/{m.group(1)}"))
    return url


def _header_args(url: str, channel: str, referer: str | None = None) -> list[str]:
    """Build ``--add-header`` flags required by referer-gated media CDNs (e.g. Douyin)."""
    resolved_ref = (referer or "").strip()
    if not resolved_ref:
        host = (urlparse(url.strip()).hostname or "").lower().rstrip(".")
        is_douyin = channel.lower() == "douyin" or any(
            host == dom or host.endswith(f".{dom}") for dom in _DOUYIN_MEDIA_DOMAINS
        )
        if is_douyin:
            resolved_ref = _DOUYIN_REFERER
    if not resolved_ref:
        return []
    return [
        "--add-header", f"Referer:{resolved_ref}",
        "--add-header", f"User-Agent:{_BROWSER_UA}",
    ]


def _elapsed_ms(started_at: float) -> int:
    return int((time.monotonic() - started_at) * 1000)


def _has_auth_error(stderr: str, stdout: str = "") -> bool:
    """Detect genuine yt-dlp authentication errors while ignoring premium-format stdout notices."""
    relevant_lines: list[str] = []
    source = stderr.strip() if stderr and stderr.strip() else stdout
    for line in (source or "").splitlines():
        if _BENIGN_COOKIE_HINT_RE.search(line):
            continue
        relevant_lines.append(line)
    error_lines = [ln for ln in relevant_lines if re.match(r"^\s*error\s*:", ln, re.IGNORECASE)]
    lowered = "\n".join(error_lines if error_lines else relevant_lines).lower()
    return any(marker in lowered for marker in _AUTH_ERROR_MARKERS)


def _errors_first(output: str) -> str:
    """Put yt-dlp's ERROR lines before its warnings, so that a shortened message shows the cause."""
    lines = re.sub(r"(?m)^ERROR:\s*\n(?=\S)", "ERROR: ", output).splitlines()  # the cause may stand on the next line
    return "\n".join(sorted(lines, key=lambda ln: not ln.startswith("ERROR"))).strip()


def _subtitle_to_text(raw: str, *, is_vtt: bool) -> str:
    """Clean WebVTT or SubRip (SRT) subtitle text into deduplicated plain lines."""
    normalized = raw.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")

    out: list[str] = []
    in_header = False
    in_ignored_block = False
    prev_line: str | None = None

    for idx, line in enumerate(lines):
        stripped = line.strip()
        if is_vtt and idx == 0 and stripped.startswith("WEBVTT"):
            in_header = True
            continue
        if in_header:
            if not stripped:
                in_header = False
            continue
        # Comment blocks stand after an empty line; inside a cue the same words are speech.
        after_gap = idx == 0 or not lines[idx - 1].strip()
        if is_vtt and after_gap and re.match(r"(?:NOTE|STYLE|REGION)(?![\w-])", stripped):
            in_ignored_block = True
            continue
        if in_ignored_block:
            if not stripped:
                in_ignored_block = False
            continue
        if not stripped or "-->" in stripped or _CUE_NUM_RE.match(stripped):
            continue

        cleaned = html.unescape(_TAG_RE.sub("", stripped))
        cleaned = " ".join(cleaned.split())
        if not cleaned or cleaned == prev_line:
            continue
        out.append(cleaned)
        prev_line = cleaned

    return "\n".join(out)


def vtt_to_text(vtt: str) -> str:
    """Clean WebVTT subtitle text into deduplicated plain transcript lines."""
    return _subtitle_to_text(vtt, is_vtt=True)


def srt_to_text(srt: str) -> str:
    """Clean SubRip (SRT) subtitle text into deduplicated plain transcript lines."""
    return _subtitle_to_text(srt, is_vtt=False)


def _cookie_args(cfg: dict[str, Any], channel: str) -> list[str]:
    ch = channel.lower()
    if ch == "bilibili":
        key = "bilibili_cookies"
    elif ch == "youtube":
        key = "youtube_cookies"
    else:
        return []
    raw_path = cfg.get(key)
    if not raw_path:
        return []
    cookie_path = Path(str(raw_path)).expanduser()
    if cookie_path.is_file() and cookie_path.stat().st_size:
        return ["--cookies", str(cookie_path)]
    return []


def _format_duration(seconds: Any) -> str:
    if isinstance(seconds, str) and seconds.strip():
        return seconds.strip()
    if not isinstance(seconds, (int, float)) or seconds < 0:
        return "N/A"
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _extract_sub_lang(path: Path) -> str:
    stem = path.stem
    if "." not in stem:
        return ""
    return stem.rsplit(".", 1)[-1].strip().lower()


def _lang_matches(sub_lang: str, target_lang: str) -> bool:
    if not sub_lang or not target_lang:
        return False
    sub_norm = sub_lang.removeprefix("ai-").lower()
    tgt_norm = target_lang.removeprefix("ai-").lower()
    if sub_norm == tgt_norm:
        return True
    return sub_norm.split("-", 1)[0] == tgt_norm.split("-", 1)[0]


def _order_sub_files(
    sub_files: list[Path],
    sub_langs: str,
    *,
    original_lang: str | None = None,
    manual_langs: set[str] | None = None,
) -> list[Path]:
    prefs = [lang.strip().lower() for lang in sub_langs.split(",") if lang.strip()]
    orig = (original_lang or "").strip().lower()
    if not orig:
        for path in sorted(sub_files):
            tag = _extract_sub_lang(path)
            if tag.endswith("-orig"):
                orig = tag[: -len("-orig")]
                break
    manual = {lang.strip().lower() for lang in (manual_langs or set()) if lang.strip()}

    def _sort_key(path: Path) -> tuple[int, int, int, str]:
        lang = _extract_sub_lang(path)
        is_manual = lang in manual
        is_orig = _lang_matches(lang, orig) if orig else False
        if orig:
            if is_orig and is_manual:
                tier = 0
            elif is_orig:
                tier = 1
            elif is_manual:
                tier = 2
            else:
                tier = 3
        else:
            tier = 0 if is_manual else 1
        try:
            pref_idx = prefs.index(lang)
        except ValueError:
            pref_idx = len(prefs)
        ext = path.suffix.lower()
        ext_idx = _SUB_EXTENSIONS.index(ext) if ext in _SUB_EXTENSIONS else len(_SUB_EXTENSIONS)
        return (tier, pref_idx, ext_idx, path.name.lower())

    return sorted(sub_files, key=_sort_key)


def _persist_audio(tmp_path: Path, audio_dir: Any) -> str | None:
    audio_files = sorted(tmp_path.glob("*.m4a"))
    if not audio_files:
        audio_files = sorted(
            p
            for p in tmp_path.iterdir()
            if p.is_file() and not p.name.endswith((".vtt", ".srt", ".info.json", ".part"))
        )
    if not audio_files:
        return None
    src = audio_files[0]
    dest_dir = (
        Path(str(audio_dir)).expanduser()
        if audio_dir
        else Path(tempfile.mkdtemp(prefix="gather_audio_"))
    )
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / src.name
    shutil.copy2(src, dest)
    return str(dest)


def _subtitle_note(info: dict[str, Any], used_lang: str, manual_langs: set[str] | None) -> str:
    """Say where the transcript came from, or which subtitles exist when none was downloaded."""
    if not used_lang:
        offered = [str(k) for k, v in (info.get("subtitles") or {}).items() if v and k not in ("live_chat", "danmaku")]
        spoken = str(info.get("language") or "")
        captions = [str(k) for k in info.get("automatic_captions") or {}]
        auto = [k for k in captions if k.endswith("-orig")] or [k for k in captions if k == spoken]
        offered += [f"{k.removesuffix('-orig')} (auto-generated)" for k in auto]
        if captions and not auto:
            offered.append(f"auto-generated captions in {len(captions)} languages")
        return f"not downloaded; the video offers {', '.join(offered[:12])}" if offered else ""
    if used_lang in (manual_langs or set()) and not used_lang.startswith("ai-"):
        return used_lang
    spoken = str(info.get("language") or "")
    if spoken and not _lang_matches(used_lang, spoken):
        return f"{used_lang} (auto-generated and machine-translated from {spoken}, may contain errors)"
    return f"{used_lang} (auto-generated, may contain errors)"


def _render_video_markdown(
    url: str,
    info: dict[str, Any],
    transcript: str,
    include_comments: bool,
    audio_path: str | None = None,
    notes: list[str] | None = None,
) -> str:
    title = info.get("title") or url
    lines = [
        f"# {title}",
        "",
        f"- Uploader: {info.get('uploader') or info.get('channel') or 'N/A'}",
        f"- Upload Date: {info.get('upload_date') or 'N/A'}",
        f"- Views: {info.get('view_count') if info.get('view_count') is not None else 'N/A'}",
        f"- Duration: {_format_duration(info.get('duration_string') or info.get('duration'))}",
        f"- URL: {info.get('webpage_url') or url}",
    ]
    lines.extend(f"- {note}" for note in notes or [])
    if audio_path:
        lines.append(f"- Audio: {audio_path}")
    description = (info.get("description") or "").strip()
    if description:
        # The platform text must not add headings of its own, e.g. a "## Transcript" that is only a link.
        lines.extend(["", "## Description", "", re.sub(r"(?m)^(#+\s)", r"\\\1", description)])

    lines.extend(["", "## Transcript", ""])
    lines.append(transcript if transcript else "_No subtitles available._")

    if include_comments:
        comments = info.get("comments") or []
        if comments:
            shown = min(len(comments), _MAX_COMMENTS)
            total = max(int(info.get("comment_count") or 0), len(comments))
            lines.extend(["", f"## Top Comments ({shown} of {total})" if total > shown else "## Top Comments", ""])
            for idx, comment in enumerate(comments[:_MAX_COMMENTS], start=1):
                author = comment.get("author") or "unknown"
                text = " ".join(str(comment.get("text") or "").split())
                lines.append(f"{idx}. **{author}**: {text}")
        elif info.get("comment_count") == 0:
            lines.extend(["", "## Top Comments (0)"])

    return "\n".join(lines).strip()


def fetch(
    url: str,
    cfg: dict[str, Any],
    channel: str = "youtube",
    include_comments: bool = False,
    audio: bool = False,
    video: bool = False,
    runner: Any = subprocess.run,
    which: Any = shutil.which,
    **opts: Any,
) -> AdapterResult:
    """Extract video metadata, cleaned VTT/SRT subtitles, and optional comments/audio/video."""
    started_at = time.monotonic()
    if _LIST_URL_RE.match(url):
        if not (opts.get("audio_only") or opts.get("video_only")):
            return search(url, _MAX_LISTED, cfg, runner=runner, which=which)
        return AdapterResult(
            ok=False,
            adapter="ytdlp",
            content="",
            error_code=ErrorCode.EXEC_ERROR,
            error_message="This address is a list of videos; pass the address of one video",
            duration_ms=_elapsed_ms(started_at),
            meta={"url": url, "channel": channel},
        )
    binary = str(cfg.get("binary", "yt-dlp"))
    resolved = which(binary)
    if not resolved:
        return AdapterResult(
            ok=False,
            adapter="ytdlp",
            content="",
            error_code=ErrorCode.NOT_INSTALLED,
            error_message=f"{binary} executable not found on PATH",
            duration_ms=_elapsed_ms(started_at),
        )

    timeout_sec = int(cfg.get("timeout_sec", 120))
    sub_langs = str(cfg.get("sub_langs", _DEFAULT_SUB_LANGS))
    effective_url = normalize_media_url(url, channel)
    direct_media = bool(opts.get("direct_media", False))
    audio_only = bool(opts.get("audio_only", False))
    video_only = bool(opts.get("video_only", False))
    max_height = max(144, int(opts.get("max_height") or _DEFAULT_MAX_HEIGHT))
    max_mb = max(1.0, float(opts.get("max_mb") or _DEFAULT_MAX_MB))
    clip_raw = str(opts.get("clip") or "").strip() or None
    clip_bounds: tuple[float, float] | None = None
    if clip_raw is not None:
        try:
            clip_bounds = parse_clip_range(clip_raw)
        except ValueError as exc:
            return AdapterResult(
                ok=False,
                adapter="ytdlp",
                content="",
                error_code=ErrorCode.EXEC_ERROR,
                error_message=str(exc),
                duration_ms=_elapsed_ms(started_at),
                meta={"url": url, "channel": channel},
            )
    referer = opts.get("referer")
    raw_stem = str(opts.get("output_stem") or "").strip()
    safe_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", raw_stem).strip("_")[:64]

    with tempfile.TemporaryDirectory(prefix="gather_ytdlp_") as tmpdir:
        tmp_path = Path(tmpdir)
        cmd = [resolved, "--no-playlist"]
        if not direct_media and not audio_only and not video_only:
            cmd.extend([
                "--write-auto-subs",
                "--write-subs",
                "--sub-langs",
                sub_langs,
                "--sub-format",
                "vtt/srt/best",
                "--write-info-json",
            ])
        if video:
            if not direct_media:
                fmt = (
                    f"bv*[height<={max_height}][ext=mp4]+ba[ext=m4a]/"
                    f"b[height<={max_height}][ext=mp4]/"
                    f"b[height<={max_height}]/bv*+ba/b"
                )
                cmd.extend(["-f", fmt, "--merge-output-format", "mp4"])
            if clip_bounds is None:
                cmd.extend(["--max-filesize", f"{max(1, int(max_mb))}M"])
        elif audio:
            cmd.extend(["-x", "--audio-format", "m4a"])
        else:
            cmd.append("--skip-download")
        if include_comments and not direct_media and not audio_only and not video_only:
            cmd.extend(["--write-comments", "--extractor-args", "youtube:max_comments=30,all,10"])
        cmd.extend(_header_args(effective_url, channel, referer=str(referer) if referer else None))
        if not direct_media:
            cmd.extend(_cookie_args(cfg, channel))
        out_tmpl = f"{safe_stem}.%(ext)s" if safe_stem else "%(id)s.%(ext)s"
        cmd.extend(["-o", str(tmp_path / out_tmpl), effective_url])

        try:
            proc = runner(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            return AdapterResult(
                ok=False,
                adapter="ytdlp",
                content="",
                error_code=ErrorCode.TIMEOUT,
                error_message=f"yt-dlp timed out after {timeout_sec}s: {exc}",
                duration_ms=_elapsed_ms(started_at),
                meta={"url": url, "channel": channel},
            )
        except OSError as exc:
            return AdapterResult(
                ok=False,
                adapter="ytdlp",
                content="",
                error_code=ErrorCode.EXEC_ERROR,
                error_message=str(exc),
                duration_ms=_elapsed_ms(started_at),
                meta={"url": url, "channel": channel},
            )

        stderr_text = proc.stderr or ""
        stdout_text = proc.stdout or ""
        combined_output = _errors_first(f"{stderr_text}\n{stdout_text}")
        if proc.returncode != 0 and _has_auth_error(stderr_text, stdout_text):
            return AdapterResult(
                ok=False,
                adapter="ytdlp",
                content="",
                error_code=ErrorCode.AUTH_REQUIRED,
                error_message=combined_output or "yt-dlp authentication/cookies required",
                duration_ms=_elapsed_ms(started_at),
                meta={"url": url, "channel": channel, "returncode": proc.returncode},
            )

        info_files = sorted(tmp_path.glob("*.info.json"))
        sub_files = sorted([*tmp_path.glob("*.vtt"), *tmp_path.glob("*.srt")])

        if proc.returncode != 0 and not info_files and not sub_files:
            return AdapterResult(
                ok=False,
                adapter="ytdlp",
                content="",
                error_code=ErrorCode.EXEC_ERROR,
                error_message=combined_output or f"yt-dlp exited with code {proc.returncode}",
                duration_ms=_elapsed_ms(started_at),
                meta={"url": url, "channel": channel, "returncode": proc.returncode},
            )

        info: dict[str, Any] = {}
        if info_files:
            try:
                loaded = json.loads(info_files[0].read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    info = loaded
            except (OSError, json.JSONDecodeError):
                info = {}

        orig_lang = str(info.get("language") or "").strip() or None
        raw_manual = info.get("subtitles")
        manual_langs = (
            {str(k).lower() for k, v in raw_manual.items() if v}
            if isinstance(raw_manual, dict)
            else None
        )
        transcript = ""
        used_lang = ""
        lost = 0
        for sub_file in _order_sub_files(sub_files, sub_langs, original_lang=orig_lang, manual_langs=manual_langs):
            raw_sub, lost = decode_text(sub_file.read_bytes())
            parsed_text = (
                srt_to_text(raw_sub)
                if sub_file.suffix.lower() == ".srt"
                else vtt_to_text(raw_sub)
            )
            if parsed_text:
                transcript = parsed_text
                used_lang = _extract_sub_lang(sub_file)
                break

        meta: dict[str, Any] = {"url": info.get("webpage_url") or url, "channel": channel, "subtitles": bool(transcript)}
        if isinstance(info.get("duration"), (int, float)):
            meta["duration_s"] = float(info["duration"])
        if not transcript and "only available when logged in" in combined_output:
            meta["warnings"] = [f"Subtitles need a valid {channel} login cookie; log in again and re-export the cookie file"]
        if transcript and garbled_note(lost, "subtitle file"):
            meta.setdefault("warnings", []).extend(garbled_note(lost, "subtitle file"))
        if proc.returncode != 0:
            cause = (combined_output or f"exit code {proc.returncode}").splitlines()[0][:200]
            meta.setdefault("warnings", []).append(f"yt-dlp stopped early, so parts are missing: {cause}")
        if not info and not audio_only and not video_only and not direct_media:
            meta.setdefault("warnings", []).append("The video's title, date and length could not be read")
        notes: list[str] = []
        cookie_file = str(cfg.get(f"{channel.lower()}_cookies") or "")
        if cookie_file and not direct_media and not _cookie_args(cfg, channel):
            notes.append(f"Login: none, there is no cookie file at {cookie_file}; login-only subtitles or videos may be missing")
        subtitle_note = _subtitle_note(info, used_lang, manual_langs)
        if subtitle_note:
            notes.append(f"Subtitles: {subtitle_note}")
        part = re.search(r"_p(\d+)$", str(info.get("id") or ""))
        if part and not re.search(r"[?&]p=\d", url):
            part_note = f"This is only part {part[1]} of a multi-part video; fetch the other parts with ?p=N"
            notes.append(part_note)
            meta["notes"] = [part_note]
        audio_path: str | None = None
        if video:
            raw_videos = sorted(
                p for p in tmp_path.iterdir() if p.is_file() and p.suffix.lower() in _VIDEO_EXTENSIONS
            )
            if not raw_videos:
                if "max-filesize" in combined_output.lower():
                    return AdapterResult(
                        ok=False,
                        adapter="ytdlp",
                        content="",
                        error_code=ErrorCode.EXEC_ERROR,
                        error_message=(
                            f"Video exceeds --max-mb ({max_mb} MB) limit at <= {max_height}p; "
                            "use --clip START-END for a short excerpt or --asr for transcript."
                        ),
                        duration_ms=_elapsed_ms(started_at),
                        meta=meta,
                    )
            else:
                suffix_tag = ""
                if clip_bounds is not None:
                    start_s, end_s = clip_bounds
                    clipped_path = tmp_path / f"{raw_videos[0].stem}_clip.mp4"
                    clip_err = _clip_video_ffmpeg(
                        raw_videos[0],
                        clipped_path,
                        start_s,
                        end_s,
                        max_height,
                        runner=runner,
                        which=which,
                        timeout_sec=max(60, timeout_sec),
                    )
                    if clip_err:
                        return AdapterResult(
                            ok=False,
                            adapter="ytdlp",
                            content="",
                            error_code=ErrorCode.EXEC_ERROR,
                            error_message=clip_err,
                            duration_ms=_elapsed_ms(started_at),
                            meta=meta,
                        )
                    raw_videos[0].unlink(missing_ok=True)
                    suffix_tag = f"_{int(start_s)}s-{int(end_s)}s"
                    meta["clip"] = clip_raw
                candidate = sorted(
                    p for p in tmp_path.iterdir() if p.is_file() and p.suffix.lower() in _VIDEO_EXTENSIONS
                )[0]
                size_mb = round(candidate.stat().st_size / (1024 * 1024), 2)
                if candidate.stat().st_size > int(max_mb * 1024 * 1024):
                    return AdapterResult(
                        ok=False,
                        adapter="ytdlp",
                        content="",
                        error_code=ErrorCode.EXEC_ERROR,
                        error_message=(
                            f"Downloaded video ({size_mb} MB) exceeds --max-mb ({max_mb} MB); "
                            "pass a shorter --clip START-END or switch to --asr."
                        ),
                        duration_ms=_elapsed_ms(started_at),
                        meta=meta,
                    )
                video_path, video_mb = _persist_video(
                    tmp_path, opts.get("video_dir"), suffix_tag=suffix_tag
                )
                if video_path:
                    meta["video_path"] = video_path
                    meta["video_mb"] = video_mb
        elif audio:
            audio_path = _persist_audio(tmp_path, opts.get("audio_dir"))
            if audio_path:
                meta["audio_path"] = audio_path

        if not info and not transcript and "audio_path" not in meta and "video_path" not in meta:
            return AdapterResult(
                ok=False,
                adapter="ytdlp",
                content="",
                error_code=ErrorCode.EMPTY,
                error_message="yt-dlp produced no metadata, subtitles, or audio",
                duration_ms=_elapsed_ms(started_at),
                meta=meta,
            )

        markdown = _render_video_markdown(
            url, info, transcript, include_comments, audio_path=audio_path, notes=notes
        )
        return AdapterResult(
            ok=True,
            adapter="ytdlp",
            content=markdown,
            error_code=ErrorCode.OK,
            duration_ms=_elapsed_ms(started_at),
            meta=meta,
        )


def search(
    query: str,
    limit: int,
    cfg: dict[str, Any],
    runner: Any = subprocess.run,
    which: Any = shutil.which,
    **opts: Any,
) -> AdapterResult:
    """Search YouTube, or list a playlist/channel when `query` is its URL, via yt-dlp's flat JSON dump."""
    del opts
    started_at = time.monotonic()
    binary = str(cfg.get("binary", "yt-dlp"))
    resolved = which(binary)
    if not resolved:
        return AdapterResult(
            ok=False,
            adapter="ytdlp",
            content="",
            error_code=ErrorCode.NOT_INSTALLED,
            error_message=f"{binary} executable not found on PATH",
            duration_ms=_elapsed_ms(started_at),
        )

    timeout_sec = int(cfg.get("timeout_sec", 120))
    count = max(1, int(limit))
    is_list = bool(_LIST_URL_RE.match(query))
    cmd = [resolved, "--dump-json", "--flat-playlist"]
    cmd += ["--playlist-end", str(count), query] if is_list else [f"ytsearch{count}:{query}"]

    try:
        proc = runner(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return AdapterResult(
            ok=False,
            adapter="ytdlp",
            content="",
            error_code=ErrorCode.TIMEOUT,
            error_message=f"yt-dlp search timed out after {timeout_sec}s: {exc}",
            duration_ms=_elapsed_ms(started_at),
        )
    except OSError as exc:
        return AdapterResult(
            ok=False,
            adapter="ytdlp",
            content="",
            error_code=ErrorCode.EXEC_ERROR,
            error_message=str(exc),
            duration_ms=_elapsed_ms(started_at),
        )

    stderr_text = proc.stderr or ""
    stdout_text = proc.stdout or ""
    combined_output = f"{stderr_text}\n{stdout_text}".strip()
    if proc.returncode != 0:
        code = ErrorCode.AUTH_REQUIRED if _has_auth_error(stderr_text, stdout_text) else ErrorCode.EXEC_ERROR
        return AdapterResult(
            ok=False,
            adapter="ytdlp",
            content="",
            error_code=code,
            error_message=combined_output or f"yt-dlp exited with code {proc.returncode}",
            duration_ms=_elapsed_ms(started_at),
        )

    broken = 0
    items: list[dict[str, Any]] = []
    for line in (proc.stdout or "").splitlines():
        raw = line.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            broken += 1
            continue
        if isinstance(obj, dict):
            items.append(obj)

    if not items:
        return AdapterResult(
            ok=False,
            adapter="ytdlp",
            content="",
            error_code=ErrorCode.EXEC_ERROR if broken else ErrorCode.EMPTY,
            error_message=(
                f"yt-dlp did not return valid JSON (cut off, or a notice instead of data): {stdout_text[:200]}"
                if broken else f"No videos found for query: {query}"
            ),
            duration_ms=_elapsed_ms(started_at),
            meta={"query": query, "count": 0},
        )

    lines = [f"# YouTube Search: {query}", ""]
    if is_list:
        names = {str(item.get("playlist_title") or query) for item in items}
        more = f" (first {count} only)" if len(items) >= count else ""
        lines = [
            f"# YouTube list: {names.pop() if len(names) == 1 else query}",
            "",
            f"> This is a list of {len(items[:count])} videos, not one video{more}.",
            "",
        ]
    for idx, item in enumerate(items[:count], start=1):
        title = item.get("title") or "Untitled"
        channel_name = item.get("channel") or item.get("uploader") or "N/A"
        duration = _format_duration(item.get("duration_string") or item.get("duration"))
        views = item.get("view_count") if item.get("view_count") is not None else "N/A"
        vid = item.get("id")
        item_url = (
            item.get("webpage_url")
            or item.get("url")
            or (f"https://www.youtube.com/watch?v={vid}" if vid else "")
        )
        lines.append(f"{idx}. **{title}** ({channel_name}, {duration}, {views} views)")
        if item_url:
            lines.append(f"   {item_url}")

    return AdapterResult(
        ok=True,
        adapter="ytdlp",
        content="\n".join(lines).strip(),
        error_code=ErrorCode.OK,
        duration_ms=_elapsed_ms(started_at),
        meta={
            "query": query,
            "count": len(items[:count]),
            **({"warnings": [f"{broken} results could not be read and are missing"]} if broken else {}),
        },
    )
