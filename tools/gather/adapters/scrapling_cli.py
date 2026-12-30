"""External Scrapling CLI adapter (`scrapling_http` and `scrapling_stealth`)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from tools.gather.adapters import folded_parts, http_basic
from tools.gather.adapters.base import (
    GARBLED_MIN,
    INTERSTITIAL_MARKERS as _INTERSTITIAL_MARKERS,
    AdapterResult,
    ErrorCode,
    login_redirect,
    run_with_graceful_timeout,
    visible_len,
)

_STDIO_URL_TOKEN_RE = re.compile(
    r"<(?:GET|POST|PUT|DELETE|HEAD|OPTIONS|PATCH)\s+[^>]+>",
    re.IGNORECASE,
)
_STDIO_BARE_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_STDIO_FETCHED_STATUS_RE = re.compile(r"\bfetched\s*\(\s*(\d{3})\s*\)", re.IGNORECASE)
_STDIO_FETCHED_URL_RE = re.compile(r"\bfetched\s*\(\s*\d{3}\s*\)\s*<\w+\s+(\S+)>", re.IGNORECASE)
_STDIO_FETCHED_200_RE = re.compile(r"\bfetched\s*\(\s*200\s*\)", re.IGNORECASE)
_STDIO_FETCHED_ANTIBOT_RE = re.compile(
    r"\bfetched\s*\(\s*(?:403|429)\s*\)",
    re.IGNORECASE,
)
_STDIO_ANTIBOT_RE = re.compile(
    r"\b(?:403|429)\b|too\s+many\s+requests|\bforbidden\b|access\s+denied",
    re.IGNORECASE,
)
_BODY_HTTP_STATUS_RE = re.compile(
    r"\bhttp\s*(?:error\s*)?(?:403|429)\b"
    r"|\b(?:403|429)\s+(?:forbidden|error|too\s+many\s+requests)\b"
    r"|status(?:\s+code)?[:\s]+(?:403|429)\b",
    re.IGNORECASE,
)
_SHORT_BODY_STATUS_RE = re.compile(r"\b(?:403|429)\b|人机验证")
_SHORT_BODY_LIMIT = 300
_INTERSTITIAL_BODY_LIMIT = 4000
# Thinner pages are mostly error, login, loading or bot-check stubs; the rendered-browser step decides.
_MIN_VISIBLE_CHARS = {"scrapling_http": 400, "scrapling_stealth": 40}
_JSON_BODY_RE = re.compile(r'\{\s*["}].*\}\s*|\[\s*[\[{"\d\]-].*\]\s*', re.DOTALL)  # the end tells it from "[1] a footnote"
ESCAPED_RE = re.compile(r"\\[_*]")  # the Markdown step writes `max_retries` as `max\_retries`
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")


def _elapsed_ms(started_at: float) -> int:
    return int((time.monotonic() - started_at) * 1000)


_RAW_PATH_RE = re.compile(r"/raw/", re.IGNORECASE)  # paste sites serve plain text there, without a file extension


def _looks_plain(url: str) -> bool:
    path = urlparse(url).path
    return bool(http_basic.PLAIN_FILE_RE.search(path) or _RAW_PATH_RE.search(path))


_FOLDED_UNKNOWN = (
    "Folded parts of the page (closed answers, other tabs), if any, are not included; `--via firecrawl_cli` keeps them."
)


def altered_note(cause: Any) -> list[str]:
    return [f"Could not read this file verbatim ({cause}); symbols and indentation may be altered"]


def is_converted_file(url: str, body: str) -> bool:
    """True when `body` reads like a text file that went through the Markdown step, not like a web page."""
    if _JSON_BODY_RE.fullmatch(body):
        return True
    linked, escaped = "](" in body, bool(ESCAPED_RE.search(body))  # practically every web page has a link
    return (escaped or not linked) if _looks_plain(url) else (escaped and not linked)


def _same_text(converted: str, verbatim: str) -> bool:
    """True when both are the same document, i.e. the second request was not answered with something else."""

    def pairs(text: str) -> list[tuple[str, str]]:  # single words such as "is" stand in every text
        words = re.findall(r"\w+", text)
        return list(zip(words, words[1:]))

    sample, known = pairs(converted.replace("\\", ""))[:50], set(pairs(verbatim))
    return bool(sample) and sum(pair in known for pair in sample) * 2 >= len(sample)


def _read_as_is(url: str, cfg: dict[str, Any]) -> tuple[AdapterResult | None, list[str]]:
    """Read a non-HTML file verbatim; Scrapling's Markdown step breaks JSON and drops indentation.

    Returns `(verbatim_result, warnings_for_the_converted_copy)`.
    """
    res = http_basic.fetch(url, cfg)
    if res.ok:
        return (replace(res, adapter="scrapling_http"), []) if res.meta.get("plain") else (None, [])
    return None, altered_note(res.error_code)


def resolve_binary(cfg: dict[str, Any], which: Any = shutil.which) -> str | None:
    """Resolve the Scrapling binary from configured path or PATH fallback."""
    raw_bin = cfg.get("binary", "~/.local/bin/scrapling")
    if raw_bin:
        raw_str = str(raw_bin)
        expanded = os.path.expanduser(raw_str)
        if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return expanded
        if os.sep not in raw_str and not raw_str.startswith("~") and "fallback_binary" not in cfg:
            found = which(raw_str)
            if found:
                return found

    fallback = cfg.get("fallback_binary", "scrapling")
    if fallback:
        return which(str(fallback))
    return None


def _is_antibot_blocked(
    stdout: str,
    stderr: str,
    content: str,
    returncode: int = 0,
) -> bool:
    stdio = f"{stderr}\n{stdout}"
    stdio_sanitized = _STDIO_URL_TOKEN_RE.sub("", stdio)
    fetched_200 = (
        returncode == 0
        and bool(_STDIO_FETCHED_200_RE.search(stdio_sanitized))
        and not _STDIO_FETCHED_ANTIBOT_RE.search(stdio_sanitized)
        and bool(content.strip())
    )
    if fetched_200:
        stdio_sanitized = _STDIO_BARE_URL_RE.sub("", stdio_sanitized)

    stdio_lower = stdio_sanitized.lower()
    stripped = content.strip()
    content_lower = stripped.lower()
    if any(marker in stdio_lower for marker in _INTERSTITIAL_MARKERS):
        return True
    if (not fetched_200 or len(stripped) < _INTERSTITIAL_BODY_LIMIT) and any(
        marker in content_lower for marker in _INTERSTITIAL_MARKERS
    ):
        return True
    if _STDIO_FETCHED_ANTIBOT_RE.search(stdio_sanitized):
        return True
    if _STDIO_ANTIBOT_RE.search(stdio_sanitized):
        return True
    # Avoid rejecting full HTTP 200 technical docs that discuss "HTTP 403/429" codes.
    if (not fetched_200 or len(stripped) < _SHORT_BODY_LIMIT) and _BODY_HTTP_STATUS_RE.search(stripped):
        return True
    if stripped and len(stripped) < _SHORT_BODY_LIMIT and _SHORT_BODY_STATUS_RE.search(stripped):
        return True
    return False


def _run_scrapling(
    adapter_name: str,
    url: str,
    cfg: dict[str, Any],
    build_cmd: Callable[[str, str], list[str]],
    timeout_sec: int,
    runner: Any,
    which: Any,
) -> AdapterResult:
    started_at = time.monotonic()
    bin_path = resolve_binary(cfg, which=which)
    if not bin_path:
        return AdapterResult(
            ok=False,
            adapter=adapter_name,
            content="",
            error_code=ErrorCode.NOT_INSTALLED,
            error_message="scrapling executable not found",
            duration_ms=_elapsed_ms(started_at),
            meta={"url": url},
        )

    fd, tmp_md_path = tempfile.mkstemp(prefix="gather_scrapling_", suffix=".md")
    os.close(fd)
    tmp_path = Path(tmp_md_path)

    try:
        cmd = build_cmd(bin_path, tmp_md_path)
        try:
            proc_timeout = timeout_sec + 5
            if runner is subprocess.run:
                proc = run_with_graceful_timeout(cmd, timeout_sec=proc_timeout)
            else:
                proc = runner(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=proc_timeout,
                    check=False,
                )
        except subprocess.TimeoutExpired as exc:
            return AdapterResult(
                ok=False,
                adapter=adapter_name,
                content="",
                error_code=ErrorCode.TIMEOUT,
                error_message=f"scrapling timed out after {timeout_sec}s: {exc}",
                duration_ms=_elapsed_ms(started_at),
                meta={"url": url},
            )
        except OSError as exc:
            return AdapterResult(
                ok=False,
                adapter=adapter_name,
                content="",
                error_code=ErrorCode.EXEC_ERROR,
                error_message=str(exc),
                duration_ms=_elapsed_ms(started_at),
                meta={"url": url},
            )

        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        combined = f"{stderr}\n{stdout}".strip()
        file_content = tmp_path.read_text(encoding="utf-8", errors="replace") if tmp_path.is_file() else ""

        if _is_antibot_blocked(stdout, stderr, file_content, returncode=proc.returncode):
            return AdapterResult(
                ok=False,
                adapter=adapter_name,
                content="",
                error_code=ErrorCode.BLOCKED_ANTIBOT,
                error_message=combined or "Blocked by anti-bot challenge or HTTP 403/429",
                duration_ms=_elapsed_ms(started_at),
                meta={"url": url, "returncode": proc.returncode},
            )

        if proc.returncode != 0:
            return AdapterResult(
                ok=False,
                adapter=adapter_name,
                content="",
                error_code=ErrorCode.EXEC_ERROR,
                error_message=combined or f"scrapling exited with code {proc.returncode}",
                duration_ms=_elapsed_ms(started_at),
                meta={"url": url, "returncode": proc.returncode},
            )

        # Scrapling exits 0 and saves the error page for 4xx/5xx, so trust the status it logged.
        statuses = _STDIO_FETCHED_STATUS_RE.findall(combined)
        if statuses and int(statuses[-1]) >= 400:
            return AdapterResult(
                ok=False,
                adapter=adapter_name,
                content="",
                error_code=ErrorCode.NOT_FOUND if statuses[-1] in ("404", "410") else ErrorCode.EXEC_ERROR,
                error_message=f"HTTP {statuses[-1]}",
                duration_ms=_elapsed_ms(started_at),
                meta={"url": url},
            )

        clean_content = file_content.strip()
        final_urls = _STDIO_FETCHED_URL_RE.findall(combined)
        if final_urls and login_redirect(url, final_urls[-1], clean_content):
            return AdapterResult(
                ok=False,
                adapter=adapter_name,
                content="",
                error_code=ErrorCode.EMPTY,
                error_message=f"Redirected to a login page: {final_urls[-1].split('?')[0]}",
                duration_ms=_elapsed_ms(started_at),
                meta={"url": url},
            )

        visible = visible_len(clean_content)
        if visible < _MIN_VISIBLE_CHARS[adapter_name]:
            return AdapterResult(
                ok=False,
                adapter=adapter_name,
                content="",
                error_code=ErrorCode.EMPTY,
                error_message=f"scrapling got only {visible} visible characters",
                duration_ms=_elapsed_ms(started_at),
                meta={"url": url},
            )

        return AdapterResult(
            ok=True,
            adapter=adapter_name,
            content=clean_content,
            error_code=ErrorCode.OK,
            duration_ms=_elapsed_ms(started_at),
            meta={"url": url, **({"final_url": final_urls[-1]} if final_urls else {})},
        )
    finally:
        # Always remove temporary markdown output, even on timeout or failure.
        tmp_path.unlink(missing_ok=True)


def fetch_http(
    url: str,
    cfg: dict[str, Any],
    runner: Any = subprocess.run,
    which: Any = shutil.which,
    **opts: Any,
) -> AdapterResult:
    """Fetch a URL using `scrapling extract get` with TLS impersonation and optional `--ai-targeted`."""
    impersonate = str(opts.get("impersonate") or cfg.get("impersonate") or "chrome")
    timeout_sec = max(1, int(opts.get("timeout_sec") or cfg.get("timeout_sec") or 60))
    ai_targeted = bool(opts.get("ai_targeted", cfg.get("ai_targeted", True)))
    looks_plain = _looks_plain(url)
    altered: list[str] = []
    if looks_plain:
        as_is, altered = _read_as_is(url, cfg)
        if as_is is not None:
            return as_is

    def build_cmd(bin_path: str, tmp_md_path: str) -> list[str]:
        cmd = [
            bin_path,
            "extract",
            "get",
            url,
            tmp_md_path,
        ]
        if ai_targeted:
            cmd.append("--ai-targeted")
        cmd.extend(
            [
                "--impersonate",
                impersonate,
                "--timeout",
                str(timeout_sec),
            ]
        )
        return cmd

    res = _run_scrapling(
        adapter_name="scrapling_http",
        url=url,
        cfg=cfg,
        build_cmd=build_cmd,
        timeout_sec=timeout_sec,
        runner=runner,
        which=which,
    )
    if not res.ok:
        return res
    body = res.content
    # It reads pages as UTF-8 unless the header names a charset, and then drops all text after the first character
    # that this charset lacks. A browser decodes such pages correctly.
    garbled = body.count("\ufffd")
    if garbled >= GARBLED_MIN or (_CJK_RE.search(body) and http_basic.outside_its_charset(url, cfg)):
        what = f"garbled {garbled} characters" if garbled >= GARBLED_MIN else "may have cut off the text"
        return replace(
            res,
            ok=False,
            content="",
            error_code=ErrorCode.EMPTY,
            error_message=f"scrapling {what} (old text encoding)",
            meta={"url": url, "browser_next": True},
        )
    converted = is_converted_file(url, body)
    if converted and not looks_plain:
        as_is, altered = _read_as_is(url, cfg)  # maybe a text file with an unusual address
        if as_is is not None and _same_text(body, as_is.content):
            return as_is
        if as_is is not None:
            altered = altered_note("a direct request got a different answer")
    if converted and altered:
        res.meta["warnings"] = altered
    return res


def fetch_page(url: str, cfg: dict[str, Any], **opts: Any) -> AdapterResult:
    """`fetch_http` plus the folded parts of the page, which `--ai-targeted` removes together with real hidden junk."""
    res = fetch_http(url, cfg, **opts)
    if not res.ok or not opts.get("ai_targeted", cfg.get("ai_targeted", True)):
        return res
    if res.meta.get("plain") or res.meta.get("warnings"):  # a file, not a page
        return res
    html = http_basic.read_html(res.meta.get("final_url") or url, cfg)
    text = folded_parts.folded_parts(html, res.content) if html else None
    if text is None:
        res.meta["folded"] = f"> {_FOLDED_UNKNOWN}"
    elif text:
        res.meta["folded"] = f"{folded_parts.HEADING}\n\n{text}"
    return res


def fetch_stealth(
    url: str,
    cfg: dict[str, Any],
    runner: Any = subprocess.run,
    which: Any = shutil.which,
    **opts: Any,
) -> AdapterResult:
    """Fetch a URL using `scrapling extract fetch` with Cloudflare solver and config-driven flags."""
    timeout_sec = max(1, int(opts.get("timeout_sec") or cfg.get("timeout_sec") or 60))
    timeout_ms = timeout_sec * 1000
    ai_targeted = bool(opts.get("ai_targeted", cfg.get("ai_targeted", True)))
    pierce_shadow = bool(opts.get("pierce_shadow", cfg.get("pierce_shadow", False)))
    disable_resources = bool(opts.get("disable_resources", cfg.get("disable_resources", False)))
    block_ads = bool(opts.get("block_ads", cfg.get("block_ads", False)))
    wait_selector = str(opts.get("wait_selector") or cfg.get("wait_selector") or "").strip()
    wait_ms = int(opts.get("wait_ms") or cfg.get("wait_ms") or 0)

    def build_cmd(bin_path: str, tmp_md_path: str) -> list[str]:
        cmd = [
            bin_path,
            "extract",
            "fetch",
            url,
            tmp_md_path,
        ]
        if ai_targeted:
            cmd.append("--ai-targeted")
        cmd.extend(
            [
                "--network-idle",
                "--solve-cloudflare",
                "--timeout",
                str(timeout_ms),
            ]
        )
        if pierce_shadow:
            cmd.append("--pierce-shadow")
        if disable_resources:
            cmd.append("--disable-resources")
        if block_ads:
            cmd.append("--block-ads")
        if wait_selector:
            cmd.extend(["--wait-selector", wait_selector])
        if wait_ms > 0:
            cmd.extend(["--wait", str(wait_ms)])
        return cmd

    res = _run_scrapling(
        adapter_name="scrapling_stealth",
        url=url,
        cfg=cfg,
        build_cmd=build_cmd,
        timeout_sec=timeout_sec,
        runner=runner,
        which=which,
    )
    if res.ok and is_converted_file(url, res.content):
        res.meta["warnings"] = altered_note("read through the browser")
    elif res.ok and ai_targeted:
        res.meta["folded"] = f"> {_FOLDED_UNKNOWN}"
    return res
