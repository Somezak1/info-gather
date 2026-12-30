"""External Firecrawl CLI adapter (`npx -y firecrawl-cli@latest`)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from typing import Any

from tools.gather.adapters.base import INTERSTITIAL_MARKERS, AdapterResult, ErrorCode, login_redirect, visible_len

_DEFAULT_PACKAGE = "firecrawl-cli@latest"
_MIN_VISIBLE_CHARS = 40  # same floor as the rendered-browser step
_SNIPPET_CHARS = 300
_ESCAPED_RE = re.compile(r"\\[_*]")  # the Markdown step writes `max_retries` as `max\_retries`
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
    scrape = subargs[0] == "scrape"
    reply = payload if isinstance(payload, dict) else {"data": payload}
    data = reply.get("data")
    node = data if isinstance(data, dict) else reply
    page = reply.get("metadata") or node.get("metadata")
    page = page if isinstance(page, dict) else {}
    status = int(page.get("statusCode") or 0)
    if scrape:
        content = str(reply.get("markdown") or node.get("markdown") or "").strip()
    else:
        hits = data.get("web") if isinstance(data, dict) else data  # leaves out the tool adverts sent along
        hits = hits if isinstance(hits, list) else []
        content = _format_search_list(hits)
        meta = {**meta, "count": len(hits)}
    error = "" if reply.get("success") is not False else combined
    if status >= 400:
        error = f"HTTP {status}"  # the site answered with an error page
    elif login_redirect(str(meta.get("url") or ""), str(page.get("url") or ""), content):
        error = f"Redirected to a login page: {page['url'].split('?')[0]}"
    elif reply.get("error"):
        error = str(reply["error"])
    elif reply and "markdown" not in reply and "data" not in reply:
        error = f"Reply holds no {'page text' if scrape else 'results'}: {stdout[:200]}"
    if error:
        # A 404 proves nothing here: some sites send it to this service for pages that open in a browser.
        return AdapterResult(
            ok=False,
            adapter="firecrawl_cli",
            content="",
            error_code=ErrorCode.BLOCKED_ANTIBOT if _BLOCKED_OR_QUOTA_RE.search(error) else ErrorCode.EXEC_ERROR,
            error_message=error,
            duration_ms=_elapsed_ms(started_at),
            meta=meta,
        )
    if page.get("url"):
        meta = {**meta, "final_url": str(page["url"])}
    if not content or (scrape and visible_len(content) < _MIN_VISIBLE_CHARS):
        return AdapterResult(
            ok=False,
            adapter="firecrawl_cli",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message=f"firecrawl-cli got only {visible_len(content)} visible characters",
            duration_ms=_elapsed_ms(started_at),
            meta=meta,
        )
    if scrape and "html" not in str(page.get("contentType") or "html") and _ESCAPED_RE.search(content):
        meta = {**meta, "warnings": ["This file went through a Markdown step; symbols and indentation may be altered"]}

    return AdapterResult(
        ok=True,
        adapter="firecrawl_cli",
        content=content,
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
