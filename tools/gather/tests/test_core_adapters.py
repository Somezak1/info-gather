from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError, URLError

from tools.gather.adapters import github_api, http_basic, ytdlp_adapter
from tools.gather.adapters.base import ErrorCode


class _FakeHTTPResponse:
    def __init__(
        self,
        body: bytes | str,
        status: int = 200,
        headers: dict[str, str] | None = None,
        url: str = "https://example.com/",
    ) -> None:
        self._body = body.encode("utf-8") if isinstance(body, str) else body
        self.status = status
        self.headers = headers or {"Content-Type": "text/html; charset=utf-8"}
        self._url = url
        self.closed = False

    def read(self) -> bytes:
        return self._body

    def geturl(self) -> str:
        return self._url

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.closed = True


class TestHttpBasicAdapter(unittest.TestCase):
    def test_html_to_text_strips_noise_tags_and_normalizes_whitespace(self) -> None:
        html = """
        <!doctype html>
        <html>
          <head>
            <title>  Sample   Article &amp; Guide </title>
            <style>body { color: red; }</style>
            <script>console.log("ignore me");</script>
          </head>
          <body>
            <nav><a href="/">Home</a><a href="/about">About</a></nav>
            <noscript>Please enable JS</noscript>
            <main>
              <h1>Main Heading</h1>
              <p>First   paragraph   with <b>bold</b> &amp; clean text.</p>
              <p>Second paragraph.</p>
            </main>
            <footer>Copyright 2026 Example Inc.</footer>
          </body>
        </html>
        """
        title, text = http_basic.html_to_text(html)
        self.assertEqual(title, "Sample Article & Guide")
        self.assertIn("Main Heading", text)
        self.assertIn("First paragraph with bold & clean text.", text)
        self.assertIn("Second paragraph.", text)
        for noise in ("console.log", "color: red", "Home", "Please enable JS", "Copyright 2026"):
            self.assertNotIn(noise, text)

    def test_fetch_rejects_non_http_schemes(self) -> None:
        for bad_url in ("ftp://example.com/file", "file:///etc/passwd", "javascript:alert(1)", "not-a-url"):
            with self.subTest(url=bad_url):
                res = http_basic.fetch(bad_url, {})
                self.assertFalse(res.ok)
                self.assertEqual(res.adapter, "http_basic")
                self.assertEqual(res.error_code, ErrorCode.EXEC_ERROR)

    def test_fetch_success_uses_cfg_and_renders_markdown(self) -> None:
        captured: dict[str, object] = {}

        def fake_opener(req, timeout=None):
            captured["url"] = req.full_url
            captured["ua"] = req.get_header("User-agent")
            captured["timeout"] = timeout
            html = (
                "<html><head><title>Deep Dive</title></head>"
                "<body><article><p>This article has plenty of meaningful content for extraction "
                "beyond the minimum length easily. " + "More body text for the reader. " * 14 + "</p></article></body></html>"
            )
            return _FakeHTTPResponse(html, url="https://example.com/post")

        res = http_basic.fetch(
            "https://example.com/post",
            {"timeout_sec": 12, "user_agent": "CustomGather/2.0"},
            opener=fake_opener,
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.adapter, "http_basic")
        self.assertEqual(res.error_code, ErrorCode.OK)
        self.assertEqual(captured["timeout"], 12)
        self.assertEqual(captured["ua"], "CustomGather/2.0")
        self.assertTrue(res.content.startswith("# Deep Dive\n\nSource: https://example.com/post\n\n"))
        self.assertIn("plenty of meaningful content", res.content)

    def test_fetch_detects_cloudflare_interstitial_markers(self) -> None:
        markers = [
            "Just a moment... please wait",
            '<div id="cf-browser-verification">Checking...</div>',
            "Checking your browser before accessing example.com",
            "Enable JavaScript and cookies to continue",
        ]
        for marker in markers:
            with self.subTest(marker=marker):
                html = f"<html><head><title>Security</title></head><body><p>{marker} extra padding text here</p></body></html>"
                res = http_basic.fetch(
                    "https://example.com/protected",
                    {},
                    opener=lambda req, timeout=None, body=html: _FakeHTTPResponse(body),
                )
                self.assertFalse(res.ok)
                self.assertEqual(res.error_code, ErrorCode.BLOCKED_ANTIBOT)

    def test_fetch_maps_http_errors_and_timeouts(self) -> None:
        for code in (403, 429):
            with self.subTest(status=code):
                def raise_http(req, timeout=None, c=code):
                    raise HTTPError(req.full_url, c, "Blocked", {}, io.BytesIO(b"blocked"))

                res = http_basic.fetch("https://example.com/", {}, opener=raise_http)
                self.assertFalse(res.ok)
                self.assertEqual(res.error_code, ErrorCode.BLOCKED_ANTIBOT)

        def raise_503_challenge(req, timeout=None):
            raise HTTPError(
                req.full_url,
                503,
                "Service Unavailable",
                {"cf-mitigated": "challenge"},
                io.BytesIO(b"Just a moment..."),
            )

        res_503_cf = http_basic.fetch("https://example.com/", {}, opener=raise_503_challenge)
        self.assertFalse(res_503_cf.ok)
        self.assertEqual(res_503_cf.error_code, ErrorCode.BLOCKED_ANTIBOT)

        def raise_503_plain(req, timeout=None):
            raise HTTPError(req.full_url, 503, "Maintenance", {}, io.BytesIO(b"Down for maintenance"))

        res_503_plain = http_basic.fetch("https://example.com/", {}, opener=raise_503_plain)
        self.assertFalse(res_503_plain.ok)
        self.assertEqual(res_503_plain.error_code, ErrorCode.EXEC_ERROR)

        def raise_timeout(req, timeout=None):
            raise URLError(TimeoutError("timed out"))

        res_to = http_basic.fetch("https://example.com/", {}, opener=raise_timeout)
        self.assertFalse(res_to.ok)
        self.assertEqual(res_to.error_code, ErrorCode.TIMEOUT)

    def test_fetch_empty_threshold_and_plaintext_bypass(self) -> None:
        short_html = "<html><title>Hi</title><body><p>Too short</p></body></html>"
        res_html = http_basic.fetch(
            "https://example.com/short",
            {},
            opener=lambda req, timeout=None: _FakeHTTPResponse(short_html),
        )
        self.assertFalse(res_html.ok)
        self.assertEqual(res_html.error_code, ErrorCode.EMPTY)

        for ct, body in (
            ("text/plain; charset=utf-8", "Short ok"),
            ("application/json", '{"ok": true}'),
            ("text/markdown", "# Tiny Note"),
        ):
            with self.subTest(content_type=ct):
                res = http_basic.fetch(
                    "https://example.com/raw",
                    {},
                    opener=lambda req, timeout=None, b=body, c=ct: _FakeHTTPResponse(
                        b, headers={"Content-Type": c}
                    ),
                )
                self.assertTrue(res.ok)
                self.assertEqual(res.error_code, ErrorCode.OK)
                self.assertIn(body, res.content)


class TestGitHubApiAdapter(unittest.TestCase):
    def test_fetch_repo_and_readme_base64(self) -> None:
        readme_md = "# Awesome Tool\n\nFast zero-install helper."
        readme_b64 = base64.b64encode(readme_md.encode("utf-8")).decode("ascii")
        calls: list[tuple[str, dict[str, str]]] = []

        def fake_requester(url: str, headers: dict[str, str], timeout: int):
            calls.append((url, headers))
            if url == "https://api.github.com/repos/octocat/hello-world":
                payload = {
                    "full_name": "octocat/hello-world",
                    "description": "Demo repo",
                    "stargazers_count": 420,
                    "forks_count": 50,
                    "language": "Python",
                    "license": {"spdx_id": "MIT"},
                    "html_url": "https://github.com/octocat/hello-world",
                    "updated_at": "2026-12-01T00:00:00Z",
                }
                return 200, {}, json.dumps(payload).encode("utf-8")
            if url == "https://api.github.com/repos/octocat/hello-world/readme":
                payload = {"encoding": "base64", "content": f"{readme_b64[:10]}\n{readme_b64[10:]}"}
                return 200, {}, json.dumps(payload).encode("utf-8")
            raise AssertionError(f"Unexpected URL: {url}")

        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "ghp_test_token"}, clear=False):
            res = github_api.fetch("https://github.com/octocat/hello-world", {}, requester=fake_requester)

        self.assertTrue(res.ok)
        self.assertEqual(res.adapter, "github_api")
        self.assertEqual(res.error_code, ErrorCode.OK)
        self.assertIn("octocat/hello-world", res.content)
        self.assertIn("420", res.content)
        self.assertIn("# Awesome Tool", res.content)
        self.assertEqual(calls[0][1].get("Authorization"), "Bearer ghp_test_token")

    def test_fetch_issue_with_capped_100_comments_and_pull_request(self) -> None:
        comments = [
            {"user": {"login": f"user{i}"}, "created_at": "2026-12-01T00:00:00Z", "body": f"Comment body {i}"}
            for i in range(105)
        ]

        def fake_requester(url: str, headers: dict[str, str], timeout: int):
            if url == "https://api.github.com/repos/org/proj/issues/42":
                return 200, {}, json.dumps(
                    {
                        "number": 42,
                        "title": "Fix race condition",
                        "state": "open",
                        "user": {"login": "alice"},
                        "created_at": "2026-11-30T10:00:00Z",
                        "html_url": "https://github.com/org/proj/issues/42",
                        "body": "Detailed bug report.",
                    }
                ).encode("utf-8")
            if url.startswith("https://api.github.com/repos/org/proj/issues/42/comments"):
                return 200, {}, json.dumps(comments).encode("utf-8")
            if url == "https://api.github.com/repos/org/proj/pulls/7":
                return 200, {}, json.dumps(
                    {
                        "number": 7,
                        "title": "Add streaming adapter",
                        "state": "closed",
                        "merged": True,
                        "user": {"login": "bob"},
                        "created_at": "2026-12-01T12:00:00Z",
                        "html_url": "https://github.com/org/proj/pull/7",
                        "base": {"ref": "main"},
                        "head": {"ref": "feat/stream"},
                        "changed_files": 4,
                        "additions": 120,
                        "deletions": 15,
                        "body": "Implements streaming.",
                    }
                ).encode("utf-8")
            if url.startswith("https://api.github.com/repos/org/proj/issues/7/comments"):
                return 200, {}, b"[]"
            raise AssertionError(f"Unexpected URL: {url}")

        res_issue = github_api.fetch("https://github.com/org/proj/issues/42", {}, requester=fake_requester)
        self.assertTrue(res_issue.ok)
        self.assertIn("Fix race condition", res_issue.content)
        self.assertIn("Comment body 99", res_issue.content)
        self.assertNotIn("Comment body 100", res_issue.content)

        res_pr = github_api.fetch("https://github.com/org/proj/pull/7", {}, requester=fake_requester)
        self.assertTrue(res_pr.ok)
        self.assertIn("Add streaming adapter", res_pr.content)
        self.assertIn("Implements streaming.", res_pr.content)

    def test_fetch_unrecognized_url_returns_empty_and_rate_limit_maps_antibot(self) -> None:
        for url in (
            "https://github.com/octocat/hello-world/blob/main/README.md",
            "https://github.com/trending",
            "https://github.com/octocat",
        ):
            with self.subTest(url=url):
                res = github_api.fetch(url, {}, requester=lambda *a: (200, {}, b"{}"))
                self.assertFalse(res.ok)
                self.assertEqual(res.error_code, ErrorCode.EMPTY)

        def raise_403_ratelimit(url: str, headers: dict[str, str], timeout: int):
            raise HTTPError(
                url,
                403,
                "Forbidden",
                {"X-RateLimit-Remaining": "0"},
                io.BytesIO(b'{"message":"API rate limit exceeded"}'),
            )

        res_403 = github_api.fetch("https://github.com/octocat/hello-world", {}, requester=raise_403_ratelimit)
        self.assertFalse(res_403.ok)
        self.assertEqual(res_403.error_code, ErrorCode.BLOCKED_ANTIBOT)

        def raise_429(url: str, headers: dict[str, str], timeout: int):
            raise HTTPError(url, 429, "Too Many Requests", {}, io.BytesIO(b"rate limit"))

        res_429 = github_api.fetch("https://github.com/octocat/hello-world", {}, requester=raise_429)
        self.assertFalse(res_429.ok)
        self.assertEqual(res_429.error_code, ErrorCode.BLOCKED_ANTIBOT)

    def test_resolve_token_falls_back_to_pat_and_gh_token(self) -> None:
        clean_env = {k: v for k, v in os.environ.items() if k not in github_api.TOKEN_ENV_VARS}
        with mock.patch.dict(os.environ, {**clean_env, "GITHUB_PERSONAL_ACCESS_TOKEN": "pat_123"}, clear=True):
            self.assertEqual(github_api.resolve_token(), ("pat_123", "GITHUB_PERSONAL_ACCESS_TOKEN"))
            self.assertEqual(github_api._build_headers({}).get("Authorization"), "Bearer pat_123")
        with mock.patch.dict(os.environ, {**clean_env, "GH_TOKEN": "gho_456"}, clear=True):
            self.assertEqual(github_api.resolve_token(), ("gho_456", "GH_TOKEN"))
        with mock.patch.dict(os.environ, clean_env, clear=True):
            self.assertEqual(github_api.resolve_token(), ("", None))
            self.assertNotIn("Authorization", github_api._build_headers({}))

    def test_search_renders_markdown_list(self) -> None:
        seen_urls: list[str] = []

        def fake_requester(url: str, headers: dict[str, str], timeout: int):
            seen_urls.append(url)
            payload = {
                "items": [
                    {
                        "full_name": "acme/agent-box",
                        "stargazers_count": 980,
                        "language": "Python",
                        "pushed_at": "2026-12-05T08:00:00Z",
                        "license": {"spdx_id": "Apache-2.0"},
                        "description": "Lightweight agent sandbox.",
                        "html_url": "https://github.com/acme/agent-box",
                    }
                ]
            }
            return 200, {}, json.dumps(payload).encode("utf-8")

        res_search = github_api.search("agent sandbox", 5, {}, requester=fake_requester)
        self.assertTrue(res_search.ok)
        self.assertEqual(res_search.adapter, "github_api")
        self.assertIn("q=agent+sandbox", seen_urls[0])
        self.assertIn("sort=stars", seen_urls[0])
        self.assertIn("order=desc", seen_urls[0])
        self.assertIn("per_page=5", seen_urls[0])
        for field in ("acme/agent-box", "980", "Python", "2026-12-05", "Apache-2.0", "Lightweight agent sandbox.", "https://github.com/acme/agent-box"):
            self.assertIn(field, res_search.content)


class TestYtdlpAdapter(unittest.TestCase):
    def test_vtt_to_text_cleans_headers_timestamps_tags_numbers_and_dupes(self) -> None:
        vtt = (
            "WEBVTT\n"
            "Kind: captions\n"
            "Language: en\n\n"
            "1\n"
            "00:00:00.000 --> 00:00:02.000 align:start position:0%\n"
            "<00:00:00.500><c>Hello</c> <b>world</b>\n\n"
            "2\n"
            "00:00:02.000 --> 00:00:04.000\n"
            "Hello world\n\n"
            "3\n"
            "00:00:04.000 --> 00:00:06.000\n"
            "Second line here\n"
        )
        cleaned = ytdlp_adapter.vtt_to_text(vtt)
        self.assertEqual(cleaned, "Hello world\nSecond line here")

    def test_fetch_missing_binary_returns_not_installed(self) -> None:
        res = ytdlp_adapter.fetch(
            "https://www.youtube.com/watch?v=abc123",
            {"binary": "yt-dlp"},
            which=lambda name: None,
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.adapter, "ytdlp")
        self.assertEqual(res.error_code, ErrorCode.NOT_INSTALLED)

    def test_fetch_subtitles_comments_cookies_and_temp_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as cookie_dir:
            bili_cookie = Path(cookie_dir) / "bili.txt"
            bili_cookie.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
            missing_yt_cookie = Path(cookie_dir) / "missing_yt.txt"

            recorded_cmds: list[list[str]] = []
            observed_tmpdirs: list[Path] = []

            def fake_runner(cmd, **kwargs):
                recorded_cmds.append(list(cmd))
                out_idx = cmd.index("-o") + 1
                out_template = Path(cmd[out_idx])
                tmpdir = out_template.parent
                observed_tmpdirs.append(tmpdir)
                info = {
                    "id": "vid1",
                    "title": "Agent Demo",
                    "uploader": "ChannelX",
                    "upload_date": "20261201",
                    "view_count": 12345,
                    "duration": 125,
                    "webpage_url": "https://www.youtube.com/watch?v=vid1",
                    "description": "Great walkthrough.",
                    "comments": [
                        {"author": "c1", "text": "Awesome video!"},
                        {"author": "c2", "text": "Thanks for sharing."},
                    ],
                }
                (tmpdir / "vid1.info.json").write_text(json.dumps(info), encoding="utf-8")
                (tmpdir / "vid1.en.vtt").write_text(
                    "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\nWelcome everyone.\n",
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            cfg = {
                "binary": "yt-dlp",
                "sub_langs": "zh-Hans,en",
                "youtube_cookies": str(missing_yt_cookie),
                "bilibili_cookies": str(bili_cookie),
                "timeout_sec": 45,
            }

            res_yt = ytdlp_adapter.fetch(
                "https://www.youtube.com/watch?v=vid1",
                cfg,
                channel="youtube",
                include_comments=True,
                runner=fake_runner,
                which=lambda b: "/usr/local/bin/yt-dlp",
            )
            self.assertTrue(res_yt.ok)
            self.assertEqual(res_yt.adapter, "ytdlp")
            self.assertEqual(res_yt.error_code, ErrorCode.OK)
            yt_cmd = recorded_cmds[0]
            self.assertNotIn("--cookies", yt_cmd)
            self.assertIn("--skip-download", yt_cmd)
            self.assertIn("--write-auto-subs", yt_cmd)
            self.assertIn("--write-subs", yt_cmd)
            self.assertIn("--write-info-json", yt_cmd)
            self.assertIn("--write-comments", yt_cmd)
            self.assertIn("youtube:max_comments=30,all,10", yt_cmd)
            self.assertFalse(observed_tmpdirs[0].exists())
            for expected in ("Agent Demo", "ChannelX", "Welcome everyone.", "Awesome video!"):
                self.assertIn(expected, res_yt.content)

            res_bili = ytdlp_adapter.fetch(
                "https://www.bilibili.com/video/BV1xx",
                cfg,
                channel="bilibili",
                runner=fake_runner,
                which=lambda b: "/usr/local/bin/yt-dlp",
            )
            self.assertTrue(res_bili.ok)
            bili_cmd = recorded_cmds[1]
            self.assertIn("--cookies", bili_cmd)
            self.assertIn(str(bili_cookie), bili_cmd)
            self.assertFalse(observed_tmpdirs[1].exists())

    def test_fetch_prefers_sub_langs_priority_over_alphabetical_vtt(self) -> None:
        def fake_runner(cmd, **kwargs):
            tmpdir = Path(cmd[cmd.index("-o") + 1]).parent
            (tmpdir / "vid1.info.json").write_text(
                json.dumps({"id": "vid1", "title": "Lang Priority"}),
                encoding="utf-8",
            )
            (tmpdir / "vid1.ai-zh.vtt").write_text(
                "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nAI-ZH subtitle line\n",
                encoding="utf-8",
            )
            (tmpdir / "vid1.en.vtt").write_text(
                "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nEnglish subtitle line\n",
                encoding="utf-8",
            )
            (tmpdir / "vid1.zh-Hans.vtt").write_text(
                "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nPreferred zh-Hans line\n",
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        res = ytdlp_adapter.fetch(
            "https://www.youtube.com/watch?v=vid1",
            {"sub_langs": "zh-Hans,zh-CN,zh,ai-zh,en,en-orig"},
            runner=fake_runner,
            which=lambda b: "/usr/local/bin/yt-dlp",
        )
        self.assertTrue(res.ok)
        self.assertIn("Preferred zh-Hans line", res.content)
        self.assertNotIn("AI-ZH subtitle line", res.content)
        self.assertNotIn("English subtitle line", res.content)

    def test_fetch_audio_persists_audio_path_after_tempdir_exits(self) -> None:
        with tempfile.TemporaryDirectory() as audio_dest:
            def fake_runner(cmd, **kwargs):
                out_idx = cmd.index("-o") + 1
                tmpdir = Path(cmd[out_idx]).parent
                (tmpdir / "vid9.info.json").write_text(
                    json.dumps({"id": "vid9", "title": "Podcast Ep", "webpage_url": "https://youtu.be/vid9"}),
                    encoding="utf-8",
                )
                (tmpdir / "vid9.m4a").write_bytes(b"FAKE_M4A_BYTES")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            res = ytdlp_adapter.fetch(
                "https://youtu.be/vid9",
                {},
                audio=True,
                audio_dir=audio_dest,
                runner=fake_runner,
                which=lambda b: "/usr/local/bin/yt-dlp",
            )
            self.assertTrue(res.ok)
            self.assertIn("audio_path", res.meta)
            audio_path = Path(res.meta["audio_path"])
            self.assertTrue(audio_path.exists())
            self.assertEqual(audio_path.read_bytes(), b"FAKE_M4A_BYTES")
            self.assertIn("No subtitles", res.content)
            self.assertIn(str(audio_path), res.content)

    def test_fetch_auth_errors_timeout_and_failure_cleanup(self) -> None:
        observed_dirs: list[Path] = []
        for msg in ("Sign in to confirm you're not a bot", "Login required to view", "Use --cookies-from-browser"):
            with self.subTest(err=msg):
                def fail_auth(cmd, **kwargs):
                    observed_dirs.append(Path(cmd[cmd.index("-o") + 1]).parent)
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=msg)

                res = ytdlp_adapter.fetch(
                    "https://www.youtube.com/watch?v=x",
                    {},
                    runner=fail_auth,
                    which=lambda b: "/usr/local/bin/yt-dlp",
                )
                self.assertFalse(res.ok)
                self.assertEqual(res.error_code, ErrorCode.AUTH_REQUIRED)
                self.assertFalse(observed_dirs[-1].exists())

        def fail_timeout(cmd, **kwargs):
            observed_dirs.append(Path(cmd[cmd.index("-o") + 1]).parent)
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=5)

        res_to = ytdlp_adapter.fetch(
            "https://www.youtube.com/watch?v=x",
            {"timeout_sec": 5},
            runner=fail_timeout,
            which=lambda b: "/usr/local/bin/yt-dlp",
        )
        self.assertFalse(res_to.ok)
        self.assertEqual(res_to.error_code, ErrorCode.TIMEOUT)
        self.assertFalse(observed_dirs[-1].exists())

    def test_search_formats_markdown_list(self) -> None:
        captured: list[list[str]] = []

        def fake_runner(cmd, **kwargs):
            captured.append(list(cmd))
            lines = "\n".join(
                [
                    json.dumps(
                        {
                            "id": "v1",
                            "title": "Build a Router",
                            "channel": "DevLab",
                            "duration_string": "12:34",
                            "view_count": 5000,
                            "webpage_url": "https://www.youtube.com/watch?v=v1",
                        }
                    ),
                    json.dumps(
                        {
                            "id": "v2",
                            "title": "SQLite WAL Deep Dive",
                            "uploader": "DBTalks",
                            "duration": 90,
                            "view_count": 1200,
                            "url": "https://www.youtube.com/watch?v=v2",
                        }
                    ),
                ]
            )
            return subprocess.CompletedProcess(cmd, 0, stdout=lines, stderr="")

        res = ytdlp_adapter.search(
            "python router",
            2,
            {},
            runner=fake_runner,
            which=lambda b: "/usr/local/bin/yt-dlp",
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.adapter, "ytdlp")
        self.assertIn("ytsearch2:python router", captured[0])
        self.assertIn("--dump-json", captured[0])
        self.assertIn("--flat-playlist", captured[0])
        for expected in ("Build a Router", "DevLab", "12:34", "5000", "SQLite WAL Deep Dive", "DBTalks"):
            self.assertIn(expected, res.content)

    def test_fetch_parses_bilibili_srt_subtitles_and_ignores_premium_cookie_hint_on_503(self) -> None:
        recorded: list[list[str]] = []

        def srt_runner(cmd, **kwargs):
            recorded.append(list(cmd))
            tmpdir = Path(cmd[cmd.index("-o") + 1]).parent
            (tmpdir / "BV1test.info.json").write_text(
                json.dumps({"id": "BV1test", "title": "Bili SRT Video"}),
                encoding="utf-8",
            )
            (tmpdir / "BV1test.ai-zh.srt").write_text(
                "\ufeff1\r\n00:00:00,000 --> 00:00:02,500\r\n第一句中文字幕\r\n\r\n"
                "2\r\n00:00:02,500 --> 00:00:05,000\r\n第一句中文字幕\r\n\r\n"
                "3\r\n00:00:05,000 --> 00:00:08,000\r\n第二句 Claude Code 字幕\r\n",
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        res = ytdlp_adapter.fetch(
            "https://www.bilibili.com/video/BV1test",
            {"sub_langs": "zh-Hans,ai-zh,en"},
            channel="bilibili",
            runner=srt_runner,
            which=lambda b: "/usr/local/bin/yt-dlp",
        )
        self.assertTrue(res.ok)
        self.assertEqual(recorded[0][recorded[0].index("--sub-format") + 1], "vtt/srt/best")
        self.assertIn("第一句中文字幕\n第二句 Claude Code 字幕", res.content)

        # HTTP 503 paired with benign stdout premium-format cookies notice must be EXEC_ERROR, not AUTH_REQUIRED.
        def bili_503_runner(cmd, **kwargs):
            stdout = (
                "[BiliBili] Format(s) 1080P 高码率 are missing; you have to become a premium member "
                "to download them. Use --cookies-from-browser or --cookies for the authentication."
            )
            stderr = (
                'WARNING: No subtitle format found matching "vtt" for language ai-zh, using srt.\n'
                "ERROR: \n[download] Got error: HTTP Error 503: Service Unavailable. Giving up after 10 retries"
            )
            return subprocess.CompletedProcess(cmd, 1, stdout=stdout, stderr=stderr)

        res_503 = ytdlp_adapter.fetch(
            "https://www.bilibili.com/video/BV1test",
            {},
            channel="bilibili",
            runner=bili_503_runner,
            which=lambda b: "/usr/local/bin/yt-dlp",
        )
        self.assertFalse(res_503.ok)
        self.assertEqual(res_503.error_code, ErrorCode.EXEC_ERROR)


if __name__ == "__main__":
    unittest.main()
