from __future__ import annotations

import contextlib
import http.server
import json
import os
import socketserver
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from tools.gather.adapters.base import AdapterResult, ErrorCode
from tools.gather.guard import RateGuard
from tools.gather.router import GatherRouter, build_default_registry

WORKSPACE_ROOT = Path(__file__).resolve().parents[3]
GATHER_BIN = Path.home() / ".local" / "bin" / "gather"
GATHER_SCRIPT = WORKSPACE_ROOT / "tools" / "gather" / "gather.py"


def _make_policy(
    *,
    channels: dict | None = None,
    domain_overrides: dict | None = None,
    adapters: dict | None = None,
) -> dict:
    base_channels = {
        "web": {
            "domains": [],
            "fetch_chain": ["http_basic"],
            "search_chain": ["firecrawl_cli"],
            "hot_chain": [],
        },
        "github": {
            "domains": ["github.com"],
            "fetch_chain": ["github_api", "http_basic"],
            "search_chain": ["github_api"],
            "hot_chain": ["github_api"],
        },
        "xiaohongshu": {
            "domains": ["xiaohongshu.com"],
            "fetch_chain": ["opencli", "bsk_handoff"],
            "search_chain": ["opencli"],
            "hot_chain": [],
            "rate_limit": {
                "min_interval_sec": 4,
                "max_interval_sec": 9,
                "circuit_breaker_cooldown_sec": 1800,
            },
        },
        "x": {
            "domains": ["x.com"],
            "fetch_chain": ["opencli", "bsk_handoff"],
            "search_chain": ["opencli"],
            "hot_chain": ["opencli"],
            "rate_limit": {
                "min_interval_sec": 3,
                "max_interval_sec": 7,
                "circuit_breaker_cooldown_sec": 1800,
            },
        },
    }
    if channels:
        base_channels.update(channels)
    return {
        "channels": base_channels,
        "domain_overrides": domain_overrides or {},
        "adapters": adapters
        or {
            "http_basic": {"timeout_sec": 10},
            "scrapling": {"binary": "~/.local/bin/scrapling", "timeout_sec": 30},
            "bsk": {"binary": "bsk", "timeout_sec": 30},
        },
        "presets": {
            "default": {
                "core": ["x", "github"],
                "optional": ["web"],
                "note": "Default preset",
            }
        },
    }


class TestDefaultRegistry(unittest.TestCase):
    def test_build_default_registry_exposes_expected_adapters_and_modes(self) -> None:
        reg = build_default_registry()
        expected = {
            "http_basic": {"fetch"},
            "github_api": {"fetch", "search"},
            "ytdlp": {"fetch", "search"},
            "scrapling_http": {"fetch"},
            "scrapling_stealth": {"fetch"},
            "firecrawl_cli": {"fetch", "search"},
            "opencli": {"fetch", "search"},
            "douyin_dl": {"fetch", "search"},
            "bsk_handoff": {"fetch"},
            "bsk": {"fetch"},
            "arxiv": {"fetch", "search"},
            "openalex": {"fetch", "search"},
            "wikimedia": {"search"},
            "nasa": {"search"},
            "internet_archive": {"search"},
            "pexels": {"search"},
        }
        self.assertEqual(set(reg.keys()), set(expected.keys()))
        for name, modes in expected.items():
            with self.subTest(adapter=name):
                self.assertEqual(set(reg[name].keys()), modes)
                for mode in modes:
                    self.assertTrue(callable(reg[name][mode]))

    def test_build_default_registry_dispatches_to_underlying_adapters(self) -> None:
        reg = build_default_registry()
        ok_res = lambda name: AdapterResult(True, name, f"ok:{name}", ErrorCode.OK)
        with contextlib.ExitStack() as stack:
            def _p(target: str, name: str):
                return stack.enter_context(mock.patch(target, return_value=ok_res(name)))

            m_http = _p("tools.gather.adapters.http_basic.fetch", "http_basic")
            m_gh_f = _p("tools.gather.adapters.github_api.fetch", "github_api")
            m_gh_s = _p("tools.gather.adapters.github_api.search", "github_api")
            m_yt_f = _p("tools.gather.adapters.ytdlp_adapter.fetch", "ytdlp")
            m_yt_s = _p("tools.gather.adapters.ytdlp_adapter.search", "ytdlp")
            m_sc_h = _p("tools.gather.adapters.scrapling_cli.fetch_http", "scrapling_http")
            m_sc_s = _p("tools.gather.adapters.scrapling_cli.fetch_stealth", "scrapling_stealth")
            m_fc_f = _p("tools.gather.adapters.firecrawl_cli.fetch", "firecrawl_cli")
            m_fc_s = _p("tools.gather.adapters.firecrawl_cli.search", "firecrawl_cli")
            m_oc_f = _p("tools.gather.adapters.opencli_adapter.fetch", "opencli")
            m_oc_s = _p("tools.gather.adapters.opencli_adapter.search", "opencli")
            m_dy_f = _p("tools.gather.adapters.douyin_dl.fetch", "douyin_dl")
            m_dy_s = _p("tools.gather.adapters.douyin_dl.search", "douyin_dl")
            m_bsk_h = _p("tools.gather.adapters.bsk_adapter.handoff", "bsk_handoff")
            m_bsk_a = _p("tools.gather.adapters.bsk_adapter.fetch_active", "bsk")
            m_ax_f = _p("tools.gather.adapters.academic_api.fetch_arxiv", "arxiv")
            m_ax_s = _p("tools.gather.adapters.academic_api.search_arxiv", "arxiv")
            m_oa_f = _p("tools.gather.adapters.academic_api.fetch_openalex", "openalex")
            m_oa_s = _p("tools.gather.adapters.academic_api.search_openalex", "openalex")
            m_wm_s = _p("tools.gather.adapters.open_media.search_wikimedia", "wikimedia")
            m_na_s = _p("tools.gather.adapters.open_media.search_nasa", "nasa")
            m_ia_s = _p("tools.gather.adapters.open_media.search_internet_archive", "internet_archive")
            m_px_s = _p("tools.gather.adapters.open_media.search_pexels", "pexels")
            cfg = {"timeout_sec": 15}
            self.assertEqual(reg["http_basic"]["fetch"]("web", "https://a.test", cfg).adapter, "http_basic")
            m_http.assert_called_once_with("https://a.test", cfg)

            self.assertEqual(reg["github_api"]["fetch"]("github", "https://github.com/a/b", cfg).adapter, "github_api")
            m_gh_f.assert_called_once_with("https://github.com/a/b", cfg)
            self.assertEqual(reg["github_api"]["search"]("github", "agent", 5, cfg).adapter, "github_api")
            m_gh_s.assert_called_once_with("agent", 5, cfg)

            self.assertEqual(
                reg["ytdlp"]["fetch"]("bilibili", "https://b23.tv/x", cfg, include_comments=True, audio=True).adapter,
                "ytdlp",
            )
            self.assertEqual(m_yt_f.call_args.args, ("https://b23.tv/x", cfg))
            self.assertEqual(m_yt_f.call_args.kwargs["channel"], "bilibili")
            self.assertTrue(m_yt_f.call_args.kwargs["include_comments"])
            self.assertTrue(m_yt_f.call_args.kwargs["audio"])

            self.assertEqual(reg["ytdlp"]["search"]("youtube", "llm", 4, cfg).adapter, "ytdlp")
            self.assertEqual(m_yt_s.call_args.args, ("llm", 4, cfg))

            self.assertEqual(reg["scrapling_http"]["fetch"]("web", "https://a.test", cfg).adapter, "scrapling_http")
            self.assertEqual(m_sc_h.call_args.args, ("https://a.test", cfg))
            self.assertEqual(reg["scrapling_stealth"]["fetch"]("web", "https://a.test", cfg).adapter, "scrapling_stealth")
            self.assertEqual(m_sc_s.call_args.args, ("https://a.test", cfg))

            self.assertEqual(reg["firecrawl_cli"]["fetch"]("web", "https://a.test", cfg).adapter, "firecrawl_cli")
            self.assertEqual(m_fc_f.call_args.args, ("https://a.test", cfg))
            self.assertEqual(reg["firecrawl_cli"]["search"]("web", "rag", 3, cfg).adapter, "firecrawl_cli")
            self.assertEqual(m_fc_s.call_args.args, ("rag", 3, cfg))

            self.assertEqual(reg["opencli"]["fetch"]("xiaohongshu", "https://xhs.test/1", cfg, include_comments=True).adapter, "opencli")
            self.assertEqual(m_oc_f.call_args.args, ("xiaohongshu", "https://xhs.test/1", cfg))
            self.assertTrue(m_oc_f.call_args.kwargs["include_comments"])
            self.assertEqual(reg["opencli"]["search"]("x", "ai", 8, cfg).adapter, "opencli")
            self.assertEqual(m_oc_s.call_args.args, ("x", "ai", 8, cfg))

            self.assertEqual(reg["douyin_dl"]["fetch"]("douyin", "https://douyin.com/v/1", cfg).adapter, "douyin_dl")
            self.assertEqual(m_dy_f.call_args.args, ("https://douyin.com/v/1", cfg))
            self.assertEqual(reg["douyin_dl"]["search"]("douyin", "clip", 6, cfg).adapter, "douyin_dl")
            self.assertEqual(m_dy_s.call_args.args, ("clip", 6, cfg))

            self.assertEqual(reg["bsk_handoff"]["fetch"]("x", "https://x.com/1", cfg).adapter, "bsk_handoff")
            self.assertEqual(m_bsk_h.call_args.args, ("https://x.com/1", cfg))
            self.assertEqual(reg["bsk"]["fetch"]("x", "https://x.com/1", cfg).adapter, "bsk")
            self.assertEqual(m_bsk_a.call_args.args, ("https://x.com/1", cfg))

            self.assertEqual(reg["arxiv"]["fetch"]("arxiv", "https://arxiv.org/abs/2610.22367", cfg).adapter, "arxiv")
            self.assertEqual(m_ax_f.call_args.args, ("https://arxiv.org/abs/2610.22367", cfg))
            self.assertEqual(reg["arxiv"]["search"]("arxiv", "agent", 5, cfg).adapter, "arxiv")
            self.assertEqual(m_ax_s.call_args.args, ("agent", 5, cfg))
            self.assertEqual(reg["openalex"]["fetch"]("openalex", "https://openalex.org/W123", cfg).adapter, "openalex")
            self.assertEqual(m_oa_f.call_args.args, ("https://openalex.org/W123", cfg))
            self.assertEqual(reg["openalex"]["search"]("openalex", "agent", 5, cfg).adapter, "openalex")
            self.assertEqual(m_oa_s.call_args.args, ("agent", 5, cfg))
            self.assertEqual(reg["wikimedia"]["search"]("media", "rocket", 3, cfg).adapter, "wikimedia")
            self.assertEqual(m_wm_s.call_args.args, ("rocket", 3, cfg))
            self.assertEqual(reg["nasa"]["search"]("media", "mars", 3, cfg).adapter, "nasa")
            self.assertEqual(m_na_s.call_args.args, ("mars", 3, cfg))
            self.assertEqual(reg["internet_archive"]["search"]("media", "apollo", 3, cfg).adapter, "internet_archive")
            self.assertEqual(m_ia_s.call_args.args, ("apollo", 3, cfg))
            self.assertEqual(reg["pexels"]["search"]("media", "city", 3, cfg).adapter, "pexels")
            self.assertEqual(m_px_s.call_args.args, ("city", 3, cfg))

    def test_router_passes_shared_scrapling_and_bsk_adapter_configs(self) -> None:
        seen_cfgs: list[tuple[str, dict]] = []

        def fake_scrapling(channel, url, cfg, **opts):
            seen_cfgs.append(("scrapling_http", cfg))
            return AdapterResult(True, "scrapling_http", "ok content", ErrorCode.OK)

        def fake_bsk_handoff(channel, url, cfg, **opts):
            seen_cfgs.append(("bsk_handoff", cfg))
            return AdapterResult(
                False,
                "bsk_handoff",
                "",
                ErrorCode.HUMAN_BROWSER_NEEDED,
                error_message="need human",
                action_required="HUMAN_BROWSER",
            )

        policy = _make_policy(
            channels={
                "web": {
                    "domains": [],
                    "fetch_chain": ["scrapling_http"],
                    "search_chain": [],
                    "hot_chain": [],
                },
                "x": {
                    "domains": ["x.com"],
                    "fetch_chain": ["bsk_handoff"],
                    "search_chain": [],
                    "hot_chain": [],
                },
            },
            adapters={
                "scrapling": {"binary": "/custom/scrapling", "impersonate": "chrome"},
                "bsk": {"binary": "/custom/bsk", "timeout_sec": 45},
            },
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            guard = RateGuard(data_dir / "state.sqlite")
            router = GatherRouter(
                policy=policy,
                guard=guard,
                registry={
                    "scrapling_http": {"fetch": fake_scrapling},
                    "bsk_handoff": {"fetch": fake_bsk_handoff},
                },
                data_dir=data_dir,
            )
            r1 = router.run_fetch("https://example.com/a")
            r2 = router.run_fetch("https://x.com/user/status/1")

        self.assertTrue(r1["ok"])
        self.assertFalse(r2["ok"])
        self.assertEqual(seen_cfgs[0][1].get("binary"), "/custom/scrapling")
        self.assertEqual(seen_cfgs[1][1].get("binary"), "/custom/bsk")


class TestGatherRouterBehavior(unittest.TestCase):
    def test_fallback_skips_not_installed_and_antibot_then_writes_output_and_telemetry(self) -> None:
        calls: list[str] = []
        full_body = "# Extracted Article\n\n" + ("A" * 980)

        def ad_missing(channel, url, cfg, **opts):
            calls.append("a_missing")
            return AdapterResult(False, "a_missing", "", ErrorCode.NOT_INSTALLED, "missing", 2)

        def ad_antibot(channel, url, cfg, **opts):
            calls.append("b_antibot")
            return AdapterResult(False, "b_antibot", "", ErrorCode.BLOCKED_ANTIBOT, "403 cf", 15)

        def ad_ok(channel, url, cfg, **opts):
            calls.append("c_ok")
            return AdapterResult(True, "c_ok", full_body, ErrorCode.OK, duration_ms=42)

        policy = _make_policy(
            channels={
                "web": {
                    "domains": [],
                    "fetch_chain": ["a_missing", "b_antibot", "c_ok"],
                    "search_chain": [],
                    "hot_chain": [],
                }
            }
        )
        registry = {
            "a_missing": {"fetch": ad_missing},
            "b_antibot": {"fetch": ad_antibot},
            "c_ok": {"fetch": ad_ok},
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            guard = RateGuard(data_dir / "state.sqlite")
            router = GatherRouter(policy, guard, registry, data_dir)
            env = router.run_fetch("https://example.com/post")

            self.assertEqual(calls, ["a_missing", "b_antibot", "c_ok"])
            self.assertTrue(env["ok"])
            self.assertEqual(env["mode"], "fetch")
            self.assertEqual(env["channel"], "web")
            self.assertEqual(env["adapter_used"], "c_ok")
            self.assertEqual(env["chars"], len(full_body))
            self.assertEqual(len(env["preview"]), 400)
            self.assertEqual(env["preview"], full_body[:400])
            self.assertIsNone(env["action_required"])
            self.assertIsNone(env["error"])
            self.assertEqual(
                [a["status"] for a in env["attempts"]],
                ["skipped_not_installed", "failed", "ok"],
            )

            out_file = Path(env["output_path"])
            self.assertTrue(out_file.is_file())
            self.assertEqual(out_file.read_text(encoding="utf-8"), full_body)

            runs_lines = (data_dir / "runs.jsonl").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(runs_lines), 1)
            run_rec = json.loads(runs_lines[0])
            self.assertEqual(run_rec["run_id"], env["run_id"])
            self.assertTrue(run_rec["ok"])
            self.assertEqual(run_rec["adapter_used"], "c_ok")

    def test_risk_control_halts_chain_trips_cooldown_and_blocks_even_with_via(self) -> None:
        calls: list[str] = []

        def opencli_risk(channel, url, cfg, **opts):
            calls.append(f"opencli_fetch:{channel}")
            return AdapterResult(
                False,
                "opencli",
                "",
                ErrorCode.RISK_CONTROL,
                "300017 securityBlock=true",
                30,
            )

        def opencli_search(channel, query, limit, cfg, **opts):
            calls.append(f"opencli_search:{channel}")
            return AdapterResult(True, "opencli", "should not run during cooldown", ErrorCode.OK)

        def bsk_handoff(channel, url, cfg, **opts):
            calls.append("bsk_handoff")
            return AdapterResult(
                False,
                "bsk_handoff",
                "",
                ErrorCode.HUMAN_BROWSER_NEEDED,
                action_required="HUMAN_BROWSER",
            )

        def github_ok(channel, url, cfg, **opts):
            calls.append("github_api")
            return AdapterResult(True, "github_api", "# Repo", ErrorCode.OK)

        policy = _make_policy()
        registry = {
            "opencli": {"fetch": opencli_risk, "search": opencli_search},
            "bsk_handoff": {"fetch": bsk_handoff},
            "github_api": {"fetch": github_ok},
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            guard = RateGuard(data_dir / "state.sqlite")
            router = GatherRouter(policy, guard, registry, data_dir, sleep_fn=lambda _: None)

            # 1. RISK_CONTROL halts chain immediately (bsk_handoff NOT called)
            env1 = router.run_fetch("https://www.xiaohongshu.com/explore/123")
            self.assertFalse(env1["ok"])
            self.assertEqual(env1["channel"], "xiaohongshu")
            self.assertEqual(env1["action_required"], "COOLDOWN_ACTIVE")
            self.assertEqual(env1["error"]["code"], "RISK_CONTROL")
            self.assertEqual(calls, ["opencli_fetch:xiaohongshu"])
            self.assertIsNotNone(guard.check_cooldown("xiaohongshu"))

            # 2. Active circuit breaker rejects subsequent call EVEN WITH --via
            calls.clear()
            env2 = router.run_fetch(
                "https://www.xiaohongshu.com/explore/456",
                via="opencli",
            )
            env3 = router.run_search("xiaohongshu", "agent", via="opencli")
            self.assertFalse(env2["ok"])
            self.assertEqual(env2["action_required"], "COOLDOWN_ACTIVE")
            self.assertEqual(env2["error"]["code"], "COOLDOWN_ACTIVE")
            self.assertGreater(env2["error"]["remaining_sec"], 0)
            self.assertFalse(env3["ok"])
            self.assertEqual(env3["action_required"], "COOLDOWN_ACTIVE")
            self.assertEqual(calls, [])

            # 3. Other channels remain completely unaffected
            env_gh = router.run_fetch("https://github.com/openai/openai-python")
            self.assertTrue(env_gh["ok"])
            self.assertEqual(calls, ["github_api"])

            # 4. Explicit clear_cooldown restores access
            self.assertTrue(guard.clear_cooldown("xiaohongshu"))
            calls.clear()
            env4 = router.run_search("xiaohongshu", "agent", via="opencli")
            self.assertTrue(env4["ok"])
            self.assertEqual(calls, ["opencli_search:xiaohongshu"])

            runs_lines = (data_dir / "runs.jsonl").read_text(encoding="utf-8").splitlines()
            statuses = [json.loads(line)["status"] for line in runs_lines]
            self.assertIn("cooldown_active", statuses)

    def test_auth_human_write_forbidden_stop_and_install_adapter_fallback(self) -> None:
        calls: list[str] = []

        def auth_fail(channel, url, cfg, **opts):
            calls.append("auth_fail")
            return AdapterResult(False, "auth_fail", "", ErrorCode.AUTH_REQUIRED, "login needed")

        def human_need(channel, url, cfg, **opts):
            calls.append("human_need")
            return AdapterResult(
                False,
                "human_need",
                "",
                ErrorCode.HUMAN_BROWSER_NEEDED,
                "captcha",
                action_required="HUMAN_BROWSER",
            )

        def write_forb(channel, url, cfg, **opts):
            calls.append("write_forb")
            return AdapterResult(False, "write_forb", "", ErrorCode.WRITE_FORBIDDEN, "read-only")

        def missing_ad(channel, url, cfg, **opts):
            calls.append("missing_ad")
            return AdapterResult(False, "missing_ad", "", ErrorCode.NOT_INSTALLED, "not found")

        def never_called(channel, url, cfg, **opts):
            calls.append("never_called")
            return AdapterResult(True, "never_called", "nope", ErrorCode.OK)

        registry = {
            "auth_fail": {"fetch": auth_fail},
            "human_need": {"fetch": human_need},
            "write_forb": {"fetch": write_forb},
            "missing_ad": {"fetch": missing_ad},
            "never_called": {"fetch": never_called},
        }
        policy = _make_policy(
            channels={
                "ch_auth": {"domains": [], "fetch_chain": ["auth_fail", "never_called"]},
                "ch_human": {"domains": [], "fetch_chain": ["human_need", "never_called"]},
                "ch_write": {"domains": [], "fetch_chain": ["write_forb", "never_called"]},
                "ch_missing": {"domains": [], "fetch_chain": ["missing_ad", "missing_ad"]},
            }
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            guard = RateGuard(data_dir / "state.sqlite")
            router = GatherRouter(policy, guard, registry, data_dir)

            calls.clear()
            r_auth = router.run_fetch("https://example.com", channel="ch_auth")
            self.assertFalse(r_auth["ok"])
            self.assertEqual(r_auth["action_required"], "LOGIN_REQUIRED")
            self.assertEqual(r_auth["error"]["code"], "AUTH_REQUIRED")
            self.assertEqual(calls, ["auth_fail"])

            calls.clear()
            r_human = router.run_fetch("https://example.com", channel="ch_human")
            self.assertFalse(r_human["ok"])
            self.assertEqual(r_human["action_required"], "HUMAN_BROWSER")
            self.assertEqual(r_human["error"]["code"], "HUMAN_BROWSER_NEEDED")
            self.assertEqual(calls, ["human_need"])

            calls.clear()
            r_write = router.run_fetch("https://example.com", channel="ch_write")
            self.assertFalse(r_write["ok"])
            self.assertIsNone(r_write["action_required"])
            self.assertEqual(r_write["error"]["code"], "WRITE_FORBIDDEN")
            self.assertEqual(calls, ["write_forb"])

            calls.clear()
            r_missing = router.run_fetch("https://example.com", channel="ch_missing")
            self.assertFalse(r_missing["ok"])
            self.assertEqual(r_missing["action_required"], "INSTALL_ADAPTER")
            self.assertEqual(calls, ["missing_ad", "missing_ad"])

            r_unknown = router.run_fetch("https://example.com", via="nonexistent_adapter")
            self.assertFalse(r_unknown["ok"])
            self.assertEqual(r_unknown["error"]["code"], "EXEC_ERROR")

            def busy_timeout(channel, query, limit, cfg, **opts):
                return AdapterResult(
                    False,
                    "opencli",
                    "",
                    ErrorCode.TIMEOUT,
                    "SESSION_BUSY",
                    meta={"session_busy": True, "retry_after_sec": 45, "hint": "wait 45s"},
                )

            router_busy = GatherRouter(
                _make_policy(),
                guard,
                {"opencli": {"search": busy_timeout}},
                data_dir,
                sleep_fn=lambda _: None,
            )
            r_busy = router_busy.run_search("x", "agent")
            self.assertFalse(r_busy["ok"])
            self.assertEqual(r_busy["error"]["code"], "TIMEOUT")
            self.assertTrue(r_busy["error"]["session_busy"])
            self.assertEqual(r_busy["error"]["retry_after_sec"], 45)
            self.assertEqual(r_busy["error"]["hint"], "wait 45s")

    def test_domain_overrides_explicit_channel_and_no_fallback(self) -> None:
        calls: list[str] = []

        def first_fail(channel, url, cfg, **opts):
            calls.append(f"first:{channel}")
            return AdapterResult(False, "first", "", ErrorCode.EMPTY, "empty")

        def second_ok(channel, url, cfg, **opts):
            calls.append(f"second:{channel}")
            return AdapterResult(True, "second", "# Second Result", ErrorCode.OK)

        policy = _make_policy(
            channels={
                "web": {"domains": [], "fetch_chain": ["first", "second"]},
                "custom": {"domains": [], "fetch_chain": ["second", "first"]},
            },
            domain_overrides={"docs.example.org": ["second", "first"]},
        )
        registry = {
            "first": {"fetch": first_fail},
            "second": {"fetch": second_ok},
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            guard = RateGuard(data_dir / "state.sqlite")
            router = GatherRouter(policy, guard, registry, data_dir)

            # domain_overrides puts "second" ahead of "first"
            calls.clear()
            r_override = router.run_fetch("https://docs.example.org/guide")
            self.assertTrue(r_override["ok"])
            self.assertEqual(calls, ["second:web"])

            # explicit channel="custom" picks custom's chain
            calls.clear()
            r_explicit = router.run_fetch("https://other.example.net/page", channel="custom")
            self.assertTrue(r_explicit["ok"])
            self.assertEqual(calls, ["second:custom"])

            # no_fallback=True stops after first adapter
            calls.clear()
            r_nofb = router.run_fetch("https://other.example.net/page", no_fallback=True)
            self.assertFalse(r_nofb["ok"])
            self.assertEqual(calls, ["first:web"])

    def test_rate_limit_sleep_fn_called_and_skips_handoff_or_uninstalled(self) -> None:
        sleeps: list[float] = []

        def ok_adapter(channel, url, cfg, **opts):
            return AdapterResult(True, "ok_adapter", "# Content", ErrorCode.OK)

        def handoff_adapter(channel, url, cfg, **opts):
            return AdapterResult(
                False,
                "bsk_handoff",
                "",
                ErrorCode.HUMAN_BROWSER_NEEDED,
                action_required="HUMAN_BROWSER",
            )

        policy = _make_policy(
            channels={
                "limited": {
                    "domains": [],
                    "fetch_chain": ["ok_adapter"],
                    "rate_limit": {
                        "min_interval_sec": 3,
                        "max_interval_sec": 3,
                        "circuit_breaker_cooldown_sec": 600,
                    },
                },
                "limited_handoff": {
                    "domains": [],
                    "fetch_chain": ["bsk_handoff"],
                    "rate_limit": {
                        "min_interval_sec": 5,
                        "max_interval_sec": 5,
                        "circuit_breaker_cooldown_sec": 600,
                    },
                },
                "xiaohongshu": {
                    "domains": ["xiaohongshu.com"],
                    "fetch_chain": ["opencli"],
                    "rate_limit": {
                        "min_interval_sec": 5,
                        "max_interval_sec": 5,
                        "circuit_breaker_cooldown_sec": 600,
                    },
                },
            }
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            guard = RateGuard(data_dir / "state.sqlite")
            registry = {
                "ok_adapter": {"fetch": ok_adapter},
                "bsk_handoff": {"fetch": handoff_adapter},
            }
            router = GatherRouter(policy, guard, registry, data_dir, sleep_fn=sleeps.append)

            # First active call reserves slot -> wait 0 -> no sleep
            self.assertTrue(router.run_fetch("https://a.test/1", channel="limited")["ok"])
            self.assertEqual(sleeps, [])

            # Second active call reserves slot -> wait > 0 -> sleep_fn called
            self.assertTrue(router.run_fetch("https://a.test/2", channel="limited")["ok"])
            self.assertEqual(len(sleeps), 1)
            self.assertGreater(sleeps[0], 0.0)

            # bsk_handoff must never reserve slot or sleep
            sleeps.clear()
            router.run_fetch("https://a.test/3", channel="limited_handoff")
            router.run_fetch("https://a.test/4", channel="limited_handoff")
            self.assertEqual(sleeps, [])

            # Uninstalled real adapter from build_default_registry must not sleep
            real_reg = build_default_registry()
            real_router = GatherRouter(policy, guard, real_reg, data_dir, sleep_fn=sleeps.append)
            with mock.patch("shutil.which", return_value=None):
                r1 = real_router.run_fetch("https://www.xiaohongshu.com/explore/5", channel="xiaohongshu")
                r2 = real_router.run_fetch("https://www.xiaohongshu.com/explore/6", channel="xiaohongshu")
            self.assertEqual(r1["action_required"], "INSTALL_ADAPTER")
            self.assertEqual(r2["action_required"], "INSTALL_ADAPTER")
            self.assertEqual(sleeps, [])

    def test_run_search_and_degradation_warnings_for_fallback_and_comments(self) -> None:
        sleeps: list[float] = []

        def fake_search(channel, query, limit, cfg, **opts):
            return AdapterResult(True, "github_api", f"# Search {query} ({limit})", ErrorCode.OK)

        def gh_403(channel, url, cfg, **opts):
            return AdapterResult(False, "github_api", "", ErrorCode.BLOCKED_ANTIBOT, "HTTP 403: rate limit exceeded")

        def http_ok(channel, url, cfg, **opts):
            return AdapterResult(True, "http_basic", "# Raw HTML page", ErrorCode.OK)

        def opencli_comments_fail(channel, url, cfg, **opts):
            cb = opts.get("before_next_call_fn")
            self.assertTrue(callable(cb))
            cb()
            return AdapterResult(
                True,
                "opencli",
                "# Post Title\n\nBody",
                ErrorCode.OK,
                meta={"comments_error": "comments timeout"},
            )

        policy = _make_policy()
        registry = {
            "github_api": {"search": fake_search, "fetch": gh_403},
            "http_basic": {"fetch": http_ok},
            "opencli": {"fetch": opencli_comments_fail},
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            guard = RateGuard(data_dir / "state.sqlite")
            router = GatherRouter(policy, guard, registry, data_dir, sleep_fn=sleeps.append)

            r_search = router.run_search("github", "sandbox", limit=5)
            self.assertTrue(r_search["ok"])
            self.assertEqual(r_search["mode"], "search")
            self.assertNotIn("degraded", r_search)
            self.assertTrue(Path(r_search["output_path"]).is_file())

            # Falling back from github_api (high) to http_basic (low) must surface degraded + warning.
            r_deg = router.run_fetch("https://github.com/org/repo")
            self.assertTrue(r_deg["ok"])
            self.assertTrue(r_deg.get("degraded"))
            self.assertTrue(any("github_api" in w and "http_basic" in w for w in r_deg.get("warnings", [])))

            # Comments failure must surface degraded + warning + Markdown note AND pace the second slot.
            r_cmt = router.run_fetch("https://www.xiaohongshu.com/explore/123", include_comments=True)
            self.assertTrue(r_cmt["ok"])
            self.assertTrue(r_cmt.get("degraded"))
            self.assertTrue(any("comments timeout" in w for w in r_cmt.get("warnings", [])))
            self.assertIn("Failed to fetch comments: comments timeout", Path(r_cmt["output_path"]).read_text(encoding="utf-8"))
            self.assertEqual(len(sleeps), 1)
            self.assertGreater(sleeps[0], 0.0)

    def test_run_fetch_audio_routes_to_data_dir_audio_markdown_and_envelope(self) -> None:
        def fake_runner(cmd, **kwargs):
            tmpdir = Path(cmd[cmd.index("-o") + 1]).parent
            (tmpdir / "vid9.info.json").write_text(
                json.dumps(
                    {
                        "id": "vid9",
                        "title": "Audio Routing Demo",
                        "webpage_url": "https://www.youtube.com/watch?v=vid9",
                    }
                ),
                encoding="utf-8",
            )
            if "--skip-download" not in cmd:
                (tmpdir / "vid9.m4a").write_bytes(b"M4A_ROUTER_BYTES")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        policy = _make_policy(
            channels={
                "youtube": {
                    "domains": ["youtube.com", "youtu.be"],
                    "fetch_chain": ["ytdlp"],
                    "search_chain": ["ytdlp"],
                    "hot_chain": [],
                }
            },
            adapters={"ytdlp": {"binary": "yt-dlp", "timeout_sec": 30}},
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "gather-data"
            guard = RateGuard(data_dir / "state.sqlite")
            with mock.patch("shutil.which", return_value="/usr/local/bin/yt-dlp"):
                reg = build_default_registry()
                orig_ytdlp_fetch = reg["ytdlp"]["fetch"]
                reg["ytdlp"]["fetch"] = (
                    lambda ch, url, cfg, **opts: orig_ytdlp_fetch(
                        ch, url, cfg, runner=fake_runner, **opts
                    )
                )
                router = GatherRouter(policy, guard, reg, data_dir)

                # Normal fetch without --audio must NOT create data_dir / "audio" or emit audio_path.
                env_no_audio = router.run_fetch("https://www.youtube.com/watch?v=vid9")
                self.assertTrue(env_no_audio["ok"])
                self.assertNotIn("audio_path", env_no_audio)
                self.assertFalse((data_dir / "audio").exists())

                # Fetch with audio=True places .m4a under data_dir / "audio" / YYYY-MM-DD,
                # writes audio_path in Markdown, and exposes audio_path in envelope.
                env_audio = router.run_fetch("https://www.youtube.com/watch?v=vid9", audio=True)
                self.assertTrue(env_audio["ok"])
                self.assertIn("audio_path", env_audio)
                audio_path = Path(env_audio["audio_path"])
                self.assertTrue(audio_path.is_file())
                self.assertEqual(audio_path.read_bytes(), b"M4A_ROUTER_BYTES")
                self.assertTrue(audio_path.resolve().is_relative_to((data_dir / "audio").resolve()))
                self.assertEqual(
                    audio_path.parent.name, Path(env_audio["output_path"]).parent.name
                )
                md_text = Path(env_audio["output_path"]).read_text(encoding="utf-8")
                self.assertIn(str(audio_path), md_text)


class _FixtureHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/article":
            body = (
                "<html><head><title>Local Fixture</title></head>"
                "<body><main><p>This local fixture page has plenty of clean readable text "
                "for cross-cwd gather CLI verification. " + "More body text. " * 30 + "</p></main></body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/rss.xml":
            body = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<rss version="2.0"><channel><title>Local RSS</title>'
                "<item><title>Local Item</title><link>http://127.0.0.1/item1</link>"
                "<guid>local-1</guid><description>Local feed item body.</description></item>"
                "</channel></rss>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/rss+xml; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        del format, args


class _ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


class TestGatherCliSubprocess(unittest.TestCase):
    def _cli_cmd(self) -> list[str]:
        target = GATHER_BIN if GATHER_BIN.exists() else GATHER_SCRIPT
        return [str(target)]

    def _run_cli(self, *args: str, cwd: str = "/tmp") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*self._cli_cmd(), *args],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

    def test_symlink_and_cross_cwd_info_commands(self) -> None:
        self.assertTrue(GATHER_SCRIPT.exists())
        self.assertTrue(os.access(GATHER_SCRIPT, os.X_OK), "gather.py must be executable")
        self.assertTrue(GATHER_BIN.is_symlink(), "~/.local/bin/gather must be a symlink")
        self.assertEqual(GATHER_BIN.resolve(), GATHER_SCRIPT.resolve())

        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "gather-data"

            # presets from /tmp
            p_presets = self._run_cli("--data-dir", str(data_dir), "presets", cwd="/tmp")
            self.assertEqual(p_presets.returncode, 0, p_presets.stderr)
            presets_json = json.loads(p_presets.stdout)
            self.assertTrue(presets_json["ok"])
            self.assertEqual(presets_json["core_channels"], ["x", "github", "douyin"])
            self.assertIn("tech-research", presets_json["presets"])
            self.assertNotIn("hotspot-radar", presets_json["presets"])

            # doctor --fast from /tmp
            p_doc = self._run_cli("--data-dir", str(data_dir), "doctor", "--fast", cwd="/tmp")
            self.assertEqual(p_doc.returncode, 0, p_doc.stderr)
            doc_json = json.loads(p_doc.stdout)
            self.assertTrue(doc_json["ok"])
            self.assertIn("credentials", doc_json)
            self.assertIn("github", doc_json["credentials"])
            self.assertIn("warnings", doc_json)
            expected_checks = {
                "python3",
                "yt-dlp",
                "ffmpeg",
                "ffprobe",
                "scrapling",
                "opencli",
                "npx",
                "douyin-dl",
                "bsk",
                "~/tools/yt_cookies.txt",
                "~/tools/bili_cookies.txt",
            }
            self.assertEqual(set(doc_json["checks"].keys()), expected_checks)
            for name, info in doc_json["checks"].items():
                self.assertIn("ready", info, name)
                self.assertIn("path", info, name)
                self.assertIn("install_hint", info, name)
            self.assertTrue(doc_json["checks"]["python3"]["ready"])

            # doctor --fast without GitHub token must report ok=False and a warning.
            no_gh_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("GITHUB_TOKEN", "GITHUB_PERSONAL_ACCESS_TOKEN", "GH_TOKEN")
            }
            p_doc_nogh = subprocess.run(
                [*self._cli_cmd(), "--data-dir", str(data_dir), "doctor", "--fast"],
                cwd="/tmp",
                env=no_gh_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            self.assertEqual(p_doc_nogh.returncode, 1)
            nogh_json = json.loads(p_doc_nogh.stdout)
            self.assertFalse(nogh_json["ok"])
            self.assertFalse(nogh_json["credentials"]["github"]["ready"])
            self.assertTrue(nogh_json["warnings"])

            # cooldown --status & --clear from /tmp
            guard = RateGuard(data_dir / "state.sqlite")
            guard.trip_cooldown("xiaohongshu", 600, "test_trip")

            p_cd_status = self._run_cli("--data-dir", str(data_dir), "cooldown", "--status", cwd="/tmp")
            self.assertEqual(p_cd_status.returncode, 0, p_cd_status.stderr)
            cd_status_json = json.loads(p_cd_status.stdout)
            self.assertTrue(cd_status_json["ok"])
            self.assertIn("xiaohongshu", cd_status_json["cooldowns"])

            p_cd_clear = self._run_cli("--data-dir", str(data_dir), "cooldown", "--clear", "xiaohongshu", cwd="/tmp")
            self.assertEqual(p_cd_clear.returncode, 0, p_cd_clear.stderr)
            cd_clear_json = json.loads(p_cd_clear.stdout)
            self.assertTrue(cd_clear_json["cleared"])
            self.assertEqual(cd_clear_json["cooldowns"], {})

            # feedback with and without run_id from /tmp
            p_fb = self._run_cli(
                "feedback",
                "--data-dir",
                str(data_dir),
                "run-123",
                "--channel",
                "x",
                "--adapter",
                "opencli",
                "--rating",
                "good",
                "--note",
                "worked cleanly",
                cwd="/tmp",
            )
            self.assertEqual(p_fb.returncode, 0, p_fb.stderr)
            fb_json = json.loads(p_fb.stdout)
            self.assertTrue(fb_json["ok"])

            p_fb2 = self._run_cli(
                "--data-dir",
                str(data_dir),
                "feedback",
                "--channel",
                "zhihu",
                "--rating",
                "blocked",
                "--note",
                "captcha seen",
                cwd="/tmp",
            )
            self.assertEqual(p_fb2.returncode, 0, p_fb2.stderr)
            self.assertTrue(json.loads(p_fb2.stdout)["ok"])
            self.assertTrue((data_dir / "feedback.jsonl").is_file())

            # review --format json & --format md from /tmp
            p_rev_json = self._run_cli("--data-dir", str(data_dir), "review", "--format", "json", cwd="/tmp")
            self.assertEqual(p_rev_json.returncode, 0, p_rev_json.stderr)
            rev_json = json.loads(p_rev_json.stdout)
            self.assertEqual(rev_json["days"], 14)
            self.assertEqual(len(rev_json["feedback"]), 2)

            p_rev_md = self._run_cli("--data-dir", str(data_dir), "review", "--format", "md", cwd="/tmp")
            self.assertEqual(p_rev_md.returncode, 0, p_rev_md.stderr)
            self.assertIn("# Gather Review", p_rev_md.stdout)
            self.assertIn("worked cleanly", p_rev_md.stdout)

            # prune --dry-run, real prune, and negative --days rejection from /tmp
            cached_audio = data_dir / "audio" / "2026-11-01" / "stale.m4a"
            cached_audio.parent.mkdir(parents=True, exist_ok=True)
            cached_audio.write_bytes(b"12345678")
            p_prune_dry = self._run_cli(
                "--data-dir", str(data_dir), "prune", "--days", "0", "--dry-run", cwd="/tmp"
            )
            self.assertEqual(p_prune_dry.returncode, 0, p_prune_dry.stderr)
            prune_dry_json = json.loads(p_prune_dry.stdout)
            self.assertTrue(prune_dry_json["ok"])
            self.assertEqual(prune_dry_json["deleted_files"], 1)
            self.assertTrue(cached_audio.is_file())

            p_prune = self._run_cli(
                "--data-dir", str(data_dir), "prune", "--days", "0", cwd="/tmp"
            )
            self.assertEqual(p_prune.returncode, 0, p_prune.stderr)
            self.assertFalse(cached_audio.exists())

            p_prune_bad = self._run_cli(
                "--data-dir", str(data_dir), "prune", "--days", "-2", cwd="/tmp"
            )
            self.assertEqual(p_prune_bad.returncode, 1)
            self.assertEqual(json.loads(p_prune_bad.stdout)["error"]["code"], "EXEC_ERROR")

            # search and hot CLI subcommands respect active cooldown even with --via
            guard.trip_cooldown("x", 300, "cli_cooldown_test")
            p_search = self._run_cli(
                "--data-dir",
                str(data_dir),
                "search",
                "x",
                "agent",
                "--limit",
                "5",
                "--via",
                "opencli",
                cwd="/tmp",
            )
            self.assertEqual(p_search.returncode, 1)
            search_env = json.loads(p_search.stdout)
            self.assertFalse(search_env["ok"])
            self.assertEqual(search_env["action_required"], "COOLDOWN_ACTIVE")

            # removed hot/feed subcommands exit with argparse error code 2
            for removed_cmd in ("hot", "feed"):
                p_rm = self._run_cli(removed_cmd, cwd="/tmp")
                self.assertEqual(p_rm.returncode, 2)

    def test_cross_cwd_fetch_and_exit_code_one_on_failure(self) -> None:
        server = _ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                tmp_path = Path(tmpdir)
                data_dir = tmp_path / "gather-data"

                # Local HTTP fetch via http_basic from /tmp
                p_fetch = self._run_cli(
                    "--data-dir",
                    str(data_dir),
                    "fetch",
                    f"http://127.0.0.1:{port}/article",
                    "--via",
                    "http_basic",
                    cwd="/tmp",
                )
                self.assertEqual(p_fetch.returncode, 0, p_fetch.stderr)
                fetch_env = json.loads(p_fetch.stdout)
                self.assertTrue(fetch_env["ok"])
                self.assertLessEqual(len(fetch_env["preview"]), 400)
                self.assertIn("Local Fixture", Path(fetch_env["output_path"]).read_text(encoding="utf-8"))

                # Failure exits with code 1 and emits valid JSON envelope
                p_fail = self._run_cli(
                    "--data-dir",
                    str(data_dir),
                    "fetch",
                    "https://example.com",
                    "--via",
                    "does_not_exist",
                    cwd="/tmp",
                )
                self.assertEqual(p_fail.returncode, 1)
                fail_env = json.loads(p_fail.stdout)
                self.assertFalse(fail_env["ok"])
                self.assertEqual(fail_env["error"]["code"], "EXEC_ERROR")
        finally:
            server.shutdown()
            server.server_close()

    def test_cli_review_feedback_and_rateguard_errors_emit_exec_error_envelope(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)

            # 1. review failure when runs.jsonl is a directory (OSError on open)
            bad_review_dir = tmp_path / "bad_review_data"
            bad_review_dir.mkdir()
            (bad_review_dir / "runs.jsonl").mkdir()
            p_rev = self._run_cli("--data-dir", str(bad_review_dir), "review", cwd="/tmp")
            self.assertEqual(p_rev.returncode, 1)
            rev_err = json.loads(p_rev.stdout)
            self.assertFalse(rev_err["ok"])
            self.assertEqual(rev_err["error"]["code"], "EXEC_ERROR")
            self.assertTrue(p_rev.stderr.strip())

            # 2. feedback failure when --data-dir points to a regular file
            file_data_dir = tmp_path / "not_a_dir"
            file_data_dir.write_text("occupied", encoding="utf-8")
            p_fb = self._run_cli(
                "--data-dir",
                str(file_data_dir),
                "feedback",
                "--channel",
                "x",
                "--rating",
                "bad",
                "--note",
                "should fail cleanly",
                cwd="/tmp",
            )
            self.assertEqual(p_fb.returncode, 1)
            fb_err = json.loads(p_fb.stdout)
            self.assertFalse(fb_err["ok"])
            self.assertEqual(fb_err["error"]["code"], "EXEC_ERROR")
            self.assertTrue(p_fb.stderr.strip())

            # 3. RateGuard init failure when --data-dir points to a regular file
            p_cd = self._run_cli(
                "--data-dir",
                str(file_data_dir),
                "cooldown",
                "--status",
                cwd="/tmp",
            )
            self.assertEqual(p_cd.returncode, 1)
            cd_err = json.loads(p_cd.stdout)
            self.assertFalse(cd_err["ok"])
            self.assertEqual(cd_err["error"]["code"], "EXEC_ERROR")
            self.assertTrue(p_cd.stderr.strip())


if __name__ == "__main__":
    unittest.main()
