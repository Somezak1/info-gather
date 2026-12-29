"""Shared adapter contract types for gather."""

from __future__ import annotations

import os
import re
import signal
import subprocess
from dataclasses import dataclass, field
from enum import Enum
from typing import Any
from urllib.parse import urlparse

DEFAULT_TERMINATE_GRACE_SEC = 3.0

# Text of bot-check and crash pages that are served in place of the requested content.
INTERSTITIAL_MARKERS = (
    "just a moment...",
    "cf-browser-verification",
    "checking your browser",
    "enable javascript and cookies to continue",
    "verifying your browser",
    "making sure you're not a bot",
    "requires a quick verification",
    # the same checks as a Chinese-language browser shows them
    "正在检查浏览器",
    "正在确认你是不是机器人",
    # a script-heavy site's crash page, served with status 200
    "something went wrong and this page crashed",
)
# One word may stand before or after "login" (ServiceLogin, user-login); longer slugs are article titles.
_LOGIN_SEGMENT_RE = re.compile(
    r"(?:\w+:)?(?:[a-z]+[-_]?)?(?:log|sign)[-_]?in(?:[-_]page)?(?:\.\w+)?|authwall", re.IGNORECASE
)
_LOGIN_PATH_RE = re.compile(r"/sessions?/new\b|/oauth2?/(?:.*/)?authorize\b", re.IGNORECASE)


def login_redirect(requested: str, final: str) -> bool:
    """True when the site sent its login page (judged by URL) instead of the requested page."""

    def is_login(url: str) -> bool:
        parsed = urlparse(url)
        parts = [*(parsed.hostname or "").split("."), *parsed.path.split("/")]
        return bool(_LOGIN_PATH_RE.search(parsed.path)) or any(_LOGIN_SEGMENT_RE.fullmatch(part) for part in parts)

    return is_login(final) and not is_login(requested)


def visible_len(markdown: str) -> int:
    """Count non-whitespace characters, ignoring images and link targets."""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", markdown)
    return len(re.sub(r"\s+|(?<=\])\([^)]*\)", "", text))


def run_with_graceful_timeout(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout_sec: float,
    grace_sec: float = DEFAULT_TERMINATE_GRACE_SEC,
) -> subprocess.CompletedProcess[str]:
    """Run a command in its own process group and send SIGTERM before SIGKILL on timeout."""
    use_new_session = os.name != "nt"
    proc = subprocess.Popen(
        cmd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=use_new_session,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        try:
            if use_new_session:
                os.killpg(proc.pid, signal.SIGTERM)
            else:
                proc.terminate()
        except OSError:
            pass
        try:
            stdout, stderr = proc.communicate(timeout=grace_sec)
        except subprocess.TimeoutExpired:
            try:
                if use_new_session:
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            except OSError:
                pass
            stdout, stderr = proc.communicate()
        raise subprocess.TimeoutExpired(
            cmd=cmd,
            timeout=timeout_sec,
            output=stdout,
            stderr=stderr,
        ) from None
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout=stdout, stderr=stderr)


class ErrorCode(str, Enum):
    """Structured error codes returned by gather adapters."""

    OK = "OK"
    NOT_INSTALLED = "NOT_INSTALLED"
    BLOCKED_ANTIBOT = "BLOCKED_ANTIBOT"
    RISK_CONTROL = "RISK_CONTROL"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    HUMAN_BROWSER_NEEDED = "HUMAN_BROWSER_NEEDED"
    TIMEOUT = "TIMEOUT"
    EMPTY = "EMPTY"
    NOT_FOUND = "NOT_FOUND"
    EXEC_ERROR = "EXEC_ERROR"
    WRITE_FORBIDDEN = "WRITE_FORBIDDEN"

    def __str__(self) -> str:
        return self.value


@dataclass
class AdapterResult:
    """Normalized execution result produced by any gather adapter."""

    ok: bool
    adapter: str
    content: str
    error_code: ErrorCode
    error_message: str | None = None
    duration_ms: int = 0
    meta: dict[str, Any] = field(default_factory=dict)
    action_required: str | None = None
