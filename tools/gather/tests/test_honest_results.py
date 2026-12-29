"""Regression tests: a run must not report success for content it did not really get."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tools.gather import rights
from tools.gather.adapters import (
    academic_api,
    bsk_adapter,
    firecrawl_cli,
    github_api,
    http_basic,
    open_media,
    opencli_adapter,
    scrapling_cli,
    ytdlp_adapter,
)
from tools.gather.adapters.base import AdapterResult, ErrorCode, login_redirect
from tools.gather.config import load_policy
from tools.gather.gather import _cmd_doctor, _handle_trace_cmd, _inspect_cookie_file
from tools.gather.guard import RateGuard
from tools.gather.router import GatherRouter
from tools.gather.telemetry import save_task_trace, summarize_review


def _ok(name: str, content: str = "# Title\n\nreal body text", **meta):
    return lambda *a, **k: AdapterResult(True, name, content, ErrorCode.OK, meta=dict(meta))


def _fail(name: str, code: ErrorCode, msg: str = "", **meta):
    return lambda *a, **k: AdapterResult(False, name, "", code, msg, meta=dict(meta))


def _proc(stdout: str = "", stderr: str = "", returncode: int = 0) -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class TestHonestResults(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        offline = mock.patch.object(http_basic.urllib.request, "urlopen", side_effect=http_basic.urllib.error.URLError("offline test"))
        offline.start()
        self.addCleanup(offline.stop)

    def _router(self, **adapters) -> GatherRouter:
        registry = {name: {"fetch": fn, "search": fn} for name, fn in adapters.items()}
        return GatherRouter(load_policy(), RateGuard(self.dir / "s.sqlite"), registry, self.dir, sleep_fn=lambda s: None)

    def _scrape(self, body: str, status: int = 200, fetch=scrapling_cli.fetch_http) -> AdapterResult:
        def runner(cmd, **_):
            Path(cmd[4]).write_text(body, encoding="utf-8")
            return _proc(stderr=f"INFO: Fetched ({status}) <GET https://e.org/x>")

        return fetch("https://e.org/x", {"binary": "scrapling"}, runner=runner, which=lambda b: "/bin/s")

    def test_error_and_stub_pages_are_not_content(self) -> None:
        page = "word " * 120
        self.assertTrue(self._scrape(page).ok)
        for body, status, code in (
            (page, 404, ErrorCode.NOT_FOUND),
            (page, 500, ErrorCode.EXEC_ERROR),
            ("![](https://e.org/loading.gif) [Sign in](https://e.org/a/very/long/login/url)", 200, ErrorCode.EMPTY),
            ("Making sure you're not a bot! " + page, 200, ErrorCode.BLOCKED_ANTIBOT),
            ("人机验证 验证失败", 200, ErrorCode.BLOCKED_ANTIBOT),
            ("正在检查浏览器以便让您访问 e.org… " + page, 200, ErrorCode.BLOCKED_ANTIBOT),
            ("正在确认你是不是机器人！" + page, 200, ErrorCode.BLOCKED_ANTIBOT),
            ("Viewing this content requires a quick verification. " + page, 200, ErrorCode.BLOCKED_ANTIBOT),
        ):
            with self.subTest(status=status, body=body[:20]):
                self.assertEqual(self._scrape(body, status).error_code, code)
        # A short but real page passes the rendered-browser step, and a long article may mention a bot check.
        self.assertTrue(self._scrape("word " * 12, fetch=scrapling_cli.fetch_stealth).ok)
        self.assertTrue(self._scrape("人机验证的原理。" + page * 10).ok)

    def test_dead_link_stops_the_chain_without_asking_for_a_login(self) -> None:
        router = self._router(
            scrapling_http=_fail("scrapling_http", ErrorCode.NOT_FOUND, "HTTP 404"),
            http_basic=_ok("http_basic"),
        )
        envs = [router.run_fetch(f"https://e.org/{i}") for i in range(4)]
        self.assertEqual((envs[0]["ok"], envs[0]["error"]["code"], len(envs[0]["attempts"])), (False, "NOT_FOUND", 1))
        self.assertIsNone(envs[0]["action_required"])
        self.assertFalse(any("review_suggested" in e for e in envs))

    def test_pdf_or_garbled_body_moves_on_to_an_adapter_that_can_read_it(self) -> None:
        for body in ("%PDF-1.4\nstream", "\ufffd" * 60):
            env = self._router(
                scrapling_http=_ok("scrapling_http", body),
                http_basic=_ok("http_basic", f"# u\n\nSource: u\n\n{body}"),
                scrapling_stealth=_fail("scrapling_stealth", ErrorCode.EMPTY),
                firecrawl_cli=_ok("firecrawl_cli"),
            ).run_fetch("https://e.org/paper.pdf")
            self.assertEqual((env["ok"], env["adapter_used"]), (True, "firecrawl_cli"))

    def test_transient_timeout_is_not_reported_as_login_or_block(self) -> None:
        own_limit = json.dumps({"ok": False, "error": {"code": "TIMEOUT", "message": "timed out after 60s"}})
        busy = lambda *a, **k: opencli_adapter.run_command(
            "x", "search", ["q"], {}, runner=lambda cmd, **_: _proc(own_limit, returncode=75), which=lambda b: b
        )
        blocked = _fail("douyin_dl", ErrorCode.BLOCKED_ANTIBOT, "UPSTREAM_EMPTY")
        router = self._router(opencli=busy, douyin_dl=blocked, bsk_handoff=bsk_adapter_handoff)
        for env in (
            router.run_fetch("https://x.com/a/status/1"),
            router.run_fetch("https://www.douyin.com/video/1"),
            router.run_search("douyin", "q"),
        ):
            self.assertEqual((env["error"]["code"], env["error"]["retry_after_sec"]), ("TIMEOUT", 45))
            self.assertIsNone(env["action_required"])

    def test_call_queued_behind_a_risk_control_hit_never_reaches_the_platform(self) -> None:
        calls: list[str] = []
        router = self._router(opencli=lambda *a, **k: calls.append("ran"))
        # The breaker trips while this call waits for its turn, i.e. after the check at the start.
        router.sleep_fn = lambda s: router.guard.trip_cooldown("xiaohongshu", 60, "risk")
        router.guard.reserve_slot("xiaohongshu", 5, 5)
        env = router.run_search("xiaohongshu", "q")
        self.assertEqual((env["error"]["code"], calls), ("COOLDOWN_ACTIVE", []))

    def test_douyin_captcha_page_asks_for_the_human_instead_of_blaming_the_backup_tool(self) -> None:
        # The captcha sits in an iframe, so upstream only reports that no cards rendered (seen 2026-12-25).
        msg = "Douyin search did not render result cards within the timeout. Open the same search in Chrome and verify login/security state before retrying."
        stuck = json.dumps({"ok": False, "error": {"code": "COMMAND_EXEC", "message": msg, "exitCode": 1}})
        opencli = lambda *a, **k: opencli_adapter.run_command(
            "douyin", "search", ["q"], {}, runner=lambda cmd, **_: _proc(stuck, returncode=1), which=lambda b: b
        )
        env = self._router(opencli=opencli, douyin_dl=_fail("douyin_dl", ErrorCode.BLOCKED_ANTIBOT)).run_search("douyin", "q")
        self.assertEqual((env["action_required"], len(env["attempts"])), ("LOGIN_REQUIRED", 1))
        self.assertIn("security state", env["error"]["message"])

    def test_human_handoff_names_the_failure_that_led_to_it(self) -> None:
        env = self._router(
            opencli=_fail("opencli", ErrorCode.EXEC_ERROR, "Browser bridge not connected"),
            bsk_handoff=bsk_adapter_handoff,
        ).run_fetch("https://x.com/a/status/1")
        self.assertEqual(env["action_required"], "HUMAN_BROWSER")
        self.assertIn("Browser bridge not connected", env["error"]["message"])

    def test_lost_content_is_reported_as_a_warning(self) -> None:
        env = self._router(arxiv=_ok("arxiv", warnings=["something was lost"])).run_search("arxiv", "q")
        self.assertEqual((env["degraded"], env["warnings"]), (True, ["something was lost"]))

        def ytdlp(cmd, **_):
            Path(cmd[cmd.index("-o") + 1]).with_name("v.info.json").write_text('{"title": "t"}')
            return _proc(stderr="WARNING: [BiliBili] Subtitles are only available when logged in.")

        res = ytdlp_adapter.fetch("https://www.bilibili.com/video/BV1", {}, channel="bilibili", runner=ytdlp, which=lambda b: b)
        self.assertIn("login cookie", res.meta["warnings"][0])

        res = opencli_adapter.fetch(
            "zhihu", "https://www.zhihu.com/question/42", {},
            runner=lambda cmd, **_: _proc(json.dumps([{"content": "a"}])), which=lambda b: b,
        )
        self.assertIn("/answer/", res.content)
        self.assertNotIn("warnings", res.meta)  # a normal page must not count as degraded

    def test_browser_capture_waits_and_reads_the_full_page(self) -> None:
        def capture(sync: SimpleNamespace) -> AdapterResult:
            replies = {"open": _proc(json.dumps({"observation": {"text": "early " * 200}})), "sync": sync, "close": _proc()}
            with mock.patch.object(bsk_adapter.time, "sleep"):
                return bsk_adapter.fetch_active("https://e.org", {}, runner=lambda cmd, **_: replies[cmd[1]], which=lambda b: b)

        full = capture(_proc(json.dumps({"observation": {"text": "whole page" * 100}})))
        self.assertEqual((full.content, full.meta.get("warnings")), ("whole page" * 100, None))
        stub = capture(_proc(json.dumps({"observation": {"text": "正在确认你是不是机器人！"}})))
        self.assertEqual((stub.ok, stub.error_code), (False, ErrorCode.EMPTY))
        partial = capture(_proc(stderr="gone", returncode=1))
        self.assertTrue(partial.ok and partial.content.startswith("early"))
        self.assertTrue(partial.meta["warnings"])

    def test_search_cards_do_not_mislead(self) -> None:
        repo = {
            "full_name": "o/r", "updated_at": "2026-12-24T00:00:00Z", "pushed_at": "2024-05-10T00:00:00Z",
            "archived": True, "description": "x" * 5000,
        }
        res = github_api.search("q", 5, {}, requester=lambda *a: (200, {}, json.dumps({"items": [repo]}).encode()))
        self.assertIn("last push 2024-05-10, archived", res.content)
        self.assertNotIn("2026-12-24", res.content)
        self.assertLess(len(res.content), 600)

        cards = [{"desc": "d", "likes": 9, "plays": 0, "comments": 0, "shares": 0}, {"desc": "e", "comments": 7}]
        text = opencli_adapter._format_opencli_markdown("douyin", "search", cards, "")
        self.assertNotIn(": 0", text)
        self.assertIn("comments: 7", text)

        posts = [{"text": "Shop now", "card": {"name": "unified_card"}}, {"text": "real", "card": {"name": "summary"}}, {"text": "plain"}]
        text = opencli_adapter._format_opencli_markdown("twitter", "search", posts, "")
        self.assertEqual(text.count("likely a paid advert"), 1)
        self.assertLess(text.index("likely a paid advert"), text.index("**real**"))

    def test_unread_x_video_is_labelled(self) -> None:
        fetch = lambda body: self._router(opencli=_ok("opencli", body)).run_fetch("https://x.com/a/status/1")
        self.assertEqual(fetch("post https://video.twimg.com/a.mp4")["media_mode"]["label_zh"], "仅看元数据")
        self.assertNotIn("media_mode", fetch("plain text post"))
        thread = '1. **text only**\n   - id: 1\n   - author: a\n2. **reply**\n   - id: 2\n   - media_urls: ["https://video.twimg.com/b.mp4"]'
        self.assertNotIn("media_mode", fetch(thread))

    def test_assets_must_be_media_and_editable(self) -> None:
        def download(content_type: str):
            body = io.BytesIO(b"bytes")
            body.headers = {"Content-Type": content_type}
            return open_media.download_asset(
                "https://archive.org/download/x/a.mp4", media_root=self.dir, run_id="r-1", source="internet_archive",
                license_label="Public Domain", opener=lambda *a, **k: body,
            )

        meta, _, msg = download("text/html; charset=utf-8")
        self.assertIsNone(meta)
        self.assertIn("not a media file", msg)
        self.assertIn("uploader_claim", download("video/mp4")[0]["usage_rights"])
        for lic in ("CC BY-ND 4.0", "CC BY-NC-ND 4.0", "cc_by_nd"):
            self.assertFalse(rights.is_open_license(lic, allow_noncommercial=True), lic)
        self.assertTrue(rights.is_open_license("CC BY-SA 4.0"))

        docs = {"response": {"docs": [{"identifier": "i", "licenseurl": "http://creativecommons.org/publicdomain/zero/1.0/"}]}}
        res = open_media.search_internet_archive("q", 1, {}, requester=lambda *a: (200, {}, json.dumps(docs).encode()))
        self.assertIn("uploader_claim", res.content)

    def test_doctor_sees_an_expired_login_behind_valid_cookies(self) -> None:
        jar = self.dir / "c.txt"
        rows = [("buvid3", 4_000_000_000), ("sid", 0), ("SESSDATA", 1_000)]
        jar.write_text("".join(f".b.com\tTRUE\t/\tTRUE\t{exp}\t{name}\tv\n" for name, exp in rows))
        self.assertFalse(_inspect_cookie_file(jar, login_cookie="SESSDATA")["login_valid"])
        self.assertTrue(_inspect_cookie_file(jar, now=500, login_cookie="SESSDATA")["login_valid"])
        self.assertFalse(_inspect_cookie_file(jar, login_cookie="LOGIN_INFO")["login_valid"])
        self.assertTrue(_inspect_cookie_file(jar, login_cookie="sid")["login_valid"])  # session cookie
        doc = _cmd_doctor(
            {"adapters": {"ytdlp": {"bilibili_cookies": str(jar), "youtube_cookies": str(jar)}}}, fast=True
        )
        self.assertFalse(doc["checks"]["~/tools/bili_cookies.txt"]["ready"])
        self.assertTrue(any("SESSDATA" in w for w in doc["warnings"]))

    def test_review_states_facts_and_trace_start_returns_lessons(self) -> None:
        runs = self.dir / "runs.jsonl"
        router = self._router(
            scrapling_http=_fail("scrapling_http", ErrorCode.EMPTY), http_basic=_fail("http_basic", ErrorCode.EMPTY),
            scrapling_stealth=_ok("scrapling_stealth"),
        )
        for i in range(4):
            router.run_fetch(f"https://e.org/{i}")
        suggestions = summarize_review(runs, self.dir / "f.jsonl")["suggestions"]
        self.assertTrue(suggestions)
        self.assertFalse(any("snippet" in s for s in suggestions))

        save_task_trace(self.dir / "traces", {"task_id": "20260101-000000-t-aaaa", "ts": 1, "agent": {"lesson": "do x"}})
        with mock.patch("tools.gather.gather._emit_json") as emit:
            _handle_trace_cmd(SimpleNamespace(trace_cmd="start", slug="t"), self.dir)
        self.assertEqual(emit.call_args.args[0]["recent_lessons"], ["do x"])

    def test_policy_lets_pages_render_and_queues_browser_calls(self) -> None:
        adapters = load_policy()["adapters"]
        # Blocking stylesheets crashed some script-heavy pages and saved no memory when measured.
        self.assertFalse(adapters["scrapling"].get("disable_resources"))
        self.assertEqual(adapters["opencli"]["max_concurrency"], 1)

    def test_firecrawl_rejects_error_pages_but_not_search_hits(self) -> None:
        def run(call, stdout: str) -> AdapterResult:
            return call({}, runner=lambda cmd, **_: _proc(stdout), which=lambda b: b)

        scrape = lambda cfg, **k: firecrawl_cli.fetch("https://e.org/x", cfg, **k)
        search = lambda cfg, **k: firecrawl_cli.search("q", 3, cfg, **k)
        page = {"markdown": "This page explains what it means when a server returned a 500", "metadata": {"statusCode": 500}}
        self.assertEqual(run(scrape, json.dumps(page)).error_message, "HTTP 500")
        self.assertTrue(run(scrape, json.dumps({**page, "metadata": {"statusCode": 200}})).ok)
        self.assertTrue(run(search, json.dumps({"data": {"web": [{"title": "Making sure you're not a bot!", "url": "u"}]}})).ok)

    def test_basic_http_reports_dead_links_and_stub_pages(self) -> None:
        def opener(req, timeout):
            raise http_basic.urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)

        self.assertEqual(http_basic.fetch("https://e.org/x", {}, opener=opener).error_code, ErrorCode.NOT_FOUND)
        # A check page without a known marker must leave the browser step its turn.
        stub = io.BytesIO(b"<body>" + b"checking " * 20 + b"</body>")
        self.assertEqual(http_basic.fetch("https://e.org/x", {}, opener=lambda *a, **k: stub).error_code, ErrorCode.EMPTY)

    def test_login_and_crash_pages_are_not_content(self) -> None:
        page = "Sign in to continue. " * 60
        for final, blocked in (
            ("https://e.org/login?next=%2Fsettings", True),
            ("https://accounts.e.org/v3/signin/identifier", True),
            ("https://e.org/users/sign_in", True),
            ("https://accounts.e.org/ServiceLogin", True),
            ("https://e.org/user-login", True),
            ("https://sso.e.org/SSOLogin", True),
            ("https://e.org/usersignin", True),
            ("https://e.org/blog-login", True),
            ("https://e.org/docs/redesign-in", False),
            ("https://e.org/api/analogin.html", False),
            ("https://e.org/index.php/Special:UserLogin", True),
            ("https://e.org/session/new", True),
            ("https://e.org/oauth2/v1/authorize?client=1", True),
            ("https://e.org/authwall?x=1", True),
            ("https://e.org/settings/session", False),
            ("https://e.org/settings/how-to-fix-login-errors", False),
        ):
            with self.subTest(final=final):
                self.assertEqual(login_redirect("https://e.org/settings", final, page), blocked)
        self.assertFalse(login_redirect("https://e.org/login", "https://e.org/login", page))  # asked for that page
        self.assertFalse(login_redirect("https://e.org/a", "https://e.org/wiki/Login", page * 5))  # an article about logins
        self.assertFalse(login_redirect("https://e.org/a", "https://e.org/blog/design-in", page))

        def runner(cmd, **_):
            Path(cmd[4]).write_text(page, encoding="utf-8")
            return _proc(stderr="INFO: Fetched (302) <GET https://e.org/s>\nINFO: Fetched (200) <GET https://e.org/login?next=s> (referer: x)")

        res = scrapling_cli.fetch_http("https://e.org/s", {}, runner=runner, which=lambda b: "/bin/s")
        self.assertEqual((res.ok, res.error_message), (False, "Redirected to a login page: https://e.org/login"))

        reply = io.BytesIO(f"<body><p>{page}</p></body>".encode())
        reply.geturl = lambda: "https://e.org/login?next=s"
        self.assertFalse(http_basic.fetch("https://e.org/s", {}, opener=lambda *a, **k: reply).ok)

        scrape = {"markdown": page, "metadata": {"statusCode": 200, "url": "https://accounts.e.org/page/login?x=1"}}
        res = firecrawl_cli.fetch("https://e.org/s", {}, runner=lambda cmd, **_: _proc(json.dumps(scrape)), which=lambda b: b)
        self.assertFalse(res.ok)

        crash = "menu Home Competitions " * 20 + "Something went wrong and this page crashed!"
        self.assertFalse(self._scrape(crash, fetch=scrapling_cli.fetch_stealth).ok)

    def test_firecrawl_one_line_stub_is_not_a_page(self) -> None:
        run = lambda text: firecrawl_cli.fetch(
            "https://e.org/x", {}, runner=lambda cmd, **_: _proc(json.dumps({"markdown": text})), which=lambda b: b
        )
        self.assertEqual(run("Parameter error").error_code, ErrorCode.EMPTY)
        self.assertTrue(run("A short but real page, for example a notice with one full sentence in it.").ok)

    def test_plain_files_stay_exactly_as_published(self) -> None:
        def served(body: str, content_type: str):
            meta = {"content_type": content_type, "plain": http_basic.is_plain_file(content_type, "https://e.org/a")}
            return lambda url, cfg: AdapterResult(True, "http_basic", body, ErrorCode.OK, meta=meta)

        exact = '{"author_email": null}'
        mangled = '{"author\\_email": null}' + " " * 5 + "x" * 500
        with mock.patch.object(http_basic, "fetch", served(exact, "application/json")):
            self.assertEqual(self._scrape(mangled).content, exact)
        with mock.patch.object(http_basic, "fetch", served("a web page", "text/html")):
            res = self._scrape(mangled)
        self.assertIn("author", res.content)  # not a plain file after all
        self.assertNotIn("warnings", res.meta)
        with mock.patch.object(http_basic, "fetch", _fail("http_basic", ErrorCode.BLOCKED_ANTIBOT)):
            self.assertIn("indentation", self._scrape(mangled).meta["warnings"][0])  # only the altered copy is left
        with mock.patch.object(http_basic, "fetch", side_effect=AssertionError("normal pages need no second request")):
            self.assertTrue(self._scrape("[Skip to content](#c) " + "word " * 120).ok)

        table = "  A    B\n  1    2\n"
        runner = lambda *a, **k: self.fail("a .txt file needs no Markdown conversion")
        with mock.patch.object(http_basic, "fetch", served(table, "text/plain")):
            res = scrapling_cli.fetch_http("https://e.org/rfc.txt", {}, runner=runner, which=lambda b: "/bin/s")
        self.assertEqual((res.adapter, res.content), ("scrapling_http", table))

        seen: list[str] = []

        def opener(req, timeout):
            seen.append(req.full_url)
            body = io.BytesIO(b"def f():\n    return 1\n")
            body.headers = {"Content-Type": "text/plain; charset=utf-8"}
            return body

        for content_type, url, plain in (
            ("text/yaml", "https://e.org/a", True),
            ("application/x-ndjson", "https://e.org/a", True),
            ("application/toml", "https://e.org/a", True),
            ("application/octet-stream", "https://e.org/a/deploy.yaml", True),
            ("application/octet-stream", "https://e.org/a/model.bin", False),
            ("text/html; charset=utf-8", "https://e.org/readme.md", False),
            ("application/xhtml+xml", "https://e.org/a", False),
            ("application/pdf", "https://e.org/a.txt", False),
        ):
            with self.subTest(content_type=content_type, url=url):
                self.assertEqual(http_basic.is_plain_file(content_type, url), plain)

        code = http_basic.fetch("https://github.com/o/r/blob/main/a/b.py", {}, opener=opener).content
        self.assertEqual(seen, ["https://raw.githubusercontent.com/o/r/main/a/b.py"])
        self.assertIn("\n    return 1", code)
        self.assertNotIn("symbolic link", code)

        for body, linked in ((b"Documentation/notes/2.0.txt", True), (b"8.3.1", False)):
            reply = io.BytesIO(body)
            reply.headers = {"Content-Type": "text/plain"}
            page = http_basic.fetch("https://github.com/o/r/blob/main/NOTES", {}, opener=lambda *a, **k: reply).content
            self.assertEqual("symbolic link" in page, linked, body)

    def test_github_thread_says_how_many_comments_are_missing(self) -> None:
        def thread(total: int, served: int, review: int = 0) -> AdapterResult:
            item = {"number": 1, "title": "t", "state": "closed", "comments": total, "review_comments": review}
            comments = [{"user": {"login": "u"}, "body": f"c{i}"} for i in range(served)]
            call = lambda url, *a: (200, {}, json.dumps(comments if "/comments" in url else item).encode())
            return github_api.fetch("https://github.com/o/r/pull/1", {}, requester=call)

        full = thread(89, 89)
        self.assertIn("c88", full.content)
        self.assertIn("## Comments (89)", full.content)
        self.assertNotIn("warnings", full.meta)
        for res, gap in (
            (thread(240, 100), "Only the oldest 100 of 240 comments are shown"),
            (thread(5, 0), "Only the oldest 0 of 5 comments are shown"),
            (thread(0, 0, review=3), "3 code review comments are not shown"),
        ):
            self.assertIn(gap, res.content)
            self.assertIn(gap, res.meta["warnings"][0])
        self.assertNotIn("## Comments", thread(0, 0).content)

    def test_search_says_when_results_are_not_what_was_asked(self) -> None:
        entry = "<entry><id>http://arxiv.org/abs/2001.00001v1</id><title>Loose hit</title></entry>"
        feed = lambda body: f'<feed xmlns="http://www.w3.org/2005/Atom">{body}</feed>'.encode()
        loose = lambda url, *a: (200, {}, feed("" if "AND" in url else entry))
        res = academic_api.search_arxiv("alpha beta", 5, {}, requester=loose)
        self.assertIn("found nothing when every word was required", res.meta["warnings"][0])
        self.assertIn("found nothing when every word was required", res.content)
        # arXiv answers 0 hits as soon as one of these words is required.
        self.assertEqual(academic_api._build_arxiv_search_expr("retrieval of code")[0], "all:retrieval AND all:code")
        self.assertEqual(academic_api._build_arxiv_search_expr("to be")[0], "all:to AND all:be")
        strict = academic_api.search_arxiv("alpha beta", 5, {}, requester=lambda *a: (200, {}, feed(entry)))
        self.assertNotIn("warnings", strict.meta)

        busy = {"error": {"code": "cirrussearch-too-busy-error", "info": "Search is currently too busy."}}
        res = open_media.search_wikimedia("q", 3, {}, requester=lambda *a: (200, {}, json.dumps(busy).encode()))
        self.assertEqual((res.error_code, "too busy" in res.error_message), (ErrorCode.EXEC_ERROR, True))
        search = lambda code: self._router(wikimedia=_fail("wikimedia", code, "too busy"), nasa=_ok("nasa")).run_search("media", "q")
        self.assertIn("wikimedia", search(ErrorCode.EXEC_ERROR)["warnings"][0])
        self.assertNotIn("warnings", search(ErrorCode.EMPTY))  # really no match there

    def test_web_search_lists_web_pages_only(self) -> None:
        reply = {"success": True, "data": {
            "tools": [{"provider": "pypi-org", "description": "Find every package"}],
            "web": [{"url": "https://e.org/a", "title": "A", "description": "word " * 100}],
        }}

        def runner(cmd, **_):
            self.assertIn("--json", cmd)
            return _proc(json.dumps(reply))

        res = firecrawl_cli.search("q", 3, {}, runner=runner, which=lambda b: b)
        self.assertNotIn("Find every package", res.content)
        self.assertEqual(res.meta["count"], 1)
        self.assertTrue(res.content.endswith("…"))  # a cut snippet looks cut
        del reply["data"]["web"]
        self.assertEqual(firecrawl_cli.search("q", 3, {}, runner=runner, which=lambda b: b).error_code, ErrorCode.EMPTY)

    def test_nasa_image_link_is_the_largest_version(self) -> None:
        link = lambda name, width: {"href": f"http://images-assets.nasa.gov/image/P/P~{name}", "width": width, "render": "image"}
        item = {"data": [{"nasa_id": "P", "title": "t", "media_type": "image"}],
                "links": [link("small.jpg", 640), link("thumb.jpg", 640), link("orig.jpg", 1760), link("orig.tif", 9000)]}
        reply = json.dumps({"collection": {"items": [item]}}).encode()
        res = open_media.search_nasa("q", 1, {}, requester=lambda *a: (200, {}, reply))
        self.assertIn("P~orig.jpg", res.content)
        self.assertIn("dimensions: 1760", res.content)

    def test_licence_of_a_repository_copy_is_not_the_papers_licence(self) -> None:
        work = {"id": "https://openalex.org/W1", "display_name": "t", "primary_location": {"license": None},
                "best_oa_location": {"license": "cc-by-nc", "version": "submittedVersion", "source": {"display_name": "HAL"}}}
        licence = lambda: academic_api._extract_openalex_fields(work)["license"]
        self.assertEqual(licence(), "cc-by-nc (only the submittedVersion copy at HAL)")
        work["best_oa_location"]["version"] = None
        self.assertEqual(licence(), "cc-by-nc (only the copy at HAL, version unknown)")
        work["best_oa_location"]["version"] = "publishedVersion"
        self.assertEqual(licence(), "cc-by-nc")
        work["primary_location"]["license"] = "cc-by"
        self.assertEqual(licence(), "cc-by")

    def test_video_page_says_what_was_not_read(self) -> None:
        def fetch(url: str, info: dict, sub: str | None = None) -> AdapterResult:
            def runner(cmd, **_):
                out = Path(cmd[cmd.index("-o") + 1])
                out.with_name("v.info.json").write_text(json.dumps({"title": "t", **info}))
                if sub:
                    out.with_name(f"v.{sub}.vtt").write_text("WEBVTT\n\n00:00.000 --> 00:01.000\nhello\n")
                return _proc()

            return ytdlp_adapter.fetch(url, {}, channel="youtube", runner=runner, which=lambda b: b)

        yt = "https://www.youtube.com/watch?v=v"
        other = fetch(yt, {"subtitles": {"ja": [{}], "es": [{}], "live_chat": [{}]}}).content
        self.assertIn("- Subtitles: not downloaded; the video offers ja, es\n", other)
        self.assertNotIn("- Subtitles:", fetch(yt, {}).content)
        self.assertIn("- Subtitles: en\n", fetch(yt, {"subtitles": {"en": [{}]}}, "en").content)
        self.assertIn("- Subtitles: en (auto-generated, may contain errors)", fetch(yt, {"language": "en"}, "en").content)
        self.assertIn("machine-translated from ko", fetch(yt, {"language": "ko"}, "zh-Hans").content)

        bili = "https://www.bilibili.com/video/BV1"
        part = fetch(bili, {"id": "BV1_p1"})
        self.assertIn("only part 1", part.meta["warnings"][0])
        self.assertIn("only part 1", part.content)
        self.assertNotIn("warnings", fetch(bili + "?p=3", {"id": "BV1_p3"}).meta)
        self.assertNotIn("warnings", fetch(bili, {"id": "BV1"}).meta)

    def test_playlist_is_listed_instead_of_read_as_one_video(self) -> None:
        def runner(cmd, **_):
            self.assertIn("--flat-playlist", cmd)
            self.assertEqual(cmd[-1], "https://www.youtube.com/playlist?list=PL1")
            return _proc('{"id": "a", "title": "First"}\n{"id": "b", "title": "Second"}\n')

        res = ytdlp_adapter.fetch("https://www.youtube.com/playlist?list=PL1", {}, runner=runner, which=lambda b: b)
        self.assertIn("a list of 2 videos, not one video", res.content)
        self.assertIn("2. **Second**", res.content)
        for path, listed in (
            ("www.youtube.com/@name", True), ("www.youtube.com/@name/videos", True), ("youtube.com/channel/UC1", True),
            ("music.youtube.com/playlist?list=PL1", True), ("www.youtube.com/watch?v=a&list=PL1", False),
            ("www.youtube.com/@name/live", False), ("www.youtube.com/shorts/a", False),
        ):
            self.assertEqual(bool(ytdlp_adapter._LIST_URL_RE.match(f"https://{path}")), listed, path)


def bsk_adapter_handoff(channel, url, cfg, **_):
    return bsk_adapter.handoff(url, {}, which=lambda b: None)


if __name__ == "__main__":
    unittest.main()
