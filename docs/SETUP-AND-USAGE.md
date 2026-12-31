# `info-gather` & `gather` 使用与配置指南

这套工具把**网页、GitHub、X (Twitter)、抖音、学术论文（arXiv / OpenAlex）、公开协议素材（Wikimedia / NASA / Internet Archive / 可选 Pexels）、YouTube、B站、小红书、知乎**统一收口到一条命令（`gather`）和一个通用 Skill（`info-gather`）里（热点事件/RSS 定时监控已剥离；视频包装类 BGM/音效/图标/AI 生成画面交由本机 `media-use` Skill）。
你平时只需要用**自然语言**对 Claude Code、Codex 或 Antigravity（`agy`）提研究需求，Agent 会自动调度 `gather` 抓取、控频防封、落盘保存长文本，并按你的任务目标整理输出；你不需要关心任何前端 DOM、反爬细节或脚本维护。

---

## 一、1 分钟完成首次浏览器配置（解锁小红书 & X）

`gather` 已经在本机安装好全套 CLI（`opencli 2.1.0`、`scrapling 0.5.2`、`yt-dlp`、`ffmpeg` 等）。为了让 **小红书、X (Twitter)**（以及需要登录态的知乎、B站页面）可以直接稳定读取且不伤主号，只需要在浏览器里做**一次** 1 分钟配置：

### 第 1 步：新建一个专门的 Chrome Profile（小号隔离，强烈推荐）

1. 打开 Chrome，点击右上角的**头像图标** -> 点击底部的 **「添加 / Add」**。
2. 起一个好认的名字（例如 `Research` 或 `调研小号`），不需要登录你的主 Google 账号。
3. **为什么要单独建小号 Profile？**
   - **账号与 Cookie 隔离**：和日常主力浏览器彻底分开，避免误操作或风控连累主账号。
   - **免反复扫码**：登录一次后保持登录态，平时只要让这个 Chrome 窗口在后台开着（最小化即可），`opencli` 就能直接复用会话，不用每次重新扫码。
   - **锁定专用 Profile**：**只在这个新 Profile 里**安装 OpenCLI 扩展（日常主 Profile 不装），再按第 3 步末尾的命令把它命名为 `research`。`gather` 只认这个名字，不会误用主账号。

### 第 2 步：在「调研小号」Chrome 里安装 OpenCLI Browser Bridge 扩展

**方式 A — Chrome Web Store 一键安装（推荐）：**

1. 切换到刚才新建的 **调研小号 Chrome 窗口**。
2. 打开 [OpenCLI Chrome Web Store 扩展页](https://chromewebstore.google.com/detail/opencli/ildkmabpimmkaediidaifkhjpohdnifk)，点击 **「添加至 Chrome」** 安装并保持启用。

**方式 B — GitHub Releases 手动加载（如果商店访问不便）：**

1. 前往 [jackwener/opencli Releases 页面](https://github.com/jackwener/opencli/releases)，下载最新的 `opencli-extension-v{version}.zip`（`opencli 2.1.0` 实测可用的扩展版本为 `1.0.29`）。
2. 解压下载好的压缩包。
3. 在 **调研小号 Chrome** 地址栏打开 `chrome://extensions/`，打开右上角的 **「开发者模式」**。
4. 点击左上角 **「加载已解压的扩展程序」**，选择刚刚解压出来的扩展目录即可。

### 第 3 步：在小号 Chrome 里登录目标平台

在同一个**调研小号 Chrome** 窗口中，分别打开并登录：

- 小红书：<https://www.xiaohongshu.com>
- X (Twitter)：<https://x.com>
- 抖音：<https://www.douyin.com>
- （可选）知乎：<https://www.zhihu.com>、B站：<https://www.bilibili.com>

> 💡 **把这个 Profile 命名为 `research`（必做一次）**：
> ```bash
> opencli profile list                  # 查看已连接的 Chrome Profile 和 contextId
> opencli profile rename <contextId> research
> opencli profile use research          # 设为默认 Profile
> ```
> `tools/gather/routing.toml` 默认就是 `[adapters.opencli]` 下的 `profile = "research"`；想用别的名字，两处要一致。

---

## 二、验证环境是否就绪

在终端运行以下两条命令：

```bash
# 1. 验证 OpenCLI 本地守护进程与 Chrome 扩展是否已连通
opencli doctor

# 2. 验证 gather 全套依赖与 Cookie 文件是否就绪
gather doctor
```

**期望看到的健康状态：**

- `opencli doctor`：输出中 `"extensionConnected": true`，且 `"connectivity": {"ok": true, ...}`。
  - 如果提示 `Browser Bridge extension not connected`：先确认**调研小号 Chrome 窗口正在运行**且扩展已开启，然后执行 `opencli daemon restart` 重试。
- `gather doctor`：一次校验全部依赖（`python3`、`yt-dlp`、`ffmpeg`、`scrapling`、`opencli`、`npx`、`douyin-dl`、`bsk`）、Cookie 文件权限与登录是否过期（`~/tools/yt_cookies.txt`、`~/tools/bili_cookies.txt`）、API 凭证（GitHub 自动按 `GITHUB_TOKEN` → `GITHUB_PERSONAL_ACCESS_TOKEN` → `GH_TOKEN` 读取，以及可选 `FIRECRAWL_API_KEY`）、`opencli`/`bsk` 守护进程与浏览器扩展连通性（加 `--fast` 可跳过在线 daemon 探测），以及 `asr` 三路转写密钥就绪状态（均不泄露密钥值）。缺失的工具或 Cookie 文件在 `checks` 里标为 `ready: false`，登录过期或断连写入 `warnings`；核心项异常时返回 `"ok": false` 与退出码 `1`。

---

## 三、日常怎么用（自然语言 + 命令速查）

### 1. 直接用自然语言对 Agent 说话（推荐）

`info-gather` 已软链接到 Claude Code、Antigravity（`agy`）和 Codex（Claude Code 侧旧 `tavily` / `web-extractor` MCP 已移除以避免旁路绕行）。你直接提需求即可，Agent 会**默认必查 `x` + `github` + `douyin`**（仅纯英文学术冷门题允许跳过 `douyin`、纯非技术科普/素材搜集允许跳过 `github`，且必须在结论与 trace 里显式说明理由），并按预设按需叠加其他渠道：

- **技术选型 / 架构调研**：
  > 「帮我调研一下目前主流的 Agent 沙盒方案，重点对比隔离性、冷启动速度和开源生态」
- **行业玩法 / 工作流拆解**：
  > 「帮我调研现在 AI 漫剧是怎么做的，拆解完整工作流和主流工具链」
- **视频字幕与评论素材收集**：
  > 「抓一下这个视频的字幕和评论区高赞讨论，整理成素材卡片：`https://www.youtube.com/watch?v=...`」
- **特定网页深抓（遇到普通抓取被拦截时可指定通道）**：
  > 「帮我抓一下这个页面的全文：`https://...`（如果普通抓取被拦，用 `--via scrapling_stealth`）」
- **复杂全站爬虫代码（按需触发）**：
  > 「帮我用 Python Scrapling 写一个支持断点续爬和接口抓包的爬虫脚本」  
  > （只有当你明确要求写定制 Python 爬虫时，Agent 才会去读 `references/scrapling-official/SKILL.md`）

### 2. `gather` 常用命令速查表

平时大多由 Agent 自动调用，你也可以随时在终端里手动跑：

| 目的 | 命令 | 说明 |
|---|---|---|
| 检查环境 | `gather doctor [--fast]` | 检查依赖工具、Cookie 过期与权限、GitHub/Firecrawl/ASR 密钥、浏览器扩展连通性，并逐个核实各平台是否真的登录着（约半分钟；`--fast` 跳过后两项并写明没查） |
| 查看渠道预设 | `gather presets` | 查看默认必查（`x`, `github`, `douyin`）与预设组合 |
| 抓取单个链接 | `gather fetch "<url>"` | 自动识别域名并按 `routing.toml` 逐级降级抓取（换了替补工具、或某一步出错时标 `degraded: true`；网页或来源本身的情况只写进 `warnings`，两样都要看）；网页打开了但自己写着“不存在 / 要登录 / 只给一部分”、只有论文摘要或几乎没有文字时，`warnings` 会引用原句提醒；X 长文章会连正文一起抓；网页里折叠的内容（问答答案、其他标签页、对比表）附在文件末尾；GitHub 的 `/pull/N/files`、`/commit/…`、`/compare/…` 返回带增删标记的原始 diff |
| 带评论 / 下载音频 | `gather fetch "<url>" --include comments --audio` | 支持平台（含 B站 / YouTube / 小红书 / 抖音）抓正文+评论；要了评论却没取到（接口报错、平台不支持或评论区关闭）都会写入 `warnings`；只取到前 20 条时正文会写明 |
| 小红书笔记的图片 | `gather fetch "<url>" --images` | 默认只有文字；加上后图片按笔记里的顺序存到 `data/gather/images/`，路径列在文件开头，由 Agent 逐张打开看；多访问一次页面，约慢 30 秒（主要是防风控的间隔）；没存成的图会写明是第几张；笔记里有视频时会提醒，视频不保留；其他平台会直接报错 |
| 视频字幕优先 + ASR 转写 | `gather fetch "<url>" --asr [qwen\|scribe\|gemini]` | 默认 `qwen`；**先探 `.vtt`/`.srt` 字幕、无字幕再下音频**；支持 `--force-asr`、`--diarize`、`--cleanup-audio` |
| 低清视频 / 片段裁切（多模态直看） | `gather fetch "<url>" --video [--clip 00:30-01:45]` | 受 `[adapters.video]` 时长/分辨率/体积阈值保护（默认 ≤5m 短 / 5–15m 先文后画 / ≤480p / ≤50MB）；返回 `media_mode` 回执 |
| 学术论文检索 / 读取 | `gather search arxiv\|openalex\|academic "<q>"` | 免费免登录；`gather fetch` 支持 `arxiv.org/{abs,pdf,html}/...`、`openalex.org/W...`、`doi.org/...`，返回元数据和摘要；arXiv 全文用 `gather fetch https://arxiv.org/html/<id> --via scrapling_http` |
| 公开协议素材检索 | `gather search media "<q>" [--media-type image\|video]` | 默认过滤非自由/未核实协议（`wikimedia` / `nasa` / `internet_archive` 免 key，可选 `pexels`） |
| 版权受控素材下载 | `gather asset "<url>" --source <s> --license "<lic>"` | 流式下载限体积并生成 `.meta.json` 版权卡；**拦截私人博主域名**进入可复用库（除非显式加 `--reference-only` 单独隔离） |
| 本地音视频独立转写 | `gather transcribe "<file>" [--asr qwen\|scribe\|gemini]` | 转写任意本地音视频并落盘 Markdown；`--cleanup-audio` 仅允许删除 `data/gather/audio/` 内缓存 |
| 清理历史缓存 | `gather prune --days 7 [--scope audio\|video\|images\|media\|out\|traces\|all] [--dry-run]` | 默认清 `audio/`；`all` 清 `audio` + `video` + `images` + `out`（**不误删 `media/` 与 `traces/`**，需显式指定） |
| 单次指定适配器 | `gather fetch "<url>" --via scrapling_stealth` | 临时绕过默认顺序（受无头浏览器并发上限保护，默认 1） |
| 平台搜索 | `gather search x "agent sandbox" --limit 10` | 支持 `x` / `github` / `douyin` / `arxiv` / `openalex` / `academic` / `media` / `youtube` / `bilibili` / `xiaohongshu` / `zhihu` / `web` |
| 查看风控冷却 | `gather cooldown --status` | 查看哪些渠道正在熔断冷却中 |
| 手动解除冷却 | `gather cooldown --clear xiaohongshu` | **谨慎使用**：仅在确认风控已解除且愿意承担风险时手动清理 |
| 记录效果反馈 | `gather feedback --channel xiaohongshu --rating blocked --note "触发 300017"` | 记录某次抓取的好坏或封控情况（可带 `--task <id>` 关联任务） |
| 精简任务 Trace | `gather trace start "<slug>"` / `finish <id> --topic "..."` / `show <id> [--format md]` / `list` | 配合 `--task <id>` 或 `GATHER_TASK_ID` 将同一次调研聚合成紧凑单行 JSON（`data/gather/traces/<id>.json`），供 Agent 复盘与自我迭代；`start` 会带回最近 5 次任务的教训 |
| 生成巡检报告 | `gather review --days 14 --format md [--no-mark]` | 按渠道/模式/适配器/高失败域名/视频处理方式/ASR 费用/近期任务教训拆表并指出表现差的渠道和域名（默认重置提醒计数） |

> **输出与隐私说明**：
> - 抓取的长文本会完整保存为 Markdown 到 `data/gather/out/YYYY-MM-DD/`，终端仅打印一行精简 JSON 摘要（含 `output_path`、`chars`、`preview`），不会撑爆对话上下文。
> - 内置**只读白名单**（严禁点赞、评论、发帖、关注）、跨进程随机间隔限流、以及风控熔断（遇到小红书 `300017` / `securityBlock` 等风控信号立即停手并冷却 30 分钟，`--via` 也无法强行绕过）。
> - 如果页面遇到滑块验证码或需要人工登录（返回 `action_required: "HUMAN_BROWSER"` 或 `"LOGIN_REQUIRED"`），Agent 会停下来请你自己在浏览器里处理，不会擅自绕过验证码。

### 3. 视频语音转写（`--asr` & `gather transcribe`）与缓存管理

支持 **B站、YouTube、X、小红书、抖音** 5 大视频平台的「字幕优先 + 自动伴随音频转写」以及本地文件独立转写：

| Provider | 模型 | 环境变量 | 参考成本 / 适用场景 |
|---|---|---|---|
| `qwen`（默认） | `qwen-audio-3.1-asr-flash` | `DASHSCOPE_API_KEY` | ~¥0.07/小时，中英混说综合精度最高，默认并发切片 |
| `scribe` | `scribe_v3` | `ELEVENLABS_API_KEY` | $0.20/小时（含 4.5 小时/月免费额度），纯英文高精度 / `--diarize` 说话人分离 |
| `gemini` | `gemini-3.5-transcribe` | `GEMINI_API_KEY` | ~$0.33/小时（可走 Google AI Ultra 额度），内置 AI/Agent 领域词表（与 `--diarize` 互斥） |

**工程细节与常用用法：**

```bash
# 1. 在线视频：先探平台字幕，有字幕直接跳过下载音频；无字幕再拉 .m4a 并转写，成功后自动删除音频
gather fetch "https://www.youtube.com/watch?v=..." --asr --cleanup-audio

# 2. 强制覆盖平台字幕 / 指定英文高精度 + 说话人分离
gather fetch "https://www.youtube.com/watch?v=..." --asr scribe --force-asr --diarize

# 3. 抖音抓正文 + 热门评论 + Qwen 转写
gather fetch "https://www.douyin.com/video/..." --include comments --asr qwen --cleanup-audio

# 4. 本地音视频文件转写（网络抖动导致 fetch 内 ASR 失败时，音频会保留，可直接重跑）
gather transcribe "data/gather/audio/2026-12-07/BV1xxxx.m4a" --asr qwen --cleanup-audio

# 5. 定期清理音频缓存（先预览再删除；--days 0 可清全部）
gather prune --days 7 --scope audio --dry-run
gather prune --days 7 --scope audio
```

- **静音处切片**：长音频超过单段上限（`qwen` 默认 240s）时，会先用 `ffmpeg silencedetect` 查找停顿中点并通过 `-segment_times` 切分，避免把词语从中间劈断；若未检测到合适静音段或探测失败，自动回退固定时长切片。
- **失败保留音频 & 显式报错**：`--cleanup-audio` 仅在 ASR 成功（`ok` / `no_speech`）后删除 `data/gather/audio/` 下的 `.m4a`，并在 Markdown 中标记 `- Audio: (cleaned: <文件名>)`；瞬时 TLS/网络抖动及 429/5xx 最多尝试 3 次；若仍失败则外层返回 `"ok": false`（`error.code: "ASR_FAILED"`），同时保留正文 Markdown 与原音频以便用 `gather transcribe` 重试。
- **独立转写保护**：`gather transcribe --cleanup-audio` 只会删除位于 `data/gather/audio/` 目录内的缓存文件，遇到外部路径会跳过删除并写入 `warnings`。
- **费用与视频处理方式回执**：YouTube / B站 / 抖音和带视频的 X 帖子，每次 `fetch` 都会在 JSON、`runs.jsonl` 和 Markdown 写入 `media_mode`（`直看视频` / `先文后画` / `仅看原生字幕` / `仅看ASR转写` / `仅看元数据` + 时长/体积或片段/原因）；小红书的返回里没有类型字段，未加 `--asr` / `--video` 时不标注（加 `--images` 会提醒笔记里有视频），由 Agent 说明；`gather review --days 14 --format md` 会附带 `## By Mode & Fidelity`、`## High-Failure Domains`、`## Video Processing Modes`、`## Suggested routing.toml Changes` 与 `## ASR Summary`。
- **自动复盘提醒**：累计新增达到 `[review].remind_every_runs`（默认 50 次）或单渠道连续失败/降级达到 `remind_consecutive_issues`（默认 3 次）时，stdout JSON 会附带 `review_suggested` 提醒字段，Agent 收尾时自己跑一次复盘并最多汇报 3 条；执行一次 `gather review` 后自动清零（加 `--no-mark` 仅查看不清零）。

### 4. 常见问题与可选组件

- **`opencli` 超时与 `SESSION_BUSY`**：`x` / `xiaohongshu` 通过 `OPENCLI_SITE_SLOTS` 串行复用浏览器槽位。若单次请求超时，`gather` 会先向子进程组发送 `SIGTERM` 再 `SIGKILL` 清理残留进程，并在错误 JSON 中返回 `hint` 与 `retry_after_sec`（约 45s，对应 OpenCLI 守护进程租约 TTL）。若后续请求仍报 `SESSION_BUSY`，可先等待 ~45s 重试，或在确认无其他并发抓取时执行 `opencli daemon status` / `opencli daemon restart`（注意会重启全部站点会话）。
- **`opencli` 请固定用 2.1.0**：`npm install -g @jackwener/opencli@2.1.0 && opencli daemon restart`。2026-12-29 实测：2.0.3 的小红书搜索经常失败；2.2.0 只要结果里夹着一条它不认识的内容（如广告），就让整次 X / B站搜索失败。升降级会删掉下面的抖音评论扩展，装完要重新复制。
- **小红书搜索每次都用全新标签页**：`opencli` 不会重新加载网址没变的标签页，页面一旦没加载完整，之后的搜索会一直失败；笔记与评论仍复用同一标签页，因为实测换成新标签页时，有的笔记只取到一半评论，而且没有提示。
- **抖音评论扩展**：OpenCLI 2.1.0 官方未内置 `douyin comments`，本仓库提供了只读扩展 [tools/gather/opencli_extras/douyin/comments.js](../tools/gather/opencli_extras/douyin/comments.js) 并已同步至 `~/.opencli/clis/douyin/comments.js`（不遮蔽官方 `detail`/`search`）。换机或重装后执行 `mkdir -p ~/.opencli/clis/douyin && cp tools/gather/opencli_extras/douyin/comments.js ~/.opencli/clis/douyin/comments.js` 即可恢复。
- **可选安装 `bsk`（`Tencent/BrowserSkill`）**：已安装时可通过 `gather fetch "<url>" --via bsk` 调用 `bsk open --no-focus` 抓取渲染后的页面快照（抓取完成后自动 `bsk close` 释放标签页；遇登录/验证码则保留会话供人工处理）：
  ```bash
  curl -fsSL https://raw.githubusercontent.com/Tencent/BrowserSkill/main/install.sh | sh
  ```
  同时在 Chrome 安装 [BrowserSkill 扩展](https://chromewebstore.google.com/detail/hhcmgoofomhgciiibhipgmgkgnoenaoi)（仓库：<https://github.com/Tencent/BrowserSkill>）。**不要**执行 `bsk install-skill`，以免新增全局 Skill 与 `info-gather` 抢触发。

---

## 四、如何安全迭代路由策略（软策略闭环）

所有渠道路由顺序、限流间隔和研究预设都声明在配置文件 [tools/gather/routing.toml](../tools/gather/routing.toml) 里，**调策略不用改 Python 代码**：

1. **自动留痕**：每次 `gather` 运行都会把结果、耗时、报错写入 `data/gather/runs.jsonl`。
2. **随手反馈**：如果觉得某个渠道质量差、延迟高或频繁被拦，自己跑或让 Agent 跑 `gather feedback ...` 记一笔。
3. **定期复盘 + 人类确认修改**：
   对 Agent 说：
   > 「帮我 review 一下最近两周的 `gather` 运行情况，看看 `routing.toml` 有没有需要调整的」
   Agent 会执行 `gather review --days 14 --format md`，结合真实成功率和反馈，向你展示一份**具体的 `routing.toml` 修改 diff 建议**（比如调整某站点 `fetch_chain` 顺序、新增 `[domain_overrides]` 针对性规则、微调限流冷却时间）。**只有经过你的明确确认后，Agent 才会把改动写入 `routing.toml`**。

---

## 五、1 行命令无损回滚旧 Skill

为避免旧的全局抓取 Skill（`scrapling-official`、`web-access`）与 `info-gather` 抢触发，我们做了**无损归档**（未删除任何文件）。原有的本地工具（`~/tools/MediaCrawler`、`~/tools/twscrape`、`~/tools/xiaohongshu-mcp`、`~/tools/yt_cookies.txt`、`~/tools/bili_cookies.txt`）也完全保持原样。

如果你以后想恢复旧 Skill，只需复制对应的一行命令执行：

- **恢复 `scrapling-official`（同时恢复给 Claude Code 与 Antigravity `agy`）：**
  ```bash
  mv ~/info-gather/skills/info-gather/references/scrapling-official ~/.claude/skills/scrapling-official
  ```

- **恢复 `web-access`（恢复给 Codex）：**
  ```bash
  mv ~/.codex/skills-disabled/web-access ~/.codex/skills/web-access
  ```

- **（可选）如果你也想一并移除 `info-gather` 全局软链接：**
  ```bash
  rm ~/.claude/skills/info-gather ~/.codex/skills/info-gather
  ```
