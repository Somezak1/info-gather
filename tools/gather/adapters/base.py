"""Shared adapter contract types for gather."""

from __future__ import annotations

import codecs
import os
import re
import signal
import subprocess
from dataclasses import dataclass, field
from enum import Enum
from typing import Any
from urllib.parse import unquote, urlparse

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
    "detected unusual activity from your computer network",
    # the same checks as a Chinese-language browser shows them
    "正在检查浏览器",
    "正在确认你是不是机器人",
    # a script-heavy site's crash page, served with status 200
    "something went wrong and this page crashed",
)
# One word may stand before "login" (ServiceLogin, user-login), but "design-in" is no login; longer slugs are titles.
_LOGIN_SEGMENT_RE = re.compile(
    r"(?:\w+:)?(?![a-z]*(?:de|as|con|co)sign[-_]?in|(?:ana|cata|dia|back|b)log[-_]?in)(?:[a-z]+[-_]?)?(?:log|sign)[-_]?in(?:[-_]page)?(?:\.\w+)?"
    r"|authwall",
    re.IGNORECASE,
)
_LOGIN_PAGE_MAX_CHARS = 3000  # longer pages at such an address are articles about logging in
_LOGIN_PATH_RE = re.compile(r"/sessions?/new\b|/oauth2?/(?:.*/)?authorize\b", re.IGNORECASE)


def login_redirect(requested: str, final: str, text: str) -> bool:
    """True when the site sent its login page (judged by address and length) instead of the requested page."""

    def is_login(url: str) -> bool:
        parsed = urlparse(url)
        parts = [*(parsed.hostname or "").split("."), *parsed.path.split("/")]
        return bool(_LOGIN_PATH_RE.search(parsed.path)) or any(_LOGIN_SEGMENT_RE.fullmatch(part) for part in parts)

    return is_login(final) and not is_login(requested) and visible_len(text) <= _LOGIN_PAGE_MAX_CHARS


# "/", "/en", "/zh-cn/", but not "/ai/" or "/it-ops/"
_HOME_PATH_RE = re.compile(
    r"/?(?:(?:ar|cn|de|en|es|fr|it|ja|jp|ko|kr|nl|pl|pt|ru|th|tr|vi|zh)(?:[-_](?:[a-z]{2}|hans|hant))?/?)?", re.IGNORECASE
)


def other_page(requested: str, final: str) -> str | None:
    """Tell a real redirect from a cosmetic one: `"home"`, `"other"`, or None for the same page."""

    def key(url: str) -> tuple[str, str]:
        parsed = urlparse(url)
        host = re.sub(r"^(?:www|m)\.", "", (parsed.hostname or "").lower())
        return host, unquote(parsed.path).lower().rstrip("/")

    if key(requested) == key(final):
        return None
    start, end = urlparse(requested), urlparse(final)
    # "/?page_id=5" and "/?title=Python" are pages of their own, "/zh/?reason=language" is not
    names_a_page = re.search(r"\d|(?:^|&)(?:p|q|s|r|id|page|title|article|post|route)=", end.query)
    is_home = key(requested)[0] == key(final)[0] and not names_a_page and _HOME_PATH_RE.fullmatch(end.path)
    return "home" if is_home and not _HOME_PATH_RE.fullmatch(start.path) else "other"


def clamp_limit(limit: int, cap: int) -> tuple[int, dict[str, Any]]:
    """Return `(allowed_limit, meta)`; the meta carries a note when more was asked than the source gives."""
    note = {"notes": [f"This source gives at most {cap} results per search; {limit} were requested"]}
    return max(1, min(cap, int(limit))), note if int(limit) > cap else {}


def visible_len(markdown: str) -> int:
    """Count non-whitespace characters, ignoring images and link targets."""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", markdown)
    return len(re.sub(r"\s+|(?<=\])\([^)]*\)", "", text))


# Real pages use characters outside the small charset they name; browsers read them with the larger one.
LARGER_CHARSET = {
    "gb2312": "gb18030",
    "gbk": "gb18030",
    "big5": "big5hkscs",
    "shift_jis": "cp932",
    "euc_jp": "euc_jis_2004",
    "euc_kr": "cp949",
}
GARBLED_MIN = 3  # fewer damaged characters do not harm a text


def charset_in(text: str) -> str:
    """Return Python's name for the charset in a Content-Type header or meta tag, or an empty string."""
    match = re.search(r"charset=[\"']?([\w-]+)", text, flags=re.IGNORECASE)
    name = match.group(1).lower().removeprefix("x-") if match else ""
    try:
        return codecs.lookup(name).name if name else ""  # Shift-JIS, sjis and x-sjis are the same
    except LookupError:
        return name


def decode_text(data: bytes, content_type: str = "") -> tuple[str, int]:
    """Return `(text, number_of_characters_lost_in_decoding)`."""
    if not re.search(rb"[\0\x1b]", data):  # UTF-16 and ISO-2022-JP bytes would pass as UTF-8 too
        try:
            return data.decode("utf-8"), 0  # whatever the page claims, valid UTF-8 is never an accident
        except UnicodeDecodeError:
            pass
    encoding = charset_in(content_type)
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16"
    elif not encoding and "html" in content_type.lower():  # older pages name their encoding only in the page
        head = data[:4096].decode("ascii", errors="ignore")
        encoding = charset_in(" ".join(re.findall(r"<meta[^>]*>", head, re.IGNORECASE)))  # scripts and forms name others
    text = ""
    for name, errors in ((encoding, "strict"), (LARGER_CHARSET.get(encoding, encoding), "replace"), ("", "replace")):
        try:
            text = data.decode(name or "utf-8", errors=errors)
            break
        except (LookupError, UnicodeDecodeError):
            continue
    return text, max(0, text.count("\ufffd") - data.count("\ufffd".encode()))


def garbled_note(lost: int, what: str) -> list[str]:
    """Return the warning for text that lost characters in decoding, or an empty list."""
    return [f"{lost} characters are garbled (the {what} uses an unknown text encoding)"] if lost >= GARBLED_MIN else []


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
