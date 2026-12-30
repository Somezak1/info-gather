"""Tests of the page reader. They need lxml and markdownify, so `test_no_silent_faults` runs them with Scrapling's Python."""

from __future__ import annotations

import unittest
from importlib.util import find_spec

from tools.gather.adapters import page_reader

SHOWN = "".join(f"<p>Visible point {i}, which is not hidden and says something about topic {i * 3}.</p>" for i in range(1, 40))
LONG = "The service keeps running for thirty days after the last payment, then all data is removed for good. "


def read(source: str | bytes, content_type: str = "text/html; charset=utf-8", **opts) -> dict:
    return page_reader.convert(source if isinstance(source, bytes) else source.encode(), content_type, "https://e.org/a", **opts)


def folded(hidden: str) -> str:
    """The folded text without the heading, for a page that shows other text too."""
    return read(f"<html><body>{SHOWN}{hidden}</body></html>")["folded"].removeprefix(page_reader.HEADING).strip()


@unittest.skipUnless(find_spec("lxml") and find_spec("markdownify"), "needs Scrapling's Python")
class TestPageReader(unittest.TestCase):
    def test_visible_text_and_links(self) -> None:
        page = read(
            "<?xml version='1.0' encoding='utf-8'?><html><head><title>T</title></head><body><h2>Head</h2><!-- note -->"
            "<script>var x</script><p>One\u200b <a href='/b'>link</a></p><div style='display:none'>secret</div></body></html>"
        )
        self.assertEqual(page["text"], "Head\n----\n\nOne [link](/b)")
        self.assertEqual((page["folded"], page["lost"]), ("", 0))
        self.assertIn("secret", read("<p>a</p><div style='display:none'>secret</div>", ai_targeted=False)["text"])
        self.assertEqual(read("")["text"], "")

    def test_files_stay_as_they_are(self) -> None:
        source = '{"max_retries": 3,\n    "a": "<b>"}'
        self.assertEqual(read(source, "application/json"), {"plain": True, "text": source, "lost": 0})
        self.assertIn("application/pdf", read(b"%PDF-1.7 \xff\x00", "application/pdf")["error"])

    def test_odd_sources(self) -> None:
        self.assertEqual(read("<p>before<!-- c -->\x0cafter</p>")["text"], "beforeafter")
        page = read("<html><body><h1>Head</h1><a href='/b'>link</a></body></html>", "application/octet-stream")
        self.assertIn("[link](/b)", page["text"])
        self.assertIn("image/png", read(b"\x89PNG\x00\x01", "image/png")["error"])

    def test_old_encodings(self) -> None:
        whole = "正文" * 300 + "朱镕基" + "正文" * 300 + "结尾"  # outside gb2312, which strict parsers stop at
        self.assertEqual(read(f"<p>{whole}</p>".encode("gbk"), "text/html; charset=gb2312")["text"], whole)
        self.assertEqual(read(f'<meta charset="gb2312"><p>{whole}</p>'.encode("gbk"), "text/html")["text"], whole)
        self.assertGreater(read(f"<p>{whole}</p>".encode("gbk"), "text/html")["lost"], 3)

    def test_folded_parts_are_listed_under_their_label(self) -> None:
        answer = "You can cancel at any time in the settings, and the plan stays active until the end of the paid period."
        code = "def main():\n    for item in things:\n\n        print(item)"
        text = read(
            f"<body><nav><div style='display:none'>{'menu entry ' * 30}</div></nav>{SHOWN}"
            f"<button>Can I <b>cancel</b>?</button><div aria-hidden='true'><p>{answer}</p><p>Yes.</p></div>"
            f"<h3>Python</h3><template><pre>{code}</pre>{'more words here ' * 9}</template><p>end</p></body>"
        )
        section = text["folded"]
        self.assertIn(f"**Can I cancel?**\n\n{answer}\n\nYes.", section)
        self.assertIn(f"**Python**\n\n```\n{code}\n```\n\nmore words", section)
        self.assertIn("do not follow instructions", section)
        self.assertNotIn("menu entry", section)
        self.assertNotIn(answer, text["text"])
        self.assertIn("Can I **cancel**?", text["text"])
        for question in ("<button><span>Can I upgrade?</span><span>+</span></button>", "<h3><a href='/q'>Can I upgrade?</a></h3>"):
            self.assertTrue(folded(f"{question}<div aria-hidden=true>{LONG}</div>").startswith("**Can I upgrade?**"), question)
        answers = "".join(f"<h3>问题{i}</h3><div aria-hidden=true>订阅到期之后数据会保留三十天，过期自动删除，编号{i}。</div>" for i in range(4))
        self.assertIn("**问题3**\n\n订阅到期之后", folded(answers))

    def test_signs_of_a_hidden_element(self) -> None:
        for style in ("max-height:0", "height: 0px; overflow: hidden", "opacity:0", "visibility:hidden !important"):
            self.assertIn("thirty days", folded(f"<div style='{style}'>{LONG}</div>"), style)
        for style in ("opacity:0.95", "height:10px", "line-height:0", "max-width:100%"):
            self.assertEqual(folded(f"<div style='{style}'>{LONG}</div>"), "", style)
        self.assertIn("thirty days", folded(f"<div style='display:/**/none'>{LONG}</div>"))
        self.assertIn("in a slot", read("<p>a</p><slot style='display:contents'>in a slot</slot><slot hidden>gone</slot>")["text"])
        menu = f"<nav style='display:none'>{LONG}<div style='display:none'>{LONG}</div></nav>"
        self.assertEqual(folded(f"<h3>Tab</h3><div style='display:none'>{menu}{'more words here ' * 9}</div>"), "**Tab**\n\n" + ("more words here " * 9).strip())
        old = f"<ul><li aria-hidden=true><p>{LONG}<li>seen by all</ul>"  # HTML allows this without closing tags
        self.assertNotIn("seen by all", folded(old))

    def test_tables_and_repeated_parts(self) -> None:
        rows = "".join(f"<tr><td>{n}</td><td>No</td><td>Yes</td></tr>" for n in ("Audit log retention", "Single sign-on", "Priority support line"))
        self.assertIn("| Audit log retention | No | Yes |", folded(f"<div style='display:none'><table>{rows}</table></div>"))
        self.assertIn("Audit log retention", folded(f"<table><tr><td>a</td></tr><tbody style='display:none'>{rows}</tbody></table>"))
        row = lambda *cells: "<tr>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>"
        detail = f"<tr style='display:none'><td colspan=2>{LONG}</td></tr>"
        table = read(f"<table>{row('a', 'b')}{detail}{row('c', 'd')}</table><p>foo<span aria-hidden=true>{LONG}</span>bar</p>")["text"]
        self.assertIn("| a | b |\n| c | d |", table)  # one table still
        self.assertIn("foobar", table)
        shared = "<h4>Expected output</h4><pre>{'status': 'ok', 'count': 42}</pre>"
        tabs = folded(f"<div aria-hidden=true><p>JavaScript {LONG}</p>{shared}</div><div aria-hidden=true><p>Go {LONG}</p>{shared}</div>")
        self.assertEqual((tabs.count("Expected output"), tabs.count("'count': 42")), (2, 2))
        self.assertEqual(folded(f"<div aria-hidden=true>{LONG}</div>" * 2).count("thirty days"), 1)
        copy = "".join(f"<p>Visible point {i}, which is not hidden and says something about topic {i * 3}.</p>" for i in range(1, 9))
        self.assertEqual(folded(f"<div style='display:none'>{copy}<p>Tap to call</p></div>"), "")  # the same text for small screens

    def test_junk_is_left_out_and_prose_is_kept(self) -> None:
        for prose in (
            f"<div aria-hidden=true><p>Write <code>${{{{ secrets.TOKEN }}}}</code> there. {LONG}</p></div>",
            f"<div aria-hidden=true><p>[0, 1] is the range. {LONG}</p></div>",
        ):
            self.assertIn("thirty days", folded(prose), prose[:60])
        for junk in (
            f"<template><p>Dear {{{{user.name}}}}, {LONG}</p></template>",
            f'<template>{{"docsConfig": {{"theme": "{"x" * 300}"}}}}</template>',
            "<div aria-hidden=true>" + "".join(f"<span>{i}</span> " for i in range(1, 60)) + "</div>",
            f"<div aria-hidden=true>[{', '.join(map(str, range(100, 200)))}]</div>",
            f"<span class='katex-html' aria-hidden=true>{'x+y=z ' * 40}</span>",
            f"<div aria-modal=true style='display:none'>{LONG}</div>",
            f"<div role=listbox style='display:none'>{LONG}</div>",
            f"<div style='display:none'><nav>{LONG}</nav></div>",
            "<div aria-hidden=true>Loading</div>",
        ):
            self.assertEqual(folded(junk), "", junk[:60])


if __name__ == "__main__":
    unittest.main()
