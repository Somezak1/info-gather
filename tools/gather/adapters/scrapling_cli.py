"""Scrapling adapter (`scrapling_http` and `scrapling_stealth`): runs `page_reader.py` with Scrapling's own Python."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from tools.gather.adapters.base import (
    GARBLED_MIN,
    INTERSTITIAL_MARKERS,
    AdapterResult,
    ErrorCode,
    garbled_note,
    login_redirect,
    run_with_graceful_timeout,
    visible_len,
)

_READER = Path(__file__).with_name("page_reader.py")
_SHORT_CHECK_RE = re.compile(r"\b(?:403|429)\b|人机验证")  # in a text of a few lines
_INTERSTITIAL_BODY_LIMIT = 4000  # a longer page is an article that may mention such a check
# Thinner pages are mostly error, login, loading or bot-check stubs; the rendered-browser step decides.
_MIN_VISIBLE_CHARS = {"scrapling_http": 400, "scrapling_stealth": 40}
_STATUS_CODES = {
    403: ErrorCode.BLOCKED_ANTIBOT,
    429: ErrorCode.BLOCKED_ANTIBOT,
    404: ErrorCode.NOT_FOUND,
    410: ErrorCode.NOT_FOUND,
}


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


def resolve_python(cfg: dict[str, Any], which: Any = shutil.which) -> str | None:
    """Return the Python of the environment that Scrapling is installed in; its command is a link into it."""
    binary = resolve_binary(cfg, which=which)
    return str(Path(binary).resolve().with_name("python")) if binary else None


def _read_page(
    adapter: str,
    url: str,
    cfg: dict[str, Any],
    options: dict[str, Any],
    timeout_sec: int,
    runner: Any,
    which: Any,
    opts: dict[str, Any],
) -> AdapterResult:
    started_at = time.monotonic()

    def result(code: ErrorCode, message: str | None = None, content: str = "", **meta: Any) -> AdapterResult:
        return AdapterResult(
            ok=code == ErrorCode.OK,
            adapter=adapter,
            content=content,
            error_code=code,
            error_message=message,
            duration_ms=int((time.monotonic() - started_at) * 1000),
            meta={"url": url, **meta},
        )

    python = resolve_python(cfg, which=which)
    if not python:
        return result(ErrorCode.NOT_INSTALLED, "scrapling executable not found")
    job = {
        "url": url,
        "browser": adapter == "scrapling_stealth",
        "options": options,
        "ai_targeted": bool(opts.get("ai_targeted", cfg.get("ai_targeted", True))),
    }
    cmd = [python, "-I", str(_READER), json.dumps(job)]
    try:
        if runner is subprocess.run:
            proc = run_with_graceful_timeout(cmd, timeout_sec=timeout_sec + 5)
        else:
            proc = runner(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout_sec + 5, check=False)
    except subprocess.TimeoutExpired:
        return result(ErrorCode.TIMEOUT, f"scrapling timed out after {timeout_sec}s")
    except FileNotFoundError:
        return result(ErrorCode.NOT_INSTALLED, f"No Python next to the scrapling command ({python}); install Scrapling as `gather doctor` says")
    except OSError as exc:
        return result(ErrorCode.EXEC_ERROR, str(exc))
    try:
        page = json.loads((proc.stdout or "").strip().splitlines()[-1])
        status = int(page["status"])
    except (IndexError, KeyError, TypeError, ValueError):
        lines = (proc.stderr or "").strip().splitlines()  # the last line names the cause
        return result(ErrorCode.EXEC_ERROR, lines[-1] if lines else f"scrapling exited with code {proc.returncode}")

    final_url, text = str(page["url"]), str(page.get("text") or "")
    if status >= 400:
        return result(_STATUS_CODES.get(status, ErrorCode.EXEC_ERROR), f"HTTP {status}")
    if page.get("error"):
        return result(ErrorCode.EMPTY, page["error"])
    if page.get("plain"):
        if not text.strip():
            return result(ErrorCode.EMPTY, "Empty plain-text response")
        text = f"# {urlparse(url).netloc}\n\nSource: {url}\n\n" + text.strip("\r\n")
    else:
        checked = len(text) < _INTERSTITIAL_BODY_LIMIT and any(marker in text.lower() for marker in INTERSTITIAL_MARKERS)
        if checked or (len(text) < 300 and _SHORT_CHECK_RE.search(text)):
            return result(ErrorCode.BLOCKED_ANTIBOT, "Blocked by anti-bot challenge page")
        if login_redirect(url, final_url, text):
            return result(ErrorCode.EMPTY, f"Redirected to a login page: {final_url.split('?')[0]}")
        if (visible := visible_len(text)) < _MIN_VISIBLE_CHARS[adapter]:
            return result(ErrorCode.EMPTY, f"scrapling got only {visible} visible characters")
        if adapter == "scrapling_http" and (garbled := text.count("\ufffd")) >= GARBLED_MIN:  # a browser guesses the encoding better
            return result(ErrorCode.EMPTY, f"scrapling garbled {garbled} characters (unknown text encoding)", browser_next=True)
    return result(
        ErrorCode.OK,
        content=text,
        final_url=final_url,
        plain=bool(page.get("plain")),
        folded=page.get("folded"),
        warnings=garbled_note(int(page.get("lost") or 0), "page"),
    )


def fetch_http(url: str, cfg: dict[str, Any], runner: Any = subprocess.run, which: Any = shutil.which, **opts: Any) -> AdapterResult:
    """Fetch a URL with one HTTP request that looks like a browser's."""
    timeout_sec = max(1, int(opts.get("timeout_sec") or cfg.get("timeout_sec") or 60))
    options = {
        "impersonate": [name.strip() for name in str(opts.get("impersonate") or cfg.get("impersonate") or "chrome").split(",")],
        "timeout": timeout_sec,
        "follow_redirects": True,
    }
    return _read_page("scrapling_http", url, cfg, options, timeout_sec, runner, which, opts)


def fetch_stealth(url: str, cfg: dict[str, Any], runner: Any = subprocess.run, which: Any = shutil.which, **opts: Any) -> AdapterResult:
    """Fetch a URL with Scrapling's stealth browser, which also passes Cloudflare's check."""
    timeout_sec = max(1, int(opts.get("timeout_sec") or cfg.get("timeout_sec") or 60))
    options: dict[str, Any] = {"network_idle": True, "solve_cloudflare": True, "timeout": timeout_sec * 1000}
    for name, default in (("pierce_shadow", False), ("disable_resources", False), ("block_ads", True)):
        options[name] = bool(opts.get(name, cfg.get(name, default)))
    if wait_selector := str(opts.get("wait_selector") or cfg.get("wait_selector") or "").strip():
        options["wait_selector"] = wait_selector
    if wait_ms := int(opts.get("wait_ms") or cfg.get("wait_ms") or 0):
        options["wait"] = wait_ms
    return _read_page("scrapling_stealth", url, cfg, options, timeout_sec, runner, which, opts)
