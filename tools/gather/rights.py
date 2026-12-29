"""Copyright provenance classification and private-creator reuse guardrails."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

SOCIAL_CREATOR_CHANNELS = frozenset({"douyin", "xiaohongshu", "bilibili", "x", "youtube"})

PRIVATE_CREATOR_DOMAINS = (
    "douyin.com",
    "iesdouyin.com",
    "douyinvod.com",
    "xiaohongshu.com",
    "xhslink.com",
    "xhscdn.com",
    "rednote.com",
    "bilibili.com",
    "b23.tv",
    "bilivideo.com",
    "x.com",
    "twitter.com",
    "twimg.com",
    "youtube.com",
    "youtu.be",
    "googlevideo.com",
    "tiktok.com",
    "instagram.com",
    "zhihu.com",
)

_LICENSE_LINE_RE = re.compile(r"(?m)^\s*-\s*License:\s*(.+?)\s*$")
_PERMISSIVE_NO_ATTR_RE = re.compile(
    r"\bcc0\b|public[\s_-]*domain|\bpd(?:m|-[a-z0-9]+)?\b|\bunlicense\b|no known copyright|pexels license",
    re.IGNORECASE,
)
_PERMISSIVE_WITH_ATTR_RE = re.compile(
    r"\bcc[\s_-]*by(?:[\s_-]*(?:sa|nd|nc|[\d.]+))*\b|\bapache\b|\bmit\b|\bbsd\b|\bgpl\b|\blgpl\b|\bmpl\b|\bnasa\b",
    re.IGNORECASE,
)
_RESTRICTED_RE = re.compile(
    r"all rights reserved|fair[\s_-]*use|non[\s_-]*free|copyrighted|restricted|proprietary"
    r"|(?<![a-z0-9])nd(?![a-z0-9])|no[\s_-]*deriv",  # no-derivatives forbids the editing assets are gathered for
    re.IGNORECASE,
)
_NONCOMMERCIAL_RE = re.compile(r"(?<![a-z0-9])cc(?![a-z0-9])[\s\S]*(?<![a-z0-9])nc(?![a-z])|non[\s_-]*commercial", re.IGNORECASE)


def is_private_creator_url(url: str) -> bool:
    """Return True if `url` belongs to a social/UGC platform whose uploads are creator-owned."""
    host = (urlparse(url.strip()).hostname or "").lower().rstrip(".")
    if not host:
        return False
    return any(host == dom or host.endswith(f".{dom}") for dom in PRIVATE_CREATOR_DOMAINS)


def classify_license_terms(license_text: str) -> str:
    """Map a free-text license label to a normalized reuse status."""
    cleaned = (license_text or "").strip()
    if not cleaned:
        return "unverified"
    if _RESTRICTED_RE.search(cleaned):
        return "restricted_do_not_reuse"
    if _NONCOMMERCIAL_RE.search(cleaned):
        return "reusable_noncommercial_attribution"
    if _PERMISSIVE_NO_ATTR_RE.search(cleaned):
        return "reusable_no_attribution"
    if _PERMISSIVE_WITH_ATTR_RE.search(cleaned):
        return "reusable_with_attribution"
    return "unverified"


def is_open_license(license_text: str, *, allow_noncommercial: bool = False) -> bool:
    """Return True when `license_text` clearly indicates an openly reusable license."""
    status = classify_license_terms(license_text)
    if status in {"reusable_no_attribution", "reusable_with_attribution"}:
        return True
    return allow_noncommercial and status == "reusable_noncommercial_attribution"


def infer_channel_rights(
    channel: str,
    content: str = "",
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Attach conservative, honest provenance metadata for a completed gather run."""
    ch = (channel or "web").strip().lower()
    meta_dict = meta or {}
    if ch == "media" or meta_dict.get("open_media_catalog"):
        return {
            "source_type": "open_media_catalog",
            "license": str(meta_dict.get("license") or "per-item open license (see output)"),
            "usage_rights": str(meta_dict.get("usage_rights") or "verify_per_item_attribution"),
        }
    if ch in SOCIAL_CREATOR_CHANNELS:
        return {
            "source_type": "social_creator",
            "license": "unknown / creator-owned",
            "usage_rights": "reference_only",
            "note": "Do not splice private creator media into published videos without explicit permission.",
        }
    if ch == "zhihu":
        return {
            "source_type": "community_post",
            "license": "unknown / author-owned",
            "usage_rights": "reference_only",
        }
    if ch == "github":
        m = _LICENSE_LINE_RE.search(content or "")
        lic = m.group(1).strip() if m and m.group(1).strip() != "N/A" else "see repository LICENSE"
        return {
            "source_type": "open_source",
            "license": lic,
            "usage_rights": "check_license",
        }
    if ch in {"arxiv", "openalex", "academic"}:
        lic = str(meta_dict.get("license") or "").strip()
        if not lic:
            m = _LICENSE_LINE_RE.search(content or "")
            lic = m.group(1).strip() if m else "verify_paper_license"
        return {
            "source_type": "academic_paper",
            "license": lic,
            "usage_rights": "reference_and_cite",
        }
    return {
        "source_type": "web_page",
        "license": "unknown / verify_source",
        "usage_rights": "reference_only",
    }
