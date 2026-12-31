#!/opt/homebrew/bin/python3
"""CLI entrypoint for the policy-driven gather router."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

WORKSPACE_ROOT = Path(__file__).resolve().parents[2]
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))

from tools.gather import asr as asr_mod
from tools.gather.adapters import github_api, opencli_adapter, scrapling_cli
from tools.gather.config import DEFAULT_POLICY_PATH, load_policy
from tools.gather.guard import RateGuard
from tools.gather.router import GatherRouter, build_default_registry
from tools.gather.storage import (
    VALID_PRUNE_SCOPES,
    make_task_id,
    prune_storage,
    sanitize_task_id,
)
from tools.gather.telemetry import (
    append_feedback,
    build_task_trace,
    format_review_md,
    format_trace_list_md,
    format_trace_md,
    list_task_traces,
    load_task_trace,
    merge_agent_notes,
    save_task_trace,
    summarize_review,
)

DEFAULT_DATA_DIR = WORKSPACE_ROOT / "data" / "gather"


def _emit_json(payload: dict[str, Any]) -> None:
    sys.stdout.write(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    )


def _emit_exec_error(message: str) -> int:
    print(message, file=sys.stderr)
    _emit_json(
        {
            "ok": False,
            "error": {"code": "EXEC_ERROR", "message": message},
        }
    )
    return 1


def _check_binary(binary: str) -> str | None:
    return shutil.which(binary)


_WEBKIT_EPOCH_OFFSET_SEC = 11_644_473_600.0


def _normalize_cookie_expiry(raw_exp: int) -> float:
    """Convert Unix s / ms or 17-digit Chromium WebKit microsecond timestamps to Unix seconds."""
    if raw_exp >= 10_000_000_000_000_000:
        return raw_exp / 1_000_000.0 - _WEBKIT_EPOCH_OFFSET_SEC
    if raw_exp >= 10_000_000_000_000:
        return raw_exp / 1_000_000.0
    if raw_exp >= 10_000_000_000:
        return raw_exp / 1_000.0
    return float(raw_exp)


def _inspect_cookie_file(path: Path, now: float | None = None, *, login_cookie: str = "") -> dict[str, Any]:
    """Inspect Netscape cookie file existence, mode, and expiry timestamps without reading values."""
    cur_now = time.time() if now is None else float(now)
    if not path.is_file() or path.stat().st_size == 0:
        return {"exists": False}
    mode_bits = stat.S_IMODE(path.stat().st_mode)
    valid = 0
    expired = 0
    session = 0
    login_valid = False
    earliest_valid: float | None = None
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line or (line.startswith("#") and not line.startswith("#HttpOnly_")):
                    continue
                parts = line.split("\t")
                if len(parts) < 7:
                    continue
                try:
                    raw_exp = int(parts[4])
                except ValueError:
                    continue
                exp_sec = _normalize_cookie_expiry(raw_exp)
                if parts[5] == login_cookie and (raw_exp == 0 or exp_sec > cur_now):
                    login_valid = True
                if raw_exp == 0:
                    session += 1
                    continue
                if exp_sec > cur_now:
                    valid += 1
                    if earliest_valid is None or exp_sec < earliest_valid:
                        earliest_valid = exp_sec
                else:
                    expired += 1
    except OSError:
        return {"exists": False}
    info: dict[str, Any] = {
        "exists": True,
        "mode": f"0{mode_bits:o}",
        "world_or_group_readable": bool(mode_bits & 0o077),
        "valid_cookies": valid,
        "expired_cookies": expired,
        "session_cookies": session,
        "login_valid": login_valid,
    }
    if earliest_valid is not None:
        try:
            info["earliest_expiry"] = datetime.fromtimestamp(earliest_valid, tz=timezone.utc).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            pass
    return info


def _probe_opencli_daemon(bin_path: str, configured_profile: str, runner: Any = subprocess.run) -> dict[str, Any]:
    try:
        proc = runner(
            [bin_path, "doctor"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ready": False, "error": str(exc)}
    stdout = (proc.stdout or "").strip()
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError:
        return {"ready": False, "error": (proc.stderr or stdout or f"exit {proc.returncode}")[:200]}
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return {"ready": False, "error": "Unexpected opencli doctor JSON"}
    profiles = data.get("profiles") if isinstance(data.get("profiles"), list) else []
    has_default = any(isinstance(p, dict) and p.get("default") is True for p in profiles)
    if not has_default and profiles:
        try:
            p_list = runner(
                [bin_path, "profile", "list"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            list_data = (json.loads(p_list.stdout or "{}") or {}).get("data") or {}
            listed = list_data.get("profiles") if isinstance(list_data.get("profiles"), list) else []
            has_default = any(isinstance(p, dict) and p.get("default") is True for p in listed)
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
            pass
    daemon_running = bool(data.get("daemonRunning"))
    ext_connected = bool(data.get("extensionConnected"))
    conn_ok = bool((data.get("connectivity") or {}).get("ok"))
    return {
        "ready": daemon_running and ext_connected and conn_ok,
        "daemon_running": daemon_running,
        "extension_connected": ext_connected,
        "connectivity_ok": conn_ok,
        "profile_count": len(profiles),
        "pinned_profile": bool(configured_profile.strip() or has_default),
        "configured_profile": configured_profile.strip() or None,
    }


def _probe_site_logins(
    bin_path: str, profile: str, runner: Any = subprocess.run, skip: set[str] | None = None
) -> dict[str, bool | None]:
    """Ask every platform who is logged in; None means the question failed or was not asked (`skip`)."""
    logins: dict[str, bool | None] = {}
    for site in sorted(set(opencli_adapter.CHANNEL_TO_SITE.values())):
        if site in (skip or set()):
            logins[site] = None
            continue
        cmd = [bin_path, *(["--profile", profile] if profile else []), site, "whoami"]
        try:
            proc = runner(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, check=False)
            if proc.returncode == 77 or "AUTH_REQUIRED" in f"{proc.stdout}\n{proc.stderr}":  # 77: OpenCLI's "no permission"
                state = False
            else:
                state = (json.loads(proc.stdout or "").get("data") or {}).get("logged_in")
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, AttributeError):
            state = None
        logins[site] = state if isinstance(state, bool) else None
    return logins


def _probe_bsk_daemon(bin_path: str, runner: Any = subprocess.run) -> dict[str, Any]:
    try:
        proc = runner(
            [bin_path, "doctor"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ready": False, "optional": True, "error": str(exc)}
    lines = (proc.stdout or "").splitlines()
    daemon_ok = any(ln.lstrip().startswith("ok") and "daemon running" in ln for ln in lines)
    ext_ok = any(ln.lstrip().startswith("ok") and "extension connected" in ln for ln in lines)
    return {
        "ready": daemon_ok and ext_ok,
        "optional": True,
        "daemon_running": daemon_ok,
        "extension_connected": ext_ok,
    }


def _cmd_doctor(
    policy: dict[str, Any], *, fast: bool = False, runner: Any = subprocess.run, cooling: set[str] | None = None
) -> dict[str, Any]:
    adapters = policy.get("adapters", {})
    ytdlp_cfg = adapters.get("ytdlp", {})
    scrapling_cfg = adapters.get("scrapling", {})
    opencli_cfg = adapters.get("opencli", {})
    firecrawl_cfg = adapters.get("firecrawl_cli", {})
    douyin_cfg = adapters.get("douyin_dl", {})
    bsk_cfg = adapters.get("bsk", {})

    yt_cookies_raw = str(ytdlp_cfg.get("youtube_cookies") or "~/tools/yt_cookies.txt")
    bili_cookies_raw = str(
        ytdlp_cfg.get("bilibili_cookies") or "~/tools/bili_cookies.txt"
    )

    binary_specs: list[tuple[str, str | None, str]] = [
        ("python3", _check_binary("python3"), "brew install python"),
        (
            "yt-dlp",
            _check_binary(str(ytdlp_cfg.get("binary") or "yt-dlp")),
            "brew install yt-dlp",
        ),
        ("ffmpeg", _check_binary("ffmpeg"), "brew install ffmpeg"),
        ("ffprobe", _check_binary("ffprobe"), "brew install ffmpeg"),
        (
            "scrapling",
            _check_binary(scrapling_cli.resolve_python(scrapling_cfg) or ""),
            (
                "uv venv --python 3.12 ~/.local/share/scrapling-venv && "
                "uv pip install --python ~/.local/share/scrapling-venv/bin/python 'scrapling[all]>=0.5.2' && "
                "~/.local/share/scrapling-venv/bin/scrapling install --force && "
                "ln -sf ~/.local/share/scrapling-venv/bin/scrapling ~/.local/bin/scrapling"
            ),
        ),
        (
            "opencli",
            _check_binary(str(opencli_cfg.get("binary") or "opencli")),
            "npm install -g @jackwener/opencli@2.1.0  # 2.2.0 fails most X and Bilibili searches",
        ),
        (
            "npx",
            _check_binary(str(firecrawl_cfg.get("binary") or "npx")),
            "brew install node",
        ),
        (
            "douyin-dl",
            _check_binary(str(douyin_cfg.get("binary") or "douyin-dl")),
            "Install douyin-dl CLI onto PATH (optional for Douyin)",
        ),
        (
            "bsk",
            _check_binary(str(bsk_cfg.get("binary") or "bsk")),
            (
                "Optional (passive handoff works without it): "
                "curl -fsSL https://raw.githubusercontent.com/Tencent/BrowserSkill/main/install.sh | sh "
                "(https://github.com/Tencent/BrowserSkill; Chrome extension also required)"
            ),
        ),
    ]

    checks: dict[str, dict[str, Any]] = {}
    for name, resolved, hint in binary_specs:
        checks[name] = {
            "ready": bool(resolved),
            "path": resolved,
            "install_hint": hint,
        }

    file_specs: list[tuple[str, str, str, str]] = [
        (
            "~/tools/yt_cookies.txt",
            yt_cookies_raw,
            "Export YouTube browser cookies to ~/tools/yt_cookies.txt",
            "LOGIN_INFO",
        ),
        (
            "~/tools/bili_cookies.txt",
            bili_cookies_raw,
            "Export Bilibili browser cookies to ~/tools/bili_cookies.txt",
            "SESSDATA",
        ),
    ]
    warnings: list[str] = []
    for name, raw_path, hint, login_cookie in file_specs:
        expanded = Path(raw_path).expanduser()
        meta = _inspect_cookie_file(expanded, login_cookie=login_cookie)
        exists = bool(meta.get("exists"))
        valid = int(meta.get("valid_cookies") or 0)
        expired = int(meta.get("expired_cookies") or 0)
        session = int(meta.get("session_cookies") or 0)
        ready = exists and bool(meta["login_valid"])
        entry: dict[str, Any] = {
            "ready": ready,
            "path": str(expanded) if exists else None,
            "install_hint": hint,
        }
        if exists:
            entry["mode"] = meta["mode"]
            entry["valid_cookies"] = valid
            entry["expired_cookies"] = expired
            entry["session_cookies"] = session
            if "earliest_expiry" in meta:
                entry["earliest_expiry"] = meta["earliest_expiry"]
            if not ready:
                warnings.append(f"{name}: login cookie {login_cookie} is missing or expired; log in again and re-export")
            if meta.get("world_or_group_readable"):
                warnings.append(f"{name}: permissions {meta['mode']} too open; run `chmod 600 {name}`")
        checks[name] = entry

    gh_token, gh_var = github_api.resolve_token()
    fc_ready = bool(os.environ.get("FIRECRAWL_API_KEY", "").strip())
    credentials = {
        "github": {
            "ready": bool(gh_token),
            "env_var": gh_var,
            "accepted_vars": list(github_api.TOKEN_ENV_VARS),
            "hint": "Export GITHUB_TOKEN or GITHUB_PERSONAL_ACCESS_TOKEN for authenticated GitHub API quotas",
        },
        "firecrawl": {
            "ready": fc_ready,
            "env_var": "FIRECRAWL_API_KEY",
            "optional": True,
            "hint": "Export FIRECRAWL_API_KEY (optional fallback for heavily protected web pages)",
        },
        "pexels": {
            "ready": bool(os.environ.get("PEXELS_API_KEY", "").strip()),
            "env_var": "PEXELS_API_KEY",
            "optional": True,
            "hint": "Export PEXELS_API_KEY (optional stock photo/video search; wikimedia/nasa/internet_archive need no key)",
        },
    }
    if not gh_token:
        warnings.append(
            "GitHub API token not set (checked GITHUB_TOKEN, GITHUB_PERSONAL_ACCESS_TOKEN, GH_TOKEN); "
            "requests will degrade to unauthenticated rate limits"
        )

    daemons: dict[str, Any] = {}
    opencli_ok = True
    if not fast:
        opencli_bin = checks["opencli"]["path"]
        if opencli_bin:
            oc_profile = str(opencli_cfg.get("profile") or "").strip()
            oc_status = _probe_opencli_daemon(opencli_bin, oc_profile, runner=runner)
            daemons["opencli"] = oc_status
            opencli_ok = bool(oc_status.get("ready"))
            if not opencli_ok:
                warnings.append(
                    "opencli browser bridge is not connected; keep the dedicated Chrome profile open and verify with `opencli doctor`"
                )
            elif not oc_status.get("pinned_profile"):
                warnings.append(
                    "opencli default profile is not pinned; run `opencli profile use <alias>` or set `[adapters.opencli].profile`"
                )
            if opencli_ok:
                resting = {opencli_adapter.CHANNEL_TO_SITE.get(channel, channel) for channel in cooling or ()}
                oc_status["logins"] = _probe_site_logins(opencli_bin, oc_profile, runner=runner, skip=resting)
                for site, state in oc_status["logins"].items():
                    if state is False:
                        warnings.append(f"{site}: not logged in; log in inside the dedicated Chrome profile")
                    elif site in resting:
                        warnings.append(f"{site}: in cooldown, so its login was not checked")
                    elif state is None:
                        warnings.append(f"{site}: login could not be checked; try `opencli {site} whoami`")
                opencli_ok = all(oc_status["logins"].values())
        bsk_bin = checks["bsk"]["path"]
        if bsk_bin:
            bsk_status = _probe_bsk_daemon(bsk_bin, runner=runner)
            daemons["bsk"] = bsk_status
            if not bsk_status.get("ready"):
                warnings.append("bsk (optional) browser bridge is not connected; check `bsk doctor`")

    else:
        warnings.append("--fast: browser bridge and platform logins were not checked")

    asr_status = asr_mod.provider_status()
    if not asr_status["qwen"]["ready"]:
        warnings.append("Default ASR provider key DASHSCOPE_API_KEY is not set")

    ready_count = sum(1 for item in checks.values() if item["ready"])
    overall_ok = ready_count == len(checks) and bool(gh_token) and opencli_ok
    return {
        "ok": overall_ok,
        "checks": checks,
        "credentials": credentials,
        "daemons": daemons,
        "asr": asr_status,
        "warnings": warnings,
        "summary": {"ready": ready_count, "total": len(checks), "warnings": len(warnings)},
    }


def _cmd_presets(policy: dict[str, Any]) -> dict[str, Any]:
    presets = policy.get("presets", {})
    core_channels: list[str] = []
    default_preset = presets.get("default")
    if isinstance(default_preset, dict) and isinstance(default_preset.get("core"), list):
        core_channels = list(default_preset["core"])
    else:
        for preset in presets.values():
            if isinstance(preset, dict) and isinstance(preset.get("core"), list):
                core_channels = list(preset["core"])
                break
    return {
        "ok": True,
        "core_channels": core_channels,
        "presets": presets,
        "channels": sorted(policy.get("channels", {}).keys()),
    }


def _build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--policy",
        type=Path,
        default=argparse.SUPPRESS,
        help="Path to routing.toml",
    )
    common.add_argument(
        "--data-dir",
        type=Path,
        default=argparse.SUPPRESS,
        help="Directory for state.sqlite, runs.jsonl, feedback.jsonl, and outputs",
    )
    common.add_argument(
        "--task",
        default=argparse.SUPPRESS,
        help="Optional task trace ID grouping related gather calls (fallback: GATHER_TASK_ID env var)",
    )

    parser = argparse.ArgumentParser(
        prog="gather",
        description="Policy-driven multi-channel research gather CLI",
        parents=[common],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_fetch = sub.add_parser("fetch", parents=[common], help="Fetch a single URL")
    p_fetch.add_argument("url", help="Target URL to fetch")
    p_fetch.add_argument("--channel", default=None, help="Explicit channel override")
    p_fetch.add_argument("--via", default=None, help="Force a specific adapter")
    p_fetch.add_argument(
        "--include",
        choices=["comments"],
        default=None,
        help="Include optional sections (e.g. comments)",
    )
    p_fetch.add_argument(
        "--images",
        action="store_true",
        help="Save the pictures of a Xiaohongshu note and list the files",
    )
    p_fetch.add_argument(
        "--audio",
        action="store_true",
        help="Download audio (yt-dlp; supports bili/yt/x/xhs/douyin)",
    )
    p_fetch.add_argument(
        "--video",
        action="store_true",
        help="Download low-res video (<=max-height, <=max-mb) for direct multimodal inspection",
    )
    p_fetch.add_argument(
        "--max-height",
        type=int,
        default=None,
        help="Maximum video vertical resolution in pixels (default from routing.toml, fallback 480)",
    )
    p_fetch.add_argument(
        "--max-mb",
        type=float,
        default=None,
        help="Maximum video file size in MB (default from routing.toml, fallback 50)",
    )
    p_fetch.add_argument(
        "--clip",
        default=None,
        help="Trim downloaded video to START-END (e.g. 00:30-01:45); implies --video",
    )
    p_fetch.add_argument(
        "--force-video",
        action="store_true",
        help="Override medium_max_sec duration guard when downloading full video without --clip",
    )
    p_fetch.add_argument(
        "--asr",
        nargs="?",
        const=asr_mod.DEFAULT_PROVIDER,
        choices=list(asr_mod.VALID_PROVIDERS),
        default=None,
        help="Transcribe audio if subtitles are absent (default: qwen)",
    )
    p_fetch.add_argument(
        "--force-asr",
        action="store_true",
        help="Run ASR even when platform subtitles are already present",
    )
    p_fetch.add_argument(
        "--diarize",
        action="store_true",
        help="Enable speaker diarization (scribe / gemini)",
    )
    p_fetch.add_argument(
        "--cleanup-audio",
        action="store_true",
        help="Delete downloaded audio file after successful ASR transcription",
    )
    p_fetch.add_argument(
        "--no-fallback",
        action="store_true",
        help="Try only the first adapter in the chain",
    )
    p_fetch.add_argument("--out", type=Path, default=None, help="Explicit output file path")

    p_search = sub.add_parser("search", parents=[common], help="Search within a channel")
    p_search.add_argument("channel", help="Channel name (e.g. x, github, douyin, arxiv, openalex, media)")
    p_search.add_argument("query", help="Search query string")
    p_search.add_argument("--limit", type=int, default=10, help="Maximum result count")
    p_search.add_argument("--via", default=None, help="Force a specific adapter")
    p_search.add_argument(
        "--media-type",
        choices=["all", "image", "video"],
        default="all",
        help="Media type filter for open-license media search (default: all)",
    )
    p_search.add_argument(
        "--allow-noncommercial",
        action="store_true",
        help="Include CC-NC items in open-license media search (default excludes NC)",
    )
    p_search.add_argument("--out", type=Path, default=None, help="Explicit output file path")

    p_asset = sub.add_parser(
        "asset",
        parents=[common],
        help="Download a verified open-license media asset with sidecar .meta.json provenance",
    )
    p_asset.add_argument("url", help="Direct file URL to download")
    p_asset.add_argument("--source", required=True, help="Catalog or publisher (e.g. wikimedia, nasa, internet_archive, pexels, official)")
    p_asset.add_argument("--license", dest="license_label", required=True, help="Verified license label (e.g. 'CC0', 'Public Domain', 'CC BY 4.0')")
    p_asset.add_argument("--author", default="", help="Creator / attribution name")
    p_asset.add_argument("--source-page", default="", help="Origin HTML page URL for attribution")
    p_asset.add_argument(
        "--reference-only",
        action="store_true",
        help="Allow saving non-open/private-creator media strictly under data/gather/media/reference/ (do not publish)",
    )
    p_asset.add_argument("--max-mb", type=float, default=None, help="Maximum file size in MB (default: 50)")
    p_asset.add_argument("--out", type=Path, default=None, help="Explicit destination file path")

    p_tr = sub.add_parser(
        "transcribe",
        parents=[common],
        help="Transcribe a local audio/video file via ASR",
    )
    p_tr.add_argument("audio_path", type=Path, help="Path to local audio/video file")
    p_tr.add_argument(
        "--asr",
        choices=list(asr_mod.VALID_PROVIDERS),
        default=asr_mod.DEFAULT_PROVIDER,
        help="ASR provider (default: qwen)",
    )
    p_tr.add_argument(
        "--diarize",
        action="store_true",
        help="Enable speaker diarization (scribe / gemini)",
    )
    p_tr.add_argument(
        "--cleanup-audio",
        action="store_true",
        help="Delete source audio file after successful ASR transcription",
    )
    p_tr.add_argument("--out", type=Path, default=None, help="Explicit output file path")

    p_doc = sub.add_parser(
        "doctor",
        parents=[common],
        help="Check required binaries, credentials, cookie expiry, and browser bridges",
    )
    p_doc.add_argument(
        "--fast",
        action="store_true",
        help="Skip live opencli/bsk daemon probe subprocesses",
    )

    p_cd = sub.add_parser("cooldown", parents=[common], help="Inspect or clear channel cooldowns")
    cd_group = p_cd.add_mutually_exclusive_group()
    cd_group.add_argument("--status", action="store_true", help="Show active cooldowns")
    cd_group.add_argument("--clear", metavar="CHANNEL", default=None, help="Clear cooldown for channel")

    p_fb = sub.add_parser("feedback", parents=[common], help="Record qualitative run feedback")
    p_fb.add_argument("run_id", nargs="?", default=None, help="Optional run_id")
    p_fb.add_argument("--channel", required=True, help="Channel name")
    p_fb.add_argument("--adapter", default=None, help="Adapter name")
    p_fb.add_argument(
        "--rating",
        required=True,
        choices=["good", "bad", "blocked"],
        help="Qualitative outcome rating",
    )
    p_fb.add_argument("--note", required=True, help="Feedback note")

    p_rev = sub.add_parser("review", parents=[common], help="Summarize telemetry and feedback")
    p_rev.add_argument("--days", type=int, default=14, help="Lookback window in days")
    p_rev.add_argument(
        "--format",
        choices=["md", "json"],
        default="json",
        help="Output format (md or json)",
    )
    p_rev.add_argument(
        "--no-mark",
        action="store_true",
        help="Do not reset the automatic review reminder counter/streaks",
    )

    p_prune = sub.add_parser(
        "prune",
        parents=[common],
        help="Remove cached audio/output files older than N days",
    )
    p_prune.add_argument(
        "--days",
        type=float,
        default=7,
        help="Delete files older than N days (0 removes all; default: 7)",
    )
    p_prune.add_argument(
        "--scope",
        choices=list(VALID_PRUNE_SCOPES),
        default="audio",
        help="Which cache directory to prune (default: audio)",
    )
    p_prune.add_argument(
        "--dry-run",
        action="store_true",
        help="Report files that would be removed without deleting them",
    )

    sub.add_parser("presets", parents=[common], help="List channel presets from routing.toml")

    p_trace = sub.add_parser("trace", parents=[common], help="Create, finish, inspect, or list compact task traces")
    trace_sub = p_trace.add_subparsers(dest="trace_cmd", required=True)

    pt_start = trace_sub.add_parser("start", parents=[common], help="Generate a new sortable task_id")
    pt_start.add_argument("slug", nargs="?", default="", help="Optional short ASCII slug hint (e.g. agent-sandbox)")

    pt_finish = trace_sub.add_parser(
        "finish",
        parents=[common],
        help="Aggregate runs for task_id with compact agent reflection notes and save to data/gather/traces/",
    )
    pt_finish.add_argument("task_id", nargs="?", default=None, help="Task ID (fallback: --task or GATHER_TASK_ID)")
    pt_finish.add_argument("--topic", default=None, help="Short task goal/topic (<=120 chars)")
    pt_finish.add_argument("--preset", default=None, help="Preset used (e.g. tech-research, video-material)")
    pt_finish.add_argument(
        "--skip",
        action="append",
        default=[],
        metavar="CH=REASON",
        help="Skipped channel and short reason (repeatable, e.g. --skip douyin='pure-EN academic')",
    )
    pt_finish.add_argument("--host-search", type=int, default=None, help="Count of host built-in web searches")
    pt_finish.add_argument("--videos-viewed", type=int, default=None, help="Count of downloaded videos inspected via read_file")
    pt_finish.add_argument("--adopted", type=int, default=None, help="Count of gathered items actually cited/used")
    pt_finish.add_argument(
        "--pivot",
        action="append",
        default=[],
        metavar="NOTE",
        help="Short query/strategy pivot note worth reusing (repeatable, max 8)",
    )
    pt_finish.add_argument("--lesson", default=None, help="One concise actionable takeaway for self-iteration")

    pt_show = trace_sub.add_parser("show", parents=[common], help="Show a saved (or live unsaved) task trace")
    pt_show.add_argument("task_id", nargs="?", default=None, help="Task ID (fallback: --task or GATHER_TASK_ID)")
    pt_show.add_argument("--format", choices=["json", "md"], default="json", help="Output format")
    pt_show.add_argument("--live", action="store_true", help="Recompute from runs.jsonl instead of reading cached file")

    pt_list = trace_sub.add_parser("list", parents=[common], help="List recent saved task traces")
    pt_list.add_argument("--limit", type=int, default=20, help="Maximum traces to show (default: 20)")
    pt_list.add_argument("--format", choices=["json", "md"], default="json", help="Output format")

    return parser


def _resolve_task_id(args: argparse.Namespace, positional: str | None = None) -> str | None:
    if positional is not None and str(positional).strip():
        return sanitize_task_id(positional, strict=True)
    if hasattr(args, "task"):
        raw = getattr(args, "task")
        return sanitize_task_id(raw, strict=bool(str(raw or "").strip()))
    return sanitize_task_id(os.environ.get("GATHER_TASK_ID"), strict=False)


def _parse_skip_entries(raw_items: list[str]) -> dict[str, str]:
    skipped: dict[str, str] = {}
    for raw in raw_items:
        if "=" not in raw:
            raise ValueError(f"Invalid --skip value '{raw}' (expected CH=REASON)")
        ch, reason = raw.split("=", 1)
        ch_clean = ch.strip().lower()
        reason_clean = reason.strip()
        if not ch_clean or not reason_clean:
            raise ValueError(f"Invalid --skip value '{raw}' (both channel and reason are required)")
        skipped[ch_clean] = reason_clean
    return skipped


def _handle_trace_cmd(args: argparse.Namespace, data_dir: Path) -> int:
    tcmd = args.trace_cmd
    traces_dir = data_dir / "traces"
    if tcmd == "start":
        tid = make_task_id(args.slug)
        lessons = [row["lesson"] for row in list_task_traces(traces_dir, limit=5) if row.get("lesson")]
        _emit_json({"ok": True, "task_id": tid, "env": f"GATHER_TASK_ID={tid}", "recent_lessons": lessons})
        return 0
    if tcmd == "list":
        if args.limit <= 0:
            return _emit_exec_error("--limit must be > 0")
        rows = list_task_traces(traces_dir, limit=args.limit)
        if args.format == "md":
            sys.stdout.write(format_trace_list_md(rows))
        else:
            _emit_json({"ok": True, "count": len(rows), "traces": rows})
        return 0
    try:
        tid = _resolve_task_id(args, getattr(args, "task_id", None))
    except ValueError as exc:
        return _emit_exec_error(str(exc))
    if not tid:
        return _emit_exec_error("Missing task_id (pass positional task_id, --task, or set GATHER_TASK_ID)")
    if tcmd == "show":
        saved = None if args.live else load_task_trace(traces_dir, tid)
        if saved is not None:
            trace = saved
            is_saved = True
        else:
            existing = load_task_trace(traces_dir, tid) or {}
            trace = build_task_trace(
                tid,
                data_dir / "runs.jsonl",
                data_dir / "feedback.jsonl",
                topic=existing.get("topic"),
                preset=existing.get("preset"),
                agent_notes=existing.get("agent"),
            )
            is_saved = False
        if args.format == "md":
            sys.stdout.write(format_trace_md(trace))
        else:
            _emit_json({"ok": True, "saved": is_saved, "trace": trace})
        return 0
    # tcmd == "finish"
    for flag, val in (
        ("--host-search", args.host_search),
        ("--videos-viewed", args.videos_viewed),
        ("--adopted", args.adopted),
    ):
        if val is not None and val < 0:
            return _emit_exec_error(f"{flag} must be >= 0")
    try:
        skipped = _parse_skip_entries(list(args.skip or []))
        existing = load_task_trace(traces_dir, tid) or {}
        updates: dict[str, Any] = {}
        if skipped:
            updates["skipped"] = skipped
        if args.host_search is not None:
            updates["host_search"] = args.host_search
        if args.videos_viewed is not None:
            updates["videos_viewed"] = args.videos_viewed
        if args.adopted is not None:
            updates["adopted"] = args.adopted
        if args.pivot:
            updates["query_pivots"] = list(args.pivot)
        if args.lesson is not None:
            updates["lesson"] = args.lesson
        merged_agent = merge_agent_notes(existing.get("agent"), updates)
        trace = build_task_trace(
            tid,
            data_dir / "runs.jsonl",
            data_dir / "feedback.jsonl",
            topic=args.topic if args.topic is not None else existing.get("topic"),
            preset=args.preset if args.preset is not None else existing.get("preset"),
            agent_notes=merged_agent,
        )
        saved_path = save_task_trace(traces_dir, trace)
    except Exception as exc:
        return _emit_exec_error(f"Failed to save task trace: {exc}")
    _emit_json({"ok": True, "trace_path": str(saved_path), "trace": trace})
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    policy_path = getattr(args, "policy", DEFAULT_POLICY_PATH)
    data_dir = getattr(args, "data_dir", DEFAULT_DATA_DIR)

    try:
        policy = load_policy(policy_path)
    except Exception as exc:
        return _emit_exec_error(f"Failed to load policy: {exc}")

    cmd = args.command
    if cmd == "trace":
        return _handle_trace_cmd(args, data_dir)

    try:
        task_id = _resolve_task_id(args)
    except ValueError as exc:
        return _emit_exec_error(str(exc))

    if cmd == "doctor":
        state_db = data_dir / "state.sqlite"
        cooling = set(RateGuard(state_db).cooldown_status()) if state_db.is_file() else set()
        doc = _cmd_doctor(policy, fast=bool(args.fast), cooling=cooling)
        _emit_json(doc)
        return 0 if doc.get("ok") else 1

    if cmd == "presets":
        _emit_json(_cmd_presets(policy))
        return 0

    if cmd == "prune":
        if args.days < 0:
            return _emit_exec_error("--days must be >= 0")
        try:
            result = prune_storage(
                data_dir,
                days=args.days,
                scope=args.scope,
                dry_run=args.dry_run,
            )
        except Exception as exc:
            return _emit_exec_error(f"Failed to prune cache: {exc}")
        _emit_json({"ok": True, **result})
        return 0

    if cmd == "review":
        try:
            summary = summarize_review(
                data_dir / "runs.jsonl",
                data_dir / "feedback.jsonl",
                days=args.days,
                traces_dir=data_dir / "traces",
            )
            if args.format == "md":
                sys.stdout.write(format_review_md(summary))
            else:
                _emit_json({"ok": True, **summary})
            if not args.no_mark:
                try:
                    RateGuard(data_dir / "state.sqlite").reset_review_watermark()
                except Exception:
                    pass
        except Exception as exc:
            return _emit_exec_error(f"Failed to summarize review: {exc}")
        return 0

    if cmd == "feedback":
        record = {
            "run_id": args.run_id,
            "channel": args.channel,
            "adapter": args.adapter,
            "rating": args.rating,
            "note": args.note,
            "ts": time.time(),
        }
        if task_id:
            record["task_id"] = task_id
        try:
            append_feedback(data_dir / "feedback.jsonl", record)
        except Exception as exc:
            return _emit_exec_error(f"Failed to record feedback: {exc}")
        _emit_json({"ok": True, "recorded": record})
        return 0

    try:
        guard = RateGuard(data_dir / "state.sqlite")
    except Exception as exc:
        return _emit_exec_error(f"Failed to initialize state database: {exc}")

    if cmd == "cooldown":
        if args.clear is not None:
            cleared = guard.clear_cooldown(args.clear)
            _emit_json(
                {
                    "ok": True,
                    "action": "clear",
                    "channel": args.clear,
                    "cleared": cleared,
                    "cooldowns": guard.cooldown_status(),
                }
            )
        else:
            _emit_json(
                {
                    "ok": True,
                    "action": "status",
                    "cooldowns": guard.cooldown_status(),
                }
            )
        return 0

    if getattr(args, "diarize", False) and args.asr not in ("scribe", "gemini"):
        return _emit_exec_error("--diarize needs --asr scribe or --asr gemini; the default provider has no speaker labels")

    if cmd == "fetch":  # an option that would do nothing is a mistake in the call, not something to skip quietly
        for flag, needed, given in (
            ("--force-asr", "--asr", args.asr),
            ("--cleanup-audio", "--asr", args.asr),
            ("--force-video", "--video", args.video or args.clip),
            ("--max-height", "--video", args.video or args.clip),
            ("--max-mb", "--video", args.video or args.clip),
        ):
            if getattr(args, flag[2:].replace("-", "_")) and not given:
                return _emit_exec_error(f"{flag} does nothing without {needed}")

    if getattr(args, "out", None):  # find out now, not after the work is done and paid for
        args.out = out = args.out.expanduser()
        place = next(p for p in (out, *out.absolute().parents) if p.exists())
        if out.is_dir() or (place != out and not place.is_dir()) or not os.access(place, os.W_OK):
            return _emit_exec_error(f"--out {out} cannot be written")

    if cmd == "search" and (args.media_type != "all" or args.allow_noncommercial):
        channel_cfg = policy.get("channels", {}).get(args.channel, {})
        if not {"wikimedia", "nasa", "internet_archive", "pexels"} & set([args.via] if args.via else channel_cfg.get("search_chain", [])):
            return _emit_exec_error("--media-type and --allow-noncommercial only work with `gather search media`")

    router = GatherRouter(
        policy=policy,
        guard=guard,
        registry=build_default_registry(),
        data_dir=data_dir,
        task_id=task_id,
    )

    if cmd == "fetch":
        envelope = router.run_fetch(
            url=args.url,
            channel=args.channel,
            via=args.via,
            include_comments=(args.include == "comments"),
            images=args.images,
            audio=args.audio,
            video=args.video,
            max_height=args.max_height,
            max_mb=args.max_mb,
            clip=args.clip,
            force_video=args.force_video,
            asr=args.asr,
            force_asr=args.force_asr,
            diarize=args.diarize,
            cleanup_audio=args.cleanup_audio,
            no_fallback=args.no_fallback,
            out_path=args.out,
        )
    elif cmd == "transcribe":
        envelope = router.run_transcribe(
            audio_path=args.audio_path,
            provider=args.asr,
            diarize=args.diarize,
            cleanup_audio=args.cleanup_audio,
            out_path=args.out,
        )
    elif cmd == "search":
        envelope = router.run_search(
            channel=args.channel,
            query=args.query,
            limit=args.limit,
            via=args.via,
            media_type=args.media_type,
            allow_noncommercial=args.allow_noncommercial,
            out_path=args.out,
        )
    elif cmd == "asset":
        envelope = router.run_asset(
            url=args.url,
            source=args.source,
            license_label=args.license_label,
            author=args.author,
            source_page=args.source_page,
            reference_only=args.reference_only,
            max_mb=args.max_mb,
            out_path=args.out,
        )
    else:  # pragma: no cover - guarded by argparse required subparsers
        print(f"Unknown command: {cmd}", file=sys.stderr)
        return 2

    _emit_json(envelope)
    return 0 if envelope.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
