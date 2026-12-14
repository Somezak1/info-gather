# `gather` Policy-Driven Router & `info-gather` Universal Skill Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a zero-dependency Python 3 multi-channel info-gathering router (`gather`) driven by an editable `routing.toml` policy with telemetry/feedback evolution, install `opencli` and `scrapling` CLIs (baking `scrapling-official` best practices into the adapter), and deploy a single-entry universal skill (`info-gather`) across Claude Code, Antigravity (`agy`), and Codex without skill trigger collisions.

**Architecture:** Three clean layers — (1) declarative soft policy (`routing.toml`, `feeds.toml`) parsed via stdlib `tomllib`; (2) thin stdlib Python CLI (`tools/gather/`) executing ordered fallback chains, SQLite-backed cross-invocation rate limits & channel circuit breakers, file-drop storage, and append-only `runs.jsonl`/`feedback.jsonl` telemetry; (3) one top-level `skills/info-gather/SKILL.md` with `scrapling-official` demoted into `skills/info-gather/references/scrapling-official/` for complex custom Python spider coding only.

**Tech Stack:** Python 3.15 stdlib (`tomllib`, `sqlite3`, `urllib`, `html.parser`, `xml.etree.ElementTree`, `subprocess`, `argparse`, `unittest`), `uv` + Python 3.12 venv for `scrapling[all]>=0.5.2`, `npm` for `@jackwener/opencli`, existing `yt-dlp` (2026.11.23) + cookie files in `~/tools/`.

**Spec:** `~/info-gather/docs/superpowers/specs/2026-12-05-gather-router-skill-design.md`

## Global Constraints

- `gather` itself MUST use Python 3 stdlib only (zero third-party pip deps in system Python; uses `tomllib`, tested via `python3 -m unittest`).
- `scrapling[all]>=0.5.2` MUST be installed in an isolated Python 3.12 `uv` venv (`~/.local/share/scrapling-venv`) to avoid Python 3.15 C-extension wheel breakage, and symlinked to `~/.local/bin/scrapling`.
- Default baseline must-check channels across all presets: `core = ["x", "github"]`; all other channels (`bilibili`, `xiaohongshu`, `youtube`, `zhihu`, `douyin`, `web`, `feed`) are optional/additive.
- Host agent native web search stays permitted for broad exploratory discovery; deep URL fetches and all vertical channels go through `gather`.
- Read-only enforcement: social adapters MUST reject write verbs (`post`, `publish`, `comment`, `like`, `follow`, `unfollow`, `delete`, `reply`, `retweet`, `quote`, `bookmark`, `block`).
- `bsk_handoff` MUST remain a passive terminal sentinel (`action_required: "HUMAN_BROWSER"`); active `bsk` execution occurs ONLY via explicit `--via bsk` or user-edited `routing.toml`.
- Every `gather` command writes full content to `data/gather/outputs/YYYY-MM-DD/...` and outputs ONLY a compact JSON envelope (`preview <= 400` chars) to `stdout` (logs to `stderr`).
- Never modify or delete `~/tools/MediaCrawler`, `~/tools/twscrape`, `~/tools/xiaohongshu-mcp`, `~/tools/yt_cookies.txt`, or `~/tools/bili_cookies.txt`.
- Non-destructive skill archival: move (do not delete) `~/.claude/skills/scrapling-official` to `skills/info-gather/references/scrapling-official/` and `~/.codex/skills/web-access` to `~/.codex/skills-disabled/web-access`.
- Workspace `~/info-gather` is not a git repo; omit `git commit` steps unless user requests git init.

## Review Focus

1. **Concurrent rate-limit race**: Two simultaneous `gather` calls to `xiaohongshu` must serialize reservation via SQLite `BEGIN IMMEDIATE` so effective wait times stagger properly instead of firing back-to-back (tested in Task 2).
2. **Circuit breaker bypass attempt via `--via`**: Passing `--via opencli` while `xiaohongshu` has an open circuit breaker must still fail fast with `action_required: "COOLDOWN_ACTIVE"` until explicitly cleared by `gather cooldown --clear xiaohongshu` (tested in Task 5).
3. **Domain suffix boundary spoof**: `https://evil-github.com/foo` must classify as `web`, NOT `github`, whereas `https://api.github.com/foo` and `https://X.COM/bar` match `github` and `x` case-insensitively (tested in Task 1).
4. **Scrapling temp-file leak & missing `--ai-targeted`**: Both `scrapling_http` (`get`) and `scrapling_stealth` (`fetch`) must always pass `--ai-targeted`, and must delete their temporary output file even when subprocess fails or times out (tested in Task 4).
5. **Exit-code-0 soft risk-control payload**: When `opencli` exits `0` but outputs JSON containing `securityBlock: true` or error codes `300017`/`300031`/`300012`, `opencli_adapter` must return `ErrorCode.RISK_CONTROL`, halting fallback and opening the channel circuit breaker (tested in Task 4).

---

### Task 1: Policy Config (`config.py`, `routing.toml`, `feeds.toml`) & Adapter Contract (`adapters/base.py`)

**Files:**
- Create: `tools/gather/__init__.py`
- Create: `tools/gather/adapters/__init__.py`
- Create: `tools/gather/adapters/base.py`
- Create: `tools/gather/config.py`
- Create: `tools/gather/routing.toml`
- Create: `tools/gather/feeds.toml`
- Test: `tools/gather/tests/test_config.py`

**Interfaces:**
- Produces in `adapters/base.py`:
  - `class ErrorCode(str, Enum)`: `OK`, `NOT_INSTALLED`, `BLOCKED_ANTIBOT`, `RISK_CONTROL`, `AUTH_REQUIRED`, `HUMAN_BROWSER_NEEDED`, `TIMEOUT`, `EMPTY`, `EXEC_ERROR`, `WRITE_FORBIDDEN`
  - `@dataclass class AdapterResult`: `ok: bool`, `adapter: str`, `content: str`, `error_code: ErrorCode`, `error_message: str | None = None`, `duration_ms: int = 0`, `meta: dict[str, Any] = field(default_factory=dict)`, `action_required: str | None = None`
- Produces in `config.py`:
  - `load_policy(path: Path | None = None) -> dict[str, Any]`
  - `load_feeds(path: Path | None = None) -> list[dict[str, Any]]`
  - `classify_url(url: str, policy: dict[str, Any]) -> tuple[str, list[str]]` (returns `(channel, fetch_chain)`, applying `[domain_overrides]` precedence over `[channels.<ch>.domains]`, case-insensitive exact host or `.domain` suffix boundary)

- [ ] **Step 1: Write failing unit tests in `tools/gather/tests/test_config.py`**

```python
import unittest
from pathlib import Path
from tools.gather.config import load_policy, load_feeds, classify_url

class TestConfig(unittest.TestCase):
    def test_load_default_policy_has_core_channels_x_and_github(self):
        policy = load_policy()
        for name, preset in policy["presets"].items():
            self.assertEqual(preset["core"], ["x", "github"], f"preset {name}")

    def test_classify_url_respects_domain_boundaries_and_case(self):
        policy = load_policy()
        self.assertEqual(classify_url("https://github.com/D4Vinci/Scrapling", policy)[0], "github")
        self.assertEqual(classify_url("https://api.github.com/repos/a/b", policy)[0], "github")
        self.assertEqual(classify_url("https://evil-github.com/foo", policy)[0], "web")
        self.assertEqual(classify_url("https://X.COM/karpathy/status/1", policy)[0], "x")
        self.assertEqual(classify_url("https://www.xiaohongshu.com/explore/123", policy)[0], "xiaohongshu")

    def test_domain_override_takes_precedence_over_channel_chain(self):
        policy = load_policy()
        policy["domain_overrides"] = {"docs.example.com": {"channel": "web", "fetch_chain": ["scrapling_stealth"]}}
        ch, chain = classify_url("https://docs.example.com/guide", policy)
        self.assertEqual((ch, chain), ("web", ["scrapling_stealth"]))

    def test_douyin_search_prioritizes_douyin_dl(self):
        policy = load_policy()
        self.assertEqual(policy["channels"]["douyin"]["search_chain"][0], "douyin_dl")

    def test_load_feeds_contains_first_party_urls_only(self):
        feeds = load_feeds()
        self.assertGreaterEqual(len(feeds), 4)
        for f in feeds:
            self.assertNotIn("rsshub.app", f["url"])
```

- [ ] **Step 2: Run test to verify failure**
Run: `python3 -m unittest discover -s tools/gather/tests -p "test_config.py" -v`
Expected: FAIL (`ModuleNotFoundError`)

- [ ] **Step 3: Implement `adapters/base.py`, `config.py`, `routing.toml`, and `feeds.toml`**
  - `routing.toml`: include inline `# comments` documenting rationale, `[channels.{web,github,youtube,bilibili,xiaohongshu,zhihu,x,douyin}]` with `domains`, `fetch_chain`, `search_chain`, `hot_chain`, `[channels.<social>.rate_limit]`, `[domain_overrides]`, `[adapters.*]` (pointing `ytdlp` cookies to `~/tools/yt_cookies.txt` and `~/tools/bili_cookies.txt`, `scrapling` binary to `~/.local/bin/scrapling` fallback `scrapling`, `opencli` read-only allowlist), and `[presets.{default,tech-research,workflow-howto,video-material,hotspot-radar}]` all with `core = ["x", "github"]`.
  - `feeds.toml`: curated first-party native RSS/Atom feeds (OpenAI news RSS, Simon Willison Atom, HackerNews RSS, GitHub Blog feed, HuggingFace Blog RSS) plus commented RSSHub template examples.
  - `config.py`: validate required keys (`channels`, `presets`, `adapters`) via `tomllib` and implement exact host / `.suffix` boundary matching in `classify_url`.

- [ ] **Step 4: Run test to verify pass**
Run: `python3 -m unittest discover -s tools/gather/tests -p "test_config.py" -v`
Expected: PASS (5 tests OK)

---

### Task 2: SQLite Guard (`guard.py`), File-Drop Storage (`storage.py`), & Telemetry (`telemetry.py`)

**Files:**
- Create: `tools/gather/guard.py`
- Create: `tools/gather/storage.py`
- Create: `tools/gather/telemetry.py`
- Test: `tools/gather/tests/test_core_infra.py`

**Interfaces:**
- Produces in `guard.py`:
  - `class RateGuard(db_path: Path)`:
    - `check_cooldown(channel: str, now: float | None = None) -> float | None` (returns remaining seconds if breaker open, else `None`)
    - `trip_cooldown(channel: str, cooldown_sec: int, reason: str, now: float | None = None) -> float`
    - `clear_cooldown(channel: str) -> bool`
    - `cooldown_status(now: float | None = None) -> dict[str, dict[str, Any]]`
    - `reserve_slot(channel: str, min_interval: float, max_interval: float, now: float | None = None, rand_fn=random.uniform) -> float` (atomic `BEGIN IMMEDIATE` transaction; returns seconds caller must sleep)
    - `is_feed_seen(feed_url: str, item_id: str) -> bool`
    - `mark_feed_seen(feed_url: str, item_id: str, seen_at: float | None = None) -> None`
- Produces in `storage.py`:
  - `write_output(base_dir: Path, channel: str, target: str, run_id: str, content: str, explicit_path: Path | None = None) -> Path`
  - `build_envelope(ok: bool, run_id: str, mode: str, channel: str, target: str, adapter_used: str | None, attempts: list[dict], output_path: Path | None, content: str, action_required: str | None = None, error: dict | None = None) -> dict[str, Any]` (`preview` capped at 400 chars)
- Produces in `telemetry.py`:
  - `append_run(runs_path: Path, record: dict[str, Any]) -> None`
  - `append_feedback(feedback_path: Path, record: dict[str, Any]) -> None`
  - `summarize_review(runs_path: Path, feedback_path: Path, days: int = 14, now: float | None = None) -> dict[str, Any]`
  - `format_review_md(summary: dict[str, Any]) -> str`

- [ ] **Step 1: Write failing tests in `tools/gather/tests/test_core_infra.py`**
  - Test atomic concurrent `reserve_slot` across 2 threads (`min_interval=5.0, max_interval=5.0`) -> one waits `0.0`, the other waits `~5.0` (never both `0.0`).
  - Test `trip_cooldown` -> `check_cooldown` returns `> 0` for that channel, `None` for other channels; `clear_cooldown` resets it.
  - Test `write_output` creates `YYYY-MM-DD/<channel>-<slug>-<shortid>.md` and `build_envelope` caps `preview` at 400 chars while preserving full `chars`.
  - Test `summarize_review` aggregates success rate, risk-block rate, avg latency per `(channel, adapter)`, and joins `feedback.jsonl` notes within `days` window.

- [ ] **Step 2: Run test to verify failure**
Run: `python3 -m unittest discover -s tools/gather/tests -p "test_core_infra.py" -v`
Expected: FAIL

- [ ] **Step 3: Implement `guard.py`, `storage.py`, and `telemetry.py`**
  - Enable SQLite `timeout=15.0` and `isolation_level=None` so explicit `BEGIN IMMEDIATE` / `COMMIT` / `ROLLBACK` works cleanly across processes and threads.

- [ ] **Step 4: Run test to verify pass**
Run: `python3 -m unittest discover -s tools/gather/tests -p "test_core_infra.py" -v`
Expected: PASS

---

### Task 3: Zero-Install Core Adapters (`http_basic.py`, `github_api.py`, `ytdlp_adapter.py`, `rss_feed.py`)

**Files:**
- Create: `tools/gather/adapters/http_basic.py`
- Create: `tools/gather/adapters/github_api.py`
- Create: `tools/gather/adapters/ytdlp_adapter.py`
- Create: `tools/gather/adapters/rss_feed.py`
- Test: `tools/gather/tests/test_core_adapters.py`

**Interfaces:**
- Each adapter exposes `fetch(url, cfg, **opts) -> AdapterResult`, and where applicable `search(query, limit, cfg, **opts) -> AdapterResult` / `hot(limit, cfg, **opts) -> AdapterResult`.
- `rss_feed.py` exposes `pull_feeds(feeds, guard, rsshub_base_url=None, group=None, since_hours=None, limit=50, include_seen=False, dry_run=False, fetcher=None) -> tuple[list[dict], list[dict]]` (entries, errors).

- [ ] **Step 1: Write failing tests in `tools/gather/tests/test_core_adapters.py`**
  - `http_basic`: strips `<script>/<style>/<nav>`, extracts text; detects `"Just a moment..."` Cloudflare page as `BLOCKED_ANTIBOT`; detects HTTP 403/429 as `BLOCKED_ANTIBOT`; empty text as `EMPTY`.
  - `github_api`: parses mocked repo JSON + README base64 into clean Markdown; handles repo search & trending/hot (sorted by stars created in last 30 days).
  - `ytdlp_adapter`: verifies subtitle-first flags (`--write-auto-subs`, `--write-subs`, `--skip-download`), passes `--cookies ~/tools/yt_cookies.txt` when file exists, adds `--write-comments` on `include_comments=True`, adds `-x --audio-format m4a` on `audio=True`, converts `.vtt` subtitles to clean deduplicated plain text; reports `NOT_INSTALLED` when binary missing.
  - `rss_feed`: parses both RSS 2.0 and Atom XML fixtures; deduplicates unseen items on second run; respects `include_seen=True` and `dry_run=True` (does not mark seen).

- [ ] **Step 2: Run test to verify failure**
Run: `python3 -m unittest discover -s tools/gather/tests -p "test_core_adapters.py" -v`
Expected: FAIL

- [ ] **Step 3: Implement `http_basic.py`, `github_api.py`, `ytdlp_adapter.py`, and `rss_feed.py`**

- [ ] **Step 4: Run test to verify pass**
Run: `python3 -m unittest discover -s tools/gather/tests -p "test_core_adapters.py" -v`
Expected: PASS

---

### Task 4: External CLI Adapters (`scrapling_cli.py`, `firecrawl_cli.py`, `opencli_adapter.py`, `douyin_dl.py`, `bsk_adapter.py`)

**Files:**
- Create: `tools/gather/adapters/scrapling_cli.py`
- Create: `tools/gather/adapters/firecrawl_cli.py`
- Create: `tools/gather/adapters/opencli_adapter.py`
- Create: `tools/gather/adapters/douyin_dl.py`
- Create: `tools/gather/adapters/bsk_adapter.py`
- Test: `tools/gather/tests/test_cli_adapters.py`

**Interfaces:**
- `scrapling_cli.py`: `fetch_http(url, cfg, **opts)` (`scrapling extract get <url> <tmp.md> --ai-targeted --impersonate chrome`) and `fetch_stealth(url, cfg, **opts)` (`scrapling extract fetch <url> <tmp.md> --ai-targeted --network-idle --solve-cloudflare [--pierce-shadow]`). Always unlinks `<tmp.md>` in `finally:`.
- `firecrawl_cli.py`: `fetch(url, cfg)` and `search(query, limit, cfg)` via `npx -y firecrawl-cli@latest ...`.
- `opencli_adapter.py`: `READ_ONLY_VERBS` allowlist (`{"search", "note", "comments", "hot", "ranking", "subtitle", "summary", "video", "thread", "article", "bookmarks", "trending", "question", "answer", "user", "feed", "detail", "profile", "tweets", "list-tweets"}`); `fetch(channel, url, cfg, include_comments=False)`, `search(channel, query, limit, cfg)`, `hot(channel, limit, cfg)`. Classifies `securityBlock: true`, `300017`, `300031`, `300012`, `安全限制`, `访问链接异常` as `ErrorCode.RISK_CONTROL` even when exit code is `0`. Passes `OPENCLI_SITE_SLOTS` and profile flag when configured.
- `douyin_dl.py`: `fetch`, `search`, `hot` via `douyin-dl agent ...`.
- `bsk_adapter.py`: `handoff(url, cfg)` (always returns `ok=False, error_code=HUMAN_BROWSER_NEEDED, action_required="HUMAN_BROWSER"` without running browser commands) and `fetch_active(url, cfg)` (explicit `--via bsk` read-only capture only).

- [ ] **Step 1: Write failing tests in `tools/gather/tests/test_cli_adapters.py`**
  - Verify `scrapling_http` and `scrapling_stealth` always include `--ai-targeted` in subprocess `argv` and clean up temp file on both success and `TimeoutExpired` / non-zero exit.
  - Verify `scrapling_stealth` includes `--network-idle`, `--solve-cloudflare`, and conditionally `--pierce-shadow`.
  - Verify `opencli_adapter` rejects write verbs (`post`, `publish`, `like`, `comment`, `follow`, `delete`) with `ErrorCode.WRITE_FORBIDDEN` without calling `subprocess.run`.
  - Verify `opencli_adapter` classifies exit-code-0 JSON `{"ok": true, "data": {"securityBlock": true}}` and `error_code=300017` as `ErrorCode.RISK_CONTROL`.
  - Verify `opencli_adapter` maps `AUTH_REQUIRED` / login prompts to `ErrorCode.AUTH_REQUIRED` and missing binary to `ErrorCode.NOT_INSTALLED`.
  - Verify `bsk_adapter.handoff` returns `HUMAN_BROWSER_NEEDED` without executing `subprocess.run`.

- [ ] **Step 2: Run test to verify failure**
Run: `python3 -m unittest discover -s tools/gather/tests -p "test_cli_adapters.py" -v`
Expected: FAIL

- [ ] **Step 3: Implement all 5 adapter modules**

- [ ] **Step 4: Run test to verify pass**
Run: `python3 -m unittest discover -s tools/gather/tests -p "test_cli_adapters.py" -v`
Expected: PASS

---

### Task 5: Router Engine (`router.py`) & CLI Entrypoint (`gather.py` + `~/.local/bin/gather`)

**Files:**
- Create: `tools/gather/router.py`
- Create: `tools/gather/gather.py`
- Create symlink: `~/.local/bin/gather` -> `~/info-gather/tools/gather/gather.py`
- Test: `tools/gather/tests/test_router_cli.py`

**Interfaces:**
- `router.py`: `class GatherRouter(policy, guard, registry, data_dir, sleep_fn=time.sleep)`:
  - `run_fetch(url, channel=None, via=None, include_comments=False, audio=False, no_fallback=False, out_path=None) -> dict`
  - `run_search(channel, query, limit=10, via=None, out_path=None) -> dict`
  - `run_hot(channel, limit=20, via=None, out_path=None) -> dict`
  - `run_feed(feeds, group=None, since_hours=None, limit=50, include_seen=False, dry_run=False, out_path=None) -> dict`
- `gather.py`: executable `#!/opt/homebrew/bin/python3` CLI with subcommands `fetch`, `search`, `hot`, `feed`, `doctor`, `cooldown`, `feedback`, `review`, `presets`.

- [ ] **Step 1: Write failing tests in `tools/gather/tests/test_router_cli.py`**
  - Fallback advances past `NOT_INSTALLED` and `BLOCKED_ANTIBOT` until next adapter returns `ok=True`; logs all attempts into `runs.jsonl`.
  - `RISK_CONTROL` immediately stops fallback chain (does NOT call subsequent adapter), trips channel circuit breaker, returns `action_required="COOLDOWN_ACTIVE"`.
  - Active circuit breaker rejects subsequent calls **even when `--via <adapter>` is passed**, until `guard.clear_cooldown(channel)` is called.
  - `HUMAN_BROWSER_NEEDED` (`bsk_handoff`) stops and returns `action_required="HUMAN_BROWSER"`.
  - CLI end-to-end check (`gather presets`, `gather doctor`, `gather cooldown --status`, `gather feedback`, `gather review --format md`) emits valid JSON/Markdown.

- [ ] **Step 2: Run test to verify failure**
Run: `python3 -m unittest discover -s tools/gather/tests -p "test_router_cli.py" -v`
Expected: FAIL

- [ ] **Step 3: Implement `router.py` and `gather.py`, `chmod +x tools/gather/gather.py`, and symlink `~/.local/bin/gather`**

- [ ] **Step 4: Run full unit test suite**
Run: `python3 -m unittest discover -s tools/gather/tests -v`
Expected: ALL PASS

---

### Task 6: Install `OpenCLI` & `Scrapling` Binaries + Live Smoke Verification

**Files:**
- Update (if paths/flags differ from `help`): `tools/gather/routing.toml`, `tools/gather/adapters/scrapling_cli.py`, `tools/gather/adapters/opencli_adapter.py`

- [ ] **Step 1: Install `@jackwener/opencli` via npm**
Run: `npm install -g @jackwener/opencli && which opencli && opencli --version`
Expected: installed binary on PATH with version printed.

- [ ] **Step 2: Install `scrapling[all]>=0.5.2` into Python 3.12 `uv` venv + browser dependencies**
Run: `uv venv --python 3.12 ~/.local/share/scrapling-venv && uv pip install --python ~/.local/share/scrapling-venv/bin/python "scrapling[all]>=0.5.2" && ~/.local/share/scrapling-venv/bin/scrapling install --force && ln -sf ~/.local/share/scrapling-venv/bin/scrapling ~/.local/bin/scrapling`
Expected: `~/.local/bin/scrapling extract --help` prints `get`/`fetch` subcommands cleanly.

- [ ] **Step 3: Verify exact CLI flags of installed `opencli` and `scrapling` against adapters**
Run: `opencli --help && opencli list --site xiaohongshu; scrapling extract get --help && scrapling extract fetch --help`
Update adapter flags + unit tests immediately if any subcommand/flag differs from the installed version.

- [ ] **Step 4: Run `gather doctor` and live smoke checks (`github`, `web` via `scrapling_http`, `feed --dry-run`)**
Run: `gather doctor && gather search github "agent sandbox" --limit 3 && gather fetch "https://example.com" && gather feed --limit 5 --dry-run`
Expected: all return valid compact JSON envelopes with `ok: true` and write files under `data/gather/outputs/`.

---

### Task 7: Single-Entry Skill (`info-gather`) with TDD Verification + Skill Hygiene + Setup Guide

**Files:**
- Create: `skills/info-gather/SKILL.md`
- Move (non-destructive): `~/.claude/skills/scrapling-official` -> `skills/info-gather/references/scrapling-official`
- Move (non-destructive): `~/.codex/skills/web-access` -> `~/.codex/skills-disabled/web-access`
- Symlink: `~/.claude/skills/info-gather` -> `~/info-gather/skills/info-gather` (covers Claude Code + `agy`)
- Symlink: `~/.codex/skills/info-gather` -> `~/info-gather/skills/info-gather` (covers Codex)
- Create: `docs/SETUP-AND-USAGE.md` (1-minute OpenCLI Chrome Bridge extension + dedicated 小号 Chrome profile login guide + common commands + rollback instructions for archived skills)

- [ ] **Step 1 (RED): Run baseline scenarios with fresh subagent WITHOUT `info-gather`**
  - Scenario A (priority/routing): ask to research "Agent sandbox solutions" across X, GitHub, and a blog URL -> capture baseline (skips `gather`, forgets rate limits/telemetry, omits `x`+`github` core checklist or mixes ad-hoc curl/Playwright).
  - Scenario B (risk/pressure): Xiaohongshu returns `COOLDOWN_ACTIVE` -> verify whether baseline tries to bypass or hammer with another tool.
  - Scenario C (custom spider escalation): ask to write a custom multi-page Python spider with Scrapling -> verify agent behavior.

- [ ] **Step 2 (GREEN): Author minimal, crisp `skills/info-gather/SKILL.md`**
  - Follow `writing-skills` spec: `name: info-gather`, `description` starts with `"Use when..."` in third person (no workflow summary inside `description`), concise routing table, explicit `x` + `github` baseline must-check (rest optional), host native web search allowed for broad discovery, mandatory `gather` CLI + file-drop reading, strict no-bypass rule on `COOLDOWN_ACTIVE`, explicit pointer to `references/scrapling-official/SKILL.md` ONLY when writing custom Python Scrapling spiders/whole-site crawls, and `gather feedback` / `gather review` human-in-the-loop `routing.toml` diff workflow.

- [ ] **Step 3: Demote `scrapling-official`, archive `web-access`, and create symlinks**
  - Verify `ls -la ~/.claude/skills/ ~/.codex/skills/ skills/info-gather/references/` shows zero duplicate top-level web-scraping skills and valid symlinks.

- [ ] **Step 4 (GREEN/REFACTOR): Re-run scenarios A, B, C WITH `info-gather` present via fresh subagent**
  - Confirm compliance on all 3 scenarios; tighten wording and re-test if any rationalization slips through.

- [ ] **Step 5: Write `docs/SETUP-AND-USAGE.md` and run final verification**
  - Include exact Chrome Web Store / GitHub Release install steps for OpenCLI extension, how to create a dedicated Chrome Profile (小号) for Xiaohongshu & X so main account stays isolated, exact rollback commands for `scrapling-official` / `web-access`, and rerun full `python3 -m unittest discover -s tools/gather/tests -v` + `gather doctor`.
