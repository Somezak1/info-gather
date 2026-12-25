"""Shared adapter contract types for gather."""

from __future__ import annotations

import os
import signal
import subprocess
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

DEFAULT_TERMINATE_GRACE_SEC = 3.0

# Text of bot-check pages that are served in place of the requested content.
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
)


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
