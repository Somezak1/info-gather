"""BrowserSkill (`bsk`) passive handoff sentinel and opt-in active reader."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import uuid
from typing import Any

from tools.gather.adapters.base import INTERSTITIAL_MARKERS, AdapterResult, ErrorCode, login_redirect, run_with_graceful_timeout

_AUTH_MARKERS = ("auth_required", "not logged in", "login required", "unauthorized")
_HUMAN_CHALLENGE_MARKERS = ("captcha", "human verification", "slider")
_ANTIBOT_RE = re.compile(
    r"\b(?:403|429)\b|too\s+many\s+requests|\bblocked\b|just\s+a\s+moment\.\.\.|cf-browser-verification",
    re.IGNORECASE,
)


# `bsk open` returns at the browser `load` event, before script-rendered pages have content.
_RENDER_WAIT_SEC = 3.0
# Real snapshots measured 1115+ characters; bot-check, login and loading pages 88-702.
_MIN_PAGE_CHARS = 900
_STUB_PAGE_CHARS = 6000  # longer pages are articles, even if one is about bot checks
_SHOWN_TEXT_RE = re.compile(r'(\w+) "((?:[^"\\]|\\.)*)"')  # snapshots read: @e1 link "Home"
_TITLE_ROLES = ("heading", "RootWebArea", "alert")  # body text and links may quote a bot-check phrase


def _elapsed_ms(started_at: float) -> int:
    return int((time.monotonic() - started_at) * 1000)


def _read_snapshot(stdout: str | None) -> tuple[str, str, bool]:
    """Return `(page_text, page_url, truncated)` from `bsk --json` output (non-JSON output is used as is)."""
    raw = (stdout or "").strip()
    try:
        reply = json.loads(raw)
        seen = reply.get("observation") or {}
    except (json.JSONDecodeError, AttributeError):
        return "" if raw.startswith("{") else raw, "", False  # a cut-off reply is not a page
    cut = bool(reply.get("truncated") or seen.get("truncated"))
    return str(seen.get("text") or "").strip(), str(reply.get("url") or seen.get("url") or ""), cut


def handoff(
    url: str,
    cfg: dict[str, Any],
    which: Any = shutil.which,
    **opts: Any,
) -> AdapterResult:
    """Passive terminal sentinel for pages requiring human browser action.

    NEVER spawns a subprocess or drives browser tabs automatically.
    """
    del opts
    started_at = time.monotonic()
    binary = str(cfg.get("binary") or "bsk")
    bsk_installed = bool(which(binary))
    if bsk_installed:
        hint = (
            f"Run `gather fetch \"{url}\" --via bsk` (or `{binary} open --no-focus {url}`) "
            "or complete verification manually in your logged-in browser."
        )
    else:
        hint = f"Open {url} in your logged-in browser manually (or install BrowserSkill `{binary}`)."

    return AdapterResult(
        ok=False,
        adapter="bsk_handoff",
        content="",
        error_code=ErrorCode.HUMAN_BROWSER_NEEDED,
        error_message=f"Human browser verification or login required for {url}",
        duration_ms=_elapsed_ms(started_at),
        meta={
            "url": url,
            "bsk_installed": bsk_installed,
            "hint": hint,
        },
        action_required="HUMAN_BROWSER",
    )


def fetch_active(
    url: str,
    cfg: dict[str, Any],
    runner: Any = subprocess.run,
    which: Any = shutil.which,
    **opts: Any,
) -> AdapterResult:
    """Opt-in read-only page capture via `bsk open --no-focus` (for explicit `--via bsk`)."""
    started_at = time.monotonic()
    binary = str(cfg.get("binary") or "bsk")
    bin_path = which(binary)
    if not bin_path:
        return AdapterResult(
            ok=False,
            adapter="bsk",
            content="",
            error_code=ErrorCode.NOT_INSTALLED,
            error_message=f"{binary} executable not found on PATH",
            duration_ms=_elapsed_ms(started_at),
            meta={"url": url},
        )

    timeout_sec = max(1, int(opts.get("timeout_sec") or cfg.get("timeout_sec") or 90))
    scope = str(opts.get("scope") or cfg.get("scope") or f"gather-{uuid.uuid4().hex[:8]}").strip()
    browser = str(
        opts.get("browser")
        or cfg.get("browser")
        or os.environ.get("GATHER_BSK_BROWSER")
        or ""
    ).strip()
    keep_session = bool(opts.get("keep_session", False))
    cmd = [
        bin_path,
        "open",
        "--json",
        "--no-focus",
        "--scope",
        scope,
        "--timeout-ms",
        str(timeout_sec * 1000),
    ]
    if browser:
        cmd.extend(["--browser", browser])
    cmd.append(url)

    def _close_scope() -> None:
        close_cmd = [bin_path, "close", "--scope", scope]
        try:
            runner(
                close_cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass

    should_close = not keep_session
    try:
        try:
            if runner is subprocess.run:
                proc = run_with_graceful_timeout(cmd, timeout_sec=timeout_sec + 5)
            else:
                proc = runner(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=timeout_sec + 5,
                    check=False,
                )
        except subprocess.TimeoutExpired as exc:
            return AdapterResult(
                ok=False,
                adapter="bsk",
                content="",
                error_code=ErrorCode.TIMEOUT,
                error_message=f"bsk timed out after {timeout_sec}s: {exc}",
                duration_ms=_elapsed_ms(started_at),
                meta={"url": url, "scope": scope},
            )
        except OSError as exc:
            should_close = False
            return AdapterResult(
                ok=False,
                adapter="bsk",
                content="",
                error_code=ErrorCode.EXEC_ERROR,
                error_message=str(exc),
                duration_ms=_elapsed_ms(started_at),
                meta={"url": url, "scope": scope},
            )

        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        combined = f"{stderr}\n{stdout}".strip()
        lowered_err = (stderr if proc.returncode == 0 else combined).lower()

        if any(marker in lowered_err for marker in _HUMAN_CHALLENGE_MARKERS):
            should_close = False
            return AdapterResult(
                ok=False,
                adapter="bsk",
                content="",
                error_code=ErrorCode.HUMAN_BROWSER_NEEDED,
                error_message=combined or f"Human browser challenge on {url}",
                duration_ms=_elapsed_ms(started_at),
                meta={"url": url, "returncode": proc.returncode, "scope": scope},
                action_required="HUMAN_BROWSER",
            )

        if any(marker in lowered_err for marker in _AUTH_MARKERS):
            should_close = False
            return AdapterResult(
                ok=False,
                adapter="bsk",
                content="",
                error_code=ErrorCode.AUTH_REQUIRED,
                error_message=combined or f"Login required for {url}",
                duration_ms=_elapsed_ms(started_at),
                meta={"url": url, "returncode": proc.returncode, "scope": scope},
            )

        if proc.returncode != 0:
            code = ErrorCode.BLOCKED_ANTIBOT if _ANTIBOT_RE.search(combined) else ErrorCode.EXEC_ERROR
            return AdapterResult(
                ok=False,
                adapter="bsk",
                content="",
                error_code=code,
                error_message=combined or f"bsk exited with code {proc.returncode}",
                duration_ms=_elapsed_ms(started_at),
                meta={"url": url, "returncode": proc.returncode, "scope": scope},
            )

        meta: dict[str, Any] = {"url": url, "scope": scope}
        content, page_url, truncated = _read_snapshot(proc.stdout)
        time.sleep(_RENDER_WAIT_SEC)
        try:
            settled = runner(
                [bin_path, "sync", "--json", "--full", "--scope", scope],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            rendered = _read_snapshot(settled.stdout) if settled.returncode == 0 else ("", "", False)
        except (OSError, subprocess.TimeoutExpired):
            rendered = ("", "", False)
        moved = bool(rendered[1]) and rendered[1] != page_url  # then the first snapshot shows the page before this one
        shown = _SHOWN_TEXT_RE.findall(rendered[0] if rendered[0] or moved else content)
        page_url = rendered[1] or page_url
        if rendered[0]:
            content, truncated = rendered[0], rendered[2]
        elif content:
            meta["warnings"] = ["bsk could not re-read the rendered page; content may be an early, incomplete snapshot"]

        if page_url:
            meta["final_url"] = page_url
        if truncated:
            meta.setdefault("warnings", []).append("The browser tool cut the page off; the end is missing")
        if login_redirect(url, page_url, " ".join(text for _, text in shown)):
            should_close = False
            return AdapterResult(
                ok=False,
                adapter="bsk",
                content="",
                error_code=ErrorCode.AUTH_REQUIRED,
                error_message=f"The browser was sent to a login page: {page_url.split('?')[0]}",
                duration_ms=_elapsed_ms(started_at),
                meta={"url": url, "scope": scope},
            )
        if re.search(r'progressbar "Loading', content):
            meta.setdefault("warnings", []).append("Part of the page was still loading when it was read; fetch it again if text is missing")

        if len(content) < _MIN_PAGE_CHARS:
            return AdapterResult(
                ok=False,
                adapter="bsk",
                content="",
                error_code=ErrorCode.EMPTY,
                error_message=(
                    f"bsk got only {len(content)} characters (bot-check, login or loading page)"
                    if content or not stdout else f"bsk sent no page text: {stdout[:200]}"
                ),
                duration_ms=_elapsed_ms(started_at),
                meta={"url": url, "scope": scope},
            )
        titles = " ".join(text for role, text in shown if role in _TITLE_ROLES).lower()
        if len(content) < _STUB_PAGE_CHARS and any(marker in titles for marker in INTERSTITIAL_MARKERS):
            return AdapterResult(
                ok=False,
                adapter="bsk",
                content="",
                error_code=ErrorCode.BLOCKED_ANTIBOT,
                error_message="The browser shows a bot-check or crash page",
                duration_ms=_elapsed_ms(started_at),
                meta={"url": url, "scope": scope},
            )

        return AdapterResult(
            ok=True,
            adapter="bsk",
            content=content,
            error_code=ErrorCode.OK,
            duration_ms=_elapsed_ms(started_at),
            meta=meta,
        )
    finally:
        if should_close:
            _close_scope()
