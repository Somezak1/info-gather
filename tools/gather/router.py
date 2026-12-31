"""Policy-driven fallback router and adapter registry for gather."""

from __future__ import annotations

import contextlib
import re
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tools.gather import asr as asr_mod
from tools.gather import rights as rights_mod
from tools.gather.adapters import (
    academic_api,
    bsk_adapter,
    douyin_dl,
    firecrawl_cli,
    github_api,
    http_basic,
    open_media,
    opencli_adapter,
    scrapling_cli,
    ytdlp_adapter,
)
from tools.gather.adapters.base import GARBLED_MIN, AdapterResult, ErrorCode, other_page
from tools.gather.adapters.page_notices import WEB_ADAPTERS, page_notices
from tools.gather.config import classify_url
from tools.gather.guard import RateGuard
from tools.gather.storage import (
    build_envelope,
    date_dir_from_run_id,
    make_run_id,
    sanitize_task_id,
    write_output,
)
from tools.gather.telemetry import append_run

_ADAPTER_CFG_ALIASES = {
    "scrapling_http": "scrapling",
    "scrapling_stealth": "scrapling",
    "bsk_handoff": "bsk",
}

_DEFAULT_COOLDOWN_SEC = 900
_DEFAULT_HEADLESS_CONCURRENCY = 1
_DEFAULT_SHORT_VIDEO_SEC = 300.0
_DEFAULT_MEDIUM_VIDEO_SEC = 900.0
_DEFAULT_VIDEO_MAX_HEIGHT = 480
_DEFAULT_VIDEO_MAX_MB = 50.0
_DEFAULT_MAX_DIRECT_VIDEOS = 2
_DEFAULT_REVIEW_EVERY_RUNS = 50
_DEFAULT_REVIEW_CONSECUTIVE_ISSUES = 3
_VIDEO_CHANNELS = frozenset({"youtube", "bilibili", "douyin"})
_MEDIA_MODE_LABELS_ZH = {
    "direct_video": "直看视频",
    "text_then_video": "先文后画",
    "text_subtitles": "仅看原生字幕",
    "text_asr": "仅看ASR转写",
    "text_only_metadata": "仅看元数据",
}
_FIDELITY_RANK: dict[str, int] = {"low": 1, "medium": 2, "high": 3}
_DEFAULT_ADAPTER_FIDELITY: dict[str, str] = {
    "github_api": "high",
    "opencli": "high",
    "ytdlp": "high",
    "douyin_dl": "high",
    "firecrawl_cli": "high",
    "arxiv": "high",
    "openalex": "high",
    "wikimedia": "high",
    "nasa": "high",
    "internet_archive": "high",
    "pexels": "high",
    "scrapling_http": "medium",
    "scrapling_stealth": "medium",
    "bsk": "medium",
    "http_basic": "low",
}


def _inject_meta_line(markdown: str, label: str, value: str) -> str:
    if not value or re.search(rf"(?m)^\s*-\s*{re.escape(label)}:\s*", markdown):
        return markdown
    m_anchor = re.search(r"(?m)^(\s*)-\s*(?:Audio|URL|play_url):.*$", markdown)
    if m_anchor:
        indent = m_anchor.group(1)
        idx = m_anchor.end()
        return f"{markdown[:idx]}\n{indent}- {label}: {value}{markdown[idx:]}"
    return f"{markdown.rstrip()}\n\n- {label}: {value}\n"

_TERMINAL_ERROR_ACTIONS: dict[ErrorCode, tuple[str, str | None, str]] = {
    ErrorCode.RISK_CONTROL: ("risk_blocked", "COOLDOWN_ACTIVE", "Risk control triggered"),
    ErrorCode.AUTH_REQUIRED: ("failed", "LOGIN_REQUIRED", "Authentication required"),
    ErrorCode.HUMAN_BROWSER_NEEDED: (
        "failed",
        "HUMAN_BROWSER",
        "Human browser verification required",
    ),
    ErrorCode.WRITE_FORBIDDEN: ("failed", None, "Write operation forbidden"),
    ErrorCode.NOT_FOUND: ("failed", None, "Page not found"),
}
_QUEUE_RETRY_SEC = 45


def _is_unreadable(text: str) -> bool:
    """PDF/binary bytes or wrongly decoded text that a later adapter may still read."""
    is_pdf = re.match(r"\ufeff?(?:# .*\n\nSource: .*\n\n)?%PDF-\d", text)  # raw, or under the http_basic header
    return bool(is_pdf) or text[:4000].count("\ufffd") > 40


def _which_probe(default_binary: str) -> Callable[[dict[str, Any]], bool]:
    return lambda cfg: bool(shutil.which(str(cfg.get("binary") or default_binary)))


def _wrap_fetch(
    module: Any,
    attr: str,
    *,
    channel_first: bool = False,
    pass_channel_kw: bool = False,
    pass_which: bool = False,
    is_installed: Callable[[dict[str, Any]], bool] | None = None,
    passive: bool = False,
) -> Callable[..., AdapterResult]:
    def _fn(channel: str, url: str, cfg: dict[str, Any], **opts: Any) -> AdapterResult:
        fn = getattr(module, attr)
        if pass_which:
            opts.setdefault("which", shutil.which)
        if channel_first:
            return fn(channel, url, cfg, **opts)
        if pass_channel_kw:
            return fn(url, cfg, channel=channel, **opts)
        return fn(url, cfg, **opts)

    if is_installed is not None:
        _fn._gather_is_installed = is_installed  # type: ignore[attr-defined]
    if passive:
        _fn._gather_passive = True  # type: ignore[attr-defined]
    return _fn


def _wrap_search(
    module: Any,
    attr: str,
    *,
    channel_first: bool = False,
    pass_which: bool = False,
    is_installed: Callable[[dict[str, Any]], bool] | None = None,
) -> Callable[..., AdapterResult]:
    def _fn(channel: str, query: str, limit: int, cfg: dict[str, Any], **opts: Any) -> AdapterResult:
        fn = getattr(module, attr)
        if pass_which:
            opts.setdefault("which", shutil.which)
        if channel_first:
            return fn(channel, query, limit, cfg, **opts)
        return fn(query, limit, cfg, **opts)

    if is_installed is not None:
        _fn._gather_is_installed = is_installed  # type: ignore[attr-defined]
    return _fn


def _scrapling_probe(cfg: dict[str, Any]) -> bool:
    return bool(scrapling_cli.resolve_binary(cfg, which=shutil.which))


def build_default_registry() -> dict[str, dict[str, Callable[..., AdapterResult]]]:
    """Build the default adapter registry mapping adapter names to mode callables."""
    scrapling_probe = _scrapling_probe
    ytdlp_probe = _which_probe("yt-dlp")
    firecrawl_probe = _which_probe("npx")
    opencli_probe = _which_probe("opencli")
    douyin_probe = _which_probe("douyin-dl")
    bsk_probe = _which_probe("bsk")

    return {
        "http_basic": {
            "fetch": _wrap_fetch(http_basic, "fetch"),
        },
        "github_api": {
            "fetch": _wrap_fetch(github_api, "fetch"),
            "search": _wrap_search(github_api, "search"),
        },
        "ytdlp": {
            "fetch": _wrap_fetch(
                ytdlp_adapter,
                "fetch",
                pass_channel_kw=True,
                pass_which=True,
                is_installed=ytdlp_probe,
            ),
            "search": _wrap_search(
                ytdlp_adapter,
                "search",
                pass_which=True,
                is_installed=ytdlp_probe,
            ),
        },
        "scrapling_http": {
            "fetch": _wrap_fetch(
                scrapling_cli,
                "fetch_http",
                pass_which=True,
                is_installed=scrapling_probe,
            ),
        },
        "scrapling_stealth": {
            "fetch": _wrap_fetch(
                scrapling_cli,
                "fetch_stealth",
                pass_which=True,
                is_installed=scrapling_probe,
            ),
        },
        "firecrawl_cli": {
            "fetch": _wrap_fetch(
                firecrawl_cli,
                "fetch",
                pass_which=True,
                is_installed=firecrawl_probe,
            ),
            "search": _wrap_search(
                firecrawl_cli,
                "search",
                pass_which=True,
                is_installed=firecrawl_probe,
            ),
        },
        "opencli": {
            "fetch": _wrap_fetch(
                opencli_adapter,
                "fetch",
                channel_first=True,
                pass_which=True,
                is_installed=opencli_probe,
            ),
            "search": _wrap_search(
                opencli_adapter,
                "search",
                channel_first=True,
                pass_which=True,
                is_installed=opencli_probe,
            ),
        },
        "douyin_dl": {
            "fetch": _wrap_fetch(
                douyin_dl,
                "fetch",
                pass_which=True,
                is_installed=douyin_probe,
            ),
            "search": _wrap_search(
                douyin_dl,
                "search",
                pass_which=True,
                is_installed=douyin_probe,
            ),
        },
        "bsk_handoff": {
            "fetch": _wrap_fetch(
                bsk_adapter,
                "handoff",
                pass_which=True,
                passive=True,
            ),
        },
        "bsk": {
            "fetch": _wrap_fetch(
                bsk_adapter,
                "fetch_active",
                pass_which=True,
                is_installed=bsk_probe,
            ),
        },
        "arxiv": {
            "fetch": _wrap_fetch(academic_api, "fetch_arxiv"),
            "search": _wrap_search(academic_api, "search_arxiv"),
        },
        "openalex": {
            "fetch": _wrap_fetch(academic_api, "fetch_openalex"),
            "search": _wrap_search(academic_api, "search_openalex"),
        },
        "wikimedia": {
            "search": _wrap_search(open_media, "search_wikimedia"),
        },
        "nasa": {
            "search": _wrap_search(open_media, "search_nasa"),
        },
        "internet_archive": {
            "search": _wrap_search(open_media, "search_internet_archive"),
        },
        "pexels": {
            "search": _wrap_search(open_media, "search_pexels"),
        },
    }


class GatherRouter:
    """Executes policy-routed fetch, search, transcribe, and asset runs with guards."""

    def __init__(
        self,
        policy: dict[str, Any],
        guard: RateGuard,
        registry: dict[str, dict[str, Callable[..., AdapterResult]]],
        data_dir: Path,
        sleep_fn: Callable[[float], None] = time.sleep,
        transcribe_fn: Callable[..., asr_mod.ASRResult] = asr_mod.transcribe_file,
        task_id: str | None = None,
    ) -> None:
        self.policy = policy
        self.guard = guard
        self.registry = registry
        self.data_dir = Path(data_dir)
        self.sleep_fn = sleep_fn
        self.transcribe_fn = transcribe_fn
        self.task_id = sanitize_task_id(task_id)
        self.runs_path = self.data_dir / "runs.jsonl"
        self.out_dir = self.data_dir / "out"

    @staticmethod
    def _compact_chain_params(
        base_params: dict[str, Any] | None,
        configured_chain: list[str],
        *,
        via: str | None,
        no_fallback: bool,
        attempts: list[dict[str, Any]],
        ok: bool,
    ) -> dict[str, Any] | None:
        out: dict[str, Any] = {}
        if isinstance(base_params, dict):
            for key, val in base_params.items():
                if val is not None and val is not False and val != "":
                    out[key] = val
        if via:
            out["via"] = via
        if no_fallback:
            out["no_fallback"] = True
        active_attempts = sum(
            1 for a in attempts if isinstance(a, dict) and a.get("status") != "skipped_not_installed"
        )
        if configured_chain and (via is not None or active_attempts > 1 or not ok):
            out["chain"] = list(configured_chain)
        return out or None

    def _resolve_adapter_cfg(self, adapter_name: str) -> dict[str, Any]:
        adapters_cfg = self.policy.get("adapters", {})
        direct = adapters_cfg.get(adapter_name)
        if isinstance(direct, dict):
            return direct
        alias = _ADAPTER_CFG_ALIASES.get(adapter_name)
        if alias:
            aliased = adapters_cfg.get(alias)
            if isinstance(aliased, dict):
                return aliased
        return {}

    def _adapter_fidelity(self, adapter_name: str) -> tuple[str | None, int]:
        cfg = self._resolve_adapter_cfg(adapter_name)
        raw = str(cfg.get("fidelity") or _DEFAULT_ADAPTER_FIDELITY.get(adapter_name) or "").strip().lower()
        rank = _FIDELITY_RANK.get(raw, 0)
        return (raw if rank else None), rank

    def _detect_fallback_degradation(
        self,
        attempts: list[dict[str, Any]],
        adapter_used: str,
        mode: str = "fetch",
    ) -> list[str]:
        """Name every earlier tool whose absence or failure makes this result different from the intended one."""
        used_label, used_rank = self._adapter_fidelity(adapter_used)
        if not used_label:
            return []
        notes: list[str] = []
        for prev in attempts[:-1]:
            prev_adapter = str(prev.get("adapter") or "")
            prev_label, prev_rank = self._adapter_fidelity(prev_adapter)
            if prev.get("status") == "skipped_not_installed":
                if prev_rank >= used_rank:
                    notes.append(f"{prev_adapter} is not installed or has no key; {adapter_used} was used instead")
                continue
            code = prev.get("error_code") or "FAILED"
            detail = str(prev.get("message") or "").strip().splitlines()[0] if prev.get("message") else ""
            suffix = f": {detail[:160]}" if detail else ""
            if prev_label and prev_rank > used_rank:
                notes.append(
                    f"Degraded from {prev_adapter} ({prev_label}, {code}) to {adapter_used} ({used_label}){suffix}"
                )
            elif mode == "search" and code != ErrorCode.EMPTY.value:
                # Each search source holds different items, so an unanswered one is a gap even at equal fidelity.
                notes.append(f"{prev_adapter} failed ({code}){suffix}; these results come from {adapter_used} only")
            elif mode == "fetch" and prev_rank == used_rank == _FIDELITY_RANK["high"]:
                # Two platform tools never return the same parts, e.g. only one of them reads subtitles.
                notes.append(f"{prev_adapter} failed ({code}){suffix}; {adapter_used} was used and may lack subtitles or comments")
        return notes

    def _video_policy(self) -> dict[str, Any]:
        cfg = self._resolve_adapter_cfg("video")
        return {
            "short_max_sec": float(cfg.get("short_max_sec", _DEFAULT_SHORT_VIDEO_SEC)),
            "medium_max_sec": float(cfg.get("medium_max_sec", _DEFAULT_MEDIUM_VIDEO_SEC)),
            "max_height": int(cfg.get("max_height", _DEFAULT_VIDEO_MAX_HEIGHT)),
            "max_mb": float(cfg.get("max_mb", _DEFAULT_VIDEO_MAX_MB)),
            "max_direct_videos_per_session": int(
                cfg.get("max_direct_videos_per_session", _DEFAULT_MAX_DIRECT_VIDEOS)
            ),
        }

    def _build_media_mode(
        self,
        *,
        duration_s: float | None,
        video_path: str | None,
        video_mb: float | None,
        clip: str | None,
        had_subtitles: bool,
        asr_summary: dict[str, Any] | None,
        skip_reason: str | None = None,
    ) -> dict[str, Any]:
        vp = self._video_policy()
        short_max = vp["short_max_sec"]
        medium_max = vp["medium_max_sec"]
        if duration_s is None:
            tier = "unknown"
            recommended = "text_then_video"
        elif duration_s <= short_max:
            tier = "short"
            recommended = "direct_video_if_visual"
        elif duration_s <= medium_max:
            tier = "medium"
            recommended = "text_then_video"
        else:
            tier = "long"
            recommended = "text_only"

        asr_status = str((asr_summary or {}).get("status") or "").lower()
        asr_ok = bool((asr_summary or {}).get("ok")) and asr_status in {"ok", "no_speech"}
        dur_label = f"{round(duration_s, 1)}s" if duration_s is not None else "unknown duration"
        if video_path and ((asr_ok and asr_status == "ok") or (had_subtitles and (clip or tier != "short"))):
            mode = "text_then_video"
            extra = f", clip {clip}" if clip else ""
            size_part = f", {video_mb} MB" if video_mb is not None else ""
            reason = f"{dur_label} ({tier}); text available plus downloaded video{size_part}{extra}"
        elif video_path:
            mode = "direct_video"
            size_part = f" ({video_mb} MB)" if video_mb is not None else ""
            sub_part = "; subtitles also saved" if had_subtitles else "; no text available"
            extra = f", clip {clip} only" if clip else ""
            reason = f"{dur_label} ({tier}); downloaded video{size_part}{extra} for direct multimodal read{sub_part}"
        elif asr_ok:
            mode = "text_asr"
            prov = (asr_summary or {}).get("provider") or "asr"
            cost = (asr_summary or {}).get("cost_cny")
            cost_part = f", ¥{cost:.5f}" if isinstance(cost, (int, float)) else ""
            reason = f"{dur_label} ({tier}); no subtitles, transcribed via {prov}{cost_part}"
        elif had_subtitles:
            mode = "text_subtitles"
            reason = f"{dur_label} ({tier}); used native platform subtitles (no audio/video read)"
        else:
            mode = "text_only_metadata"
            reason = f"{dur_label} ({tier}); metadata/description only (neither transcript nor video inspected)"
        if skip_reason:
            reason = f"{reason}; {skip_reason}"

        label_zh = _MEDIA_MODE_LABELS_ZH[mode]
        if mode == "text_asr" and asr_status == "no_speech":
            label_zh = "仅看ASR转写（无语音）"

        payload: dict[str, Any] = {
            "mode": mode,
            "label_zh": label_zh,
            "duration_s": round(duration_s, 1) if duration_s is not None else None,
            "duration_tier": tier,
            "recommended_mode": recommended,
            "max_direct_videos_per_session": vp["max_direct_videos_per_session"],
            "reason": reason,
        }
        if video_mb is not None and video_path:
            payload["video_mb"] = round(video_mb, 2)
        if clip and video_path:
            payload["clip"] = clip
        return payload

    def _maybe_review_suggestion(
        self,
        mode: str,
        channel: str,
        *,
        ok: bool,
        degraded: bool,
    ) -> dict[str, Any] | None:
        if mode not in {"fetch", "search", "asset"}:
            return None
        rev_cfg = self.policy.get("review") if isinstance(self.policy.get("review"), dict) else {}
        every_runs = int(rev_cfg.get("remind_every_runs", _DEFAULT_REVIEW_EVERY_RUNS))
        streak_limit = int(rev_cfg.get("remind_consecutive_issues", _DEFAULT_REVIEW_CONSECUTIVE_ISSUES))
        if every_runs <= 0 and streak_limit <= 0:
            return None
        try:
            runs_since, streak = self.guard.record_review_signal(channel, ok=ok, degraded=degraded)
        except Exception:
            return None
        reasons: list[str] = []
        if every_runs > 0 and runs_since >= every_runs:
            reasons.append(f"{runs_since} runs since last review (threshold: {every_runs})")
        if streak_limit > 0 and streak >= streak_limit:
            reasons.append(f"channel '{channel}' had {streak} consecutive failed/degraded runs")
        if not reasons:
            return None
        return {
            "reason": "; ".join(reasons),
            "runs_since_review": runs_since,
            "channel_issue_streak": streak,
            "command": "gather review --days 14 --format md",
        }

    def _record_run(
        self,
        *,
        run_id: str,
        mode: str,
        channel: str,
        target: str,
        ok: bool,
        status: str,
        adapter_used: str | None,
        attempts: list[dict[str, Any]],
        output_path: Path | None,
        action_required: str | None,
        error: dict[str, Any] | None,
        chars: int | None = None,
        item_count: int | None = None,
        filtered_out: int | None = None,
        params: dict[str, Any] | None = None,
        task_id: str | None = None,
        asr: dict[str, Any] | None = None,
        media_mode: dict[str, Any] | None = None,
        rights: dict[str, Any] | None = None,
        degraded: bool = False,
        warnings: list[str] | None = None,
    ) -> dict[str, Any] | None:
        record: dict[str, Any] = {
            "run_id": run_id,
            "mode": mode,
            "channel": channel,
            "target": target,
            "ok": ok,
            "status": status,
            "adapter_used": adapter_used,
            "attempts": attempts,
            "output_path": str(output_path) if output_path is not None else None,
            "action_required": action_required,
            "error": error,
        }
        effective_task = sanitize_task_id(task_id if task_id is not None else self.task_id)
        if effective_task:
            record["task_id"] = effective_task
        if chars is not None:
            record["chars"] = int(chars)
        if item_count is not None:
            record["item_count"] = int(item_count)
        if filtered_out is not None and int(filtered_out) > 0:
            record["filtered_out"] = int(filtered_out)
        if params:
            record["params"] = dict(params)
        if asr is not None:
            record["asr"] = asr
        if media_mode is not None:
            record["media_mode"] = media_mode
        if rights is not None:
            record["rights"] = rights
        if degraded:
            record["degraded"] = True
        if warnings:
            record["warnings"] = list(warnings)
        append_run(self.runs_path, record)
        dead_link = bool(error) and error.get("code") == ErrorCode.NOT_FOUND.value
        return self._maybe_review_suggestion(mode, channel, ok=ok or dead_link, degraded=degraded)

    def _fail_envelope(
        self,
        *,
        run_id: str,
        mode: str,
        channel: str,
        target: str,
        attempts: list[dict[str, Any]],
        status: str,
        action_required: str | None,
        error: dict[str, Any],
        item_count: int | None = None,
        filtered_out: int | None = None,
        params: dict[str, Any] | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        review_suggested = self._record_run(
            run_id=run_id,
            mode=mode,
            channel=channel,
            target=target,
            ok=False,
            status=status,
            adapter_used=None,
            attempts=attempts,
            output_path=None,
            action_required=action_required,
            error=error,
            item_count=item_count,
            filtered_out=filtered_out,
            params=params,
            task_id=task_id,
        )
        return build_envelope(
            ok=False,
            run_id=run_id,
            mode=mode,
            channel=channel,
            target=target,
            adapter_used=None,
            attempts=attempts,
            output_path=None,
            content="",
            action_required=action_required,
            error=error,
            review_suggested=review_suggested,
        )

    def _cooldown_envelope(
        self,
        *,
        run_id: str,
        mode: str,
        channel: str,
        target: str,
        remaining: float,
        params: dict[str, Any] | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        rem = round(remaining, 1)
        err = {
            "code": "COOLDOWN_ACTIVE",
            "remaining_sec": rem,
            "message": f"Channel '{channel}' circuit breaker is active ({rem}s remaining)",
        }
        return self._fail_envelope(
            run_id=run_id,
            mode=mode,
            channel=channel,
            target=target,
            attempts=[],
            status="cooldown_active",
            action_required="COOLDOWN_ACTIVE",
            error=err,
            params=params,
            task_id=task_id,
        )

    def _execute_chain(
        self,
        *,
        mode: str,
        channel: str,
        target: str,
        configured_chain: list[str],
        via: str | None,
        no_fallback: bool,
        out_path: Path | None,
        invoke_fn: Callable[[Callable[..., AdapterResult], dict[str, Any], str, str], AdapterResult],
        post_success_fn: Callable[[AdapterResult, str, str], dict[str, Any]] | None = None,
        run_params: dict[str, Any] | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        run_id = make_run_id()

        def _cooldown_block() -> dict[str, Any] | None:
            remaining = self.guard.check_cooldown(channel)
            if remaining is None:
                return None
            return self._cooldown_envelope(
                run_id=run_id,
                mode=mode,
                channel=channel,
                target=target,
                remaining=remaining,
                params=self._compact_chain_params(
                    run_params, configured_chain, via=via, no_fallback=no_fallback, attempts=[], ok=False
                ),
                task_id=task_id,
            )

        blocked = _cooldown_block()
        if blocked is not None:
            return blocked

        if via is not None:
            chain = [via]
        elif no_fallback:
            chain = list(configured_chain[:1])
        else:
            chain = list(configured_chain)

        if not chain:
            return self._fail_envelope(
                run_id=run_id,
                mode=mode,
                channel=channel,
                target=target,
                attempts=[],
                status="failed",
                action_required=None,
                error={
                    "code": ErrorCode.EXEC_ERROR.value,
                    "message": f"No {mode} chain configured for channel '{channel}'",
                },
                params=self._compact_chain_params(
                    run_params, configured_chain, via=via, no_fallback=no_fallback, attempts=[], ok=False
                ),
                task_id=task_id,
            )

        channel_cfg = self.policy.get("channels", {}).get(channel, {})
        rate_limit = channel_cfg.get("rate_limit")
        cooldown_sec = int((rate_limit or {}).get("circuit_breaker_cooldown_sec", _DEFAULT_COOLDOWN_SEC))
        attempts: list[dict[str, Any]] = []
        last_meta: dict[str, Any] = {}
        retryable: tuple[dict[str, Any], dict[str, Any]] | None = None
        total_filtered = 0

        for adapter_name in chain:
            if adapter_name == "bsk_handoff" and retryable is not None:
                break  # a busy or slow browser needs a retry, not a human login
            adapter_modes = self.registry.get(adapter_name)
            fn = adapter_modes.get(mode) if isinstance(adapter_modes, dict) else None
            if fn is None:
                msg = (
                    f"Unknown adapter '{adapter_name}'"
                    if adapter_modes is None
                    else f"Adapter '{adapter_name}' does not support mode '{mode}'"
                )
                attempts.append(
                    {
                        "adapter": adapter_name,
                        "status": "failed",
                        "error_code": ErrorCode.EXEC_ERROR.value,
                        "duration_ms": 0,
                        "message": msg,
                    }
                )
                continue

            adapter_cfg = self._resolve_adapter_cfg(adapter_name)
            is_passive = adapter_name == "bsk_handoff" or bool(
                getattr(fn, "_gather_passive", False)
            )
            installed_probe = getattr(fn, "_gather_is_installed", None)
            is_installed = (
                True if installed_probe is None else bool(installed_probe(adapter_cfg))
            )

            # Reserve a cross-process rate slot only right before an active external call.
            if isinstance(rate_limit, dict) and not is_passive and is_installed:
                min_i = float(rate_limit.get("min_interval_sec", 0.0))
                max_i = float(rate_limit.get("max_interval_sec", min_i))
                wait = self.guard.reserve_slot(channel, min_i, max_i)
                if wait > 0:
                    self.sleep_fn(wait)

            started_at = time.monotonic()
            max_conc_raw = adapter_cfg.get("max_concurrency")
            if adapter_name == "scrapling_stealth" and is_installed:
                max_conc = (
                    int(max_conc_raw)
                    if max_conc_raw is not None
                    else _DEFAULT_HEADLESS_CONCURRENCY
                )
            elif max_conc_raw is not None and is_installed:
                max_conc = int(max_conc_raw)
            else:
                max_conc = 0
            timeout_hint = max(10.0, float(adapter_cfg.get("timeout_sec") or 60))
            conc_ctx = (
                self.guard.acquire_concurrency(
                    "headless_browser" if adapter_name == "scrapling_stealth" else adapter_name,
                    max_conc,
                    lease_sec=timeout_hint + 30.0,
                    wait_timeout_sec=timeout_hint + 30.0,
                    sleep_fn=self.sleep_fn,
                )
                if max_conc > 0
                else contextlib.nullcontext()
            )
            try:
                with conc_ctx:
                    blocked = _cooldown_block()  # another call may have tripped it while this one queued
                    if blocked is not None:
                        return blocked
                    res = invoke_fn(fn, adapter_cfg, adapter_name, run_id)
                    if res.error_code == ErrorCode.RISK_CONTROL:  # before the next queued call gets its turn
                        self.guard.trip_cooldown(channel, cooldown_sec, res.error_message or "risk_control")
            except TimeoutError as exc:
                res = AdapterResult(
                    ok=False,
                    adapter=adapter_name,
                    content="",
                    error_code=ErrorCode.TIMEOUT,
                    error_message=str(exc),
                    duration_ms=int((time.monotonic() - started_at) * 1000),
                    meta={"retry_after_sec": _QUEUE_RETRY_SEC},
                )
            except Exception as exc:
                res = AdapterResult(
                    ok=False,
                    adapter=adapter_name,
                    content="",
                    error_code=ErrorCode.EXEC_ERROR,
                    error_message=str(exc),
                    duration_ms=int((time.monotonic() - started_at) * 1000),
                )

            if res.ok and mode == "fetch" and _is_unreadable(res.content):
                res.ok, res.error_code = False, ErrorCode.EMPTY
                res.error_message = "Body is a PDF/binary file or garbled text"

            last_meta = res.meta if isinstance(res.meta, dict) else {}
            raw_attempt_filtered = last_meta.get("filtered_out")
            if not isinstance(raw_attempt_filtered, bool) and isinstance(raw_attempt_filtered, int) and raw_attempt_filtered > 0:
                total_filtered += raw_attempt_filtered
            if res.ok:
                status = "ok"
            elif res.error_code == ErrorCode.NOT_INSTALLED:
                status = "skipped_not_installed"
            elif res.error_code == ErrorCode.RISK_CONTROL:
                status = "risk_blocked"
            else:
                status = "failed"

            if last_meta.get("unsupported") and adapter_name != chain[-1]:
                continue  # an address that this tool is not made for is no attempt and no failure
            attempts.append(
                {
                    "adapter": adapter_name,
                    "status": status,
                    "error_code": res.error_code.value,
                    "duration_ms": res.duration_ms,
                    "message": res.error_message,
                }
            )
            if retryable is None and last_meta.get("retry_after_sec") is not None:
                retryable = (attempts[-1], last_meta)
            if last_meta.get("browser_next") and "scrapling_stealth" in (rest := chain[chain.index(adapter_name) + 1:]):
                rest.remove("scrapling_stealth")  # unlike http_basic, the browser keeps links and headings
                chain[chain.index(adapter_name) + 1:] = ["scrapling_stealth", *rest]

            if res.ok:
                final_content = res.content
                audio_path_raw = last_meta.get("audio_path")
                audio_path: str | None = str(audio_path_raw) if audio_path_raw else None
                video_path_raw = last_meta.get("video_path")
                video_path: str | None = str(video_path_raw) if video_path_raw else None
                asr_summary: dict[str, Any] | None = None
                media_mode: dict[str, Any] | None = None
                warnings: list[str] = self._detect_fallback_degradation(attempts, adapter_name, mode)
                warnings.extend(last_meta.get("warnings") or [])
                partial_error: dict[str, Any] | None = None
                partial_status = "partial_media_failed"

                comments_err = str(last_meta.get("comments_error") or "").strip()
                if comments_err:
                    warnings.append(f"Comments fetch failed: {comments_err[:200]}")
                    final_content = (
                        f"{final_content.rstrip()}\n\n## Comments\n\n"
                        f"_Failed to fetch comments: {comments_err[:200]}_\n"
                    )

                if post_success_fn is not None:
                    post = post_success_fn(res, adapter_name, run_id)
                    final_content = post["content"]
                    audio_path = post.get("audio_path")
                    video_path = post.get("video_path")
                    asr_summary = post.get("asr_summary")
                    media_mode = post.get("media_mode")
                    warnings.extend(post.get("warnings") or [])
                    partial_error = post.get("partial_error")
                    if post.get("partial_status"):
                        partial_status = str(post["partial_status"])

                if comments_err and "## Comments" not in final_content:
                    final_content = (
                        f"{final_content.rstrip()}\n\n## Comments\n\n"
                        f"_Failed to fetch comments: {comments_err[:200]}_\n"
                    )
                if (
                    (run_params or {}).get("include") == "comments"
                    and last_meta.get("verb") != "thread"  # a thread already contains its replies
                    and last_meta.get("kind") not in ("issue", "pull")  # GitHub always sends them and names gaps itself
                    and not re.search(r"(?m)^## (?:Top )?Comments", final_content)
                ):
                    warnings.append(
                        f"Comments were requested but {adapter_name} returned none (switched off, not supported for this page, or failed)"
                        if adapter_name in ("opencli", "ytdlp")
                        else f"{adapter_name} cannot fetch comments separately; only those in the page text, if any, are included"
                    )

                if (run_params or {}).get("images") and adapter_name != "opencli":
                    warnings.append(f"{adapter_name} cannot save the pictures of the note")

                # Up to here a tool failed or lost something; what follows is about the page or the source itself.
                degraded = bool(warnings or partial_error is not None)
                warnings.extend(last_meta.get("notes") or [])

                final_url = str(last_meta.get("final_url") or "")
                moved = other_page(target, final_url) if mode == "fetch" and final_url else None
                if moved is not None:
                    final_content = f"> The requested address redirected to {final_url}\n\n{final_content}"
                    if moved == "home":
                        warnings.append(f"The site sent its home page ({final_url}) instead of the requested page")

                damaged = final_content.count("\ufffd")
                if damaged >= GARBLED_MIN and adapter_name in ("scrapling_stealth", "firecrawl_cli", "bsk"):
                    warnings.append(f"{damaged} characters are shown as \ufffd: the page is damaged, or it shows them on purpose")

                if mode == "fetch" and adapter_name in WEB_ADAPTERS and not last_meta.get("plain"):
                    warnings.extend(page_notices(res.content, adapter_name, target, "" if moved == "home" else final_url))
                if last_meta.get("folded"):  # after the checks above: they judge what the page shows
                    final_content = f"{final_content.rstrip()}\n\n{last_meta['folded']}\n"

                rights_info = rights_mod.infer_channel_rights(channel, final_content, last_meta)
                run_ok = partial_error is None
                run_status = "ok" if run_ok else partial_status
                written_path = write_output(
                    self.out_dir,
                    channel,
                    target,
                    run_id,
                    final_content,
                    explicit_path=out_path,
                )
                raw_count = last_meta.get("count")
                item_count = (
                    int(raw_count)
                    if not isinstance(raw_count, bool) and isinstance(raw_count, int) and raw_count >= 0
                    else None
                )
                raw_filtered = last_meta.get("filtered_out")
                filtered_out = (
                    int(raw_filtered)
                    if not isinstance(raw_filtered, bool) and isinstance(raw_filtered, int) and raw_filtered > 0
                    else None
                )
                compact_params = self._compact_chain_params(
                    run_params,
                    configured_chain,
                    via=via,
                    no_fallback=no_fallback,
                    attempts=attempts,
                    ok=run_ok,
                )
                review_suggested = self._record_run(
                    run_id=run_id,
                    mode=mode,
                    channel=channel,
                    target=target,
                    ok=run_ok,
                    status=run_status,
                    adapter_used=adapter_name,
                    attempts=attempts,
                    output_path=written_path,
                    action_required=None,
                    error=partial_error,
                    chars=len(final_content),
                    item_count=item_count,
                    filtered_out=filtered_out,
                    params=compact_params,
                    task_id=task_id,
                    asr=asr_summary,
                    media_mode=media_mode,
                    rights=rights_info,
                    degraded=degraded,
                    warnings=warnings or None,
                )
                return build_envelope(
                    ok=run_ok,
                    run_id=run_id,
                    mode=mode,
                    channel=channel,
                    target=target,
                    adapter_used=adapter_name,
                    attempts=attempts,
                    output_path=written_path,
                    content=final_content,
                    action_required=None,
                    error=partial_error,
                    audio_path=audio_path,
                    video_path=video_path,
                    asr=asr_summary,
                    media_mode=media_mode,
                    rights=rights_info,
                    review_suggested=review_suggested,
                    degraded=degraded,
                    warnings=warnings or None,
                    item_count=item_count,
                )

            terminal = _TERMINAL_ERROR_ACTIONS.get(res.error_code)
            if terminal is not None:
                run_status, action_required, default_msg = terminal
                err: dict[str, Any] = {
                    "code": res.error_code.value,
                    "message": res.error_message or default_msg,
                }
                if res.error_code == ErrorCode.RISK_CONTROL:
                    err["cooldown_sec"] = cooldown_sec
                elif res.error_code == ErrorCode.HUMAN_BROWSER_NEEDED:
                    hint = res.meta.get("hint") if isinstance(res.meta, dict) else None
                    if hint:
                        err["hint"] = hint
                    if len(attempts) > 1:
                        first = attempts[0]
                        err["message"] += f" (after {first['adapter']} {first['error_code']}: {str(first['message'])[:200]})"
                elif res.error_code == ErrorCode.NOT_FOUND:
                    err["hint"] = (
                        "If the page should exist (login-only pages also answer 404), retry with --via bsk "
                        "and check that the text is not an error page."
                    )
                return self._fail_envelope(
                    run_id=run_id,
                    mode=mode,
                    channel=channel,
                    target=target,
                    attempts=attempts,
                    status=run_status,
                    action_required=action_required,
                    error=err,
                    filtered_out=total_filtered or None,
                    params=self._compact_chain_params(
                        run_params, configured_chain, via=via, no_fallback=no_fallback, attempts=attempts, ok=False
                    ),
                    task_id=task_id,
                )

        all_not_installed = bool(attempts) and all(
            a["error_code"] == ErrorCode.NOT_INSTALLED.value for a in attempts
        )
        action_required = "INSTALL_ADAPTER" if all_not_installed else None
        last_attempt, last_meta = retryable or (attempts[-1], last_meta)
        final_error: dict[str, Any] = {
            "code": last_attempt["error_code"],
            "message": last_attempt["message"]
            or f"All adapters failed ({last_attempt['error_code']})",
        }
        for key in ("hint", "retry_after_sec", "session_busy", "daemon_restarted"):
            if key in last_meta and last_meta[key] is not None:
                final_error[key] = last_meta[key]
        fail_item_count = 0 if (mode == "search" and last_attempt["error_code"] == ErrorCode.EMPTY.value) else None
        return self._fail_envelope(
            run_id=run_id,
            mode=mode,
            channel=channel,
            target=target,
            attempts=attempts,
            status="failed",
            action_required=action_required,
            error=final_error,
            item_count=fail_item_count,
            filtered_out=total_filtered or None,
            params=self._compact_chain_params(
                run_params, configured_chain, via=via, no_fallback=no_fallback, attempts=attempts, ok=False
            ),
            task_id=task_id,
        )

    def _fetch_companion_audio(
        self,
        *,
        channel: str,
        url: str,
        content: str,
        run_id: str,
        primary_adapter: str = "",
    ) -> tuple[str | None, str | None]:
        """Download companion audio via ytdlp for non-ytdlp primary fetches (douyin/xhs/x)."""
        ytdlp_fn = (self.registry.get("ytdlp") or {}).get("fetch")
        if ytdlp_fn is None:
            return None, "ytdlp adapter not registered"
        ytdlp_cfg = self._resolve_adapter_cfg("ytdlp")
        probe = getattr(ytdlp_fn, "_gather_is_installed", None)
        if probe is not None and not bool(probe(ytdlp_cfg)):
            return None, "yt-dlp not installed"

        audio_dir = self.data_dir / "audio" / date_dir_from_run_id(run_id)
        ch = channel.lower()
        if ch == "douyin":
            play_url, aweme_id = asr_mod.extract_douyin_play_url(content)
            if not play_url:
                return None, "Douyin detail output missing play_url (may be image post)"
            sub = ytdlp_fn(
                "douyin",
                play_url,
                ytdlp_cfg,
                include_comments=False,
                audio=True,
                audio_dir=audio_dir,
                referer="https://www.douyin.com/",
                direct_media=True,
                output_stem=aweme_id or f"douyin_{run_id}",
            )
        elif ch in ("youtube", "bilibili") or primary_adapter == "ytdlp":
            sub = ytdlp_fn(
                ch,
                url,
                ytdlp_cfg,
                include_comments=False,
                audio=True,
                audio_only=True,
                audio_dir=audio_dir,
            )
        elif ch in ("xiaohongshu", "x", "twitter"):
            sub = ytdlp_fn(
                ch,
                url,
                ytdlp_cfg,
                include_comments=False,
                audio=True,
                audio_only=True,
                audio_dir=audio_dir,
            )
        else:
            return None, f"Companion audio extraction unsupported for channel '{channel}'"

        if sub.ok and isinstance(sub.meta, dict) and sub.meta.get("audio_path"):
            return str(sub.meta["audio_path"]), None
        return None, (sub.error_message or f"ytdlp returned {sub.error_code.value}")[:300]

    def _fetch_companion_video(
        self,
        *,
        channel: str,
        url: str,
        content: str,
        run_id: str,
        max_height: int,
        max_mb: float,
        clip: str | None = None,
        primary_adapter: str = "",
    ) -> tuple[str | None, float | None, str | None]:
        """Download low-res companion video via ytdlp for multimodal inspection."""
        ytdlp_fn = (self.registry.get("ytdlp") or {}).get("fetch")
        if ytdlp_fn is None:
            return None, None, "ytdlp adapter not registered"
        ytdlp_cfg = self._resolve_adapter_cfg("ytdlp")
        probe = getattr(ytdlp_fn, "_gather_is_installed", None)
        if probe is not None and not bool(probe(ytdlp_cfg)):
            return None, None, "yt-dlp not installed"

        video_dir = self.data_dir / "video" / date_dir_from_run_id(run_id)
        ch = channel.lower()
        common_opts: dict[str, Any] = {
            "include_comments": False,
            "audio": False,
            "video": True,
            "video_dir": video_dir,
            "max_height": max_height,
            "max_mb": max_mb,
            "clip": clip,
        }
        if ch == "douyin":
            play_url, aweme_id = asr_mod.extract_douyin_play_url(content)
            if not play_url:
                return None, None, "Douyin detail output missing play_url (may be image post)"
            sub = ytdlp_fn(
                "douyin",
                play_url,
                ytdlp_cfg,
                referer="https://www.douyin.com/",
                direct_media=True,
                output_stem=aweme_id or f"douyin_{run_id}",
                **common_opts,
            )
        elif ch in ("youtube", "bilibili", "xiaohongshu", "x", "twitter") or primary_adapter == "ytdlp":
            sub = ytdlp_fn(ch, url, ytdlp_cfg, video_only=True, **common_opts)
        else:
            return None, None, f"Companion video extraction unsupported for channel '{channel}'"

        if sub.ok and isinstance(sub.meta, dict) and sub.meta.get("video_path"):
            raw_mb = sub.meta.get("video_mb")
            return str(sub.meta["video_path"]), (float(raw_mb) if isinstance(raw_mb, (int, float)) else None), None
        return None, None, (sub.error_message or f"ytdlp returned {sub.error_code.value}")[:300]

    def _cleanup_audio_file(
        self,
        audio_path: str | Path,
        *,
        restrict_to_audio_root: bool = False,
    ) -> bool:
        """Delete a local audio file and prune its empty parent dir under ``data/audio``."""
        target = Path(audio_path).expanduser()
        if not target.is_file():
            return False
        audio_root = (self.data_dir / "audio").resolve()
        if restrict_to_audio_root and not target.resolve().is_relative_to(audio_root):
            return False
        try:
            target.unlink()
        except OSError:
            return False
        parent = target.parent.resolve()
        while parent != audio_root and parent.is_relative_to(audio_root):
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
        return True

    def run_fetch(
        self,
        url: str,
        channel: str | None = None,
        via: str | None = None,
        include_comments: bool = False,
        images: bool = False,
        audio: bool = False,
        video: bool = False,
        max_height: int | None = None,
        max_mb: float | None = None,
        clip: str | None = None,
        force_video: bool = False,
        asr: str | None = None,
        force_asr: bool = False,
        diarize: bool = False,
        cleanup_audio: bool = False,
        no_fallback: bool = False,
        out_path: Path | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """Fetch a URL using domain classification, overrides, fallback chain, ASR, and optional video."""
        vp = self._video_policy()
        resolved_max_h = max(144, int(max_height if max_height is not None else vp["max_height"]))
        resolved_max_mb = max(1.0, float(max_mb if max_mb is not None else vp["max_mb"]))
        norm_clip = str(clip or "").strip() or None
        if norm_clip is not None:
            try:
                ytdlp_adapter.parse_clip_range(norm_clip)
            except ValueError as exc:
                return self._fail_envelope(
                    run_id=make_run_id(),
                    mode="fetch",
                    channel=channel or "web",
                    target=url,
                    attempts=[],
                    status="failed",
                    action_required=None,
                    error={"code": ErrorCode.EXEC_ERROR.value, "message": str(exc)},
                    params={"clip": norm_clip},
                    task_id=task_id,
                )
        want_audio = bool(audio or asr)
        want_video = bool(video or norm_clip)
        # Only download audio eagerly when the caller asked to keep `--audio` or forced ASR;
        # plain `--asr` probes subtitles first and fetches audio only when subtitles are absent.
        eager_audio = bool(audio or (asr and force_asr))
        classified_channel, classified_chain = classify_url(url, self.policy)
        if channel is None:
            resolved_channel = classified_channel
            configured_chain = classified_chain
        else:
            resolved_channel = channel
            channels_cfg = self.policy.get("channels", {})
            if channel == classified_channel:
                configured_chain = classified_chain
            elif channel in channels_cfg:
                configured_chain = list(channels_cfg[channel].get("fetch_chain", []))
            else:
                configured_chain = []

        if images and resolved_channel != "xiaohongshu":
            return self._fail_envelope(
                run_id=make_run_id(),
                mode="fetch",
                channel=resolved_channel,
                target=url,
                attempts=[],
                status="failed",
                action_required=None,
                error={"code": ErrorCode.EXEC_ERROR.value, "message": "--images only works for Xiaohongshu notes"},
                params={"images": True},
                task_id=task_id,
            )

        rate_limit = self.policy.get("channels", {}).get(resolved_channel, {}).get("rate_limit")

        def _invoke(
            fn: Callable[..., AdapterResult],
            cfg: dict[str, Any],
            adapter_name: str,
            run_id: str,
        ) -> AdapterResult:
            fetch_opts: dict[str, Any] = {
                "include_comments": include_comments,
                "audio": eager_audio,
            }
            if eager_audio and adapter_name == "ytdlp":
                fetch_opts["audio_dir"] = (
                    self.data_dir / "audio" / date_dir_from_run_id(run_id)
                )
            if images and adapter_name == "opencli":
                fetch_opts["images_dir"] = self.data_dir / "images" / date_dir_from_run_id(run_id) / run_id
            if adapter_name == "opencli" and isinstance(rate_limit, dict):
                min_i = float(rate_limit.get("min_interval_sec", 0.0))
                max_i = float(rate_limit.get("max_interval_sec", min_i))

                def _pace_next_call() -> bool:
                    wait = self.guard.reserve_slot(resolved_channel, min_i, max_i)
                    if wait > 0:
                        self.sleep_fn(wait)
                    return self.guard.check_cooldown(resolved_channel) is None

                fetch_opts["before_next_call_fn"] = _pace_next_call
            return fn(resolved_channel, url, cfg, **fetch_opts)

        def _post_success(
            res: AdapterResult,
            adapter_name: str,
            run_id: str,
        ) -> dict[str, Any]:
            content = res.content
            meta_dict = res.meta if isinstance(res.meta, dict) else {}
            raw_ap = meta_dict.get("audio_path")
            audio_path: str | None = str(raw_ap) if raw_ap else None
            video_path: str | None = None
            video_mb: float | None = None
            audio_err: str | None = None
            video_skip_reason: str | None = None
            extra_warnings: list[str] = []
            partial_error: dict[str, Any] | None = None
            partial_status: str | None = None
            asr_summary: dict[str, Any] | None = None
            had_subtitles = bool(meta_dict.get("subtitles"))

            if asr:
                prov = asr.strip().lower()
                default_model = (asr_mod.PROVIDER_SPECS.get(prov) or {}).get("model", "")
                if not force_asr and had_subtitles:
                    asr_summary = asr_mod.ASRResult(
                        ok=True,
                        provider=prov,
                        model=default_model,
                        status="skipped_has_subtitles",
                    ).to_summary()
                else:
                    if not audio_path:
                        audio_path, audio_err = self._fetch_companion_audio(
                            channel=resolved_channel,
                            url=url,
                            content=content,
                            run_id=run_id,
                            primary_adapter=adapter_name,
                        )
                        if audio_path:
                            content = asr_mod.inject_audio_line(content, audio_path)
                    if not audio_path:
                        reason = audio_err or "No audio track available for this URL"
                        asr_summary = asr_mod.ASRResult(
                            ok=False,
                            provider=prov,
                            model=default_model,
                            status="no_audio",
                            error=reason,
                        ).to_summary()
                        extra_warnings.append(f"ASR skipped (no_audio): {reason}")
                    else:
                        asr_cfg = self._resolve_adapter_cfg("asr")
                        asr_res = self.transcribe_fn(
                            audio_path,
                            provider=prov,
                            diarize=diarize,
                            title_terms=asr_mod.extract_title_terms(content),
                            cfg=asr_cfg,
                        )
                        asr_summary = asr_res.to_summary()
                        extra_warnings.extend(asr_res.gaps)
                        if asr_res.ok:
                            content = asr_mod.inject_transcript(
                                content,
                                text=asr_res.text,
                                audio_path=audio_path,
                                model=asr_res.model,
                                status=asr_res.status,
                                has_section="subtitles" in meta_dict,
                            )
                            if cleanup_audio and self._cleanup_audio_file(audio_path):
                                content = asr_mod.mark_audio_cleaned(content, audio_path)
                                asr_summary["audio_cleaned"] = True
                                audio_path = None
                        else:
                            err_msg = asr_res.error or "ASR transcription failed"
                            extra_warnings.append(
                                f"ASR failed ({prov}): {err_msg}; primary text and audio preserved for retry"
                            )
                            partial_error = {"code": "ASR_FAILED", "message": err_msg}
                            partial_status = "partial_asr_failed"
            elif want_audio and not audio_path:
                audio_path, audio_err = self._fetch_companion_audio(
                    channel=resolved_channel,
                    url=url,
                    content=content,
                    run_id=run_id,
                    primary_adapter=adapter_name,
                )
                if audio_path:
                    content = asr_mod.inject_audio_line(content, audio_path)
                elif audio_err:
                    extra_warnings.append(f"Audio download failed: {audio_err}")

            raw_dur = meta_dict.get("duration_s")
            duration_s: float | None = float(raw_dur) if isinstance(raw_dur, (int, float)) else None
            if duration_s is None and isinstance(asr_summary, dict):
                asr_dur = asr_summary.get("duration_s")
                if isinstance(asr_dur, (int, float)) and asr_dur > 0:
                    duration_s = float(asr_dur)
            if duration_s is None:
                duration_s = ytdlp_adapter.parse_duration_from_markdown(content)

            if want_video and max_height is not None and resolved_channel.lower() == "douyin" and not norm_clip:
                extra_warnings.append("--max-height has no effect on Douyin; the video comes in its original size")
            if want_video:
                medium_max = vp["medium_max_sec"]
                if duration_s is not None and duration_s > medium_max and not norm_clip and not force_video:
                    video_skip_reason = (
                        f"skipped full video download ({round(duration_s / 60.0, 1)} min > "
                        f"{round(medium_max / 60.0, 1)} min limit; pass --clip START-END, --asr, or --force-video)"
                    )
                    extra_warnings.append(f"Video download {video_skip_reason}")
                else:
                    video_path, video_mb, video_err = self._fetch_companion_video(
                        channel=resolved_channel,
                        url=url,
                        content=content,
                        run_id=run_id,
                        max_height=resolved_max_h,
                        max_mb=resolved_max_mb,
                        clip=norm_clip,
                        primary_adapter=adapter_name,
                    )
                    if video_path and norm_clip and duration_s is not None:
                        clip_end = ytdlp_adapter.parse_clip_range(norm_clip)[1]
                        if clip_end > duration_s + 1:
                            extra_warnings.append(f"Clip {norm_clip} ends after the video ({round(duration_s)}s); the clip is shorter")
                    if video_path:
                        size_tag = f" ({video_mb} MB)" if video_mb is not None else ""
                        content = _inject_meta_line(content, "Video", f"{video_path}{size_tag}")
                    elif video_err:
                        extra_warnings.append(f"Video download failed: {video_err}")
                        if partial_error is None:
                            partial_error = {"code": "VIDEO_FAILED", "message": video_err}
                            partial_status = "partial_video_failed"

            # An X thread also lists replies; only the fetched post decides the label.
            post_id = re.search(r"/status/(\d+)", url)
            posts = re.split(r"\n(?=\d+\. \*\*)", content)
            own_post = next((p for p in posts if post_id and f"- id: {post_id[1]}\n" in p), content)
            is_video_context = (
                resolved_channel.lower() in _VIDEO_CHANNELS
                or want_audio
                or want_video
                or bool(audio_path)
                or bool(video_path)
                or had_subtitles
                or adapter_name == "ytdlp"
                or "video.twimg.com/" in own_post
            )
            media_mode: dict[str, Any] | None = None
            if is_video_context:
                media_mode = self._build_media_mode(
                    duration_s=duration_s,
                    video_path=video_path,
                    video_mb=video_mb,
                    clip=norm_clip,
                    had_subtitles=had_subtitles,
                    asr_summary=asr_summary,
                    skip_reason=video_skip_reason,
                )
                content = _inject_meta_line(
                    content,
                    "Media Mode",
                    f"{media_mode['label_zh']} ({media_mode['mode']}) — {media_mode['reason']}",
                )

            return {
                "content": content,
                "audio_path": audio_path,
                "video_path": video_path,
                "asr_summary": asr_summary,
                "media_mode": media_mode,
                "warnings": extra_warnings,
                "partial_error": partial_error,
                "partial_status": partial_status,
            }

        fetch_params: dict[str, Any] = {}
        if include_comments:
            fetch_params["include"] = "comments"
        if images:
            fetch_params["images"] = True
        if audio:
            fetch_params["audio"] = True
        if video:
            fetch_params["video"] = True
        if norm_clip:
            fetch_params["clip"] = norm_clip
        if force_video:
            fetch_params["force_video"] = True
        if asr:
            fetch_params["asr"] = asr
        if force_asr:
            fetch_params["force_asr"] = True
        if diarize:
            fetch_params["diarize"] = True
        need_post = bool(
            want_audio or want_video or via == "ytdlp" or resolved_channel.lower() in _VIDEO_CHANNELS | {"x"}
        )
        return self._execute_chain(
            mode="fetch",
            channel=resolved_channel,
            target=url,
            configured_chain=configured_chain,
            via=via,
            no_fallback=no_fallback,
            out_path=out_path,
            invoke_fn=_invoke,
            post_success_fn=_post_success if need_post else None,
            run_params=fetch_params,
            task_id=task_id,
        )

    def run_transcribe(
        self,
        audio_path: str | Path,
        *,
        provider: str = asr_mod.DEFAULT_PROVIDER,
        diarize: bool = False,
        cleanup_audio: bool = False,
        out_path: Path | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """Transcribe a standalone local audio/video file and write Markdown output."""
        run_id = make_run_id()
        src = Path(audio_path).expanduser().resolve()
        asr_cfg = self._resolve_adapter_cfg("asr")
        asr_res = self.transcribe_fn(
            src,
            provider=provider,
            diarize=diarize,
            cfg=asr_cfg,
        )
        summary = asr_res.to_summary()
        attempts = [
            {
                "adapter": f"asr_{asr_res.provider}",
                "status": "ok" if asr_res.ok else "failed",
                "error_code": "OK" if asr_res.ok else "EXEC_ERROR",
                "duration_ms": asr_res.latency_ms,
                "message": asr_res.error,
            }
        ]
        if not asr_res.ok:
            err = {"code": ErrorCode.EXEC_ERROR.value, "message": asr_res.error or "ASR failed"}
            self._record_run(
                run_id=run_id,
                mode="transcribe",
                channel="asr",
                target=str(src),
                ok=False,
                status="failed",
                adapter_used=None,
                attempts=attempts,
                output_path=None,
                action_required=None,
                error=err,
                params={"provider": provider, **({"diarize": True} if diarize else {})},
                task_id=task_id,
                asr=summary,
            )
            return build_envelope(
                ok=False,
                run_id=run_id,
                mode="transcribe",
                channel="asr",
                target=str(src),
                adapter_used=None,
                attempts=attempts,
                output_path=None,
                content="",
                error=err,
                audio_path=str(src),
                asr=summary,
            )

        warnings: list[str] = list(asr_res.gaps)
        cleaned = False
        if cleanup_audio:
            cleaned = self._cleanup_audio_file(src, restrict_to_audio_root=True)
            if cleaned:
                summary["audio_cleaned"] = True
            else:
                warnings.append(
                    f"Skipped --cleanup-audio for external file outside {self.data_dir / 'audio'}: {src.name}"
                )
        audio_line = f"(cleaned: {src.name})" if cleaned else str(src)
        body = asr_res.text if asr_res.text else "_No speech detected._"
        content = (
            f"# {src.stem}\n\n"
            f"- Audio: {audio_line}\n"
            f"- ASR: {asr_res.provider} ({asr_res.model})\n"
            f"- Duration: {f'{round(asr_res.duration_s, 1)}s' if asr_res.duration_s else 'unknown'}\n"
            f"- Cost: ¥{asr_res.cost_cny:.5f} (${asr_res.cost_usd:.6f})\n\n"
            f"## Transcript\n\n{body}\n"
        )
        written_path = write_output(
            self.out_dir,
            "asr",
            src.stem,
            run_id,
            content,
            explicit_path=out_path,
        )
        self._record_run(
            run_id=run_id,
            mode="transcribe",
            channel="asr",
            target=str(src),
            ok=True,
            status="ok",
            adapter_used=f"asr_{asr_res.provider}",
            attempts=attempts,
            output_path=written_path,
            action_required=None,
            error=None,
            chars=len(content),
            params={"provider": provider, **({"diarize": True} if diarize else {})},
            task_id=task_id,
            asr=summary,
            degraded=bool(asr_res.gaps),
            warnings=warnings or None,
        )
        return build_envelope(
            ok=True,
            run_id=run_id,
            mode="transcribe",
            channel="asr",
            target=str(src),
            adapter_used=f"asr_{asr_res.provider}",
            attempts=attempts,
            output_path=written_path,
            content=content,
            audio_path=None if cleaned else str(src),
            asr=summary,
            degraded=bool(asr_res.gaps),
            warnings=warnings or None,
        )

    def run_search(
        self,
        channel: str,
        query: str,
        limit: int = 10,
        via: str | None = None,
        media_type: str = "all",
        allow_noncommercial: bool = False,
        out_path: Path | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """Search a channel via its configured `search_chain` or explicit `via`."""
        channel_cfg = self.policy.get("channels", {}).get(channel, {})
        configured_chain = list(channel_cfg.get("search_chain", []))
        extra_opts: dict[str, Any] = {}
        if media_type != "all":
            extra_opts["media_type"] = media_type
        if allow_noncommercial:
            extra_opts["allow_noncommercial"] = True
        search_params: dict[str, Any] = {"limit": int(limit), **extra_opts}
        return self._execute_chain(
            mode="search",
            channel=channel,
            target=query,
            configured_chain=configured_chain,
            via=via,
            no_fallback=False,
            out_path=out_path,
            invoke_fn=lambda fn, cfg, _ad, _rid: fn(channel, query, limit, cfg, **extra_opts),
            run_params=search_params,
            task_id=task_id,
        )

    def run_asset(
        self,
        url: str,
        *,
        source: str,
        license_label: str,
        author: str = "",
        source_page: str = "",
        reference_only: bool = False,
        max_mb: float | None = None,
        out_path: Path | None = None,
        opener: Any = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        """Download a media asset with copyright gating and sidecar `.meta.json`."""
        run_id = make_run_id()
        media_cfg = self._resolve_adapter_cfg("media")
        resolved_max_mb = max(1.0, float(max_mb if max_mb is not None else media_cfg.get("max_mb", _DEFAULT_VIDEO_MAX_MB)))
        timeout_sec = max(5, int(media_cfg.get("timeout_sec", 60)))
        started_at = time.monotonic()
        meta, err_code, err_msg = open_media.download_asset(
            url,
            media_root=self.data_dir / "media",
            run_id=run_id,
            source=source,
            license_label=license_label,
            author=author,
            source_page=source_page,
            reference_only=reference_only,
            max_mb=resolved_max_mb,
            timeout_sec=timeout_sec,
            explicit_path=out_path,
            opener=opener,
        )
        duration_ms = int((time.monotonic() - started_at) * 1000)
        if err_code is not None or meta is None:
            attempts = [
                {
                    "adapter": "open_media",
                    "status": "failed",
                    "error_code": err_code or ErrorCode.EXEC_ERROR.value,
                    "duration_ms": duration_ms,
                    "message": err_msg,
                }
            ]
            return self._fail_envelope(
                run_id=run_id,
                mode="asset",
                channel="media",
                target=url,
                attempts=attempts,
                status="failed",
                action_required=None,
                error={"code": err_code or ErrorCode.EXEC_ERROR.value, "message": err_msg or "Asset download failed"},
                params={"source": source, **({"reference_only": True} if reference_only else {})},
                task_id=task_id,
            )
        attempts = [
            {
                "adapter": "open_media",
                "status": "ok",
                "error_code": ErrorCode.OK.value,
                "duration_ms": duration_ms,
                "message": None,
            }
        ]
        rights_info = {
            "source_type": "social_creator" if meta["bucket"] == "reference" else "open_media_catalog",
            "source": meta["source"],
            "author": meta["author"],
            "license": meta["license"],
            "usage_rights": meta["usage_rights"],
            "source_page": meta["source_page"],
        }
        review_suggested = self._record_run(
            run_id=run_id,
            mode="asset",
            channel="media",
            target=url,
            ok=True,
            status="ok",
            adapter_used="open_media",
            attempts=attempts,
            output_path=Path(meta["asset_path"]),
            action_required=None,
            error=None,
            params={"source": source, "bucket": meta["bucket"]},
            task_id=task_id,
            rights=rights_info,
        )
        payload: dict[str, Any] = {"ok": True, **meta, "rights": rights_info, "attempts": attempts}
        if review_suggested is not None:
            payload["review_suggested"] = review_suggested
        return payload
