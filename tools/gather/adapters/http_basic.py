"""Zero-install stdlib HTTP + HTML text extraction adapter."""

from __future__ import annotations

import re
import time
import urllib.error
import urllib.request
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse

from tools.gather.adapters.base import (
    INTERSTITIAL_MARKERS,
    LARGER_CHARSET,
    AdapterResult,
    ErrorCode,
    charset_in,
    decode_text,
    garbled_note,
    login_redirect,
)

_SKIP_TAGS = frozenset({"script", "style", "nav", "noscript", "footer"})
_BLOCK_TAGS = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "br",
        "dd",
        "div",
        "dl",
        "dt",
        "fieldset",
        "figcaption",
        "figure",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "td",
        "th",
        "tr",
        "ul",
    }
)
PLAIN_FILE_RE = re.compile(
    r"\.(?:txt|md|rst|log|jsonl?|csv|tsv|xml|rss|atom|ya?ml|toml|ini|cfg|conf|sql|sh|py|ipynb|jsx?|tsx?|css|java|kt|swift"
    r"|c|h|cc|cpp|hpp|rs|go|rb|r|jl|lua|tex|bib|diff|patch)$",
    re.IGNORECASE,
)
# GitHub's code view loses every line's indentation and its diff view the signs for added and removed lines;
# the plain versions are exact.
_GITHUB_PLAIN = tuple(
    (re.compile(r"^https?://(?:www\.)?github\.com/([^/]+/[^/]+)/" + path), plain)
    for path, plain in (
        (r"blob/", r"https://raw.githubusercontent.com/\1/"),
        (r"pull/(\d+)/(?:files|changes)/?(?:[?#].*)?$", r"https://github.com/\1/pull/\2.diff"),
        (r"(?:pull/\d+/(?:commits|changes)|commit)/([0-9a-f]{7,40})/?(?:[?#].*)?$", r"https://github.com/\1/commit/\2.patch"),
        (r"compare/([^?#]+?)(?<!\.diff)(?<!\.patch)/?(?:[?#].*)?$", r"https://github.com/\1/compare/\2.diff"),
    )
)
_PULL_DIFF_RE = re.compile(r"https://github\.com/[^/]+/[^/]+/pull/\d+\.diff")
_DIFF_NOTE = "> The plain diff; code review comments, if any, are not included.\n\n"
_DEFAULT_USER_AGENT = "Mozilla/5.0 (compatible; gather/1.0)"
_MIN_HTML_CHARS = 400
_CODE_SPACE = "\ue000"  # stands for a space inside code until the whitespace clean-up is done


class _ReadableHTMLParser(HTMLParser):
    """Extract page title and readable body text while stripping noisy elements."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_stack: list[str] = []
        self._in_title = False
        self._code_tags: list[str] = []
        self._title_parts: list[str] = []
        self._body_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in _SKIP_TAGS:
            self._skip_stack.append(lower)
            return
        if self._skip_stack:
            return
        self._leave_code_cell(lower)
        if lower == "pre" or (lower == "td" and "blob-code" in str(dict(attrs).get("class"))):
            self._code_tags.append(lower)
        if lower == "title":
            self._in_title = True
        elif lower in _BLOCK_TAGS:
            self._body_parts.append("\n")

    def _leave_code_cell(self, tag: str) -> None:
        if tag in ("td", "th", "tr", "table") and "td" in self._code_tags:  # HTML allows a cell without its closing tag
            del self._code_tags[self._code_tags.index("td"):]

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in self._skip_stack:
            idx = len(self._skip_stack) - 1 - self._skip_stack[::-1].index(lower)
            del self._skip_stack[idx:]
            return
        if self._skip_stack:
            return
        if self._code_tags and lower == self._code_tags[-1]:
            self._code_tags.pop()
        self._leave_code_cell(lower)
        if lower == "title":
            self._in_title = False
        elif lower in _BLOCK_TAGS:
            self._body_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_stack or not data:
            return
        if self._in_title:
            self._title_parts.append(data)
        elif self._code_tags:
            self._body_parts.append(data.replace("\t", "    ").replace(" ", _CODE_SPACE))
        else:
            self._body_parts.append(data)

    def result(self) -> tuple[str, str]:
        title = " ".join("".join(self._title_parts).split())
        raw_body = "".join(self._body_parts)
        lines = [re.sub(r"[ \t\r\f\v]+", " ", ln).strip() for ln in raw_body.splitlines()]
        clean_lines: list[str] = []
        prev_blank = True
        for ln in lines:
            if not ln:
                if not prev_blank:
                    clean_lines.append("")
                prev_blank = True
            else:
                clean_lines.append(ln)
                prev_blank = False
        return title, "\n".join(clean_lines).strip().replace(_CODE_SPACE, " ")


def html_to_text(html: str) -> tuple[str, str]:
    """Strip noisy tags from HTML and return `(title, clean_text)`."""
    parser = _ReadableHTMLParser()
    parser.feed(html)
    parser.close()
    return parser.result()


def _has_antibot_marker(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in INTERSTITIAL_MARKERS)


def read_html(url: str, cfg: dict[str, Any]) -> str | None:
    """Return the source of a web page, or None when a plain request does not get it."""
    req = urllib.request.Request(
        url, headers={"User-Agent": str(cfg.get("user_agent", _DEFAULT_USER_AGENT)), "Accept": "text/html,application/xhtml+xml"}
    )
    try:
        with urllib.request.urlopen(req, timeout=min(15, int(cfg.get("timeout_sec") or 15))) as resp:
            content_type = str(resp.headers.get("Content-Type") or "text/html")
            return decode_text(resp.read(), content_type)[0] if "html" in content_type.lower() else None
    except Exception:
        return None


def outside_its_charset(url: str, cfg: dict[str, Any]) -> bool:
    """True when a page holds characters that the charset in its header lacks; strict parsers stop reading there."""
    req = urllib.request.Request(url, headers={"User-Agent": str(cfg.get("user_agent", _DEFAULT_USER_AGENT))})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            charset = charset_in(str(resp.headers.get("Content-Type", "")))
            if charset not in LARGER_CHARSET:
                return False  # the usual case; the body is not downloaded a second time
            resp.read().decode(charset)
    except UnicodeDecodeError:
        return True
    except Exception:
        return False
    return False


def is_plain_file(content_type: str, url: str) -> bool:
    """True for text that must be kept verbatim, i.e. anything textual that is not a web page."""
    mime = content_type.split(";", 1)[0].strip().lower()
    if mime in ("text/html", "application/xhtml+xml"):
        return False
    if mime.startswith("text/") or mime.endswith(("json", "xml", "yaml", "toml", "javascript")):
        return True
    return mime == "application/octet-stream" and bool(PLAIN_FILE_RE.search(urlparse(url).path))


def _open_request(req: urllib.request.Request, timeout_sec: int, opener: Any) -> Any:
    if opener is None:
        return urllib.request.urlopen(req, timeout=timeout_sec)
    if hasattr(opener, "open"):
        return opener.open(req, timeout=timeout_sec)
    return opener(req, timeout=timeout_sec)


def _elapsed_ms(started_at: float) -> int:
    return int((time.monotonic() - started_at) * 1000)


def fetch(
    url: str,
    cfg: dict[str, Any],
    opener: Any = None,
    **opts: Any,
) -> AdapterResult:
    """Fetch a URL over stdlib HTTP and extract clean Markdown text."""
    del opts
    started_at = time.monotonic()
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return AdapterResult(
            ok=False,
            adapter="http_basic",
            content="",
            error_code=ErrorCode.EXEC_ERROR,
            error_message=f"Unsupported URL scheme: {parsed.scheme or '<empty>'}",
            duration_ms=_elapsed_ms(started_at),
        )

    timeout_sec = int(cfg.get("timeout_sec", 20))
    user_agent = str(cfg.get("user_agent", _DEFAULT_USER_AGENT))
    raw_url = url
    for page, plain in _GITHUB_PLAIN:
        raw_url = page.sub(plain, raw_url, count=1)
    req = urllib.request.Request(
        raw_url,
        headers={
            "User-Agent": user_agent,
            "Accept": (
                "text/html,application/xhtml+xml,text/plain,"
                "application/json,text/markdown;q=0.9,*/*;q=0.8"
            ),
        },
    )

    try:
        with _open_request(req, timeout_sec, opener) as resp:
            status = getattr(resp, "status", 200)
            headers = getattr(resp, "headers", {}) or {}
            content_type = str(headers.get("Content-Type", "text/html"))
            final_url = str(resp.geturl()) if hasattr(resp, "geturl") else url
            raw_bytes = resp.read()
    except urllib.error.HTTPError as exc:
        err_headers = getattr(exc, "headers", {}) or {}
        err_ct = str(err_headers.get("Content-Type", "text/html"))
        try:
            err_body, _ = decode_text(exc.read(), err_ct)
        except Exception:
            err_body = ""
        finally:
            exc.close()

        cf_mitigated = str(err_headers.get("cf-mitigated", "")).lower() == "challenge"
        if exc.code in (403, 429) or (
            exc.code == 503 and (cf_mitigated or _has_antibot_marker(err_body))
        ):
            code = ErrorCode.BLOCKED_ANTIBOT
        elif exc.code in (404, 410):
            code = ErrorCode.NOT_FOUND
        else:
            code = ErrorCode.EXEC_ERROR
        return AdapterResult(
            ok=False,
            adapter="http_basic",
            content="",
            error_code=code,
            error_message=f"HTTP {exc.code}: {exc.reason}",
            duration_ms=_elapsed_ms(started_at),
            meta={"status": exc.code, "url": url},
        )
    except TimeoutError as exc:
        return AdapterResult(
            ok=False,
            adapter="http_basic",
            content="",
            error_code=ErrorCode.TIMEOUT,
            error_message=str(exc) or "HTTP request timed out",
            duration_ms=_elapsed_ms(started_at),
            meta={"url": url},
        )
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
            code = ErrorCode.TIMEOUT
        else:
            code = ErrorCode.EXEC_ERROR
        return AdapterResult(
            ok=False,
            adapter="http_basic",
            content="",
            error_code=code,
            error_message=str(reason or exc),
            duration_ms=_elapsed_ms(started_at),
            meta={"url": url},
        )
    except Exception as exc:
        return AdapterResult(
            ok=False,
            adapter="http_basic",
            content="",
            error_code=ErrorCode.EXEC_ERROR,
            error_message=str(exc),
            duration_ms=_elapsed_ms(started_at),
            meta={"url": url},
        )

    raw_text, lost = decode_text(raw_bytes, content_type)
    garbled = {"warnings": garbled_note(lost, "page")} if garbled_note(lost, "page") else {}
    if is_plain_file(content_type, url):
        body = raw_text.strip()
        if body and _PULL_DIFF_RE.fullmatch(raw_url):
            body = _DIFF_NOTE + body
        elif raw_url != url and re.fullmatch(r"\S*(?:/\S+|\.[A-Za-z]\w*)", raw_text[:300]):  # GitHub serves a link as its bare target path
            body = f"> Probably a symbolic link; this is the path it points to, not the file's content.\n\n{body}"
        if not body:
            return AdapterResult(
                ok=False,
                adapter="http_basic",
                content="",
                error_code=ErrorCode.EMPTY,
                error_message="Empty plain-text response",
                duration_ms=_elapsed_ms(started_at),
                meta={"status": status, "url": final_url, "content_type": content_type},
            )
        title = parsed.netloc or url
        markdown = f"# {title}\n\nSource: {url}\n\n{body}"
        return AdapterResult(
            ok=True,
            adapter="http_basic",
            content=markdown,
            error_code=ErrorCode.OK,
            duration_ms=_elapsed_ms(started_at),
            meta={
                "status": status,
                "url": final_url,
                "content_type": content_type,
                "title": title,
                "plain": True,
                **({"final_url": final_url} if raw_url == url else {}),  # GitHub's raw address is no redirect
                **garbled,
            },
        )

    if _has_antibot_marker(raw_text):
        return AdapterResult(
            ok=False,
            adapter="http_basic",
            content="",
            error_code=ErrorCode.BLOCKED_ANTIBOT,
            error_message="Anti-bot interstitial detected",
            duration_ms=_elapsed_ms(started_at),
            meta={"status": status, "url": final_url, "content_type": content_type},
        )

    title, body = html_to_text(raw_text)
    if _has_antibot_marker(f"{title}\n{body}"):
        return AdapterResult(
            ok=False,
            adapter="http_basic",
            content="",
            error_code=ErrorCode.BLOCKED_ANTIBOT,
            error_message="Anti-bot interstitial detected",
            duration_ms=_elapsed_ms(started_at),
            meta={"status": status, "url": final_url, "content_type": content_type},
        )

    if login_redirect(url, final_url, body):
        return AdapterResult(
            ok=False,
            adapter="http_basic",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message=f"Redirected to a login page: {final_url.split('?')[0]}",
            duration_ms=_elapsed_ms(started_at),
            meta={"status": status, "url": final_url, "content_type": content_type},
        )

    non_ws_len = len(re.sub(r"\s+", "", body))
    if non_ws_len < _MIN_HTML_CHARS:
        return AdapterResult(
            ok=False,
            adapter="http_basic",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message=f"Extracted body too short ({non_ws_len} non-whitespace chars)",
            duration_ms=_elapsed_ms(started_at),
            meta={"status": status, "url": final_url, "content_type": content_type},
        )

    heading = title or url
    markdown = f"# {heading}\n\nSource: {url}\n\n{body}"
    return AdapterResult(
        ok=True,
        adapter="http_basic",
        content=markdown,
        error_code=ErrorCode.OK,
        duration_ms=_elapsed_ms(started_at),
        meta={
            "status": status,
            "url": final_url,
            "content_type": content_type,
            "title": heading,
            "final_url": final_url,
            **garbled,
        },
    )
