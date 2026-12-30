from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools.gather.adapters import (
    bsk_adapter,
    douyin_dl,
    firecrawl_cli,
    opencli_adapter,
    scrapling_cli,
)
from tools.gather.adapters.base import AdapterResult, ErrorCode


class TestScraplingCliAdapter(unittest.TestCase):
    def test_resolve_binary_prefers_executable_path_over_which_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            exe_file = tmp_path / "scrapling"
            exe_file.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
            exe_file.chmod(exe_file.stat().st_mode | stat.S_IEXEC)

            non_exe_file = tmp_path / "scrapling-nonexe"
            non_exe_file.write_text("#!/bin/sh\n", encoding="utf-8")
            non_exe_file.chmod(0o644)

            which_calls: list[str] = []

            def fake_which(name: str) -> str | None:
                which_calls.append(name)
                return f"/usr/local/bin/{name}" if name == "scrapling-fb" else None

            resolved_direct = scrapling_cli.resolve_binary(
                {"binary": str(exe_file), "fallback_binary": "scrapling-fb"},
                which=fake_which,
            )
            self.assertEqual(resolved_direct, str(exe_file))
            self.assertEqual(which_calls, [])

            resolved_fallback = scrapling_cli.resolve_binary(
                {"binary": str(non_exe_file), "fallback_binary": "scrapling-fb"},
                which=fake_which,
            )
            self.assertEqual(resolved_fallback, "/usr/local/bin/scrapling-fb")
            self.assertEqual(which_calls, ["scrapling-fb"])

            resolved_missing = scrapling_cli.resolve_binary(
                {"binary": str(tmp_path / "missing"), "fallback_binary": "absent"},
                which=lambda _: None,
            )
            self.assertIsNone(resolved_missing)

    def _fetch(self, fn, answer, cfg: dict | None = None, **opts):
        """Run `fn` with a fake process: `answer` is the page as the reader prints it, a finished process, or an error."""
        self.jobs: list[dict] = []

        def runner(cmd, **kwargs):
            self.assertEqual((cmd[0], cmd[1], Path(cmd[2]).name), ("/opt/scrapling/bin/python", "-I", "page_reader.py"))
            self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
            self.jobs.append({**json.loads(cmd[3]), "process_timeout": kwargs["timeout"]})
            if isinstance(answer, Exception):
                raise answer
            if isinstance(answer, subprocess.CompletedProcess):
                return answer
            page = {"status": 200, "url": "https://example.com/post", **answer}
            return subprocess.CompletedProcess(cmd, 0, stdout="a line of the browser\n" + json.dumps(page) + "\n", stderr="")

        return fn("https://example.com/post", {"binary": "/none", **(cfg or {})}, runner=runner, which=lambda _: "/opt/scrapling/bin/scrapling", **opts)

    def test_options_reach_the_reader(self) -> None:
        page = {"text": "Clean body of the page. " * 24}
        res = self._fetch(scrapling_cli.fetch_http, page, {"impersonate": "firefox", "timeout_sec": 35})
        self.assertEqual((res.ok, res.adapter, res.meta["final_url"]), (True, "scrapling_http", "https://example.com/post"))
        job = self.jobs[0]
        self.assertEqual((job["browser"], job["ai_targeted"], job["process_timeout"]), (False, True, 40))
        self.assertEqual(job["options"], {"impersonate": ["firefox"], "timeout": 35, "follow_redirects": True})
        self._fetch(scrapling_cli.fetch_http, page, {"ai_targeted": False})
        self.assertFalse(self.jobs[0]["ai_targeted"])

        res = self._fetch(scrapling_cli.fetch_stealth, {"text": "Rendered content of the whole page, and all of its text."}, {"timeout_sec": 45})
        self.assertEqual((res.ok, res.adapter), (True, "scrapling_stealth"))
        self.assertTrue(self.jobs[0]["browser"])
        self.assertEqual(self.jobs[0]["options"], {
            "network_idle": True, "solve_cloudflare": True, "timeout": 45000,
            "pierce_shadow": False, "disable_resources": False, "block_ads": True,
        })
        cfg = {"disable_resources": True, "block_ads": False, "wait_selector": "main article", "wait_ms": 500}
        self._fetch(scrapling_cli.fetch_stealth, page, cfg, pierce_shadow=True)
        given = self.jobs[0]["options"]
        self.assertEqual((given["pierce_shadow"], given["disable_resources"], given["block_ads"]), (True, True, False))
        self.assertEqual((given["wait_selector"], given["wait"]), ("main article", 500))

    def test_failures_keep_their_cause(self) -> None:
        page = {"text": "word " * 200}
        crash = subprocess.CompletedProcess([], 1, stdout="", stderr="Traceback ...\nCurlError: Could not resolve host: example.com\n")
        for fn in (scrapling_cli.fetch_http, scrapling_cli.fetch_stealth):
            for answer, code, words in (
                (subprocess.TimeoutExpired(cmd="x", timeout=60), ErrorCode.TIMEOUT, "timed out after 60s"),
                (FileNotFoundError("python"), ErrorCode.NOT_INSTALLED, "gather doctor"),
                (PermissionError("denied"), ErrorCode.EXEC_ERROR, "denied"),
                (crash, ErrorCode.EXEC_ERROR, "Could not resolve host"),
                (subprocess.CompletedProcess([], -9, stdout="", stderr=""), ErrorCode.EXEC_ERROR, "code -9"),
                (subprocess.CompletedProcess([], 0, stdout='{"status": 200, "url"', stderr=""), ErrorCode.EXEC_ERROR, "code 0"),
                ({**page, "status": 403}, ErrorCode.BLOCKED_ANTIBOT, "HTTP 403"),
                ({**page, "status": 429}, ErrorCode.BLOCKED_ANTIBOT, "HTTP 429"),
                ({**page, "status": 404}, ErrorCode.NOT_FOUND, "HTTP 404"),
                ({**page, "status": 502}, ErrorCode.EXEC_ERROR, "HTTP 502"),
                ({"text": "Just a moment... please wait while we check your browser."}, ErrorCode.BLOCKED_ANTIBOT, "challenge"),
                ({"text": "请完成人机验证后再试，验证通过之后即可继续访问本站的全部内容，感谢您的理解与配合，如有问题请联系客服。"}, ErrorCode.BLOCKED_ANTIBOT, "challenge"),
                ({"text": "403 Forbidden. You do not have permission to open this address."}, ErrorCode.BLOCKED_ANTIBOT, "challenge"),
                ({"text": " \n"}, ErrorCode.EMPTY, "only 0 visible characters"),
                ({"text": "", "error": "Not a web page or a text file (application/pdf)"}, ErrorCode.EMPTY, "application/pdf"),
            ):
                with self.subTest(fn=fn.__name__, answer=str(answer)[:60]):
                    res = self._fetch(fn, answer)
                    self.assertEqual((res.ok, res.content, res.error_code), (False, "", code))
                    self.assertIn(words, res.error_message)
        # The status decides, not the words: an article about HTTP 403 is an article.
        self.assertTrue(self._fetch(scrapling_cli.fetch_http, {"text": "HTTP 403 Forbidden and 429 explained. " * 15}).ok)

    def test_missing_binary_returns_not_installed(self) -> None:
        runner_mock = mock.Mock()
        for fn in (scrapling_cli.fetch_http, scrapling_cli.fetch_stealth):
            res = fn("https://example.com", {"binary": "/no/such/scrapling"}, runner=runner_mock, which=lambda _: None)
            self.assertFalse(res.ok)
            self.assertEqual(res.error_code, ErrorCode.NOT_INSTALLED)
        runner_mock.assert_not_called()


class TestFirecrawlCliAdapter(unittest.TestCase):
    def test_fetch_and_search_commands_devnull_and_error_mapping(self) -> None:
        runner_mock = mock.Mock()
        res_missing = firecrawl_cli.fetch("https://example.com", {}, runner=runner_mock, which=lambda _: None)
        self.assertFalse(res_missing.ok)
        self.assertEqual(res_missing.adapter, "firecrawl_cli")
        self.assertEqual(res_missing.error_code, ErrorCode.NOT_INSTALLED)
        runner_mock.assert_not_called()

        captured: list[tuple[list[str], dict]] = []

        def fake_runner(cmd, **kwargs):
            captured.append((list(cmd), kwargs))
            if "scrape" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"markdown": "# Page\n\nFirecrawl content. One more sentence of page text."}), stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"data": {"web": [{"title": "Result One", "url": "https://example.com/1"}]}}), stderr="")

        cfg = {"binary": "npx", "package": "firecrawl-cli@1.2.3", "timeout_sec": 30}
        res_fetch = firecrawl_cli.fetch(
            "https://example.com/doc",
            cfg,
            runner=fake_runner,
            which=lambda _: "/opt/homebrew/bin/npx",
        )
        self.assertTrue(res_fetch.ok)
        self.assertEqual(res_fetch.adapter, "firecrawl_cli")
        self.assertIn("Firecrawl content.", res_fetch.content)
        self.assertEqual(
            captured[0][0],
            ["/opt/homebrew/bin/npx", "-y", "firecrawl-cli@1.2.3", "scrape", "https://example.com/doc", "--max-age", "0", "--json"],
        )
        self.assertEqual(captured[0][1].get("stdin"), subprocess.DEVNULL)

        res_search = firecrawl_cli.search(
            "agent sandbox",
            7,
            cfg,
            runner=fake_runner,
            which=lambda _: "/opt/homebrew/bin/npx",
        )
        self.assertTrue(res_search.ok)
        self.assertEqual(
            captured[1][0],
            ["/opt/homebrew/bin/npx", "-y", "firecrawl-cli@1.2.3", "search", "agent sandbox", "--limit", "7", "--json", "--no-highlights"],
        )
        self.assertEqual(captured[1][1].get("stdin"), subprocess.DEVNULL)

        for err_msg in ("Error: 429 Too Many Requests", "Monthly quota exceeded", "Request blocked by target"):
            with self.subTest(err_msg=err_msg):
                res_blk = firecrawl_cli.fetch(
                    "https://example.com",
                    cfg,
                    runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr=err_msg),
                    which=lambda _: "/opt/homebrew/bin/npx",
                )
                self.assertFalse(res_blk.ok)
                self.assertEqual(res_blk.error_code, ErrorCode.BLOCKED_ANTIBOT)

        res_empty = firecrawl_cli.search(
            "nothing",
            5,
            cfg,
            runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="   \n", stderr=""),
            which=lambda _: "/opt/homebrew/bin/npx",
        )
        self.assertFalse(res_empty.ok)
        self.assertEqual(res_empty.error_code, ErrorCode.EMPTY)

        def raise_to(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=30)

        res_to = firecrawl_cli.fetch(
            "https://example.com",
            cfg,
            runner=raise_to,
            which=lambda _: "/opt/homebrew/bin/npx",
        )
        self.assertFalse(res_to.ok)
        self.assertEqual(res_to.error_code, ErrorCode.TIMEOUT)

    def test_empty_json_envelopes_return_empty_error_code(self) -> None:
        empty_payloads = [
            {"success": True, "markdown": ""},
            {"success": True, "markdown": "   \n"},
            {"success": True, "data": None},
            {"success": True, "data": {}},
            {"success": True, "data": []},
            {"success": True, "data": {"markdown": ""}},
            {"success": True, "data": {"markdown": " \t\n ", "metadata": {"statusCode": 200}}},
            {"success": True, "data": {"web": []}},
            {},
        ]
        for payload in empty_payloads:
            with self.subTest(payload=payload):
                res = firecrawl_cli.fetch(
                    "https://example.com/empty-json",
                    {},
                    runner=lambda cmd, p=payload, **kw: subprocess.CompletedProcess(
                        cmd, 0, stdout=json.dumps(p), stderr=""
                    ),
                    which=lambda _: "/opt/homebrew/bin/npx",
                )
                self.assertFalse(res.ok)
                self.assertEqual(res.content, "")
                self.assertEqual(res.error_code, ErrorCode.EMPTY)


class TestOpencliAdapter(unittest.TestCase):
    def test_write_and_unlisted_verbs_rejected_before_which_or_subprocess(self) -> None:
        which_mock = mock.Mock(return_value="/usr/local/bin/opencli")
        runner_mock = mock.Mock()
        forbidden_cases = [
            "post",
            "publish",
            "comment",
            "like",
            "unlike",
            "follow",
            "unfollow",
            "delete",
            "reply",
            "retweet",
            "quote",
            "bookmark",
            "unbookmark",
            "block",
            "reply-dm",
            "answer",
            "arbitrary-unknown-verb",
        ]
        for verb in forbidden_cases:
            with self.subTest(verb=verb):
                res = opencli_adapter.run_command(
                    "x",
                    verb,
                    ["hello"],
                    {"read_only_verbs": ["search", "post"]},  # Write verb MUST remain forbidden even if misconfigured!
                    runner=runner_mock,
                    which=which_mock,
                )
                self.assertFalse(res.ok)
                self.assertEqual(res.adapter, "opencli")
                self.assertEqual(res.error_code, ErrorCode.WRITE_FORBIDDEN)
        which_mock.assert_not_called()
        runner_mock.assert_not_called()

    def test_detect_risk_control_json_and_raw_markers_even_on_exit_zero(self) -> None:
        self.assertIsNone(opencli_adapter.detect_risk_control({"ok": True, "data": [{"title": "Clean"}]}, "ok"))
        # A 19-digit snowflake ID containing 300017 as an arbitrary substring must NOT trigger risk control.
        snowflake_payload = {
            "ok": True,
            "data": [{"url": "https://x.com/user/status/1830001729456789012", "title": "Normal Tweet"}],
        }
        self.assertIsNone(opencli_adapter.detect_risk_control(snowflake_payload, json.dumps(snowflake_payload)))

        payloads = [
            (json.dumps({"ok": True, "data": {"securityBlock": True}}), "securityBlock"),
            (json.dumps({"ok": True, "data": [{"nested": {"securityBlock": True}}]}), "nested securityBlock"),
            (json.dumps({"ok": True, "error": {"code": "300017", "message": "blocked"}}), "300017"),
            (json.dumps({"ok": True, "error": {"code": "RISK_LIMIT"}}), "RISK"),
            (json.dumps({"ok": False, "error": {"code": "SECURITY_BLOCK", "message": "blocked"}}), "SECURITY_BLOCK"),
            (json.dumps({"ok": True, "error": {"code": "RATE_LIMIT_EXCEEDED"}}), "RATE_LIMIT"),
            (json.dumps({"ok": True, "data": {"msg": "触发安全限制，请稍后再试"}}), "安全限制"),
            (json.dumps({"ok": True, "data": {"msg": "访问链接异常"}}), "访问链接异常"),
            ("Warning: error code 300031 too many requests", "300031"),
            ("300012 account locked rate_limit", "300012"),
        ]
        for raw_stdout, label in payloads:
            with self.subTest(case=label):
                res = opencli_adapter.run_command(
                    "xiaohongshu",
                    "search",
                    ["agent"],
                    {},
                    runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=raw_stdout, stderr=""),
                    which=lambda _: "/usr/local/bin/opencli",
                )
                self.assertFalse(res.ok)
                self.assertEqual(res.error_code, ErrorCode.RISK_CONTROL)

    def test_channel_x_maps_to_twitter_env_slots_profile_and_markdown(self) -> None:
        captured: list[tuple[list[str], dict]] = []

        def fake_runner(cmd, **kwargs):
            captured.append((list(cmd), kwargs))
            payload = {
                "ok": True,
                "data": [
                    {
                        "title": "Agent Sandboxes in 2026",
                        "author": "@builder",
                        "url": "https://x.com/builder/status/123",
                        "likes": 420,
                    }
                ],
            }
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

        cfg = {
            "binary": "opencli",
            "profile": "research-x",
            "site_slots": "xiaohongshu:1:4000-9000,twitter:1:3000-7000",
            "timeout_sec": 45,
        }
        res = opencli_adapter.search(
            "x",
            "agent sandbox",
            5,
            cfg,
            runner=fake_runner,
            which=lambda _: "/opt/homebrew/bin/opencli",
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.adapter, "opencli")
        self.assertEqual(res.error_code, ErrorCode.OK)
        cmd, kw = captured[0]
        self.assertEqual(
            cmd,
            ["/opt/homebrew/bin/opencli", "--profile", "research-x", "twitter", "search", "agent sandbox", "--limit", "5"],
        )
        self.assertEqual(kw["env"]["OPENCLI_SITE_SLOTS"], "xiaohongshu:1:4000-9000,twitter:1:3000-7000")
        self.assertIn("Agent Sandboxes in 2026", res.content)
        self.assertIn("https://x.com/builder/status/123", res.content)

    def test_fetch_selects_verb_by_channel_and_url_plus_optional_comments(self) -> None:
        recorded_cmds: list[list[str]] = []

        def fake_runner(cmd, **kwargs):
            recorded_cmds.append(list(cmd))
            verb = cmd[2]
            if verb == "comments":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"ok": True, "data": [{"author": "u1", "text": "Great breakdown"}]}),
                    stderr="",
                )
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": True, "data": {"title": f"Mock {verb}", "content": "Details here"}}),
                stderr="",
            )

        res_x_thread = opencli_adapter.fetch(
            "x",
            "https://x.com/user/status/999",
            {},
            runner=fake_runner,
            which=lambda _: "/usr/local/bin/opencli",
        )
        self.assertTrue(res_x_thread.ok)
        self.assertEqual(recorded_cmds[-1][:3], ["/usr/local/bin/opencli", "twitter", "thread"])

        res_x_article = opencli_adapter.fetch(
            "x",
            "https://x.com/user/article/888",
            {},
            runner=fake_runner,
            which=lambda _: "/usr/local/bin/opencli",
        )
        self.assertTrue(res_x_article.ok)
        self.assertEqual(recorded_cmds[-1][:3], ["/usr/local/bin/opencli", "twitter", "article"])

        res_xhs = opencli_adapter.fetch(
            "xiaohongshu",
            "https://www.xiaohongshu.com/explore/abc",
            {},
            include_comments=True,
            runner=fake_runner,
            which=lambda _: "/usr/local/bin/opencli",
        )
        self.assertTrue(res_xhs.ok)
        self.assertEqual(recorded_cmds[-2][:3], ["/usr/local/bin/opencli", "xiaohongshu", "note"])
        self.assertEqual(recorded_cmds[-1][:3], ["/usr/local/bin/opencli", "xiaohongshu", "comments"])
        self.assertIn("Great breakdown", res_xhs.content)

        opencli_adapter.fetch(
            "zhihu",
            "https://www.zhihu.com/question/123",
            {},
            runner=fake_runner,
            which=lambda _: "/usr/local/bin/opencli",
        )
        self.assertEqual(recorded_cmds[-1], ["/usr/local/bin/opencli", "zhihu", "question", "123", "--limit", "20"])

        opencli_adapter.fetch(
            "zhihu",
            "https://www.zhihu.com/question/123/answer/456",
            {},
            runner=fake_runner,
            which=lambda _: "/usr/local/bin/opencli",
        )
        self.assertEqual(
            recorded_cmds[-1],
            ["/usr/local/bin/opencli", "zhihu", "answer-detail", "https://www.zhihu.com/question/123/answer/456"],
        )

        cmds_before_zhuanlan = len(recorded_cmds)
        res_zhuanlan = opencli_adapter.fetch(
            "zhihu",
            "https://zhuanlan.zhihu.com/p/999",
            {},
            runner=fake_runner,
            which=lambda _: "/usr/local/bin/opencli",
        )
        self.assertFalse(res_zhuanlan.ok)
        self.assertEqual(res_zhuanlan.error_code, ErrorCode.EXEC_ERROR)
        self.assertEqual(len(recorded_cmds), cmds_before_zhuanlan)

        opencli_adapter.fetch(
            "bilibili",
            "https://www.bilibili.com/video/BV1abc",
            {},
            include_comments=True,
            runner=fake_runner,
            which=lambda _: "/usr/local/bin/opencli",
        )
        self.assertEqual(recorded_cmds[-2][:3], ["/usr/local/bin/opencli", "bilibili", "video"])
        self.assertEqual(recorded_cmds[-1][:3], ["/usr/local/bin/opencli", "bilibili", "comments"])

        opencli_adapter.fetch(
            "douyin",
            "https://www.douyin.com/video/777",
            {},
            runner=fake_runner,
            which=lambda _: "/usr/local/bin/opencli",
        )
        self.assertEqual(recorded_cmds[-1][:3], ["/usr/local/bin/opencli", "douyin", "detail"])

        # If comments step triggers risk control, fetch must propagate RISK_CONTROL rather than swallowing it.
        def comments_risk_runner(cmd, **kwargs):
            if cmd[2] == "comments":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps({"ok": True, "data": {"securityBlock": True}}),
                    stderr="",
                )
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": True, "data": {"title": "Note ok"}}),
                stderr="",
            )

        res_comments_risk = opencli_adapter.fetch(
            "xiaohongshu",
            "https://www.xiaohongshu.com/explore/risk",
            {},
            include_comments=True,
            runner=comments_risk_runner,
            which=lambda _: "/usr/local/bin/opencli",
        )
        self.assertFalse(res_comments_risk.ok)
        self.assertEqual(res_comments_risk.error_code, ErrorCode.RISK_CONTROL)

    def test_auth_missing_timeout_and_empty_handling(self) -> None:
        noop_runner = mock.Mock()

        for auth_msg in ("AUTH_REQUIRED", "LOGIN_WALL", "User is not logged in", "Login required", "401 Unauthorized"):
            with self.subTest(auth_msg=auth_msg):
                res_auth = opencli_adapter.run_command(
                    "x",
                    "thread",
                    ["https://x.com/a/status/1"],
                    {},
                    runner=lambda cmd, m=auth_msg, **kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr=m),
                    which=lambda _: "/usr/local/bin/opencli",
                )
                self.assertFalse(res_auth.ok)
                self.assertEqual(res_auth.error_code, ErrorCode.AUTH_REQUIRED)

        res_missing = opencli_adapter.search("x", "ai", 5, {}, runner=noop_runner, which=lambda _: None)
        self.assertFalse(res_missing.ok)
        self.assertEqual(res_missing.error_code, ErrorCode.NOT_INSTALLED)

        # Clean exit-0 ok: true content discussing risk markers or session_busy must NOT trip cooldown/timeout.
        risk_topic_post = {
            "ok": True,
            "data": [
                {
                    "title": "小红书 300017 安全限制与防封排查",
                    "text": "When hitting too many requests, rate_limit, account locked, or session_busy, add jitter.",
                    "url": "https://x.com/dev/status/99",
                }
            ],
        }
        res_topic = opencli_adapter.search(
            "x",
            "300017",
            5,
            {},
            runner=lambda cmd, **kw: subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps(risk_topic_post), stderr=""
            ),
            which=lambda _: "/usr/local/bin/opencli",
        )
        self.assertTrue(res_topic.ok, res_topic.error_message)
        self.assertEqual(res_topic.error_code, ErrorCode.OK)

        res_empty = opencli_adapter.search(
            "x",
            "ai",
            5,
            {},
            runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true, "data": []}', stderr=""),
            which=lambda _: "/usr/local/bin/opencli",
        )
        self.assertFalse(res_empty.ok)
        self.assertEqual(res_empty.error_code, ErrorCode.EMPTY)

    def test_exit_zero_json_content_with_auth_words_does_not_false_trigger_auth_required(self) -> None:
        clean_payload = {
            "ok": True,
            "data": [
                {
                    "title": "Debugging 401 unauthorized errors in FastAPI",
                    "text": "Users saw login required or not logged in when token expired.",
                    "url": "https://x.com/dev/status/42",
                }
            ],
        }
        res_ok = opencli_adapter.search(
            "x",
            "401 unauthorized",
            5,
            {},
            runner=lambda cmd, **kw: subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps(clean_payload), stderr=""
            ),
            which=lambda _: "/usr/local/bin/opencli",
        )
        self.assertTrue(res_ok.ok)
        self.assertEqual(res_ok.error_code, ErrorCode.OK)
        self.assertIn("Debugging 401 unauthorized errors in FastAPI", res_ok.content)

        # Exit 0 with auth marker in stderr or payload["error"] MUST still return AUTH_REQUIRED.
        res_stderr_auth = opencli_adapter.search(
            "x",
            "ai",
            5,
            {},
            runner=lambda cmd, **kw: subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps({"ok": True, "data": [{"title": "x"}]}), stderr="Warning: not logged in"
            ),
            which=lambda _: "/usr/local/bin/opencli",
        )
        self.assertFalse(res_stderr_auth.ok)
        self.assertEqual(res_stderr_auth.error_code, ErrorCode.AUTH_REQUIRED)

        res_err_field_auth = opencli_adapter.search(
            "x",
            "ai",
            5,
            {},
            runner=lambda cmd, **kw: subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": False, "error": {"code": "AUTH_REQUIRED", "message": "login required"}}),
                stderr="",
            ),
            which=lambda _: "/usr/local/bin/opencli",
        )
        self.assertFalse(res_err_field_auth.ok)
        self.assertEqual(res_err_field_auth.error_code, ErrorCode.AUTH_REQUIRED)

    def test_rate_limited_and_429_risk_scoped_and_empty_timeout_codes(self) -> None:
        # (a) Twitter HTTP 429 / rate-limited signals -> RISK_CONTROL
        risk_cases = [
            (
                1,
                "",
                "HTTP 429: You have been rate-limited by Twitter. Please try again later.",
            ),
            (
                1,
                json.dumps(
                    {
                        "ok": False,
                        "error": {
                            "code": "429",
                            "message": "HTTP 429: rate-limited by Twitter",
                        },
                    }
                ),
                "",
            ),
            (
                0,
                json.dumps(
                    {
                        "ok": False,
                        "error": {
                            "code": "UPSTREAM_ERROR",
                            "message": "Request rate limited by upstream",
                        },
                    }
                ),
                "",
            ),
        ]
        for rc, stdout, stderr in risk_cases:
            with self.subTest(rc=rc, stdout=stdout, stderr=stderr):
                res_risk = opencli_adapter.fetch(
                    "x",
                    "https://x.com/user/status/123",
                    {},
                    runner=lambda cmd, r=rc, so=stdout, se=stderr, **kw: subprocess.CompletedProcess(
                        cmd, r, stdout=so, stderr=se
                    ),
                    which=lambda _: "/usr/local/bin/opencli",
                )
                self.assertFalse(res_risk.ok)
                self.assertEqual(res_risk.error_code, ErrorCode.RISK_CONTROL)

        # (b) Clean exit-0 ok: true tweet discussing "API rate-limited with HTTP 429" -> ok=True
        clean_tweet = {
            "ok": True,
            "data": {
                "id": "12345",
                "author": "@dev",
                "text": "Our integration got API rate-limited with HTTP 429 yesterday, fixed with backoff.",
            },
        }
        res_clean = opencli_adapter.fetch(
            "x",
            "https://x.com/dev/status/12345",
            {},
            runner=lambda cmd, **kw: subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps(clean_tweet), stderr=""
            ),
            which=lambda _: "/usr/local/bin/opencli",
        )
        self.assertTrue(res_clean.ok, res_clean.error_message)
        self.assertEqual(res_clean.error_code, ErrorCode.OK)
        self.assertIn("API rate-limited with HTTP 429", res_clean.content)

        # (c) EMPTY_RESULT / exit 66 -> ErrorCode.EMPTY
        for rc, stdout, stderr in (
            (66, "", "No items matched"),
            (
                66,
                json.dumps({"ok": False, "error": {"code": "EMPTY_RESULT", "message": "empty"}}),
                "",
            ),
            (
                1,
                json.dumps({"ok": False, "error": {"code": "EMPTY_RESULT", "message": "empty"}}),
                "",
            ),
        ):
            with self.subTest(empty_case=(rc, stdout)):
                res_empty = opencli_adapter.search(
                    "x",
                    "nonexistent",
                    5,
                    {},
                    runner=lambda cmd, r=rc, so=stdout, se=stderr, **kw: subprocess.CompletedProcess(
                        cmd, r, stdout=so, stderr=se
                    ),
                    which=lambda _: "/usr/local/bin/opencli",
                )
                self.assertFalse(res_empty.ok)
                self.assertEqual(res_empty.error_code, ErrorCode.EMPTY)

        # (d) TIMEOUT / exit 75 -> ErrorCode.TIMEOUT
        for rc, stdout, stderr in (
            (75, "", "Timed out waiting for browser"),
            (
                75,
                json.dumps({"ok": False, "error": {"code": "TIMEOUT", "message": "timed out"}}),
                "",
            ),
            (
                1,
                json.dumps({"ok": False, "error": {"code": "TIMEOUT", "message": "timed out"}}),
                "",
            ),
        ):
            with self.subTest(timeout_case=(rc, stdout)):
                res_to = opencli_adapter.search(
                    "x",
                    "slow",
                    5,
                    {},
                    runner=lambda cmd, r=rc, so=stdout, se=stderr, **kw: subprocess.CompletedProcess(
                        cmd, r, stdout=so, stderr=se
                    ),
                    which=lambda _: "/usr/local/bin/opencli",
                )
                self.assertFalse(res_to.ok)
                self.assertEqual(res_to.error_code, ErrorCode.TIMEOUT)

    def test_timeout_and_session_busy_backoff_hints_and_optional_daemon_restart(self) -> None:
        calls: list[list[str]] = []

        def raise_timeout(cmd, **kw):
            calls.append(list(cmd))
            if cmd[1:3] == ["daemon", "restart"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="restarted", stderr="")
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=90)

        # Default: do NOT restart daemon (safe for concurrent opencli calls), emit backoff hint.
        res_to = opencli_adapter.search(
            "x",
            "slow query",
            10,
            {"timeout_sec": 90, "site_slots": "twitter:1:3000-7000"},
            runner=raise_timeout,
            which=lambda _: "/opt/homebrew/bin/opencli",
        )
        self.assertFalse(res_to.ok)
        self.assertEqual(res_to.error_code, ErrorCode.TIMEOUT)
        self.assertEqual(len(calls), 1)
        self.assertTrue(res_to.meta.get("session_lease_may_be_held"))
        self.assertEqual(res_to.meta.get("retry_after_sec"), 45)
        self.assertIn("daemon restart", res_to.meta.get("hint", ""))
        self.assertIn("Hint:", res_to.error_message or "")

        # Opt-in restart_daemon_on_timeout=True triggers `opencli daemon restart`.
        calls.clear()
        res_restart = opencli_adapter.search(
            "x",
            "slow query",
            10,
            {"timeout_sec": 90, "restart_daemon_on_timeout": True},
            runner=raise_timeout,
            which=lambda _: "/opt/homebrew/bin/opencli",
        )
        self.assertEqual(res_restart.error_code, ErrorCode.TIMEOUT)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1], ["/opt/homebrew/bin/opencli", "daemon", "restart"])
        self.assertTrue(res_restart.meta.get("daemon_restarted"))
        self.assertEqual(res_restart.meta.get("retry_after_sec"), 0)

        # SESSION_BUSY payload returns TIMEOUT with structured backoff metadata.
        busy_payload = json.dumps(
            {"ok": False, "error": {"code": "SESSION_BUSY", "message": "No twitter slot became free within 60s.", "exitCode": 75}}
        )
        res_busy = opencli_adapter.search(
            "x",
            "followup",
            10,
            {"session_busy_backoff_sec": 50},
            runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 75, stdout=busy_payload, stderr=""),
            which=lambda _: "/opt/homebrew/bin/opencli",
        )
        self.assertFalse(res_busy.ok)
        self.assertEqual(res_busy.error_code, ErrorCode.TIMEOUT)
        self.assertTrue(res_busy.meta.get("session_busy"))
        self.assertEqual(res_busy.meta.get("retry_after_sec"), 50)
        self.assertIn("50s", res_busy.meta.get("hint", ""))

    def test_graceful_timeout_sends_sigterm_before_sigkill(self) -> None:
        import sys

        with tempfile.TemporaryDirectory() as tmpdir:
            marker = Path(tmpdir) / "sigterm.flag"
            script = (
                "import signal, sys, time; "
                f"signal.signal(signal.SIGTERM, lambda s, f: (open({str(marker)!r}, 'w').write('ok'), sys.exit(0))); "
                "time.sleep(30)"
            )
            with self.assertRaises(subprocess.TimeoutExpired):
                opencli_adapter._run_with_graceful_timeout(
                    [sys.executable, "-c", script],
                    env=os.environ.copy(),
                    timeout_sec=1,
                    grace_sec=3.0,
                )
            self.assertTrue(marker.is_file(), "child should have received SIGTERM before SIGKILL")

    def test_douyin_fetch_include_comments_extracts_aweme_id_and_degrades_gracefully(self) -> None:
        recorded: list[list[str]] = []

        def ok_runner(cmd, **kw):
            recorded.append(list(cmd))
            if cmd[2] == "detail":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "data": [
                                {
                                    "desc": "AI 自动剪辑实战",
                                    "aweme_id": "7707934332022787343",
                                    "author": "FredTalk",
                                }
                            ],
                        }
                    ),
                    stderr="",
                )
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "data": [
                            {"author": "viewer1", "text": "这个工作流太强了", "digg_count": 88}
                        ],
                    }
                ),
                stderr="",
            )

        res = opencli_adapter.fetch(
            "douyin",
            "https://v.douyin.com/short123/",
            {},
            include_comments=True,
            runner=ok_runner,
            which=lambda _: "/usr/local/bin/opencli",
        )
        self.assertTrue(res.ok, res.error_message)
        self.assertEqual(recorded[0], ["/usr/local/bin/opencli", "douyin", "detail", "https://v.douyin.com/short123/"])
        self.assertEqual(recorded[1], ["/usr/local/bin/opencli", "douyin", "comments", "7707934332022787343"])
        self.assertIn("## Comments", res.content)
        self.assertIn("这个工作流太强了", res.content)

        # Missing/failing comments command keeps primary detail content cleanly.
        def fail_comments_runner(cmd, **kw):
            if cmd[2] == "comments":
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unknown command 'comments'")
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": True, "data": [{"desc": "Only Detail"}]}),
                stderr="",
            )

        res_fallback = opencli_adapter.fetch(
            "douyin",
            "https://www.douyin.com/video/7707934332022787343",
            {},
            include_comments=True,
            runner=fail_comments_runner,
            which=lambda _: "/usr/local/bin/opencli",
        )
        self.assertTrue(res_fallback.ok)
        self.assertIn("Only Detail", res_fallback.content)
        self.assertIn("comments_error", res_fallback.meta)


class TestDouyinDlAdapter(unittest.TestCase):
    def test_fetch_search_and_error_classification(self) -> None:
        runner_mock = mock.Mock()
        res_missing = douyin_dl.search("q", 5, {}, runner=runner_mock, which=lambda _: None)
        self.assertFalse(res_missing.ok)
        self.assertEqual(res_missing.adapter, "douyin_dl")
        self.assertEqual(res_missing.error_code, ErrorCode.NOT_INSTALLED)
        runner_mock.assert_not_called()

        captured: list[list[str]] = []

        def fake_runner(cmd, **kw):
            captured.append(list(cmd))
            payload = {
                "schema": 1,
                "ok": True,
                "data": {"items": [{"title": "AI Comic Workflow", "author": "creator1", "likes": 8800}]},
            }
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

        res_search = douyin_dl.search("AI漫剧", 8, {}, runner=fake_runner, which=lambda _: "/usr/local/bin/douyin-dl")
        self.assertTrue(res_search.ok)
        self.assertEqual(res_search.adapter, "douyin_dl")
        self.assertEqual(captured[-1], ["/usr/local/bin/douyin-dl", "agent", "search", "AI漫剧", "--max", "8"])
        self.assertIn("AI Comic Workflow", res_search.content)

        res_fetch = douyin_dl.fetch(
            "https://www.douyin.com/video/12345",
            {},
            runner=fake_runner,
            which=lambda _: "/usr/local/bin/douyin-dl",
        )
        self.assertTrue(res_fetch.ok)
        self.assertEqual(captured[-1], ["/usr/local/bin/douyin-dl", "agent", "inspect", "https://www.douyin.com/video/12345"])

        for antibot_stdout, antibot_stderr in (
            (json.dumps({"ok": False, "error": "UPSTREAM_EMPTY"}), ""),
            ("", "Douyin rate limit triggered"),
        ):
            with self.subTest(stdout=antibot_stdout, stderr=antibot_stderr):
                res_blk = douyin_dl.search(
                    "q",
                    5,
                    {},
                    runner=lambda cmd, so=antibot_stdout, se=antibot_stderr, **kw: subprocess.CompletedProcess(
                        cmd, 1 if se else 0, stdout=so, stderr=se
                    ),
                    which=lambda _: "/usr/local/bin/douyin-dl",
                )
                self.assertFalse(res_blk.ok)
                self.assertEqual(res_blk.error_code, ErrorCode.BLOCKED_ANTIBOT)

        res_auth = douyin_dl.search(
            "q",
            5,
            {},
            runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Login required: cookies expired"),
            which=lambda _: "/usr/local/bin/douyin-dl",
        )
        self.assertFalse(res_auth.ok)
        self.assertEqual(res_auth.error_code, ErrorCode.AUTH_REQUIRED)

        res_auth_json = douyin_dl.search(
            "q",
            5,
            {},
            runner=lambda cmd, **kw: subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"schema": 1, "ok": False, "error": {"code": "LOGIN_REQUIRED", "message": "none saved"}}),
                stderr="",
            ),
            which=lambda _: "/usr/local/bin/douyin-dl",
        )
        self.assertFalse(res_auth_json.ok)
        self.assertEqual(res_auth_json.error_code, ErrorCode.AUTH_REQUIRED)

        # Normal title containing word "rate" must NOT falsely trigger BLOCKED_ANTIBOT.
        res_clean_rate_word = douyin_dl.search(
            "fps",
            5,
            {},
            runner=lambda cmd, **kw: subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": True, "data": {"items": [{"title": "60fps frame rate test"}]}}),
                stderr="",
            ),
            which=lambda _: "/usr/local/bin/douyin-dl",
        )
        self.assertTrue(res_clean_rate_word.ok)
        self.assertEqual(res_clean_rate_word.error_code, ErrorCode.OK)

        def raise_to(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=90)

        res_to = douyin_dl.fetch(
            "https://www.douyin.com/video/123",
            {},
            runner=raise_to,
            which=lambda _: "/usr/local/bin/douyin-dl",
        )
        self.assertFalse(res_to.ok)
        self.assertEqual(res_to.error_code, ErrorCode.TIMEOUT)


class TestBskAdapter(unittest.TestCase):
    def test_handoff_is_passive_sentinel_and_never_runs_subprocess(self) -> None:
        with (
            mock.patch("subprocess.run", side_effect=AssertionError("handoff MUST NOT call subprocess.run")),
            mock.patch("subprocess.Popen", side_effect=AssertionError("handoff MUST NOT call subprocess.Popen")),
        ):
            res_installed = bsk_adapter.handoff(
                "https://xiaohongshu.com/explore/123",
                {"binary": "bsk"},
                which=lambda b: "/usr/local/bin/bsk" if b == "bsk" else None,
            )
            self.assertFalse(res_installed.ok)
            self.assertEqual(res_installed.adapter, "bsk_handoff")
            self.assertEqual(res_installed.content, "")
            self.assertEqual(res_installed.error_code, ErrorCode.HUMAN_BROWSER_NEEDED)
            self.assertEqual(res_installed.action_required, "HUMAN_BROWSER")
            self.assertEqual(res_installed.meta["url"], "https://xiaohongshu.com/explore/123")
            self.assertTrue(res_installed.meta["bsk_installed"])
            self.assertIn("open --no-focus", res_installed.meta.get("hint", ""))
            self.assertNotIn("bsk read", res_installed.meta.get("hint", ""))

            res_uninstalled = bsk_adapter.handoff(
                "https://x.com/private/1",
                {},
                which=lambda _: None,
            )
            self.assertFalse(res_uninstalled.ok)
            self.assertEqual(res_uninstalled.error_code, ErrorCode.HUMAN_BROWSER_NEEDED)
            self.assertEqual(res_uninstalled.action_required, "HUMAN_BROWSER")
            self.assertFalse(res_uninstalled.meta["bsk_installed"])

    @mock.patch.object(bsk_adapter, "_RENDER_WAIT_SEC", 0)
    def test_fetch_active_invokes_bsk_open_and_closes_session_unless_interactive(self) -> None:
        runner_mock = mock.Mock()
        res_missing = bsk_adapter.fetch_active("https://example.com", {}, runner=runner_mock, which=lambda _: None)
        self.assertFalse(res_missing.ok)
        self.assertEqual(res_missing.adapter, "bsk")
        self.assertEqual(res_missing.error_code, ErrorCode.NOT_INSTALLED)
        runner_mock.assert_not_called()

        captured: list[list[str]] = []

        def fake_runner(cmd, **kw):
            captured.append(list(cmd))
            if cmd[1] == "close":
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="# Authenticated Page\n\n" + "Visible content. " * 60, stderr="")

        res_ok = bsk_adapter.fetch_active(
            "https://example.com/member",
            {"binary": "bsk", "timeout_sec": 30, "scope": "gather-test", "browser": "deadbeef"},
            runner=fake_runner,
            which=lambda _: "/usr/local/bin/bsk",
        )
        self.assertTrue(res_ok.ok)
        self.assertEqual(res_ok.adapter, "bsk")
        self.assertEqual(res_ok.error_code, ErrorCode.OK)
        self.assertEqual(
            captured[0],
            [
                "/usr/local/bin/bsk",
                "open",
                "--json",
                "--no-focus",
                "--scope",
                "gather-test",
                "--timeout-ms",
                "30000",
                "--browser",
                "deadbeef",
                "https://example.com/member",
            ],
        )
        self.assertEqual(captured[1], ["/usr/local/bin/bsk", "sync", "--json", "--full", "--scope", "gather-test"])
        self.assertEqual(captured[2], ["/usr/local/bin/bsk", "close", "--scope", "gather-test"])
        self.assertIn("Visible content.", res_ok.content)

        # Env var GATHER_BSK_BROWSER is used when cfg['browser'] is empty.
        env_captured: list[list[str]] = []

        def env_runner(cmd, **kw):
            env_captured.append(list(cmd))
            if cmd[1] == "close":
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="env page " * 120, stderr="")

        with mock.patch.dict(os.environ, {"GATHER_BSK_BROWSER": "cafebabe"}, clear=False):
            res_env = bsk_adapter.fetch_active(
                "https://example.com/env",
                {"binary": "bsk", "scope": "gather-env", "browser": ""},
                runner=env_runner,
                which=lambda _: "/usr/local/bin/bsk",
            )
        self.assertTrue(res_env.ok)
        self.assertIn("--browser", env_captured[0])
        self.assertIn("cafebabe", env_captured[0])

        # AUTH_REQUIRED keeps session open for human login.
        auth_cmds: list[list[str]] = []

        def auth_runner(cmd, **kw):
            auth_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="not logged in")

        res_auth = bsk_adapter.fetch_active(
            "https://example.com/member",
            {"scope": "gather-auth"},
            runner=auth_runner,
            which=lambda _: "/usr/local/bin/bsk",
        )
        self.assertFalse(res_auth.ok)
        self.assertEqual(res_auth.error_code, ErrorCode.AUTH_REQUIRED)
        self.assertEqual(len(auth_cmds), 1)

        res_empty = bsk_adapter.fetch_active(
            "https://example.com/member",
            {},
            runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout="  \n", stderr=""),
            which=lambda _: "/usr/local/bin/bsk",
        )
        self.assertFalse(res_empty.ok)
        self.assertEqual(res_empty.error_code, ErrorCode.EMPTY)

        to_cmds: list[list[str]] = []

        def raise_to(cmd, **kw):
            to_cmds.append(list(cmd))
            if cmd[1] == "close":
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=30)

        res_to = bsk_adapter.fetch_active(
            "https://example.com/member",
            {"timeout_sec": 30, "scope": "gather-to"},
            runner=raise_to,
            which=lambda _: "/usr/local/bin/bsk",
        )
        self.assertFalse(res_to.ok)
        self.assertEqual(res_to.error_code, ErrorCode.TIMEOUT)
        self.assertEqual(to_cmds[1], ["/usr/local/bin/bsk", "close", "--scope", "gather-to"])


if __name__ == "__main__":
    unittest.main()
