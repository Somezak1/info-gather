"""Unit tests for search item counts, router trace fields, and compact task traces."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from tools.gather import gather as gather_cli
from tools.gather.adapters import douyin_dl, firecrawl_cli, opencli_adapter
from tools.gather.adapters.base import AdapterResult, ErrorCode
from tools.gather.guard import RateGuard
from tools.gather.router import GatherRouter
from tools.gather.storage import make_task_id, prune_storage, sanitize_task_id
from tools.gather.telemetry import (
    append_feedback,
    append_run,
    build_task_trace,
    format_review_md,
    format_trace_list_md,
    format_trace_md,
    list_task_traces,
    load_task_trace,
    merge_agent_notes,
    save_task_trace,
    summarize_review,
)


def _policy() -> dict:
    return {
        "channels": {
            "web": {"domains": [], "fetch_chain": ["scrapling_http", "http_basic"]},
            "github": {"domains": ["github.com"], "search_chain": ["github_api"], "fetch_chain": ["github_api"]},
            "media": {"domains": [], "search_chain": ["pexels", "wikimedia"]},
            "douyin": {"domains": ["douyin.com"], "search_chain": ["opencli"]},
        },
        "domain_overrides": {},
        "presets": {"default": {"core": ["x", "github", "douyin"]}},
        "adapters": {},
    }


def _cp(stdout: str, stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["cmd"], returncode=returncode, stdout=stdout, stderr=stderr)


class TestAdapterSearchCounts(unittest.TestCase):
    def test_opencli_search_populates_count(self) -> None:
        payload = json.dumps({"ok": True, "data": [{"title": "A"}, {"title": "B"}, {"title": "C"}]})
        res = opencli_adapter.search(
            "x",
            "agent",
            10,
            {},
            runner=lambda *a, **kw: _cp(payload),
            which=lambda _: "/usr/local/bin/opencli",
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.meta.get("count"), 3)

    def test_douyin_dl_search_populates_count(self) -> None:
        payload = json.dumps({"data": {"items": [{"title": "v1"}, {"title": "v2"}]}})
        res = douyin_dl.search(
            "agent",
            5,
            {},
            runner=lambda *a, **kw: _cp(payload),
            which=lambda _: "/usr/local/bin/douyin-dl",
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.meta.get("count"), 2)

    def test_firecrawl_search_populates_count(self) -> None:
        payload = json.dumps({"success": True, "data": {"web": [{"title": "r1", "url": "https://a.test"}]}})
        res = firecrawl_cli.search(
            "agent",
            5,
            {},
            runner=lambda *a, **kw: _cp(payload),
            which=lambda _: "/usr/local/bin/npx",
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.meta.get("count"), 1)


class TestTaskIdAndPrune(unittest.TestCase):
    def test_sanitize_and_make_task_id(self) -> None:
        tid = make_task_id("Agent Sandbox!")
        self.assertIn("-agent-sandbox-", tid)
        self.assertEqual(sanitize_task_id("20261211-abc_1.2", strict=True), "20261211-abc_1.2")
        with self.assertRaises(ValueError):
            sanitize_task_id("../escape", strict=True)
        with self.assertRaises(ValueError):
            sanitize_task_id("a/b", strict=True)
        self.assertIsNone(sanitize_task_id("   ", strict=True))

    def test_prune_all_preserves_traces_and_explicit_scope_deletes_them(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out_file = root / "out" / "a.md"
            trace_file = root / "traces" / "t1.json"
            out_file.parent.mkdir(parents=True)
            trace_file.parent.mkdir(parents=True)
            out_file.write_text("hi", encoding="utf-8")
            trace_file.write_text("{}", encoding="utf-8")

            prune_storage(root, days=0, scope="all")
            self.assertFalse(out_file.exists())
            self.assertTrue(trace_file.exists())

            res = prune_storage(root, days=0, scope="traces")
            self.assertEqual(res["deleted_files"], 1)
            self.assertFalse(trace_file.exists())


class TestRouterTraceRecording(unittest.TestCase):
    def test_router_records_task_id_counts_filtered_and_compact_params(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            guard = RateGuard(data_dir / "state.sqlite")
            registry = {
                "github_api": {
                    "search": lambda ch, q, lim, cfg, **kw: AdapterResult(
                        ok=True,
                        adapter="github_api",
                        content="# Repos\n1. r1",
                        error_code=ErrorCode.OK,
                        duration_ms=120,
                        meta={"query": q, "count": 5},
                    ),
                },
                "pexels": {
                    "search": lambda ch, q, lim, cfg, **kw: AdapterResult(
                        ok=False,
                        adapter="pexels",
                        content="",
                        error_code=ErrorCode.NOT_INSTALLED,
                        error_message="No key",
                        duration_ms=1,
                    ),
                },
                "wikimedia": {
                    "search": lambda ch, q, lim, cfg, **kw: AdapterResult(
                        ok=True,
                        adapter="wikimedia",
                        content="# Media\n1. img",
                        error_code=ErrorCode.OK,
                        duration_ms=250,
                        meta={"query": q, "count": 2, "filtered_out": 4, "open_media_catalog": True},
                    ),
                },
                "opencli": {
                    "search": lambda ch, q, lim, cfg, **kw: AdapterResult(
                        ok=False,
                        adapter="opencli",
                        content="",
                        error_code=ErrorCode.EMPTY,
                        error_message="no hits",
                        duration_ms=300,
                    ),
                },
                "scrapling_http": {
                    "fetch": lambda ch, url, cfg, **kw: AdapterResult(
                        ok=False,
                        adapter="scrapling_http",
                        content="",
                        error_code=ErrorCode.EMPTY,
                        error_message="empty",
                        duration_ms=90,
                    ),
                },
                "http_basic": {
                    "fetch": lambda ch, url, cfg, **kw: AdapterResult(
                        ok=True,
                        adapter="http_basic",
                        content="hello doc body",
                        error_code=ErrorCode.OK,
                        duration_ms=60,
                    ),
                },
            }
            router = GatherRouter(
                policy=_policy(),
                guard=guard,
                registry=registry,
                data_dir=data_dir,
                sleep_fn=lambda _: None,
                task_id="task-alpha",
            )
            router.run_search("github", "agent sandbox", limit=5)
            router.run_search("media", "apollo", limit=10, media_type="image")
            router.run_search("douyin", "冷门无结果词", limit=10)
            router.run_fetch("https://example.com/doc")

            rows = [json.loads(ln) for ln in (data_dir / "runs.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), 4)
            self.assertTrue(all(r["task_id"] == "task-alpha" for r in rows))

            gh, med, dy, web = rows
            self.assertEqual(gh["item_count"], 5)
            self.assertEqual(gh["params"], {"limit": 5})  # single-hop ok omits chain
            self.assertNotIn("filtered_out", gh)

            self.assertEqual(med["item_count"], 2)
            self.assertEqual(med["filtered_out"], 4)
            # NOT_INSTALLED pexels should not count as an active multi-hop fallback.
            self.assertEqual(med["params"], {"limit": 10, "media_type": "image"})

            self.assertFalse(dy["ok"])
            self.assertEqual(dy["item_count"], 0)
            self.assertEqual(dy["params"]["chain"], ["opencli"])

            self.assertTrue(web["ok"])
            self.assertTrue(web["degraded"])
            self.assertEqual(web["params"]["chain"], ["scrapling_http", "http_basic"])


class TestCompactTraceAggregationAndCli(unittest.TestCase):
    def test_build_save_merge_list_and_review_integration(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            runs_p = data_dir / "runs.jsonl"
            fb_p = data_dir / "feedback.jsonl"
            traces_dir = data_dir / "traces"
            now = 1_800_000_000.0

            append_run(
                runs_p,
                {
                    "run_id": "r1",
                    "task_id": "t-demo",
                    "mode": "search",
                    "channel": "github",
                    "target": "agent sandbox",
                    "ok": True,
                    "status": "ok",
                    "adapter_used": "github_api",
                    "attempts": [{"adapter": "github_api", "status": "ok", "error_code": "OK", "duration_ms": 100}],
                    "item_count": 10,
                    "params": {"limit": 10},
                    "ts": now - 30,
                },
            )
            # Clean single-hop fetch should be counted in stats/channels, NOT listed in issues.
            append_run(
                runs_p,
                {
                    "run_id": "r2",
                    "task_id": "t-demo",
                    "mode": "fetch",
                    "channel": "youtube",
                    "target": "https://youtu.be/abc",
                    "ok": True,
                    "status": "ok",
                    "adapter_used": "ytdlp",
                    "attempts": [{"adapter": "ytdlp", "status": "ok", "error_code": "OK", "duration_ms": 400}],
                    "media_mode": {"mode": "text_asr"},
                    "asr": {"provider": "qwen", "model": "qwen-audio", "status": "ok", "duration_s": 120.0, "cost_cny": 0.0024},
                    "ts": now - 20,
                },
            )
            # Uninstalled primary + clean secondary should NOT pollute issues.
            append_run(
                runs_p,
                {
                    "run_id": "r3",
                    "task_id": "t-demo",
                    "mode": "search",
                    "channel": "media",
                    "target": "rocket",
                    "ok": True,
                    "status": "ok",
                    "adapter_used": "wikimedia",
                    "attempts": [
                        {"adapter": "pexels", "status": "skipped_not_installed", "error_code": "NOT_INSTALLED", "duration_ms": 0},
                        {"adapter": "wikimedia", "status": "ok", "error_code": "OK", "duration_ms": 200},
                    ],
                    "item_count": 3,
                    "filtered_out": 5,
                    "params": {"limit": 10, "media_type": "image"},
                    "ts": now - 15,
                },
            )
            # Degraded fallback fetch MUST appear in issues with compact route string.
            append_run(
                runs_p,
                {
                    "run_id": "r4",
                    "task_id": "t-demo",
                    "mode": "fetch",
                    "channel": "web",
                    "target": "https://ai.google.dev/docs",
                    "ok": True,
                    "status": "ok",
                    "degraded": True,
                    "warnings": ["Fidelity degraded: scrapling_http -> http_basic"],
                    "adapter_used": "http_basic",
                    "attempts": [
                        {"adapter": "scrapling_http", "status": "failed", "error_code": "EMPTY", "duration_ms": 150},
                        {"adapter": "http_basic", "status": "ok", "error_code": "OK", "duration_ms": 80},
                    ],
                    "params": {"chain": ["scrapling_http", "http_basic"]},
                    "ts": now - 10,
                },
            )
            # Unrelated task must stay isolated.
            append_run(
                runs_p,
                {
                    "run_id": "other",
                    "task_id": "t-other",
                    "mode": "search",
                    "channel": "x",
                    "target": "ignore me",
                    "ok": False,
                    "status": "failed",
                    "error": {"code": "TIMEOUT"},
                    "attempts": [{"adapter": "opencli", "status": "failed", "error_code": "TIMEOUT", "duration_ms": 999}],
                    "ts": now - 5,
                },
            )
            append_feedback(
                fb_p,
                {"run_id": "r4", "channel": "web", "adapter": "scrapling_http", "rating": "bad", "note": "EMPTY on ai.google.dev", "ts": now - 8},
            )

            notes = merge_agent_notes(
                {"skipped": {"douyin": "pure-EN academic"}, "query_pivots": ["p1"]},
                {"adopted": 0, "videos_viewed": 1, "query_pivots": ["p1", "p2"], "lesson": "Add override for ai.google.dev"},
            )
            trace = build_task_trace(
                "t-demo",
                runs_p,
                fb_p,
                topic="Agent sandbox survey",
                preset="tech-research",
                agent_notes=notes,
                now=now,
            )
            self.assertEqual(trace["stats"]["runs"], 4)
            self.assertEqual(trace["stats"]["ok"], 4)
            self.assertEqual(trace["stats"]["degraded"], 1)
            self.assertNotIn("failed", trace["stats"])
            self.assertEqual(trace["stats"]["items_found"], 13)
            self.assertEqual(trace["stats"]["filtered_out"], 5)
            self.assertEqual(trace["stats"]["asr_min"], 2.0)
            self.assertEqual(trace["stats"]["media_modes"], {"text_asr": 1})
            # Hit limit cap (10/10) -> lim preserved on github query; media (3/10) omits default lim.
            self.assertEqual(trace["queries"][0]["lim"], 10)
            self.assertNotIn("lim", trace["queries"][1])
            self.assertEqual(trace["queries"][1]["mt"], "image")
            self.assertEqual(trace["queries"][1]["filt"], 5)
            # Only the degraded fallback run appears in issues.
            self.assertEqual(len(trace["issues"]), 1)
            self.assertEqual(trace["issues"][0]["route"], "scrapling_http:EMPTY->http_basic:OK")
            self.assertEqual(trace["agent"]["adopted"], 0)
            self.assertEqual(trace["agent"]["query_pivots"], ["p1", "p2"])
            self.assertEqual(len(trace["feedback"]), 1)

            saved = save_task_trace(traces_dir, trace)
            # Compact single-line JSON without bloat.
            raw = saved.read_text(encoding="utf-8")
            self.assertEqual(len(raw.splitlines()), 1)
            self.assertLess(len(raw), 1600)
            self.assertEqual(load_task_trace(traces_dir, "t-demo"), trace)

            listed = list_task_traces(traces_dir, limit=10)
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["task_id"], "t-demo")
            self.assertEqual(listed[0]["adopted"], 0)
            self.assertEqual(listed[0]["skipped"], ["douyin"])

            self.assertIn("scrapling_http:EMPTY->http_basic:OK", format_trace_md(trace))
            self.assertIn("t-demo", format_trace_list_md(listed))

            # Review rollup includes compact trace lessons only when traces_dir is given.
            plain_rev = summarize_review(runs_p, fb_p, days=14, now=now)
            self.assertNotIn("traces", plain_rev)
            with_rev = summarize_review(runs_p, fb_p, days=14, now=now, traces_dir=traces_dir)
            self.assertEqual(with_rev["traces"]["count"], 1)
            self.assertEqual(with_rev["traces"]["skipped_channels"], {"douyin": 1})
            rev_md = format_review_md(with_rev)
            self.assertIn("## Recent Tasks & Lessons (1 traced)", rev_md)
            self.assertIn("Add override for ai.google.dev", rev_md)

    def test_cli_trace_lifecycle_and_env_task_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)

            def _run_cli(argv: list[str], env_extra: dict[str, str] | None = None) -> tuple[int, str]:
                buf = io.StringIO()
                err = io.StringIO()
                env_patch = {"GATHER_TASK_ID": ""}
                if env_extra:
                    env_patch.update(env_extra)
                with mock.patch.dict(os.environ, env_patch, clear=False), \
                     mock.patch.object(gather_cli, "load_policy", return_value=_policy()), \
                     contextlib.redirect_stdout(buf), \
                     contextlib.redirect_stderr(err):
                    rc = gather_cli.main(["--data-dir", str(data_dir), *argv])
                return rc, buf.getvalue()

            rc, out = _run_cli(["trace", "start", "my-topic"])
            self.assertEqual(rc, 0)
            tid = json.loads(out)["task_id"]
            self.assertIn("-my-topic-", tid)

            # Feedback picks up GATHER_TASK_ID automatically.
            rc, out = _run_cli(
                ["feedback", "--channel", "x", "--rating", "good", "--note", "high signal"],
                env_extra={"GATHER_TASK_ID": tid},
            )
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["recorded"]["task_id"], tid)

            # Finish rejects malformed --skip and path traversal task_id.
            rc, _ = _run_cli(["trace", "finish", tid, "--skip", "badformat"])
            self.assertEqual(rc, 1)
            rc, _ = _run_cli(["trace", "finish", "../evil", "--topic", "x"])
            self.assertEqual(rc, 1)

            rc, out = _run_cli(
                [
                    "trace",
                    "finish",
                    tid,
                    "--topic",
                    "My research",
                    "--skip",
                    "douyin=pure-EN paper",
                    "--host-search",
                    "2",
                    "--adopted",
                    "4",
                    "--pivot",
                    "broadened query",
                ]
            )
            self.assertEqual(rc, 0)
            finished = json.loads(out)
            self.assertTrue(Path(finished["trace_path"]).is_file())
            self.assertEqual(finished["trace"]["agent"]["adopted"], 4)

            # Second finish preserves earlier topic/skipped while appending lesson.
            rc, out = _run_cli(["trace", "finish", "--lesson", "Prefer openalex for citations"], env_extra={"GATHER_TASK_ID": tid})
            self.assertEqual(rc, 0)
            updated = json.loads(out)["trace"]
            self.assertEqual(updated["topic"], "My research")
            self.assertEqual(updated["agent"]["skipped"], {"douyin": "pure-EN paper"})
            self.assertEqual(updated["agent"]["lesson"], "Prefer openalex for citations")

            rc, out = _run_cli(["trace", "show", tid])
            self.assertEqual(rc, 0)
            shown = json.loads(out)
            self.assertTrue(shown["saved"])
            self.assertEqual(shown["trace"]["feedback"], ["[x] good: high signal"])

            rc, out = _run_cli(["trace", "list", "--format", "md"])
            self.assertEqual(rc, 0)
            self.assertIn(tid, out)
            self.assertIn("Prefer openalex for citations", out)

    def test_trace_caps_large_queries_and_issues(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td)
            runs_p = data_dir / "runs.jsonl"
            fb_p = data_dir / "feedback.jsonl"
            for i in range(30):
                append_run(
                    runs_p,
                    {
                        "run_id": f"r{i}",
                        "task_id": "t-big",
                        "mode": "search",
                        "channel": "x",
                        "target": f"query-{i}",
                        "ok": False,
                        "status": "failed",
                        "error": {"code": "TIMEOUT"},
                        "attempts": [{"adapter": "opencli", "status": "failed", "error_code": "TIMEOUT", "duration_ms": 10}],
                        "ts": time.time(),
                    },
                )
            trace = build_task_trace("t-big", runs_p, fb_p)
            self.assertEqual(len(trace["queries"]), 25)
            self.assertEqual(trace["queries_truncated"], 5)
            self.assertEqual(len(trace["issues"]), 20)
            self.assertEqual(trace["issues_truncated"], 10)


if __name__ == "__main__":
    unittest.main()
