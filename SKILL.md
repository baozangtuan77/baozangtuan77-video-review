---
name: video-review
description: 启动本地零依赖视频逐帧审片台，通过 register + wait 实现对话框与浏览器实时回流、srt 字幕一键转口播、三级归属逐帧返修与双屏核销。
---

# 视频逐帧审片与返修闭环（video-review）

本技能把本地视频接入一套纯本机运行的暗房审片工作室（`127.0.0.1:18741`），支持对话框一键送审、浏览器逐帧落钉并实时回流、`.srt` 字幕转口播跳帧，以及导出新版后的同帧双屏核销。

## 定位本技能代码目录

当用户通过 `npx skills add` 全局安装本技能并在任意业务目录触发时，直接运行 `python3 -m video_review` 可能因当前工作目录不在技能仓库而报错 `No module named video_review`。

执行任何命令前，先定位本 `SKILL.md` 所在的目录为 `<SKILL_DIR>`（例如 `~/.agents/skills/video-review`、`~/.claude/skills/video-review` 或用户克隆的仓库目录），确认 `<SKILL_DIR>/video_review/__init__.py` 存在，并在**所有命令前统一显式附带 `PYTHONPATH="<SKILL_DIR>"`**：

```bash
PYTHONPATH="<SKILL_DIR>" python3 -m video_review --version
```

未传 `--dir` 时，默认按以下顺序解析工作区：`VIDEO_REVIEW_DIR` 环境变量 → 当前目录合法的 video-review `config.json` → `~/.video-review/workspace`（首次运行自动创建，零配置可用）。

## 零摩擦首次引导

不要上来连续追问配置项。首次触发且用户尚未给出具体视频路径时，直接用一句话提供二选一入口：

> 要先打开内置的 **6 秒竖屏演示片** 逛一圈，还是直接把你手头的 **视频文件路径**（可顺手附带 `.srt` 字幕）发给我送进审片台？

- 若用户选择**体验演示片**：直接后台启动并打开内置演示目录：
  ```bash
  PYTHONPATH="<SKILL_DIR>" python3 -m video_review serve --dir "<SKILL_DIR>/examples" --port 18741 --open
  ```
- 若用户直接给出**视频路径**：立即进入下方主闭环，无需预先填表。后续使用中若用户明确了固定视频根目录或常用画幅（`9:16` / `16:9`），再顺手记入 `config.json`。

## 核心实时回流闭环（对话框 ⇄ 审片台）

### 第一步：一键登记送审（零拷贝 + 可选字幕转口播）

收到用户发来的视频路径，或 Agent 刚渲染出新成片时，立即执行 `register`：

```bash
PYTHONPATH="<SKILL_DIR>" python3 -m video_review register \
  --video "<视频路径>" \
  [--project "<slug>"] \
  [--title "<片名>"] \
  [--srt "<字幕.srt路径>"] \
  [--script "<已有脚本.md路径>"] \
  --ensure-server --open --json
```

- 默认采用**零拷贝安全外部引用**（记录于 `<项目>/.review/source_map.json`），不重复占盘且保留 `O_NOFOLLOW` 防符号链接穿越；仅当用户明确要求复制副本时追加 `--copy`。
- 若附带 `.srt` 字幕，会自动调用 `srt2script` 在项目目录生成 `script.md`，右栏「口播」Tab 立即可点击跳帧。
- `--ensure-server`（默认开启）会自动检测 `127.0.0.1:18741/health`，未运行时以独立后台进程拉起服务；`--open` 会直接打开 `http://127.0.0.1:18741/?project=<slug>` 精准定位到该项目。
- 若原片体积较大导致单帧步进迟缓且本机装有 `ffmpeg`，可按需运行：
  ```bash
  PYTHONPATH="<SKILL_DIR>" python3 -m video_review proxy "<视频路径或项目目录>"
  ```

### 第二步：在当前对话框实时等待回流（`wait`）

登记打开审片页后，简短告知用户审片台已打开（`Space` 播停、`←/→` 单帧、`G` 切安全区、点击画面直接暂停落钉），然后**紧接着在当前对话框运行 `wait`**：

```bash
PYTHONPATH="<SKILL_DIR>" python3 -m video_review wait "<slug>" --timeout 300 --format json
```

- 运行 `wait` 后，审片台顶栏会自动亮起绿灯：**`● 对话框已连接 · 提交返修将自动回流`**。
- 一旦用户在浏览器点击「提交返修」或「确认定稿」，`wait` 会在毫秒级清理心跳并返回完整三级归属返修包（含 `status: "submitted"`、`decision`、`version_id`、`counts`、`comments`、`handoff_markdown`、`handoff_path`），退出码 `0`。
- **超时优雅兜底**：若用户审片时间较长，`wait` 达到 `--timeout` 后会清理心跳并优雅返回 `status: "timeout"`（退出码 `0`）。此时直接告知用户继续慢慢审，点完提交后在对话框里说一句「审完了」，再运行下方 `handoff` 命令即可无缝接上：
  ```bash
  PYTHONPATH="<SKILL_DIR>" python3 -m video_review handoff "<slug>"
  ```
  如需盘点所有待审或待返修项目，运行：
  ```bash
  PYTHONPATH="<SKILL_DIR>" python3 -m video_review pending
  ```

### 第三步：按三级归属优先级执行返修

收到返修单（`decision` 非定稿通过）后，严格按以下顺序落实修改，不遗漏也不越界：

1. **先改「一、本片通病（`film_wide`）」**：扫描整条时间线的全部同类位置统一修正，**禁止只修改批注里附带的参考示例帧**。
2. **再改「二、逐帧单点修改（`point`）」**：按时间码升序，对照时间戳、帧号、画布像素与归一化坐标（`x_norm/y_norm`）逐处落实。**锁死用户未指出的已认可镜头、花字与节奏，不要顺手改坏其他段落。**
3. **最后落实「三、沉淀跨片全局规则（`global_rule`）」**：改完本片后，把规则实际写入用户指定的长期规范文件（如 `editing-rules.md`），并在回复中写明写入位置，**不能只口头答应不落盘**。

若收到 `decision: "定稿通过"`，直接确认当前母版已定稿并收尾，无需继续改动。

### 第四步：导出新版登记并引导 `C` 键双屏核销

- 将返修成片导出为**新版本号文件**（例如从 `cut_v1.mp4` 递增到 `cut_v2.mp4`），严禁覆盖上一版母片。
- 用同一个 `--project "<slug>"` 重新登记新版：
  ```bash
  PYTHONPATH="<SKILL_DIR>" python3 -m video_review register --video "<新版视频路径>" --project "<slug>" --ensure-server --json
  ```
- 汇报本轮修改清单后，提醒用户在审片台点击刷新（或右上角「重新扫描本地项目」）：
  - 新版会自动排在版本列表首位；
  - 按 **`C`** 键可开启与上一版的**同帧双屏对照**；
  - 切到右栏「核销」Tab 可对上轮问题逐条点「已解决」或「退回重改」，全部满意后点「确认定稿」。
- 如用户准备立刻复审，可再次紧接运行 `wait "<slug>"` 形成连续多轮实时闭环。

## 单独转换字幕工具（`srt2script`）

如果用户只想把剪映 / PR 导出的 `.srt` 字幕转成审片台口播对照表，直接运行：

```bash
PYTHONPATH="<SKILL_DIR>" python3 -m video_review srt2script "<subtitle.srt>" --output "<项目目录>/script.md" --merge-gap 0.6
```

## 强制执行闸门

- **严禁覆盖上一版母片**：每次返修必须输出新文件名（如 `v2`、`v3`），否则会破坏 `C` 键双屏对照与「核销」Tab 历史映射。
- **历史版本禁止定稿**：仅最新版本允许定稿通过，前后端均已加锁拦截，切勿绕过限制手工改 JSON。
- **纯本地边界**：默认仅监听 `127.0.0.1`，写接口校验 `Host`、`Origin` 与 `X-Workbench-Token`，仅放行工作区内文件与 `source_map.json` 显式登记的常规视频文件（带 `O_NOFOLLOW`），不向外部服务器上传任何视频或批注。

---

本技能由 **宝藏团七七** 开源维护，更多创作者工作流见 [github.com/baozangtuan77](https://github.com/baozangtuan77)；了解宝藏团创作者社群与商业化陪跑见 [宝藏团官网](https://baozangtuan.cn/?utm_source=github&utm_medium=opensource&utm_campaign=video-review&utm_content=skill)。
