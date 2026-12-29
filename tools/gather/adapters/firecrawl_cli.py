"""External Firecrawl CLI adapter (`npx -y firecrawl-cli@latest`)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from typing import Any

from tools.gather.adapters.base import INTERSTITIAL_MARKERS, AdapterResult, ErrorCode, login_redirect, visible_len
from tools.gather.adapters.scrapling_cli import ESCAPED_RE, altered_note

_DEFAULT_PACKAGE = "firecrawl-cli@latest"
_MIN_VISIBLE_CHARS = 40  # same floor as the rendered-browser step
_SNIPPET_CHARS = 300
_BLOCKED_OR_QUOTA_RE = re.compile(
    r"\b(?:402|403|429)\b"
    r"|too\s+many\s+requests"
    r"|rate[\s_-]?limit"
    r"|quota"
    r"|credits?\s*(?:exhausted|exceeded|insufficient)"
    r"|\bblocked\b"
    r"|cloudflare",
    re.IGNORECASE,
)


def _elapsed_ms(started_at: float) -> int:
    return int((time.monotonic() - started_at) * 1000)


def _is_empty_payload(payload: Any) -> bool:
    if payload is None:
        return True
    if isinstance(payload, list):
        return len(payload) == 0
    if isinstance(payload, dict):
        if "markdown" in payload:
            md = payload["markdown"]
            if md is None or (isinstance(md, str) and not md.strip()):
                if "data" not in payload:
                    return True
        if "data" in payload:
            data = payload["data"]
            if data is None:
                return True
            if isinstance(data, str):
                return not data.strip()
            if isinstance(data, list):
                return len(data) == 0
            if isinstance(data, dict):
                if not data:
                    return True
                if "markdown" in data and (
                    data["markdown"] is None
                    or (isinstance(data["markdown"], str) and not data["markdown"].strip())
                ):
                    return True
                if isinstance(data.get("web"), list) and len(data["web"]) == 0 and len(data) <= 1:
                    return True
                return False
            return False
        return len(payload) == 0
    if isinstance(payload, str):
        return not payload.strip()
    return False


def _format_json_content(payload: Any, fallback: str) -> str:
    if isinstance(payload, dict):
        if "markdown" in payload:
            markdown = payload["markdown"]
            if isinstance(markdown, str):
                if markdown.strip():
                    return markdown.strip()
                if "data" not in payload:
                    return ""
            elif markdown is None and "data" not in payload:
                return ""
        if "data" in payload:
            data = payload["data"]
            if data is None:
                return ""
            if isinstance(data, str):
                return data.strip()
            if isinstance(data, list):
                return _format_search_list(data)
            if isinstance(data, dict):
                if not data:
                    return ""
                if "markdown" in data:
                    nested_md = data["markdown"]
                    if isinstance(nested_md, str):
                        return nested_md.strip()
                    if nested_md is None:
                        return ""
                if isinstance(data.get("web"), list):
                    return _format_search_list(data["web"])
    if isinstance(payload, list):
        return _format_search_list(payload)
    return fallback.strip()


def _format_search_list(items: list[Any]) -> str:
    lines: list[str] = []
    for idx, item in enumerate(items, start=1):
        if isinstance(item, dict):
            title = item.get("title") or item.get("url") or f"Result {idx}"
            url = item.get("url") or ""
            snippet = " ".join(str(item.get("description") or item.get("markdown") or "").split())
            lines.append(f"{idx}. **{title}**")
            if url:
                lines.append(f"   {url}")
            if snippet:
                lines.append(f"   {snippet[:_SNIPPET_CHARS]}{'…' if len(snippet) > _SNIPPET_CHARS else ''}")
        else:
            lines.append(f"{idx}. {item}")
    return "\n".join(lines).strip()


def _run_firecrawl(
    subargs: list[str],
    cfg: dict[str, Any],
    runner: Any,
    which: Any,
    meta: dict[str, Any],
    **opts: Any,
) -> AdapterResult:
    started_at = time.monotonic()
    binary = str(cfg.get("binary") or "npx")
    bin_path = which(binary)
    if not bin_path:
        return AdapterResult(
            ok=False,
            adapter="firecrawl_cli",
            content="",
            error_code=ErrorCode.NOT_INSTALLED,
            error_message=f"{binary} executable not found on PATH",
            duration_ms=_elapsed_ms(started_at),
            meta=meta,
        )

    pkg = str(cfg.get("package") or _DEFAULT_PACKAGE)
    timeout_sec = max(1, int(opts.get("timeout_sec") or cfg.get("timeout_sec") or 60))
    cmd = [bin_path, "-y", pkg, *subargs]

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
            adapter="firecrawl_cli",
            content="",
            error_code=ErrorCode.TIMEOUT,
            error_message=f"firecrawl-cli timed out after {timeout_sec}s: {exc}",
            duration_ms=_elapsed_ms(started_at),
            meta=meta,
        )
    except OSError as exc:
        return AdapterResult(
            ok=False,
            adapter="firecrawl_cli",
            content="",
            error_code=ErrorCode.EXEC_ERROR,
            error_message=str(exc),
            duration_ms=_elapsed_ms(started_at),
            meta=meta,
        )

    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    combined = f"{stderr}\n{stdout}".strip()

    if proc.returncode != 0:
        code = (
            ErrorCode.BLOCKED_ANTIBOT
            if _BLOCKED_OR_QUOTA_RE.search(combined)
            else ErrorCode.EXEC_ERROR
        )
        return AdapterResult(
            ok=False,
            adapter="firecrawl_cli",
            content="",
            error_code=code,
            error_message=combined or f"firecrawl-cli exited with code {proc.returncode}",
            duration_ms=_elapsed_ms(started_at),
            meta={**meta, "returncode": proc.returncode},
        )

    if not stdout:
        return AdapterResult(
            ok=False,
            adapter="firecrawl_cli",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message="firecrawl-cli returned empty output",
            duration_ms=_elapsed_ms(started_at),
            meta=meta,
        )

    lowered_stdout = stdout.lower()
    if subargs[0] == "scrape" and any(marker in lowered_stdout for marker in INTERSTITIAL_MARKERS):
        return AdapterResult(
            ok=False,
            adapter="firecrawl_cli",
            content="",
            error_code=ErrorCode.BLOCKED_ANTIBOT,
            error_message="Blocked by anti-bot challenge page",
            duration_ms=_elapsed_ms(started_at),
            meta=meta,
        )

    start = re.search(r"^\{", stdout, re.MULTILINE)  # npm may print its own lines before the reply
    try:
        payload, _ = json.JSONDecoder().raw_decode(stdout[start.start():] if start else stdout)
    except json.JSONDecodeError as exc:
        payload = {"error": f"Reply is not valid JSON ({exc}): {stdout[:200]}"}
    reply = payload if isinstance(payload, dict) else {}
    node = reply["data"] if isinstance(reply.get("data"), dict) else reply
    page = reply.get("metadata") or node.get("metadata")
    page = page if isinstance(page, dict) else {}
    status = int(page.get("statusCode") or 0)
    text = str(reply.get("markdown") or node.get("markdown") or "")
    scrape = subargs[0] == "scrape"
    foreign = not text and "markdown" not in node if scrape else "data" not in reply
    if status >= 400:
        reply = {"error": f"HTTP {status}"}  # the site answered with an error page
    elif login_redirect(str(meta.get("url") or ""), str(page.get("url") or ""), text):
        reply = {"error": f"Redirected to a login page: {page['url'].split('?')[0]}"}
    elif reply and foreign and not reply.get("error") and not _is_empty_payload(payload):
        reply = {"error": f"Reply holds no {'page text' if scrape else 'results'}: {stdout[:200]}"}
    if reply.get("success") is False or reply.get("error"):
        err_msg = str(reply.get("error") or combined)
        # A 404 proves nothing here: some sites send it to this service for pages that open in a browser.
        code = ErrorCode.BLOCKED_ANTIBOT if _BLOCKED_OR_QUOTA_RE.search(err_msg) else ErrorCode.EXEC_ERROR
        return AdapterResult(
            ok=False,
            adapter="firecrawl_cli",
            content="",
            error_code=code,
            error_message=err_msg,
            duration_ms=_elapsed_ms(started_at),
            meta=meta,
        )
    if page.get("url"):
        meta = {**meta, "final_url": str(page["url"])}
    if subargs[0] == "search" and isinstance(reply.get("data"), dict):
        payload = {"data": reply["data"].get("web") or []}  # drop the tool adverts sent along
    if _is_empty_payload(payload):
        return AdapterResult(
            ok=False,
            adapter="firecrawl_cli",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message="firecrawl-cli returned empty payload",
            duration_ms=_elapsed_ms(started_at),
            meta=meta,
        )
    content = _format_json_content(payload, stdout)
    if subargs[0] == "search":
        hits = payload.get("data", payload) if isinstance(payload, dict) else payload
        if isinstance(hits, list):
            meta = {**meta, "count": len(hits)}

    if not content.strip() or (subargs[0] == "scrape" and visible_len(content) < _MIN_VISIBLE_CHARS):
        return AdapterResult(
            ok=False,
            adapter="firecrawl_cli",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message=f"firecrawl-cli got only {visible_len(content)} visible characters",
            duration_ms=_elapsed_ms(started_at),
            meta=meta,
        )
    if scrape and "html" not in str(page.get("contentType") or "html") and ESCAPED_RE.search(content):
        meta = {**meta, "warnings": altered_note("read through Firecrawl")}

    return AdapterResult(
        ok=True,
        adapter="firecrawl_cli",
        content=content.strip(),
        error_code=ErrorCode.OK,
        duration_ms=_elapsed_ms(started_at),
        meta=meta,
    )


def fetch(
    url: str,
    cfg: dict[str, Any],
    runner: Any = subprocess.run,
    which: Any = shutil.which,
    **opts: Any,
) -> AdapterResult:
    """Scrape a live copy (no cached page) using `npx -y firecrawl-cli@latest scrape <url>`."""
    return _run_firecrawl(["scrape", url, "--max-age", "0", "--json"], cfg, runner, which, {"url": url}, **opts)


def search(
    query: str,
    limit: int,
    cfg: dict[str, Any],
    runner: Any = subprocess.run,
    which: Any = shutil.which,
    **opts: Any,
) -> AdapterResult:
    """Search the web using `npx -y firecrawl-cli@latest search <query> --limit <n> --json --no-highlights`."""
    count = max(1, int(limit))
    return _run_firecrawl(
        # Highlights are raw page chunks full of image links; plain snippets say what the page is about.
        ["search", query, "--limit", str(count), "--json", "--no-highlights"],
        cfg,
        runner,
        which,
        {"query": query, "limit": count},
        **opts,
    )
