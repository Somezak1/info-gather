# Policy-Driven Multi-Channel Info-Gathering Router (`gather`) & Universal Skill Design

Date: 2026-12-05
Workspace: `~/info-gather`
Status: Approved by user (2026-12-06)

## 1. Intent & Why

The user is an Agentic Infra Engineer who does **not** want to learn or maintain frontend/web-scraping internals, yet frequently conducts **general-purpose multi-channel information gathering and research** across 8 channels (`web`, `github`, `x/twitter`, `youtube`, `bilibili`, `xiaohongshu`, `douyin`, `zhihu`):

- **Technical & architecture research** (e.g., "current mainstream Agent sandbox solutions", "best ASR/TTS APIs today")
- **Workflow & industry research** (e.g., "current AI comic drama / AI 漫剧 production workflow")
- **AI video material collection** (articles, community discussions, high-signal comments, video subtitles/transcripts)
- **Low-noise hotspot & trend monitoring** (daily/periodic feeds across curated sources)

Core pain points this system solves:
1. **No reinventing the wheel or writing scraping code**: Orchestrate proven best-in-class CLIs (`Scrapling`, `OpenCLI`, `BrowserSkill`, `yt-dlp`, `Firecrawl CLI`, `douyin-dl`, native RSS/RSSHub) instead of writing custom scrapers.
2. **Eliminate skill trigger collision & priority inversion**: Multiple global skills (`scrapling-official`, `web-access`, `opencli`, `bsk`) compete in LLM metadata routing and cause non-deterministic tool choices.
3. **Soft, evolvable routing driven by real-world feedback**: The routing priority is a *current best-practice hypothesis*, NOT permanent hard-coded logic. Every run should record structured telemetry so the user and agent can inspect real success/block/latency data and iteratively refine the routing policy without editing code.

## 2. Goals, Non-Goals, and Anti-Goals

### Goals
- **Policy / Executor / Feedback separation**:
  - **Declarative Policy (`routing.toml`)**: Human- and agent-readable routing rules (channel/domain -> ordered adapter fallback chain, research-intent channel presets, per-domain rate limits, circuit-breaker cooldowns). Editable without changing Python code, and overridable per call via `--via <adapter>`.
  - **Thin Stdlib Executor (`gather`)**: Zero-external-dependency Python 3 CLI (using stdlib `tomllib`, `sqlite3`, `urllib`, `xml.etree.ElementTree`, `subprocess`) that executes the configured fallback chain, enforces cross-invocation rate-limit cooldowns and read-only safety guardrails, writes full outputs to disk, and logs every run to `runs.jsonl`.
  - **Telemetry & Feedback Loop (`gather feedback` + `gather review`)**: Automatically records every attempt (channel, adapter, status, error class, latency) and supports qualitative feedback notes. `gather review` summarizes adapter health so the agent can propose explicit `routing.toml` diffs for user approval.
- **Single-Entry Universal Research Skill (`info-gather`)**:
  - One top-level skill covering all research intents (technical evaluation, workflow breakdown, video material gathering, hotspot radar).
  - Directs the agent to use `gather` as its primary acquisition interface, adapt synthesis format to the user's actual task, and participate in the feedback/policy-evolution loop.
- **Day-1 Usability Including Xiaohongshu & X (Twitter)**:
  - Works immediately on this Mac with zero Docker.
  - Phase 1 installs the real `opencli` CLI (plus `scrapling` CLI) alongside `gather` so Xiaohongshu, X (Twitter), Bilibili, Zhihu, and anti-bot public web pages work right away. (Note: the user completes the 1-time Chrome Bridge extension install & dedicated Chrome profile login for logged-in platforms.)
  - Existing installed tools (`python3` 3.15, `yt-dlp` + `~/tools/yt_cookies.txt` & `bili_cookies.txt`, `npx firecrawl-cli`, native RSS/Atom, GitHub API) are wired in immediately.
  - Any optional adapter not yet installed (`bsk`, `douyin-dl`) is gracefully skipped (`NOT_INSTALLED`) to the next fallback (`gather doctor` reports exact readiness & install hints).

### Non-Goals
- Building custom anti-bot bypasses, JS signers, headless browser engines, or a Web GUI.
- Supporting write/engagement automation on social platforms (no auto-posting, liking, commenting, or following).
- Requiring local Docker or a self-hosted RSSHub container on Day 1 (remote/optional RSSHub base URLs and native RSS/Atom feeds must work natively over HTTP).
- Modifying or removing the user's existing legacy tools (`~/tools/MediaCrawler`, `~/tools/twscrape`, `~/tools/xiaohongshu-mcp`).
- Silent autonomous self-modification of `routing.toml` (policy updates must be proposed as explicit diffs and confirmed by the user).

### Anti-Goals (Failure Even If Tests Pass)
- Requiring the user to inspect DOM/CSS/JS or maintain scraping scripts manually.
- Allowing previously installed global skills (`~/.claude/skills/scrapling-official`, `~/.codex/skills/web-access`) to hijack research prompts and bypass `gather` rate limits or logging.
- Hammering rate-limited social platforms (`xiaohongshu`, `x`, `douyin`) across consecutive agent CLI calls without cross-invocation cooldown enforcement.
- Dumping raw multi-kilobyte HTML/transcripts to `stdout` and bloating agent context windows.

## 3. Environment Constraints (Verified on 2026-12-05)

- OS: macOS (Apple Silicon / Homebrew at `/opt/homebrew/bin`)
- Installed: `python3` (3.15.2, stdlib `tomllib` available; `PyYAML` NOT installed), `uv`, `node`, `npx`, `yt-dlp` (2026.11.23), `ffmpeg`, `claude`, `codex`, `agy`
- Not installed yet: `docker`, `opencli`, `scrapling` CLI, `bsk` (`BrowserSkill`), `firecrawl`, `douyin-dl`, `whisper`
- Existing local cookie files: `~/tools/yt_cookies.txt`, `~/tools/bili_cookies.txt`
- Existing global skills that overlap web/social gathering:
  - `~/.claude/skills/scrapling-official`
  - `~/.codex/skills/web-access`
- Skill discovery linkage discovered on machine:
  - `~/.gemini/config/skills.json` points directly to `~/.claude/skills` — meaning symlinking `info-gather` into `~/.claude/skills/info-gather` activates it in **both Claude Code and Antigravity (`agy`)**, and archiving `scrapling-official` out of `~/.claude/skills` removes the collision in both runtimes at once.
  - `~/.codex/skills` is independent and serves **Codex**.
- Workspace `~/info-gather` is currently not a git repository.

## 4. Approaches Considered

1. **Approach 1 (Selected by user) — Policy / Executor / Feedback Separation (`routing.toml` + thin `gather` CLI + `runs.jsonl` + 1 universal Skill)**
   - *Trade-off*: ~150–300 lines of thin stdlib Python to maintain, in exchange for deterministic default routing, guaranteed cross-invocation rate-limiting/file-drop/logging, zero code changes to iterate priorities, and quantitative data to guide policy evolution.
2. **Approach 2 — Zero-Code Single-Entry Skill (`SKILL.md` + `playbook.md` + `lessons.md` + demoted `references/`)**
   - *Trade-off*: Zero Python code and instant markdown edits, but priority ordering, rate-limit sleep, and run logging rely purely on LLM compliance (probabilistic, prone to drift under complex prompts).
3. **Approach 3 — Hybrid (Thin safety/logging wrapper only + routing left in Skill prose)**
   - *Trade-off*: Smaller script surface, but lacks a unified CLI interface across channels, complicating future cron/pipeline reuse and standardized fallback chains.

**Why Approach 1 fits**: Separates what *should* evolve frequently (routing order, research channel presets, fallback chains in `routing.toml`) from what *must* stay reliable (safety cooldowns, read-only guard, context-safe file-drop, automatic telemetry in `gather`).

## 5. Architecture & Component Design

### 5.1 Repository & Runtime Layout (Builder Call: Proposed Default)

```text
~/info-gather/
├── tools/
│   └── gather/
│       ├── gather.py              # CLI entry point (executable; symlinked to ~/.local/bin/gather)
│       ├── config.py              # routing.toml loader, schema validation, defaults
│       ├── router.py              # Domain/channel matching, fallback loop, --via override
│       ├── guard.py               # SQLite cross-invocation rate-limit + circuit breaker
│       ├── telemetry.py           # runs.jsonl + feedback.jsonl writer & review aggregator
│       ├── storage.py             # Deterministic output file writer + compact stdout envelope
│       ├── adapters/              # Pluggable thin CLI/stdlib wrappers
│       │   ├── base.py            # AdapterResult, standardized ErrorCode enum
│       │   ├── http_basic.py      # Stdlib HTTP + clean text extraction (fast zero-install tier)
│       │   ├── scrapling_cli.py   # Scrapling HTTP / StealthyFetcher wrapper
│       │   ├── firecrawl_cli.py   # npx firecrawl-cli keyless cloud fallback
│       │   ├── opencli_adapter.py # OpenCLI read-only social adapter (xhs/zhihu/bili/x/douyin)
│       │   ├── ytdlp_adapter.py   # yt-dlp subtitle-first + metadata (+ optional audio) wrapper
│       │   ├── douyin_dl.py       # douyin-dl CLI fallback for Douyin search/hot
│       │   ├── bsk_adapter.py     # BrowserSkill (bsk) check / handoff
│       │   ├── github_api.py      # Stdlib GitHub REST / gh CLI adapter
│       │   └── rss_feed.py        # Stdlib RSS 2.0 / Atom parser + SQLite dedup
│       ├── routing.toml           # Default declarative policy (editable soft routing)
│       ├── feeds.toml             # Curated RSS/Atom & optional RSSHub feed subscriptions
│       └── tests/                 # Unit tests with mocked subprocess/HTTP (TDD)
├── data/
│   └── gather/
│       ├── state.sqlite           # Rate-limit timestamps, circuit-breaker windows, RSS seen IDs
│       ├── runs.jsonl             # Append-only structured telemetry for every gather call
│       ├── feedback.jsonl         # Append-only qualitative feedback linked by run_id or channel
│       └── outputs/               # Full extracted artifacts (YYYY-MM-DD/<channel>-<slug>-<id>.md)
└── skills/
    └── info-gather/
        └── SKILL.md               # Single-entry universal research skill (symlinked to agent dirs)
```

### 5.2 Declarative Soft Routing Policy (`routing.toml`)

Format decision (proposed default): **TOML** (parsed via Python 3.15 stdlib `tomllib`, zero external dependencies, supports inline comments for policy rationale and iteration history).

`routing.toml` defines three sections:

1. **Channel/Domain Fetch & Search Chains (`[channels.<name>]`)**:
   - `domains`: list of host patterns for URL auto-classification (e.g., `youtube.com`, `youtu.be`, `bilibili.com`, `xiaohongshu.com`, `x.com`, `twitter.com`, `zhihu.com`, `douyin.com`, `github.com`; unmatched URLs route to `web`).
   - `fetch_chain`: ordered list of adapters tried sequentially until one succeeds or a non-retryable error occurs. Initial recommended defaults:
     - `web`: `["scrapling_http", "http_basic", "scrapling_stealth", "firecrawl_cli", "bsk_handoff"]`
     - `github`: `["github_api", "http_basic", "scrapling_http"]`
     - `youtube`: `["ytdlp"]`
     - `bilibili`: `["ytdlp", "opencli"]` (video URLs -> `ytdlp` subtitles first; comments/metadata -> `opencli`)
     - `xiaohongshu`: `["opencli", "bsk_handoff"]`
     - `zhihu`: `["opencli", "scrapling_stealth", "bsk_handoff"]`
     - `x`: `["opencli", "bsk_handoff"]`
     - `douyin`: `["opencli", "douyin_dl", "bsk_handoff"]`
   - `search_chain`: ordered list of adapters for `gather search <channel> <query>`:
     - `web`: `["firecrawl_cli"]` (host agent's native web search remains preferred for broad exploratory queries to conserve keyless quota; `gather search web` is used when full-page results or CLI scripting are needed)
     - `github`: `["github_api"]`
     - `youtube`: `["ytdlp"]`
     - `bilibili`: `["opencli"]`
     - `xiaohongshu`: `["opencli"]`
     - `zhihu`: `["opencli"]`
     - `x`: `["opencli"]`
     - `douyin`: `["douyin_dl", "opencli"]` *(initial default prioritizes `douyin_dl` over `opencli` due to verified `OpenCLI#2308` Douyin CDP hang!)*
   - `hot_chain`: ordered list of adapters for `gather hot <channel>` (platform trending / hot lists):
     - `zhihu`: `["opencli"]`
     - `bilibili`: `["opencli"]`
     - `x`: `["opencli"]`
     - `douyin`: `["douyin_dl", "opencli"]`
     - `github`: `["github_api"]`
   - Optional `[domain_overrides."<host>"]` table allows fine-grained per-site fallback overrides (e.g., forcing `scrapling_stealth` first on a known Cloudflare-protected domain) without modifying channel-wide defaults.
   - `rate_limit` (channel-scoped, applied across all adapters for logged-in social channels):
     - `min_interval_sec` / `max_interval_sec` (e.g., `xiaohongshu`: 4–9s, `x`: 3–7s, `douyin`: 4–8s, `zhihu`: 2–5s, `bilibili`: 2–4s)
     - `circuit_breaker_cooldown_sec` (e.g., 1800s on `RISK_CONTROL` / `securityBlock`, overriding normal retry to protect account safety)

2. **Adapter Settings (`[adapters.<name>]`)**:
   - Executable path overrides (for non-PATH binaries), cookie file paths (auto-wired to `~/tools/yt_cookies.txt` and `~/tools/bili_cookies.txt` if present), `opencli` profile name / `OPENCLI_SITE_SLOTS`, read-only subcommand allowlist, timeouts, and optional `rsshub_base_url`.
   - `bsk_handoff` vs `bsk`: `bsk_handoff` is strictly a **passive terminal sentinel** (never drives browser tabs automatically; returns `action_required: "HUMAN_BROWSER"` with the URL and suggested manual/BrowserSkill takeover command). Active `bsk` read-only execution runs ONLY when explicitly requested via `--via bsk` (or explicitly placed ahead of `bsk_handoff` in `routing.toml`).

3. **Soft Research Intent Presets (`[presets.<intent>]`)**:
   - **Universal Core Must-Check Channels (`core_channels`)**: Because nearly all of the user's tasks are AI-related (or solved with AI, e.g., 3D motion, frontend effects), **every research preset includes `["x", "github"]` as the lean baseline must-check channels** (soft default — editable in `routing.toml` or overridable per prompt). All other channels (`bilibili`, `xiaohongshu`, `youtube`, `zhihu`, `douyin`, `web`, `feed`) are **optional / recommended add-ons** by task type.
   - Advisory preset definitions read by the Skill (and queryable via `gather presets`), layering optional channels on top of the 2 core channels:
     - `default`: `core = ["x", "github"]`, `optional = ["web", "bilibili", "xiaohongshu"]`
     - `tech-research` (e.g., Agent sandboxes, ASR/TTS APIs): `core = ["x", "github"]`, `optional = ["web", "zhihu", "youtube"]`
     - `workflow-howto` (e.g., AI comic drama workflow, 3D motion): `core = ["x", "github"]`, `optional = ["bilibili", "xiaohongshu", "youtube", "web"]`
     - `video-material` (AI video sourcing): `core = ["x", "github"]`, `optional = ["youtube", "bilibili", "xiaohongshu", "douyin"]`
     - `hotspot-radar`: `core = ["x", "github"]`, `optional = ["feed", "bilibili", "xiaohongshu", "zhihu"]` (pulls RSS/Atom feeds first when requested, escalating on top hits)

### 5.3 CLI Command Contract & Context-Safe Output

All commands write full extracted content to `data/gather/outputs/YYYY-MM-DD/...` and print **only a compact JSON envelope** to `stdout` (logs go to `stderr`):

```json
{
  "ok": true,
  "run_id": "20261205-004512-a1b2",
  "mode": "fetch",
  "channel": "youtube",
  "target": "https://www.youtube.com/watch?v=...",
  "adapter_used": "ytdlp",
  "attempts": [
    {"adapter": "ytdlp", "status": "ok", "duration_ms": 1820}
  ],
  "output_path": "~/info-gather/data/gather/outputs/2026-12-05/youtube-abc123.md",
  "chars": 14820,
  "preview": "First ~400 chars of clean content...",
  "action_required": null,
  "error": null
}
```

Commands:
- `gather fetch <url> [--channel <ch>] [--via <adapter>] [--include comments] [--audio] [--out <path>] [--no-fallback]`
  - `--include comments`: appends top comments/replies when supported by the channel adapter (e.g., `opencli` note/video/answer comments or `yt-dlp` comments).
  - `--audio`: downloads audio track (`.m4a`/`.mp3`) alongside metadata when subtitles are absent, ready for downstream ASR.
- `gather search <channel> <query> [--limit N] [--via <adapter>] [--out <path>]`
- `gather hot <channel> [--limit N] [--via <adapter>] [--out <path>]` — fetches platform trending/hot lists (`zhihu`, `bilibili`, `x`, `douyin`, `github`) via `hot_chain`.
- `gather feed [--group <name>] [--since <hours>] [--limit N] [--include-seen] [--dry-run] [--out <path>]`
  - Default mode returns only **unseen** entries (incremental cursor persisted in `state.sqlite`); `--include-seen` re-reads items within `--since` window; `--dry-run` avoids mutating seen state.
  - `feeds.toml` ships with rock-solid **first-party native RSS/Atom feeds only** (no fragile third-party public RSSHub mirrors), plus commented RSSHub route examples activated if `rsshub_base_url` is configured.
- `gather doctor` — checks every adapter binary/dependency & cookie file, returns JSON/table readiness report.
- `gather cooldown [--status | --clear <channel>]` — inspects or explicitly clears a channel's active circuit breaker.
- `gather feedback [<run_id>] --channel <ch> [--adapter <a>] --rating <good|bad|blocked> --note "<text>"`
- `gather review [--days 14] [--format md|json]` — computes per-`(channel, adapter)` success rate, block rate, avg latency, recent error codes, and user/agent feedback notes to drive `routing.toml` iteration.
- `gather presets` — prints the soft research-intent channel recommendations from `routing.toml`.

### 5.4 Fallback, Safety Guardrails & Error Classification

Standardized adapter failure codes govern deterministic fallback behavior:
- `NOT_INSTALLED` -> log & silently advance to next adapter in chain.
- `BLOCKED_ANTIBOT` / `EMPTY` / `TIMEOUT` -> log & advance to next adapter in chain.
- `RISK_CONTROL` (e.g., Xiaohongshu `300017`/`300031`/`securityBlock`, HTTP 429/ban warning) -> **STOP immediately** (do NOT hammer with retries), open SQLite circuit breaker for `circuit_breaker_cooldown_sec`, return `ok: false, action_required: "COOLDOWN_ACTIVE"`.
- `AUTH_REQUIRED` -> stop & return `action_required: "LOGIN_REQUIRED"` with exact channel login hint.
- `HUMAN_BROWSER_NEEDED` (reached `bsk_handoff` sentinel or CAPTCHA wall) -> return `action_required: "HUMAN_BROWSER"` so the agent asks the user to intervene via BrowserSkill (if installed) or manual browser.
- **Cross-invocation rate limit & atomic concurrency reservation**: Before running any rate-limited social adapter, `guard.py` uses a SQLite `BEGIN IMMEDIATE` transaction on `state.sqlite` to reserve the channel's next allowed timestamp (`max(now, last_reserved_at + jitter)`), so even parallel subagent invocations stagger cleanly without racing past rate limits.
- **Channel-scoped circuit breaker**: A `RISK_CONTROL` error opens the circuit breaker for the entire affected **channel** (preventing a second adapter from hammering the same flagged session), while leaving unrelated channels unaffected. `--via` does NOT bypass an active circuit breaker; only an explicit `gather cooldown --clear <channel>` clears it early.
- **Read-only enforcement**: `opencli_adapter.py` only permits read commands (`search`, `note`, `comments`, `hot`, `ranking`, `subtitle`, `summary`, `video`, `thread`, `article`, `bookmarks`, `trending`, `question`, `answer`, `user`, `feed`, `detail`, `profile`) and rejects any write verbs.

### 5.5 Feedback & Policy Evolution Workflow

1. Every `gather fetch|search|feed` run appends a telemetry record to `data/gather/runs.jsonl`.
2. Whenever the user or agent notices an issue (e.g., "OpenCLI Xiaohongshu returned stale results", "Scrapling stealth worked great on site X", "for Agent sandbox research, HackerNews/GitHub beat Zhihu"), they log `gather feedback ...` (or the agent logs it after observing low-quality output).
3. Periodically (or when a channel's failure/block rate rises), the user asks the agent to review gathering performance -> agent runs `gather review --days 14`, reads `routing.toml`, and presents a **proposed diff** to `routing.toml` (e.g., reordering a fallback chain, tuning cooldowns, adding a domain override, adjusting a research preset).
4. Only after user approval does the agent apply the edit to `routing.toml` (with a dated `# reason:` comment).

### 5.6 Single-Entry Universal Skill (`skills/info-gather/SKILL.md`)

- **Triggering scope (`description`)**: Starts with `"Use when..."`, targeting general multi-channel information gathering, technical/architecture research, workflow investigation, social-media/video material collection, and hotspot monitoring — without summarizing the internal workflow.
- **Behavior**:
  - Uses `gather` as the default acquisition CLI (`fetch`, `search`, `feed`, `presets`, `doctor`).
  - Treats `routing.toml` presets as a **soft starting guide**, allowing `--via` overrides when the user asks or context clearly justifies it.
  - Reads saved output files selectively and synthesizes in the format matching the user's actual request (architecture comparison table, step-by-step workflow doc, video script brief, or daily digest).
  - Logs `gather feedback` when a tool fails/underperforms and proposes `routing.toml` updates via `gather review` when patterns emerge.
- **Skill Conflict Resolution (Two-Layer "Absorb + Demote" Strategy)**:
  - Canonical skill lives at `<workspace>/skills/info-gather/SKILL.md`, symlinked to `~/.claude/skills/info-gather` (serves **Claude Code + agy**) and `~/.codex/skills/info-gather` (serves **Codex**).
  - **`scrapling-official` best practices absorbed into `gather`**: `scrapling_cli.py` bakes in `--ai-targeted` (prompt-injection filtering + ~3,500 ad-domain blocking), `--impersonate chrome`, `--network-idle`, `--solve-cloudflare`, and optional `--pierce-shadow`.
  - **`scrapling-official` demoted (not deleted)**: moved out of `~/.claude/skills/scrapling-official` into `<workspace>/skills/info-gather/references/scrapling-official/` so it cannot hijack general web fetches while remaining 100% available when `info-gather` explicitly directs the agent to write custom Python Scrapling spiders / whole-site crawls / background API recording.
  - **`web-access` archived (not deleted)**: moved from `~/.codex/skills/web-access` to `~/.codex/skills-disabled/web-access` so it does not compete with `info-gather` in Codex.
- **Verification**: Built and tested following `writing-skills` TDD (baseline failure test without skill -> minimal skill -> verify compliance + trigger clarity -> close loopholes).

## 6. Decisions Left to the Builder

- Exact HTML-to-text cleanup implementation inside `http_basic.py` (stdlib `html.parser` stripping `<script>/<style>/<nav>`).
- Exact subprocess timeout defaults and output filename slug sanitization.
- Internal helper decomposition and pytest/unittest structure for mocking all external CLIs cleanly.
- Exact Markdown formatting of `gather review` summary tables.

## 7. Confirmed Decisions & Final Approval Gate

### Confirmed by User (2026-12-06)
1. **Immediate Xiaohongshu & X Support**: Phase 1 installs `opencli` (and `scrapling`) CLIs up front so Xiaohongshu & X (Twitter) can be used immediately after the user finishes the 1-time Chrome Bridge extension install and dedicated Chrome profile login.
2. **Host Native Web Search**: Allowed and encouraged for broad exploratory web queries (saving Firecrawl's 1,000/mo free keyless quota); deep URL fetches and all vertical platform queries (`github`, `youtube`, `bilibili`, `xiaohongshu`, `zhihu`, `x`, `douyin`, `feed`) go through `gather`.
3. **Universal Core Must-Check Channels**: `x` (Twitter) and `github` are the default baseline must-check channels across **all** research presets (high AI signal-to-noise, low overhead). All other channels (`bilibili`, `xiaohongshu`, `youtube`, `zhihu`, `douyin`, `web`, `feed`) are **optional** and added on demand / suggested per preset.

### Approved Scope (2026-12-06)
- Install **both** `opencli` (`@jackwener/opencli`) and `scrapling` (`scrapling[all]>=0.5.2` in dedicated venv + browser install) in Phase 1.
- Bake `scrapling-official` CLI best practices (`--ai-targeted`, `--impersonate`, `--network-idle`, `--solve-cloudflare`, `--pierce-shadow`) into `gather`'s `scrapling_cli.py`.
- Demote `~/.claude/skills/scrapling-official` into `<workspace>/skills/info-gather/references/scrapling-official/` (non-destructive, explicitly referenced for custom Python spider coding).
- Archive `~/.codex/skills/web-access` to `~/.codex/skills-disabled/web-access` (non-destructive, reversible).
- Symlink `<workspace>/skills/info-gather` into `~/.claude/skills/info-gather` (Claude Code + agy) and `~/.codex/skills/info-gather` (Codex).
- Note: the 1-time OpenCLI Chrome Bridge extension install and dedicated Chrome profile (小号) login require user browser clicks after CLI installation completes.
