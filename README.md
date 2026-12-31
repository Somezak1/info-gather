<h1 align="center">🧭 info-gather</h1>

<p align="center">
  <strong>Policy-driven multi-channel research CLI &amp; single-entry Agent Skill</strong><br/>
  给 AI Agent 的策略驱动多渠道调研入口：一次接通社媒、开源、学术、音视频与开放版权素材，自带防封熔断、版权隔离与精简 Trace 复盘。
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/Agents-Claude%20Code%20%7C%20Antigravity%20%7C%20Codex-6f42c1?style=for-the-badge" alt="Agent Compatibility">
  <img src="https://img.shields.io/badge/Channels-12%20Built--in-2ea043?style=for-the-badge" alt="12 Channels">
  <img src="https://img.shields.io/badge/Mode-Strict%20Read--Only-e3b341?style=for-the-badge" alt="Read-Only">
</p>

<p align="center">
  <a href="#为什么需要-info-gather">为什么做它</a> ·
  <a href="#支持渠道">支持渠道</a> ·
  <a href="#架构与核心机制">架构与核心机制</a> ·
  <a href="#快速上手">快速上手</a> ·
  <a href="#安全与边界">安全与边界</a> ·
  <a href="docs/SETUP-AND-USAGE.md">详细配置手册</a>
</p>

---

## 为什么需要 info-gather？

写方案、查论文、做自动化视频素材搜集时，AI Agent 自带的通用联网搜索远远不够；但如果把一堆爬虫 Skill 和 MCP 并列装进顶层，又会立刻踩中另一批坑：

- **多 Skill 互相抢触发**：AI 临场乱猜工具，有的绕过 Cookie、有的盲目开无头浏览器把 16GB 笔记本内存打满。
- **静默失败与静默降级**：某个平台掉登录、限流或丢了评论/字幕，Agent 悄悄跳过，让你误以为“市面上没成熟方案”。
- **视频读不懂或太烧钱**：只看简介漏掉干货，全下高清视频又撑爆上下文和磁盘；英文视频还常误抓机翻字幕。
- **素材版权边界模糊**：社媒博主视频和可商用开放版权素材混在一起，一不小心把 `reference_only` 剪进发布成片。
- **跑完就忘，无法迭代**：不知道哪条链路老报错、哪个域名该换适配器、哪类关键词总搜偏。

**`info-gather` 的解法**：把**规则（唯一顶层 `SKILL.md`）**与**执行（统一调度 CLI `gather` + 外置策略 `routing.toml`）**拆开。AI 只管下任务和整合结论，防封限流、自动回退、内存上限、版权守门与精简 Trace 留痕全部由代码硬性兜底。

---

## 支持渠道

> 每次主题调研默认必查 **`x` + `github` + `douyin`**（仅纯英文冷门学术题可显式跳过 `douyin`、纯非技术科普/纪实素材搜集可显式跳过 `github`，且必须在结论和 Trace 中说明理由）。

| 渠道 | 定位 | 能做什么 | 底层适配器链 | 鉴权 / 依赖 | 版权默认标 |
| --- | --- | --- | --- | --- | --- |
| **x** | 默认必查 | 搜推文、读 Thread / Article、抽伴生音频 | `opencli` → `bsk_handoff` | 专属 Chrome 登录态 | `reference_only` |
| **github** | 默认必查 | 搜仓库（含实时 Star / License）、读 README / Issue / PR | `github_api` → `http_basic` → `scrapling_http` | 可选 `GITHUB_TOKEN` / `GITHUB_PERSONAL_ACCESS_TOKEN` | `check_license` |
| **douyin** | 默认必查 | 搜视频、读详情/评论、抽伴生音频转写 | `opencli` → `douyin_dl` → `bsk_handoff` | 专属 Chrome 登录态 | `reference_only` |
| **academic** | 学术联合 | 一键检索论文（先看引用期刊，撞限流自动切预印本） | `openalex` → `arxiv` | 零 Key（可选 `OPENALEX_API_KEY`） | `reference_and_cite` |
| **arxiv** | 预印本 | 精确 `AND` 检索（空结果自动放宽一次）、抓元数据与摘要 | `arxiv` → `scrapling_http` → `http_basic` | 零 Key | `reference_and_cite` |
| **openalex** | 期刊/引用 | 查顶会/期刊、被引数、DOI 与 Open Access 链接 | `openalex` → `scrapling_http` → `http_basic` | 零 Key（可选 `OPENALEX_API_KEY`） | `reference_and_cite` |
| **media** | 开放版权素材 | 检索可商用纪实图/视频（默认剔除非商用/无协议） | `wikimedia` → `nasa` → `internet_archive` → `pexels` | 前三路零 Key（可选 `PEXELS_API_KEY`） | `reusable_*`（Internet Archive 是上传者自称，发布前需核实） |
| **web** | 公开网页 | 先轻后重逐级抓取，支持按域名覆盖路由 | `scrapling_http` → `http_basic` → `scrapling_stealth` → `firecrawl_cli` → `bsk_handoff` | 零 Key（Firecrawl 可选） | `reference_only` |
| **youtube** | 视频/字幕 | 搜索、原声字幕优先、低清视频/片段抓取、ASR 转写 | `ytdlp` | 零 Key（可选 Cookie） | `reference_only` |
| **bilibili** | 视频/字幕 | 搜视频、抓 `.srt`/`.vtt` 字幕、评论与音频转写 | `ytdlp` / `opencli` | 专属 Chrome / 可选 Cookie | `reference_only` |
| **xiaohongshu** | 中文实战 | 搜笔记、读正文、图片与评论、URL 规范化抽音频 | `opencli` → `bsk_handoff` | 专属 Chrome 登录态 | `reference_only` |
| **zhihu** | 深度长文 | 搜问答/文章；专栏域名自动直连隐身浏览器 | `opencli` → `scrapling_stealth` → `bsk_handoff` | 专属 Chrome 登录态 | `reference_only` |

---

## 典型场景

| 场景 | 你跟 Agent 说什么 | 实际交付什么 |
| --- | --- | --- |
| **技术方案选型** | “给 AI Coding Agent 做轻量代码沙箱，调研市面上/学术界/工业界成熟方案和踩坑” | 跨 X + GitHub + 抖音 + OpenAlex/arXiv 交叉查证，带实时 Star、License 风险提醒、原论文与避坑清单 |
| **前沿学术查证** | “调研 2025–2026 LLM 辅助编译器优化形式化验证论文与开源实现” | OpenAlex + arXiv 精准定位论文与仓库，按规则显式跳过抖音并在报告中说明理由 |
| **中文工作流踩坑** | “16GB Mac 本地搭长视频自动切片 + 双语字幕工作流，抓条 B 站实操教程看步骤” | 覆盖小红书/知乎/B 站真实经验；教程视频走分级处理并输出透明「视频处理回执表」 |
| **合规短视频素材** | “做 90 秒阿波罗登月科普短片，找可商用历史影像并下载验证版权卡，顺便看社媒误区” | 从 Wikimedia / NASA 筛选公版直链 MP4 与高清实拍，通过 `gather asset` 落盘并生成 `.meta.json` 署名与 SHA-256，与社媒 `reference_only` 物理隔离 |

---

## 架构与核心机制

```mermaid
flowchart LR
    U[用户需求] --> A[AI Agent<br/>Claude Code / Antigravity / Codex]
    A -->|唯一入口 SKILL.md| G[gather 总调度台]
    P[(routing.toml<br/>策略 / 阈值 / 域名覆盖)] -.只读加载.-> G

    subgraph Guards[代码层硬护栏]
      G --> R[路由回退 + 降级标记]
      G --> L[限流 + 15-30m 风控熔断]
      G --> M[无头并发限 1 + 超时进程组强杀]
      G --> C[版权校验 + 视频三级分流]
    end

    Guards --> AD[12 渠道适配器<br/>API / OpenCLI / Scrapling / yt-dlp / bsk]
    AD --> OUT[(data/gather/out/*.md<br/>完整正文落盘)]
    AD --> MED[(data/gather/media/<br/>reusable vs reference)]
    Guards --> LOG[(runs.jsonl + traces/*.json<br/>1-2 KB 精简复盘卡)]
    OUT -.仅返回 ≤400 字预览.-> A
    LOG -->|gather review| H{人类审批 diff}
    H -.批准后更新.-> P
```

### 1. 视频三级分流 + 强制处理回执 + 低价静音切片 ASR
所有阈值配置在 `tools/gather/routing.toml`（默认 `300s / 900s / 480p / 50MB / 每轮最多直看 2 条`），避免写死：
- **短且强视觉（≤ 5 分钟，多模态客户端）**：`--video` 下载 ≤ 480p / ≤ 50MB 低清片直接看画面听原声（`direct_video`）。
- **中等时长（5–15 分钟）**：先看字幕或 ASR 文本，仅对看不清的画面段落 `--clip START-END` 截取片段（`text_then_video`）。
- **长视频（> 15 分钟）/ 批量 / 纯口播 / 纯文本端**：先拉**原声语言字幕**（自动避开英文视频的机翻中字）；无字幕才懒下载音频、按静音停顿切片并跑默认 **Qwen ASR**（`qwen-audio-3.1-asr-flash`，实测中英混合约 ¥0.07/小时，瞬时 TLS/5xx 自动重试）。
- **强制透明回执**：只要回答涉及抓取的视频，必须附带处理回执表（标题/链接 · 时长 · 处理模式 · 体积/片段/ASR 费用/降级原因）。

### 2. 版权双桶隔离与 `gather asset` 守门
- 公开目录（Wikimedia / NASA / Internet Archive / 可选 Pexels）默认过滤 `NonFree`、`CC-NC` 与禁止改编的 `CC-ND`；NASA 视频自动从 `collection.json` 解析出编码后的直链 HTTPS MP4。
- `gather asset` 流式下载限体积（默认 50 MB）并写入同名 `.meta.json`（来源、作者、协议、原始页、SHA-256），存入 `data/gather/media/reusable/`。
- 私人社媒域名（抖音/小红书/B 站/X/YouTube）即使手动传 `--license CC0` 也会触发 `COPYRIGHT_BLOCKED` 硬拦截，除非显式 `--reference-only` 隔离到 `data/gather/media/reference/`。
- 与制作类工具解耦：真实世界新闻/历史/科研素材归 `info-gather`，BGM、音效、配音、AI 补镜等成片包装交给独立媒体制作 Skill（如 `media-use`）。

### 3. 精简任务 Trace 与人工审批迭代闭环
- 多步调研用 `gather trace start` / `--task <id>` / `gather trace finish` 将分散的十几次命令聚合成一张 **1–2 KB 单行 JSON 复盘卡**（`data/gather/traces/<task_id>.json`）：不存正文和预览，只留渠道统计、查询词、真实回退路线、跳过理由、采纳数与 1 句教训。
- 累计 50 次运行或单渠道连续失败/降级 3 次时，stdout JSON 自动弹出 `review_suggested`，AI 收尾时自己跑一次复盘，最多汇报 3 条。
- 运行 `gather review --days 14 --format md` 按「渠道 × 模式 × 适配器」「高失败域名」「视频处理分布」「ASR 费用」「近期任务教训」拆表并指出表现差的渠道和域名，由 AI 对照当前配置起草 diff；**AI 严禁未经人类批准直接修改 `routing.toml`**。

---

## 快速上手

### 1. 克隆并接入 CLI 与 Skill（兼容 Claude Code / Antigravity / Codex）

```bash
git clone https://github.com/Somezak1/info-gather.git ~/info-gather

# 1) 暴露 gather 命令行
mkdir -p ~/.local/bin
ln -sf ~/info-gather/tools/gather/gather.py ~/.local/bin/gather
chmod +x ~/info-gather/tools/gather/gather.py

# 2) 按你使用的 Agent 客户端创建 Skill 软链（按需执行）
mkdir -p ~/.claude/skills ~/.codex/skills
ln -sfn ~/info-gather/skills/info-gather ~/.claude/skills/info-gather
ln -sfn ~/info-gather/skills/info-gather ~/.codex/skills/info-gather
```

### 2. 运行环境自检

```bash
gather doctor
```

`gather doctor` 会一次性核查必需二进制（`python3`、`yt-dlp`、`ffmpeg`、`scrapling`、`opencli`、`npx`、`douyin-dl`、`bsk`）、Cookie 权限与到期时间（不读取值）、API 环境变量就绪状态、浏览器桥接连通性以及各平台是否真的登录着；缺什么会直接给出安装指引。完整安装步骤与专属 Chrome Profile 绑定方法见 [docs/SETUP-AND-USAGE.md](docs/SETUP-AND-USAGE.md)。

### 3. 可选环境变量（全部零硬编码，按需配置）

| 环境变量 | 用途 | 是否必需 |
| --- | --- | --- |
| `GITHUB_TOKEN` / `GITHUB_PERSONAL_ACCESS_TOKEN` / `GH_TOKEN` | 提升 GitHub API 速率上限（按序自动探测） | 推荐 |
| `DASHSCOPE_API_KEY` | 默认 Qwen ASR 语音转写（`qwen-audio-3.1-asr-flash`） | 无字幕视频转写时需要 |
| `ELEVENLABS_API_KEY` / `GEMINI_API_KEY` | 可选 ASR（纯英文说话人分离 `--diarize` / 备用） | 可选 |
| `FIRECRAWL_API_KEY` | 强反爬海外网页备用抓取 | 可选 |
| `OPENALEX_API_KEY` / `OPENALEX_EMAIL` | OpenAlex 学术检索独立配额（匿名撞 429 会自动切 arXiv） | 可选 |
| `PEXELS_API_KEY` | 额外开放版权图库/空镜源 | 可选 |
| `GATHER_BSK_BROWSER` | 指定本机 BrowserSkill Chrome 扩展实例 ID | 可选 |
| `GATHER_TASK_ID` | 自动关联同一次调研任务的所有 `gather` 调用 | 可选 |

---

## 常用命令速查

```bash
# 搜索与抓取
gather search x "agent sandbox" --limit 10
gather search github "agent memory" --limit 10
gather search academic "LLM agent memory benchmark" --limit 10
gather search media "Apollo 11 moon landing" --media-type video --limit 5
gather fetch "https://example.com/article"
gather fetch "https://www.youtube.com/watch?v=..." --asr --cleanup-audio
gather fetch "https://www.youtube.com/watch?v=..." --video --max-height 480 --max-mb 50
gather fetch "https://www.youtube.com/watch?v=..." --clip 00:30-01:15

# 开放版权素材下载（自动生成 .meta.json 版权卡）
gather asset "<download_url>" --source nasa --license "Public Domain" --author "NASA"

# 任务 Trace、复盘与缓存清理
gather trace start "agent-sandbox"
gather trace finish <task_id> --topic "Agent 沙箱选型" --adopted 9 --lesson "..."
gather trace list --format md
gather review --days 14 --format md
gather prune --days 7 --scope audio --dry-run   # --scope all 不会误删 media/ 与 traces/
```

---

## 安全与边界

- **严格只读**：`opencli` 适配器通过 `read_only_verbs` 白名单强制限制只读动作，禁止发帖、点赞、关注、私信等写操作。
- **拒绝绕过验证码与风控**：遇到滑块/人机验证或登录墙时停止自动化，通过 `HUMAN_BROWSER` / `bsk` 交还用户真浏览器处理；触发平台风控立即熔断冷却，禁止绕过。
- **零密钥入库**：所有 API Key 仅通过环境变量读取，Cookie 文件位于仓库外部（建议 `chmod 600`），`data/` 运行态目录默认 `.gitignore` 忽略。
- **单机资源友好**：专为 16GB 内存本机环境设计——无头浏览器跨进程并发锁死为 `1`，超时按进程组先 `SIGTERM` 再 `SIGKILL`，媒体下载流式校验体积上限。
- **范围克制**：聚焦按需调研与真实素材搜集；不内置热点持续监控，也不重复造后期视频包装轮子。

---

## 项目结构

```text
info-gather/
├── skills/info-gather/
│   ├── SKILL.md                    # 唯一顶层总控 Skill 规范
│   └── references/                 # 按需下沉的专家参考手册（如 scrapling-official）
├── tools/gather/
│   ├── gather.py                   # CLI 入口（fetch/search/asset/transcribe/trace/review/doctor/prune）
│   ├── router.py                   # 路由、回退、视频三级分流与降级透明披露
│   ├── routing.toml                # 声明式渠道路由、域名覆盖、限流与阈值策略
│   ├── guard.py                    # SQLite 限频、风控熔断冷却、跨进程并发锁与复盘计数
│   ├── asr.py                      # 静音切片 + Qwen / Scribe / Gemini ASR 引擎
│   ├── rights.py                   # 版权归属与双桶校验
│   ├── telemetry.py                # runs.jsonl / feedback.jsonl / 精简 Trace 与 Review 聚合
│   ├── adapters/                   # 12 渠道适配器实现
│   └── tests/                      # 离线单元测试
└── docs/
    └── SETUP-AND-USAGE.md          # 完整安装、登录配置与进阶用法手册
```

---

## 致谢

本项目的底层渠道与能力建立在以下优秀开源工具与公开服务之上：
[OpenCLI](https://github.com/jackwener/opencli) · [Scrapling](https://github.com/D4Vinci/Scrapling) · [BrowserSkill](https://github.com/Tencent/BrowserSkill) · [yt-dlp](https://github.com/yt-dlp/yt-dlp) · [Firecrawl CLI](https://github.com/mendableai/firecrawl) · [arXiv API](https://info.arxiv.org/help/api/) · [OpenAlex](https://openalex.org/) · [Wikimedia Commons](https://commons.wikimedia.org/) · [NASA Image and Video Library](https://images.nasa.gov/) · [Internet Archive](https://archive.org/)
