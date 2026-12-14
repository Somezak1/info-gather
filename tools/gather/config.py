"""Policy configuration loader and URL classification for gather."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

DEFAULT_POLICY_PATH = Path(__file__).resolve().parent / "routing.toml"

_REQUIRED_POLICY_SECTIONS = ("channels", "adapters", "presets")


def load_policy(path: Path | None = None) -> dict[str, Any]:
    """Load and validate a routing policy TOML file.

    Ensures required top-level sections (`channels`, `adapters`, `presets`) exist
    and defaults `domain_overrides` to an empty dict when omitted.
    """
    target = path or DEFAULT_POLICY_PATH
    with target.open("rb") as fh:
        policy = tomllib.load(fh)

    for section in _REQUIRED_POLICY_SECTIONS:
        if section not in policy or not isinstance(policy[section], dict):
            raise ValueError(f"Missing required policy section: {section}")

    if "domain_overrides" not in policy:
        policy["domain_overrides"] = {}
    elif not isinstance(policy["domain_overrides"], dict):
        raise ValueError("Policy section 'domain_overrides' must be a table")

    return policy


def _normalize_host(host: str) -> str:
    return host.strip().lower().rstrip(".")


def _matches_domain(host: str, domain: str) -> bool:
    normalized = _normalize_host(domain)
    if not normalized:
        return False
    return host == normalized or host.endswith(f".{normalized}")


def classify_url(url: str, policy: dict[str, Any]) -> tuple[str, list[str]]:
    """Classify a URL into `(channel, fetch_chain)` using `policy`.

    Applies `[domain_overrides]` precedence over `[channels.<ch>.domains]`,
    matching case-insensitively on exact host or `.domain` suffix boundaries
    after stripping port and trailing dots. Falls back to
    `("web", policy["channels"]["web"]["fetch_chain"])`.
    """
    channels = policy["channels"]
    web_chain = list(channels["web"]["fetch_chain"])

    parsed = urlparse(url.strip())
    raw_host = parsed.hostname or ""
    host = _normalize_host(raw_host)
    if not host:
        return ("web", web_chain)

    matched_channel = "web"
    matched_chain = web_chain
    best_domain_len = -1

    for channel_name, channel_cfg in channels.items():
        for domain in channel_cfg.get("domains", []):
            norm_domain = _normalize_host(domain)
            if _matches_domain(host, norm_domain) and len(norm_domain) > best_domain_len:
                best_domain_len = len(norm_domain)
                matched_channel = channel_name
                matched_chain = list(channel_cfg.get("fetch_chain", web_chain))

    best_override_len = -1
    override_chain: list[str] | None = None
    for override_domain, chain in policy.get("domain_overrides", {}).items():
        norm_domain = _normalize_host(override_domain)
        if _matches_domain(host, norm_domain) and len(norm_domain) > best_override_len:
            best_override_len = len(norm_domain)
            override_chain = list(chain)

    if override_chain is not None:
        return (matched_channel, override_chain)

    return (matched_channel, matched_chain)
