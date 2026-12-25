from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tools.gather.adapters.base import AdapterResult, ErrorCode
from tools.gather.config import (
    DEFAULT_POLICY_PATH,
    classify_url,
    load_policy,
)


class TestConfigAndAdapterContract(unittest.TestCase):
    def test_load_default_policy_has_core_channels_x_github_and_douyin(self) -> None:
        self.assertTrue(DEFAULT_POLICY_PATH.exists())
        policy = load_policy()
        self.assertIn("channels", policy)
        self.assertIn("adapters", policy)
        self.assertIn("presets", policy)
        self.assertIn("domain_overrides", policy)
        self.assertIsInstance(policy["domain_overrides"], dict)

        expected_presets = {
            "default",
            "tech-research",
            "workflow-howto",
            "video-material",
        }
        self.assertEqual(set(policy["presets"].keys()), expected_presets)
        for preset_name, preset in policy["presets"].items():
            with self.subTest(preset=preset_name):
                self.assertEqual(preset["core"], ["x", "github", "douyin"])
                self.assertIsInstance(preset.get("optional"), list)
                self.assertIsInstance(preset.get("note"), str)

        expected_channels = {
            "web",
            "github",
            "youtube",
            "bilibili",
            "xiaohongshu",
            "zhihu",
            "x",
            "douyin",
        }
        self.assertTrue(expected_channels.issubset(set(policy["channels"].keys())))
        for ch_name, ch_cfg in policy["channels"].items():
            self.assertNotIn("hot_chain", ch_cfg, ch_name)
        expected_adapters = {
            "http_basic",
            "github_api",
            "scrapling",
            "firecrawl_cli",
            "opencli",
            "ytdlp",
            "douyin_dl",
            "bsk",
        }
        self.assertTrue(expected_adapters.issubset(set(policy["adapters"].keys())))
        self.assertNotIn("rss_feed", policy["adapters"])

    def test_classify_url_respects_domain_boundaries_and_case(self) -> None:
        policy = load_policy()
        web_chain = policy["channels"]["web"]["fetch_chain"]
        github_chain = policy["channels"]["github"]["fetch_chain"]
        x_chain = policy["channels"]["x"]["fetch_chain"]
        xhs_chain = policy["channels"]["xiaohongshu"]["fetch_chain"]

        cases = [
            ("https://github.com/owner/repo", ("github", github_chain)),
            ("https://api.github.com/repos/owner/repo", ("github", github_chain)),
            ("https://evil-github.com/phish", ("web", web_chain)),
            ("https://X.COM/someone/status/123", ("x", x_chain)),
            ("https://www.xiaohongshu.com/explore/abc", ("xiaohongshu", xhs_chain)),
            ("https://github.com:443/a/b", ("github", github_chain)),
            ("https://github.com./a/b", ("github", github_chain)),
            ("", ("web", web_chain)),
            ("not-a-valid-url", ("web", web_chain)),
            ("file:///etc/passwd", ("web", web_chain)),
        ]
        for url, expected in cases:
            with self.subTest(url=url):
                self.assertEqual(classify_url(url, policy), expected)

    def test_domain_override_takes_precedence_over_channel_chain(self) -> None:
        policy = load_policy()
        policy["domain_overrides"] = {
            "docs.github.com": ["scrapling_stealth", "http_basic"],
            "custom.example.org": ["firecrawl_cli"],
        }

        channel, chain = classify_url("https://docs.github.com/en/rest", policy)
        self.assertEqual(channel, "github")
        self.assertEqual(chain, ["scrapling_stealth", "http_basic"])

        # Subdomain boundary match on override
        channel_sub, chain_sub = classify_url(
            "https://sub.DOCS.GITHUB.COM:8443/page", policy
        )
        self.assertEqual(channel_sub, "github")
        self.assertEqual(chain_sub, ["scrapling_stealth", "http_basic"])

        # Boundary guard: evil-docs.github.com must NOT match docs.github.com override
        channel_evil, chain_evil = classify_url(
            "https://evil-docs.github.com/page", policy
        )
        self.assertEqual(channel_evil, "github")
        self.assertEqual(chain_evil, policy["channels"]["github"]["fetch_chain"])

        # Non-channel domain with override falls back to "web" channel name with override chain
        channel_custom, chain_custom = classify_url(
            "https://custom.example.org/post", policy
        )
        self.assertEqual(channel_custom, "web")
        self.assertEqual(chain_custom, ["firecrawl_cli"])

    def test_douyin_search_and_default_domain_overrides(self) -> None:
        policy = load_policy()
        douyin = policy["channels"]["douyin"]
        self.assertEqual(douyin["search_chain"][0], "opencli")
        self.assertEqual(douyin["search_chain"], ["opencli", "douyin_dl"])
        self.assertNotIn("hot_chain", douyin)

        raw_ch, raw_chain = classify_url(
            "https://raw.githubusercontent.com/owner/repo/main/README.md", policy
        )
        self.assertEqual(raw_ch, "github")
        self.assertEqual(raw_chain, ["http_basic", "scrapling_http"])

        zh_ch, zh_chain = classify_url("https://zhuanlan.zhihu.com/p/123456", policy)
        self.assertEqual(zh_ch, "zhihu")
        self.assertEqual(zh_chain[0], "scrapling_stealth")
        self.assertNotIn("opencli", zh_chain)

        # Regular Zhihu question pages still prefer opencli.
        zh_q_ch, zh_q_chain = classify_url("https://www.zhihu.com/question/123", policy)
        self.assertEqual(zh_q_ch, "zhihu")
        self.assertEqual(zh_q_chain[0], "opencli")

        ai_ch, ai_chain = classify_url("https://ai.google.dev/gemini-api/docs/pricing", policy)
        self.assertEqual(ai_ch, "web")
        self.assertEqual(ai_chain[0], "http_basic")
        self.assertIn("scrapling_http", ai_chain)

    def test_load_policy_rejects_missing_required_section(self) -> None:
        base_sections = {
            "channels": "[channels.web]\ndomains = []\nfetch_chain = [\"http_basic\"]\n",
            "adapters": "[adapters.http_basic]\ntimeout_sec = 20\n",
            "presets": "[presets.default]\ncore = [\"x\", \"github\"]\noptional = [\"web\"]\n",
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            for missing in ("channels", "adapters", "presets"):
                with self.subTest(missing=missing):
                    content = "\n".join(
                        v for k, v in base_sections.items() if k != missing
                    )
                    bad_path = Path(tmpdir) / f"missing_{missing}.toml"
                    bad_path.write_text(content, encoding="utf-8")
                    with self.assertRaises(ValueError):
                        load_policy(bad_path)

            # Omitting [domain_overrides] should succeed and default to {}
            valid_path = Path(tmpdir) / "valid_no_overrides.toml"
            valid_path.write_text("\n".join(base_sections.values()), encoding="utf-8")
            loaded = load_policy(valid_path)
            self.assertEqual(loaded["domain_overrides"], {})

    def test_adapter_result_defaults_and_error_codes(self) -> None:
        expected_codes = {
            "OK",
            "NOT_INSTALLED",
            "BLOCKED_ANTIBOT",
            "RISK_CONTROL",
            "AUTH_REQUIRED",
            "HUMAN_BROWSER_NEEDED",
            "TIMEOUT",
            "EMPTY",
            "NOT_FOUND",
            "EXEC_ERROR",
            "WRITE_FORBIDDEN",
        }
        self.assertEqual({code.name for code in ErrorCode}, expected_codes)
        self.assertTrue(issubclass(ErrorCode, str))

        r1 = AdapterResult(
            ok=True,
            adapter="http_basic",
            content="hello",
            error_code=ErrorCode.OK,
        )
        r2 = AdapterResult(
            ok=False,
            adapter="opencli",
            content="",
            error_code=ErrorCode.TIMEOUT,
        )
        self.assertIsNone(r1.error_message)
        self.assertEqual(r1.duration_ms, 0)
        self.assertEqual(r1.meta, {})
        self.assertIsNone(r1.action_required)
        r1.meta["k"] = "v"
        self.assertEqual(r2.meta, {})


if __name__ == "__main__":
    unittest.main()
