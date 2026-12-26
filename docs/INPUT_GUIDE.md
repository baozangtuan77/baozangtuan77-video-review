# 片源接入与多版本输入指南

本指南说明如何把剪映、Premiere Pro、Remotion、FFmpeg 或本地文件夹中的成片与字幕送进逐帧审片台，并保持版本对照与口播联动完整可用。

---

## 方式一：对话框一键送审（推荐，零拷贝）

不需要手工搬运视频文件，也不需要提前建目录。直接运行 `register` 命令，审片台会默认使用 `~/.video-review/workspace` 作为工作区，自动登记视频、拉起后台服务并直达对应项目页：

```bash
python3 -m video_review register \
  --video /path/to/exports/cut_v1.mp4 \
  --project ep01-intro \
  --title "第 1 集开场" \
  --srt /path/to/exports/cut_v1.srt \
  --open
```

- **默认零拷贝安全引用**：视频在工作区外部时，默认不复制几百 MB 原片，而是将真实规范路径写入 `<项目>/.review/source_map.json`。服务端流式播放白名单仅放行登记过的常规视频文件，仍保留 `O_NOFOLLOW` 防符号链接穿越。
- **需要独立归档副本时**：追加 `--copy`，会将视频原子复制到项目目录内。
- **自定义工作区位置**：传 `--dir /path/to/workspace`，或设置环境变量 `export VIDEO_REVIEW_DIR=/path/to/workspace`。
- **仅登记不启服务**：追加 `--no-server`。

---

## 方式二：剪映 / Premiere Pro / Remotion / FFmpeg 导出与版本命名

无论使用传统非编软件还是代码化渲染工具，只要遵守**「同项目递增版本号、不覆盖旧版」**，就能完整使用 `C` 键同帧双屏对照与右栏「核销」Tab。

### 推荐版本命名

| 轮次 | 建议文件名 | 说明 |
|---|---|---|
| 初剪 | `cut_v1.mp4` | 首轮送审母片 |
| 一修 | `cut_v2.mp4` | 按返修单改完后导出新版，**保留 `cut_v1.mp4`** |
| 二修 | `cut_v3.mp4` | 核销未到位项后导出，新版自动排在列表首位 |

> 为什么不要覆盖旧版：覆盖同名文件会导致上一轮批注找不到历史对照画面，也会破坏 `C` 键双屏核验。

### 支持的目录结构

审片台同时兼容两种本地目录结构：

1. **多项目根目录**（适合长期剪辑工作区）：
   ```text
   workspace/
   ├── ep01-intro/
   │   ├── cut_v1.mp4
   │   ├── cut_v2.mp4
   │   └── script.md
   └── ep02-case/
       ├── cut_v1.mp4
       └── script.md
   ```
2. **单文件夹模式**（适合临时审一条片子）：
   ```text
   my-clip/
   ├── cut_v1.mp4
   ├── cut_v2.mp4
   └── script.md
   ```

使用 `register` 追加新版本时，只要传入同一个 `--project <slug>`，新旧两个版本会自动归在同一项目下：

```bash
# 第一版
python3 -m video_review register --video /path/to/cut_v1.mp4 --project ep01-intro --open

# 返修后第二版（同一 project，保留 v1 供按 C 双屏核销）
python3 -m video_review register --video /path/to/cut_v2.mp4 --project ep01-intro --open
```

---

## 方式三：一键把 `.srt` 字幕转成右栏口播表（`srt2script`）

剪映、Premiere Pro、Whisper 或语音转写工具导出的 `.srt` 字幕，可以直接转成审片台右栏「口播」Tab 原生识别的时间码分镜表，审片时点击任意一句话就能立刻跳帧：

```bash
# 1. 直接输出到指定项目的 script.md
python3 -m video_review srt2script /path/to/subtitle.srt \
  --output /path/to/project/script.md \
  --merge-gap 0.6

# 2. 或直接打印到终端预览
python3 -m video_review srt2script /path/to/subtitle.srt
```

参数说明：

- `--merge-gap`（默认 `0.6` 秒）：相邻两句字幕间隔小于等于该阈值时自动合并为一段，减少零碎短行；设为 `0` 可逐句保留不合并。
- `--title`：指定生成 Markdown 顶部的一级标题（默认取字幕文件名）。
- 自动兼容 UTF-8 BOM、Windows CRLF 换行、多行字幕、HTML 标签（如 `<i>` / `<font>`）与 ASS 样式标记清理。

转换结果示例（包含审片台原生识别的 `## 画面与转场` 表格）：

```markdown
# 第 1 集开场

> 由字幕文件 `subtitle.srt` 自动转换生成（共 2 段）；在审片台右栏「口播」Tab 点击任意时间码可直接跳帧。

## 画面与转场

| 镜号 | 时间 | 画面与字幕要点 | 口播原文 |
|---|---|---|---|
| S01 | 00:00.0-00:03.2 | 字幕导入（2 句） | 先看开场三秒 主标题不要压住顶部状态栏 |
| S02 | 00:04.5-00:07.8 | 字幕导入 | 底部主字幕统一抬高到安全线以上 |
```

如果使用 `register` 送审，直接带上 `--srt /path/to/subtitle.srt`，会自动完成上述转换并写入对应项目的 `script.md`。

---

想从成片回到脚本，重新安排开头和卖点？到[宝藏团官网](https://baozangtuan.cn/?utm_source=github&utm_medium=opensource&utm_campaign=video-review&utm_content=input-guide)试用柒灵 AI，或了解博主线下实战课。
