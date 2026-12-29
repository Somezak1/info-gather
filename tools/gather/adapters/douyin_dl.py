"""External `douyin-dl` CLI adapter for Douyin fetch and search."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from typing import Any

from tools.gather.adapters.base import AdapterResult, ErrorCode

_AUTH_MARKERS = (
    "login required",
    "login_required",
    "not logged in",
    "cookies expired",
    "sign in",
    "auth_required",
    "unauthorized",
)
_RATE_OR_ANTIBOT_RE = re.compile(
    r"upstream_empty|\brate[\s_-]?limit|\brate\b|too\s+many\s+requests|\b429\b|anti-?bot|slider|captcha",
    re.IGNORECASE,
)


def _elapsed_ms(started_at: float) -> int:
    return int((time.monotonic() - started_at) * 1000)


def _payload_error_text(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    parts: list[str] = []
    if payload.get("error"):
        parts.append(str(payload["error"]))
    if payload.get("warnings"):
        parts.append(str(payload["warnings"]))
    return " ".join(parts)


def _is_empty_payload(payload: Any) -> bool:
    if payload is None:
        return True
    if isinstance(payload, list):
        return len(payload) == 0
    if isinstance(payload, dict):
        data = payload.get("data") if "data" in payload else payload
        if data is None:
            return True
        if isinstance(data, list):
            return len(data) == 0
        if isinstance(data, dict):
            if "items" in data and isinstance(data["items"], list):
                return len(data["items"]) == 0
            if data.get("count") == 0 and len(data) <= 1:
                return True
            return len(data) == 0
        if isinstance(data, str):
            return not data.strip()
    return False


def _render_douyin_markdown(verb: str, payload: Any, raw_stdout: str) -> str:
    if payload is None:
        return raw_stdout.strip()

    data = payload.get("data", payload) if isinstance(payload, dict) else payload
    if isinstance(data, str):
        return data.strip()

    items: list[Any] | None = None
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict) and isinstance(data.get("items"), list):
        items = data["items"]

    if items is not None:
        lines = [f"# Douyin {verb}", ""]
        for idx, item in enumerate(items, start=1):
            if isinstance(item, dict):
                title = item.get("title") or item.get("desc") or item.get("word") or item.get("id") or f"Item {idx}"
                lines.append(f"{idx}. **{title}**")
                for key, val in item.items():
                    if key in ("title", "desc", "word") or val is None or val == "":
                        continue
                    lines.append(f"   - {key}: {val}")
            else:
                lines.append(f"{idx}. {item}")
        return "\n".join(lines).strip()

    if isinstance(data, dict):
        title = data.get("title") or data.get("desc") or f"Douyin {verb}"
        lines = [f"# {title}", ""]
        for key, val in data.items():
            if key == "title" or val is None or val == "":
                continue
            rendered = json.dumps(val, ensure_ascii=False) if isinstance(val, (dict, list)) else str(val)
            lines.append(f"- **{key}**: {rendered}")
        return "\n".join(lines).strip()

    return str(data).strip()


def _run_douyin_dl(
    verb: str,
    subargs: list[str],
    cfg: dict[str, Any],
    runner: Any,
    which: Any,
    meta: dict[str, Any],
    **opts: Any,
) -> AdapterResult:
    started_at = time.monotonic()
    binary = str(cfg.get("binary") or "douyin-dl")
    bin_path = which(binary)
    if not bin_path:
        return AdapterResult(
            ok=False,
            adapter="douyin_dl",
            content="",
            error_code=ErrorCode.NOT_INSTALLED,
            error_message=f"{binary} executable not found on PATH",
            duration_ms=_elapsed_ms(started_at),
            meta=meta,
        )

    timeout_sec = max(1, int(opts.get("timeout_sec") or cfg.get("timeout_sec") or 90))
    cmd = [bin_path, "agent", *subargs]

    try:
        proc = runner(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return AdapterResult(
            ok=False,
            adapter="douyin_dl",
            content="",
            error_code=ErrorCode.TIMEOUT,
            error_message=f"douyin-dl timed out after {timeout_sec}s: {exc}",
            duration_ms=_elapsed_ms(started_at),
            meta=meta,
        )
    except OSError as exc:
        return AdapterResult(
            ok=False,
            adapter="douyin_dl",
            content="",
            error_code=ErrorCode.EXEC_ERROR,
            error_message=str(exc),
            duration_ms=_elapsed_ms(started_at),
            meta=meta,
        )

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    combined = f"{stderr}\n{stdout}".strip()

    payload: Any = None
    if stdout.startswith(("{", "[")):
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            payload = None

    payload_err = _payload_error_text(payload)
    failed = proc.returncode != 0 or (isinstance(payload, dict) and (payload.get("ok") is False or bool(payload.get("error"))))
    error_context = f"{stderr}\n{payload_err}".strip()
    if failed:
        error_context = f"{error_context}\n{stdout}".strip()

    if any(marker in error_context.lower() for marker in _AUTH_MARKERS):
        return AdapterResult(
            ok=False,
            adapter="douyin_dl",
            content="",
            error_code=ErrorCode.AUTH_REQUIRED,
            error_message=error_context or "douyin-dl login/cookies required",
            duration_ms=_elapsed_ms(started_at),
            meta={**meta, "returncode": proc.returncode},
        )

    if "upstream_empty" in error_context.lower() or _RATE_OR_ANTIBOT_RE.search(error_context):
        return AdapterResult(
            ok=False,
            adapter="douyin_dl",
            content="",
            error_code=ErrorCode.BLOCKED_ANTIBOT,
            error_message=error_context or "Douyin anti-bot or rate limit",
            duration_ms=_elapsed_ms(started_at),
            meta={**meta, "returncode": proc.returncode},
        )

    if failed:
        return AdapterResult(
            ok=False,
            adapter="douyin_dl",
            content="",
            error_code=ErrorCode.EXEC_ERROR,
            error_message=error_context or f"douyin-dl exited with code {proc.returncode}",
            duration_ms=_elapsed_ms(started_at),
            meta={**meta, "returncode": proc.returncode},
        )

    if stdout and payload is None:
        return AdapterResult(
            ok=False,
            adapter="douyin_dl",
            content="",
            error_code=ErrorCode.EXEC_ERROR,
            error_message=f"douyin-dl did not return valid JSON (cut off, or a notice instead of data): {stdout[:200]}",
            duration_ms=_elapsed_ms(started_at),
            meta=meta,
        )

    if not stdout or _is_empty_payload(payload):
        return AdapterResult(
            ok=False,
            adapter="douyin_dl",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message="douyin-dl returned empty output",
            duration_ms=_elapsed_ms(started_at),
            meta=meta,
        )

    content = _render_douyin_markdown(verb, payload, stdout)
    if not content.strip():
        return AdapterResult(
            ok=False,
            adapter="douyin_dl",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message="douyin-dl produced empty content",
            duration_ms=_elapsed_ms(started_at),
            meta=meta,
        )

    out_meta = dict(meta)
    if verb == "search" and payload is not None:
        data_node = payload.get("data", payload) if isinstance(payload, dict) else payload
        if isinstance(data_node, list):
            out_meta["count"] = len(data_node)
        elif isinstance(data_node, dict):
            found = next((data_node[k] for k in ("items", "results", "list") if isinstance(data_node.get(k), list)), None)
            if found is not None:
                out_meta["count"] = len(found)
    if out_meta.get("count") == 0:
        return AdapterResult(
            ok=False,
            adapter="douyin_dl",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message="douyin-dl returned an empty result list",
            duration_ms=_elapsed_ms(started_at),
            meta=out_meta,
        )
    if isinstance(payload, dict) and isinstance(payload.get("warnings"), list) and payload["warnings"]:
        out_meta["warnings"] = [str(note)[:200] for note in payload["warnings"]]

    return AdapterResult(
        ok=True,
        adapter="douyin_dl",
        content=content,
        error_code=ErrorCode.OK,
        duration_ms=_elapsed_ms(started_at),
        meta=out_meta,
    )


def fetch(
    url: str,
    cfg: dict[str, Any],
    runner: Any = subprocess.run,
    which: Any = shutil.which,
    **opts: Any,
) -> AdapterResult:
    """Inspect Douyin URL metadata via `douyin-dl agent inspect <url>`."""
    return _run_douyin_dl("inspect", ["inspect", url], cfg, runner, which, {"url": url}, **opts)


def search(
    query: str,
    limit: int,
    cfg: dict[str, Any],
    runner: Any = subprocess.run,
    which: Any = shutil.which,
    **opts: Any,
) -> AdapterResult:
    """Search Douyin posts via `douyin-dl agent search <query> --max <n>`."""
    count = max(1, int(limit))
    return _run_douyin_dl(
        "search",
        ["search", query, "--max", str(count)],
        cfg,
        runner,
        which,
        {"query": query, "limit": count},
        **opts,
    )
