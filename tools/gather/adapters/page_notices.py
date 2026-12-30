"""Warnings for web pages that load without an error but say themselves that they are not (all of) the content."""

from __future__ import annotations

import re
from urllib.parse import urlparse

from tools.gather.adapters.base import visible_len

WEB_ADAPTERS = frozenset({"scrapling_http", "scrapling_stealth", "http_basic", "firecrawl_cli", "bsk"})
_TINY_PAGE_CHARS = 500  # of 170 saved pages, every one below this held no content
_STUB_PAGE_CHARS = 5000  # longer pages have content; there "not found" or "log in" is a topic or a side note
_NOTICE_MAX_CHARS = 120  # notices are short lines, sentences in an article mostly are not
_LINE_MAX_CHARS = 3000  # such a line is a paragraph or a table, whatever its links hide

# The whole path segment or value says so; in a title such as /fix-type-error-in-python the word is a topic.
_ERROR_ADDRESS_RE = re.compile(
    r"/(?:404|not[-_]?found|errors?|whoops|oops|maintenance)(?:\.\w+)?(?:[/?#]|$)|=(?:\w*[-_])?(?:404|not[-_]?found|error)(?:&|$)", re.IGNORECASE
)
_SNAPSHOT_TIME_RE = re.compile(r"/web/\d{14}[a-z_]*/")  # the Wayback Machine moves on to the nearest copy
_ITEM_NUMBER_RE = re.compile(r"(?<!\d)(?!(?:19|20)\d{6}(?!\d))\d{6,}")  # the number of a post or product, not a date
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
_THING = (
    r"(?:pages?|posts?|contents?|articles?|links?|tweets?|stor(?:y|ies)|videos?|threads?|documents?|files?|accounts?"
    r"|items?|products?|listings?|events?|profiles?|channels?|jobs?|questions?)"
)
_THIS = rf"^\W*(?:(?:oops|sorry|we.re sorry|uh.oh|hmm)\W+(?:but )?)?(?:(?:this|the|that|your) )?(?:requested )?{_THING}\b"
_THING_ZH = r"(?:页面|网页|内容|文章|微博|帖子|贴子|帖文|视频|笔记|链接|主页|问题|回答|文档|文件|商品|账号|帐号|post)"
_READ_ZH = r"(?:查看|阅读|浏览|继续|访问|解锁)"
_NOT_COMMENTS = r"(?!.{0,8}(?:评论|回复|弹幕|回答))"
_JOIN = r"\b(?:subscribe|sign ?(?:in|up)|log ?in|register|purchase|access options|create an? .{0,12}account)\b"

# (what to tell the reader, stub pages only, pattern)
_NOTICES: tuple[tuple[str, bool, re.Pattern[str]], ...] = tuple(
    (label, stub_only, re.compile(pattern, re.IGNORECASE))
    for label, stub_only, pattern in (
        (
            "The page itself says the content is not there",
            True,
            r"^\W*(?:error 404|404 error|(?:error\W*)?404\W+(?:page )?not found)\W*$"
            rf"|{_THIS}.{{0,40}}?(?:\bnot|n['’]t|\bno longer) (?:currently )?(?:be )?(?:found|exist|available|here)\b(?! (?:for|in|on|with|until)\b)"
            rf"|{_THIS}.{{0,40}}? (?:(?:has|have|was|were) (?:been )?(?:removed|deleted|taken down)\b(?! (?:in|since)\b)|may (?:be broken|have been removed)\b)"
            rf"|\bwe (?:can ?not|can['’]t|couldn['’]t|could not|are unable to|were unable to) find (?:the|that|this|your) (?:requested )?{_THING}\b"
            r"|\bnothing (?:was |to be )?found (?:here|at this)\b"
            rf"|{_THING_ZH}.{{0,14}}(?:不存在|不见了|找不到|无法(?:访问|显示|查看|使用)|已(?:经)?(?:被)?.{{0,6}}(?:删除|移除|失效|过期|下架|下线))"
            rf"|(?:无法找到|找不到|无法观看|无法访问|无法查看).{{0,6}}{_THING_ZH}",
        ),
        (
            "The page itself says it cannot be shown now or here",
            True,
            r"^\W*access denied\W*$|\b(?:down for|under) (?:scheduled |planned )?maintenance\b|\btaken our (?:systems|site) offline"
            r"|\b(?:site|website|service|server|system|we)\b.{0,30}\b(?:temporarily|currently) (?:offline|unavailable|down)\b"
            r"|\bnot available in your (?:region|country|location)|系统维护|(?:所在|当前)(?:的)?(?:地区|国家).{0,8}(?:不可用|无法|暂不)",
        ),
        (
            "The page asks for a login, so the content may be missing",
            True,
            r"\b(?:sign|log) ?(?:in|up) to (?:see|view|read|access|continue)\b"
            r"|\byou (?:need|must|have) (?:to )?(?:be )?(?:sign|log)(?:ged|ed)? ?in(?: to (?:see|view|read|access|continue)\b|\W*$)"
            r"|\byou need (?:access|permission)\b|^\W*log ?in required\b|\bforgot (?:your )?password\b|忘记(?:了)?(?:密码|邮箱|账[户号]|帐[户号])"
            rf"|^\W*请先登[录陆]\W*$|(?:需要|请)先?登[录陆](?:或注册)?.{{0,8}}(?:才能|{_READ_ZH})|(?:登[录陆]|注册)(?:后|以)(?:即可|可|才能)?{_READ_ZH}{_NOT_COMMENTS}",
        ),
        (
            "The page keeps part of its content for paying or logged-in readers, so the text may stop early",
            False,
            r"^\W*member-only story\W*$|^\W*this is a preview\b|^\W*preview of subscription content"
            rf"|{_JOIN}.{{0,40}}\b(?:continue|keep) reading\b|\bto continue reading\b.{{0,20}}{_JOIN}"
            rf"|{_JOIN}.{{0,20}} to (?:unlock|read (?:the (?:full|rest|entire|whole)|this)) .{{0,20}}\b(?:article|story|post)\b"
            r"|\byou(?:['’]ve| have) (?:reached .{0,20}\blimit|(?:read|used) (?:all|your last))\b.{0,30}\bfree (?:articles?|stories|story)\b"
            r"|\b(?:post|article|content|story) is (?:for|only (?:for|available to)|reserved for|exclusive to) .{0,25}(?:subscribers|members)"
            r"|^\W*(?:purchase pdf|buy this article|get full[- ]text access)\b"
            r"|仅可?试[看读]|试[看读](?:已)?结束|剩余.{0,8}(?:付费|订阅|解锁|会员)|(?:本文|以下)为付费(?:内容|文章)|仅限?会员可[见看读]"
            rf"|(?:付费|订阅|购买|开通|会员|解锁|登录|关注).{{0,16}}(?:阅读|查看|解锁)(?:本文)?(?:全文|全部|完整|剩余){_NOT_COMMENTS}",
        ),
    )
)
# Buttons as bare lines; headings, list items and links with these words lead to other pages.
_FOLDED_RE = re.compile(r'\s*(?:(?:@\w+ )?button ")?(\d+ hidden items|continue reading)\b"?[^\w"]*(?:\[ctx.*)?', re.IGNORECASE)
_ABSTRACT_RE = re.compile(r"[^\w`]*(?:abstract|摘\s*要)[^\w`]*", re.IGNORECASE)
_PAPER_SECTION_RE = re.compile(
    r"[\W\dIVX]*(?:introduction|background|(?:materials and |patients and )?methods?|results|discussion|conclusions?)\b.{0,40}"
    r"|[\W\d一二三四五六七八九十第章节]*(?:引言|绪论|前言|研究方法|方法|实验|结果|讨论|结论|结语).{0,15}",
    re.IGNORECASE,
)
_PAPER_RE = re.compile(r"\bdoi\b|\bpdf\b", re.IGNORECASE)
_TARGET = r"""\((?:[^()"]|\([^()]*\)|"[^"]*")*\)"""  # wikis title dead links "Name (page does not exist)"
_IMAGE_RE = re.compile(r"!\[[^\]]*\]" + _TARGET)
_LINK_RE = re.compile(r"\[([^\]]*)\]" + _TARGET)
_SNAPSHOT_RE = re.compile(r'\s*(?:@\w+ )?\w+ "((?:[^"\\]|\\.)*)"')  # the browser step writes: @e1 link "Home"


_DIFF_PAGE_RE = re.compile(r"//(?:www\.)?github\.com/[^/]+/[^/]+/(?:pull/\d+/(?:files|changes|commits/\w)|commit/|compare/.)", re.IGNORECASE)


def page_notices(markdown: str, adapter: str, requested: str = "", final: str = "") -> list[str]:
    """Return one warning for each kind of notice, quoting the page."""
    size = visible_len(markdown)
    weight = size + 2 * len(_CJK_RE.findall(markdown))  # a Chinese character says about as much as three letters
    found: dict[str, str] = {}
    items = _ITEM_NUMBER_RE.findall(_SNAPSHOT_TIME_RE.sub("/", urlparse(requested).path))
    if final and _ERROR_ADDRESS_RE.search(final) and not _ERROR_ADDRESS_RE.search(requested):
        found["The site sent its error page instead of the requested page"] = final
    elif final and items and items[-1] not in final:
        found["The site sent an address without the requested item number; check that it is the same page"] = final

    abstract = sections = False
    for raw in markdown.splitlines():
        if len(raw) > _LINE_MAX_CHARS:
            continue
        shown = _SNAPSHOT_RE.match(raw) if adapter == "bsk" else None
        line = shown.group(1) if shown else _LINK_RE.sub(r"\1", _IMAGE_RE.sub("", raw)).strip(" #*_>|-\t")
        if not line or len(line) > _NOTICE_MAX_CHARS:
            continue
        abstract = abstract or bool(_ABSTRACT_RE.fullmatch(line))
        sections = sections or ("](" not in raw and bool(_PAPER_SECTION_RE.fullmatch(line)))  # links lead to other papers
        if _FOLDED_RE.fullmatch(raw):
            found.setdefault("The page shows part of its content only after a click, and that part is missing", line)
        for label, stub_only, pattern in _NOTICES:
            if label not in found and (weight <= _STUB_PAGE_CHARS or not stub_only) and pattern.search(line):
                found[label] = line
                break

    notes = [f'{label}: "{quote}"' for label, quote in found.items()]
    if not notes and weight < _TINY_PAGE_CHARS:
        notes.append(f"Only {size} characters of text came back; check that they are the content you asked for")
    if abstract and not sections and _PAPER_RE.search(markdown):
        notes.append("The page has the abstract of a paper but none of the usual sections; the full text is elsewhere (PDF) or not free")
    if _DIFF_PAGE_RE.search(final or requested):  # the plain diff does not come here
        notes.append("The signs for added and removed lines are lost: old and new code stand side by side unmarked")
    host = urlparse(requested).hostname or ""
    if adapter != "bsk" and f".{host}".endswith(".reddit.com") and "/comments/" in requested:
        notes.append("Reddit sends the comments separately: this file has the post without them")
    return notes
