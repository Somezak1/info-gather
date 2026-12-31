"""Zero-dependency academic paper adapters (arXiv Atom API & OpenAlex REST API)."""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any
from urllib.parse import quote, urlencode, urlparse

from tools.gather.adapters.base import AdapterResult, ErrorCode, clamp_limit

_ARXIV_API_BASE = "https://export.arxiv.org/api/query"
_OPENALEX_API_BASE = "https://api.openalex.org/works"
_DEFAULT_UA = "gather-academic/1.0 (https://github.com/Somezak1/info-gather)"
_ATOM_NS = "{http://www.w3.org/2005/Atom}"
_ARXIV_NS = "{http://arxiv.org/schemas/atom}"
_MAX_AUTHORS = 6
_ARXIV_ID_RE = re.compile(
    r"^(?:/)?(?:abs|pdf|html)/([a-z-]+(?:\.[A-Z]{2})?/\d{7}(?:v\d+)?|\d{4}\.\d{4,5}(?:v\d+)?)(?:\.pdf)?/?$"
)
_OPENALEX_ID_RE = re.compile(r"^(?:/)?(?:works/)?(W\d+)/?$", re.IGNORECASE)


def _elapsed_ms(started_at: float) -> int:
    return int((time.monotonic() - started_at) * 1000)


def _http_get(
    url: str,
    headers: dict[str, str],
    timeout_sec: int,
    adapter_name: str,
    requester: Any = None,
) -> tuple[bytes | None, AdapterResult | None]:
    started_at = time.monotonic()

    def _default(u: str, h: dict[str, str], t: int) -> tuple[int, dict[str, str], bytes]:
        req = urllib.request.Request(u, headers=h)
        with urllib.request.urlopen(req, timeout=t) as resp:
            return int(getattr(resp, "status", 200)), dict(resp.headers.items()), resp.read()

    call = requester or _default
    try:
        _, _, body = call(url, headers, timeout_sec)
        if isinstance(body, str):
            return body.encode("utf-8"), None
        return body, None
    except urllib.error.HTTPError as exc:
        try:
            exc.close()
        except Exception:
            pass
        code = ErrorCode.BLOCKED_ANTIBOT if exc.code in (403, 429) else ErrorCode.EXEC_ERROR
        return None, AdapterResult(
            ok=False,
            adapter=adapter_name,
            content="",
            error_code=code,
            error_message=f"{adapter_name} HTTP {exc.code}: {exc.reason}",
            duration_ms=_elapsed_ms(started_at),
            meta={"status": exc.code, "url": url},
        )
    except TimeoutError as exc:
        return None, AdapterResult(
            ok=False,
            adapter=adapter_name,
            content="",
            error_code=ErrorCode.TIMEOUT,
            error_message=str(exc) or f"{adapter_name} request timed out",
            duration_ms=_elapsed_ms(started_at),
            meta={"url": url},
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
            adapter=adapter_name,
            content="",
            error_code=code,
            error_message=str(reason or exc),
            duration_ms=_elapsed_ms(started_at),
            meta={"url": url},
        )
    except Exception as exc:
        return None, AdapterResult(
            ok=False,
            adapter=adapter_name,
            content="",
            error_code=ErrorCode.EXEC_ERROR,
            error_message=str(exc),
            duration_ms=_elapsed_ms(started_at),
            meta={"url": url},
        )


def _format_authors(names: list[str]) -> str:
    cleaned = [n.strip() for n in names if n and n.strip()]
    if not cleaned:
        return "N/A"
    if len(cleaned) <= _MAX_AUTHORS:
        return ", ".join(cleaned)
    return f"{', '.join(cleaned[:_MAX_AUTHORS])} et al. ({len(cleaned)} authors)"


def parse_arxiv_id(url_or_id: str) -> str | None:
    """Extract a canonical arXiv paper ID from an abs/pdf/html URL or bare ID."""
    text = url_or_id.strip()
    if re.fullmatch(r"\d{4}\.\d{4,5}(?:v\d+)?|[a-z-]+(?:\.[A-Z]{2})?/\d{7}(?:v\d+)?", text):
        return text
    parsed = urlparse(text)
    host = (parsed.hostname or "").lower().rstrip(".")
    if host not in {"arxiv.org", "www.arxiv.org", "export.arxiv.org", "ar5iv.org", "ar5iv.labs.arxiv.org"}:
        return None
    match = _ARXIV_ID_RE.match(parsed.path)
    return match.group(1) if match else None


def _parse_arxiv_atom(xml_text: str) -> list[dict[str, Any]]:
    root = ET.fromstring(xml_text.lstrip("\ufeff \t\r\n"))
    entries: list[dict[str, Any]] = []
    for entry in root.findall(f"{_ATOM_NS}entry"):
        raw_id = (entry.findtext(f"{_ATOM_NS}id") or "").strip()
        title = " ".join((entry.findtext(f"{_ATOM_NS}title") or "").split())
        summary = " ".join((entry.findtext(f"{_ATOM_NS}summary") or "").split())
        if not raw_id and not title:
            continue
        # arXiv reports missing IDs as an entry titled "Error".
        if title.lower() == "error" and "arxiv.org/api/errors" in raw_id:
            continue
        paper_id = parse_arxiv_id(raw_id) or raw_id.rsplit("/", 1)[-1]
        authors = [
            (a.findtext(f"{_ATOM_NS}name") or "").strip()
            for a in entry.findall(f"{_ATOM_NS}author")
        ]
        published = (entry.findtext(f"{_ATOM_NS}published") or "")[:10]
        updated = (entry.findtext(f"{_ATOM_NS}updated") or "")[:10]
        comment = " ".join((entry.findtext(f"{_ARXIV_NS}comment") or "").split())
        doi = (entry.findtext(f"{_ARXIV_NS}doi") or "").strip()
        journal = " ".join((entry.findtext(f"{_ARXIV_NS}journal_ref") or "").split())
        cats = [
            str(c.attrib.get("term") or "").strip()
            for c in entry.findall(f"{_ATOM_NS}category")
            if c.attrib.get("term")
        ]
        pdf_url = ""
        abs_url = raw_id
        for link in entry.findall(f"{_ATOM_NS}link"):
            href = (link.attrib.get("href") or "").strip()
            if not href:
                continue
            if link.attrib.get("title") == "pdf" or link.attrib.get("type") == "application/pdf":
                pdf_url = href
            elif link.attrib.get("rel") == "alternate":
                abs_url = href
        if not pdf_url and paper_id:
            pdf_url = f"https://arxiv.org/pdf/{paper_id}"
        entries.append(
            {
                "id": paper_id,
                "title": title or "(untitled)",
                "authors": authors,
                "published": published or "N/A",
                "updated": updated or "N/A",
                "categories": cats,
                "comment": comment,
                "doi": doi,
                "journal": journal,
                "abs_url": abs_url or f"https://arxiv.org/abs/{paper_id}",
                "pdf_url": pdf_url,
                "summary": summary,
            }
        )
    return entries


def _render_arxiv_paper(paper: dict[str, Any]) -> str:
    lines = [
        f"# {paper['title']}",
        "",
        f"- arXiv ID: {paper['id']}",
        f"- Authors: {_format_authors(paper['authors'])}",
        f"- Published: {paper['published']} (updated {paper['updated']})",
        f"- Categories: {', '.join(paper['categories']) if paper['categories'] else 'N/A'}",
        f"- URL: {paper['abs_url']}",
        f"- PDF: {paper['pdf_url']}",
        f"- Full text: `gather fetch https://arxiv.org/html/{paper['id']} --via scrapling_http` (on 404, same command with ar5iv.labs.arxiv.org)",
    ]
    if paper.get("doi"):
        lines.append(f"- DOI: https://doi.org/{paper['doi']}")
    if paper.get("journal"):
        lines.append(f"- Venue: {paper['journal']}")
    if paper.get("comment"):
        lines.append(f"- Comment: {paper['comment']}")
    lines.append("- License: verify per-paper arXiv license before redistributing")
    if paper.get("summary"):
        lines.extend(["", "## Abstract", "", paper["summary"]])
    return "\n".join(lines).strip()


_ABSTRACT_ONLY = "The address is that of the full text, but this is only the abstract; the file names the command for the full text"


def fetch_arxiv(
    url: str,
    cfg: dict[str, Any],
    requester: Any = None,
    **opts: Any,
) -> AdapterResult:
    """Fetch structured arXiv paper metadata and abstract (works for /abs, /pdf, /html)."""
    del opts
    started_at = time.monotonic()
    paper_id = parse_arxiv_id(url)
    if not paper_id:
        return AdapterResult(
            ok=False,
            adapter="arxiv",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message=f"Unrecognized arXiv URL or paper ID: {url}",
            duration_ms=_elapsed_ms(started_at),
            meta={"url": url},
        )
    timeout_sec = max(1, int(cfg.get("timeout_sec") or 20))
    headers = {"User-Agent": str(cfg.get("user_agent") or _DEFAULT_UA)}
    api_url = f"{_ARXIV_API_BASE}?{urlencode({'id_list': paper_id})}"
    raw, err = _http_get(api_url, headers, timeout_sec, "arxiv", requester=requester)
    if err is not None:
        return err
    try:
        papers = _parse_arxiv_atom((raw or b"").decode("utf-8", errors="replace"))
    except ET.ParseError as exc:
        return AdapterResult(
            ok=False,
            adapter="arxiv",
            content="",
            error_code=ErrorCode.EXEC_ERROR,
            error_message=f"Invalid arXiv Atom XML: {exc}",
            duration_ms=_elapsed_ms(started_at),
            meta={"url": url, "arxiv_id": paper_id},
        )
    if not papers:
        return AdapterResult(
            ok=False,
            adapter="arxiv",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message=f"No arXiv paper found for ID: {paper_id}",
            duration_ms=_elapsed_ms(started_at),
            meta={"url": url, "arxiv_id": paper_id},
        )
    return AdapterResult(
        ok=True,
        adapter="arxiv",
        content=_render_arxiv_paper(papers[0]),
        error_code=ErrorCode.OK,
        duration_ms=_elapsed_ms(started_at),
        meta={
            "url": papers[0]["abs_url"],
            "arxiv_id": papers[0]["id"],
            "pdf_url": papers[0]["pdf_url"],
            **({"notes": [_ABSTRACT_ONLY]} if re.search(r"/(?:pdf|html)/", url) else {}),
        },
    )


_ARXIV_TERM_RE = re.compile(r'"[^"]+"|\S+')
# arXiv does not index these, so requiring one of them always gives 0 hits.
_ARXIV_STOPWORDS = frozenset(
    "a an and are as at be but by for if in into is it no not of on or such that the their then there these they"
    " this to was will with you".split()
)


def _build_arxiv_search_expr(query: str) -> tuple[str, str | None]:
    """Return `(primary_expr, relaxed_fallback_expr)` for an arXiv Atom query."""
    if re.search(r"\b(?:ti|au|abs|cat|all):", query) or re.search(r"\b(?:AND|OR|ANDNOT)\b", query):
        return query, None
    terms = _ARXIV_TERM_RE.findall(query)
    if len(terms) <= 1:
        return f"all:{query}", None
    required = [term for term in terms if term.lower() not in _ARXIV_STOPWORDS] or terms
    strict = " AND ".join(f"all:{term}" for term in required)
    return strict, f"all:{query}"


def search_arxiv(
    query: str,
    limit: int,
    cfg: dict[str, Any],
    requester: Any = None,
    **opts: Any,
) -> AdapterResult:
    """Search arXiv papers via the official Atom API."""
    del opts
    started_at = time.monotonic()
    q = query.strip()
    if not q:
        return AdapterResult(
            ok=False,
            adapter="arxiv",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message="Empty arXiv search query",
            duration_ms=_elapsed_ms(started_at),
        )
    count, cap_note = clamp_limit(limit, 50)
    timeout_sec = max(1, int(cfg.get("timeout_sec") or 20))
    sort_by = str(cfg.get("sort_by") or "relevance")
    headers = {"User-Agent": str(cfg.get("user_agent") or _DEFAULT_UA)}

    def _query_atom(expr: str) -> tuple[list[dict[str, Any]] | None, AdapterResult | None]:
        url = f"{_ARXIV_API_BASE}?{urlencode({'search_query': expr, 'start': 0, 'max_results': count, 'sortBy': sort_by, 'sortOrder': 'descending'})}"
        raw, err = _http_get(url, headers, timeout_sec, "arxiv", requester=requester)
        if err is not None:
            return None, err
        try:
            return _parse_arxiv_atom((raw or b"").decode("utf-8", errors="replace")), None
        except ET.ParseError as exc:
            return None, AdapterResult(
                ok=False,
                adapter="arxiv",
                content="",
                error_code=ErrorCode.EXEC_ERROR,
                error_message=f"Invalid arXiv Atom XML: {exc}",
                duration_ms=_elapsed_ms(started_at),
            )

    primary_expr, fallback_expr = _build_arxiv_search_expr(q)
    papers, err_res = _query_atom(primary_expr)
    if err_res is not None:
        return err_res
    relaxed = False
    if not papers and fallback_expr is not None:
        papers, err_res = _query_atom(fallback_expr)
        if err_res is not None:
            return err_res
        relaxed = bool(papers)
    missed_title = ""
    if fallback_expr is not None and '"' not in q:
        # arXiv ranks by single words: a well-known paper came 13th, 32nd or not at all for its own title.
        plain = lambda title: re.sub(r"[\W_]+", " ", title).strip().lower()
        titled, title_err = _query_atom(f'ti:"{q}"')
        if title_err is not None:
            missed_title = "The check for a paper with exactly this title failed; search again with the title in quotes"
        exact = [p for p in titled or [] if plain(p["title"]) == plain(q)]
        if exact:
            relaxed = False
            papers = exact + [p for p in papers if p["id"] not in {e["id"] for e in exact}]
    if not papers:
        return AdapterResult(
            ok=False,
            adapter="arxiv",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message=f"No arXiv papers matched query: {q}",
            duration_ms=_elapsed_ms(started_at),
            meta={"query": q, "count": 0},
        )
    loose_note = f"arXiv found nothing when every word was required for '{q}'; these results may match only some words"
    lines = [f"# arXiv Search: {q}", "", *([f"> {loose_note}", ""] if relaxed else [])]
    for idx, p in enumerate(papers[:count], start=1):
        cats = ", ".join(p["categories"][:3]) if p["categories"] else "N/A"
        lines.append(f"{idx}. **{p['title']}** (`{p['id']}`, {p['published']}, {cats})")
        lines.append(f"   - Authors: {_format_authors(p['authors'])}")
        lines.append(f"   - URL: {p['abs_url']} | PDF: {p['pdf_url']}")
        if p["summary"]:
            snippet = p["summary"][:320].rstrip() + ("..." if len(p["summary"]) > 320 else "")
            lines.append(f"   - Abstract: {snippet}")
    out_meta: dict[str, Any] = {"query": q, "count": len(papers[:count]), **cap_note}
    if relaxed:
        out_meta["relaxed_query"] = True
        out_meta["warnings"] = [loose_note]
    if missed_title:
        out_meta["warnings"] = [*out_meta.get("warnings", []), missed_title]
    return AdapterResult(
        ok=True,
        adapter="arxiv",
        content="\n".join(lines).strip(),
        error_code=ErrorCode.OK,
        duration_ms=_elapsed_ms(started_at),
        meta=out_meta,
    )


def reconstruct_abstract(inverted_index: Any) -> str:
    """Reconstruct plain abstract text from OpenAlex's `abstract_inverted_index` map."""
    if not isinstance(inverted_index, dict) or not inverted_index:
        return ""
    positioned: list[tuple[int, str]] = []
    for word, positions in inverted_index.items():
        if not isinstance(positions, list):
            continue
        for pos in positions:
            if isinstance(pos, int) and pos >= 0:
                positioned.append((pos, str(word)))
    if not positioned:
        return ""
    positioned.sort(key=lambda pair: pair[0])
    return " ".join(word for _, word in positioned).strip()


def _openalex_params(cfg: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    params = dict(extra)
    mailto = str(os.environ.get("OPENALEX_EMAIL") or cfg.get("mailto") or "").strip()
    if mailto:
        params["mailto"] = mailto
    api_key = str(os.environ.get("OPENALEX_API_KEY") or "").strip()
    if api_key:
        params["api_key"] = api_key
    return params


def _extract_openalex_fields(work: dict[str, Any]) -> dict[str, Any]:
    work_id = str(work.get("id") or "").rsplit("/", 1)[-1]
    title = " ".join(str(work.get("display_name") or work.get("title") or "(untitled)").split())
    year = work.get("publication_year") or "N/A"
    pub_date = str(work.get("publication_date") or year)
    cited = int(work.get("cited_by_count") or 0)
    authors = [
        str(((a.get("author") or {}).get("display_name")) or "").strip()
        for a in (work.get("authorships") or [])
        if isinstance(a, dict)
    ]
    primary = work.get("primary_location") or {}
    source_name = str(((primary.get("source") or {}).get("display_name")) or "N/A")
    lic = str(primary.get("license") or "").strip()
    copy = work.get("best_oa_location") or {}
    if not lic and copy.get("license"):
        lic, version = str(copy["license"]), copy.get("version")
        host = (copy.get("source") or {}).get("display_name") or "another site"
        if not version:
            lic += f" (only the copy at {host}, version unknown)"
        elif version != "publishedVersion":
            lic += f" (only the {version} copy at {host})"
    oa_url = str((work.get("open_access") or {}).get("oa_url") or primary.get("pdf_url") or "").strip()
    landing = str(primary.get("landing_page_url") or work.get("doi") or work.get("id") or "").strip()
    doi = str(work.get("doi") or "").strip()
    abstract = reconstruct_abstract(work.get("abstract_inverted_index"))
    return {
        "id": work_id,
        "title": title,
        "year": year,
        "pub_date": pub_date,
        "cited_by_count": cited,
        "authors": authors,
        "venue": source_name,
        "license": lic or "verify_paper_license",
        "oa_url": oa_url,
        "url": landing,
        "doi": doi,
        "abstract": abstract,
        "retracted": work.get("is_retracted") is True,
    }


def _parse_openalex_target(url: str) -> str | None:
    text = url.strip()
    if re.fullmatch(r"W\d+", text, re.IGNORECASE):
        return text.upper()
    if text.lower().startswith("10."):
        return f"https://doi.org/{text}"
    parsed = urlparse(text)
    host = (parsed.hostname or "").lower().rstrip(".")
    if host in {"openalex.org", "www.openalex.org", "api.openalex.org"}:
        m = _OPENALEX_ID_RE.match(parsed.path)
        return m.group(1).upper() if m else None
    if host in {"doi.org", "dx.doi.org"} and parsed.path.strip("/"):
        return f"https://doi.org/{parsed.path.strip('/')}"
    return None


def fetch_openalex(
    url: str,
    cfg: dict[str, Any],
    requester: Any = None,
    **opts: Any,
) -> AdapterResult:
    """Fetch structured scholarly metadata (incl. citation count & OA link) from OpenAlex."""
    del opts
    started_at = time.monotonic()
    target_id = _parse_openalex_target(url)
    if not target_id:
        return AdapterResult(
            ok=False,
            adapter="openalex",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message=f"Unrecognized OpenAlex/DOI URL: {url}",
            duration_ms=_elapsed_ms(started_at),
            meta={"url": url},
        )
    timeout_sec = max(1, int(cfg.get("timeout_sec") or 20))
    headers = {"User-Agent": str(cfg.get("user_agent") or _DEFAULT_UA), "Accept": "application/json"}
    params = _openalex_params(cfg, {})
    qs = f"?{urlencode(params)}" if params else ""
    api_url = f"{_OPENALEX_API_BASE}/{quote(target_id, safe=':/')}{qs}"
    raw, err = _http_get(api_url, headers, timeout_sec, "openalex", requester=requester)
    if err is not None:
        return err
    try:
        work = json.loads((raw or b"").decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        return AdapterResult(
            ok=False,
            adapter="openalex",
            content="",
            error_code=ErrorCode.EXEC_ERROR,
            error_message=f"Invalid OpenAlex JSON: {exc}",
            duration_ms=_elapsed_ms(started_at),
        )
    if not isinstance(work, dict) or not work.get("id"):
        return AdapterResult(
            ok=False,
            adapter="openalex",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message=f"No OpenAlex work found for: {url}",
            duration_ms=_elapsed_ms(started_at),
        )
    f = _extract_openalex_fields(work)
    lines = [
        f"# {f['title']}",
        "",
        f"- OpenAlex ID: {f['id']}",
        f"- Authors: {_format_authors(f['authors'])}",
        f"- Published: {f['pub_date']}",
        f"- Venue: {f['venue']}",
        f"- Citations: {f['cited_by_count']}",
        f"- License: {f['license']}",
        f"- URL: {f['url']}",
    ]
    if f["doi"]:
        lines.append(f"- DOI: {f['doi']}")
    if f["oa_url"]:
        lines.append(f"- Open Access URL: {f['oa_url']}")
    if f["abstract"]:
        lines.extend(["", "## Abstract", "", f["abstract"]])
    return AdapterResult(
        ok=True,
        adapter="openalex",
        content="\n".join(lines).strip(),
        error_code=ErrorCode.OK,
        duration_ms=_elapsed_ms(started_at),
        meta={
            "url": f["url"],
            "openalex_id": f["id"],
            "license": f["license"],
            **({"notes": ["This paper has been retracted"]} if f["retracted"] else {}),
        },
    )


def search_openalex(
    query: str,
    limit: int,
    cfg: dict[str, Any],
    requester: Any = None,
    **opts: Any,
) -> AdapterResult:
    """Search scholarly works across venues and preprints via OpenAlex."""
    del opts
    started_at = time.monotonic()
    q = query.strip()
    if not q:
        return AdapterResult(
            ok=False,
            adapter="openalex",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message="Empty OpenAlex search query",
            duration_ms=_elapsed_ms(started_at),
        )
    count, cap_note = clamp_limit(limit, 50)
    timeout_sec = max(1, int(cfg.get("timeout_sec") or 20))
    params = _openalex_params(cfg, {"search": q, "per-page": count})
    api_url = f"{_OPENALEX_API_BASE}?{urlencode(params)}"
    headers = {"User-Agent": str(cfg.get("user_agent") or _DEFAULT_UA), "Accept": "application/json"}
    raw, err = _http_get(api_url, headers, timeout_sec, "openalex", requester=requester)
    if err is not None:
        return err
    try:
        payload = json.loads((raw or b"").decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        return AdapterResult(
            ok=False,
            adapter="openalex",
            content="",
            error_code=ErrorCode.EXEC_ERROR,
            error_message=f"Invalid OpenAlex JSON: {exc}",
            duration_ms=_elapsed_ms(started_at),
        )
    results = payload.get("results") if isinstance(payload, dict) else None
    if results is None:
        return AdapterResult(
            ok=False,
            adapter="openalex",
            content="",
            error_code=ErrorCode.EXEC_ERROR,
            error_message=f"OpenAlex sent no result list: {str(payload)[:200]}",
            duration_ms=_elapsed_ms(started_at),
        )
    if not isinstance(results, list) or not results:
        return AdapterResult(
            ok=False,
            adapter="openalex",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message=f"No OpenAlex works matched query: {q}",
            duration_ms=_elapsed_ms(started_at),
            meta={"query": q, "count": 0},
        )
    lines = [f"# OpenAlex Search: {q}", ""]
    for idx, work in enumerate(results[:count], start=1):
        if not isinstance(work, dict):
            continue
        f = _extract_openalex_fields(work)
        lines.append(
            f"{idx}. **{f['title']}** ({'RETRACTED, ' if f['retracted'] else ''}{f['year']}, {f['cited_by_count']} citations, {f['venue']}, license: {f['license']})"
        )
        lines.append(f"   - Authors: {_format_authors(f['authors'])}")
        oa_part = f" | OA: {f['oa_url']}" if f["oa_url"] else ""
        lines.append(f"   - URL: {f['url']}{oa_part}")
        if f["abstract"]:
            snippet = f["abstract"][:300].rstrip() + ("..." if len(f["abstract"]) > 300 else "")
            lines.append(f"   - Abstract: {snippet}")
    return AdapterResult(
        ok=True,
        adapter="openalex",
        content="\n".join(lines).strip(),
        error_code=ErrorCode.OK,
        duration_ms=_elapsed_ms(started_at),
        meta={"query": q, "count": min(count, len(results)), **cap_note},
    )
