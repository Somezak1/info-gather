"""Append-only JSONL telemetry logging and review aggregation for gather."""

from __future__ import annotations

import json
import statistics
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from tools.gather.storage import sanitize_task_id

_TRACE_MAX_QUERIES = 25
_TRACE_MAX_ISSUES = 20
_TRACE_MAX_PIVOTS = 8
_TRACE_MAX_FEEDBACK = 12
_TRACE_TOPIC_LEN = 120
_TRACE_QUERY_LEN = 100
_TRACE_TARGET_LEN = 140
_TRACE_WARN_LEN = 120
_TRACE_TEXT_LEN = 200


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(record)
    if payload.get("ts") is None:
        payload["ts"] = time.time()
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    with target.open("a", encoding="utf-8") as fh:
        fh.write(f"{line}\n")


def append_run(runs_path: Path, record: dict[str, Any]) -> None:
    """Append a single run telemetry record to `runs_path`."""
    _append_jsonl(runs_path, record)


def append_feedback(feedback_path: Path, record: dict[str, Any]) -> None:
    """Append a qualitative feedback record to `feedback_path`."""
    _append_jsonl(feedback_path, record)


def _read_jsonl_window(path: Path, cutoff_ts: float) -> tuple[list[dict[str, Any]], int]:
    target = Path(path)
    if not target.exists():
        return [], 0
    records: list[dict[str, Any]] = []
    corrupt_lines = 0
    with target.open("r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                item = json.loads(stripped)
            except json.JSONDecodeError:
                corrupt_lines += 1
                continue
            if not isinstance(item, dict):
                corrupt_lines += 1
                continue
            ts = item.get("ts")
            if not isinstance(ts, bool) and isinstance(ts, (int, float)):
                if float(ts) >= cutoff_ts:
                    records.append(item)
    return records, corrupt_lines


def _read_all_jsonl(path: Path) -> list[dict[str, Any]]:
    target = Path(path)
    if not target.exists():
        return []
    records: list[dict[str, Any]] = []
    with target.open("r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                item = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                records.append(item)
    return records


def _clip_text(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + "…"


def _format_route(attempts: list[Any], fallback_label: str) -> tuple[str, list[str], int]:
    """Return `(compact_route, adapter_names, active_attempt_count)` omitting NOT_INSTALLED noise."""
    parsed: list[tuple[str, str, bool]] = []
    for raw in attempts:
        if not isinstance(raw, dict):
            continue
        ad = str(raw.get("adapter") or "unknown")
        outcome, code = _classify_attempt(raw)
        label = "OK" if outcome == "ok" else (code or "ERR")
        parsed.append((ad, label, outcome != "skipped_not_installed"))
    if not parsed:
        return fallback_label, [], 0
    active = [item for item in parsed if item[2]]
    shown = active if active else parsed
    route = "->".join(f"{ad}:{label}" for ad, label, _ in shown)
    return route, [ad for ad, _, _ in shown], len(active)


def _clean_agent_notes(notes: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(notes, dict):
        return {}
    out: dict[str, Any] = {}
    raw_skipped = notes.get("skipped")
    if isinstance(raw_skipped, dict):
        skipped: dict[str, str] = {}
        for ch, reason in raw_skipped.items():
            k = _clip_text(ch, 32).lower()
            v = _clip_text(reason, _TRACE_WARN_LEN)
            if k and v:
                skipped[k] = v
        if skipped:
            out["skipped"] = skipped
    for key in ("host_search", "videos_viewed"):
        val = notes.get(key)
        if not isinstance(val, bool) and isinstance(val, int) and val > 0:
            out[key] = val
    adopted = notes.get("adopted")
    if not isinstance(adopted, bool) and isinstance(adopted, int) and adopted >= 0:
        out["adopted"] = adopted
    raw_pivots = notes.get("query_pivots")
    if isinstance(raw_pivots, list):
        pivots: list[str] = []
        seen: set[str] = set()
        for item in raw_pivots:
            cleaned = _clip_text(item, _TRACE_TEXT_LEN)
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                pivots.append(cleaned)
            if len(pivots) >= _TRACE_MAX_PIVOTS:
                break
        if pivots:
            out["query_pivots"] = pivots
    lesson = _clip_text(notes.get("lesson"), _TRACE_TEXT_LEN)
    if lesson:
        out["lesson"] = lesson
    return out


def merge_agent_notes(existing: dict[str, Any] | None, updates: dict[str, Any] | None) -> dict[str, Any]:
    """Merge new task reflection notes onto previously saved compact agent notes."""
    base = _clean_agent_notes(existing)
    if not isinstance(updates, dict):
        return base
    if isinstance(updates.get("skipped"), dict):
        merged_skip = dict(base.get("skipped") or {})
        merged_skip.update(updates["skipped"])
        base["skipped"] = merged_skip
    for key in ("host_search", "videos_viewed", "adopted"):
        if updates.get(key) is not None:
            base[key] = updates[key]
    if isinstance(updates.get("query_pivots"), list) and updates["query_pivots"]:
        base["query_pivots"] = list(base.get("query_pivots") or []) + list(updates["query_pivots"])
    if updates.get("lesson"):
        base["lesson"] = updates["lesson"]
    return _clean_agent_notes(base)


def build_task_trace(
    task_id: str,
    runs_path: Path,
    feedback_path: Path,
    *,
    topic: str | None = None,
    preset: str | None = None,
    agent_notes: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Build a compact, high-signal task trace for agent self-iteration."""
    safe_id = sanitize_task_id(task_id, strict=True)
    assert safe_id is not None
    runs = [r for r in _read_all_jsonl(runs_path) if r.get("task_id") == safe_id]
    run_ids = {str(r["run_id"]) for r in runs if r.get("run_id")}

    ok_count = 0
    degraded_count = 0
    failed_count = 0
    total_ms = 0
    total_items = 0
    total_filtered = 0
    assets: dict[str, int] = {}
    channels: dict[str, dict[str, Any]] = {}
    queries: list[dict[str, Any]] = []
    queries_truncated = 0
    issues: list[dict[str, Any]] = []
    issues_truncated = 0

    for run in runs:
        ch = str(run.get("channel") or "unknown")
        mode = str(run.get("mode") or "unknown")
        target = str(run.get("target") or "")
        is_ok = bool(run.get("ok"))
        is_degraded = bool(run.get("degraded"))
        adapter_used = str(run.get("adapter_used") or "") or None
        attempts = run.get("attempts") if isinstance(run.get("attempts"), list) else []
        params = run.get("params") if isinstance(run.get("params"), dict) else {}
        err_obj = run.get("error") if isinstance(run.get("error"), dict) else {}
        err_code = str(err_obj.get("code") or run.get("status") or "ERROR") if not is_ok else None
        warnings = run.get("warnings") if isinstance(run.get("warnings"), list) else []

        bucket = channels.get(ch)
        if bucket is None:
            bucket = {"ok": 0, "degraded": 0, "failed": 0, "items": 0, "filtered": 0, "adapters": [], "errors": {}, "modes": {}}
            channels[ch] = bucket
        bucket["modes"][mode] = bucket["modes"].get(mode, 0) + 1

        if is_ok:
            ok_count += 1
            bucket["ok"] += 1
            if is_degraded:
                degraded_count += 1
                bucket["degraded"] += 1
        else:
            failed_count += 1
            bucket["failed"] += 1
            if err_code:
                bucket["errors"][err_code] = bucket["errors"].get(err_code, 0) + 1

        if adapter_used and adapter_used not in bucket["adapters"]:
            bucket["adapters"].append(adapter_used)

        for att in attempts:
            if not isinstance(att, dict):
                continue
            outcome, _ = _classify_attempt(att)
            if outcome != "skipped_not_installed":
                total_ms += max(0, _as_int(att.get("duration_ms")))

        raw_items = run.get("item_count")
        item_count = int(raw_items) if (not isinstance(raw_items, bool) and isinstance(raw_items, int) and raw_items >= 0) else None
        if item_count is not None:
            total_items += item_count
            bucket["items"] += item_count

        raw_filt = run.get("filtered_out")
        filt = int(raw_filt) if (not isinstance(raw_filt, bool) and isinstance(raw_filt, int) and raw_filt > 0) else 0
        if filt > 0:
            total_filtered += filt
            bucket["filtered"] += filt

        if mode == "asset" and is_ok:
            asset_bucket = "reference" if params.get("bucket") == "reference" else "reusable"
            assets[asset_bucket] = assets.get(asset_bucket, 0) + 1

        if mode == "search":
            if len(queries) < _TRACE_MAX_QUERIES:
                q_row: dict[str, Any] = {"ch": ch, "q": _clip_text(target, _TRACE_QUERY_LEN)}
                if adapter_used:
                    q_row["ad"] = adapter_used
                if item_count is not None:
                    q_row["n"] = item_count
                if filt > 0:
                    q_row["filt"] = filt
                lim = params.get("limit")
                if not isinstance(lim, bool) and isinstance(lim, int) and (
                    lim != 10 or (item_count is not None and item_count >= lim)
                ):
                    q_row["lim"] = lim
                if params.get("media_type"):
                    q_row["mt"] = str(params["media_type"])
                if params.get("via"):
                    q_row["via"] = str(params["via"])
                if err_code:
                    q_row["err"] = err_code
                queries.append(q_row)
            else:
                queries_truncated += 1

        route, route_adapters, active_count = _format_route(attempts, err_code or str(run.get("status") or "-"))
        if (not is_ok) or warnings or is_degraded or active_count > 1:
            if len(issues) < _TRACE_MAX_ISSUES:
                issue: dict[str, Any] = {
                    "ch": ch,
                    "mode": mode,
                    "target": _clip_text(target, _TRACE_TARGET_LEN),
                    "route": route,
                }
                if params.get("via"):
                    issue["via"] = str(params["via"])
                cfg_chain = params.get("chain")
                if isinstance(cfg_chain, list) and cfg_chain and cfg_chain != route_adapters:
                    issue["chain"] = [str(x) for x in cfg_chain]
                if is_ok and is_degraded:
                    issue["degraded"] = True
                if err_code:
                    issue["err"] = err_code
                if warnings:
                    head = _clip_text(warnings[0], _TRACE_WARN_LEN)
                    issue["warn"] = f"{head} (+{len(warnings) - 1})" if len(warnings) > 1 else head
                issues.append(issue)
            else:
                issues_truncated += 1

    compact_channels: dict[str, dict[str, Any]] = {}
    for ch in sorted(channels):
        b = channels[ch]
        entry: dict[str, Any] = {}
        for mode_key in sorted(b["modes"]):
            entry[mode_key] = b["modes"][mode_key]
        entry["ok"] = b["ok"]
        if b["degraded"]:
            entry["degraded"] = b["degraded"]
        if b["failed"]:
            entry["failed"] = b["failed"]
        if b["items"]:
            entry["items"] = b["items"]
        if b["filtered"]:
            entry["filtered"] = b["filtered"]
        if b["adapters"]:
            entry["adapters"] = b["adapters"]
        if b["errors"]:
            entry["errors"] = dict(sorted(b["errors"].items()))
        compact_channels[ch] = entry

    stats: dict[str, Any] = {"runs": len(runs), "ok": ok_count}
    if degraded_count:
        stats["degraded"] = degraded_count
    if failed_count:
        stats["failed"] = failed_count
    if total_ms:
        stats["duration_ms"] = total_ms
    if total_items:
        stats["items_found"] = total_items
    if total_filtered:
        stats["filtered_out"] = total_filtered
    asr_sum = _summarize_asr(runs)
    if asr_sum["duration_s"] > 0:
        stats["asr_min"] = round(asr_sum["duration_s"] / 60.0, 2)
    if asr_sum["cost_cny"] > 0:
        stats["asr_cny"] = asr_sum["cost_cny"]
    if asr_sum["cost_usd"] > 0:
        stats["asr_usd"] = asr_sum["cost_usd"]
    media_modes = _summarize_media_modes(runs)
    if media_modes:
        stats["media_modes"] = media_modes
    if assets:
        stats["assets"] = dict(sorted(assets.items()))

    fb_notes: list[str] = []
    for item in _read_all_jsonl(feedback_path):
        if item.get("task_id") == safe_id or (item.get("run_id") and str(item["run_id"]) in run_ids):
            ch = str(item.get("channel") or "unknown")
            ad = item.get("adapter")
            scope = f"{ch}/{ad}" if ad else ch
            rating = str(item.get("rating") or "-")
            note = _clip_text(item.get("note"), _TRACE_WARN_LEN)
            fb_notes.append(f"[{scope}] {rating}: {note}")
            if len(fb_notes) >= _TRACE_MAX_FEEDBACK:
                break

    ts_val = int(time.time() if now is None else float(now))
    if now is None and runs:
        run_ts = [float(r["ts"]) for r in runs if not isinstance(r.get("ts"), bool) and isinstance(r.get("ts"), (int, float))]
        if run_ts and agent_notes is None:
            ts_val = int(max(run_ts))

    trace: dict[str, Any] = {"task_id": safe_id, "ts": ts_val}
    clean_topic = _clip_text(topic, _TRACE_TOPIC_LEN)
    if clean_topic:
        trace["topic"] = clean_topic
    clean_preset = _clip_text(preset, 40)
    if clean_preset:
        trace["preset"] = clean_preset
    trace["stats"] = stats
    if compact_channels:
        trace["channels"] = compact_channels
    if queries:
        trace["queries"] = queries
    if queries_truncated:
        trace["queries_truncated"] = queries_truncated
    if issues:
        trace["issues"] = issues
    if issues_truncated:
        trace["issues_truncated"] = issues_truncated
    if fb_notes:
        trace["feedback"] = fb_notes
    clean_agent = _clean_agent_notes(agent_notes)
    if clean_agent:
        trace["agent"] = clean_agent
    return trace


def _trace_file_path(traces_dir: Path, task_id: str) -> Path:
    safe_id = sanitize_task_id(task_id, strict=True)
    assert safe_id is not None
    root = Path(traces_dir).expanduser().resolve()
    target = (root / f"{safe_id}.json").resolve()
    if target.parent != root:
        raise ValueError(f"Invalid task_id path: {task_id}")
    return target


def save_task_trace(traces_dir: Path, trace: dict[str, Any]) -> Path:
    """Persist a compact single-line JSON trace under `traces_dir/<task_id>.json`."""
    target = _trace_file_path(traces_dir, str(trace.get("task_id") or ""))
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(trace, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    tmp.replace(target)
    return target


def load_task_trace(traces_dir: Path, task_id: str) -> dict[str, Any] | None:
    """Load a saved task trace JSON dict, or return None if absent."""
    target = _trace_file_path(traces_dir, task_id)
    if not target.is_file():
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _iter_saved_traces(traces_dir: Path) -> list[dict[str, Any]]:
    root = Path(traces_dir).expanduser()
    if not root.is_dir():
        return []
    loaded: list[tuple[int, str, dict[str, Any]]] = []
    for entry in root.glob("*.json"):
        if not entry.is_file() or entry.is_symlink():
            continue
        try:
            data = json.loads(entry.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or not data.get("task_id"):
            continue
        loaded.append((_as_int(data.get("ts")), entry.name, data))
    loaded.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in loaded]


def list_task_traces(traces_dir: Path, *, limit: int = 20) -> list[dict[str, Any]]:
    """Return a compact newest-first index of saved task traces."""
    cap = max(1, int(limit))
    rows: list[dict[str, Any]] = []
    for data in _iter_saved_traces(traces_dir)[:cap]:
        stats = data.get("stats") if isinstance(data.get("stats"), dict) else {}
        agent = data.get("agent") if isinstance(data.get("agent"), dict) else {}
        row: dict[str, Any] = {
            "task_id": str(data["task_id"]),
            "runs": _as_int(stats.get("runs")),
            "ok": _as_int(stats.get("ok")),
        }
        if data.get("topic"):
            row["topic"] = str(data["topic"])
        if _as_int(stats.get("degraded")):
            row["degraded"] = _as_int(stats.get("degraded"))
        if _as_int(stats.get("failed")):
            row["failed"] = _as_int(stats.get("failed"))
        if _as_int(stats.get("items_found")):
            row["items"] = _as_int(stats.get("items_found"))
        if not isinstance(agent.get("adopted"), bool) and isinstance(agent.get("adopted"), int):
            row["adopted"] = agent["adopted"]
        if isinstance(agent.get("skipped"), dict) and agent["skipped"]:
            row["skipped"] = sorted(str(k) for k in agent["skipped"])
        if agent.get("lesson"):
            row["lesson"] = str(agent["lesson"])
        rows.append(row)
    return rows


def _summarize_traces_window(traces_dir: Path | None, cutoff_ts: float, *, max_lessons: int = 10) -> dict[str, Any] | None:
    if traces_dir is None:
        return None
    in_window = [t for t in _iter_saved_traces(traces_dir) if _as_float(t.get("ts")) >= cutoff_ts]
    if not in_window:
        return None
    skipped_counts: dict[str, int] = {}
    lessons: list[dict[str, Any]] = []
    for t in in_window:
        agent = t.get("agent") if isinstance(t.get("agent"), dict) else {}
        stats = t.get("stats") if isinstance(t.get("stats"), dict) else {}
        skipped = agent.get("skipped") if isinstance(agent.get("skipped"), dict) else {}
        for ch in skipped:
            key = str(ch)
            skipped_counts[key] = skipped_counts.get(key, 0) + 1
        lesson = str(agent.get("lesson") or "").strip()
        adopted = agent.get("adopted")
        if (lesson or adopted == 0) and len(lessons) < max_lessons:
            entry: dict[str, Any] = {
                "task_id": str(t["task_id"]),
                "ok": _as_int(stats.get("ok")),
                "runs": _as_int(stats.get("runs")),
            }
            if not isinstance(adopted, bool) and isinstance(adopted, int):
                entry["adopted"] = adopted
            entry["lesson"] = lesson or "0 items adopted from gathered runs"
            lessons.append(entry)
    out: dict[str, Any] = {"count": len(in_window)}
    if skipped_counts:
        out["skipped_channels"] = dict(sorted(skipped_counts.items()))
    if lessons:
        out["lessons"] = lessons
    return out


def format_trace_md(trace: dict[str, Any]) -> str:
    """Format a compact task trace as concise Markdown."""
    tid = trace.get("task_id", "-")
    topic = f" — {trace['topic']}" if trace.get("topic") else ""
    stats = trace.get("stats") if isinstance(trace.get("stats"), dict) else {}
    parts = [f"runs={stats.get('runs', 0)}", f"ok={stats.get('ok', 0)}"]
    for key, label in (
        ("degraded", "degraded"),
        ("failed", "failed"),
        ("items_found", "items"),
        ("filtered_out", "filtered"),
        ("duration_ms", "ms"),
        ("asr_min", "asr_min"),
    ):
        if stats.get(key):
            parts.append(f"{label}={stats[key]}")
    if stats.get("asr_cny"):
        parts.append(f"asr=¥{stats['asr_cny']:.5f}")
    if trace.get("preset"):
        parts.insert(0, f"preset={trace['preset']}")
    lines = [f"# Trace `{tid}`{topic}", "", " · ".join(parts)]
    if stats.get("media_modes"):
        mm = ", ".join(f"{k}:{v}" for k, v in stats["media_modes"].items())
        lines.append(f"- media_modes: {mm}")
    if stats.get("assets"):
        aa = ", ".join(f"{k}:{v}" for k, v in stats["assets"].items())
        lines.append(f"- assets: {aa}")

    channels = trace.get("channels") if isinstance(trace.get("channels"), dict) else {}
    if channels:
        lines.extend(
            [
                "",
                "| ch | modes | ok | deg | fail | items | adapters | errors |",
                "| --- | --- | ---: | ---: | ---: | ---: | --- | --- |",
            ]
        )
        known_meta = {"ok", "degraded", "failed", "items", "filtered", "adapters", "errors"}
        for ch, c in channels.items():
            modes = ",".join(f"{k}:{v}" for k, v in c.items() if k not in known_meta) or "-"
            items_s = str(c["items"]) + (f" (-{c['filtered']})" if c.get("filtered") else "") if c.get("items") else "-"
            ads = ",".join(c.get("adapters") or []) or "-"
            errs = ",".join(f"{k}:{v}" for k, v in (c.get("errors") or {}).items()) or "-"
            lines.append(
                f"| {ch} | {modes} | {c.get('ok', 0)} | {c.get('degraded', 0)} | {c.get('failed', 0)} | {items_s} | {ads} | {errs} |"
            )

    queries = trace.get("queries") if isinstance(trace.get("queries"), list) else []
    if queries:
        lines.extend(["", "## Queries", ""])
        for q in queries:
            meta_bits: list[str] = []
            if q.get("ad"):
                meta_bits.append(str(q["ad"]))
            if "n" in q:
                meta_bits.append(f"n={q['n']}" + (f"/{q['lim']}" if q.get("lim") else ""))
            if q.get("mt"):
                meta_bits.append(f"mt={q['mt']}")
            if q.get("filt"):
                meta_bits.append(f"filt={q['filt']}")
            if q.get("err"):
                meta_bits.append(f"err={q['err']}")
            suffix = f" ({', '.join(meta_bits)})" if meta_bits else ""
            lines.append(f"- [{q.get('ch', '-')}] `{q.get('q', '')}`{suffix}")
        if trace.get("queries_truncated"):
            lines.append(f"- _…+{trace['queries_truncated']} more_")

    issues = trace.get("issues") if isinstance(trace.get("issues"), list) else []
    if issues:
        lines.extend(["", "## Issues / Fallbacks", ""])
        for iss in issues:
            tag = f"err={iss['err']}" if iss.get("err") else ("degraded" if iss.get("degraded") else "note" if iss.get("warn") else "fallback")
            warn = f" — {iss['warn']}" if iss.get("warn") else ""
            lines.append(f"- [{iss.get('ch')}/{iss.get('mode')}] `{iss.get('route')}` ({tag}) `{iss.get('target')}`{warn}")
        if trace.get("issues_truncated"):
            lines.append(f"- _…+{trace['issues_truncated']} more_")

    agent = trace.get("agent") if isinstance(trace.get("agent"), dict) else {}
    if agent:
        lines.extend(["", "## Agent Notes", ""])
        counters = [f"{k}={agent[k]}" for k in ("adopted", "host_search", "videos_viewed") if k in agent]
        if counters:
            lines.append(f"- {', '.join(counters)}")
        if agent.get("skipped"):
            sk = "; ".join(f"{k}: {v}" for k, v in agent["skipped"].items())
            lines.append(f"- skipped: {sk}")
        for p in agent.get("query_pivots") or []:
            lines.append(f"- pivot: {p}")
        if agent.get("lesson"):
            lines.append(f"- lesson: {agent['lesson']}")

    fb = trace.get("feedback") if isinstance(trace.get("feedback"), list) else []
    if fb:
        lines.extend(["", "## Feedback", ""])
        for note in fb:
            lines.append(f"- {note}")

    return "\n".join(lines) + "\n"


def format_trace_list_md(rows: list[dict[str, Any]]) -> str:
    """Format compact task trace index rows as a Markdown table."""
    if not rows:
        return "_No saved task traces._\n"
    lines = [
        "| task_id | ok/runs | fail | items | adopted | topic / lesson |",
        "| --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for r in rows:
        adopted = str(r["adopted"]) if "adopted" in r else "-"
        items = str(r["items"]) if "items" in r else "-"
        summary = r.get("topic") or "-"
        if r.get("lesson"):
            summary = f"{summary} · _{r['lesson']}_"
        lines.append(
            f"| `{r['task_id']}` | {r.get('ok', 0)}/{r.get('runs', 0)} | {r.get('failed', 0)} | {items} | {adopted} | {summary} |"
        )
    return "\n".join(lines) + "\n"


def _classify_attempt(attempt: dict[str, Any]) -> tuple[str, str | None]:
    raw_ok = attempt.get("ok")
    raw_status = str(attempt.get("status") or "").strip()
    raw_code = str(attempt.get("error_code") or "").strip()
    up_status = raw_status.upper()
    up_code = raw_code.upper()

    if raw_ok is True or up_status == "OK" or (not up_status and up_code == "OK"):
        return ("ok", None)

    if up_code and up_code != "OK":
        code = up_code
    elif up_status and up_status not in {"ERROR", "FAIL", "FAILED", "SKIPPED"}:
        code = up_status
    else:
        code = "EXEC_ERROR"

    if code == "NOT_INSTALLED":
        return ("skipped_not_installed", code)
    if code == "RISK_CONTROL":
        return ("risk_blocked", code)
    return ("failed", code)


def _as_float(value: Any) -> float:
    if not isinstance(value, bool) and isinstance(value, (int, float)):
        return float(value)
    return 0.0


def _as_int(value: Any) -> int:
    if not isinstance(value, bool) and isinstance(value, (int, float)):
        return int(value)
    return 0


def _summarize_asr(runs: list[dict[str, Any]]) -> dict[str, Any]:
    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    for run in runs:
        asr = run.get("asr")
        if not isinstance(asr, dict):
            continue
        provider = str(asr.get("provider") or "unknown").strip() or "unknown"
        model = str(asr.get("model") or "-").strip() or "-"
        key = (provider, model)
        entry = buckets.get(key)
        if entry is None:
            entry = {
                "provider": provider,
                "model": model,
                "runs": 0,
                "ok": 0,
                "skipped": 0,
                "no_audio": 0,
                "failed": 0,
                "duration_s": 0.0,
                "chunks": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cost_cny": 0.0,
                "cost_usd": 0.0,
            }
            buckets[key] = entry

        entry["runs"] += 1
        status = str(asr.get("status") or "").strip().lower()
        billed = False
        if status == "skipped_has_subtitles":
            entry["skipped"] += 1
        elif status == "no_audio":
            entry["no_audio"] += 1
        elif status in ("ok", "no_speech") or (asr.get("ok") is True and not status):
            entry["ok"] += 1
            billed = True
        else:
            entry["failed"] += 1

        if billed:
            entry["duration_s"] += max(0.0, _as_float(asr.get("duration_s")))
        entry["chunks"] += max(0, _as_int(asr.get("chunks")))
        entry["input_tokens"] += max(0, _as_int(asr.get("input_tokens")))
        entry["output_tokens"] += max(0, _as_int(asr.get("output_tokens")))
        entry["cost_cny"] += max(0.0, _as_float(asr.get("cost_cny")))
        entry["cost_usd"] += max(0.0, _as_float(asr.get("cost_usd")))

    by_provider: list[dict[str, Any]] = []
    tot_runs = tot_ok = tot_skip = tot_no_audio = tot_fail = 0
    tot_chunks = tot_in = tot_out = 0
    tot_dur = tot_cny = tot_usd = 0.0
    for key in sorted(buckets):
        e = buckets[key]
        tot_runs += e["runs"]
        tot_ok += e["ok"]
        tot_skip += e["skipped"]
        tot_no_audio += e["no_audio"]
        tot_fail += e["failed"]
        tot_dur += e["duration_s"]
        tot_chunks += e["chunks"]
        tot_in += e["input_tokens"]
        tot_out += e["output_tokens"]
        tot_cny += e["cost_cny"]
        tot_usd += e["cost_usd"]
        by_provider.append(
            {
                "provider": e["provider"],
                "model": e["model"],
                "runs": e["runs"],
                "ok": e["ok"],
                "skipped": e["skipped"],
                "no_audio": e["no_audio"],
                "failed": e["failed"],
                "duration_s": round(e["duration_s"], 1),
                "chunks": e["chunks"],
                "input_tokens": e["input_tokens"],
                "output_tokens": e["output_tokens"],
                "cost_cny": round(e["cost_cny"], 5),
                "cost_usd": round(e["cost_usd"], 6),
            }
        )

    return {
        "runs": tot_runs,
        "ok": tot_ok,
        "skipped": tot_skip,
        "no_audio": tot_no_audio,
        "failed": tot_fail,
        "duration_s": round(tot_dur, 1),
        "chunks": tot_chunks,
        "input_tokens": tot_in,
        "output_tokens": tot_out,
        "cost_cny": round(tot_cny, 5),
        "cost_usd": round(tot_usd, 6),
        "by_provider": by_provider,
    }


def _counted_attempts(run: dict[str, Any]) -> list[dict[str, Any]]:
    """Attempts to count in the review, so that a failed run can never look like a success."""
    attempts = [a for a in run.get("attempts") or [] if isinstance(a, dict)]
    if run.get("ok") is not False:
        return attempts
    code = str((run.get("error") or {}).get("code") or "FAILED")
    if not attempts:  # e.g. an active cooldown
        return [{"adapter": "(stopped before any call)", "status": "failed", "error_code": code}]
    if attempts[-1].get("status") == "ok":  # the page came, but the requested video or transcript did not
        part = {"ASR_FAILED": "(transcription)", "VIDEO_FAILED": "(video download)"}.get(code, "(follow-up step)")
        return [*attempts, {"adapter": part, "status": "failed", "error_code": code}]
    return attempts


def summarize_review(
    runs_path: Path,
    feedback_path: Path,
    days: int = 14,
    now: float | None = None,
    traces_dir: Path | None = None,
) -> dict[str, Any]:
    """Aggregate run attempts and feedback within the trailing `days` window."""
    cur_now = time.time() if now is None else float(now)
    cutoff = cur_now - float(days) * 86400.0

    runs, runs_corrupt = _read_jsonl_window(runs_path, cutoff)
    raw_feedback, feedback_corrupt = _read_jsonl_window(feedback_path, cutoff)

    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    for run in runs:
        run_channel = str(run.get("channel") or "unknown")
        for attempt in _counted_attempts(run):
            channel = str(attempt.get("channel") or run_channel)
            adapter = str(attempt.get("adapter") or "unknown")
            key = (channel, adapter)
            entry = buckets.get(key)
            if entry is None:
                entry = {
                    "total": 0,
                    "ok": 0,
                    "skipped_not_installed": 0,
                    "risk_blocked": 0,
                    "failed": 0,
                    "durations": [],
                    "error_counts": {},
                }
                buckets[key] = entry

            outcome, code = _classify_attempt(attempt)
            entry["total"] += 1
            entry[outcome] += 1
            if code is not None:
                counts = entry["error_counts"]
                counts[code] = counts.get(code, 0) + 1
            if outcome != "skipped_not_installed":
                dur = attempt.get("duration_ms")
                if not isinstance(dur, bool) and isinstance(dur, (int, float)):
                    entry["durations"].append(float(dur))

    stats: list[dict[str, Any]] = []
    for channel, adapter in sorted(buckets):
        entry = buckets[(channel, adapter)]
        active = entry["total"] - entry["skipped_not_installed"]
        durations: list[float] = entry["durations"]
        stats.append(
            {
                "channel": channel,
                "adapter": adapter,
                "total": entry["total"],
                "active": active,
                "ok": entry["ok"],
                "skipped_not_installed": entry["skipped_not_installed"],
                "risk_blocked": entry["risk_blocked"],
                "failed": entry["failed"],
                "success_rate": (entry["ok"] / active) if active > 0 else None,
                "block_rate": (entry["risk_blocked"] / active) if active > 0 else None,
                "avg_duration_ms": statistics.mean(durations) if durations else 0.0,
                "error_counts": dict(sorted(entry["error_counts"].items())),
            }
        )

    feedback = [
        {
            "run_id": item.get("run_id"),
            "channel": item.get("channel"),
            "adapter": item.get("adapter"),
            "rating": item.get("rating"),
            "note": item.get("note", ""),
            "ts": item.get("ts"),
        }
        for item in raw_feedback
    ]

    asr_summary = _summarize_asr(runs)
    by_mode = _summarize_by_mode(runs)
    domain_hotspots = _summarize_domain_hotspots(runs)
    media_modes = _summarize_media_modes(runs)
    suggestions = _build_policy_suggestions(by_mode, domain_hotspots)

    payload: dict[str, Any] = {
        "days": days,
        "total_runs": len(runs),
        "corrupt_lines": runs_corrupt + feedback_corrupt,
        "stats": stats,
        "by_mode": by_mode,
        "domain_hotspots": domain_hotspots,
        "media_modes": media_modes,
        "suggestions": suggestions,
        "asr": asr_summary,
        "feedback": feedback,
    }
    traces_summary = _summarize_traces_window(traces_dir, cutoff)
    if traces_summary is not None:
        payload["traces"] = traces_summary
    return payload


def _extract_host(target: Any) -> str:
    raw = str(target or "").strip()
    if not raw.startswith(("http://", "https://")):
        return ""
    return (urlparse(raw).hostname or "").strip().lower().rstrip(".")


def _summarize_by_mode(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    buckets: dict[tuple[str, str, str], dict[str, Any]] = {}
    for run in runs:
        run_channel = str(run.get("channel") or "unknown")
        run_mode = str(run.get("mode") or "unknown")
        run_degraded = bool(run.get("degraded")) and run.get("ok") is not False  # a failed stage has its own row
        run_adapter = str(run.get("adapter_used") or "")
        run_chars = run.get("chars")
        for attempt in _counted_attempts(run):
            ch = str(attempt.get("channel") or run_channel)
            ad = str(attempt.get("adapter") or "unknown")
            key = (ch, run_mode, ad)
            entry = buckets.get(key)
            if entry is None:
                entry = {
                    "total": 0,
                    "ok": 0,
                    "degraded": 0,
                    "skipped_not_installed": 0,
                    "risk_blocked": 0,
                    "failed": 0,
                    "durations": [],
                    "chars": [],
                    "error_counts": {},
                }
                buckets[key] = entry
            outcome, code = _classify_attempt(attempt)
            entry["total"] += 1
            entry[outcome] += 1
            if outcome == "ok" and run_degraded and ad == run_adapter:
                entry["degraded"] += 1
            if code is not None:
                entry["error_counts"][code] = entry["error_counts"].get(code, 0) + 1
            if outcome != "skipped_not_installed":
                dur = attempt.get("duration_ms")
                if not isinstance(dur, bool) and isinstance(dur, (int, float)):
                    entry["durations"].append(float(dur))
            if outcome == "ok" and ad == run_adapter and not isinstance(run_chars, bool) and isinstance(run_chars, (int, float)):
                entry["chars"].append(float(run_chars))

    rows: list[dict[str, Any]] = []
    for ch, mode, ad in sorted(buckets):
        e = buckets[(ch, mode, ad)]
        active = e["total"] - e["skipped_not_installed"]
        rows.append(
            {
                "channel": ch,
                "mode": mode,
                "adapter": ad,
                "active": active,
                "ok": e["ok"],
                "degraded": e["degraded"],
                "risk_blocked": e["risk_blocked"],
                "failed": e["failed"],
                "success_rate": (e["ok"] / active) if active > 0 else None,
                "avg_duration_ms": statistics.mean(e["durations"]) if e["durations"] else 0.0,
                "avg_chars": round(statistics.mean(e["chars"])) if e["chars"] else None,
                "error_counts": dict(sorted(e["error_counts"].items())),
            }
        )
    return rows


def _summarize_domain_hotspots(runs: list[dict[str, Any]], *, limit: int = 15) -> list[dict[str, Any]]:
    buckets: dict[tuple[str, str, str], dict[str, Any]] = {}
    for run in runs:
        host = _extract_host(run.get("target"))
        if not host:
            continue
        run_channel = str(run.get("channel") or "unknown")
        run_degraded = bool(run.get("degraded")) and run.get("ok") is not False  # a failed stage has its own row
        run_adapter = str(run.get("adapter_used") or "")
        for attempt in _counted_attempts(run):
            outcome, code = _classify_attempt(attempt)
            if outcome == "skipped_not_installed":
                continue
            ad = str(attempt.get("adapter") or "unknown")
            key = (host, run_channel, ad)
            entry = buckets.get(key)
            if entry is None:
                entry = {"active": 0, "ok": 0, "failed": 0, "degraded": 0, "error_counts": {}}
                buckets[key] = entry
            entry["active"] += 1
            if outcome == "ok":
                entry["ok"] += 1
                if run_degraded and ad == run_adapter:
                    entry["degraded"] += 1
            else:
                entry["failed"] += 1
            if code is not None:
                entry["error_counts"][code] = entry["error_counts"].get(code, 0) + 1

    hotspots: list[dict[str, Any]] = []
    for (host, ch, ad), e in buckets.items():
        issues = e["failed"] + e["degraded"]
        if issues < 2:
            continue
        if e["active"] < 2 or (issues / e["active"]) < 0.4:
            continue
        hotspots.append(
            {
                "host": host,
                "channel": ch,
                "adapter": ad,
                "active": e["active"],
                "ok": e["ok"],
                "failed": e["failed"],
                "degraded": e["degraded"],
                "error_counts": dict(sorted(e["error_counts"].items())),
            }
        )
    hotspots.sort(key=lambda r: (-(r["failed"] + r["degraded"]), -r["active"], r["host"], r["adapter"]))
    return hotspots[:limit]


def _summarize_media_modes(runs: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for run in runs:
        mm = run.get("media_mode")
        if isinstance(mm, dict) and mm.get("mode"):
            key = str(mm["mode"])
            counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


def _build_policy_suggestions(
    by_mode: list[dict[str, Any]],
    domain_hotspots: list[dict[str, Any]],
) -> list[dict[str, str]]:
    suggestions: list[dict[str, str]] = []
    # Rows named "(...)" are stages, not adapters, so no change to routing.toml can help them.
    by_mode = [r for r in by_mode if not r["adapter"].startswith("(")]
    domain_hotspots = [h for h in domain_hotspots if not h["adapter"].startswith("(")]
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in by_mode:
        groups.setdefault((row["channel"], row["mode"]), []).append(row)

    for (ch, mode), rows in sorted(groups.items()):
        if mode not in {"fetch", "search"}:
            continue
        strong = [
            r for r in rows
            if r["active"] >= 2 and (r["success_rate"] or 0.0) >= 0.8 and r["adapter"] != "http_basic"
        ]
        strong.sort(key=lambda r: (-(r["success_rate"] or 0.0), r["avg_duration_ms"]))
        weak = [r for r in rows if r["active"] >= 3 and (r["success_rate"] or 0.0) < 0.5]
        for w in weak:
            if strong and strong[0]["adapter"] != w["adapter"]:
                best = strong[0]
                suggestions.append(
                    {
                        "kind": "reorder_chain",
                        "summary": (
                            f"[channels.{ch}] {mode}: '{w['adapter']}' succeeded "
                            f"{w['ok']}/{w['active']} vs '{best['adapter']}' {best['ok']}/{best['active']}."
                        ),
                    }
                )
        for r in rows:
            if r["degraded"] >= 3:
                suggestions.append(
                    {
                        "kind": "repeated_degradation",
                        "summary": (
                            f"[channels.{ch}] {mode} via '{r['adapter']}' degraded {r['degraded']} time(s); "
                            "inspect credentials or primary adapter stability."
                        ),
                    }
                )

    for h in domain_hotspots[:5]:
        if h["active"] >= 3 and (h["ok"] / h["active"]) <= 0.4:
            suggestions.append(
                {
                    "kind": "domain_hotspot",
                    "summary": (
                        f"Host '{h['host']}' failed {h['failed']}/{h['active']} on '{h['adapter']}' "
                        f"({', '.join(f'{k}:{v}' for k, v in h['error_counts'].items()) or '-'})."
                    ),
                }
            )
    return suggestions


def format_review_md(summary: dict[str, Any]) -> str:
    """Format a `summarize_review` payload as a concise Markdown summary."""
    days = summary.get("days", 14)
    total_runs = summary.get("total_runs", 0)
    stats = summary.get("stats") or []
    feedback = summary.get("feedback") or []

    lines: list[str] = [
        f"# Gather Review (Last {days} days, {total_runs} runs)",
        "",
    ]

    if stats:
        lines.extend(
            [
                "| channel | adapter | active | ok | success_rate | risk_blocked | avg_ms | top_errors |",
                "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |",
            ]
        )
        for row in stats:
            active = row.get("active", row["total"] - row["skipped_not_installed"])
            sr = row.get("success_rate")
            sr_text = f"{sr * 100:.1f}%" if sr is not None else "n/a"
            avg_ms = f"{float(row.get('avg_duration_ms', 0.0)):.0f}"
            err_counts: dict[str, int] = row.get("error_counts") or {}
            sorted_errs = sorted(err_counts.items(), key=lambda kv: (-kv[1], kv[0]))
            top_errors = (
                ", ".join(f"{code}:{count}" for code, count in sorted_errs[:3]) or "-"
            )
            lines.append(
                f"| {row['channel']} | {row['adapter']} | {active} | {row['ok']} | "
                f"{sr_text} | {row['risk_blocked']} | {avg_ms} | {top_errors} |"
            )
    else:
        lines.append("_No runs recorded in window._")

    by_mode = summary.get("by_mode") or []
    if by_mode:
        lines.extend(
            [
                "",
                "## By Mode & Fidelity",
                "",
                "| channel | mode | adapter | active | ok | degraded | success_rate | avg_chars | avg_ms | top_errors |",
                "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
            ]
        )
        for row in by_mode:
            sr = row.get("success_rate")
            sr_text = f"{sr * 100:.1f}%" if sr is not None else "n/a"
            avg_chars = str(row["avg_chars"]) if row.get("avg_chars") is not None else "n/a"
            avg_ms = f"{float(row.get('avg_duration_ms', 0.0)):.0f}"
            err_counts = row.get("error_counts") or {}
            sorted_errs = sorted(err_counts.items(), key=lambda kv: (-kv[1], kv[0]))
            top_errors = ", ".join(f"{code}:{count}" for code, count in sorted_errs[:3]) or "-"
            lines.append(
                f"| {row['channel']} | {row['mode']} | {row['adapter']} | {row['active']} | "
                f"{row['ok']} | {row.get('degraded', 0)} | {sr_text} | {avg_chars} | {avg_ms} | {top_errors} |"
            )

    hotspots = summary.get("domain_hotspots") or []
    if hotspots:
        lines.extend(
            [
                "",
                "## High-Failure Domains",
                "",
                "| host | channel | adapter | active | ok | failed | degraded | top_errors |",
                "| --- | --- | --- | ---: | ---: | ---: | ---: | --- |",
            ]
        )
        for row in hotspots:
            err_counts = row.get("error_counts") or {}
            sorted_errs = sorted(err_counts.items(), key=lambda kv: (-kv[1], kv[0]))
            top_errors = ", ".join(f"{code}:{count}" for code, count in sorted_errs[:3]) or "-"
            lines.append(
                f"| {row['host']} | {row['channel']} | {row['adapter']} | {row['active']} | "
                f"{row['ok']} | {row['failed']} | {row['degraded']} | {top_errors} |"
            )

    media_modes = summary.get("media_modes") or {}
    if media_modes:
        lines.extend(["", "## Video Processing Modes", ""])
        for mode_name, cnt in media_modes.items():
            lines.append(f"- `{mode_name}`: {cnt}")

    suggestions = summary.get("suggestions") or []
    if suggestions:
        lines.extend(["", "## Suggested routing.toml Changes (Approval Required)", ""])
        for s in suggestions:
            lines.append(f"- **{s['kind']}**: {s['summary']}")

    asr = summary.get("asr")
    if isinstance(asr, dict) and int(asr.get("runs") or 0) > 0:
        by_provider = asr.get("by_provider") or []
        lines.extend(
            [
                "",
                "## ASR Summary",
                "",
                "| provider | model | runs | ok | skipped | no_audio | failed | duration_min | chunks | cost_cny | cost_usd |",
                "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for row in by_provider:
            dur_min = _as_float(row.get("duration_s")) / 60.0
            lines.append(
                f"| {row['provider']} | {row['model']} | {row['runs']} | {row['ok']} | "
                f"{row['skipped']} | {row['no_audio']} | {row['failed']} | "
                f"{dur_min:.1f} | {row['chunks']} | ¥{_as_float(row.get('cost_cny')):.5f} | "
                f"${_as_float(row.get('cost_usd')):.6f} |"
            )
        tot_dur_s = _as_float(asr.get("duration_s"))
        tot_dur_min = tot_dur_s / 60.0
        tot_cny = _as_float(asr.get("cost_cny"))
        tot_usd = _as_float(asr.get("cost_usd"))
        if len(by_provider) > 1:
            lines.append(
                f"| **total** | - | **{asr['runs']}** | **{asr['ok']}** | "
                f"**{asr['skipped']}** | **{asr['no_audio']}** | **{asr['failed']}** | "
                f"**{tot_dur_min:.1f}** | **{asr['chunks']}** | **¥{tot_cny:.5f}** | "
                f"**${tot_usd:.6f}** |"
            )
        tot_in = _as_int(asr.get("input_tokens"))
        tot_out = _as_int(asr.get("output_tokens"))
        tok_part = f" · Tokens: {tot_in} in / {tot_out} out" if (tot_in or tot_out) else ""
        lines.extend(
            [
                "",
                f"Total transcribed: {tot_dur_min:.1f} min ({tot_dur_s:.1f}s){tok_part} · "
                f"Cost: ¥{tot_cny:.5f} (${tot_usd:.6f})",
            ]
        )

    lines.extend(["", "## Recent Feedback", ""])
    if feedback:
        ordered = sorted(
            feedback,
            key=lambda item: float(item.get("ts") or 0.0),
            reverse=True,
        )
        for item in ordered:
            ch = item.get("channel") or "unknown"
            adapter = item.get("adapter")
            scope = f"{ch}/{adapter}" if adapter else str(ch)
            rating = item.get("rating") or "-"
            note = str(item.get("note") or "").replace("\n", " ").strip()
            run_id = item.get("run_id")
            suffix = f" (run: {run_id})" if run_id else ""
            lines.append(f"- [{scope}] ({rating}) {note}{suffix}")
    else:
        lines.append("- None")

    traces = summary.get("traces")
    if isinstance(traces, dict) and _as_int(traces.get("count")) > 0:
        lines.extend(["", f"## Recent Tasks & Lessons ({traces['count']} traced)", ""])
        skipped_ch = traces.get("skipped_channels")
        if isinstance(skipped_ch, dict) and skipped_ch:
            sk_text = ", ".join(f"{k}:{v}" for k, v in skipped_ch.items())
            lines.append(f"- Skipped channels: {sk_text}")
        for entry in traces.get("lessons") or []:
            ad_part = f", adopted {entry['adopted']}" if "adopted" in entry else ""
            lines.append(f"- `{entry['task_id']}` ({entry['ok']}/{entry['runs']} ok{ad_part}): {entry['lesson']}")

    corrupt_lines = int(summary.get("corrupt_lines") or 0)
    if corrupt_lines > 0:
        lines.extend(["", f"_Skipped {corrupt_lines} corrupt telemetry line(s)._"])

    return "\n".join(lines) + "\n"
