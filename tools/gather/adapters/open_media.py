"""Zero-dependency open-license media search & provenance-tracked asset downloads.

Providers (commercial-safe open licenses filtered by default):
- ``wikimedia``: Wikimedia Commons API (no key; CC0 / Public Domain / CC BY / CC BY-SA)
- ``nasa``: NASA Image and Video Library API (no key; public domain / NASA guidelines)
- ``internet_archive``: Internet Archive search API (no key; publicdomain / CC filter)
- ``pexels``: Pexels Photo & Video API (optional; requires ``PEXELS_API_KEY``)
"""

from __future__ import annotations

import hashlib
import html
import json
import mimetypes
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode, urlparse

from tools.gather.adapters.base import AdapterResult, ErrorCode, clamp_limit
from tools.gather.rights import (
    classify_license_terms,
    is_open_license,
    is_private_creator_url,
)
from tools.gather.storage import date_dir_from_run_id, slugify

_WIKIMEDIA_API = "https://commons.wikimedia.org/w/api.php"
_NASA_API = "https://images-api.nasa.gov/search"
_IA_API = "https://archive.org/advancedsearch.php"
_PEXELS_PHOTO_API = "https://api.pexels.com/v1/search"
_PEXELS_VIDEO_API = "https://api.pexels.com/videos/search"
_DEFAULT_UA = "gather-open-media/1.0 (https://github.com/Somezak1/info-gather)"
_TAG_RE = re.compile(r"<[^>]+>")
_CHUNK_BYTES = 65536
# Internet Archive licences are typed in by uploaders, not checked by the archive.
_UPLOADER_CLAIM = "uploader_claim_verify_before_publish"
VALID_MEDIA_TYPES = ("all", "image", "video")
_ALLOWED_ASSET_EXTS = {
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg",
    ".mp4", ".webm", ".mov", ".ogv", ".mp3", ".wav", ".ogg", ".m4a", ".pdf",
}


def _elapsed_ms(started_at: float) -> int:
    return int((time.monotonic() - started_at) * 1000)


def _strip_html(raw: Any) -> str:
    text = html.unescape(_TAG_RE.sub("", str(raw or "")))
    return " ".join(text.split()).strip()


def _get_json(
    url: str,
    headers: dict[str, str],
    timeout_sec: int,
    adapter_name: str,
    requester: Any = None,
) -> tuple[Any | None, AdapterResult | None]:
    started_at = time.monotonic()

    def _default(u: str, h: dict[str, str], t: int) -> tuple[int, dict[str, str], bytes]:
        req = urllib.request.Request(u, headers=h)
        with urllib.request.urlopen(req, timeout=t) as resp:
            return int(getattr(resp, "status", 200)), dict(resp.headers.items()), resp.read()

    call = requester or _default
    try:
        _, _, body = call(url, headers, timeout_sec)
        if isinstance(body, (dict, list)):
            return body, None
        raw_text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else str(body)
        return json.loads(raw_text), None
    except urllib.error.HTTPError as exc:
        try:
            exc.close()
        except Exception:
            pass
        code = ErrorCode.BLOCKED_ANTIBOT if exc.code in (403, 429) else (
            ErrorCode.AUTH_REQUIRED if exc.code == 401 else ErrorCode.EXEC_ERROR
        )
        return None, AdapterResult(
            ok=False,
            adapter=adapter_name,
            content="",
            error_code=code,
            error_message=f"{adapter_name} HTTP {exc.code}: {exc.reason}",
            duration_ms=_elapsed_ms(started_at),
            meta={"status": exc.code, "url": url},
        )
    except (TimeoutError, urllib.error.URLError) as exc:
        reason = getattr(exc, "reason", exc)
        is_to = isinstance(exc, TimeoutError) or isinstance(reason, TimeoutError) or "timed out" in str(reason).lower()
        return None, AdapterResult(
            ok=False,
            adapter=adapter_name,
            content="",
            error_code=ErrorCode.TIMEOUT if is_to else ErrorCode.EXEC_ERROR,
            error_message=str(reason or exc),
            duration_ms=_elapsed_ms(started_at),
        )
    except (json.JSONDecodeError, Exception) as exc:
        return None, AdapterResult(
            ok=False,
            adapter=adapter_name,
            content="",
            error_code=ErrorCode.EXEC_ERROR,
            error_message=str(exc),
            duration_ms=_elapsed_ms(started_at),
        )


def _no_result_list(adapter: str, data: Any, started_at: float) -> AdapterResult:
    return AdapterResult(
        ok=False,
        adapter=adapter,
        content="",
        error_code=ErrorCode.EXEC_ERROR,
        error_message=f"{adapter} sent no result list: {str(data)[:200]}",
        duration_ms=_elapsed_ms(started_at),
    )


def _render_media_markdown(provider: str, query: str, media_type: str, items: list[dict[str, Any]], filtered_out: int = 0) -> str:
    lines = [
        f"# Open-License Media Search ({provider}): {query}",
        "",
        f"- Media Type: {media_type}",
        f"- Returned: {len(items)} (filtered out non-open/unverified: {filtered_out})",
        "- Note: Download items with `gather asset \"<download_url>\" --source "
        f"{provider} --license \"<license>\" --author \"<author>\" --source-page \"<source_page>\"`.",
        "",
    ]
    for idx, it in enumerate(items, start=1):
        lines.append(f"{idx}. **{it['title']}** (`{it['media_type']}`, license: `{it['license']}`)")
        lines.append(f"   - usage_rights: {it['usage_rights']}")
        lines.append(f"   - author: {it['author'] or 'unknown'}")
        lines.append(f"   - license: {it['license']}")
        if it.get("license_url"):
            lines.append(f"   - license_url: {it['license_url']}")
        if it.get("dimensions"):
            lines.append(f"   - dimensions: {it['dimensions']}")
        if it.get("mime"):
            lines.append(f"   - mime: {it['mime']}")
        if it.get("source_page"):
            lines.append(f"   - source_page: {it['source_page']}")
        if it.get("download_url"):
            lines.append(f"   - download_url: {it['download_url']}")
        else:
            lines.append("   - download_url: no direct file link was found; pick a file on the source page")
        if it.get("description"):
            lines.append(f"   - description: {it['description'][:220]}")
    return "\n".join(lines).strip()


def search_wikimedia(
    query: str,
    limit: int,
    cfg: dict[str, Any],
    *,
    media_type: str = "all",
    allow_noncommercial: bool = False,
    requester: Any = None,
    **opts: Any,
) -> AdapterResult:
    """Search Wikimedia Commons for openly licensed photos and videos."""
    del opts
    started_at = time.monotonic()
    count, cap_note = clamp_limit(limit, 30)
    mtype = media_type if media_type in VALID_MEDIA_TYPES else "all"
    search_q = query.strip()
    if mtype == "image":
        search_q = f"{search_q} filetype:bitmap"
    elif mtype == "video":
        search_q = f"{search_q} filetype:video"
    params = {
        "action": "query",
        "format": "json",
        "generator": "search",
        "gsrnamespace": 6,
        "gsrsearch": search_q,
        "gsrlimit": min(50, count * 2),
        "prop": "imageinfo",
        "iiprop": "url|size|mime|extmetadata",
    }
    url = f"{_WIKIMEDIA_API}?{urlencode(params)}"
    headers = {"User-Agent": str(cfg.get("user_agent") or _DEFAULT_UA)}
    timeout_sec = max(1, int(cfg.get("timeout_sec") or 20))
    data, err = _get_json(url, headers, timeout_sec, "wikimedia", requester=requester)
    if err is not None:
        return err

    api_error = (data or {}).get("error")  # MediaWiki reports overload with HTTP 200
    if api_error:
        return AdapterResult(
            ok=False,
            adapter="wikimedia",
            content="",
            error_code=ErrorCode.EXEC_ERROR,
            error_message=f"Wikimedia Commons API error: {api_error.get('info') or api_error.get('code')}",
            duration_ms=_elapsed_ms(started_at),
        )
    pages = ((data or {}).get("query") or {}).get("pages") or {}
    if not isinstance(pages, dict) or not pages:
        return AdapterResult(
            ok=False,
            adapter="wikimedia",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message=f"No Wikimedia Commons files matched query: {query}",
            duration_ms=_elapsed_ms(started_at),
        )

    items: list[dict[str, Any]] = []
    filtered = 0
    for page in sorted(pages.values(), key=lambda p: int(p.get("index") or 9999)):
        infos = page.get("imageinfo") or []
        if not infos or not isinstance(infos[0], dict):
            continue
        info = infos[0]
        mime = str(info.get("mime") or "").lower()
        kind = "video" if mime.startswith("video/") else ("image" if mime.startswith("image/") else "other")
        if mtype == "image" and kind != "image":
            continue
        if mtype == "video" and kind != "video":
            continue
        ext = info.get("extmetadata") or {}
        if _strip_html((ext.get("NonFree") or {}).get("value")).lower() == "true":
            filtered += 1
            continue
        lic = _strip_html((ext.get("LicenseShortName") or {}).get("value"))
        if not is_open_license(lic, allow_noncommercial=allow_noncommercial):
            filtered += 1
            continue
        author = _strip_html((ext.get("Artist") or {}).get("value"))
        desc = _strip_html((ext.get("ImageDescription") or {}).get("value"))
        lic_url = _strip_html((ext.get("LicenseUrl") or {}).get("value"))
        w, h = info.get("width"), info.get("height")
        dims = f"{w}x{h}" if w and h else ""
        items.append(
            {
                "title": str(page.get("title") or "").removeprefix("File:"),
                "media_type": kind,
                "license": lic,
                "license_url": lic_url,
                "usage_rights": classify_license_terms(lic),
                "author": author[:120],
                "dimensions": dims,
                "mime": mime,
                "source_page": str(info.get("descriptionurl") or ""),
                "download_url": str(info.get("url") or ""),
                "description": desc,
            }
        )
        if len(items) >= count:
            break

    if not items:
        return AdapterResult(
            ok=False,
            adapter="wikimedia",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message=f"No openly licensed Wikimedia Commons items matched query: {query} (filtered {filtered})",
            duration_ms=_elapsed_ms(started_at),
            meta={"query": query, "filtered_out": filtered},
        )
    return AdapterResult(
        ok=True,
        adapter="wikimedia",
        content=_render_media_markdown("wikimedia", query, mtype, items, filtered_out=filtered),
        error_code=ErrorCode.OK,
        duration_ms=_elapsed_ms(started_at),
        meta={"query": query, "count": len(items), "filtered_out": filtered, "open_media_catalog": True, **cap_note},
    )


_NASA_VIDEO_SUFFIX_ORDER = ("~medium.mp4", "~mobile.mp4", "~small.mp4", "~large.mp4", "~orig.mp4", ".mp4")


def _normalize_nasa_url(raw_url: str) -> str:
    """Percent-encode unescaped spaces in NASA asset URLs and prefer HTTPS."""
    url = str(raw_url or "").strip()
    if not url:
        return ""
    if url.startswith("http://images-assets.nasa.gov/"):
        url = "https://" + url[len("http://"):]
    return quote(url, safe=":/?=&%#")


def _resolve_nasa_video_url(
    collection_href: str,
    headers: dict[str, str],
    timeout_sec: int,
    requester: Any = None,
) -> str:
    """Resolve a NASA video `collection.json` manifest to a direct HTTPS MP4 URL."""
    safe_href = _normalize_nasa_url(collection_href)
    if not safe_href:
        return ""
    if not safe_href.lower().endswith(".json"):
        return safe_href
    assets, err = _get_json(safe_href, headers, min(8, timeout_sec), "nasa", requester=requester)
    if err is not None or not isinstance(assets, list):
        return safe_href
    mp4s = [_normalize_nasa_url(str(a)) for a in assets if isinstance(a, str) and str(a).strip().lower().endswith(".mp4")]
    for suffix in _NASA_VIDEO_SUFFIX_ORDER:
        for cand in mp4s:
            if cand.lower().endswith(suffix):
                return cand
    return safe_href


def search_nasa(
    query: str,
    limit: int,
    cfg: dict[str, Any],
    *,
    media_type: str = "all",
    requester: Any = None,
    **opts: Any,
) -> AdapterResult:
    """Search the official NASA Image and Video Library (public domain guidelines)."""
    del opts
    started_at = time.monotonic()
    count, cap_note = clamp_limit(limit, 30)
    mtype = media_type if media_type in VALID_MEDIA_TYPES else "all"
    nasa_mtype = "image,video" if mtype == "all" else mtype
    url = f"{_NASA_API}?{urlencode({'q': query.strip(), 'media_type': nasa_mtype, 'page_size': count})}"
    headers = {"User-Agent": str(cfg.get("user_agent") or _DEFAULT_UA)}
    timeout_sec = max(1, int(cfg.get("timeout_sec") or 20))
    data, err = _get_json(url, headers, timeout_sec, "nasa", requester=requester)
    if err is not None:
        return err

    if not isinstance((data or {}).get("collection"), dict):
        return _no_result_list("nasa", data, started_at)
    raw_items = data["collection"].get("items") or []
    items: list[dict[str, Any]] = []
    for raw in raw_items[:count]:
        meta_list = raw.get("data") or []
        if not meta_list or not isinstance(meta_list[0], dict):
            continue
        meta = meta_list[0]
        nasa_id = str(meta.get("nasa_id") or "").strip()
        kind = str(meta.get("media_type") or mtype)
        # NASA lists small previews first and the original last; TIFF originals are not usable in edits.
        links = [
            lnk for lnk in raw.get("links") or []
            if isinstance(lnk, dict) and re.search(r"\.(?:jpe?g|png|gif|webp)$", str(lnk.get("href") or ""), re.IGNORECASE)
        ]
        best = max(links, key=lambda lnk: int(lnk.get("width") or 0), default={})
        preview = _normalize_nasa_url(str(best.get("href") or ""))
        if kind == "video":
            dl_url = _resolve_nasa_video_url(str(raw.get("href") or ""), headers, timeout_sec, requester=requester) or preview
        else:
            dl_url = preview
        if dl_url.lower().endswith(".json"):  # NASA's file list, not a media file
            dl_url = ""
        items.append(
            {
                "title": str(meta.get("title") or nasa_id or "(untitled)").strip(),
                "media_type": kind,
                "license": "NASA Public Domain (check non-endorsement guidelines)",
                "license_url": "https://www.nasa.gov/nasa-brand-center/images-and-media/",
                "usage_rights": "reusable_with_attribution",
                "author": str(meta.get("center") or meta.get("photographer") or "NASA"),
                "dimensions": f"{best['width']}x{best.get('height')}" if kind == "image" and best.get("width") else "",
                "source_page": f"https://images.nasa.gov/details/{quote(nasa_id)}" if nasa_id else "",
                "download_url": dl_url,
                "description": _strip_html(meta.get("description") or ""),
            }
        )
    if not items:
        return AdapterResult(
            ok=False,
            adapter="nasa",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message=f"No NASA media items matched query: {query}",
            duration_ms=_elapsed_ms(started_at),
        )
    return AdapterResult(
        ok=True,
        adapter="nasa",
        content=_render_media_markdown("nasa", query, mtype, items),
        error_code=ErrorCode.OK,
        duration_ms=_elapsed_ms(started_at),
        meta={"query": query, "count": len(items), "open_media_catalog": True, **cap_note},
    )


def search_internet_archive(
    query: str,
    limit: int,
    cfg: dict[str, Any],
    *,
    media_type: str = "all",
    allow_noncommercial: bool = False,
    requester: Any = None,
    **opts: Any,
) -> AdapterResult:
    """Search Internet Archive strictly filtered to public-domain or CC-licensed items."""
    del opts
    started_at = time.monotonic()
    count, cap_note = clamp_limit(limit, 30)
    mtype = media_type if media_type in VALID_MEDIA_TYPES else "all"
    mt_clause = (
        "mediatype:image"
        if mtype == "image"
        else ("mediatype:movies" if mtype == "video" else "mediatype:(image OR movies)")
    )
    # Avoid unescaped '/' inside Solr wildcard clauses (parsed as regex delimiters by archive.org);
    # exact open-license & non-commercial filtering is enforced below via `is_open_license()`.
    lic_clause = "(licenseurl:*publicdomain* OR licenseurl:*creativecommons*)"
    q_expr = f"({query.strip()}) AND {mt_clause} AND {lic_clause}"
    params = [
        ("q", q_expr),
        ("fl[]", "identifier"),
        ("fl[]", "title"),
        ("fl[]", "creator"),
        ("fl[]", "mediatype"),
        ("fl[]", "licenseurl"),
        ("fl[]", "description"),
        ("rows", str(min(50, count * 2))),
        ("page", "1"),
        ("output", "json"),
    ]
    url = f"{_IA_API}?{urlencode(params)}"
    headers = {"User-Agent": str(cfg.get("user_agent") or _DEFAULT_UA)}
    timeout_sec = max(1, int(cfg.get("timeout_sec") or 20))
    data, err = _get_json(url, headers, timeout_sec, "internet_archive", requester=requester)
    if err is not None:
        return err

    if not isinstance((data or {}).get("response"), dict):
        return _no_result_list("internet_archive", data, started_at)
    docs = data["response"].get("docs") or []
    items: list[dict[str, Any]] = []
    filtered = 0
    for doc in docs:
        ident = str(doc.get("identifier") or "").strip()
        if not ident:
            continue
        lic_url = str(doc.get("licenseurl") or "").strip()
        low = lic_url.lower()
        if "publicdomain/zero" in low:
            lic_label = "CC0"
        elif "publicdomain" in low:
            lic_label = "Public Domain"
        elif "creativecommons.org/licenses/" in low:
            seg = low.split("creativecommons.org/licenses/", 1)[1].strip("/").split("/")[:2]
            lic_label = "CC " + " ".join(s.upper() for s in seg)
        else:
            lic_label = ""
        if not is_open_license(lic_label, allow_noncommercial=allow_noncommercial):
            filtered += 1
            continue
        creator = doc.get("creator")
        author = ", ".join(str(c) for c in creator) if isinstance(creator, list) else str(creator or "unknown")
        kind = "video" if doc.get("mediatype") == "movies" else "image"
        items.append(
            {
                "title": str(doc.get("title") or ident).strip(),
                "media_type": kind,
                "license": lic_label,
                "license_url": lic_url,
                "usage_rights": _UPLOADER_CLAIM,
                "author": author[:120],
                "source_page": f"https://archive.org/details/{quote(ident)}",
                "download_url": f"https://archive.org/download/{quote(ident)} (file list: fetch it, then pass one file URL)",
                "description": _strip_html(doc.get("description") or ""),
            }
        )
        if len(items) >= count:
            break

    if not items:
        return AdapterResult(
            ok=False,
            adapter="internet_archive",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message=f"No openly licensed Internet Archive items matched query: {query} (filtered {filtered})",
            duration_ms=_elapsed_ms(started_at),
            meta={"query": query, "filtered_out": filtered},
        )
    return AdapterResult(
        ok=True,
        adapter="internet_archive",
        content=_render_media_markdown("internet_archive", query, mtype, items, filtered_out=filtered),
        error_code=ErrorCode.OK,
        duration_ms=_elapsed_ms(started_at),
        meta={"query": query, "count": len(items), "filtered_out": filtered, "open_media_catalog": True, **cap_note},
    )


def search_pexels(
    query: str,
    limit: int,
    cfg: dict[str, Any],
    *,
    media_type: str = "all",
    requester: Any = None,
    **opts: Any,
) -> AdapterResult:
    """Search Pexels stock photos or videos (optional; requires `PEXELS_API_KEY`)."""
    del opts
    started_at = time.monotonic()
    api_key = os.environ.get("PEXELS_API_KEY", "").strip()
    if not api_key:
        return AdapterResult(
            ok=False,
            adapter="pexels",
            content="",
            error_code=ErrorCode.NOT_INSTALLED,
            error_message="Missing PEXELS_API_KEY (optional; free key at pexels.com/api)",
            duration_ms=_elapsed_ms(started_at),
        )
    count, cap_note = clamp_limit(limit, 30)
    mtype = "video" if media_type == "video" else "image"
    endpoint = _PEXELS_VIDEO_API if mtype == "video" else _PEXELS_PHOTO_API
    url = f"{endpoint}?{urlencode({'query': query.strip(), 'per_page': count})}"
    headers = {"Authorization": api_key, "User-Agent": str(cfg.get("user_agent") or _DEFAULT_UA)}
    timeout_sec = max(1, int(cfg.get("timeout_sec") or 20))
    data, err = _get_json(url, headers, timeout_sec, "pexels", requester=requester)
    if err is not None:
        return err

    items: list[dict[str, Any]] = []
    if mtype == "video":
        for v in (data or {}).get("videos") or []:
            files = sorted(
                (v.get("video_files") or []),
                key=lambda f: abs(int(f.get("height") or 9999) - 720),
            )
            best = files[0] if files else {}
            items.append(
                {
                    "title": f"Pexels Video {v.get('id')} ({v.get('duration', '?')}s)",
                    "media_type": "video",
                    "license": "Pexels License",
                    "license_url": "https://www.pexels.com/license/",
                    "usage_rights": "reusable_no_attribution",
                    "author": str((v.get("user") or {}).get("name") or "unknown"),
                    "dimensions": f"{best.get('width')}x{best.get('height')}" if best.get("width") else "",
                    "mime": str(best.get("file_type") or "video/mp4"),
                    "source_page": str(v.get("url") or ""),
                    "download_url": str(best.get("link") or ""),
                    "description": "",
                }
            )
    else:
        for ph in (data or {}).get("photos") or []:
            src = ph.get("src") or {}
            items.append(
                {
                    "title": str(ph.get("alt") or f"Pexels Photo {ph.get('id')}").strip(),
                    "media_type": "image",
                    "license": "Pexels License",
                    "license_url": "https://www.pexels.com/license/",
                    "usage_rights": "reusable_no_attribution",
                    "author": str(ph.get("photographer") or "unknown"),
                    "dimensions": f"{ph.get('width')}x{ph.get('height')}" if ph.get("width") else "",
                    "mime": "image/jpeg",
                    "source_page": str(ph.get("url") or ""),
                    "download_url": str(src.get("large2x") or src.get("original") or ""),
                    "description": "",
                }
            )
    if media_type == "all":
        cap_note = {"warnings": [*cap_note.get("warnings", []), "Pexels was searched for photos only; use --media-type video for footage"]}
    if not items:
        return AdapterResult(
            ok=False,
            adapter="pexels",
            content="",
            error_code=ErrorCode.EMPTY,
            error_message=f"No Pexels {mtype}s matched query: {query}",
            duration_ms=_elapsed_ms(started_at),
        )
    return AdapterResult(
        ok=True,
        adapter="pexels",
        content=_render_media_markdown("pexels", query, mtype, items),
        error_code=ErrorCode.OK,
        duration_ms=_elapsed_ms(started_at),
        meta={"query": query, "count": len(items), "open_media_catalog": True, **cap_note},
    )


def download_asset(
    url: str,
    *,
    media_root: Path,
    run_id: str,
    source: str,
    license_label: str,
    author: str = "",
    source_page: str = "",
    reference_only: bool = False,
    max_mb: float = 50.0,
    timeout_sec: int = 60,
    explicit_path: Path | None = None,
    opener: Any = None,
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Stream-download a media file with copyright gating and sidecar `.meta.json`.

    Returns `(metadata, error_code, error_message)`.
    """
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None, ErrorCode.EXEC_ERROR.value, f"Unsupported URL scheme: {parsed.scheme or '<empty>'}"

    from_private = is_private_creator_url(url) or (bool(source_page) and is_private_creator_url(source_page))
    lic_status = classify_license_terms(license_label)
    if not reference_only:
        if from_private:
            return (
                None,
                "COPYRIGHT_BLOCKED",
                "Refused to save private social-creator media into reusable assets. "
                "Use an open-license catalog (wikimedia/nasa/internet_archive/pexels) or pass "
                "--reference-only (stored separately, do not publish).",
            )
        if lic_status in {"restricted_do_not_reuse", "unverified"}:
            return (
                None,
                "COPYRIGHT_BLOCKED",
                f"License '{license_label}' is '{lic_status}'; provide a verified open license "
                "(e.g. CC0, Public Domain, CC BY 4.0, Pexels License) or pass --reference-only.",
            )

    usage_rights = "reference_only_do_not_publish" if (reference_only or from_private) else lic_status
    if usage_rights == lic_status and source.strip().lower() == "internet_archive":
        usage_rights = _UPLOADER_CLAIM
    max_bytes = int(max(1.0, float(max_mb)) * 1024 * 1024)
    req = urllib.request.Request(url, headers={"User-Agent": _DEFAULT_UA})
    open_fn = opener or urllib.request.urlopen

    bucket = "reference" if usage_rights == "reference_only_do_not_publish" else "reusable"
    raw_ext = Path(parsed.path).suffix.lower()
    short_id = run_id.rsplit("-", 1)[-1]
    stem = f"{slugify(source, 16)}-{slugify(Path(parsed.path).stem or 'asset', 36)}-{short_id}"

    try:
        with open_fn(req, timeout=timeout_sec) as resp:
            headers = getattr(resp, "headers", {}) or {}
            content_type = str(headers.get("Content-Type", "application/octet-stream")).split(";", 1)[0].strip().lower()
            is_text = content_type.startswith("text/") or (
                content_type.endswith(("json", "xml")) and content_type != "image/svg+xml"
            )
            # Code hosts send SVG files as plain text or XML; then the content decides.
            maybe_svg = is_text and raw_ext == ".svg" and content_type != "text/html"
            if is_text and not maybe_svg:
                return None, ErrorCode.EXEC_ERROR.value, f"URL sent {content_type}, not a media file; pass the direct file URL"
            final_url = str(resp.geturl()) if hasattr(resp, "geturl") else url
            if not reference_only and is_private_creator_url(final_url):
                return None, "COPYRIGHT_BLOCKED", f"The link leads to private social-creator media ({urlparse(final_url).hostname}); pass --reference-only"
            cl_raw = headers.get("Content-Length")
            if cl_raw and str(cl_raw).isdigit() and int(cl_raw) > max_bytes:
                size_mb = round(int(cl_raw) / (1024 * 1024), 2)
                return None, ErrorCode.EXEC_ERROR.value, f"Asset size ({size_mb} MB) exceeds --max-mb ({max_mb} MB)"
            guessed_ext = mimetypes.guess_extension(content_type) or ""
            ext = raw_ext if raw_ext in _ALLOWED_ASSET_EXTS else (guessed_ext if guessed_ext in _ALLOWED_ASSET_EXTS else ".bin")
            dest = (
                Path(explicit_path).expanduser()
                if explicit_path is not None
                else Path(media_root) / bucket / date_dir_from_run_id(run_id) / f"{stem}{ext}"
            )
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(dest.suffix + ".part")
            hasher = hashlib.sha256()
            total = 0
            try:
                with tmp.open("wb") as fh:
                    while True:
                        chunk = resp.read(_CHUNK_BYTES)
                        if not chunk:
                            break
                        if maybe_svg and total == 0 and not re.search(rb"<(?:\w+:)?svg\b", chunk):
                            raise ValueError(f"URL sent {content_type} without an SVG image in it")
                        total += len(chunk)
                        if total > max_bytes:
                            raise ValueError(f"Asset exceeded --max-mb limit ({max_mb} MB) during download")
                        hasher.update(chunk)
                        fh.write(chunk)
                if total == 0:
                    raise ValueError("The server sent an empty file")
                if cl_raw and str(cl_raw).isdigit() and total < int(cl_raw):
                    raise ValueError(f"Download was cut off: got {total} of {cl_raw} bytes")
                os.replace(tmp, dest)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise
    except ValueError as exc:
        return None, ErrorCode.EXEC_ERROR.value, str(exc)
    except urllib.error.HTTPError as exc:
        try:
            exc.close()
        except Exception:
            pass
        return None, ErrorCode.BLOCKED_ANTIBOT.value if exc.code in (403, 429) else ErrorCode.EXEC_ERROR.value, f"HTTP {exc.code}: {exc.reason}"
    except Exception as exc:
        return None, ErrorCode.EXEC_ERROR.value, str(exc)

    resolved_dest = dest.resolve()
    sidecar = resolved_dest.with_name(resolved_dest.name + ".meta.json")
    metadata = {
        "run_id": run_id,
        "asset_path": str(resolved_dest),
        "meta_path": str(sidecar),
        "bucket": bucket,
        "url": url,
        "source": source.strip().lower(),
        "source_page": source_page.strip() or None,
        "author": author.strip() or "unknown",
        "license": license_label.strip(),
        "usage_rights": usage_rights,
        "content_type": content_type,
        "bytes": total,
        "size_mb": round(total / (1024 * 1024), 3),
        "sha256": hasher.hexdigest(),
        "downloaded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    sidecar.write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return metadata, None, None
