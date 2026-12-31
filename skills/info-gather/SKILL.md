---
name: info-gather
description: Use when researching technical solutions, architectures, academic papers, or workflows (market, academia, industry), answering everyday questions that need current rules or first-hand experience (travel, shopping, policy, local life), collecting web/social/academic/open-license documentary media across URLs, X, GitHub, Douyin, arXiv, OpenAlex, Wikimedia/NASA/Internet Archive, YouTube, Bilibili, Xiaohongshu, or Zhihu, or encountering anti-bot blocks, rate-limit cooldowns, or custom scraper requests. Do not use for recurring hotspot/trend monitoring or HyperFrames production polish (BGM, SFX, AI-generated shots -> use media-use).
---

# Info Gather

**Violating the letter of these rules is violating their spirit.** Route all URL fetches, vertical-platform searches, paper lookups, and open-license media downloads through `gather` (`~/.local/bin/gather`; `--help` for flags) for rate guards, headless-browser concurrency caps, copyright provenance, fallbacks, file-drop outputs, and `runs.jsonl` telemetry. Hotspot/trend monitoring is out of scope for this skill.

## Acquisition Contract

1. **Discover:** Host built-in web search is allowed for broad discovery (saves Firecrawl quota); all URL fetches and vertical channels MUST use `gather`, in sub-agents too (browser calls queue automatically, so never tell a sub-agent to avoid `gather`). If a conclusion rests on search snippets without opening the page, say so.
2. **Baseline + Presets:** On any topic research, **always check `x`, `github`, and `douyin`** (`gather search x "<q>"`, `gather search github "<q>"`, `gather search douyin "<q>"`), even if unmentioned. Exceptions (when used, you **MUST explicitly state which channel was skipped and why** in your final reply and `--skip` in trace): skip `douyin` **only** for pure-English niche academic topics; skip `github` **only** for purely non-technical topics (popular science, documentary material, everyday life). For everyday-life topics also check `xiaohongshu`: first-hand reports are there, not in articles. Run `gather presets` for optional channels (`web`, `arxiv`, `openalex`, `academic`, `media`, `youtube`, `bilibili`, `xiaohongshu`, `zhihu`).
3. **Execute:**
   - Fetch: `gather fetch "<url>" [--via <a>] [--include comments] [--images] [--audio] [--asr [qwen|scribe|gemini]] [--force-asr] [--diarize] [--cleanup-audio] [--video] [--clip START-END] [--max-height 480] [--max-mb 50] [--force-video]`
   - Search: `gather search <ch> "<q>" [--limit N] [--via <a>] [--media-type all|image|video] [--allow-noncommercial]`
   - Open-license asset download: `gather asset "<url>" --source <wikimedia|nasa|internet_archive|pexels|official> --license "<license>" [--author "<name>"] [--source-page "<url>"] [--reference-only] [--max-mb 50]`
   - Standalone ASR / cleanup / preflight: `gather transcribe "<file>" [--asr qwen|scribe|gemini] [--cleanup-audio]` | `gather prune --days 7 [--scope audio|video|images|media|out|traces|all] [--dry-run]` | `gather doctor [--fast]`
   - **Compact task trace** (for multi-call topic/material research; skip for trivial single-URL fetches): start with `gather trace start "<slug>"` (returns `recent_lessons`: hints from past tasks, not rules) and pass `--task <id>` (or `GATHER_TASK_ID=<id>`) on every `gather` call in that task. Raw hits/routes stay summarized; `runs.jsonl` records `task_id`, `item_count`, `filtered_out`, and non-default `params`.
   - **ASR defaults:** `--asr` (default `qwen` = `qwen-audio-3.1-asr-flash`, ~¥0.07/h, `DASHSCOPE_API_KEY`) probes `.vtt`/`.srt` subtitles first (incl. Bilibili `.srt`), downloads companion audio only when subtitles are absent, splits long audio on silence pauses, and retries transient TLS/network/5xx errors. Use `--cleanup-audio` in batch runs (deletes only inside `data/gather/audio/`; keeps file on failure). Use `--asr scribe` (`ELEVENLABS_API_KEY`) for pure-EN / `--diarize`; `--asr gemini` (`GEMINI_API_KEY`) for Ultra credit fallback.
   - **Tiered video reading** (thresholds configured under `[adapters.video]` in `tools/gather/routing.toml`, defaults `300s` / `900s` / `480p` / `50 MB` / max `2` direct videos per session):
     - **Short (≤ 5 min & ≤ 50 MB, visual-heavy: motion/UI/editing/slides)** in a multimodal host that can natively read video via `read_file` (e.g. Antigravity) → `gather fetch "<url>" --video` and inspect `video_path` directly (`direct_video`).
     - **Medium (5–15 min)** → start with subtitles / `--asr` first; only if a specific visual span is unclear, fetch `--clip START-END` (`text_then_video`).
     - **Long (> 15 min), batch runs (≥ 3 videos), talk-only videos, or text-only hosts (e.g. Claude Code)** → subtitles first → `--asr` (`text_subtitles` / `text_asr`). Reclaim cached clips with `gather prune --scope video --days 1`.
   - **Academic research:** Use `gather search arxiv "<q>"` (latest preprints) and `gather search openalex "<q>"` (venues + citation counts + OA links), or `gather search academic "<q>"`. Fetching `arxiv.org/{abs,pdf,html}/...`, `openalex.org/W...`, or `doi.org/...` returns structured metadata + abstract; for arXiv full text run `gather fetch https://arxiv.org/html/<id> --via scrapling_http`.
   - **Copyright & `media-use` boundary:**
     - Real news, official docs, documentary/public-domain/CC photos & footage → `gather search media "<q>"` (`wikimedia`, `nasa`, `internet_archive`, optional `pexels`) + `gather asset` (writes sidecar `.meta.json`). Never put social-creator downloads (`douyin`/`xiaohongshu`/`bilibili`/`x`/`youtube` — tagged `usage_rights: reference_only`) into published video edits without explicit permission.
     - Production polish for HyperFrames (BGM, SFX, icons, logos, AI-generated images/video/avatars, voiceover, cutouts, grading) → hand off to `media-use`; do not reinvent it here.
   - On `opencli` `TIMEOUT` / `SESSION_BUSY`, follow `error.retry_after_sec` (~45s lease TTL) before retrying the same site, or run `opencli daemon restart` only when no other `opencli` calls are in flight.
4. **Read, Disclose & Synthesize:** Inspect `ok`, `degraded`, `warnings`, `asr.ok`, `media_mode`, `rights`, `review_suggested`, and `action_required` in every JSON envelope before reading `output_path` selectively by offset/section.
   - **No silent failures or silent degradation:** Explicitly list every channel or URL that failed, lacked login/cookies, hit cooldown, was skipped (including `douyin` / `github`), lost comments/ASR/video, or degraded to a lower-fidelity adapter, together with the reason.
   - **Mandatory video processing receipt:** Whenever your reply covers one or more videos fetched via `gather`, include a compact table reporting each video's **title/link | duration | mode (`直看视频` / `先文后画` / `仅看原生字幕` / `仅看ASR转写` / `仅看元数据`, from `media_mode.label_zh`) | detail (size, clip span, ASR cost, or skip reason)** so the user stays informed of intermediate steps.
   - **Xiaohongshu notes come back as text only.** When the text is thin or the answer may be in the pictures, rerun with `--images` and open every listed file (if the host cannot show pictures, say so). It also says when the note contains a video: then use `--asr`, or report it as `仅看元数据`.
   - **Review:** If `review_suggested` appears, the main agent runs `gather review --days 14 --format md` once before the final reply and reports at most 3 actionable lines that the current `routing.toml` does not already handle (a sub-agent only passes the reminder on).
5. **Feedback & Trace Close:** Run `gather feedback [<run_id>] --channel <ch> [--adapter <a>] --rating <good|bad|blocked> --note "<reason>"` on blocks, weak results, or notable wins. When closing a traced research task, run `gather trace finish <id> --topic "<short topic>" [--preset <name>] [--skip ch=reason] [--host-search N] [--videos-viewed N] [--adopted N] [--pivot "<short>"] [--lesson "<short>"]` (writes a compact JSON summary to `data/gather/traces/<id>.json`; omit flags with nothing notable—keep each `pivot`/`lesson` to one crisp, reusable sentence). Inspect past tasks via `gather trace list` / `gather trace show <id> [--format md]`. On `INSTALL_ADAPTER`, run `gather doctor`.

## Escalation & Policy

- **Custom Scrapling Python:** **ONLY** when asked for a custom Python spider, whole-site crawl, adaptive selectors, or API recording beyond `gather`, read [references/scrapling-official/SKILL.md](references/scrapling-official/SKILL.md) first—never guess Scrapling APIs.
- **Policy (`tools/gather/routing.toml`):** Never edit `routing.toml` without approval. Use `--via <a>` for one-offs; run `gather review --days 14 --format md` (use `--no-mark` to peek without resetting counters), propose a diff, and **wait for explicit user approval**.

## Prohibitions & Red Flags

- **Never bypass `gather`** with raw `curl`, `BeautifulSoup`, `scrapling`, `yt-dlp`, `opencli`, Playwright, `WebFetch`, `tavily`, `web-extractor`, `firecrawl-mcp`, `jina-mcp-tools`, or GitHub MCP for URL fetches / vertical searches.
- **Never bypass `COOLDOWN_ACTIVE`**: stop that channel immediately, report cooldown to the user, log `gather feedback`, and pivot via `gather` on other channels. Run `gather cooldown --clear <ch>` **only** on explicit user command after ban-risk acknowledgment.
- **Read-only, Copyright & Human Handoff:** Never perform social write actions, bypass CAPTCHAs, or label private-creator media as reusable. On `HUMAN_BROWSER` or `LOGIN_REQUIRED`, pause and ask the user to verify/login in the dedicated Chrome profile (or run `gather fetch "<url>" --via bsk` / `bsk open --no-focus "<url>"`).

| Excuse | Reality |
|---|---|
| "Raw `curl`/`yt-dlp`/`scrapling`/`WebFetch`/`tavily` is faster" | Skips cookies, the hidden-text filter, fallbacks, rate/RAM guards, `rights`, `runs.jsonl`. Use `gather`. |
| "Cooldown active—query directly or clear it" | Risks bans. Stop channel, log `gather feedback`, report it, pivot via `gather`. |
| "A channel failed or degraded—just omit it" | Forbidden. Explicitly list every failed, skipped, or degraded channel and its reason. |
| "Skip the video mode receipt to stay brief" | Forbidden when videos were processed. Always show `直看视频 / 先文后画 / 仅看原生字幕 / 仅看ASR转写 / 仅看元数据`. |
| "Grab this creator's Douyin/Bili clip for final video" | Private-creator media is `reference_only`. Use `gather search media` + `gather asset` or `media-use`. |
| "I'll edit `routing.toml` directly" | Forbidden without approval. Use `--via`; run `gather review` first. |
| "I know Scrapling's API" | Outdated APIs fail. Read `references/scrapling-official/SKILL.md` first. |
| "One source suffices" | Topic research MUST check `x` + `github` + `douyin` (only allow skipping `douyin` on pure-English niche academic topics, or `github` on purely non-technical science/material tasks—always with explicit disclosure). |
