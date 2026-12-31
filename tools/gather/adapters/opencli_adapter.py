"""Read-only OpenCLI adapter with risk-control and write-verb guardrails."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from tools.gather.adapters.base import (
    AdapterResult,
    DEFAULT_TERMINATE_GRACE_SEC,
    ErrorCode,
    clamp_limit,
    run_with_graceful_timeout as _run_with_graceful_timeout,
)

CHANNEL_TO_SITE = {
    "x": "twitter",
    "twitter": "twitter",
    "xiaohongshu": "xiaohongshu",
    "bilibili": "bilibili",
    "zhihu": "zhihu",
    "douyin": "douyin",
}

DEFAULT_READ_ONLY_VERBS = frozenset(
    {
        "search",
        "note",
        "comments",
        "download",
        "ranking",
        "subtitle",
        "summary",
        "video",
        "thread",
        "article",
        "bookmarks",
        "question",
        "answer-detail",
        "user",
        "feed",
        "detail",
        "profile",
        "tweets",
        "list-tweets",
    }
)

FORBIDDEN_WRITE_VERBS = frozenset(
    {
        "post",
        "publish",
        "comment",
        "like",
        "unlike",
        "follow",
        "unfollow",
        "delete",
        "reply",
        "retweet",
        "unretweet",
        "quote",
        "bookmark",
        "unbookmark",
        "block",
        "unblock",
        "mute-word",
        "comment-delete",
        "delete-note",
        "reply-dm",
        "answer",
    }
)

_RISK_CODE_TOKENS = ("RISK", "RATE_LIMIT", "SECURITY_BLOCK", "300017", "300031", "300012")
_RISK_NUMERIC_CODE_RE = re.compile(r"(?<!\d)(?:300017|300031|300012)(?!\d)")
_RISK_TEXT_MARKERS = (
    "安全限制",
    "访问链接异常",
    "too many requests",
    "account locked",
    "rate_limit",
)
_SCOPED_RISK_RE = re.compile(
    r"\brate[-_\s]?limit(?:ed)?\b|\bhttp\s*429\b",
    re.IGNORECASE,
)
_AUTH_MARKERS = (
    "auth_required",
    "login_wall",
    "not logged in",
    "login required",
    "unauthorized",
    "verify login/security state",  # Douyin search, e.g. a captcha that upstream cannot see
)
_SESSION_BUSY_CODES = frozenset({"SESSION_BUSY", "SLOT_WAIT_TIMEOUT", "SLOT_CONFLICT"})
_SESSION_BUSY_RE = re.compile(
    r"\b(?:session_busy|slot_wait_timeout|slot_conflict)\b",
    re.IGNORECASE,
)
_DEFAULT_SLOT_BACKOFF_SEC = 45
_TERMINATE_GRACE_SEC = DEFAULT_TERMINATE_GRACE_SEC
# How many items these verbs return unless told otherwise.
_DEFAULT_ITEMS = {"comments": 20, "thread": 50}
# OpenCLI drops these without a word.
_LEFT_OUT = {
    "note": "Text only: the pictures or the video of the note are not included, and many notes say the main thing there. "
    "`--images` saves the pictures.",
    "answer-detail": "Text only: pictures in the answer, if any, are not included.",
    "article": "Code blocks, embedded posts and link addresses, if any, are not included; `--via bsk` shows them.",
    "comments": "Replies under a comment are not included.",
}
_BILIBILI_PAGE = 20  # the search reads one page and passes over a higher limit in silence
_BARE_LINK_RE = re.compile(r"https://t\.co/\w+")
_DOUYIN_AWEME_ID_RE = re.compile(r"(?m)^\s*-\s*aweme_id:\s*(\d{16,20})\s*$")
_STATUS_MSG_KEYS = frozenset({"msg", "message", "status_msg", "err_msg", "reason"})
_CONTENT_RECORD_KEYS = frozenset(
    {"title", "text", "content", "desc", "description", "body", "summary", "url", "author"}
)


def _site_has_slot_pool(site: str, site_slots: str) -> bool:
    norm_site = site.strip().lower()
    if not norm_site or not site_slots:
        return False
    for raw_entry in site_slots.split(","):
        entry = raw_entry.strip()
        if not entry:
            continue
        name = entry.split(":", 1)[0].strip().lower()
        if name == norm_site:
            return True
    return False


def _is_session_busy(payload_err_code: str, raw_text: str) -> bool:
    if payload_err_code in _SESSION_BUSY_CODES:
        return True
    return bool(raw_text and _SESSION_BUSY_RE.search(raw_text))


def _maybe_restart_daemon(
    bin_path: str,
    cfg: dict[str, Any],
    runner: Any,
) -> bool | None:
    """Optionally run ``opencli daemon restart`` on timeout when explicitly enabled."""
    if not bool(cfg.get("restart_daemon_on_timeout", False)):
        return None
    try:
        proc = runner(
            [bin_path, "daemon", "restart"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _elapsed_ms(started_at: float) -> int:
    return int((time.monotonic() - started_at) * 1000)


def _match_text_risk_marker(text: str) -> str | None:
    if not text:
        return None
    numeric_match = _RISK_NUMERIC_CODE_RE.search(text)
    if numeric_match:
        return numeric_match.group(0)
    lowered = text.lower()
    for marker in _RISK_TEXT_MARKERS:
        if marker in lowered:
            return marker
    return None


def _match_scoped_risk_marker(text: str) -> str | None:
    if not text:
        return None
    match = _SCOPED_RISK_RE.search(text)
    return match.group(0) if match else None


def _match_scoped_in_node(node: Any) -> str | None:
    stack: list[Any] = [node] if node is not None else []
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
        elif isinstance(cur, str):
            matched = _match_scoped_risk_marker(cur)
            if matched:
                return matched
    return None


def _extract_payload_error_code(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    err = payload.get("error")
    if isinstance(err, dict) and err.get("code") is not None:
        return str(err["code"]).strip().upper()
    if payload.get("error_code") is not None:
        return str(payload["error_code"]).strip().upper()
    if "data" not in payload and isinstance(payload.get("code"), str) and "message" in payload:
        return payload["code"].strip().upper()
    return ""


def detect_risk_control(
    payload: Any,
    raw_text: str,
    *,
    failed: bool | None = None,
    stderr: str = "",
) -> str | None:
    """Detect soft or hard risk-control signals in parsed JSON or raw CLI text.

    Structural indicators (`securityBlock`, risk `error.code`) and status-only message
    envelopes are checked even on exit-0 `ok: true` responses, while free-form text
    matching is restricted to stderr, `payload["error"]`, or failed/non-JSON output so
    normal articles/tweets discussing rate limits or error codes never trip cooldowns.
    """
    is_failed = payload is None or (
        failed
        if failed is not None
        else (isinstance(payload, dict) and payload.get("ok") is False)
    )
    stack: list[Any] = [payload] if payload is not None else []
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if node.get("securityBlock") is True:
                return "securityBlock=true"
            error_obj = node.get("error")
            if isinstance(error_obj, dict):
                code = error_obj.get("code")
                if code is not None:
                    upper_code = str(code).strip().upper()
                    if upper_code == "429":
                        return f"error.code={code}"
                    for token in _RISK_CODE_TOKENS:
                        if token in upper_code:
                            return f"error.code={code}"
            for key in ("error_code", "code"):
                if key in node and node[key] is not None:
                    upper_val = str(node[key]).upper()
                    if upper_val == "429" or any(token in upper_val for token in _RISK_CODE_TOKENS):
                        return f"{key}={node[key]}"
            is_content_record = any(k in _CONTENT_RECORD_KEYS for k in node)
            for key, val in node.items():
                if isinstance(val, str):
                    if is_failed or key == "error" or (not is_content_record and key in _STATUS_MSG_KEYS):
                        matched = _match_text_risk_marker(val)
                        if matched:
                            return f"payload:{matched}"
                elif isinstance(val, (dict, list)):
                    stack.append(val)
        elif isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, str) and is_failed:
            matched = _match_text_risk_marker(node)
            if matched:
                return f"payload:{matched}"

    if stderr:
        matched_stderr_text = _match_text_risk_marker(stderr)
        if matched_stderr_text:
            return f"stderr:{matched_stderr_text}"
        matched_stderr = _match_scoped_risk_marker(stderr)
        if matched_stderr:
            return f"stderr:{matched_stderr}"
    if isinstance(payload, dict) and payload.get("error") is not None:
        matched_err_text = _match_text_risk_marker(str(payload["error"]))
        if matched_err_text:
            return f"error:{matched_err_text}"
        matched_err = _match_scoped_in_node(payload["error"])
        if matched_err:
            return f"error:{matched_err}"

    if is_failed:
        matched_raw = _match_text_risk_marker(raw_text or "")
        if matched_raw:
            return f"raw:{matched_raw}"
        matched_scoped_raw = _match_scoped_risk_marker(raw_text or "")
        if matched_scoped_raw:
            return f"raw:{matched_scoped_raw}"
    return None


def _detect_auth_required(payload: Any, raw_text: str) -> bool:
    if any(marker in (raw_text or "").lower() for marker in _AUTH_MARKERS):
        return True
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            parts = f"{err.get('code', '')} {err.get('message', '')}".lower()
            if any(marker in parts for marker in _AUTH_MARKERS):
                return True
        elif isinstance(err, str) and any(marker in err.lower() for marker in _AUTH_MARKERS):
            return True
    return False


def _is_empty_payload(payload: Any) -> bool:
    if payload is None:
        return True
    if isinstance(payload, list):
        return len(payload) == 0
    if isinstance(payload, dict):
        if "data" in payload:
            data = payload["data"]
            if data is None:
                return True
            if isinstance(data, (list, dict)) and len(data) == 0:
                return True
            if isinstance(data, str) and not data.strip():
                return True
            return False
        return len(payload) == 0
    if isinstance(payload, str):
        return not payload.strip()
    return False


def _render_record_lines(idx: int, record: Any) -> list[str]:
    if not isinstance(record, dict):
        return [f"{idx}. {record}"]
    headline = None
    headline_key = None
    for key in ("title", "name", "question", "text", "content", "desc", "note", "id"):
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            headline = " ".join(val.split())
            headline_key = key
            break
    lines = [f"{idx}. **{headline or f'Item {idx}'}**"]
    for key, val in record.items():
        if key == headline_key or val is None or val == "":
            continue
        if isinstance(val, (dict, list)):
            rendered = json.dumps(val, ensure_ascii=False)
        else:
            rendered = " ".join(str(val).split())
        if rendered:
            lines.append(f"   - {key}: {rendered}")
    return lines


def _explain_x_hit(item: Any) -> Any:
    """Mark the hits that a reader would take for something else."""
    if not isinstance(item, dict):
        return item
    if "unified_card" in str(item.get("card")):  # X mixes these promoted posts into the hits; they match no search word
        return {"ad": "likely a paid advert, not a search hit", **item}
    if _BARE_LINK_RE.fullmatch(str(item.get("text"))) and not item.get("card") and not item.get("has_media"):
        return {**item, "note": "shows only a link, often to a long article on X; `gather fetch` this url to read it"}
    return item


def _format_opencli_markdown(site: str, verb: str, payload: Any, raw_stdout: str) -> str:
    if payload is None:
        return raw_stdout.strip()

    target = payload.get("data", payload) if isinstance(payload, dict) else payload
    if isinstance(target, str):
        return target.strip()

    if verb in ("article", "answer-detail") and isinstance(target, list) and len(target) == 1:
        target = target[0]  # one long text keeps its paragraphs; the list form below puts everything on one line
    if isinstance(target, list):
        if site == "douyin" and verb == "search":
            # Upstream fills these with a constant 0 because search cards do not carry them.
            unknown = ("plays", "comments", "shares")
            target = [
                {k: v for k, v in item.items() if v != 0 or k not in unknown} if isinstance(item, dict) else item
                for item in target
            ]
        if site == "twitter" and verb == "search":
            target = [_explain_x_hit(item) for item in target]
        lines = [f"# OpenCLI {site} {verb}", ""]
        for idx, item in enumerate(target, start=1):
            lines.extend(_render_record_lines(idx, item))
        return "\n".join(lines).strip()

    if isinstance(target, dict):
        title = None
        for key in ("title", "name", "question", "question_title", "id"):
            val = target.get(key)
            if isinstance(val, str) and val.strip():
                title = " ".join(val.split())
                break
        lines = [f"# {title or f'OpenCLI {site} {verb}'}", ""]
        nested_lists: list[tuple[str, list[Any]]] = []
        body_sections: list[tuple[str, str]] = []
        for key, val in target.items():
            if key in ("ok",) or val is None or val == "":
                continue
            if isinstance(val, list):
                nested_lists.append((key, val))
            elif key in ("content", "text", "desc", "description", "body", "summary") and isinstance(val, str):
                body_sections.append((key, val.strip()))
            elif isinstance(val, dict):
                lines.append(f"- **{key}**: {json.dumps(val, ensure_ascii=False)}")
            else:
                lines.append(f"- **{key}**: {val}")

        for key, text_val in body_sections:
            lines.extend(["", f"## {key.capitalize()}", "", text_val])

        for key, items in nested_lists:
            if items:
                lines.extend(["", f"## {key.capitalize()}", ""])
                for idx, item in enumerate(items, start=1):
                    lines.extend(_render_record_lines(idx, item))

        return "\n".join(lines).strip()

    return str(target).strip()


def run_command(
    channel: str,
    verb: str,
    args: list[str],
    cfg: dict[str, Any],
    runner: Any = subprocess.run,
    which: Any = shutil.which,
) -> AdapterResult:
    """Execute a strictly allowlisted read-only OpenCLI command."""
    started_at = time.monotonic()
    norm_verb = verb.strip().lower()
    cfg_verbs = cfg.get("read_only_verbs")
    if isinstance(cfg_verbs, (list, tuple, set, frozenset)):
        allowed_verbs = frozenset(str(v).strip().lower() for v in cfg_verbs)
    else:
        allowed_verbs = DEFAULT_READ_ONLY_VERBS

    # Enforce read-only guardrails BEFORE touching `which` or `subprocess.run`.
    if not norm_verb or norm_verb in FORBIDDEN_WRITE_VERBS or norm_verb not in allowed_verbs:
        return AdapterResult(
            ok=False,
            adapter="opencli",
            content="",
            error_code=ErrorCode.WRITE_FORBIDDEN,
            error_message=f"OpenCLI verb '{verb}' is forbidden (read-only allowlist enforced)",
            duration_ms=_elapsed_ms(started_at),
            meta={"channel": channel, "verb": verb},
        )

    site = CHANNEL_TO_SITE.get(channel.strip().lower(), channel.strip().lower())
    binary = str(cfg.get("binary") or "opencli")
    bin_path = which(binary)
    if not bin_path:
        return AdapterResult(
            ok=False,
            adapter="opencli",
            content="",
            error_code=ErrorCode.NOT_INSTALLED,
            error_message=f"{binary} executable not found on PATH",
            duration_ms=_elapsed_ms(started_at),
            meta={"channel": channel, "site": site, "verb": norm_verb},
        )

    cmd = [bin_path]
    profile = str(cfg.get("profile") or "").strip()
    if profile:
        cmd.extend(["--profile", profile])
    cmd.extend([site, norm_verb, *[str(a) for a in args]])

    env = os.environ.copy()
    site_slots = str(cfg.get("site_slots") or "").strip()
    if site_slots:
        env["OPENCLI_SITE_SLOTS"] = site_slots

    timeout_sec = max(1, int(cfg.get("timeout_sec") or 90))
    backoff_sec = max(5, int(cfg.get("session_busy_backoff_sec") or _DEFAULT_SLOT_BACKOFF_SEC))
    try:
        if runner is subprocess.run:
            proc = _run_with_graceful_timeout(cmd, env=env, timeout_sec=timeout_sec)
        else:
            proc = runner(
                cmd,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                check=False,
            )
    except subprocess.TimeoutExpired as exc:
        pooled = _site_has_slot_pool(site, site_slots)
        restarted = _maybe_restart_daemon(bin_path, cfg, runner)
        if restarted is True:
            hint = (
                f"OpenCLI daemon was restarted after '{site}' timed out; "
                "check that no concurrent opencli run was interrupted before retrying."
            )
        else:
            slot_desc = (
                f"pooled '{site}' slot lease" if pooled else f"'{site}' session lease"
            )
            hint = (
                f"Wait ~{backoff_sec}s for the {slot_desc} TTL to expire before retrying, "
                f"or run `{binary} daemon restart` if subsequent calls hit SESSION_BUSY "
                "(restarts all opencli site sessions)."
            )
        meta: dict[str, Any] = {
            "channel": channel,
            "site": site,
            "verb": norm_verb,
            "session_lease_may_be_held": restarted is not True,
            "retry_after_sec": 0 if restarted is True else backoff_sec,
            "hint": hint,
        }
        if restarted is not None:
            meta["daemon_restarted"] = restarted
        return AdapterResult(
            ok=False,
            adapter="opencli",
            content="",
            error_code=ErrorCode.TIMEOUT,
            error_message=f"opencli timed out after {timeout_sec}s: {exc} | Hint: {hint}",
            duration_ms=_elapsed_ms(started_at),
            meta=meta,
        )
    except OSError as exc:
        return AdapterResult(
            ok=False,
            adapter="opencli",
            content="",
            error_code=ErrorCode.EXEC_ERROR,
            error_message=str(exc),
            duration_ms=_elapsed_ms(started_at),
            meta={"channel": channel, "site": site, "verb": norm_verb},
        )

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    combined_raw = f"{stderr}\n{stdout}".strip()

    payload: Any = None
    if stdout.startswith(("{", "[")):
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            payload = None

    failed = proc.returncode != 0 or (
        isinstance(payload, dict)
        and (payload.get("ok") is False or bool(payload.get("error")) or _extract_payload_error_code(payload) not in ("", "0", "OK"))
    )
    # Check soft risk-control signals even when exit code == 0 and ok == True.
    risk_reason = detect_risk_control(payload, combined_raw, failed=failed, stderr=stderr)
    if risk_reason is not None:
        return AdapterResult(
            ok=False,
            adapter="opencli",
            content="",
            error_code=ErrorCode.RISK_CONTROL,
            error_message=f"OpenCLI risk control detected ({risk_reason})",
            duration_ms=_elapsed_ms(started_at),
            meta={"channel": channel, "site": site, "verb": norm_verb, "reason": risk_reason},
        )

    # When exit code is 0 and JSON succeeded, inspect only stderr and payload["error"]
    # so returned post/article content discussing "unauthorized" / "login required" is not misclassified.
    auth_text = combined_raw if (failed or payload is None) else stderr
    if _detect_auth_required(payload, auth_text):
        return AdapterResult(
            ok=False,
            adapter="opencli",
            content="",
            error_code=ErrorCode.AUTH_REQUIRED,
            error_message=combined_raw or f"OpenCLI login required for {site}",
            duration_ms=_elapsed_ms(started_at),
            meta={"channel": channel, "site": site, "verb": norm_verb},
        )

    payload_err_code = _extract_payload_error_code(payload)
    err_detail = combined_raw
    if isinstance(payload, dict) and payload.get("error"):
        err_detail = str(payload["error"])

    if payload_err_code == "EMPTY_RESULT" or proc.returncode == 66:
        return AdapterResult(
            ok=False,
            adapter="opencli",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message=err_detail or f"opencli returned empty result (exit {proc.returncode})",
            duration_ms=_elapsed_ms(started_at),
            meta={"channel": channel, "site": site, "verb": norm_verb, "returncode": proc.returncode},
        )

    busy_text = combined_raw if (failed or payload is None) else stderr
    session_busy = _is_session_busy(payload_err_code, busy_text)
    if payload_err_code == "TIMEOUT" or proc.returncode == 75 or session_busy:
        base_msg = err_detail or f"opencli timed out (exit {proc.returncode})"
        timeout_meta: dict[str, Any] = {
            "channel": channel,
            "site": site,
            "verb": norm_verb,
            "returncode": proc.returncode,
            "retry_after_sec": backoff_sec,
        }
        if session_busy:
            hint = (
                f"OpenCLI '{site}' slot is still held by a concurrent or recently timed-out run. "
                f"Wait ~{backoff_sec}s for daemon lease TTL expiry, or run `{binary} daemon status` / "
                f"`{binary} daemon restart` if stuck."
            )
            timeout_meta["session_busy"] = True
            timeout_meta["hint"] = hint
            base_msg = f"{base_msg} | Hint: {hint}"
        return AdapterResult(
            ok=False,
            adapter="opencli",
            content="",
            error_code=ErrorCode.TIMEOUT,
            error_message=base_msg,
            duration_ms=_elapsed_ms(started_at),
            meta=timeout_meta,
        )

    if failed:
        return AdapterResult(
            ok=False,
            adapter="opencli",
            content="",
            error_code=ErrorCode.EXEC_ERROR,
            error_message=err_detail or f"opencli exited with code {proc.returncode}",
            duration_ms=_elapsed_ms(started_at),
            meta={"channel": channel, "site": site, "verb": norm_verb, "returncode": proc.returncode},
        )

    if stdout and payload is None:
        return AdapterResult(
            ok=False,
            adapter="opencli",
            content="",
            error_code=ErrorCode.EXEC_ERROR,
            error_message=f"opencli did not return valid JSON (cut off, or a notice instead of data): {stdout[:200]}",
            duration_ms=_elapsed_ms(started_at),
            meta={"channel": channel, "site": site, "verb": norm_verb},
        )

    if not stdout or _is_empty_payload(payload):
        return AdapterResult(
            ok=False,
            adapter="opencli",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message="opencli returned empty data",
            duration_ms=_elapsed_ms(started_at),
            meta={"channel": channel, "site": site, "verb": norm_verb},
        )

    markdown = _format_opencli_markdown(site, norm_verb, payload, stdout)
    if not markdown.strip():
        return AdapterResult(
            ok=False,
            adapter="opencli",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message="opencli produced empty rendered content",
            duration_ms=_elapsed_ms(started_at),
            meta={"channel": channel, "site": site, "verb": norm_verb},
        )

    records = payload.get("data", payload) if isinstance(payload, dict) else payload
    most = _DEFAULT_ITEMS.get(norm_verb)
    if most and isinstance(records, list) and len(records) >= most:
        markdown = f"> Only the first {len(records)} are included; the platform may have more.\n\n{markdown}"

    if norm_verb in _LEFT_OUT:
        markdown = f"> {_LEFT_OUT[norm_verb]}\n\n{markdown}"

    out_meta: dict[str, Any] = {"channel": channel, "site": site, "verb": norm_verb}
    if norm_verb == "download":
        out_meta["records"] = records
    if norm_verb == "search" and payload is not None:
        target_node = payload.get("data", payload) if isinstance(payload, dict) else payload
        if isinstance(target_node, list):
            out_meta["count"] = len(target_node)
        elif isinstance(target_node, dict):
            for list_key in ("items", "results", "list"):
                if isinstance(target_node.get(list_key), list):
                    out_meta["count"] = len(target_node[list_key])
                    break
    if out_meta.get("count") == 0:
        return AdapterResult(
            ok=False,
            adapter="opencli",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message="opencli returned an empty result list",
            duration_ms=_elapsed_ms(started_at),
            meta=out_meta,
        )
    told = payload.get("warnings") if isinstance(payload, dict) else None
    # OpenCLI also prints warnings beside the reply, e.g. that only a part of the comments was loaded.
    printed = [line.lstrip("⚠ ") for line in stderr.splitlines() if line.startswith("⚠")]
    if notes := [*(told if isinstance(told, list) else []), *printed]:
        out_meta["warnings"] = [str(note)[:200] for note in notes]

    return AdapterResult(
        ok=True,
        adapter="opencli",
        content=markdown,
        error_code=ErrorCode.OK,
        duration_ms=_elapsed_ms(started_at),
        meta=out_meta,
    )


def fetch(
    channel: str,
    url: str,
    cfg: dict[str, Any],
    include_comments: bool = False,
    images_dir: Path | None = None,
    before_next_call_fn: Any = None,
    runner: Any = subprocess.run,
    which: Any = shutil.which,
    **opts: Any,
) -> AdapterResult:
    """Fetch a platform URL using the channel-appropriate read-only OpenCLI verb."""
    del opts
    ch = channel.strip().lower()
    primary_args = [url]
    if ch == "xiaohongshu":
        primary_verb = "note"
        supports_comments = True
    elif ch in ("x", "twitter"):
        primary_verb = "article" if "/article/" in url.lower() else "thread"
        if own := re.search(r"\.com/(?!i/)\w+/article/(\d+)", url, re.IGNORECASE):
            primary_args = [own.group(1)]  # /<user>/article/ holds the id of the post, /i/article/ that of the article
        supports_comments = False
    elif ch == "zhihu":
        if "/answer/" in url.lower():
            primary_verb = "answer-detail"
        else:
            q_match = re.search(r"/question/(\d+)", url)
            if q_match:
                primary_verb = "question"
                primary_args = [q_match.group(1), "--limit", "20"]
            elif re.fullmatch(r"\d+", url.strip()):
                primary_verb = "question"
                primary_args = [url.strip(), "--limit", "20"]
            else:
                return AdapterResult(
                    ok=False,
                    adapter="opencli",
                    content="",
                    error_code=ErrorCode.EXEC_ERROR,
                    error_message=(
                        "Unsupported Zhihu URL for opencli "
                        f"(expected /question/<id> or /answer/<id>): {url}"
                    ),
                    meta={"channel": channel, "url": url},
                )
        supports_comments = False
    elif ch == "bilibili":
        primary_verb = "video"
        supports_comments = True
    elif ch == "douyin":
        primary_verb = "detail"
        supports_comments = True
    else:
        return AdapterResult(
            ok=False,
            adapter="opencli",
            content="",
            error_code=ErrorCode.EXEC_ERROR,
            error_message=f"Unsupported opencli fetch channel: {channel}",
            meta={"channel": channel, "url": url},
        )

    primary = run_command(channel, primary_verb, primary_args, cfg, runner=runner, which=which)
    if primary.ok and primary_verb == "question":
        primary.content = (
            "> At most 20 answers, each cut to 200 characters; fetch the /answer/ URLs for full text.\n\n" + primary.content
        )
    if primary.ok and primary_verb == "thread" and _is_bare_link_post(primary.content, url):
        return _add_article(channel, url, cfg, primary, before_next_call_fn, runner, which)
    if primary.ok and images_dir is not None and primary_verb == "note":
        primary = _add_pictures(channel, url, cfg, primary, images_dir, before_next_call_fn, runner, which)
    if not primary.ok or not (include_comments and supports_comments):
        return primary

    comments_args = [url]
    if ch == "douyin":
        m_aweme = _DOUYIN_AWEME_ID_RE.search(primary.content)
        if m_aweme:
            comments_args = [m_aweme.group(1)]
    if callable(before_next_call_fn) and before_next_call_fn() is False:
        primary.meta["comments_error"] = "the channel went into cooldown while waiting, so the comments were not requested"
        return primary
    comments_res = run_command(channel, "comments", comments_args, cfg, runner=runner, which=which)
    if comments_res.error_code in (ErrorCode.RISK_CONTROL, ErrorCode.AUTH_REQUIRED):
        return comments_res

    merged_meta = {**primary.meta, "url": url, "include_comments": True}
    if comments_res.meta.get("warnings"):
        merged_meta["warnings"] = [*primary.meta.get("warnings", []), *comments_res.meta["warnings"]]
    if comments_res.ok and comments_res.content.strip():
        combined = f"{primary.content}\n\n## Comments\n\n{comments_res.content}"
        return AdapterResult(
            ok=True,
            adapter="opencli",
            content=combined,
            error_code=ErrorCode.OK,
            duration_ms=primary.duration_ms + comments_res.duration_ms,
            meta=merged_meta,
        )

    merged_meta["comments_error"] = comments_res.error_message
    return AdapterResult(
        ok=True,
        adapter="opencli",
        content=primary.content,
        error_code=ErrorCode.OK,
        duration_ms=primary.duration_ms + comments_res.duration_ms,
        meta=merged_meta,
    )


def _add_pictures(
    channel: str,
    url: str,
    cfg: dict[str, Any],
    note: AdapterResult,
    images_dir: Path,
    before_next_call_fn: Any,
    runner: Any,
    which: Any,
) -> AdapterResult:
    """Save the pictures of a Xiaohongshu note and list the files above its text, in the order of the note."""
    folder = Path(images_dir).resolve()
    warnings = note.meta.setdefault("warnings", [])
    if callable(before_next_call_fn) and before_next_call_fn() is False:
        warnings.append("The pictures could not be saved: the channel went into cooldown while waiting")
        return note
    res = run_command(channel, "download", [url, "--output", str(folder)], cfg, runner=runner, which=which)
    if res.error_code in (ErrorCode.RISK_CONTROL, ErrorCode.AUTH_REQUIRED):
        return res
    warnings.extend(res.meta.get("warnings", []))
    if not res.ok:
        warnings.append(f"The pictures could not be saved: {str(res.error_message)[:200]}")
        return note

    saved: list[Path] = []
    failed: list[str] = []
    pictures = [item for item in res.meta["records"] if item.get("type") == "image"]
    for number, item in enumerate(pictures, start=1):
        # OpenCLI answers with numbers, not names: <note id>/<note id>_<index>.jpg
        if item.get("status") == "success" and (found := next(folder.glob(f"*/*_{item['index']}.jpg"), None)):
            saved.append(found)
        else:
            failed.append(f"number {number} ({str(item.get('size'))[:80]})")
    if failed:
        warnings.append(f"{len(failed)} of {len(pictures)} pictures could not be saved: {', '.join(failed)}")
    if len(pictures) < len(res.meta["records"]):
        for film in folder.glob("*/*.mp4"):  # OpenCLI cannot leave it out, and it can be large
            film.unlink()
        note.meta["notes"] = ["The note contains a video, which `--images` does not keep: use `--asr` or `--video`"]
    if saved:
        listing = "\n".join(f"{number}. {path}" for number, path in enumerate(saved, start=1))
        head = f"> Pictures of the note, in its order. Open each file: many notes say the main thing there.\n\n{listing}"
        note.content = note.content.replace(f"> {_LEFT_OUT['note']}", head, 1)
    note.duration_ms += res.duration_ms
    return note


def _is_bare_link_post(thread: str, url: str) -> bool:
    """True when the requested post shows nothing but a link: that is how X hands out its long articles."""
    post_id = re.search(r"/status/(\d+)", url)
    record = post_id and re.search(
        rf"(?m)^\d+\. \*\*{_BARE_LINK_RE.pattern}\*\*\n   - id: {post_id.group(1)}\n((?:   - .*(?:\n|$))*)", thread
    )
    return bool(record) and "- has_media: True" not in record.group(1) and "   - card: " not in record.group(1)


def _add_article(
    channel: str, url: str, cfg: dict[str, Any], thread: AdapterResult, before_next_call_fn: Any, runner: Any, which: Any
) -> AdapterResult:
    """Put the article a bare-link post stands for in front of its thread, or say that it is missing."""
    if callable(before_next_call_fn) and before_next_call_fn() is False:
        cause = "the channel went into cooldown while waiting"
    else:
        res = run_command(channel, "article", [url], cfg, runner=runner, which=which)
        if res.error_code in (ErrorCode.RISK_CONTROL, ErrorCode.AUTH_REQUIRED):
            return res
        if res.ok:
            meta = {**thread.meta, "warnings": [*thread.meta.get("warnings", []), *res.meta.get("warnings", [])]}
            content = f"{res.content}\n\n## Post and replies\n\n{thread.content}"
            return replace(thread, content=content, duration_ms=thread.duration_ms + res.duration_ms, meta=meta)
        cause = str(res.error_message)[:200]
    note = f"The post shows nothing but a link, and what is behind it could not be read: {cause}"
    thread.meta["warnings"] = [*thread.meta.get("warnings", []), note]
    return thread


def search(
    channel: str,
    query: str,
    limit: int,
    cfg: dict[str, Any],
    runner: Any = subprocess.run,
    which: Any = shutil.which,
    **opts: Any,
) -> AdapterResult:
    """Search a channel via `opencli <site> search <query> --limit <n>`."""
    del opts
    site = CHANNEL_TO_SITE.get(channel.strip().lower())
    count, cap_note = clamp_limit(limit, _BILIBILI_PAGE) if site == "bilibili" else (max(1, int(limit)), {})
    args = [query, "--limit", str(count)]
    if site == "xiaohongshu":
        # The search always starts on the home page, and OpenCLI does not reload a shared tab that already shows it:
        # a page that once loaded incompletely would fail every later search. A fresh tab costs no extra time.
        args += ["--site-session", "ephemeral"]
    res = run_command(
        channel,
        "search",
        args,
        cfg,
        runner=runner,
        which=which,
    )
    res.meta.update(cap_note)
    return res
