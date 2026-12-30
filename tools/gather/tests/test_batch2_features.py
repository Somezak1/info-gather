"""Unit tests for Batch-2 features: academic APIs, open media & rights, tiered video mode, and review insights."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools.gather import asr as asr_mod
from tools.gather import rights as rights_mod
from tools.gather.adapters import academic_api, open_media, ytdlp_adapter
from tools.gather.adapters.base import AdapterResult, ErrorCode
from tools.gather.guard import RateGuard
from tools.gather.router import GatherRouter
from tools.gather.storage import prune_storage
from tools.gather.telemetry import append_run, format_review_md, summarize_review


class _FakeStreamResp:
    def __init__(self, data: bytes, headers: dict[str, str] | None = None) -> None:
        self._buf = io.BytesIO(data)
        self.headers = headers or {"Content-Type": "image/png", "Content-Length": str(len(data))}

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> _FakeStreamResp:
        return self

    def __exit__(self, *args: object) -> None:
        self._buf.close()


class TestAcademicAdapters(unittest.TestCase):
    def test_arxiv_parse_fetch_and_search(self) -> None:
        self.assertEqual(academic_api.parse_arxiv_id("https://arxiv.org/abs/2610.22367v2"), "2610.22367v2")
        self.assertEqual(academic_api.parse_arxiv_id("https://arxiv.org/pdf/2610.22367.pdf"), "2610.22367")
        self.assertEqual(academic_api.parse_arxiv_id("https://ar5iv.labs.arxiv.org/html/2610.22367"), "2610.22367")
        self.assertEqual(academic_api.parse_arxiv_id("https://arxiv.org/abs/cs/0102003"), "cs/0102003")
        self.assertIsNone(academic_api.parse_arxiv_id("https://example.com/abs/2610.22367"))

        atom = b"""<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
          <entry>
            <id>http://arxiv.org/abs/2610.22367v1</id>
            <published>2026-10-20T00:00:00Z</published>
            <updated>2026-10-22T00:00:00Z</updated>
            <title>  Agentic  Sandboxes at Scale </title>
            <summary>We benchmark microVM and container sandboxes.</summary>
            <author><name>Alice Lin</name></author>
            <author><name>Bob Wu</name></author>
            <category term="cs.AI"/>
            <link rel="alternate" href="https://arxiv.org/abs/2610.22367v1"/>
            <link title="pdf" type="application/pdf" href="https://arxiv.org/pdf/2610.22367v1"/>
            <arxiv:doi>10.1000/test.doi</arxiv:doi>
          </entry>
        </feed>"""

        res_f = academic_api.fetch_arxiv(
            "https://arxiv.org/pdf/2610.22367.pdf",
            {},
            requester=lambda u, h, t: (200, {}, atom),
        )
        self.assertTrue(res_f.ok, res_f.error_message)
        self.assertIn("Agentic Sandboxes at Scale", res_f.content)
        self.assertIn("Alice Lin, Bob Wu", res_f.content)
        self.assertIn("10.1000/test.doi", res_f.content)
        self.assertIn("microVM and container sandboxes", res_f.content)

        res_s = academic_api.search_arxiv(
            "agent sandbox",
            5,
            {},
            requester=lambda u, h, t: (200, {}, atom),
        )
        self.assertTrue(res_s.ok)
        self.assertIn("2610.22367v1", res_s.content)

    def test_openalex_reconstruct_fetch_and_search(self) -> None:
        self.assertEqual(
            academic_api.reconstruct_abstract({"scale.": [2], "Fast": [0], "agents": [1]}),
            "Fast agents scale.",
        )
        work = {
            "id": "https://openalex.org/W4200001",
            "display_name": "Zero-Shot Video Editing",
            "publication_year": 2026,
            "publication_date": "2026-09-15",
            "cited_by_count": 42,
            "doi": "https://doi.org/10.1234/vid",
            "authorships": [{"author": {"display_name": "Jane Doe"}}],
            "primary_location": {
                "source": {"display_name": "NeurIPS"},
                "license": "cc-by",
                "landing_page_url": "https://papers.test/vid",
            },
            "open_access": {"oa_url": "https://arxiv.org/pdf/2609.00001"},
            "abstract_inverted_index": {"Automated": [0], "editing": [1]},
        }
        res_f = academic_api.fetch_openalex(
            "https://doi.org/10.1234/vid",
            {},
            requester=lambda u, h, t: (200, {}, json.dumps(work).encode("utf-8")),
        )
        self.assertTrue(res_f.ok, res_f.error_message)
        self.assertIn("42", res_f.content)
        self.assertIn("NeurIPS", res_f.content)
        self.assertIn("Automated editing", res_f.content)
        self.assertEqual(res_f.meta["license"], "cc-by")

        res_s = academic_api.search_openalex(
            "video editing",
            3,
            {},
            requester=lambda u, h, t: (200, {}, json.dumps({"results": [work]}).encode("utf-8")),
        )
        self.assertTrue(res_s.ok)
        self.assertIn("42 citations", res_s.content)


class TestRightsAndOpenMedia(unittest.TestCase):
    def test_rights_helpers_and_channel_defaults(self) -> None:
        self.assertTrue(rights_mod.is_private_creator_url("https://www.douyin.com/video/123"))
        self.assertTrue(rights_mod.is_private_creator_url("https://v26-web.douyinvod.com/abc.mp4"))
        self.assertFalse(rights_mod.is_private_creator_url("https://upload.wikimedia.org/a.jpg"))
        self.assertTrue(rights_mod.is_open_license("CC0 1.0"))
        self.assertTrue(rights_mod.is_open_license("CC BY 4.0"))
        self.assertFalse(rights_mod.is_open_license("CC BY-NC 4.0"))
        self.assertTrue(rights_mod.is_open_license("CC BY-NC 4.0", allow_noncommercial=True))
        self.assertFalse(rights_mod.is_open_license("All rights reserved"))
        self.assertEqual(rights_mod.infer_channel_rights("douyin")["usage_rights"], "reference_only")
        self.assertEqual(rights_mod.infer_channel_rights("github", "- License: MIT\n")["license"], "MIT")

    def test_wikimedia_filters_nonfree_and_restricted(self) -> None:
        payload = {
            "query": {
                "pages": {
                    "1": {
                        "index": 1,
                        "title": "File:NonFreeLogo.png",
                        "imageinfo": [
                            {
                                "url": "https://upload.wikimedia.org/nonfree.png",
                                "mime": "image/png",
                                "extmetadata": {
                                    "NonFree": {"value": "true"},
                                    "LicenseShortName": {"value": "Fair use"},
                                },
                            }
                        ],
                    },
                    "2": {
                        "index": 2,
                        "title": "File:LaunchPad.jpg",
                        "imageinfo": [
                            {
                                "url": "https://upload.wikimedia.org/launchpad.jpg",
                                "descriptionurl": "https://commons.wikimedia.org/wiki/File:LaunchPad.jpg",
                                "mime": "image/jpeg",
                                "width": 1920,
                                "height": 1080,
                                "extmetadata": {
                                    "LicenseShortName": {"value": "CC BY-SA 4.0"},
                                    "Artist": {"value": "<a href='#'>Photographer A</a>"},
                                    "ImageDescription": {"value": "Rocket on pad"},
                                },
                            }
                        ],
                    },
                }
            }
        }
        res = open_media.search_wikimedia(
            "rocket",
            5,
            {},
            media_type="image",
            requester=lambda u, h, t: (200, {}, payload),
        )
        self.assertTrue(res.ok, res.error_message)
        self.assertIn("LaunchPad.jpg", res.content)
        self.assertIn("Photographer A", res.content)
        self.assertNotIn("NonFreeLogo.png", res.content)
        self.assertEqual(res.meta["filtered_out"], 1)

    def test_nasa_internet_archive_and_pexels(self) -> None:
        nasa_payload = {
            "collection": {
                "items": [
                    {
                        "data": [{"nasa_id": "PIA123", "title": "Mars Rover", "media_type": "image", "center": "JPL"}],
                        "links": [{"href": "https://images-assets.nasa.gov/image/PIA123/orig.jpg"}],
                    }
                ]
            }
        }
        res_n = open_media.search_nasa("mars", 3, {}, requester=lambda u, h, t: (200, {}, nasa_payload))
        self.assertTrue(res_n.ok)
        self.assertIn("Mars Rover", res_n.content)

        ia_payload = {
            "response": {
                "docs": [
                    {
                        "identifier": "nc-clip",
                        "title": "NC Only Clip",
                        "mediatype": "movies",
                        "licenseurl": "https://creativecommons.org/licenses/by-nc/4.0/",
                    },
                    {
                        "identifier": "pd-clip",
                        "title": "Public Domain Newsreel",
                        "mediatype": "movies",
                        "licenseurl": "http://creativecommons.org/publicdomain/mark/1.0/",
                    },
                ]
            }
        }
        seen_ia_urls: list[str] = []

        def fake_ia(u, h, t):
            seen_ia_urls.append(u)
            return (200, {}, ia_payload)

        res_ia = open_media.search_internet_archive("newsreel", 5, {}, media_type="video", requester=fake_ia)
        self.assertTrue(res_ia.ok)
        self.assertIn("Public Domain Newsreel", res_ia.content)
        self.assertNotIn("NC Only Clip", res_ia.content)
        self.assertIn("licenseurl%3A%2Apublicdomain%2A", seen_ia_urls[0])
        self.assertNotIn("licenses%2Fby%2A", seen_ia_urls[0])

        clean_env = {k: v for k, v in os.environ.items() if k != "PEXELS_API_KEY"}
        with mock.patch.dict(os.environ, clean_env, clear=True):
            res_px_missing = open_media.search_pexels("city", 3, {})
        self.assertEqual(res_px_missing.error_code, ErrorCode.NOT_INSTALLED)

    def test_download_asset_copyright_gate_size_cap_and_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            policy = {
                "channels": {"web": {"domains": [], "fetch_chain": ["http_basic"]}},
                "adapters": {},
                "presets": {"default": {"core": ["x", "github", "douyin"], "optional": []}},
                "domain_overrides": {},
            }
            router = GatherRouter(policy, RateGuard(data_dir / "state.sqlite"), {}, data_dir)

            # 1. Private social creator blocked without --reference-only.
            r_priv = router.run_asset(
                "https://www.douyin.com/video/123.mp4",
                source="douyin",
                license_label="CC BY 4.0",
            )
            self.assertFalse(r_priv["ok"])
            self.assertEqual(r_priv["error"]["code"], "COPYRIGHT_BLOCKED")

            # 2. Unverified license blocked without --reference-only.
            r_unv = router.run_asset(
                "https://example.org/photo.png",
                source="blog",
                license_label="unknown",
            )
            self.assertFalse(r_unv["ok"])
            self.assertEqual(r_unv["error"]["code"], "COPYRIGHT_BLOCKED")

            # 3. Valid open-license download succeeds under media/reusable with sidecar .meta.json.
            r_ok = router.run_asset(
                "https://upload.wikimedia.org/wikipedia/commons/test.png",
                source="wikimedia",
                license_label="CC0 1.0",
                author="Public",
                source_page="https://commons.wikimedia.org/wiki/File:Test.png",
                opener=lambda req, timeout=60: _FakeStreamResp(b"PNGDATA123"),
            )
            self.assertTrue(r_ok["ok"], r_ok.get("error"))
            self.assertEqual(r_ok["bucket"], "reusable")
            asset_p = Path(r_ok["asset_path"])
            meta_p = Path(r_ok["meta_path"])
            self.assertTrue(asset_p.is_file())
            self.assertTrue(meta_p.is_file())
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
            self.assertEqual(meta["usage_rights"], "reusable_no_attribution")
            self.assertEqual(meta["license"], "CC0 1.0")

            # 4. --reference-only isolates private media under media/reference.
            r_ref = router.run_asset(
                "https://v26-web.douyinvod.com/sample.mp4",
                source="douyin",
                license_label="creator-owned",
                reference_only=True,
                opener=lambda req, timeout=60: _FakeStreamResp(b"MP4BYTES", {"Content-Type": "video/mp4"}),
            )
            self.assertTrue(r_ref["ok"])
            self.assertEqual(r_ref["bucket"], "reference")
            self.assertEqual(r_ref["usage_rights"], "reference_only_do_not_publish")

            # 5. Exceeding max_mb fails cleanly and leaves no partial file.
            r_big = router.run_asset(
                "https://upload.wikimedia.org/big.mp4",
                source="wikimedia",
                license_label="CC0",
                max_mb=1.0,
                opener=lambda req, timeout=60: _FakeStreamResp(b"x" * (2 * 1024 * 1024), {"Content-Type": "video/mp4"}),
            )
            self.assertFalse(r_big["ok"])
            self.assertIn("max-mb", r_big["error"]["message"])

            # 6. prune --scope all keeps curated media/, while --scope media removes it.
            vid_cache = data_dir / "video" / "2026-12-10" / "clip.mp4"
            vid_cache.parent.mkdir(parents=True, exist_ok=True)
            vid_cache.write_bytes(b"VID")
            res_all = prune_storage(data_dir, days=0, scope="all")
            self.assertEqual(res_all["deleted_files"], 1)
            self.assertTrue(asset_p.is_file())
            res_media = prune_storage(data_dir, days=0, scope="media")
            self.assertGreaterEqual(res_media["deleted_files"], 4)


class TestTieredVideoModeAndTransparency(unittest.TestCase):
    def test_clip_and_duration_parsers(self) -> None:
        self.assertEqual(ytdlp_adapter.parse_clip_range("00:30-01:45"), (30.0, 105.0))
        self.assertEqual(ytdlp_adapter.parse_clip_range("10-25.5"), (10.0, 25.5))
        with self.assertRaises(ValueError):
            ytdlp_adapter.parse_clip_range("01:00-00:30")
        with self.assertRaises(ValueError):
            ytdlp_adapter.parse_clip_range("bad")
        self.assertEqual(ytdlp_adapter.parse_duration_from_markdown("- Duration: 3:15\n"), 195.0)
        self.assertEqual(ytdlp_adapter.parse_duration_from_markdown("   - duration_s: 420\n"), 420.0)

    def test_ytdlp_video_clip_and_max_filesize_guard(self) -> None:
        seen_cmds: list[list[str]] = []

        def fake_runner(cmd, **kwargs):
            seen_cmds.append(list(cmd))
            exe = Path(cmd[0]).name
            if exe == "yt-dlp":
                tmpdir = Path(cmd[cmd.index("-o") + 1]).parent
                (tmpdir / "vid1.mp4").write_bytes(b"FULL_VIDEO_DATA")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if exe == "ffmpeg":
                Path(cmd[-1]).write_bytes(b"CLIP_DATA")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            raise AssertionError(cmd)

        with tempfile.TemporaryDirectory() as tmp:
            vdir = Path(tmp) / "video"
            res = ytdlp_adapter.fetch(
                "https://www.youtube.com/watch?v=vid1",
                {},
                channel="youtube",
                video=True,
                video_only=True,
                video_dir=vdir,
                max_height=480,
                max_mb=20,
                clip="00:10-00:25",
                runner=fake_runner,
                which=lambda b: f"/usr/bin/{b}",
            )
            self.assertTrue(res.ok, res.error_message)
            self.assertTrue(Path(res.meta["video_path"]).name.endswith("_10s-25s.mp4"))
            self.assertEqual(Path(seen_cmds[1][0]).name, "ffmpeg")

            res_big = ytdlp_adapter.fetch(
                "https://www.youtube.com/watch?v=big",
                {},
                channel="youtube",
                video=True,
                video_only=True,
                max_mb=10,
                runner=lambda cmd, **kw: subprocess.CompletedProcess(
                    cmd, 0, stdout="[download] File is larger than max-filesize (80M > 10M). Aborting.", stderr=""
                ),
                which=lambda b: f"/usr/bin/{b}",
            )
            self.assertFalse(res_big.ok)
            self.assertIn("max-mb", res_big.error_message or "")

    def test_router_emits_media_mode_for_all_paths_and_guards_long_video(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            policy = {
                "channels": {
                    "web": {"domains": [], "fetch_chain": ["http_basic"]},
                    "youtube": {"domains": ["youtube.com"], "fetch_chain": ["ytdlp"]},
                },
                "adapters": {
                    "ytdlp": {},
                    "video": {"short_max_sec": 300, "medium_max_sec": 900, "max_height": 480, "max_mb": 50},
                },
                "presets": {"default": {"core": ["x", "github", "douyin"], "optional": []}},
                "domain_overrides": {},
            }
            state = {"dur": 180.0, "sub": ""}

            def fake_ytdlp(channel, url, cfg, **opts):
                if opts.get("video"):
                    vp = Path(opts["video_dir"]) / "demo.mp4"
                    vp.parent.mkdir(parents=True, exist_ok=True)
                    vp.write_bytes(b"V" * 1024)
                    return AdapterResult(ok=True, adapter="ytdlp", content="", error_code=ErrorCode.OK, meta={"video_path": str(vp), "video_mb": 12.5})
                if opts.get("audio"):
                    ap = Path(opts["audio_dir"]) / "demo.m4a"
                    ap.parent.mkdir(parents=True, exist_ok=True)
                    ap.write_bytes(b"A" * 512)
                    return AdapterResult(ok=True, adapter="ytdlp", content="", error_code=ErrorCode.OK, meta={"audio_path": str(ap)})
                body = state["sub"] or "_No subtitles available._"
                return AdapterResult(
                    ok=True,
                    adapter="ytdlp",
                    content=f"# Demo\n\n- Duration: 3:00\n- URL: {url}\n\n## Transcript\n\n{body}",
                    error_code=ErrorCode.OK,
                    meta={"duration_s": state["dur"], "subtitles": bool(state["sub"])},
                )

            router = GatherRouter(
                policy,
                RateGuard(data_dir / "state.sqlite"),
                {"ytdlp": {"fetch": fake_ytdlp}},
                data_dir,
                transcribe_fn=lambda p, **kw: asr_mod.ASRResult(
                    ok=True, provider="qwen", model="qwen-audio-3.1-asr-flash", status="ok", text="转写正文", duration_s=180.0, chunks=1, cost_cny=0.0035
                ),
            )

            # 1. direct_video (short, no transcript)
            r_dir = router.run_fetch("https://www.youtube.com/watch?v=v1", video=True)
            self.assertTrue(r_dir["ok"])
            self.assertEqual(r_dir["media_mode"]["mode"], "direct_video")
            self.assertEqual(r_dir["media_mode"]["label_zh"], "直看视频")
            self.assertIn("video_path", r_dir)
            self.assertEqual(r_dir["rights"]["usage_rights"], "reference_only")
            self.assertIn("- Media Mode: 直看视频 (direct_video)", Path(r_dir["output_path"]).read_text(encoding="utf-8"))

            # 2. text_then_video (subtitles plus clip); a clip without any text must not claim that text was read
            r_clip = router.run_fetch("https://www.youtube.com/watch?v=v2", clip="00:10-00:40")
            self.assertEqual(r_clip["media_mode"]["mode"], "direct_video")
            state["sub"] = "字幕"
            r_both = router.run_fetch("https://www.youtube.com/watch?v=v2", clip="00:10-00:40")
            self.assertTrue(r_both["ok"])
            self.assertEqual(r_both["media_mode"]["mode"], "text_then_video")
            self.assertEqual(r_both["media_mode"]["label_zh"], "先文后画")
            state["sub"] = ""

            # 3. text_asr
            r_asr = router.run_fetch("https://www.youtube.com/watch?v=v3", asr="qwen")
            self.assertEqual(r_asr["media_mode"]["mode"], "text_asr")
            self.assertEqual(r_asr["media_mode"]["label_zh"], "仅看ASR转写")

            # 4. text_subtitles
            state["sub"] = "Native subtitle line."
            r_sub = router.run_fetch("https://www.youtube.com/watch?v=v4")
            self.assertEqual(r_sub["media_mode"]["mode"], "text_subtitles")
            self.assertEqual(r_sub["media_mode"]["label_zh"], "仅看原生字幕")

            # 5. Long video (> 900s) without --clip skips download safely with warning.
            state["dur"] = 1800.0
            state["sub"] = ""
            r_long = router.run_fetch("https://www.youtube.com/watch?v=v5", video=True)
            self.assertTrue(r_long["ok"])
            self.assertTrue(r_long.get("degraded"))
            self.assertNotIn("video_path", r_long)
            self.assertEqual(r_long["media_mode"]["mode"], "text_only_metadata")
            self.assertEqual(r_long["media_mode"]["duration_tier"], "long")
            self.assertTrue(any("limit" in w for w in r_long.get("warnings", [])))


class TestReviewBreakdownsAndTriggers(unittest.TestCase):
    def test_summarize_review_by_mode_domains_media_modes_and_suggestions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs_p = Path(tmp) / "runs.jsonl"
            fb_p = Path(tmp) / "feedback.jsonl"
            now = 2_000_000.0
            for i in range(3):
                append_run(
                    runs_p,
                    {
                        "run_id": f"r-fail-{i}",
                        "mode": "search",
                        "channel": "douyin",
                        "target": "AI",
                        "ok": True,
                        "adapter_used": "opencli",
                        "chars": 1500,
                        "ts": now - 100 + i,
                        "attempts": [
                            {"adapter": "douyin_dl", "status": "failed", "error_code": "BLOCKED_ANTIBOT", "duration_ms": 800},
                            {"adapter": "opencli", "status": "ok", "duration_ms": 5000},
                        ],
                    },
                )
                append_run(
                    runs_p,
                    {
                        "run_id": f"r-host-{i}",
                        "mode": "fetch",
                        "channel": "github",
                        "target": f"https://raw.githubusercontent.com/org/repo/main/f{i}.md",
                        "ok": True,
                        "degraded": True,
                        "adapter_used": "http_basic",
                        "chars": 900,
                        "ts": now - 50 + i,
                        "media_mode": {"mode": "text_asr"} if i == 0 else None,
                        "attempts": [
                            {"adapter": "github_api", "status": "failed", "error_code": "EMPTY", "duration_ms": 1},
                            {"adapter": "http_basic", "status": "ok", "duration_ms": 300},
                        ],
                    },
                )
            summary = summarize_review(runs_p, fb_p, days=14, now=now)
            self.assertTrue(any(r["mode"] == "search" and r["adapter"] == "opencli" and r["avg_chars"] == 1500 for r in summary["by_mode"]))
            self.assertTrue(any(h["host"] == "raw.githubusercontent.com" and h["failed"] == 3 for h in summary["domain_hotspots"]))
            self.assertEqual(summary["media_modes"], {"text_asr": 1})
            kinds = {s["kind"] for s in summary["suggestions"]}
            self.assertIn("reorder_chain", kinds)
            self.assertIn("domain_hotspot", kinds)
            self.assertIn("repeated_degradation", kinds)
            md = format_review_md(summary)
            for heading in ("## By Mode & Fidelity", "## High-Failure Domains", "## Video Processing Modes", "## Suggested routing.toml Changes"):
                self.assertIn(heading, md)

    def test_review_trigger_fires_on_streak_and_count_and_resets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            guard = RateGuard(data_dir / "state.sqlite")
            policy = {
                "channels": {"web": {"domains": [], "fetch_chain": ["flaky"]}},
                "adapters": {},
                "presets": {"default": {"core": ["x", "github", "douyin"], "optional": []}},
                "domain_overrides": {},
                "review": {"remind_every_runs": 4, "remind_consecutive_issues": 2},
            }
            router = GatherRouter(
                policy,
                guard,
                {"flaky": {"fetch": lambda ch, u, c, **o: AdapterResult(False, "flaky", "", ErrorCode.EMPTY, "empty")}},
                data_dir,
            )
            r1 = router.run_fetch("https://example.com/1")
            self.assertNotIn("review_suggested", r1)
            r2 = router.run_fetch("https://example.com/2")
            self.assertIn("review_suggested", r2)
            self.assertEqual(r2["review_suggested"]["channel_issue_streak"], 2)

            guard.reset_review_watermark()
            r3 = router.run_fetch("https://example.com/3")
            self.assertNotIn("review_suggested", r3)


class TestTraceIterationFixes(unittest.TestCase):
    def test_arxiv_search_uses_and_then_relaxes_once_on_empty(self) -> None:
        empty_atom = b'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom"></feed>'
        hit_atom = (
            b'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">'
            b"<entry><id>http://arxiv.org/abs/2609.19583v1</id><title>Trivet</title>"
            b"<published>2026-09-17T00:00:00Z</published><summary>Lean validation.</summary>"
            b"<author><name>A. Author</name></author></entry></feed>"
        )
        seen_urls: list[str] = []

        def _req(url: str, headers: dict, timeout: int) -> tuple[int, dict, bytes]:
            seen_urls.append(url)
            return (200, {}, empty_atom if len(seen_urls) == 1 else hit_atom)

        res = academic_api.search_arxiv('LLM "translation validation"', 5, {}, requester=_req)
        self.assertTrue(res.ok)
        self.assertTrue(res.meta.get("relaxed_query"))
        self.assertEqual(len(seen_urls), 2)
        self.assertIn("all%3ALLM+AND+all%3A%22translation+validation%22", seen_urls[0])
        self.assertIn("search_query=all%3ALLM+%22translation+validation%22", seen_urls[1])

        # Explicit operators pass straight through without splitting or relaxing.
        raw_urls: list[str] = []
        res_raw = academic_api.search_arxiv(
            "ti:compiler AND cat:cs.PL",
            5,
            {},
            requester=lambda u, h, t: (raw_urls.append(u) or (200, {}, hit_atom)),
        )
        self.assertTrue(res_raw.ok)
        self.assertNotIn("relaxed_query", res_raw.meta)
        self.assertEqual(len(raw_urls), 1)
        self.assertIn("ti%3Acompiler+AND+cat%3Acs.PL", raw_urls[0])

    def test_order_sub_files_prefers_original_language_over_machine_translated_zh(self) -> None:
        sub_langs = "zh-Hans,zh-CN,zh,ai-zh,en,en-orig"
        zh_auto = Path("clip.zh-Hans.vtt")
        en_auto = Path("clip.en.vtt")
        en_orig = Path("clip.en-orig.vtt")

        # English video -> pick original en instead of auto-translated zh-Hans.
        ordered_en = ytdlp_adapter._order_sub_files([zh_auto, en_auto], sub_langs, original_lang="en")
        self.assertEqual(ordered_en[0], en_auto)

        # Inferred from -orig suffix when info['language'] is absent.
        ordered_orig = ytdlp_adapter._order_sub_files([zh_auto, en_orig], sub_langs)
        self.assertEqual(ordered_orig[0], en_orig)

        # Chinese video -> still prefers zh-Hans over en.
        ordered_zh = ytdlp_adapter._order_sub_files([zh_auto, en_auto], sub_langs, original_lang="zh-CN")
        self.assertEqual(ordered_zh[0], zh_auto)

        # Manual original track beats auto original track.
        en_manual = Path("clip.en-US.vtt")
        ordered_manual = ytdlp_adapter._order_sub_files(
            [zh_auto, en_auto, en_manual],
            sub_langs,
            original_lang="en",
            manual_langs={"en-us"},
        )
        self.assertEqual(ordered_manual[0], en_manual)

    def test_short_full_video_with_subtitles_reports_direct_video(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            policy = {
                "channels": {"web": {"domains": [], "fetch_chain": ["http_basic"]}},
                "adapters": {},
                "presets": {"default": {"core": ["x", "github", "douyin"]}},
                "domain_overrides": {},
            }
            router = GatherRouter(policy, RateGuard(data_dir / "state.sqlite"), {}, data_dir)
            mm_short = router._build_media_mode(
                duration_s=60.0,
                video_path="/tmp/short.mp4",
                video_mb=3.5,
                clip=None,
                had_subtitles=True,
                asr_summary=None,
            )
            self.assertEqual(mm_short["mode"], "direct_video")
            self.assertEqual(mm_short["label_zh"], "直看视频")
            self.assertIn("subtitles also saved", mm_short["reason"])

            mm_med = router._build_media_mode(
                duration_s=480.0,
                video_path="/tmp/med.mp4",
                video_mb=18.0,
                clip=None,
                had_subtitles=True,
                asr_summary=None,
            )
            self.assertEqual(mm_med["mode"], "text_then_video")

    def test_nasa_video_resolves_collection_json_and_encodes_spaces(self) -> None:
        search_payload = {
            "collection": {
                "items": [
                    {
                        "href": "https://images-assets.nasa.gov/video/Apollo 11 Clip/collection.json",
                        "data": [{"nasa_id": "Apollo 11 Clip", "title": "Apollo 11", "media_type": "video", "center": "HQ"}],
                        "links": [{"href": "https://images-assets.nasa.gov/video/Apollo 11 Clip/thumb.jpg"}],
                    }
                ]
            }
        }
        collection_assets = [
            "http://images-assets.nasa.gov/video/Apollo 11 Clip/Apollo 11 Clip~orig.mp4",
            "http://images-assets.nasa.gov/video/Apollo 11 Clip/Apollo 11 Clip~medium.mp4",
            "http://images-assets.nasa.gov/video/Apollo 11 Clip/Apollo 11 Clip~thumb.jpg",
        ]
        seen_urls: list[str] = []

        def _req(url: str, headers: dict, timeout: int) -> tuple[int, dict, object]:
            seen_urls.append(url)
            if url.endswith("collection.json"):
                return (200, {}, collection_assets)
            return (200, {}, search_payload)

        res = open_media.search_nasa("apollo 11", 2, {}, media_type="video", requester=_req)
        self.assertTrue(res.ok)
        self.assertEqual(len(seen_urls), 2)
        self.assertNotIn(" ", seen_urls[1])
        self.assertIn("https://images-assets.nasa.gov/video/Apollo%2011%20Clip/Apollo%2011%20Clip~medium.mp4", res.content)
        self.assertNotIn("collection.json", res.content)

    def test_github_api_http_422_surfaces_validation_message(self) -> None:
        import io as _io
        import urllib.error as _urlerr
        from tools.gather.adapters import github_api as _gh

        body = json.dumps(
            {
                "message": "Validation Failed",
                "errors": [{"message": "You cannot use more than five AND, OR, or NOT operators"}],
            }
        ).encode("utf-8")

        def _boom(url: str, headers: dict, timeout: int) -> object:
            raise _urlerr.HTTPError(
                url,
                422,
                "Unprocessable Entity",
                {},
                _io.BytesIO(body),
            )

        res = _gh.search("a OR b OR c OR d OR e OR f OR g", 5, {}, requester=_boom)
        self.assertFalse(res.ok)
        self.assertEqual(res.error_code, ErrorCode.EXEC_ERROR)
        self.assertIn("Validation Failed", res.error_message or "")
        self.assertIn("more than five", res.error_message or "")


if __name__ == "__main__":
    unittest.main()
