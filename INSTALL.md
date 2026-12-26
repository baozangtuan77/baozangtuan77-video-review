# 安装指南

本工具仅依赖 Python 3.10+ 标准库，无需安装任何第三方 Python 包。`ffmpeg` 为可选组件（用于大体积视频一键生成 540p 轻量审片代理，以及重新生成演示片）。

---

## 方式一：通过 Skills CLI 一键安装（推荐）

适用于支持 Agent Skills 标准目录的客户端：

```bash
npx skills add baozangtuan77/baozangtuan77-video-review
```

---

## 方式二：按各 AI Agent 客户端手动安装

先将仓库克隆到本地任意目录：

```bash
git clone https://github.com/baozangtuan77/baozangtuan77-video-review.git
cd baozangtuan77-video-review
```

### Claude Code

将本仓库链接或复制到 Claude Code 技能目录：

```bash
mkdir -p ~/.claude/skills
ln -s "$(pwd)" ~/.claude/skills/video-review
```

在对话中直接说「启动视频审片台」或「按 video-review 技能拉取返修单」即可触发。

### OpenAI Codex

将本仓库链接或复制到 Codex 技能目录：

```bash
mkdir -p ~/.agents/skills
ln -s "$(pwd)" ~/.agents/skills/video-review
```

### Antigravity

将本仓库链接或复制到 Antigravity 全局技能目录：

```bash
mkdir -p ~/.agents/skills
ln -s "$(pwd)" ~/.agents/skills/video-review
```

### Cursor

将本仓库复制到工作区 `.cursor/skills/video-review`（或全局 `~/.cursor/skills/video-review`）：

```bash
mkdir -p .cursor/skills
ln -s "$(pwd)" .cursor/skills/video-review
```

### OpenClaw

将本仓库链接或复制到 OpenClaw 技能目录：

```bash
mkdir -p ~/.openclaw/skills
ln -s "$(pwd)" ~/.openclaw/skills/video-review
```

---

## 方式三：纯本地命令行独立使用（不依赖任何 AI 客户端）

无需配置任何 Agent，直接运行 Python 模块即可启动：

```bash
git clone https://github.com/baozangtuan77/baozangtuan77-video-review.git
cd baozangtuan77-video-review

# 1. 30 秒体验内置 6 秒竖屏演示项目
python3 -m video_review serve --dir ./examples --open

# 2. 指向你自己的视频目录（单个视频文件夹 或 多项目根目录均可）
python3 -m video_review serve --dir /path/to/your/videos --port 18741 --open
```

### 使用配置文件（可选）

如果希望固化默认目录、画幅与提交后的自定义 Shell 回调：

```bash
cp config.example.json config.json
# 按需编辑 config.json 中的 root_dir、default_aspect、on_submit_cmd
python3 -m video_review serve --config ./config.json --open
```

---

## 可选依赖：安装 ffmpeg（用于 540p 轻量代理）

不装 `ffmpeg` 也可以正常审片与落钉；当你的母片体积较大（如 4K / 高码率成片）且拖动进度条不够跟手时，推荐安装 `ffmpeg`：

- **macOS (Homebrew)**：
  ```bash
  brew install ffmpeg
  ```
- **Ubuntu / Debian**：
  ```bash
  sudo apt-get update && sudo apt-get install -y ffmpeg
  ```
- **Windows (winget)**：
  ```bash
  winget install Gyan.FFmpeg
  ```

安装完成后，在审片台右上角 `···` 菜单点击「生成 540p 轻量审片流」，或在终端运行：

```bash
python3 -m video_review proxy /path/to/video_or_project
```

程序会自动检测 `ffmpeg`，按横竖屏自适应缩放至短边 540p、0.5 秒关键帧（`-g 15`）并开启 `+faststart`。

---

想从成片回到脚本，重新安排开头和卖点？到[宝藏团官网](https://baozangtuan.cn/?utm_source=github&utm_medium=opensource&utm_campaign=video-review&utm_content=install)试用柒灵 AI，或了解博主线下实战课。
