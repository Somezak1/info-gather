from __future__ import annotations

import gc
import json
import os
import re
import tempfile
import threading
import unittest
import warnings
from datetime import datetime, timezone
from pathlib import Path

from tools.gather.guard import RateGuard
from tools.gather.storage import (
    build_envelope,
    make_run_id,
    prune_storage,
    slugify,
    write_output,
)
from tools.gather.telemetry import (
    append_feedback,
    append_run,
    format_review_md,
    summarize_review,
)


class TestRateGuard(unittest.TestCase):
    def test_concurrent_reserve_slot_serializes_with_barrier(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            guard = RateGuard(Path(tmpdir) / "nested" / "state.sqlite")
            barrier = threading.Barrier(2)
            results: list[float] = []
            errors: list[BaseException] = []
            lock = threading.Lock()

            def worker() -> None:
                try:
                    barrier.wait(timeout=5.0)
                    wait_sec = guard.reserve_slot(
                        "xiaohongshu",
                        min_interval=5.0,
                        max_interval=5.0,
                        now=1000.0,
                    )
                    with lock:
                        results.append(wait_sec)
                except BaseException as exc:  # pragma: no cover - failure capture
                    with lock:
                        errors.append(exc)

            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            t2.start()
            t1.join(timeout=10.0)
            t2.join(timeout=10.0)

            self.assertEqual(errors, [])
            self.assertEqual(sorted(results), [0.0, 5.0])

            # Third reservation after interval elapsed resets wait to 0.0, and
            # distinct channels maintain independent slots.
            self.assertEqual(
                guard.reserve_slot("xiaohongshu", 3.0, 3.0, now=1020.0), 0.0
            )
            self.assertEqual(guard.reserve_slot("x", 4.0, 4.0, now=1000.0), 0.0)

            # Custom rand_fn controls jitter and reserve_slot does not sleep.
            w1 = guard.reserve_slot(
                "zhihu", 2.0, 5.0, now=500.0, rand_fn=lambda lo, hi: (lo + hi) / 2
            )
            w2 = guard.reserve_slot(
                "zhihu", 2.0, 5.0, now=500.0, rand_fn=lambda lo, hi: lo
            )
            self.assertEqual(w1, 0.0)
            self.assertEqual(w2, 3.5)

            # Exception inside rand_fn rolls back transaction without corrupting slot.
            def failing_rand(_lo: float, _hi: float) -> float:
                raise RuntimeError("boom")

            with self.assertRaises(RuntimeError):
                guard.reserve_slot("weibo", 2.0, 5.0, now=600.0, rand_fn=failing_rand)
            self.assertEqual(guard.reserve_slot("weibo", 2.0, 2.0, now=600.0), 0.0)

    def test_cooldown_lifecycle_and_channel_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            guard = RateGuard(Path(tmpdir) / "state.sqlite")

            until_ts = guard.trip_cooldown(
                "xiaohongshu", cooldown_sec=1800, reason="RISK_CONTROL:300017", now=1000.0
            )
            self.assertEqual(until_ts, 2800.0)

            rem = guard.check_cooldown("xiaohongshu", now=1300.0)
            self.assertIsNotNone(rem)
            self.assertAlmostEqual(rem, 1500.0)
            self.assertIsNone(guard.check_cooldown("x", now=1300.0))

            status = guard.cooldown_status(now=1300.0)
            self.assertEqual(list(status.keys()), ["xiaohongshu"])
            self.assertEqual(status["xiaohongshu"]["until_ts"], 2800.0)
            self.assertAlmostEqual(status["xiaohongshu"]["remaining_sec"], 1500.0)
            self.assertEqual(status["xiaohongshu"]["reason"], "RISK_CONTROL:300017")
            self.assertEqual(status["xiaohongshu"]["tripped_at"], 1000.0)

            # Clear returns True when present, False when absent.
            self.assertTrue(guard.clear_cooldown("xiaohongshu"))
            self.assertFalse(guard.clear_cooldown("xiaohongshu"))
            self.assertIsNone(guard.check_cooldown("xiaohongshu", now=1300.0))
            self.assertEqual(guard.cooldown_status(now=1300.0), {})

            # Expiry cleans up row when now >= until_ts.
            guard.trip_cooldown("x", cooldown_sec=60, reason="RATE_LIMIT", now=2000.0)
            self.assertIsNone(guard.check_cooldown("x", now=2060.0))
            # Verify expired row was actually removed, not merely filtered.
            self.assertIsNone(guard.check_cooldown("x", now=2010.0))
            self.assertEqual(guard.cooldown_status(now=2010.0), {})

    def test_concurrency_lease_limits_reaps_dead_pid_and_times_out(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            guard = RateGuard(Path(tmpdir) / "state.sqlite")
            with guard.acquire_concurrency("headless_browser", max_slots=1, wait_timeout_sec=0.05):
                with self.assertRaises(TimeoutError):
                    with guard.acquire_concurrency(
                        "headless_browser",
                        max_slots=1,
                        wait_timeout_sec=0.05,
                        poll_sec=0.01,
                    ):
                        pass
            # Released cleanly after exit.
            with guard.acquire_concurrency("headless_browser", max_slots=1, wait_timeout_sec=0.05):
                # Reaps lease when pid_alive_fn reports holder process exited.
                with guard.acquire_concurrency(
                    "headless_browser",
                    max_slots=1,
                    wait_timeout_sec=0.05,
                    pid_alive_fn=lambda _pid: False,
                ):
                    pass

    def test_no_resource_warnings_from_sqlite_connections(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always", ResourceWarning)
                guard = RateGuard(Path(tmpdir) / "state.sqlite")
                guard.reserve_slot("x", 1.0, 2.0, now=100.0)
                guard.trip_cooldown("x", 60, "test", now=100.0)
                guard.check_cooldown("x", now=110.0)
                guard.cooldown_status(now=110.0)
                guard.clear_cooldown("x")
                with guard.acquire_concurrency("headless_browser", max_slots=1):
                    pass
                del guard
                gc.collect()

            resource_warnings = [
                w for w in caught if issubclass(w.category, ResourceWarning)
            ]
            self.assertEqual(resource_warnings, [])


class TestStorage(unittest.TestCase):
    def test_make_run_id_and_slugify_sanitization(self) -> None:
        fixed = datetime(2026, 12, 6, 14, 15, 16, tzinfo=timezone.utc)
        run_id = make_run_id(fixed)
        self.assertRegex(run_id, r"^20261206-141516-[0-9a-f]{4}$")

        self.assertEqual(slugify("你好世界！！！"), "item")
        self.assertEqual(slugify(""), "item")
        self.assertEqual(slugify("../../../etc/passwd"), "etc-passwd")
        self.assertEqual(slugify("Agent 沙盒 / v2!"), "agent-v2")
        long_slug = slugify("a-" + "b" * 60, max_len=10)
        self.assertLessEqual(len(long_slug), 10)
        self.assertFalse(long_slug.endswith("-"))

    def test_write_output_default_and_explicit_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            base = Path(tmpdir) / "outputs"
            run_id = "20261206-141516-ab12"
            out = write_output(
                base,
                channel="xiaohongshu",
                target="https://www.xiaohongshu.com/explore/123?x=你好",
                run_id=run_id,
                content="# Title\n\n正文内容",
            )
            self.assertTrue(out.exists())
            self.assertEqual(out.read_text(encoding="utf-8"), "# Title\n\n正文内容")
            self.assertEqual(out.parent.name, "2026-12-06")
            self.assertTrue(out.name.startswith("xiaohongshu-"))
            self.assertTrue(out.name.endswith("-ab12.md"))
            self.assertTrue(out.is_relative_to(base.resolve()))

            explicit = Path(tmpdir) / "custom" / "dir" / "note.md"
            out_explicit = write_output(
                base,
                channel="web",
                target="https://example.com",
                run_id=run_id,
                content="custom body",
                explicit_path=explicit,
            )
            self.assertEqual(out_explicit, explicit.resolve())
            self.assertEqual(out_explicit.read_text(encoding="utf-8"), "custom body")

    def test_build_envelope_caps_preview_at_400_and_preserves_full_chars(self) -> None:
        content = "x" * 1200
        out_path = Path("/tmp/example/2026-12-06/web-example-ab12.md")
        attempts = [{"adapter": "http_basic", "status": "ok", "duration_ms": 42}]
        env = build_envelope(
            ok=True,
            run_id="20261206-141516-ab12",
            mode="fetch",
            channel="web",
            target="https://example.com",
            adapter_used="http_basic",
            attempts=attempts,
            output_path=out_path,
            content=content,
            action_required=None,
            error=None,
        )

        expected_keys = {
            "ok",
            "run_id",
            "mode",
            "channel",
            "target",
            "adapter_used",
            "attempts",
            "output_path",
            "chars",
            "preview",
            "action_required",
            "error",
        }
        self.assertEqual(set(env.keys()), expected_keys)
        self.assertEqual(env["chars"], 1200)
        self.assertEqual(len(env["preview"]), 400)
        self.assertEqual(env["output_path"], str(out_path))
        # Ensure JSON serializable.
        parsed = json.loads(json.dumps(env, ensure_ascii=False))
        self.assertEqual(parsed["chars"], 1200)

        env_none = build_envelope(
            ok=False,
            run_id="20261206-141516-ab12",
            mode="fetch",
            channel="x",
            target="https://x.com/foo",
            adapter_used=None,
            attempts=[],
            output_path=None,
            content="",
            action_required="COOLDOWN_ACTIVE",
            error={"code": "RISK_CONTROL", "message": "cooled down"},
        )
        self.assertIsNone(env_none["output_path"])
        self.assertEqual(env_none["chars"], 0)
        self.assertEqual(env_none["preview"], "")
        self.assertEqual(env_none["action_required"], "COOLDOWN_ACTIVE")

    def test_build_envelope_optional_audio_path(self) -> None:
        env_with_audio = build_envelope(
            ok=True,
            run_id="20261206-141516-ab12",
            mode="fetch",
            channel="youtube",
            target="https://youtu.be/vid9",
            adapter_used="ytdlp",
            attempts=[{"adapter": "ytdlp", "status": "ok", "duration_ms": 100}],
            output_path=Path("/tmp/out/vid9.md"),
            content="# Video",
            audio_path="/tmp/data/audio/2026-12-06/vid9.m4a",
        )
        self.assertEqual(
            env_with_audio["audio_path"], "/tmp/data/audio/2026-12-06/vid9.m4a"
        )
        self.assertEqual(env_with_audio["output_path"], "/tmp/out/vid9.md")

    def test_prune_storage_filters_age_scope_dry_run_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "gather"
            old_audio = data_dir / "audio" / "2026-11-01" / "old.m4a"
            new_audio = data_dir / "audio" / "2026-12-07" / "new.m4a"
            old_out = data_dir / "out" / "2026-11-01" / "old.md"
            outside = Path(tmpdir) / "outside.m4a"
            for f, payload in (
                (old_audio, b"A" * 100),
                (new_audio, b"B" * 50),
                (old_out, b"C" * 30),
                (outside, b"Z" * 10),
            ):
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(payload)
            link_path = data_dir / "audio" / "2026-11-01" / "link.m4a"
            link_path.symlink_to(outside)

            now = 2_000_000.0
            os.utime(old_audio, (now - 10 * 86400, now - 10 * 86400))
            os.utime(old_out, (now - 10 * 86400, now - 10 * 86400))
            os.utime(new_audio, (now - 1 * 86400, now - 1 * 86400))

            dry = prune_storage(data_dir, days=7, scope="audio", dry_run=True, now=now)
            self.assertEqual(dry["deleted_files"], 1)
            self.assertEqual(dry["kept_files"], 1)
            self.assertEqual(dry["freed_bytes"], 100)
            self.assertTrue(old_audio.is_file())

            real = prune_storage(data_dir, days=7, scope="audio", dry_run=False, now=now)
            self.assertEqual(real["deleted_files"], 1)
            self.assertEqual(real["kept_files"], 1)
            self.assertFalse(old_audio.exists())
            self.assertTrue(new_audio.is_file())
            self.assertTrue(old_out.is_file())
            self.assertTrue(outside.is_file())
            self.assertTrue(link_path.is_symlink())

            link_path.unlink()
            all_zero = prune_storage(data_dir, days=0, scope="all", dry_run=False, now=now)
            self.assertEqual(all_zero["deleted_files"], 2)
            self.assertEqual(all_zero["freed_bytes"], 80)
            self.assertFalse(new_audio.exists())
            self.assertFalse(old_out.exists())
            self.assertTrue((data_dir / "audio").is_dir())
            self.assertTrue((data_dir / "out").is_dir())
            self.assertGreaterEqual(all_zero["removed_dirs"], 2)

            with self.assertRaises(ValueError):
                prune_storage(data_dir, days=-1)
            with self.assertRaises(ValueError):
                prune_storage(data_dir, scope="invalid")


class TestTelemetry(unittest.TestCase):
    def test_summarize_review_handles_missing_and_empty_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            runs_path = Path(tmpdir) / "runs.jsonl"
            feedback_path = Path(tmpdir) / "feedback.jsonl"

            missing_summary = summarize_review(
                runs_path, feedback_path, days=14, now=10_000_000.0
            )
            self.assertEqual(missing_summary["days"], 14)
            self.assertEqual(missing_summary["total_runs"], 0)
            self.assertEqual(missing_summary["stats"], [])
            self.assertEqual(missing_summary["feedback"], [])

            runs_path.write_text("\n   \n", encoding="utf-8")
            feedback_path.write_text("\n", encoding="utf-8")
            empty_summary = summarize_review(
                runs_path, feedback_path, days=14, now=10_000_000.0
            )
            self.assertEqual(empty_summary["total_runs"], 0)
            self.assertEqual(empty_summary["stats"], [])

    def test_append_adds_ts_without_mutating_and_preserves_utf8(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            runs_path = Path(tmpdir) / "runs.jsonl"
            feedback_path = Path(tmpdir) / "feedback.jsonl"

            run_rec = {"run_id": "run-auto", "channel": "web", "attempts": []}
            fb_rec = {"channel": "web", "rating": "good", "note": "自动时间戳"}
            append_run(runs_path, run_rec)
            append_feedback(feedback_path, fb_rec)

            self.assertNotIn("ts", run_rec)
            self.assertNotIn("ts", fb_rec)

            run_lines = runs_path.read_text(encoding="utf-8").splitlines()
            fb_lines = feedback_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(run_lines), 1)
            self.assertEqual(len(fb_lines), 1)
            self.assertIn("自动时间戳", fb_lines[0])

            parsed_run = json.loads(run_lines[0])
            parsed_fb = json.loads(fb_lines[0])
            self.assertIsInstance(parsed_run["ts"], float)
            self.assertIsInstance(parsed_fb["ts"], float)

    def test_append_summarize_and_format_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            runs_path = Path(tmpdir) / "telemetry" / "runs.jsonl"
            feedback_path = Path(tmpdir) / "telemetry" / "feedback.jsonl"
            now = 2_000_000.0
            old_ts = now - 20 * 86400  # Outside 14-day window
            in_ts = now - 2 * 86400    # Inside 14-day window

            # Out-of-window record should be ignored
            append_run(
                runs_path,
                {
                    "run_id": "old-1",
                    "channel": "xiaohongshu",
                    "ts": old_ts,
                    "attempts": [
                        {"adapter": "opencli", "status": "ok", "duration_ms": 999}
                    ],
                },
            )
            # Run 1: opencli OK + douyin_dl NOT_INSTALLED skipped
            append_run(
                runs_path,
                {
                    "run_id": "run-1",
                    "channel": "xiaohongshu",
                    "ts": in_ts,
                    "attempts": [
                        {
                            "adapter": "douyin_dl",
                            "status": "error",
                            "error_code": "NOT_INSTALLED",
                            "duration_ms": 2,
                        },
                        {
                            "adapter": "opencli",
                            "status": "ok",
                            "duration_ms": 400,
                        },
                    ],
                },
            )
            # Run 2: opencli RISK_CONTROL
            append_run(
                runs_path,
                {
                    "run_id": "run-2",
                    "channel": "xiaohongshu",
                    "ts": in_ts + 100,
                    "attempts": [
                        {
                            "adapter": "opencli",
                            "status": "error",
                            "error_code": "RISK_CONTROL",
                            "duration_ms": 200,
                        }
                    ],
                },
            )
            # Run 3: opencli TIMEOUT
            append_run(
                runs_path,
                {
                    "run_id": "run-3",
                    "channel": "xiaohongshu",
                    "ts": in_ts + 200,
                    "attempts": [
                        {
                            "adapter": "opencli",
                            "status": "error",
                            "error_code": "TIMEOUT",
                            "duration_ms": 600,
                        }
                    ],
                },
            )

            # Run 4: mixed NOT_INSTALLED + OK on same (channel, adapter)
            # proves NOT_INSTALLED is excluded from success_rate denominator.
            append_run(
                runs_path,
                {
                    "run_id": "run-4",
                    "channel": "web",
                    "ts": in_ts + 300,
                    "attempts": [
                        {
                            "adapter": "scrapling_http",
                            "status": "skipped",
                            "error_code": "NOT_INSTALLED",
                            "duration_ms": 1,
                        }
                    ],
                },
            )
            append_run(
                runs_path,
                {
                    "run_id": "run-5",
                    "channel": "web",
                    "ts": in_ts + 400,
                    "attempts": [
                        {
                            "adapter": "scrapling_http",
                            "status": "ok",
                            "duration_ms": 250,
                        }
                    ],
                },
            )

            append_feedback(
                feedback_path,
                {
                    "run_id": "old-fb",
                    "channel": "xiaohongshu",
                    "adapter": "opencli",
                    "rating": "good",
                    "note": "too old",
                    "ts": old_ts,
                },
            )
            append_feedback(
                feedback_path,
                {
                    "run_id": "run-2",
                    "channel": "xiaohongshu",
                    "adapter": "opencli",
                    "rating": "blocked",
                    "note": "Hit 300017 security block 中文备注",
                    "ts": in_ts + 150,
                },
            )

            # Blank line resilience
            with runs_path.open("a", encoding="utf-8") as fh:
                fh.write("\n")

            summary = summarize_review(runs_path, feedback_path, days=14, now=now)
            self.assertEqual(summary["days"], 14)
            self.assertEqual(summary["total_runs"], 5)
            self.assertEqual(len(summary["feedback"]), 1)
            self.assertEqual(summary["feedback"][0]["run_id"], "run-2")
            self.assertEqual(
                summary["feedback"][0]["note"], "Hit 300017 security block 中文备注"
            )

            by_key = {
                (row["channel"], row["adapter"]): row for row in summary["stats"]
            }
            opencli_stat = by_key[("xiaohongshu", "opencli")]
            self.assertEqual(opencli_stat["total"], 3)
            self.assertEqual(opencli_stat["ok"], 1)
            self.assertEqual(opencli_stat["skipped_not_installed"], 0)
            self.assertEqual(opencli_stat["risk_blocked"], 1)
            self.assertEqual(opencli_stat["failed"], 1)
            self.assertAlmostEqual(opencli_stat["success_rate"], 1 / 3)
            self.assertAlmostEqual(opencli_stat["block_rate"], 1 / 3)
            self.assertAlmostEqual(opencli_stat["avg_duration_ms"], 400.0)
            self.assertEqual(
                opencli_stat["error_counts"],
                {"RISK_CONTROL": 1, "TIMEOUT": 1},
            )

            scrapling_stat = by_key[("web", "scrapling_http")]
            self.assertEqual(scrapling_stat["total"], 2)
            self.assertEqual(scrapling_stat["skipped_not_installed"], 1)
            self.assertEqual(scrapling_stat["ok"], 1)
            self.assertAlmostEqual(scrapling_stat["success_rate"], 1.0)
            self.assertAlmostEqual(scrapling_stat["avg_duration_ms"], 250.0)

            skipped_stat = by_key[("xiaohongshu", "douyin_dl")]
            self.assertEqual(skipped_stat["total"], 1)
            self.assertEqual(skipped_stat["skipped_not_installed"], 1)
            self.assertIsNone(skipped_stat["success_rate"])
            self.assertIsNone(skipped_stat["block_rate"])

            md = format_review_md(summary)
            self.assertIn("xiaohongshu", md)
            self.assertIn("opencli", md)
            self.assertIn("RISK_CONTROL", md)
            self.assertIn("Hit 300017 security block 中文备注", md)

    def test_summarize_review_skips_corrupt_and_non_dict_jsonl_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            runs_path = Path(tmpdir) / "runs.jsonl"
            feedback_path = Path(tmpdir) / "feedback.jsonl"
            now = 2_000_000.0
            in_ts = now - 3600.0

            line1 = json.dumps(
                {
                    "run_id": "run-ok-1",
                    "channel": "x",
                    "ts": in_ts,
                    "attempts": [{"adapter": "opencli", "status": "ok", "duration_ms": 100}],
                }
            )
            line2 = json.dumps(
                {
                    "run_id": "run-ok-2",
                    "channel": "x",
                    "ts": in_ts + 10,
                    "attempts": [
                        {
                            "adapter": "opencli",
                            "status": "error",
                            "error_code": "TIMEOUT",
                            "duration_ms": 300,
                        }
                    ],
                }
            )
            runs_path.write_text(
                f"{line1}\n{{\"ts\": 123\n{line2}\n",
                encoding="utf-8",
            )

            summary = summarize_review(runs_path, feedback_path, days=14, now=now)
            self.assertEqual(summary["total_runs"], 2)
            self.assertEqual(summary["corrupt_lines"], 1)
            self.assertEqual(len(summary["stats"]), 1)
            row = summary["stats"][0]
            self.assertEqual(row["channel"], "x")
            self.assertEqual(row["adapter"], "opencli")
            self.assertEqual(row["total"], 2)
            self.assertEqual(row["ok"], 1)
            self.assertEqual(row["failed"], 1)
            self.assertAlmostEqual(row["avg_duration_ms"], 200.0)

            md = format_review_md(summary)
            self.assertIn("corrupt", md.lower())

            # Non-dict JSON lines should also be skipped and counted cleanly.
            with runs_path.open("a", encoding="utf-8") as fh:
                fh.write("[1, 2, 3]\n")
            summary_with_list = summarize_review(runs_path, feedback_path, days=14, now=now)
            self.assertEqual(summary_with_list["total_runs"], 2)
            self.assertEqual(summary_with_list["corrupt_lines"], 2)
            self.assertEqual(summary_with_list["asr"]["runs"], 0)
            self.assertNotIn("## ASR Summary", format_review_md(summary_with_list))

    def test_summarize_review_aggregates_asr_cost_and_excludes_failed_duration(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            runs_path = Path(tmpdir) / "runs.jsonl"
            feedback_path = Path(tmpdir) / "feedback.jsonl"
            now = 2_000_000.0
            ts = now - 3600.0

            records = [
                {
                    "run_id": "r1",
                    "channel": "bilibili",
                    "ts": ts,
                    "attempts": [{"adapter": "ytdlp", "status": "ok", "duration_ms": 1000}],
                    "asr": {
                        "ok": True,
                        "provider": "qwen",
                        "model": "qwen-audio-3.1-asr-flash",
                        "status": "ok",
                        "duration_s": 300.0,
                        "chunks": 2,
                        "input_tokens": 4000,
                        "output_tokens": 1000,
                        "cost_cny": 0.0059,
                        "cost_usd": 0.000885,
                    },
                },
                {
                    # Failed attempt of the same file must NOT double-count duration_s.
                    "run_id": "r2",
                    "channel": "bilibili",
                    "ts": ts + 10,
                    "attempts": [{"adapter": "ytdlp", "status": "ok", "duration_ms": 900}],
                    "asr": {
                        "ok": False,
                        "provider": "qwen",
                        "model": "qwen-audio-3.1-asr-flash",
                        "status": "failed",
                        "duration_s": 300.0,
                        "chunks": 0,
                        "cost_cny": 0.0,
                        "cost_usd": 0.0,
                    },
                },
                {
                    "run_id": "r3",
                    "channel": "youtube",
                    "ts": ts + 20,
                    "attempts": [{"adapter": "ytdlp", "status": "ok", "duration_ms": 400}],
                    "asr": {
                        "ok": True,
                        "provider": "qwen",
                        "model": "qwen-audio-3.1-asr-flash",
                        "status": "skipped_has_subtitles",
                        "duration_s": 0.0,
                        "chunks": 0,
                        "cost_cny": 0.0,
                        "cost_usd": 0.0,
                    },
                },
                {
                    "run_id": "r4",
                    "channel": "xiaohongshu",
                    "ts": ts + 30,
                    "attempts": [{"adapter": "opencli", "status": "ok", "duration_ms": 500}],
                    "asr": {
                        "ok": False,
                        "provider": "qwen",
                        "model": "qwen-audio-3.1-asr-flash",
                        "status": "no_audio",
                        "duration_s": 0.0,
                        "chunks": 0,
                        "cost_cny": 0.0,
                        "cost_usd": 0.0,
                    },
                },
                {
                    "run_id": "r5",
                    "channel": "asr",
                    "ts": ts + 40,
                    "attempts": [{"adapter": "asr_scribe", "status": "ok", "duration_ms": 2000}],
                    "asr": {
                        "ok": True,
                        "provider": "scribe",
                        "model": "scribe_v3",
                        "status": "ok",
                        "duration_s": 600.0,
                        "chunks": 1,
                        "cost_cny": 0.22233,
                        "cost_usd": 0.033333,
                    },
                },
            ]
            for rec in records:
                append_run(runs_path, rec)

            summary = summarize_review(runs_path, feedback_path, days=14, now=now)
            asr = summary["asr"]
            self.assertEqual(asr["runs"], 5)
            self.assertEqual(asr["ok"], 2)
            self.assertEqual(asr["skipped"], 1)
            self.assertEqual(asr["no_audio"], 1)
            self.assertEqual(asr["failed"], 1)
            self.assertAlmostEqual(asr["duration_s"], 900.0, places=1)
            self.assertEqual(asr["chunks"], 3)
            self.assertEqual(asr["input_tokens"], 4000)
            self.assertEqual(asr["output_tokens"], 1000)
            self.assertAlmostEqual(asr["cost_cny"], 0.22823, places=5)
            self.assertEqual(len(asr["by_provider"]), 2)

            md = format_review_md(summary)
            self.assertIn("## ASR Summary", md)
            self.assertIn("qwen-audio-3.1-asr-flash", md)
            self.assertIn("scribe_v3", md)
            self.assertIn("**total**", md)
            self.assertIn("15.0 min (900.0s)", md)
            self.assertIn("¥0.22823", md)


if __name__ == "__main__":
    unittest.main()
