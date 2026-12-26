# 视频逐帧审片台 · 宝藏团七七

一个本地优先、零第三方依赖、可与 AI Agent 对话框实时回流的暗房逐帧视频审片工具。

不需要上传视频到云端，不需要付费订阅。只要本机有 Python 3，就能在浏览器里完成逐帧步进、画面点击落钉、安全区核验、双屏版本对照、三级归属分类，并在点击「提交返修」的瞬间直接回流到当前 AI 对话框或生成标准返修单交给剪辑师。

想从成片回到脚本，重新安排开头和卖点？到[宝藏团官网](https://baozangtuan.cn/?utm_source=github&utm_medium=opensource&utm_campaign=video-review&utm_content=readme)试用柒灵 AI，或了解博主线下实战课。

---

## 装完后直接对 Claude / Codex 说这 3 句话

通过 `npx skills add baozangtuan77/baozangtuan77-video-review` 安装后，无需手工配目录，直接在对话里说：

1. **先看演示**：`「帮我打开审片台的 6 秒演示片逛一圈」`
2. **一键送审**：`「把这个视频 /path/to/cut_v1.mp4 和字幕 sub.srt 送进审片台，等我打点」`
3. **离线续接**：`「我审完了，拉取返修单按通病和单点帮我改」`

---

## 解决什么问题

日常剪辑返修（无论配合剪辑师还是 AI 自动化剪辑流），最耗时的通常不是剪本身，而是“说不清改哪里”：

- 聊天软件里发截图加文字，时间码对不上、画面坐标说不清，改完一轮还是有遗漏。
- 单个镜头的小问题、整条片的通病、以后所有片都要遵守的规则混在一起，导致同类问题反复出现。
- 剪映 / PR 导出的 `.srt` 字幕没法跟审片播放器联动，找台词位置全靠硬拖进度条。
- 导出新版后，很难把上一轮提过的 10 条意见逐条同帧对照核销。

这个工具把整套审片与返修闭环收敛到一个纯本地暗房工作台，所有批注以可读的 JSON 与 Markdown 保存在项目 `.review/` 下。

---

## 三档协作联动（按需选用）

| 档位 | 适用场景 | 怎么用 |
|---|---|---|
| **L1 · 复制返修包** | 对接人工剪辑师，或任意网页版 AI | 浏览器点「提交返修」，自动写入 `.review/latest-handoff.md`，点「复制返修包」直接发送。 |
| **L2 · 对话框实时回流（推荐）** | Claude Code / Codex / Antigravity / Cursor | 用 `register` 一键送审并紧接运行 `wait <slug>`；审片台顶栏亮起绿灯 **`● 对话框已连接 · 提交返修将自动回流`**，点提交瞬间回传当前对话。超时后在对话里说「审完了」，用 `handoff <slug>` 无缝接上。 |
| **L3 · 后台自动续跑与通知** | 无人值守自动返修 / 群机器人通知 | 在 `config.json` 配置 `on_submit_cmd`，接入 [hooks/](hooks/) 目录预置的 `claude-code-auto.sh`、`codex-auto.sh` 或 `webhook-notify.sh`。 |

---

## 核心亮点

- **零配置工作区与一键送审（`register`）**：默认自动使用 `~/.video-review/workspace`（也可通过 `--dir`、`VIDEO_REVIEW_DIR` 或 `config.json` 指定）。外部视频默认走**零拷贝安全引用**（写入 `.review/source_map.json`，不重复占盘且保留 `O_NOFOLLOW` 边界），支持自动拉起后台服务并直达 `/?project=<slug>`。
- **对话框实时连接感知（`wait` + `/api/agent-status`）**：Agent 等待时顶栏显示绿色呼吸灯胶囊；首次打开附带轻量 3 步新手引导条与顶栏 `?` 帮助抽屉。
- **字幕一键转口播对照表（`srt2script`）**：纯标准库解析 `.srt`（兼容 UTF-8 BOM、CRLF、多行字幕与 HTML/ASS 标签清理），1 秒生成右栏「口播」Tab 原生可点击跳帧的 Markdown 分镜表。
- **暗房工作室双栏界面**：默认深色中性灰暗房（支持一键切换浅色日间），`100dvh` 锁定视口，移动端自动切为上画面、下批注流布局。
- **精准逐帧与画面落钉**：支持 `Space` 播停、`←/→` 单帧步进、`Shift+←/→` 步进 1 秒、多档倍速；点击画面自动暂停并落钉，同时记录归一化坐标（`0..1`）与实际像素坐标，横竖屏自适应不偏移。
- **三档安全区标尺（`G`）与同帧双屏对照（`C`）**：内置 `9:16 竖屏`、`16:9 横屏` 与 `关闭` 三档安全区标尺；同项目多版本时一键双屏对照，偏差超过 `0.14s` 自动对齐。
- **三级归属返修与上轮核销**：每条批注区分「单点（`point`）」「全片通病（`film_wide`）」「全局规则（`global_rule`）」；导出新版后在右栏「核销」Tab 逐条点「已解决」或「退回重改」。
- **纯标准库 + 安全边界**：后端零第三方 Python 包，支持 RFC 9110 单区间 HTTP 206 流式播放、符号链接防穿越、`Host`/`Origin`/`X-Workbench-Token` 校验与文件锁原子写入。

---

## 30 秒快速体验

仓库内置 6 秒无版权竖屏演示项目（含 `demo_v1.mp4`、`demo_v2.mp4` 与 `script.md`，总计不到 100KB），克隆后即可直接启动：

```bash
git clone https://github.com/baozangtuan77/baozangtuan77-video-review.git
cd baozangtuan77-video-review
python3 -m video_review serve --dir ./examples --open
```

打开 `http://127.0.0.1:18741` 后可以马上尝试：

1. 按 `G` 键开启 `9:16` 安全区标尺，观察 `demo_v1` 与 `demo_v2` 底部字幕盒位置差异。
2. 按 `C` 键开启同帧双屏对照，再按 `←/→` 逐帧查看两版变化。
3. 点击画面任意位置暂停落钉，选择「单点 / 全片通病 / 全局规则」，按 `⌘↵`（Windows 为 `Ctrl+Enter`）记入并点击「提交返修」。
4. 随时也可重新生成演示视频（需本机安装 `ffmpeg`）：
   ```bash
   python3 -m video_review demo
   ```

---

## 常用命令行与片源接入

完整的剪映 / PR / Remotion / FFmpeg 导出命名与多版本接入说明见 [docs/INPUT_GUIDE.md](docs/INPUT_GUIDE.md)。

```bash
# 1. 一键送审本地视频（可选附带 .srt 字幕，零拷贝登记 + 自动启服务 + 浏览器直达）
python3 -m video_review register \
  --video /path/to/cut_v1.mp4 \
  --project ep01-intro \
  --srt /path/to/cut_v1.srt \
  --open

# 2. 在 AI 对话框或终端实时等待审片提交并输出结构化返修包
python3 -m video_review wait ep01-intro --timeout 300 --format json

# 3. 单独把 .srt 字幕转为审片台口播对照表
python3 -m video_review srt2script /path/to/sub.srt --output /path/to/project/script.md --merge-gap 0.6

# 4. 盘点所有待审 / 待返修项目，或离线拉取最新返修单
python3 -m video_review pending
python3 -m video_review handoff ep01-intro
```

---

## 安装方式

详细步骤见 [INSTALL.md](INSTALL.md)。

- **Skills CLI 一键安装**：
  ```bash
  npx skills add baozangtuan77/baozangtuan77-video-review
  ```
- **多 Agent 客户端接入**：仓库根目录提供标准 [SKILL.md](SKILL.md)，支持 **Claude Code**、**Codex**、**Antigravity**、**Cursor**、**OpenClaw**。
- **纯本地 Python 使用**：无需任何 AI 客户端，直接运行 `python3 -m video_review serve --open`（默认自动使用 `~/.video-review/workspace`，或通过 `--dir` 指定目录）。

---

## 可选：ffmpeg 540p 轻量审片代理

未安装 `ffmpeg` 时，审片台可直接流畅播放本地原画视频，所有核心功能均不受影响。

高码率母片安装 `ffmpeg` 后可在页面右上角 `···` 菜单点击「生成 540p 轻量审片流」，或执行：

```bash
python3 -m video_review proxy /path/to/video_or_project
```

- 自动按横竖屏将短边缩放到 540p，按 0.5 秒关键帧（`-g 15`）与 `+faststart` 封装，单帧步进更跟手。
- 代理统一存放在 `<项目>/.review_proxies/` 下，默认滚动保留最近 3 版，版本 ID 始终锚定母片，不丢失已有批注。

---

## 后台钩子模板（L3 异步兜底）

仓库 [hooks/](hooks/) 目录内置 3 个开箱即用的可执行脚本模板，可在 `config.json` 的 `on_submit_cmd` 中按需启用：

- [hooks/claude-code-auto.sh](hooks/claude-code-auto.sh)：提交后后台唤起 `claude -p`（配置 `CLAUDE_SESSION_ID` 时使用 `claude --resume` 续跑原会话）。
- [hooks/codex-auto.sh](hooks/codex-auto.sh)：提交后后台唤起 `codex exec`（配置 `CODEX_SESSION_ID` 时使用 `codex exec resume`）。
- [hooks/webhook-notify.sh](hooks/webhook-notify.sh)：将审片结论与返修摘要通过 `WEBHOOK_URL` 推送给剪辑师或群机器人（支持 `WEBHOOK_FORMAT=generic|feishu|slack`）。

---

## 常用快捷键

| 快捷键 | 功能 |
|---|---|
| `Space` | 播放 / 暂停 |
| `←` / `→` | 后退 / 前进 1 帧 |
| `Shift + ←` / `Shift + →` | 后退 / 前进 1 秒 |
| `G` | 循环切换安全区标尺（`9:16 竖屏` → `16:9 横屏` → `关闭`） |
| `C` | 开启 / 关闭同帧双屏版本对照 |
| `⌘ + Enter` / `Ctrl + Enter` | 在输入框中快捷记入当前批注 |
| `?` | 打开快捷键与协作说明抽屉 |
| `Esc` | 关闭当前浮层或抽屉 |

---

## 许可协议与更多开源工具

本工具采用 [MIT License](LICENSE) 开源，独立完整可用，无功能阉割。

- 更多创作者与效率工作流开源工具见主页：[github.com/baozangtuan77](https://github.com/baozangtuan77)
- 宝藏团另有付费博主社群和线下实战课，适合想和同行交流报价、练习商单改稿的母婴和家居博主。权益、价格和在招期次以官网为准。
