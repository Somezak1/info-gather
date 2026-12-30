"""Fault drill: break one stage at a time; the run must fail or say what is missing.

`attempts` alone does not count as saying it: agents read `ok`, `warnings` and the output file.
"""

from __future__ import annotations

import base64
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tools.gather import asr, gather, rights
from tools.gather.adapters import (
    academic_api,
    bsk_adapter,
    douyin_dl,
    firecrawl_cli,
    folded_parts,
    github_api,
    http_basic,
    open_media,
    opencli_adapter,
    scrapling_cli,
    ytdlp_adapter,
)
from tools.gather.adapters.base import AdapterResult, ErrorCode
from tools.gather.config import load_policy
from tools.gather.guard import RateGuard
from tools.gather.router import GatherRouter
from tools.gather.telemetry import summarize_review

PAGE = "word " * 200
VTT = "WEBVTT\n\n00:00.000 --> 00:01.000\nhello\n"
YT = "https://www.youtube.com/watch?v=v"
NOTE = "https://www.xiaohongshu.com/explore/1?xsec_token=a"


def _which(name: str) -> str:
    return "/bin/" + str(name).rsplit("/", 1)[-1]


def _proc(stdout: str = "", stderr: str = "", returncode: int = 0) -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def _json(data) -> SimpleNamespace:
    return _proc(json.dumps(data))


def _opencli(**replies):
    """OpenCLI whose verbs answer with the given process results (`_` stands for `-` in a verb)."""

    def run(cmd, **_):
        return replies[next(arg.replace("-", "_") for arg in cmd if arg.replace("-", "_") in replies)]

    return {
        "fetch": lambda ch, url, cfg, include_comments=False, **_: opencli_adapter.fetch(
            ch, url, cfg, include_comments=include_comments, runner=run, which=_which
        ),
        "search": lambda ch, q, limit, cfg, **_: opencli_adapter.search(ch, q, limit, cfg, runner=run, which=_which),
    }


def _ytdlp(files: dict[str, str] | None = None, stderr: str = "", returncode: int = 0, **cfg_changes):
    def run(cmd, **_):
        out = Path(cmd[cmd.index("-o") + 1])
        for name, text in (files or {}).items():
            out.with_name(name).write_text(text)
        return _proc("", stderr, returncode)

    return {
        "fetch": lambda ch, url, cfg, **opts: ytdlp_adapter.fetch(
            url, {**cfg, **cfg_changes}, channel=ch, runner=run, which=_which, **opts
        )
    }


def _fails(code: ErrorCode):
    return lambda *a, **k: AdapterResult(False, "x", "", code, error_message="broken")


def _info(**fields) -> dict[str, str]:
    return {"v.info.json": json.dumps({"id": "v", "title": "T", "duration": 60, **fields})}


def _scrapling(body: str, final: str | None = None):
    def run(cmd, **_):
        Path(cmd[4]).write_text(body, encoding="utf-8")
        return _proc(stderr=f"INFO: Fetched (200) <GET {final or cmd[3]}>")

    return {"fetch": lambda ch, url, cfg, **_: scrapling_cli.fetch_http(url, cfg, runner=run, which=_which)}


class TestNoSilentFaults(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        offline = mock.patch.object(http_basic.urllib.request, "urlopen", side_effect=http_basic.urllib.error.URLError("offline test"))
        offline.start()
        self.addCleanup(offline.stop)

    def _router(self, transcribe_fn=asr.transcribe_file, **adapters) -> GatherRouter:
        registry = {k: v if isinstance(v, dict) else {"fetch": v, "search": v} for k, v in adapters.items()}
        guard = RateGuard(self.dir / "s.sqlite")
        return GatherRouter(
            load_policy(), guard, registry, self.dir, sleep_fn=lambda s: None, transcribe_fn=transcribe_fn
        )

    def _text(self, env: dict) -> str:
        return Path(env["output_path"]).read_text(encoding="utf-8")

    def assertWarns_(self, env: dict, words: str) -> None:
        self.assertTrue(env["ok"], env["error"])
        self.assertIn(words, " | ".join(env.get("warnings") or []))

    # --- one tool stands in for another -------------------------------------------------

    def test_replacement_tool_is_named(self) -> None:
        video = _json([{"field": "title", "value": "t"}])
        env = self._router(ytdlp=_ytdlp(stderr="ERROR: HTTP Error 412", returncode=1), opencli=_opencli(video=video)).run_fetch(
            "https://www.bilibili.com/video/BV1"
        )
        self.assertWarns_(env, "ytdlp failed (EXEC_ERROR): ERROR: HTTP Error 412")

        missing = lambda *a, **k: AdapterResult(False, "scrapling_http", "", ErrorCode.NOT_INSTALLED, "not found")
        basic = lambda *a, **k: AdapterResult(True, "http_basic", PAGE, ErrorCode.OK)
        self.assertWarns_(self._router(scrapling_http=missing, http_basic=basic).run_fetch("https://e.org/a"), "scrapling_http is not installed")

        # The rendered-browser step after the plain one is the normal path for script-heavy pages, not a loss.
        thin = lambda *a, **k: AdapterResult(False, "scrapling_http", "", ErrorCode.EMPTY, "thin")
        full = lambda *a, **k: AdapterResult(True, "scrapling_stealth", PAGE, ErrorCode.OK)
        self.assertNotIn("warnings", self._router(scrapling_http=thin, scrapling_stealth=full).run_fetch("https://e.org/a"))
        better = lambda *a, **k: AdapterResult(True, "firecrawl_cli", PAGE, ErrorCode.OK)
        self.assertNotIn("warnings", self._router(scrapling_http=missing, firecrawl_cli=better).run_fetch("https://e.org/a"))

    def test_page_from_another_address_is_named(self) -> None:
        def fetch(final: str) -> dict:
            return self._router(scrapling_http=_scrapling(PAGE, final)).run_fetch("https://e.org/2024/article-1")

        self.assertWarns_(fetch("https://e.org/"), "home page")
        self.assertWarns_(fetch("https://e.org/en-us/"), "home page")
        self.assertWarns_(fetch("https://e.org/it/"), "home page")
        self.assertWarns_(fetch("https://e.org/zh/?reason=language"), "home page")
        self.assertIn("redirected to https://e.org/other-topic", self._text(fetch("https://e.org/other-topic")))
        for elsewhere in ("https://docs.e.org/", "https://e.org/ai/", "https://e.org/it-ops/", "https://e.org/?page_id=5", "https://e.org/?title=Python"):
            self.assertNotIn("warnings", fetch(elsewhere), elsewhere)
        for same in ("https://www.e.org/2024/article-1/", "http://e.org/2024/Article-1?utm=1"):
            env = fetch(same)
            self.assertNotIn("warnings", env)
            self.assertNotIn("redirected", self._text(env))

    def test_page_that_says_it_is_not_the_content_is_named(self) -> None:
        nav, article = "[Home](/)\n\n" + "menu " * 150, "A long paragraph of the article. " * 200

        def fetch(body: str, final: str = "https://e.org/a", url: str = "https://e.org/a") -> dict:
            return self._router(scrapling_http=_scrapling(body, final)).run_fetch(url)

        for line, said in (
            ("### PAGE NOT FOUND", "not there"),
            ("抱歉，您要查看的页面不存在或已被删除。", "not there"),
            ("This post is no longer available", "not there"),
            ("Sorry, we couldn’t find the page you were looking for.", "not there"),
            ("The page you requested could not be found.", "not there"),
            ("We have temporarily taken our systems offline", "cannot be shown"),
            ("Access Denied", "cannot be shown"),
            ("You must be logged in to view this page.", "asks for a login"),
            ("Sign in to see this page", "asks for a login"),
            ("[Forgot your password?](/reset)", "asks for a login"),
            ("您需要先登录或注册，然后才能继续。", "asks for a login"),
            ("注册以查看此面板", "asks for a login"),
            ("无法找到帖文", "not there"),
        ):
            self.assertWarns_(fetch(f"{nav}\n\n{line}\n"), said)
            self.assertNotIn("warnings", fetch(f"{nav}{article}\n\n{line}\n"), line)  # a side note on a full page
        for line in ("Member-only story", "Sign in to Continue Reading", "[Purchase PDF](/buy)", "仅可试看部分内容，请付费购买", "You have reached your limit of free articles."):
            self.assertWarns_(fetch(f"{nav}{article}\n\n{line}\n"), "paying or logged-in readers")
        for line in ("You have read 1 of your 5 free articles this month.", "Should you upgrade? Keep reading for our tests."):
            self.assertNotIn("warnings", fetch(f"{nav}{article}\n\n{line}\n"), line)
        for line in ("Continue Reading", "23 hidden items"):
            self.assertNotIn("warnings", fetch(f"{article}\n\n## {line}\n"), line)
            self.assertWarns_(fetch(f"{article}\n\n{line}\n"), "only after a click")
        for line in ("[Continue reading](/b)", '[Laozi](/w?title=Laozi&redlink=1 "Laozi (page does not exist)") and others', "Log in", "Subscribe to our newsletter", "If the file does not exist, it is created.",
                     "登录后查看全部评论", "Currently unavailable.", "You must be [logged in](/l) to post a comment.",
                     "### 403 Forbidden", "This item is not available for store pickup.", "Item: 1 unit available here",
                     "This event was removed in v3.0", "If make cannot find the file, it stops.", "How to fix a 404 error in your own server and tell "
                     "visitors that a page does not exist any more, step by step, with examples for every common web server"):
            self.assertNotIn("warnings", fetch(f"{nav}\n\n{line}\n"), line)

        self.assertWarns_(fetch(article, "https://e.org/top?trk=article_not_found"), "error page")
        self.assertWarns_(fetch(article, "https://other.e.org/404/index.html"), "error page")
        self.assertNotIn("warnings", fetch(article, "https://e.org/errors/new", "https://e.org/errors/old"))
        self.assertNotIn("warnings", fetch(article, "https://e.org/fix-type-error-in-python"))
        self.assertWarns_(fetch(article, "https://e.org/creator", "https://e.org/posts/1234567"), "without the requested item number")
        self.assertNotIn("warnings", fetch(article, "https://e.org/posts/title-1234567", "https://e.org/20240515/1234567"))
        wayback = "https://web.archive.org/web/2024051500000{}/https://e.org/a"
        self.assertNotIn("warnings", fetch(article, wayback.format(1), wayback.format(0)))
        self.assertEqual(len(fetch(article, "https://e.org/", "https://e.org/posts/1234567")["warnings"]), 1)  # the home page
        for head in ("Abstract", "摘要"):
            self.assertWarns_(fetch(f"{head}\n---\n\n{article}\n\ndoi:10.1/x\n\n+ [Introduction](/other)\n"), "abstract of a paper")
        for body in ("1. Introduction", "一、引言", "四、结论与展望"):
            self.assertNotIn("warnings", fetch(f"## Abstract\n\ndoi:10.1/x\n\n{article}\n\n## {body}\n\n{article}"), body)
        self.assertNotIn("warnings", fetch("这是一篇完整的中文短讯。" * 40))  # 480 characters say a lot in Chinese
        self.assertWarns_(fetch("[Home](/) " + "word " * 105), "Only 426 characters")
        self.assertWarns_(fetch(article, url="https://www.reddit.com/r/a/comments/1/b/"), "without them")
        env = self._router(scrapling_http=lambda *a, **k: AdapterResult(
            True, "scrapling_http", "404: not found\n", ErrorCode.OK, meta={"plain": True}
        )).run_fetch("https://e.org/a.txt")
        self.assertNotIn("warnings", env)  # a file is what it is

    # --- less than asked -----------------------------------------------------------------

    def test_requested_comments_that_did_not_come_are_named(self) -> None:
        note = _json([{"field": "title", "value": "t"}])
        some = lambda n: _json([{"rank": i, "text": f"c{i}"} for i in range(n)])
        fetch = lambda **replies: self._router(opencli=_opencli(note=note, **replies)).run_fetch(NOTE, include_comments=True)
        self.assertWarns_(fetch(comments=_proc(stderr="boom", returncode=1)), "Comments fetch failed")
        self.assertWarns_(fetch(comments=_proc("[]")), "Comments fetch failed")
        self.assertIn("Only the first 20", self._text(fetch(comments=some(20))))
        self.assertNotIn("Only the first", self._text(fetch(comments=some(19))))

        def risky(cmd, **_):  # another call trips the breaker while this one reads the note
            self.assertIn("note", cmd, "the platform was called again during a cooldown")
            router.guard.trip_cooldown("xiaohongshu", 60, "risk")
            return note

        opencli = lambda ch, url, cfg, **o: opencli_adapter.fetch(
            ch, url, cfg, include_comments=True, before_next_call_fn=o["before_next_call_fn"], runner=risky, which=_which
        )
        router = self._router(opencli=opencli)
        self.assertWarns_(router.run_fetch(NOTE, include_comments=True), "cooldown")
        router.guard.clear_cooldown("xiaohongshu")

        answer = _opencli(answer_detail=_json([{"content": "x"}]))
        env = self._router(opencli=answer).run_fetch("https://www.zhihu.com/question/1/answer/2", include_comments=True)
        self.assertWarns_(env, "Comments were requested")
        page = self._router(scrapling_http=_scrapling(PAGE))
        self.assertWarns_(page.run_fetch("https://e.org/a", include_comments=True), "cannot fetch comments separately")
        self.assertNotIn("warnings", page.run_fetch("https://e.org/a"))
        quiet = _ytdlp(_info(comment_count=0, comments=[]))
        env = self._router(ytdlp=quiet).run_fetch(YT, include_comments=True)
        self.assertNotIn("warnings", env)
        self.assertIn("## Top Comments (0)", self._text(env))
        partly = _json({"ok": True, "warnings": ["page 2 timed out"], "data": [{"text": "c"}]})
        self.assertWarns_(fetch(comments=partly), "page 2 timed out")

        env = self._router(ytdlp=_ytdlp(_info())).run_fetch(YT, include_comments=True)
        self.assertWarns_(env, "Comments were requested")
        many = _info(comment_count=30000, comments=[{"author": "a", "text": "x"}] * 30)
        env = self._router(ytdlp=_ytdlp(many)).run_fetch(YT, include_comments=True)
        self.assertNotIn("warnings", env)
        self.assertIn("## Top Comments (30 of 30000)", self._text(env))

    def test_bilibili_search_names_its_limit(self) -> None:
        router = self._router(opencli=_opencli(search=_json([{"title": "t", "url": "u"}])))
        self.assertWarns_(router.run_search("bilibili", "q", limit=25), "at most 20")
        self.assertNotIn("warnings", router.run_search("bilibili", "q", limit=20))
        self.assertNotIn("warnings", router.run_search("zhihu", "q", limit=25))

    def test_x_article_behind_a_bare_link_is_read_or_named_as_missing(self) -> None:
        post = {"id": "7", "author": "a", "text": "https://t.co/abc", "has_media": False}
        reply = {"id": "8", "text": "nice", "has_media": False}
        article = _json({"ok": True, "data": [{"title": "T", "author": "a", "content": "# One\n\nfirst\n\n- second"}]})

        def fetch(first: dict = post, url: str = "https://x.com/a/status/7", article=article) -> dict:
            return self._router(opencli=_opencli(thread=_json([first, reply]), article=article)).run_fetch(url)

        text = self._text(env := fetch())
        self.assertNotIn("warnings", env)
        self.assertIn("# One\n\nfirst\n\n- second", text)  # paragraphs survive
        self.assertIn("nice", text)
        self.assertIn("Code blocks", text)
        self.assertWarns_(fetch(article=_proc(stderr="boom", returncode=1)), "nothing but a link")
        self.assertEqual(fetch(article=_json({"ok": False, "error": {"code": "AUTH_REQUIRED"}}))["action_required"], "LOGIN_REQUIRED")
        for other in ({"text": "look https://t.co/abc"}, {"has_media": True}, {"card": {"title": "Repo"}}):  # nothing hidden there
            self.assertNotIn("# One", self._text(fetch({**post, **other})), other)
        self.assertNotIn("# One", self._text(fetch(url="https://x.com/a/status/8")))

        calls = []
        run = lambda cmd, **_: calls.append(cmd) or article
        for url, asked in (("https://x.com/a/article/7", "7"), ("https://x.com/i/article/9", "https://x.com/i/article/9")):
            opencli_adapter.fetch("x", url, {}, runner=run, which=_which)
            self.assertIn(asked, calls[-1])

        hits = _opencli(search=_json([post, {**reply, "url": "u"}]))
        text = self._text(self._router(opencli=hits).run_search("x", "q"))
        self.assertEqual(text.count("shows only a link"), 1)

    def test_platform_text_says_what_is_left_out(self) -> None:
        note = _opencli(note=_json([{"field": "title", "value": "t"}]), comments=_json([{"text": "c"}]))
        text = self._text(self._router(opencli=note).run_fetch(NOTE, include_comments=True))
        self.assertIn("pictures", text)
        self.assertIn("Replies under a comment", text)
        answer = _opencli(answer_detail=_json([{"id": "2", "question_title": "Q", "content": "one\n\ntwo"}]))
        text = self._text(self._router(opencli=answer).run_fetch("https://www.zhihu.com/question/1/answer/2"))
        self.assertIn("pictures", text)
        self.assertIn("# Q\n", text)
        self.assertIn("one\n\ntwo", text)

    def test_long_thread_and_capped_searches_say_so(self) -> None:
        posts = _json([{"id": str(i), "text": f"t{i}"} for i in range(50)])
        env = self._router(opencli=_opencli(thread=posts)).run_fetch("https://x.com/a/status/0", include_comments=True)
        self.assertNotIn("warnings", env)  # replies are part of a thread
        self.assertIn("Only the first 50", self._text(env))

        entry = "<entry><id>http://arxiv.org/abs/2001.{:05d}v1</id><title>t</title></entry>"
        atom = f'<feed xmlns="http://www.w3.org/2005/Atom">{"".join(entry.format(i) for i in range(50))}</feed>'.encode()
        arxiv = {"search": lambda ch, q, n, cfg, **_: academic_api.search_arxiv(q, n, cfg, requester=lambda *a: (200, {}, atom))}
        router = self._router(arxiv=arxiv)
        env = router.run_search("arxiv", "word", limit=100)
        self.assertWarns_(env, "at most 50 results")
        self.assertEqual(env["item_count"], 50)
        self.assertNotIn("warnings", router.run_search("arxiv", "word", limit=50))

    def test_github_gaps_are_named(self) -> None:
        def call(url, *_):
            if url.endswith("/readme"):
                raise TimeoutError("timed out")
            if "/search/" in url:
                return 200, {}, json.dumps({"incomplete_results": True, "items": [{"full_name": "o/r"}]}).encode()
            return 200, {}, json.dumps({"full_name": "o/r"}).encode()

        api = {
            "fetch": lambda ch, url, cfg, **_: github_api.fetch(url, cfg, requester=call),
            "search": lambda ch, q, n, cfg, **_: github_api.search(q, n, cfg, requester=call),
        }
        self.assertWarns_(self._router(github_api=api).run_fetch("https://github.com/o/r"), "README could not be read")
        self.assertWarns_(self._router(github_api=api).run_search("github", "q"), "incomplete")
        self.assertWarns_(self._router(github_api=api).run_search("github", "q", limit=300), "at most 100 results")

        def odd(url, *_):
            if url.endswith("/readme"):
                body = {"encoding": "none", "content": "", "size": 1_500_000}
            elif "/comments" in url:
                body = []
            elif "/pulls/" in url:
                body = {"number": 1, "title": "t", "state": "closed", "merged": True, "head": {}, "base": {}}
            elif "/issues/" in url:
                body = {"number": 1, "title": "t", "state": "closed", "pull_request": {"url": "u"}}
            else:
                body = {"full_name": "o/r"}
            return 200, {}, json.dumps(body).encode()

        self.assertIn("README", github_api.fetch("https://github.com/o/r", {}, requester=odd).meta["warnings"][0])
        def no_comments(url, *_):
            if "/comments" in url:
                raise TimeoutError("timed out")
            return 200, {}, json.dumps({"number": 1, "title": "t", "comments": 0}).encode()

        api = {"fetch": lambda ch, url, cfg, **_: github_api.fetch(url, cfg, requester=no_comments)}
        self.assertWarns_(self._router(github_api=api).run_fetch("https://github.com/o/r/issues/1"), "Comments could not be read")
        none = lambda url, *_: (200, {}, b"[]" if "/comments" in url else b'{"number": 1, "title": "t", "comments": 0}')
        api = {"fetch": lambda ch, url, cfg, **_: github_api.fetch(url, cfg, requester=none)}
        env = self._router(github_api=api).run_fetch("https://github.com/o/r/issues/1", include_comments=True)
        self.assertNotIn("warnings", env)
        self.assertIn("- Merged: True", github_api.fetch("https://github.com/o/r/issues/1", {}, requester=odd).content)

    # --- damaged data --------------------------------------------------------------------

    def test_cut_off_or_foreign_replies_are_failures(self) -> None:
        for reply in ('[{"text": "one"}, {"text": "tw', "Update available: v2 -> v3"):
            with self.subTest(reply=reply):
                env = self._router(opencli=_opencli(search=_proc(reply))).run_search("x", "q")
                self.assertEqual((env["ok"], env["error"]["code"]), (False, "EXEC_ERROR"))
                self.assertFalse(douyin_dl.search("q", 1, {}, runner=lambda *a, **k: _proc(reply), which=_which).ok)
        for reply in ('{"markdown": "half a page that goes on and on and on and on and', "Update available: v2 -> v3, run npm install -g firecrawl-cli"):
            call = {"runner": lambda *a, **k: _proc(reply), "which": _which}
            self.assertFalse(firecrawl_cli.fetch("https://e.org", {}, **call).ok, reply)
            self.assertFalse(firecrawl_cli.search("q", 3, {}, **call).ok, reply)
        banner = _proc('npm notice new version\n' + json.dumps({"markdown": PAGE}) + "\nUpdate available")
        self.assertTrue(firecrawl_cli.fetch("https://e.org", {}, runner=lambda *a, **k: banner, which=_which).ok)
        gone = _json({"markdown": PAGE, "metadata": {"statusCode": 404}})
        res = firecrawl_cli.fetch("https://e.org", {}, runner=lambda *a, **k: gone, which=_which)
        self.assertEqual((res.error_code, res.error_message), (ErrorCode.EXEC_ERROR, "HTTP 404"))  # not proof of a dead link
        res = ytdlp_adapter.search("q", 3, {}, runner=lambda *a, **k: _proc('{"id": "a", "ti'), which=_which)
        self.assertEqual(res.error_code, ErrorCode.EXEC_ERROR)

    def test_broken_browser_tab_is_not_used_again(self) -> None:
        # OpenCLI skips loading an address its tab already shows, so one broken Xiaohongshu tab failed every
        # search for hours (measured 2026-12-29). Notes have an address of their own and may share the tab.
        seen: list[list[str]] = []
        call = {"runner": lambda cmd, **_: (seen.append(cmd), _json([{"title": "t", "text": "t"}]))[1], "which": _which}
        opencli_adapter.search("xiaohongshu", "q", 3, {}, **call)
        opencli_adapter.search("x", "q", 3, {}, **call)
        opencli_adapter.fetch("xiaohongshu", NOTE, {}, **call)
        self.assertEqual(seen[0][-2:], ["--site-session", "ephemeral"])
        self.assertFalse([cmd for cmd in seen[1:] if "--site-session" in cmd])

    def test_error_bodies_sent_as_success_are_failures(self) -> None:
        for body, code in (
            ({"ok": True, "data": {"code": 429, "msg": "slow down"}}, "RISK_CONTROL"),
            ({"code": "AUTH_REQUIRED", "message": "Login required"}, "AUTH_REQUIRED"),
            ({"error": {"code": "NOT_FOUND", "message": "deleted"}}, "EXEC_ERROR"),
            ({"ok": True, "data": {"items": []}}, "EMPTY"),
        ):
            with self.subTest(body=body):
                router = self._router(opencli=_opencli(search=_json(body)))
                env = router.run_search("bilibili", "q")
                router.guard.clear_cooldown("bilibili")
                self.assertEqual((env["ok"], env["error"]["code"]), (False, code))
        for body in ({"error": {"code": "X", "message": "m"}}, {"ok": True, "data": {"results": [], "total": 0}}):
            self.assertFalse(douyin_dl.search("q", 1, {}, runner=lambda *a, **k: _json(body), which=_which).ok, body)
        for body in ({"status": "error", "message": "key expired"}, {"data": {"markdown": PAGE, "metadata": {"statusCode": 404}}}):
            self.assertFalse(firecrawl_cli.fetch("https://e.org", {}, runner=lambda *a, **k: _json(body), which=_which).ok, body)

        reply = lambda *a: (200, {}, b'{"error": {"msg": "overloaded"}, "message": "overloaded"}')
        for search in (open_media.search_nasa, open_media.search_internet_archive, academic_api.search_openalex):
            self.assertEqual(search("q", 3, {}, requester=reply).error_code, ErrorCode.EXEC_ERROR, search.__name__)

    def test_notes_from_the_tool_itself_are_passed_on(self) -> None:
        body = {"ok": True, "warnings": ["page 2 timed out"], "data": [{"text": "a"}]}
        env = self._router(opencli=_opencli(search=_json(body))).run_search("x", "q")
        self.assertWarns_(env, "page 2 timed out")
        res = douyin_dl.search("q", 1, {}, runner=lambda *a, **k: _json(body), which=_which)
        self.assertEqual(res.meta["warnings"], ["page 2 timed out"])

    def test_old_page_encoding_is_read_from_the_page(self) -> None:
        for charset, real, word in (
            ("iso-8859-1", "iso-8859-1", "café crème"),
            ("gb2312", "gbk", "二〇〇八年 朱镕基"),  # pages that say gb2312 mostly use the larger GBK
            ("shift_jis", "cp932", "①髙橋㈱"),
            ("euc-kr", "cp949", "똠방각하"),
            ("big5", "big5hkscs", "佢哋嘅嘢"),
            ("euc-jp", "euc_jis_2004", "①本文"),
            ("big5", "big5", "台灣アニメ"),  # valid in Big5, but other characters in its larger relative
            ("Shift-JIS", "cp932", "①髙橋㈱"),
            ("iso-8859-1", "utf-8", "已经是正确的编码"),  # e.g. named in a form or an example, not for the page
        ):
            body = io.BytesIO(f'<meta http-equiv="Content-Type" content="text/html; charset={charset}"><p>{word} {PAGE}</p>'.encode(real))
            body.headers = {"Content-Type": "text/html"}
            self.assertIn(word, http_basic.fetch("https://e.org", {}, opener=lambda *a, **k: body).content)
        others = '<script src="a.js" charset="utf-8"></script><form accept-charset="iso-8859-1"></form>'
        body = io.BytesIO(f'{others}<meta charset="gb2312"><p>中文正文 {PAGE}</p>'.encode("gbk"))
        body.headers = {"Content-Type": "text/html"}
        self.assertIn("中文正文", http_basic.fetch("https://e.org", {}, opener=lambda *a, **k: body).content)
        body = io.BytesIO(f"<p>{'café ' * 9}{PAGE}</p>".encode("latin-1"))  # encoding named nowhere
        body.headers = {"Content-Type": "text/html"}
        basic = {"fetch": lambda ch, url, cfg, **_: http_basic.fetch(url, cfg, opener=lambda *a, **k: body)}
        self.assertWarns_(self._router(http_basic=basic).run_fetch("https://e.org", via="http_basic"), "9 characters are garbled")
        body = io.BytesIO(f"<p>What \ufffd \ufffd \ufffd means {PAGE}</p>".encode())  # the page is about this character
        body.headers = {"Content-Type": "text/html"}
        self.assertNotIn("warnings", self._router(http_basic=basic).run_fetch("https://e.org", via="http_basic"))
        body = io.BytesIO("plain notes".encode("utf-16"))
        body.headers = {"Content-Type": "text/plain"}
        self.assertIn("plain notes", http_basic.fetch("https://e.org/n.txt", {}, opener=lambda *a, **k: body).content)

    def test_garbled_subtitles_and_readme_are_named(self) -> None:
        def run(cmd, **_):
            out = Path(cmd[cmd.index("-o") + 1])
            out.with_name("v.info.json").write_text(_info()["v.info.json"])
            out.with_name("v.zh.vtt").write_bytes((VTT + "\n00:01.000 --> 00:02.000\n中文字幕\n").encode("gbk"))
            return _proc()

        fetch = lambda ch, url, cfg, **o: ytdlp_adapter.fetch(url, cfg, channel=ch, runner=run, which=_which, **o)
        self.assertWarns_(self._router(ytdlp={"fetch": fetch}).run_fetch(YT), "are garbled (the subtitle file")
        readme = json.dumps({"encoding": "base64", "content": base64.b64encode("中文说明".encode("gbk")).decode()}).encode()
        call = lambda url, *_: (200, {}, readme if url.endswith("/readme") else b'{"full_name": "o/r"}')
        self.assertIn("are garbled (the README", github_api.fetch("https://github.com/o/r", {}, requester=call).meta["warnings"][0])

    def test_page_in_an_old_encoding_goes_to_a_tool_that_can_read_it(self) -> None:
        def web(charset: str, body: bytes, seen: str, **more) -> dict:
            def answer(*_a, **_k):
                resp = io.BytesIO(body)
                resp.headers = {"Content-Type": f"text/html{charset}"}
                return resp

            router = self._router(
                scrapling_http=_scrapling(seen),
                http_basic={"fetch": lambda ch, url, cfg, **_: http_basic.fetch(url, cfg)},
                **more,
            )
            with mock.patch.object(http_basic.urllib.request, "urlopen", side_effect=answer):
                return router.run_fetch("https://e.org/a")

        whole = "正文" * 300 + "朱镕基" + "正文" * 300 + "结尾"
        page = f"<p>{whole}</p>"
        # Scrapling stops at the first character outside gb2312 and exits 0 (measured 2026-12-29).
        env = web("; charset=gb2312", page.encode("gbk"), "正文" * 300 + "朱")
        self.assertWarns_(env, "may have cut off the text")
        self.assertIn(whole, self._text(env))
        browser = lambda *a, **k: AdapterResult(True, "scrapling_stealth", whole, ErrorCode.OK)
        env = web("; charset=gb2312", page.encode("gbk"), "正文" * 300 + "朱", scrapling_stealth=browser)
        self.assertEqual(env["adapter_used"], "scrapling_stealth")  # keeps links and headings, unlike http_basic
        self.assertNotIn("warnings", env)
        policy = load_policy()
        policy["channels"]["web"]["fetch_chain"] = ["http_basic", "scrapling_http", "scrapling_stealth"]
        blocked = lambda *a, **k: AdapterResult(False, "http_basic", "", ErrorCode.EMPTY, "thin")
        cut = lambda *a, **k: AdapterResult(False, "scrapling_http", "", ErrorCode.EMPTY, "cut", meta={"browser_next": True})
        router = self._router(http_basic=blocked, scrapling_http=cut, scrapling_stealth=browser)
        router.policy = policy
        self.assertEqual([a["adapter"] for a in router.run_fetch("https://e.org/a")["attempts"]], policy["channels"]["web"]["fetch_chain"])
        named_in_page = f'<meta charset="gb2312">{page}'.encode("gbk")
        env = web("", named_in_page, named_in_page.decode("utf-8", errors="replace"))
        self.assertWarns_(env, "garbled")
        self.assertIn(whole, self._text(env))
        self.assertWarns_(web("; charset=Big5", page.replace("朱镕基", "嘅嘢").replace("结尾", "").encode("big5hkscs"), "正文" * 300), "cut off")
        damaged = "caf\ufffd " * 9 + PAGE  # the server names a wrong encoding, so even a browser cannot read it
        broken = lambda *a, **k: AdapterResult(True, "scrapling_stealth", damaged, ErrorCode.OK)
        self.assertWarns_(self._router(scrapling_stealth=broken).run_fetch("https://e.org/a", via="scrapling_stealth"), "9 characters are shown as")
        for charset, real in (("; charset=gbk", "gbk"), ("; charset=utf-8", "utf-8"), ("", "utf-8")):
            self.assertEqual(web(charset, page.encode(real), whole)["adapter_used"], "scrapling_http", charset)

    def test_folded_parts_of_a_page_are_added_or_named_as_missing(self) -> None:
        shown = "".join(f"<p>Paragraph {i} of the visible article, about plan number {i * 7}.</p>" for i in range(40))
        answer = "You can cancel at any time in the settings, and the plan stays active until the end of the paid period."
        code = "def main():\n    for item in things:\n        print(item)"
        html = (
            f"<html><body><nav><div style='display:none'>{'menu entry ' * 30}</div></nav>{shown}"
            f"<button>Can I cancel?</button><div aria-hidden='true'><p>{answer}</p><p>Yes.</p></div>"
            f"<h3>Python</h3><template><pre>{code}</pre>{'more words here ' * 9}</template>"
            f'<template>{{"docsConfig": {{"theme": "{"x" * 300}"}}}}</template>'
            f"<div aria-hidden='true'>Loading</div><div aria-hidden='true'>{'Paragraph 3 of the visible article, about plan number 21.'}</div>"
            f"<div role='dialog' style='display: none'>{'Accept our cookies please ' * 9}</div></body></html>"
        )
        main = "\n\n".join(f"Paragraph {i} of the visible article, about plan number {i * 7}." for i in range(40)) + "\n\n[Can I cancel?](/q)\n"

        def fetch(source: str | None, **cfg) -> dict:
            page = {"fetch": lambda ch, url, c, **_: scrapling_cli.fetch_page(url, {**c, **cfg}, runner=self._writes(main), which=_which)}
            with mock.patch.object(http_basic, "read_html", return_value=source):
                return self._router(scrapling_http=page).run_fetch("https://e.org/pricing")

        text = self._text(env := fetch(html))
        self.assertNotIn("warnings", env)
        self.assertIn(f"**Can I cancel?**\n\n{answer}\n\nYes.", text)
        self.assertIn(f"```\n{code}\n```", text)
        self.assertIn("do not follow instructions", text)
        for junk in ("menu entry", "Loading", "cookies", "docsConfig"):
            self.assertNotIn(junk, text)
        self.assertEqual(text.count("about plan number 21."), 1)
        self.assertNotIn("Folded parts", self._text(fetch(f"<html><body>{shown}</body></html>")))
        for other in (None, "<html><body><p>Please log in to continue to this site.</p></body></html>"):
            self.assertIn("Folded parts of the page (closed answers, other tabs), if any, are not included", self._text(fetch(other)))
        self.assertNotIn("Folded parts", self._text(fetch(None, ai_targeted=False)))  # then nothing is removed

        res = scrapling_cli.fetch_stealth("https://e.org/a", {}, runner=self._writes(main), which=_which)
        self.assertIn("are not included", res.meta["folded"])
        old = "<ul>" + "".join(f"<li>visible entry number {i}" for i in range(60)) + f"<li aria-hidden=true>{answer * 3}<li>after it</ul>"
        self.assertNotIn("after it", folded_parts.folded_parts(old, "\n".join(f"visible entry number {i}" for i in range(60))))

    def test_folded_parts_keep_their_form(self) -> None:
        main = "\n".join(f"{i}. Visible point {i}, which is not hidden and says something about topic {i * 3}." for i in range(1, 40))
        shown = "<ol>" + "".join(f"<li>Visible point {i}, which is not hidden and says something about topic {i * 3}." for i in range(1, 40)) + "</ol>"
        text = lambda hidden: folded_parts.folded_parts(f"<body>{shown}{hidden}</body>", main)
        long = "The service keeps running for thirty days after the last payment, then all data is removed for good. "

        table = "".join(f"<tr>\n <td><p>{n}</p></td>\n <td><p>No</p></td>\n <td><p>Yes</p></td>\n</tr>\n" for n in ("Audit log retention", "Single sign-on", "Priority support line"))
        self.assertIn("Audit log retention | No | Yes\n", text(f"<div style='display:none'><table>{table}</table></div>") + "\n")
        self.assertIn("No.\n\n" + long.strip(), text(f"<div aria-hidden=true><p>No.</p><p>{long}</p></div>"))
        shared = "<h4>Expected output</h4><pre>{'status': 'ok', 'count': 42}</pre>"
        tabs = text(f"<div aria-hidden=true><p>JavaScript {long}</p>{shared}</div><div aria-hidden=true><p>Go {long}</p>{shared}</div>")
        self.assertEqual((tabs.count("Expected output"), tabs.count("'count': 42")), (2, 2))
        for style in ("max-height:0", "height: 0px; overflow: hidden", "opacity:0", "visibility:hidden !important"):
            self.assertIn("thirty days", text(f"<div style='{style}'>{long}</div>"), style)
        for style in ("opacity:0.95", "height:10px", "line-height:0", "max-width:100%"):
            self.assertEqual(text(f"<div style='{style}'>{long}</div>"), "", style)
        answers = "".join(f"<h3>问题{i}</h3><div aria-hidden=true>订阅到期之后数据会保留三十天，过期自动删除，编号{i}。</div>" for i in range(4))
        self.assertIn("**问题3**\n\n订阅到期之后", text(answers))

        lines = "<pre>" + "".join(f"<div class=line>{line}</div>" for line in ("def go():", "    wait(3)", "    return 'finished without any error'")) + "</pre>"
        for code in (lines, "<pre>def go():\r\n    wait(3)\r\n    return 'finished without any error'</pre>"):
            self.assertIn("```\ndef go():\n    wait(3)\n    return 'finished", text(f"<template>{code}<p>{long}</p></template>"))
        for open_tags, after in (
            (f"<table><tr style='display:none'><td>{long}<tr><td>", "</table>"),
            (f"<dl><dt>Q<dd style='display:none'>{long}<dt>", "</dl>"),
            (f"<ul><li aria-hidden=true><p>{long}<li>", "</ul>"),
        ):
            self.assertNotIn("seen by all", text(f"{open_tags}seen by all{after}"))
        for question in (
            "<button><span>Can I upgrade later?</span><span>+</span></button>",
            "<button>Can I upgrade <b>later</b>?<svg><title>Chevron</title></svg></button>",
        ):
            self.assertIn(f"**Can I upgrade later?**\n\n{long.strip()}", text(f"{question}<div aria-hidden=true>{long}</div>"))
        for prose in (
            f"<div aria-hidden=true><p>Write <code>${{{{ secrets.TOKEN }}}}</code> there. {long}</p></div>",
            f"<div aria-hidden=true><table><tr><td><code>{{{{ .Values.image }}}}</code><td>{long}<tr><td>b<td>{long}</table></div>",
            f"<div aria-hidden=true><p>[0, 1] is the range. {long}</p></div>",
        ):
            self.assertIn("thirty days", text(prose), prose[:60])
        for junk in (
            f"<template><p>Notice<br>Hello {{{{user.name}}}}, {long}</p></template>",
            "<div aria-hidden=true>" + "".join(f"<span>{i}</span> " for i in range(1, 60)) + "</div>",
            "<div style='display:none'>" + "".join(f"<p>Visible point {i}, which is not hidden and says something about topic {i * 3}.</p><p>$ {i}</p>" for i in range(1, 9)) + "<p>Tap to call</p></div>",
            f"<template><p>Dear {{{{user.name}}}}, {long}</p></template>",
            f"<span class='katex-html' aria-hidden=true>{'x+y=z ' * 40}</span>",
            f"<div aria-modal=true style='display:none'>{long}</div>",
            f"<div role=listbox style='display:none'>{long}</div>",
            f"<div aria-hidden=true>[{', '.join(map(str, range(100, 200)))}]</div>",
        ):
            self.assertEqual(text(junk), "", junk[:60])

    def test_folded_parts_are_asked_for_once_and_only_for_pages(self) -> None:
        with mock.patch.object(http_basic, "read_html", return_value=None) as read:
            moved = lambda cmd, **_: (Path(cmd[4]).write_text(PAGE + "[a](/b)"), _proc(stderr="INFO: Fetched (200) <GET https://e.org/real>"))[1]
            scrapling_cli.fetch_page("https://e.org/random", {}, runner=moved, which=_which)
            self.assertEqual(read.call_args.args[0], "https://e.org/real")
            res = scrapling_cli.fetch_page("https://e.org/v1/items", {}, runner=self._writes(json.dumps({"a": "b" * 500})), which=_which)
            self.assertNotIn("folded", res.meta)
            self.assertEqual(read.call_count, 1)
            page = "[home](/) The max\\_retries option. " + PAGE
            with mock.patch.object(scrapling_cli, "_read_as_is", return_value=(None, [])):  # an address like a file, but it is a page
                scrapling_cli.fetch_page("https://e.org/docs/config.yaml", {}, runner=self._writes(page), which=_which)
            self.assertEqual(read.call_count, 2)

    def _writes(self, body: str):
        def run(cmd, **_):
            Path(cmd[4]).write_text(body, encoding="utf-8")
            return _proc(stderr=f"INFO: Fetched (200) <GET {cmd[3]}>")

        return run

    def test_code_changes_keep_the_signs_for_added_and_removed_lines(self) -> None:
        asked = []

        class Reply(io.BytesIO):
            headers = {"Content-Type": "text/plain; charset=utf-8"}
            status = 200

            def geturl(self) -> str:
                return "https://patch.e.org/1.diff"

        def opener(req, timeout=None):
            asked.append(req.full_url)
            return Reply(b"--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-    old = 1\n+    new = 2\n")

        base = "https://github.com/o/r/"
        for page, plain in (
            ("pull/12/files", "pull/12.diff"),
            ("pull/12/files?w=1#diff-1", "pull/12.diff"),
            ("pull/12/changes", "pull/12.diff"),
            ("commit/0123abcdef", "commit/0123abcdef.patch"),
            ("pull/12/commits/0123abcdef", "commit/0123abcdef.patch"),
            ("compare/v1.0...v2.0", "compare/v1.0...v2.0.diff"),
            ("compare/main...me:feat/pull/1/?expand=1", "compare/main...me:feat/pull/1.diff"),
        ):
            res = http_basic.fetch(base + page, {}, opener=opener)
            self.assertEqual(asked[-1], base + plain)
            self.assertIn("-    old = 1\n+    new = 2", res.content)
            self.assertEqual("review comments" in res.content, "/pull/12.diff" in asked[-1])
            self.assertNotIn("final_url", res.meta)
        for page in ("compare/v1.0...v2.0.patch", "pull/12.patch"):
            http_basic.fetch(base + page, {}, opener=opener)
            self.assertEqual(asked[-1], base + page)
        self.assertNotIn("review comments", http_basic.fetch("https://github.com/o/pull/blob/main/pull/a.py", {}, opener=opener).content)
        self.assertEqual(http_basic.fetch(base + "pull/12/files", {}, opener=lambda *a, **k: Reply(b" ")).error_code, ErrorCode.EMPTY)
        page = self._router(github_api=_fails(ErrorCode.EMPTY), http_basic=_fails(ErrorCode.EXEC_ERROR), scrapling_http=_scrapling(PAGE))
        self.assertWarns_(page.run_fetch(base + "pull/12/files"), "signs for added and removed lines are lost")
        self.assertNotIn("signs", " ".join(page.run_fetch(base + "pull/12").get("warnings") or []))
        for page in ("pull/12", "pull/12/commits", "commits/main", "issues/12", "releases"):
            http_basic.fetch(base + page, {}, opener=opener)
            self.assertEqual(asked[-1], base + page)

    def test_abstract_and_retraction_are_named(self) -> None:
        atom = (
            '<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>http://arxiv.org/abs/2401.00001v1</id><title>T</title>'
            "<summary>S</summary></entry></feed>"
        ).encode()
        arxiv = lambda ch, url, cfg, **_: academic_api.fetch_arxiv(url, cfg, requester=lambda *a, **k: (200, {}, atom))
        router = self._router(arxiv=arxiv)
        for form in ("html", "pdf"):
            self.assertWarns_(router.run_fetch(f"https://arxiv.org/{form}/2401.00001"), "only the abstract")
        self.assertNotIn("warnings", router.run_fetch("https://arxiv.org/abs/2401.00001"))

        def openalex(retracted: bool):
            work = {"id": "https://openalex.org/W1", "display_name": "T", "is_retracted": retracted}
            reply = lambda url, *a, **k: (200, {}, json.dumps({"results": [work]} if "search=" in url else work).encode())
            return self._router(openalex={
                "fetch": lambda ch, url, cfg, **_: academic_api.fetch_openalex(url, cfg, requester=reply),
                "search": lambda ch, q, n, cfg, **_: academic_api.search_openalex(q, n, cfg, requester=reply),
            })

        self.assertWarns_(openalex(True).run_fetch("https://doi.org/10.1/x"), "retracted")
        self.assertIn("RETRACTED", self._text(openalex(True).run_search("openalex", "q")))
        self.assertNotIn("warnings", openalex(False).run_fetch("https://doi.org/10.1/x"))

    def test_code_keeps_its_indentation(self) -> None:
        loose = f"<table><tr><td class='blob-code'>  a<tr><td>b</table><p>two  spaces  {PAGE}</p>"  # no </td>, as HTML5 allows
        body = io.BytesIO(loose.encode())
        body.headers = {"Content-Type": "text/html"}
        self.assertIn("two spaces word", http_basic.fetch("https://e.org", {}, opener=lambda *a, **k: body).content)
        rows = '<table><tr><td class="blob-num">1</td><td class="blob-code">    return 1</td></tr></table>'
        body = io.BytesIO(f"<p>{PAGE}</p><pre><code>def f():\n    if x:\n\t<b>return</b> 2</code></pre>{rows}".encode())
        body.headers = {"Content-Type": "text/html"}
        text = http_basic.fetch("https://e.org", {}, opener=lambda *a, **k: body).content
        self.assertIn("def f():\n    if x:\n    return 2", text)
        self.assertIn("\n    return 1", text)
        loose = f"<table><tr><td class='blob-code'><pre>  a</td></tr></table><p>two  spaces  {PAGE}</p>"
        body = io.BytesIO(loose.encode())
        body.headers = {"Content-Type": "text/html"}
        self.assertIn("two spaces word", http_basic.fetch("https://e.org", {}, opener=lambda *a, **k: body).content)

    def test_converted_plain_file_says_so_in_every_scrapling_step(self) -> None:
        def run(cmd, **_):
            Path(cmd[4]).write_text('{"api\\_key": "' + "x" * 500 + '"}', encoding="utf-8")
            return _proc(stderr=f"INFO: Fetched (200) <GET {cmd[3]}>")

        res = scrapling_cli.fetch_stealth("https://e.org/api/schema", {}, runner=run, which=_which)
        self.assertIn("may be altered", res.meta["warnings"][0])

        exact = AdapterResult(True, "http_basic", "max_retries: 3\n  a: 1", ErrorCode.OK, meta={"plain": True})
        export = lambda cmd, **_: (Path(cmd[4]).write_text("max\\_retries: 3 " * 60), _proc(stderr="INFO: Fetched (200) <GET u>"))[1]
        with mock.patch.object(http_basic, "fetch", return_value=exact):  # a text address without a file extension
            res = scrapling_cli.fetch_http("https://e.org/api/export", {}, runner=export, which=_which)
        self.assertEqual(res.content, exact.content)
        refused = AdapterResult(True, "http_basic", "Access denied", ErrorCode.OK, meta={"plain": True})
        with mock.patch.object(http_basic, "fetch", return_value=refused):  # another answer must not replace the page
            res = scrapling_cli.fetch_http("https://e.org/api/export", {}, runner=export, which=_which)
        self.assertIn("retries", res.content)
        self.assertIn("may be altered", res.meta["warnings"][0])
        blocked = AdapterResult(False, "http_basic", "", ErrorCode.BLOCKED_ANTIBOT)
        with mock.patch.object(http_basic, "fetch", return_value=blocked):
            res = scrapling_cli.fetch_http("https://e.org/api/export", {}, runner=export, which=_which)
        self.assertIn("may be altered", res.meta["warnings"][0])
        data = json.dumps({"id": 1, "url": "https://e.org", "说明": "见 [docs](https://e.org/d)", "tag": ["a"] * 90})
        linked = lambda cmd, **_: (Path(cmd[4]).write_text(data.replace("_", "\\_")), _proc(stderr="INFO: Fetched (200) <GET u>"))[1]
        exact = AdapterResult(True, "http_basic", data, ErrorCode.OK, meta={"plain": True})
        with mock.patch.object(http_basic, "fetch", return_value=exact) as direct:  # a link inside JSON makes no web page
            res = scrapling_cli.fetch_http("https://e.org/api/schema", {}, runner=linked, which=_which)
        direct.assert_called_once()
        self.assertEqual(res.content, data)
        refused = AdapterResult(True, "http_basic", '{"error": "please sign in, no token is given or it is not valid"}', ErrorCode.OK, meta={"plain": True})
        short = lambda cmd, **_: (Path(cmd[4]).write_text(json.dumps([{"in": "or", "is": "to", "id": 1}] * 40)), _proc(stderr="INFO: Fetched (200) <GET u>"))[1]
        with mock.patch.object(http_basic, "fetch", return_value=refused):  # short words also stand inside other words
            self.assertNotIn("sign in", scrapling_cli.fetch_http("https://e.org/api/feed", {}, runner=short, which=_which).content)
        for kind, body, altered in (
            ("application/json", '{"api\\_key": "' + "x" * 500 + '"}', True),
            ("text/html; charset=utf-8", "max\\_retries " + PAGE, False),
        ):
            reply = _json({"markdown": body, "metadata": {"contentType": kind, "statusCode": 200}})
            res = firecrawl_cli.fetch("https://e.org/api/schema", {}, runner=lambda *a, **k: reply, which=_which)
            self.assertEqual("warnings" in res.meta, altered, kind)
        with mock.patch.object(http_basic, "fetch", side_effect=AssertionError("no second request for a normal page")):
            for body in (PAGE, "[](https://e.org/)\n" + PAGE, "[2026 archive](https://e.org/a) " + PAGE, "[1] " + PAGE, "[[Skip](#main)] " + PAGE):
                page = lambda cmd, **_: (Path(cmd[4]).write_text(body), _proc(stderr="INFO: Fetched (200) <GET u>"))[1]
                self.assertNotIn("warnings", scrapling_cli.fetch_http("https://e.org/a", {}, runner=page, which=_which).meta)
                if "](" in body:  # a documentation page; a body without any link is most likely the file itself
                    self.assertNotIn("warnings", scrapling_cli.fetch_stealth("https://e.org/raw/readme.md", {}, runner=page, which=_which).meta)

    def test_asset_cut_off_mid_download_is_not_saved(self) -> None:
        body = io.BytesIO(b"x" * 1000)
        body.headers = {"Content-Type": "video/mp4", "Content-Length": "5000"}
        env = self._router().run_asset(
            "https://images-assets.nasa.gov/a.mp4", source="nasa", license_label="Public Domain", opener=lambda *a, **k: body
        )
        self.assertFalse(env["ok"])
        self.assertIn("1000 of 5000 bytes", env["error"]["message"])
        self.assertEqual([p for p in self.dir.rglob("*") if p.suffix in (".mp4", ".part")], [])

    def test_asset_must_be_the_media_that_was_asked_for(self) -> None:
        def save(data: bytes, content_type: str, final: str = "https://e.org/a.png") -> dict:
            body = io.BytesIO(data)
            body.headers, body.geturl = {"Content-Type": content_type}, lambda: final
            return self._router().run_asset(
                "https://e.org/a.png", source="official", license_label="CC0", opener=lambda *a, **k: body
            )

        self.assertTrue(save(b"x", "image/png")["ok"])
        self.assertTrue(save(b"x", "image/svg+xml")["ok"])
        self.assertTrue(save(b"x", "application/octet-stream")["ok"])
        def svg(data: bytes, kind: str) -> dict:
            body = io.BytesIO(data)
            body.headers = {"Content-Type": kind}
            url = "https://raw.githubusercontent.com/o/r/main/logo.svg"
            return self._router().run_asset(url, source="official", license_label="CC0", opener=lambda *a, **k: body)

        self.assertTrue(svg(b"<svg xmlns='x'/>", "text/plain; charset=utf-8")["ok"])  # GitHub sends every SVG as text
        self.assertFalse(svg(b"<Error>AccessDenied</Error>", "application/xml")["ok"])
        self.assertTrue(svg(b"<ns0:svg xmlns:ns0='x'/>", "text/plain")["ok"])
        self.assertTrue(svg("<svg/>".encode("utf-16"), "image/svg+xml")["ok"])  # the server is sure
        for bad in (save(b"", "image/png"), save(b"{}", "application/json"), save(b"Denied", "text/plain"), save(b"<e/>", "application/xml")):
            self.assertFalse(bad["ok"])
        env = save(b"x", "video/mp4", "https://v26-web.douyinvod.com/a.mp4")
        self.assertEqual((env["ok"], env["error"]["code"]), (False, "COPYRIGHT_BLOCKED"))
        self.assertTrue(rights.is_open_license("CC BY-SA 4.0"))
        for label in ("CC BY-NC4.0", "CC BY 3.0 Unported NC", "CC BY 4.0 (NC)", "CC-BY-2.5-CN-NC", "CC BY 4.0 NC", "CC BY-SA 4.0 NC", "CC_BY_NC_4.0", "CC BY SA NC 4.0", "cc-by-nc-sa"):
            self.assertFalse(rights.is_open_license(label), label)

        def nasa(url, *_):
            if url.endswith("collection.json"):
                raise TimeoutError("slow")
            item = {"href": "https://images-assets.nasa.gov/video/V/collection.json", "data": [{"nasa_id": "V", "media_type": "video"}]}
            return 200, {}, json.dumps({"collection": {"items": [item]}}).encode()

        content = open_media.search_nasa("q", 1, {}, media_type="video", requester=nasa).content
        self.assertNotIn("collection.json", content)
        self.assertIn("no direct file link", content)

    # --- browser ---------------------------------------------------------------------------

    def test_browser_page_that_is_loading_or_wants_a_login(self) -> None:
        links = '@e1 link "Home"\n' * 90

        def fetch(text: str, url: str = "https://e.org/a", truncated: bool = False) -> dict:
            # The shape `bsk 'open'/'sync' --json` really answers with (checked 2026-12-29).
            run = lambda *a, **k: _json({"url": url, "truncated": truncated, "observation": {"text": text}})
            bsk = {"fetch": lambda ch, url, cfg, **_: bsk_adapter.fetch_active(url, cfg, runner=run, which=_which)}
            with mock.patch.object(bsk_adapter.time, "sleep"):
                return self._router(bsk=bsk).run_fetch("https://e.org/a", via="bsk")

        self.assertWarns_(fetch(links + 'progressbar "Loading"'), "still loading")
        self.assertWarns_(fetch(links, truncated=True), "cut the page off")
        env = fetch(links, "https://e.org/login?next=a")
        self.assertEqual((env["ok"], env["action_required"]), (False, "LOGIN_REQUIRED"))
        self.assertNotIn("warnings", fetch(links))
        self.assertWarns_(fetch(links + 'paragraph "Log in to view this page"'), "asks for a login")
        self.assertWarns_(fetch(links + '@e9 button "Continue Reading"'), "only after a click")
        self.assertNotIn("warnings", fetch(links + '@e9 link "Continue Reading"'))
        self.assertIn("redirected to https://e.org/b", self._text(fetch(links, "https://e.org/b")))
        self.assertFalse(fetch(links + 'heading "Something went wrong and this page crashed!"')["ok"])
        self.assertFalse(fetch(links + 'alert "Something went wrong and this page crashed!"')["ok"])
        self.assertFalse(fetch(links + 'heading "Viewing this content requires a quick verification."')["ok"])
        self.assertTrue(fetch(links + 'paragraph "The check says Just a moment... and then stops"')["ok"])
        self.assertTrue(fetch(links + '@e9 link "Something went wrong and this page crashed on Safari"')["ok"])
        self.assertTrue(fetch(links * 6 + 'heading "Just a moment... explained"')["ok"])  # a long article
        self.assertFalse(fetch('@e1 link "Language"\n' * 180, "https://e.org/login?next=a")["ok"])  # many links, little text
        self.assertTrue(fetch(f'paragraph "{PAGE}"\n' * 4, "https://e.org/wiki/Login")["ok"])  # a long page about logging in
        replies = {"open": _json({"url": "https://e.org/a", "observation": {"text": links}}), "close": _proc(),
                   "sync": _json({"url": "https://e.org/login", "observation": {"text": ""}})}
        with mock.patch.object(bsk_adapter.time, "sleep"):
            res = bsk_adapter.fetch_active("https://e.org/a", {}, runner=lambda cmd, **_: replies[cmd[1]], which=_which)
            self.assertEqual(res.error_code, ErrorCode.AUTH_REQUIRED)
            replies["open"] = _json({"url": "https://e.org/a", "observation": {"text": f'paragraph "{PAGE}"\n' * 4}})
            res = bsk_adapter.fetch_active("https://e.org/a", {}, runner=lambda cmd, **_: replies[cmd[1]], which=_which)
            self.assertEqual(res.error_code, ErrorCode.AUTH_REQUIRED)  # the long text was the page before the redirect
            replies["open"] = _json({"url": "https://e.org/wiki/Login", "observation": {"text": f'paragraph "{PAGE}"\n' * 4}})
            replies["sync"] = _json({"url": "https://e.org/wiki/Login", "observation": {"text": ""}})
            res = bsk_adapter.fetch_active("https://e.org/a", {}, runner=lambda cmd, **_: replies[cmd[1]], which=_which)
        self.assertTrue(res.ok)  # same address, so the text still belongs to it
        cut = _proc('{"observation": {"text": "' + links.replace('"', "") * 2)
        with mock.patch.object(bsk_adapter.time, "sleep"):
            self.assertFalse(bsk_adapter.fetch_active("https://e.org/a", {}, runner=lambda *a, **k: cut, which=_which).ok)

    # --- video and speech --------------------------------------------------------------------

    def test_partial_video_download_is_named(self) -> None:
        error = "ERROR: Unable to download video subtitles for 'zh': HTTP Error 429"
        for files in (_info(), {"v.en.vtt": VTT}):
            env = self._router(ytdlp=_ytdlp(files, f"WARNING: noise\n{error}", 1)).run_fetch(YT)
            self.assertWarns_(env, "HTTP Error 429")
        env = self._router(ytdlp=_ytdlp({"v.info.json": '{"title": "T', "v.en.vtt": VTT})).run_fetch(YT)
        self.assertWarns_(env, "title, date and length could not be read")
        text = self._text(self._router(ytdlp=_ytdlp(_info(automatic_captions={"ko-orig": [{}], "en": [{}]}))).run_fetch(YT))
        self.assertIn("the video offers ko (auto-generated)", text)
        text = self._text(self._router(ytdlp=_ytdlp(_info(language="ja", automatic_captions={"ja": [{}], "de": [{}]}))).run_fetch(YT))
        self.assertIn("the video offers ja (auto-generated)", text)
        env = self._router(ytdlp=_ytdlp(_info(), youtube_cookies="/no/such/file.txt")).run_fetch(YT)
        self.assertIn("/no/such/file.txt", self._text(env))
        self.assertNotIn("warnings", env)  # public videos work without a login
        env = self._router(ytdlp=_ytdlp(_info(), "", -9)).run_fetch(YT)
        self.assertWarns_(env, "exit code -9")
        env = self._router(ytdlp=_ytdlp(_info(), "ERROR: \n[download] Got error: HTTP Error 503", 1)).run_fetch(YT)
        self.assertWarns_(env, "HTTP Error 503")
        playlist = "https://www.youtube.com/playlist?list=PL1"
        listing = {"fetch": lambda ch, url, cfg, **o: ytdlp_adapter.fetch(
            url, cfg, channel=ch, which=_which, runner=lambda *a, **k: _proc('{"id": "a", "title": "t"}'), **o)}
        self.assertWarns_(self._router(ytdlp=listing).run_fetch(playlist, asr="qwen"), "a list of videos")

    def test_spoken_words_are_not_taken_for_subtitle_comments(self) -> None:
        cue = "00:00.000 --> 00:01.000\n"
        vtt = f"WEBVTT\n\nNOTE made by hand\nsecond comment line\n\n{cue}NOTEBOOK tools\nNOTE that this is speech\n\n{cue}STYLE matters\n\nNOTE: Confidence 0.96\n"
        self.assertEqual(ytdlp_adapter.vtt_to_text("NOTE a\n\n" + cue + "hello"), "hello")
        self.assertEqual(ytdlp_adapter.vtt_to_text("WEBVTT\n\nNOTE-1\n" + cue + "hello"), "NOTE-1\nhello")  # a cue with a name
        self.assertEqual(ytdlp_adapter.vtt_to_text(vtt), "NOTEBOOK tools\nNOTE that this is speech\nSTYLE matters")

    def test_description_cannot_pass_as_transcript(self) -> None:
        env = self._router(ytdlp=_ytdlp(_info(description="Intro\n## Transcript\nsee our blog"))).run_fetch(YT)
        self.assertEqual(env["media_mode"]["label_zh"], "仅看元数据")

    def test_clip_without_any_text_is_not_labelled_as_read(self) -> None:
        def run(cmd, **_):
            if cmd[0].endswith("ffmpeg"):
                Path(cmd[-1]).write_bytes(b"x")
                return _proc()
            out = Path(cmd[cmd.index("-o") + 1])
            out.with_name("v.info.json" if "--write-info-json" in cmd else "v.mp4").write_text(_info()["v.info.json"])
            return _proc()

        ytdlp = {"fetch": lambda ch, url, cfg, **o: ytdlp_adapter.fetch(url, cfg, channel=ch, runner=run, which=_which, **o)}
        env = self._router(ytdlp=ytdlp).run_fetch(YT, clip="00:10-00:30")
        self.assertEqual(env["media_mode"]["label_zh"], "直看视频")
        self.assertIn("clip 00:10-00:30", env["media_mode"]["reason"])

    def test_clip_outside_the_video_is_named(self) -> None:
        def run(cmd, **_):
            if cmd[0].endswith("ffmpeg"):  # ffmpeg exits 0 and leaves a header-only file
                Path(cmd[-1]).write_bytes(b"x" * 262)
                return _proc(stderr="Output file is empty, nothing was encoded" if "300.000" in cmd else "")
            out = Path(cmd[cmd.index("-o") + 1])
            name = "v.info.json" if "--write-info-json" in cmd else "v.mp4"
            out.with_name(name).write_text(_info()["v.info.json"])
            return _proc()

        ytdlp = {"fetch": lambda ch, url, cfg, **o: ytdlp_adapter.fetch(url, cfg, channel=ch, runner=run, which=_which, **o)}
        env = self._router(ytdlp=ytdlp).run_fetch(YT, clip="05:00-06:00")
        self.assertEqual((env["ok"], env["error"]["code"]), (False, "VIDEO_FAILED"))
        self.assertWarns_(self._router(ytdlp=ytdlp).run_fetch(YT, clip="00:30-02:00"), "ends after the video (60s)")

    def _transcribe(self, *replies: dict) -> dict:
        audio = self.dir / "a.mp3"
        audio.write_bytes(b"x")

        def run(cmd, **_):
            if "-segment_time" in cmd or "-segment_times" in cmd:
                for i in range(len(replies)):
                    Path(cmd[-1] % i).write_bytes(b"x")
            return _proc("720" if "ffprobe" in cmd[0] else "")

        left = list(replies)
        fake = lambda path, **o: asr.transcribe_file(
            path, provider=o["provider"], cfg={"qwen_workers": 1}, runner=run, which=_which, http_json=lambda *a: left.pop(0)
        )
        with mock.patch.dict(os.environ, {"DASHSCOPE_API_KEY": "k"}):
            return self._router(transcribe_fn=fake).run_transcribe(audio)

    def test_failed_conversion_names_the_cause_not_the_banner(self) -> None:
        said = "ffmpeg version 9 Copyright\n" + "  configuration: --enable-x\n" * 30 + "Output file does not contain any stream"
        with self.assertRaisesRegex(asr.ASRError, "does not contain any stream"):
            asr.split_to_mp3_chunks(
                self.dir / "a.mp4", self.dir, chunk_sec=240, runner=lambda *a, **k: _proc(stderr=said, returncode=1), which=_which
            )

    def test_output_place_is_checked_before_the_work(self) -> None:
        (self.dir / "file").write_text("x")
        for out in (self.dir, self.dir / "file" / "a.md"):
            shown = io.StringIO()
            with mock.patch.object(gather.GatherRouter, "run_fetch", side_effect=AssertionError("started")), mock.patch("sys.stdout", shown):
                code = gather.main(["--data-dir", str(self.dir / "d"), "fetch", "https://e.org/a", "--out", str(out)])
            self.assertEqual((code, json.loads(shown.getvalue())["ok"]), (1, False))
        with mock.patch.object(gather.GatherRouter, "run_fetch", return_value={"ok": True}) as run, mock.patch("sys.stdout", io.StringIO()):
            gather.main(["--data-dir", str(self.dir / "d"), "fetch", "https://e.org/a", "--out", "~/a.md"])
        self.assertEqual(run.call_args.kwargs["out_path"], Path.home() / "a.md")

    def test_transcript_shows_its_gaps(self) -> None:
        said = lambda text: {"output": {"choices": [{"message": {"content": [{"text": text}]}}]}}
        env = self._transcribe(said("one"), said(""), said("three"))
        self.assertIn("one\n\n[part 2 of 3: no speech recognised]\n\nthree", self._text(env))
        self.assertWarns_(env, "part 2 of 3")
        self.assertTrue(env["degraded"])
        silent = {"output": {"choices": []}, "usage": {"input_tokens": 5}}  # music or silence, not a changed format
        self.assertIn("[part 2 of 2: no speech recognised]", self._text(self._transcribe(said("one"), silent)))
        self.assertIn("No speech detected", self._text(self._transcribe(said(""), said(""))))
        with mock.patch.object(asr, "probe_duration_s", return_value=0.0):
            self.assertWarns_(self._transcribe(said("one")), "length of the audio is unknown")
        env = self._transcribe({"output": {"new_shape": "hello"}})
        self.assertFalse(env["ok"])
        self.assertIn("Unexpected reply", env["error"]["message"])
        audio = self.dir / "a.mp3"
        gemini = {"api_key": "k", "model": "m", "vocab": [], "diarize": False, "timeout": 1,
                  "upload_fn": lambda *a: ("u", "n"), "delete_fn": lambda *a: None}
        empty = asr._transcribe_gemini_chunk(audio, http_json=lambda *a: {"usage": {"total_input_tokens": 5}}, **gemini)
        self.assertEqual(empty, ("", 5, 0))
        for reply in ({"outputs": [{"text": "hi"}], "usage": {"total_output_tokens": 9}}, {"status": "failed", "usage": {"total_input_tokens": 5}}):
            with self.assertRaisesRegex(asr.ASRError, "Unexpected reply"):
                asr._transcribe_gemini_chunk(audio, http_json=lambda *a: reply, **gemini)
        with mock.patch.object(asr.time, "sleep"):
            with self.assertRaisesRegex(asr.ASRError, "Unexpected reply"):
                asr._transcribe_scribe_chunk(
                    audio, api_key="k", model="m", diarize=False, timeout=1, http_multipart=lambda *a: {"detail": "quota"}
                )
            with self.assertRaisesRegex(asr.ASRError, "Unexpected reply"):
                asr._transcribe_gemini_chunk(
                    audio, api_key="k", model="m", vocab=[], diarize=False, http_json=lambda *a: {"error": "blocked"},
                    upload_fn=lambda *a: ("u", "n"), delete_fn=lambda *a: None, timeout=1,
                )

    def test_review_counts_blocked_and_partial_runs_as_failures(self) -> None:
        self._router().guard.trip_cooldown("x", 600, "risk")
        for _ in range(3):
            self._router().run_search("x", "q")
        for _ in range(3):
            self._router(ytdlp=_ytdlp(_info())).run_fetch(YT, video=True)
        review = summarize_review(self.dir / "runs.jsonl", self.dir / "f.jsonl")
        rows = {(r["channel"], r["adapter"]): r for r in review["by_mode"]}
        self.assertEqual(rows["x", "(stopped before any call)"]["error_counts"], {"COOLDOWN_ACTIVE": 3})
        self.assertEqual(rows["youtube", "(video download)"]["error_counts"], {"VIDEO_FAILED": 3})
        self.assertEqual(rows["youtube", "ytdlp"]["ok"], 3)  # the page itself was read
        self.assertEqual(review["suggestions"], [])  # no tool is to blame

    def test_doctor_checks_the_logins_not_just_the_browser(self) -> None:
        def run(cmd, **_):
            if "whoami" in cmd:
                site = cmd[cmd.index("whoami") - 1]
                if site == "douyin":
                    return _proc("", "bridge gone", 1)
                return _json({"ok": True, "data": {"logged_in": site != "zhihu"}})
            up = {"daemonRunning": True, "extensionConnected": True, "connectivity": {"ok": True}, "profiles": [{"default": True}]}
            return _json({"data": up})

        policy = {"adapters": {"bsk": {"binary": "no-such-tool"}}}
        with mock.patch.object(gather.shutil, "which", lambda b: None if b == "no-such-tool" else f"/bin/{b}"):
            doc = gather._cmd_doctor(policy, runner=run)
            fast = gather._cmd_doctor(policy, fast=True, runner=run)
        logins = doc["daemons"]["opencli"]["logins"]
        self.assertEqual((logins["zhihu"], logins["douyin"], logins["twitter"]), (False, None, True))
        self.assertFalse(doc["ok"])
        said = " | ".join(doc["warnings"])
        self.assertIn("zhihu: not logged in", said)
        self.assertIn("douyin: login could not be checked", said)
        self.assertNotIn("twitter", said)
        self.assertIn("not checked", " | ".join(fast["warnings"]))

        def logged_out(cmd, **_):
            return run(cmd) if "whoami" not in cmd else _proc("", "AUTH_REQUIRED: not logged in", 77)

        def untouched(cmd, **_):
            self.assertNotIn("xiaohongshu", cmd, "a platform in cooldown must not be contacted")
            return run(cmd)

        with mock.patch.object(gather.shutil, "which", lambda b: None if b == "no-such-tool" else f"/bin/{b}"):
            doc = gather._cmd_doctor(policy, runner=logged_out)
            self.assertEqual(set(doc["daemons"]["opencli"]["logins"].values()), {False})
            doc = gather._cmd_doctor(policy, runner=untouched, cooling={"xiaohongshu"})
        self.assertIn("xiaohongshu: in cooldown", " | ".join(doc["warnings"]))

    def test_speaker_labels_need_a_provider_that_has_them(self) -> None:
        for argv in (["transcribe", "a.mp3", "--diarize"], ["fetch", YT, "--asr", "--diarize"], ["fetch", YT, "--diarize"]):
            with self.subTest(argv=argv), mock.patch.object(gather, "_emit_exec_error", return_value=1) as fail:
                self.assertEqual(gather.main(["--data-dir", str(self.dir), *argv]), 1)
                self.assertIn("--asr scribe", fail.call_args.args[0])
        for argv, needs in (
            (["fetch", YT, "--force-asr"], "--asr"),
            (["fetch", YT, "--cleanup-audio"], "--asr"),
            (["fetch", YT, "--force-video"], "--video"),
            (["fetch", YT, "--max-height", "360"], "--video"),
            (["search", "x", "q", "--media-type", "video"], "media"),
            (["search", "x", "q", "--allow-noncommercial"], "media"),
        ):
            with (
                self.subTest(argv=argv),
                mock.patch.object(gather, "_emit_exec_error", return_value=1) as fail,
                mock.patch.object(gather.GatherRouter, "run_fetch", side_effect=AssertionError("must be refused")),
                mock.patch.object(gather.GatherRouter, "run_search", side_effect=AssertionError("must be refused")),
            ):
                self.assertEqual(gather.main(["--data-dir", str(self.dir), *argv]), 1)
                self.assertIn(needs, fail.call_args.args[0])
        with mock.patch.object(gather.GatherRouter, "run_fetch", return_value={"ok": True}) as fetch, mock.patch.object(gather, "_emit_json"):
            gather.main(["--data-dir", str(self.dir), "fetch", YT, "--clip", "00:10-00:20", "--force-video"])  # --clip implies --video
        fetch.assert_called_once()


if __name__ == "__main__":
    unittest.main()
