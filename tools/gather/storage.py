"""Deterministic Markdown file-drop storage and compact JSON stdout envelopes."""

from __future__ import annotations

import re
import secrets
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

VALID_PRUNE_SCOPES = ("audio", "video", "images", "media", "out", "traces", "all")
_PRUNE_SAMPLE_LIMIT = 20
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def sanitize_task_id(raw: str | None, *, strict: bool = False) -> str | None:
    """Validate/normalize a path-safe task trace identifier (max 64 chars)."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if ".." in text or "/" in text or "\\" in text:
        if strict:
            raise ValueError(f"Invalid task_id '{raw}': must not contain path separators or '..'")
        text = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip(".-_")[:64]
        return text or None
    if _TASK_ID_RE.match(text):
        return text
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip(".-_")[:64]
    if strict and not cleaned:
        raise ValueError(f"Invalid task_id '{raw}': use ASCII letters, digits, '-', '_' or '.'")
    return cleaned or None


def make_task_id(slug_hint: str = "", now: datetime | None = None) -> str:
    """Generate a compact sortable task_id: `YYYYMMDD-HHMMSS[-slug]-<4hex>`."""
    dt = now if now is not None else datetime.now(timezone.utc)
    stamp = dt.strftime("%Y%m%d-%H%M%S")
    suffix = secrets.token_hex(2)
    slug = slugify(slug_hint, max_len=24) if slug_hint and slug_hint.strip() else ""
    if slug:
        return f"{stamp}-{slug}-{suffix}"
    return f"{stamp}-{suffix}"


def make_run_id(now: datetime | None = None) -> str:
    """Generate a sortable run identifier of the form `YYYYMMDD-HHMMSS-<4hex>`."""
    dt = now if now is not None else datetime.now(timezone.utc)
    return f"{dt.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"


def slugify(text: str, max_len: int = 40) -> str:
    """Convert arbitrary text into a safe ASCII alphanumeric/hyphen filename slug."""
    ascii_text = (
        unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    )
    cleaned = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    if max_len > 0:
        cleaned = cleaned[:max_len].strip("-")
        fallback = "item"[:max_len]
    else:
        fallback = "item"
    return cleaned or fallback


def date_dir_from_run_id(run_id: str) -> str:
    """Extract the `YYYY-MM-DD` date directory name from a run identifier."""
    match = re.match(r"^(\d{4})(\d{2})(\d{2})(?:-|$)", run_id)
    if match:
        try:
            dt = datetime.strptime("".join(match.groups()), "%Y%m%d")
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            pass
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


_date_dir_from_run_id = date_dir_from_run_id


def _short_id_from_run_id(run_id: str) -> str:
    tail = run_id.rsplit("-", 1)[-1] if "-" in run_id else run_id
    ascii_tail = (
        unicodedata.normalize("NFKD", tail).encode("ascii", "ignore").decode("ascii")
    )
    cleaned = re.sub(r"[^a-z0-9]+", "", ascii_tail.lower())[:12]
    return cleaned or "0000"


def write_output(
    base_dir: Path,
    channel: str,
    target: str,
    run_id: str,
    content: str,
    explicit_path: Path | None = None,
) -> Path:
    """Write extracted UTF-8 content to disk and return the resolved file path."""
    if explicit_path is not None:
        out_path = Path(explicit_path)
    else:
        date_dir = _date_dir_from_run_id(run_id)
        safe_channel = slugify(channel, max_len=24)
        slug = slugify(target, max_len=40)
        short_id = _short_id_from_run_id(run_id)
        out_path = Path(base_dir) / date_dir / f"{safe_channel}-{slug}-{short_id}.md"

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(content, encoding="utf-8")
    return out_path.resolve()


def build_envelope(
    ok: bool,
    run_id: str,
    mode: str,
    channel: str,
    target: str,
    adapter_used: str | None,
    attempts: list[dict[str, Any]],
    output_path: Path | None,
    content: str,
    action_required: str | None = None,
    error: dict[str, Any] | None = None,
    audio_path: str | Path | None = None,
    video_path: str | Path | None = None,
    asr: dict[str, Any] | None = None,
    media_mode: dict[str, Any] | None = None,
    rights: dict[str, Any] | None = None,
    review_suggested: dict[str, Any] | None = None,
    degraded: bool = False,
    warnings: list[str] | None = None,
    item_count: int | None = None,
) -> dict[str, Any]:
    """Build the compact context-safe stdout envelope with preview <= 400 chars."""
    envelope: dict[str, Any] = {
        "ok": bool(ok),
        "run_id": run_id,
        "mode": mode,
        "channel": channel,
        "target": target,
        "adapter_used": adapter_used,
        "attempts": list(attempts),
        "output_path": str(output_path) if output_path is not None else None,
        "chars": len(content),
        "preview": content[:400],
        "action_required": action_required,
        "error": error,
    }
    if item_count is not None:
        envelope["item_count"] = item_count
    if audio_path is not None and str(audio_path):
        envelope["audio_path"] = str(audio_path)
    if video_path is not None and str(video_path):
        envelope["video_path"] = str(video_path)
    if asr is not None:
        envelope["asr"] = asr
    if media_mode is not None:
        envelope["media_mode"] = media_mode
    if rights is not None:
        envelope["rights"] = rights
    if review_suggested is not None:
        envelope["review_suggested"] = review_suggested
    if degraded:
        envelope["degraded"] = True
    if warnings:
        envelope["warnings"] = list(warnings)
    return envelope


def prune_storage(
    data_dir: Path,
    *,
    days: float = 7.0,
    scope: str = "audio",
    dry_run: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Delete cached ``audio`` and/or ``out`` files older than ``days`` days."""
    norm_scope = str(scope or "audio").strip().lower()
    if norm_scope not in VALID_PRUNE_SCOPES:
        raise ValueError(
            f"Unsupported prune scope '{scope}' (choose from {', '.join(VALID_PRUNE_SCOPES)})"
        )
    days_val = float(days)
    if days_val < 0:
        raise ValueError("--days must be >= 0")

    base = Path(data_dir).expanduser()
    roots: list[Path] = []
    if norm_scope in ("audio", "all"):
        roots.append(base / "audio")
    if norm_scope in ("video", "all"):
        roots.append(base / "video")
    if norm_scope in ("images", "all"):
        roots.append(base / "images")
    if norm_scope == "media":
        roots.append(base / "media")
    if norm_scope == "traces":
        roots.append(base / "traces")
    if norm_scope in ("out", "all"):
        roots.append(base / "out")

    cur_now = time.time() if now is None else float(now)
    cutoff = cur_now - days_val * 86400.0
    delete_all = days_val == 0.0

    deleted_files = 0
    kept_files = 0
    freed_bytes = 0
    removed_dirs = 0
    sample_paths: list[str] = []

    for root in roots:
        if not root.is_dir():
            continue
        subdirs: list[Path] = []
        for entry in sorted(root.rglob("*")):
            if entry.is_symlink():
                continue
            if entry.is_dir():
                subdirs.append(entry)
                continue
            if not entry.is_file():
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            if delete_all or st.st_mtime < cutoff:
                deleted_files += 1
                freed_bytes += st.st_size
                if len(sample_paths) < _PRUNE_SAMPLE_LIMIT:
                    sample_paths.append(str(entry))
                if not dry_run:
                    entry.unlink(missing_ok=True)
            else:
                kept_files += 1

        if not dry_run:
            for subdir in sorted(subdirs, key=lambda p: len(p.parts), reverse=True):
                try:
                    subdir.rmdir()
                    removed_dirs += 1
                except OSError:
                    pass

    days_out: int | float = int(days_val) if days_val.is_integer() else days_val
    return {
        "days": days_out,
        "scope": norm_scope,
        "dry_run": bool(dry_run),
        "deleted_files": deleted_files,
        "kept_files": kept_files,
        "freed_bytes": freed_bytes,
        "freed_mb": round(freed_bytes / (1024 * 1024), 2),
        "removed_dirs": removed_dirs,
        "sample_paths": sample_paths,
    }

