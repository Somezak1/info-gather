"""Zero-install GitHub REST API v3 adapter."""

from __future__ import annotations

import base64
import json
import os
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlencode, urlparse

from tools.gather.adapters.base import AdapterResult, ErrorCode, clamp_limit, decode_text, garbled_note

_API_BASE = "https://api.github.com"
_DEFAULT_USER_AGENT = "gather-github-api/1.0"
_MAX_COMMENTS = 100  # one API page
TOKEN_ENV_VARS = ("GITHUB_TOKEN", "GITHUB_PERSONAL_ACCESS_TOKEN", "GH_TOKEN")


def resolve_token() -> tuple[str, str | None]:
    """Return `(token, env_var_name)` from the first populated GitHub token env var."""
    for name in TOKEN_ENV_VARS:
        value = os.environ.get(name, "").strip()
        if value:
            return value, name
    return "", None


def _elapsed_ms(started_at: float) -> int:
    return int((time.monotonic() - started_at) * 1000)


def _build_headers(cfg: dict[str, Any]) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": str(cfg.get("user_agent", _DEFAULT_USER_AGENT)),
    }
    token, _ = resolve_token()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _default_requester(
    url: str,
    headers: dict[str, str],
    timeout: int,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        status = int(getattr(resp, "status", 200))
        resp_headers = dict(resp.headers.items()) if getattr(resp, "headers", None) else {}
        body = resp.read()
        return status, resp_headers, body


def _request_json(
    api_url: str,
    cfg: dict[str, Any],
    requester: Any = None,
) -> tuple[Any | None, AdapterResult | None]:
    started_at = time.monotonic()
    timeout_sec = int(cfg.get("timeout_sec", 20))
    headers = _build_headers(cfg)
    call = requester or _default_requester

    try:
        status, _, raw_body = call(api_url, headers, timeout_sec)
    except urllib.error.HTTPError as exc:
        err_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
        try:
            err_text = exc.read().decode("utf-8", errors="replace")
        except Exception:
            err_text = ""
        finally:
            exc.close()

        lowered = err_text.lower()
        is_rate_limit = (
            exc.code == 429
            or (
                exc.code == 403
                and (
                    "rate limit" in lowered
                    or err_headers.get("x-ratelimit-remaining") == "0"
                    or "retry-after" in err_headers
                    or not err_text.strip()
                )
            )
        )
        if is_rate_limit:
            code = ErrorCode.BLOCKED_ANTIBOT
        elif exc.code in (401, 403):
            code = ErrorCode.AUTH_REQUIRED
        else:
            code = ErrorCode.EXEC_ERROR
        detail = ""
        if err_text.strip().startswith("{"):
            try:
                err_json = json.loads(err_text)
                if isinstance(err_json, dict):
                    parts: list[str] = []
                    msg = str(err_json.get("message") or "").strip()
                    if msg:
                        parts.append(msg)
                    errs = err_json.get("errors")
                    if isinstance(errs, list) and errs and isinstance(errs[0], dict):
                        sub_msg = str(errs[0].get("message") or "").strip()
                        if sub_msg and sub_msg not in parts:
                            parts.append(sub_msg)
                    if parts:
                        detail = " — " + ": ".join(parts)[:180]
            except json.JSONDecodeError:
                pass
        return None, AdapterResult(
            ok=False,
            adapter="github_api",
            content="",
            error_code=code,
            error_message=f"GitHub API HTTP {exc.code}: {exc.reason}{detail}",
            duration_ms=_elapsed_ms(started_at),
            meta={"status": exc.code, "url": api_url},
        )
    except TimeoutError as exc:
        return None, AdapterResult(
            ok=False,
            adapter="github_api",
            content="",
            error_code=ErrorCode.TIMEOUT,
            error_message=str(exc) or "GitHub API request timed out",
            duration_ms=_elapsed_ms(started_at),
            meta={"url": api_url},
        )
    except urllib.error.URLError as exc:
        reason = exc.reason
        code = (
            ErrorCode.TIMEOUT
            if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower()
            else ErrorCode.EXEC_ERROR
        )
        return None, AdapterResult(
            ok=False,
            adapter="github_api",
            content="",
            error_code=code,
            error_message=str(reason or exc),
            duration_ms=_elapsed_ms(started_at),
            meta={"url": api_url},
        )
    except Exception as exc:
        return None, AdapterResult(
            ok=False,
            adapter="github_api",
            content="",
            error_code=ErrorCode.EXEC_ERROR,
            error_message=str(exc),
            duration_ms=_elapsed_ms(started_at),
            meta={"url": api_url},
        )

    if isinstance(raw_body, (dict, list)):
        return raw_body, None
    text = raw_body.decode("utf-8", errors="replace") if isinstance(raw_body, bytes) else str(raw_body)
    try:
        return json.loads(text), None
    except json.JSONDecodeError as exc:
        return None, AdapterResult(
            ok=False,
            adapter="github_api",
            content="",
            error_code=ErrorCode.EXEC_ERROR,
            error_message=f"Invalid JSON from GitHub API ({status}): {exc}",
            duration_ms=_elapsed_ms(started_at),
            meta={"status": status, "url": api_url},
        )


def _parse_github_url(url: str) -> tuple[str, str, str, int | None] | None:
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme.lower() not in {"http", "https"} or host not in {"github.com", "www.github.com"}:
        return None
    parts = [seg for seg in parsed.path.strip("/").split("/") if seg]
    if len(parts) == 2:
        owner, repo = parts
        return ("repo", owner, repo.removesuffix(".git"), None)
    if len(parts) == 4 and parts[2] == "issues" and parts[3].isdigit():
        return ("issue", parts[0], parts[1], int(parts[3]))
    if len(parts) == 4 and parts[2] in {"pull", "pulls"} and parts[3].isdigit():
        return ("pull", parts[0], parts[1], int(parts[3]))
    return None


def _render_comments(comments: Any, total: int, review_total: int) -> tuple[str, list[str]]:
    """Return `(markdown, gaps)`; each gap names comments that exist but are not included."""
    shown = comments[:_MAX_COMMENTS] if isinstance(comments, list) else []
    total = max(total, len(shown))
    gaps = []
    if len(shown) < total:
        gaps.append(f"Only the oldest {len(shown)} of {total} comments are shown; open the page for the newer ones")
    if review_total:
        gaps.append(f"{review_total} code review comments are not shown; open the page for them")
    if not total and not gaps:
        return "", gaps
    lines = [f"## Comments ({total})", "", *(f"> {gap}\n" for gap in gaps)]
    for idx, comment in enumerate(shown, start=1):
        author = ((comment.get("user") or {}).get("login")) or "unknown"
        created = str(comment.get("created_at") or "")[:10]
        body = (comment.get("body") or "").strip()
        lines.append(f"### {idx}. @{author} ({created})")
        lines.append("")
        lines.append(body or "_No content._")
        lines.append("")
    return "\n".join(lines).rstrip(), gaps


def _fetch_repo(
    owner: str,
    repo: str,
    cfg: dict[str, Any],
    requester: Any,
    started_at: float,
) -> AdapterResult:
    repo_data, err = _request_json(f"{_API_BASE}/repos/{owner}/{repo}", cfg, requester)
    if err is not None:
        return err
    if not isinstance(repo_data, dict):
        return AdapterResult(
            ok=False,
            adapter="github_api",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message="Unexpected GitHub repo payload",
            duration_ms=_elapsed_ms(started_at),
        )

    readme_text = ""
    readme_data, readme_err = _request_json(
        f"{_API_BASE}/repos/{owner}/{repo}/readme",
        cfg,
        requester,
    )
    if readme_err is not None and readme_err.error_code == ErrorCode.BLOCKED_ANTIBOT:
        return readme_err
    meta: dict[str, Any] = {"kind": "repo"}
    if readme_err is not None and readme_err.meta.get("status") != 404:  # 404 means the repo has no README
        meta["warnings"] = [f"The README could not be read: {readme_err.error_message}"]
    elif isinstance(readme_data, dict) and readme_data.get("size") and not readme_data.get("content"):
        meta["warnings"] = [f"The README is too large for the API and is missing here; read {readme_data.get('download_url') or 'the repo page'}"]
    if isinstance(readme_data, dict) and readme_data.get("content"):
        raw_content = str(readme_data["content"])
        if readme_data.get("encoding") == "base64":
            readme_text, lost = decode_text(base64.b64decode(raw_content))
            if garbled_note(lost, "README"):
                meta["warnings"] = garbled_note(lost, "README")
        else:
            readme_text = raw_content

    full_name = repo_data.get("full_name") or f"{owner}/{repo}"
    license_name = ((repo_data.get("license") or {}).get("spdx_id")) or "N/A"
    lines = [
        f"# {full_name}",
        "",
        f"- URL: {repo_data.get('html_url') or f'https://github.com/{owner}/{repo}'}",
        f"- Stars: {repo_data.get('stargazers_count', 0)}",
        f"- Forks: {repo_data.get('forks_count', 0)}",
        f"- Language: {repo_data.get('language') or 'N/A'}",
        f"- License: {license_name}",
        f"- Last push: {_last_push(repo_data)}",
    ]
    description = (repo_data.get("description") or "").strip()
    if description:
        lines.extend(["", description])
    if readme_text.strip():
        lines.extend(["", "## README", "", readme_text.strip()])

    return AdapterResult(
        ok=True,
        adapter="github_api",
        content="\n".join(lines).strip(),
        error_code=ErrorCode.OK,
        duration_ms=_elapsed_ms(started_at),
        meta={**meta, "repo": full_name},
    )


def _fetch_issue_or_pull(
    kind: str,
    owner: str,
    repo: str,
    number: int,
    cfg: dict[str, Any],
    requester: Any,
    started_at: float,
) -> AdapterResult:
    endpoint = "pulls" if kind == "pull" else "issues"
    item_data, err = _request_json(
        f"{_API_BASE}/repos/{owner}/{repo}/{endpoint}/{number}",
        cfg,
        requester,
    )
    if err is not None:
        return err
    if not isinstance(item_data, dict):
        return AdapterResult(
            ok=False,
            adapter="github_api",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message=f"Unexpected GitHub {kind} payload",
            duration_ms=_elapsed_ms(started_at),
        )
    if kind == "issue" and item_data.get("pull_request"):  # an /issues/ link also opens pull requests
        return _fetch_issue_or_pull("pull", owner, repo, number, cfg, requester, started_at)

    comments_data, comments_err = _request_json(
        f"{_API_BASE}/repos/{owner}/{repo}/issues/{number}/comments?per_page={_MAX_COMMENTS}",
        cfg,
        requester,
    )
    if comments_err is not None and comments_err.error_code == ErrorCode.BLOCKED_ANTIBOT:
        return comments_err

    author = ((item_data.get("user") or {}).get("login")) or "unknown"
    prefix = "PR" if kind == "pull" else "Issue"
    lines = [
        f"# {prefix} #{item_data.get('number', number)}: {item_data.get('title', '')}",
        "",
        f"- Repo: {owner}/{repo}",
        f"- State: {item_data.get('state', 'unknown')}",
        f"- Author: @{author}",
        f"- Created: {str(item_data.get('created_at') or '')[:10]}",
        f"- URL: {item_data.get('html_url') or ''}",
    ]
    if kind == "pull":
        head_ref = ((item_data.get("head") or {}).get("ref")) or "?"
        base_ref = ((item_data.get("base") or {}).get("ref")) or "?"
        lines.append(f"- Merged: {bool(item_data.get('merged'))}")
        lines.append(f"- Branches: {head_ref} -> {base_ref}")
        lines.append(
            f"- Changes: {item_data.get('changed_files', 0)} files "
            f"(+{item_data.get('additions', 0)} / -{item_data.get('deletions', 0)})"
        )

    body = (item_data.get("body") or "").strip()
    if body:
        lines.extend(["", body])

    if comments_err is not None:
        gaps = [f"Comments could not be read: {comments_err.error_message}"]
        comments_md = f"## Comments\n\n> {gaps[0]}"
    else:
        comments_md, gaps = _render_comments(
            comments_data, int(item_data.get("comments") or 0), int(item_data.get("review_comments") or 0)
        )
    if comments_md:
        lines.extend(["", comments_md])

    return AdapterResult(
        ok=True,
        adapter="github_api",
        content="\n".join(lines).strip(),
        error_code=ErrorCode.OK,
        duration_ms=_elapsed_ms(started_at),
        meta={"kind": kind, "repo": f"{owner}/{repo}", "number": number, **({"warnings": gaps} if gaps else {})},
    )


def _last_push(repo: dict[str, Any]) -> str:
    """Last code push; `updated_at` also moves on stars, so abandoned repos would look active."""
    return f"{str(repo.get('pushed_at') or 'N/A')[:10]}{', archived' if repo.get('archived') else ''}"


def _format_repo_list(heading: str, items: list[dict[str, Any]]) -> str:
    lines = [f"# {heading}", ""]
    for idx, item in enumerate(items, start=1):
        repo = item.get("full_name") or "unknown/unknown"
        stars = item.get("stargazers_count", 0)
        language = item.get("language") or "N/A"
        license_name = ((item.get("license") or {}).get("spdx_id")) or "N/A"
        description = " ".join((item.get("description") or "").split())[:300] or "No description"
        url = item.get("html_url") or f"https://github.com/{repo}"
        lines.append(f"{idx}. **{repo}** ({stars} stars, {language}, last push {_last_push(item)}, license {license_name})")
        lines.append(f"   {description}")
        lines.append(f"   {url}")
    return "\n".join(lines).strip()


def fetch(
    url: str,
    cfg: dict[str, Any],
    requester: Any = None,
    **opts: Any,
) -> AdapterResult:
    """Fetch repository, issue, or PR details via the GitHub REST API."""
    del opts
    started_at = time.monotonic()
    parsed = _parse_github_url(url)
    if parsed is None:
        return AdapterResult(
            ok=False,
            adapter="github_api",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message="Unrecognized GitHub URL shape",
            duration_ms=_elapsed_ms(started_at),
            meta={"url": url},
        )

    kind, owner, repo, number = parsed
    if kind == "repo":
        return _fetch_repo(owner, repo, cfg, requester, started_at)
    assert number is not None
    return _fetch_issue_or_pull(kind, owner, repo, number, cfg, requester, started_at)


def search(
    query: str,
    limit: int,
    cfg: dict[str, Any],
    requester: Any = None,
    **opts: Any,
) -> AdapterResult:
    """Search GitHub repositories sorted by stars descending."""
    del opts
    started_at = time.monotonic()
    limit, cap_note = clamp_limit(limit, 100)
    qs = urlencode(
        {
            "q": query,
            "sort": "stars",
            "order": "desc",
            "per_page": limit,
        }
    )
    data, err = _request_json(f"{_API_BASE}/search/repositories?{qs}", cfg, requester)
    if err is not None:
        return err
    items = data.get("items", []) if isinstance(data, dict) else []
    if not items:
        return AdapterResult(
            ok=False,
            adapter="github_api",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message=f"No GitHub repositories matched query: {query}",
            duration_ms=_elapsed_ms(started_at),
            meta={"query": query, "count": 0},
        )
    return AdapterResult(
        ok=True,
        adapter="github_api",
        content=_format_repo_list(f"GitHub Search: {query}", items[: int(limit)]),
        error_code=ErrorCode.OK,
        duration_ms=_elapsed_ms(started_at),
        meta={
            "query": query,
            "count": len(items[: int(limit)]),
            "warnings": [
                *cap_note.get("warnings", []),
                *(["GitHub marked this search as incomplete (it timed out on their side); retry for the rest"]
                  if data.get("incomplete_results") else []),
            ],
        },
    )
