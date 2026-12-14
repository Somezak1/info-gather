"""BrowserSkill (`bsk`) passive handoff sentinel and opt-in active reader."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
import uuid
from typing import Any

from tools.gather.adapters.base import AdapterResult, ErrorCode, run_with_graceful_timeout

_AUTH_MARKERS = ("auth_required", "not logged in", "login required", "unauthorized")
_HUMAN_CHALLENGE_MARKERS = ("captcha", "human verification", "slider")
_ANTIBOT_RE = re.compile(
    r"\b(?:403|429)\b|too\s+many\s+requests|\bblocked\b|just\s+a\s+moment\.\.\.|cf-browser-verification",
    re.IGNORECASE,
)


def _elapsed_ms(started_at: float) -> int:
    return int((time.monotonic() - started_at) * 1000)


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

        if not stdout:
            return AdapterResult(
                ok=False,
                adapter="bsk",
                content="",
                error_code=ErrorCode.EMPTY,
                error_message="bsk returned empty output",
                duration_ms=_elapsed_ms(started_at),
                meta={"url": url, "scope": scope},
            )

        return AdapterResult(
            ok=True,
            adapter="bsk",
            content=stdout,
            error_code=ErrorCode.OK,
            duration_ms=_elapsed_ms(started_at),
            meta={"url": url, "scope": scope},
        )
    finally:
        if should_close:
            _close_scope()
