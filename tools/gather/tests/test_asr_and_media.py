"""Unit tests for ASR transcription, Douyin/XHS/X audio extraction, and CLI flags."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

WORKSPACE_ROOT = Path(__file__).resolve().parents[3]
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))

from tools.gather import asr as asr_mod
from tools.gather.adapters import ytdlp_adapter
from tools.gather.adapters.base import AdapterResult, ErrorCode
from tools.gather.guard import RateGuard
from tools.gather.router import GatherRouter


def _fake_ffmpeg_runner(chunk_count: int = 1, duration_s: float = 120.0):
    def _runner(cmd, **kwargs):
        exe = Path(cmd[0]).name
        if "ffprobe" in exe:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{duration_s}\n", stderr="")
        if "ffmpeg" in exe:
            pattern = Path(cmd[-1])
            for idx in range(chunk_count):
                out = pattern.parent / f"chunk_{idx:04d}.mp3"
                out.write_bytes(f"FAKE_MP3_{idx}".encode("ascii"))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    return _runner


class TestMediaUrlAndHeaders(unittest.TestCase):
    def test_xhs_search_result_rewritten_preserving_query(self) -> None:
        raw = "https://www.xiaohongshu.com/search_result/6af2af4b000000002a00df55?xsec_token=ABC123=&xsec_source=pc"
        got = ytdlp_adapter.normalize_media_url(raw, "xiaohongshu")
        self.assertEqual(
            got,
            "https://www.xiaohongshu.com/explore/6af2af4b000000002a00df55?xsec_token=ABC123=&xsec_source=pc",
        )
        # Non-XHS untouched
        yt = "https://www.youtube.com/search_result/abc"
        self.assertEqual(ytdlp_adapter.normalize_media_url(yt, "youtube"), yt)

    def test_ytdlp_adds_douyin_referer_and_direct_media_flags(self) -> None:
        captured: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            captured.append(list(cmd))
            out_idx = cmd.index("-o") + 1
            out_tmpl = Path(cmd[out_idx])
            (out_tmpl.parent / "7713452897157139775.m4a").write_bytes(b"M4A")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            audio_dir = Path(tmp) / "audio"
            res = ytdlp_adapter.fetch(
                "https://v26-web.douyinvod.com/abc/video/?mime_type=video_mp4",
                {"binary": "yt-dlp", "timeout_sec": 30},
                channel="web",
                audio=True,
                audio_dir=audio_dir,
                direct_media=True,
                output_stem="7713452897157139775",
                runner=fake_run,
                which=lambda b: f"/usr/bin/{b}",
            )
            self.assertTrue(res.ok, res.error_message)
            self.assertTrue(Path(res.meta["audio_path"]).name == "7713452897157139775.m4a")
            cmd = captured[0]
            self.assertIn("Referer:https://www.douyin.com/", cmd)
            self.assertNotIn("--write-info-json", cmd)
            self.assertNotIn("--cookies", cmd)

    def test_ytdlp_audio_only_skips_subs_and_metadata_but_keeps_cookies(self) -> None:
        captured: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            captured.append(list(cmd))
            out_idx = cmd.index("-o") + 1
            out_tmpl = Path(cmd[out_idx])
            (out_tmpl.parent / "vid42.m4a").write_bytes(b"M4A_ONLY")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            cookies = Path(tmp) / "yt_cookies.txt"
            cookies.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
            audio_dir = Path(tmp) / "audio"
            res = ytdlp_adapter.fetch(
                "https://www.youtube.com/watch?v=vid42",
                {"binary": "yt-dlp", "timeout_sec": 30, "youtube_cookies": str(cookies)},
                channel="youtube",
                include_comments=True,
                audio=True,
                audio_only=True,
                audio_dir=audio_dir,
                runner=fake_run,
                which=lambda b: f"/usr/bin/{b}",
            )
            self.assertTrue(res.ok, res.error_message)
            cmd = captured[0]
            self.assertIn("-x", cmd)
            self.assertIn("--cookies", cmd)
            self.assertNotIn("--write-subs", cmd)
            self.assertNotIn("--write-auto-subs", cmd)
            self.assertNotIn("--write-info-json", cmd)
            self.assertNotIn("--write-comments", cmd)
            self.assertTrue(Path(res.meta["audio_path"]).is_file())


class TestMarkdownHelpers(unittest.TestCase):
    def test_extract_douyin_play_url(self) -> None:
        md = (
            "# OpenCLI douyin detail\n\n"
            "1. **Demo**\n"
            "   - aweme_id: 7713452897157139775\n"
            "   - play_url: https://v26-web.douyinvod.com/foo/?a=1&b=2\n"
        )
        url, aid = asr_mod.extract_douyin_play_url(md)
        self.assertEqual(url, "https://v26-web.douyinvod.com/foo/?a=1&b=2")
        self.assertEqual(aid, "7713452897157139775")
        self.assertEqual(asr_mod.extract_douyin_play_url("# Image post\n- images: [a]"), (None, None))

    def test_has_real_transcript_and_inject(self) -> None:
        empty_md = "# Title\n\n- URL: https://x.test\n\n## Transcript\n\n_No subtitles available._\n\n## Top Comments\n\n1. hi"
        self.assertFalse(asr_mod.has_real_transcript(empty_md))
        injected = asr_mod.inject_transcript(
            empty_md,
            text="你好 Claude Code。",
            audio_path="/tmp/a.m4a",
            model="qwen-audio-3.1-asr-flash",
        )
        self.assertIn("- Audio: /tmp/a.m4a", injected)
        self.assertIn("## Transcript (ASR: qwen-audio-3.1-asr-flash)", injected)
        self.assertIn("你好 Claude Code。", injected)
        self.assertNotIn("_No subtitles available._", injected)
        self.assertIn("## Top Comments\n\n1. hi", injected)
        self.assertTrue(asr_mod.has_real_transcript(injected))

        no_sp = asr_mod.inject_transcript("# Note\n\nBody text", text="", status="no_speech")
        self.assertIn("_No speech detected._", no_sp)
        self.assertFalse(asr_mod.has_real_transcript(no_sp))

        cleaned = asr_mod.mark_audio_cleaned(injected, "/tmp/a.m4a")
        self.assertIn("- Audio: (cleaned: a.m4a)", cleaned)
        self.assertNotIn("/tmp/a.m4a", cleaned)


class TestSilenceAwareChunking(unittest.TestCase):
    def test_parse_silencedetect_and_compute_split_points(self) -> None:
        stderr = (
            "[silencedetect @ 0x1] silence_start: 120.0\n"
            "[silencedetect @ 0x1] silence_end: 121.0 | silence_duration: 1.0\n"
            "[silencedetect @ 0x1] silence_start: 219.6\n"
            "[silencedetect @ 0x1] silence_end: 220.6 | silence_duration: 1.0\n"
            "[silencedetect @ 0x1] silence_start: 237.8\n"
            "[silencedetect @ 0x1] silence_end: 238.15 | silence_duration: 0.35\n"
            "[silencedetect @ 0x1] silence_end: 451.0 | silence_duration: 0.8\n"
        )
        silences = asr_mod.parse_silencedetect_stderr(stderr)
        self.assertEqual(len(silences), 4)
        self.assertAlmostEqual(silences[3][0], 450.2, places=3)
        self.assertAlmostEqual(silences[3][1], 451.0, places=3)

        # Prefers stronger 1.0s pause at midpoint 220.1s over tiny 0.35s gap at 237.975s,
        # and next window [220.1+195, 220.1+240] = [415.1, 460.1] selects midpoint 450.6s.
        splits = asr_mod.compute_silence_split_points(520.0, silences, chunk_sec=240)
        self.assertEqual(splits, [220.1, 450.6])
        self.assertLessEqual(splits[0], 240.0)
        self.assertLessEqual(splits[1] - splits[0], 240.0)
        self.assertLessEqual(520.0 - splits[1], 240.0)

        # Fits in single chunk -> empty
        self.assertEqual(asr_mod.compute_silence_split_points(180.0, silences, chunk_sec=240), [])
        # No silence inside candidate window -> empty (signals fixed fallback)
        self.assertEqual(
            asr_mod.compute_silence_split_points(300.0, [(10.0, 12.0)], chunk_sec=240),
            [],
        )

    def test_split_to_mp3_chunks_uses_segment_times_and_falls_back_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "long.m4a"
            src.write_bytes(b"RAW")
            out_dir = Path(tmp) / "chunks1"
            out_dir.mkdir()
            seen_cmds: list[list[str]] = []

            def silence_runner(cmd, **kwargs):
                seen_cmds.append(list(cmd))
                if "null" in cmd:
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout="",
                        stderr=(
                            "[silencedetect @ 0x1] silence_start: 224.5\n"
                            "[silencedetect @ 0x1] silence_end: 225.5 | silence_duration: 1.0\n"
                        ),
                    )
                pattern = Path(cmd[-1])
                for idx in range(2):
                    (pattern.parent / f"chunk_{idx:04d}.mp3").write_bytes(b"MP3")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            chunks = asr_mod.split_to_mp3_chunks(
                src,
                out_dir,
                chunk_sec=240,
                duration_s=330.0,
                runner=silence_runner,
                which=lambda b: f"/usr/bin/{b}",
            )
            self.assertEqual(len(chunks), 2)
            self.assertEqual(len(seen_cmds), 2)
            self.assertIn("-segment_times", seen_cmds[1])
            self.assertEqual(seen_cmds[1][seen_cmds[1].index("-segment_times") + 1], "225.000")
            self.assertFalse((out_dir / "_silence_probe").exists())

            # When silencedetect fails (rc=1), falls back smoothly to fixed -segment_time.
            out_dir2 = Path(tmp) / "chunks2"
            out_dir2.mkdir()
            fallback_cmds: list[list[str]] = []

            def fail_probe_runner(cmd, **kwargs):
                fallback_cmds.append(list(cmd))
                if "null" in cmd:
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="filter err")
                pattern = Path(cmd[-1])
                (pattern.parent / "chunk_0000.mp3").write_bytes(b"MP3")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            chunks2 = asr_mod.split_to_mp3_chunks(
                src,
                out_dir2,
                chunk_sec=240,
                duration_s=330.0,
                runner=fail_probe_runner,
                which=lambda b: f"/usr/bin/{b}",
            )
            self.assertEqual(len(chunks2), 1)
            self.assertIn("-segment_time", fallback_cmds[1])
            self.assertNotIn("-segment_times", fallback_cmds[1])

            # Short audio <= chunk_sec skips silencedetect altogether (single ffmpeg call).
            out_dir3 = Path(tmp) / "chunks3"
            out_dir3.mkdir()
            short_cmds: list[list[str]] = []

            def short_runner(cmd, **kwargs):
                short_cmds.append(list(cmd))
                pattern = Path(cmd[-1])
                (pattern.parent / "chunk_0000.mp3").write_bytes(b"MP3")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            asr_mod.split_to_mp3_chunks(
                src,
                out_dir3,
                chunk_sec=240,
                duration_s=120.0,
                runner=short_runner,
                which=lambda b: f"/usr/bin/{b}",
            )
            self.assertEqual(len(short_cmds), 1)
            self.assertIn("-segment_time", short_cmds[0])


class TestASRProviders(unittest.TestCase):
    def test_qwen_multichunk_cost_and_silent_tolerance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "demo.m4a"
            src.write_bytes(b"RAW")

            def fake_http(url, payload, headers, timeout):
                audio_uri = payload["input"]["messages"][0]["content"][0]["audio"]
                raw = audio_uri.split(",", 1)[1]
                import base64
                tag = base64.b64decode(raw).decode("ascii")
                if tag == "FAKE_MP3_1":
                    raise asr_mod.ASRError(
                        'HTTP 400: {"code":"CLIENT_ERROR","message":"ASR_RESPONSE_HAVE_NO_WORDS"}',
                        code="HTTP_ERROR",
                        http_code=400,
                    )
                return {
                    "output": {"output": {"sentence": {"text": f"text-{tag}"}}},
                    "usage": {"input_tokens": 1000, "output_tokens": 200},
                }

            with mock.patch.dict(os.environ, {"DASHSCOPE_API_KEY": "sk-test"}, clear=False):
                res = asr_mod.transcribe_file(
                    src,
                    provider="qwen",
                    runner=_fake_ffmpeg_runner(chunk_count=3, duration_s=500.0),
                    which=lambda b: f"/usr/bin/{b}",
                    http_json=fake_http,
                )
            self.assertTrue(res.ok, res.error)
            self.assertEqual(res.status, "ok")
            self.assertEqual(res.chunks, 3)
            self.assertEqual(res.text, "text-FAKE_MP3_0\n\n[part 2 of 3: no speech recognised]\n\ntext-FAKE_MP3_2")
            self.assertEqual(res.input_tokens, 2000)
            self.assertEqual(res.output_tokens, 400)
            expected_cny = (2000 / 1e6) * 0.8 + (400 / 1e6) * 2.7
            self.assertAlmostEqual(res.cost_cny, expected_cny, places=7)

    def test_qwen_all_silent_returns_no_speech(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "silent.m4a"
            src.write_bytes(b"RAW")

            def fake_http(url, payload, headers, timeout):
                raise asr_mod.ASRError("HTTP 400: ASR_RESPONSE_HAVE_NO_WORDS", http_code=400)

            with mock.patch.dict(os.environ, {"DASHSCOPE_API_KEY": "sk-test"}, clear=False):
                res = asr_mod.transcribe_file(
                    src,
                    provider="qwen",
                    runner=_fake_ffmpeg_runner(chunk_count=1, duration_s=30.0),
                    which=lambda b: f"/usr/bin/{b}",
                    http_json=fake_http,
                )
            self.assertTrue(res.ok)
            self.assertEqual(res.status, "no_speech")
            self.assertEqual(res.text, "")

    def test_scribe_diarize_and_cost(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "talk.m4a"
            src.write_bytes(b"RAW")

            def fake_mp(url, fields, file_path, headers, timeout):
                self.assertEqual(fields["model_id"], "scribe_v3")
                self.assertEqual(fields["diarize"], "true")
                return {
                    "text": "Hi Bob",
                    "words": [
                        {"text": "Hi ", "speaker_id": "speaker_0"},
                        {"text": "Bob", "speaker_id": "speaker_1"},
                    ],
                }

            with mock.patch.dict(os.environ, {"ELEVENLABS_API_KEY": "el-test"}, clear=False):
                res = asr_mod.transcribe_file(
                    src,
                    provider="scribe",
                    diarize=True,
                    runner=_fake_ffmpeg_runner(chunk_count=1, duration_s=1800.0),
                    which=lambda b: f"/usr/bin/{b}",
                    http_multipart=fake_mp,
                )
            self.assertTrue(res.ok)
            self.assertEqual(res.text, "[speaker_0] Hi\n[speaker_1] Bob")
            self.assertAlmostEqual(res.cost_usd, 0.10, places=5)

    def test_gemini_attaches_vocab_and_cleans_up_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "ai.m4a"
            src.write_bytes(b"RAW")
            deleted: list[str] = []
            seen_payloads: list[dict] = []

            def fake_http(url, payload, headers, timeout):
                seen_payloads.append(payload)
                return {
                    "steps": [{"content": [{"text": "Claude Code with MyCustomTerm"}]}],
                    "usage": {"total_input_tokens": 1500, "total_output_tokens": 200},
                }

            with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "gm-test"}, clear=False):
                res = asr_mod.transcribe_file(
                    src,
                    provider="gemini",
                    title_terms=["MyCustomTerm"],
                    runner=_fake_ffmpeg_runner(chunk_count=1, duration_s=60.0),
                    which=lambda b: f"/usr/bin/{b}",
                    http_json=fake_http,
                    gemini_upload=lambda c, k, t: ("https://files/abc", "files/abc"),
                    gemini_delete=lambda n, k: deleted.append(n),
                )
            self.assertTrue(res.ok)
            self.assertEqual(deleted, ["files/abc"])
            vocab = seen_payloads[0]["generation_config"]["transcription_config"]["custom_vocabulary"]
            self.assertIn("MyCustomTerm", vocab)
            self.assertIn("Harness", vocab)

            # With diarize=True, custom_vocabulary must NOT be sent.
            with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "gm-test"}, clear=False):
                asr_mod.transcribe_file(
                    src,
                    provider="gemini",
                    diarize=True,
                    runner=_fake_ffmpeg_runner(chunk_count=1, duration_s=60.0),
                    which=lambda b: f"/usr/bin/{b}",
                    http_json=fake_http,
                    gemini_upload=lambda c, k, t: ("https://files/def", "files/def"),
                    gemini_delete=lambda n, k: deleted.append(n),
                )
            tc = seen_payloads[1]["generation_config"]["transcription_config"]
            self.assertNotIn("custom_vocabulary", tc)
            self.assertEqual(tc["mode"]["diarization_mode"], "speaker")

    def test_qwen_retries_transient_network_and_ssl_errors(self) -> None:
        import ssl

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "retry.m4a"
            src.write_bytes(b"RAW")
            calls = {"n": 0}

            def flaky_http(url, payload, headers, timeout):
                calls["n"] += 1
                if calls["n"] < 3:
                    raise asr_mod.ASRError("Network error: TLS_ALERT_BAD_RECORD_MAC", code="NETWORK_ERROR")
                return {
                    "output": {"output": {"sentence": {"text": "recovered after ssl jitter"}}},
                    "usage": {"input_tokens": 100, "output_tokens": 20},
                }

            with (
                mock.patch.dict(os.environ, {"DASHSCOPE_API_KEY": "sk-test"}, clear=False),
                mock.patch("tools.gather.asr.time.sleep", return_value=None),
            ):
                res = asr_mod.transcribe_file(
                    src,
                    provider="qwen",
                    runner=_fake_ffmpeg_runner(chunk_count=1, duration_s=30.0),
                    which=lambda b: f"/usr/bin/{b}",
                    http_json=flaky_http,
                )
            self.assertTrue(res.ok, res.error)
            self.assertEqual(calls["n"], 3)
            self.assertEqual(res.text, "recovered after ssl jitter")

            with mock.patch("urllib.request.urlopen", side_effect=ssl.SSLError("TLS_ALERT_BAD_RECORD_MAC")):
                with self.assertRaises(asr_mod.ASRError) as ctx:
                    asr_mod._default_http_json("https://example.test", {}, {})
            self.assertEqual(ctx.exception.code, "NETWORK_ERROR")

    def test_missing_api_key_returns_clean_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "a.m4a"
            src.write_bytes(b"RAW")
            env = {k: v for k, v in os.environ.items() if k != "DASHSCOPE_API_KEY"}
            with mock.patch.dict(os.environ, env, clear=True):
                res = asr_mod.transcribe_file(src, provider="qwen")
            self.assertFalse(res.ok)
            self.assertEqual(res.status, "failed")
            self.assertIn("DASHSCOPE_API_KEY", res.error or "")


class TestRouterASRIntegration(unittest.TestCase):
    def _policy(self) -> dict:
        return {
            "channels": {
                "web": {"domains": [], "fetch_chain": ["opencli"]},
                "douyin": {"domains": ["douyin.com"], "fetch_chain": ["opencli"]},
                "xiaohongshu": {"domains": ["xiaohongshu.com"], "fetch_chain": ["opencli"]},
                "youtube": {"domains": ["youtube.com"], "fetch_chain": ["ytdlp"]},
            },
            "adapters": {"opencli": {}, "ytdlp": {}, "asr": {}},
            "presets": {"default": {"core": ["x", "github"], "optional": []}},
            "domain_overrides": {},
        }

    def test_douyin_companion_audio_and_asr_pipeline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            ytdlp_calls: list[dict] = []

            def fake_opencli(channel, url, cfg, **opts):
                return AdapterResult(
                    ok=True,
                    adapter="opencli",
                    error_code=ErrorCode.OK,
                    content=(
                        "# OpenCLI douyin detail\n\n"
                        "1. **Claude Code Agent 实战**\n"
                        "   - aweme_id: 999888\n"
                        "   - play_url: https://v26-web.douyinvod.com/stream/?x=1\n"
                    ),
                )

            def fake_ytdlp(channel, url, cfg, **opts):
                ytdlp_calls.append({"channel": channel, "url": url, **opts})
                ap = Path(opts["audio_dir"]) / "999888.m4a"
                ap.parent.mkdir(parents=True, exist_ok=True)
                ap.write_bytes(b"AUDIO")
                return AdapterResult(ok=True, adapter="ytdlp", content="", error_code=ErrorCode.OK, meta={"audio_path": str(ap)})

            def fake_transcribe(audio_path, **kwargs):
                return asr_mod.ASRResult(
                    ok=True,
                    provider="qwen",
                    model="qwen-audio-3.1-asr-flash",
                    status="ok",
                    text="这是一段 Claude Code 抖音实测转写。",
                    duration_s=60.0,
                    chunks=1,
                    latency_ms=1200,
                    cost_cny=0.00117,
                    cost_usd=0.000175,
                )

            router = GatherRouter(
                policy=self._policy(),
                guard=RateGuard(data_dir / "state.sqlite"),
                registry={"opencli": {"fetch": fake_opencli}, "ytdlp": {"fetch": fake_ytdlp}},
                data_dir=data_dir,
                transcribe_fn=fake_transcribe,
            )
            env = router.run_fetch("https://www.douyin.com/video/999888", asr="qwen")
            self.assertTrue(env["ok"])
            self.assertEqual(len(ytdlp_calls), 1)
            self.assertEqual(ytdlp_calls[0]["referer"], "https://www.douyin.com/")
            self.assertTrue(ytdlp_calls[0]["direct_media"])
            self.assertEqual(ytdlp_calls[0]["output_stem"], "999888")
            self.assertEqual(env["asr"]["status"], "ok")
            saved = Path(env["output_path"]).read_text(encoding="utf-8")
            self.assertIn("这是一段 Claude Code 抖音实测转写。", saved)
            self.assertIn("- Audio:", saved)
            run_rec = json.loads((data_dir / "runs.jsonl").read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual(run_rec["asr"]["provider"], "qwen")

    def test_xhs_image_post_gracefully_keeps_text_on_no_audio(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"

            def fake_opencli(channel, url, cfg, **opts):
                return AdapterResult(ok=True, adapter="opencli", content="# 图文笔记\n\n正文内容", error_code=ErrorCode.OK)

            def fake_ytdlp(channel, url, cfg, **opts):
                return AdapterResult(
                    ok=False, adapter="ytdlp", content="", error_code=ErrorCode.EXEC_ERROR, error_message="No video"
                )

            router = GatherRouter(
                policy=self._policy(),
                guard=RateGuard(data_dir / "state.sqlite"),
                registry={"opencli": {"fetch": fake_opencli}, "ytdlp": {"fetch": fake_ytdlp}},
                data_dir=data_dir,
            )
            env = router.run_fetch("https://www.xiaohongshu.com/search_result/abc?xsec_token=1", asr="qwen")
            self.assertTrue(env["ok"])
            self.assertTrue(env.get("degraded"))
            self.assertTrue(any("no_audio" in w for w in env.get("warnings", [])))
            self.assertEqual(env["asr"]["status"], "no_audio")
            self.assertIn("正文内容", Path(env["output_path"]).read_text(encoding="utf-8"))

    def test_skips_audio_download_and_asr_when_subtitles_exist_unless_forced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            calls = {"asr": 0}
            ytdlp_calls: list[dict] = []

            def fake_ytdlp(channel, url, cfg, **opts):
                ytdlp_calls.append(dict(opts))
                meta: dict = {}
                if opts.get("audio"):
                    ap = Path(opts["audio_dir"]) / "vid1.m4a"
                    ap.parent.mkdir(parents=True, exist_ok=True)
                    ap.write_bytes(b"AUDIO")
                    meta["audio_path"] = str(ap)
                return AdapterResult(
                    ok=True,
                    adapter="ytdlp",
                    content="# Video\n\n## Transcript\n\nExisting subtitle line.",
                    error_code=ErrorCode.OK,
                    meta=meta,
                )

            def fake_transcribe(audio_path, **kwargs):
                calls["asr"] += 1
                return asr_mod.ASRResult(
                    ok=True, provider="qwen", model="qwen-audio-3.1-asr-flash", status="ok", text="Forced ASR text."
                )

            router = GatherRouter(
                policy=self._policy(),
                guard=RateGuard(data_dir / "state.sqlite"),
                registry={"ytdlp": {"fetch": fake_ytdlp}},
                data_dir=data_dir,
                transcribe_fn=fake_transcribe,
            )
            # Plain --asr probes subtitles with audio=False and avoids downloading .m4a entirely.
            env1 = router.run_fetch("https://www.youtube.com/watch?v=vid1", asr="qwen")
            self.assertEqual(env1["asr"]["status"], "skipped_has_subtitles")
            self.assertEqual(calls["asr"], 0)
            self.assertEqual(len(ytdlp_calls), 1)
            self.assertFalse(ytdlp_calls[0]["audio"])
            self.assertNotIn("audio_path", env1)
            self.assertFalse((data_dir / "audio").exists())

            # --asr --force-asr downloads audio eagerly in one pass and runs ASR.
            ytdlp_calls.clear()
            env2 = router.run_fetch("https://www.youtube.com/watch?v=vid1", asr="qwen", force_asr=True)
            self.assertEqual(env2["asr"]["status"], "ok")
            self.assertEqual(calls["asr"], 1)
            self.assertEqual(len(ytdlp_calls), 1)
            self.assertTrue(ytdlp_calls[0]["audio"])
            self.assertIn("Forced ASR text.", Path(env2["output_path"]).read_text(encoding="utf-8"))

            # Explicit --audio --asr still downloads audio eagerly while skipping ASR on existing subs.
            ytdlp_calls.clear()
            env3 = router.run_fetch("https://www.youtube.com/watch?v=vid1", audio=True, asr="qwen")
            self.assertEqual(env3["asr"]["status"], "skipped_has_subtitles")
            self.assertEqual(len(ytdlp_calls), 1)
            self.assertTrue(ytdlp_calls[0]["audio"])
            self.assertTrue(Path(env3["audio_path"]).is_file())

    def test_two_phase_youtube_asr_and_cleanup_audio_on_success_vs_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            ytdlp_calls: list[dict] = []
            created_audio: list[Path] = []

            def fake_ytdlp(channel, url, cfg, **opts):
                ytdlp_calls.append(dict(opts))
                if opts.get("audio"):
                    ap = Path(opts["audio_dir"]) / "nosub.m4a"
                    ap.parent.mkdir(parents=True, exist_ok=True)
                    ap.write_bytes(b"AUDIO_BYTES")
                    created_audio.append(ap)
                    return AdapterResult(ok=True, adapter="ytdlp", content="", error_code=ErrorCode.OK, meta={"audio_path": str(ap)})
                return AdapterResult(
                    ok=True,
                    adapter="ytdlp",
                    content="# No Sub Video\n\n- URL: https://www.youtube.com/watch?v=nosub\n\n## Transcript\n\n_No subtitles available._",
                    error_code=ErrorCode.OK,
                )

            outcome = {"ok": True}

            def fake_transcribe(audio_path, **kwargs):
                if outcome["ok"]:
                    return asr_mod.ASRResult(
                        ok=True,
                        provider="qwen",
                        model="qwen-audio-3.1-asr-flash",
                        status="ok",
                        text="Lazy downloaded transcript.",
                        duration_s=45.0,
                        chunks=1,
                        cost_cny=0.001,
                    )
                return asr_mod.ASRResult(
                    ok=False,
                    provider="qwen",
                    model="qwen-audio-3.1-asr-flash",
                    status="failed",
                    error="TLS error",
                )

            router = GatherRouter(
                policy=self._policy(),
                guard=RateGuard(data_dir / "state.sqlite"),
                registry={"ytdlp": {"fetch": fake_ytdlp}},
                data_dir=data_dir,
                transcribe_fn=fake_transcribe,
            )
            env_ok = router.run_fetch(
                "https://www.youtube.com/watch?v=nosub",
                asr="qwen",
                cleanup_audio=True,
            )
            self.assertTrue(env_ok["ok"])
            self.assertEqual(len(ytdlp_calls), 2)
            self.assertFalse(ytdlp_calls[0]["audio"])
            self.assertTrue(ytdlp_calls[1]["audio"])
            self.assertTrue(ytdlp_calls[1].get("audio_only"))
            self.assertTrue(env_ok["asr"].get("audio_cleaned"))
            self.assertNotIn("audio_path", env_ok)
            self.assertFalse(created_audio[-1].exists())
            self.assertFalse(created_audio[-1].parent.exists())
            saved_md = Path(env_ok["output_path"]).read_text(encoding="utf-8")
            self.assertIn("Lazy downloaded transcript.", saved_md)
            self.assertIn("(cleaned: nosub.m4a)", saved_md)

            # On ASR failure, outer envelope reports ok=False (partial_asr_failed) while preserving
            # both fetched Markdown and downloaded audio for retry.
            outcome["ok"] = False
            env_fail = router.run_fetch(
                "https://www.youtube.com/watch?v=nosub",
                asr="qwen",
                cleanup_audio=True,
            )
            self.assertFalse(env_fail["ok"])
            self.assertTrue(env_fail.get("degraded"))
            self.assertEqual(env_fail["error"]["code"], "ASR_FAILED")
            self.assertTrue(Path(env_fail["output_path"]).is_file())
            self.assertEqual(env_fail["asr"]["status"], "failed")
            self.assertNotIn("audio_cleaned", env_fail["asr"])
            self.assertTrue(Path(env_fail["audio_path"]).is_file())

    def test_standalone_run_transcribe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            ext_audio = Path(tmp) / "clip.mp3"
            ext_audio.write_bytes(b"MP3")
            cached_audio = data_dir / "audio" / "2026-12-10" / "cached.m4a"
            cached_audio.parent.mkdir(parents=True, exist_ok=True)
            cached_audio.write_bytes(b"M4A")

            router = GatherRouter(
                policy=self._policy(),
                guard=RateGuard(data_dir / "state.sqlite"),
                registry={},
                data_dir=data_dir,
                transcribe_fn=lambda p, **kw: asr_mod.ASRResult(
                    ok=True, provider="qwen", model="qwen-audio-3.1-asr-flash", status="ok", text="Standalone ok", duration_s=12.0, chunks=1
                ),
            )
            env = router.run_transcribe(ext_audio, provider="qwen")
            self.assertTrue(env["ok"])
            self.assertEqual(env["mode"], "transcribe")
            self.assertTrue(ext_audio.is_file())
            self.assertIn("Standalone ok", Path(env["output_path"]).read_text(encoding="utf-8"))

            # External files outside data_dir/audio must NOT be deleted by --cleanup-audio.
            env_ext_clean = router.run_transcribe(ext_audio, provider="qwen", cleanup_audio=True)
            self.assertTrue(env_ext_clean["ok"])
            self.assertNotIn("audio_cleaned", env_ext_clean["asr"])
            self.assertTrue(ext_audio.is_file())
            self.assertTrue(any("external file" in w for w in env_ext_clean.get("warnings", [])))

            # Cached files inside data_dir/audio are deleted cleanly.
            env_clean = router.run_transcribe(cached_audio, provider="qwen", cleanup_audio=True)
            self.assertTrue(env_clean["ok"])
            self.assertTrue(env_clean["asr"].get("audio_cleaned"))
            self.assertNotIn("audio_path", env_clean)
            self.assertFalse(cached_audio.exists())
            self.assertIn("(cleaned: cached.m4a)", Path(env_clean["output_path"]).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
