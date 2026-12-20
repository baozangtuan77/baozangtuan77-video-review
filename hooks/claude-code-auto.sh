#!/usr/bin/env bash
# video-review 提交后自动唤起 Claude Code 执行返修（L3 后台无人值守模板）
#
# 配置方式（在 config.json 中设置 on_submit_cmd）：
#   "on_submit_cmd": "/path/to/baozangtuan77-video-review/hooks/claude-code-auto.sh"
#
# 可选环境变量：
#   CLAUDE_SESSION_ID  - 指定已有会话 ID 时，改用 `claude --resume "$CLAUDE_SESSION_ID" -p` 续跑原对话
#   VIDEO_REVIEW_SYNC  - 设为 1 时同步等待执行完成（默认后台异步启动，避免阻塞浏览器提交与 30s 钩子超时）
set -euo pipefail

SLUG="${VIDEO_REVIEW_SLUG:-}"
TITLE="${VIDEO_REVIEW_TITLE:-$SLUG}"
DECISION="${VIDEO_REVIEW_DECISION:-需修改}"
HANDOFF_PATH="${VIDEO_REVIEW_HANDOFF_PATH:-}"
PROJECT_DIR="${VIDEO_REVIEW_PROJECT_DIR:-}"

case "$DECISION" in
  定稿通过|通过|approved|approve|APPROVED|APPROVE)
    echo "[video-review] 项目 ${SLUG} 已定稿通过，无需触发返修。"
    exit 0
    ;;
esac

if [[ -z "$HANDOFF_PATH" || ! -f "$HANDOFF_PATH" ]]; then
  echo "[video-review] 未找到返修单文件: ${HANDOFF_PATH}" >&2
  exit 1
fi

if ! command -v claude >/dev/null 2>&1; then
  echo "[video-review] 未检测到 claude CLI，请先安装 Claude Code。" >&2
  exit 1
fi

PROMPT="请读取审片返修单并按三级优先级落实修改：
- 项目标识：${SLUG}（${TITLE}）
- 项目目录：${PROJECT_DIR}
- 返修单路径：${HANDOFF_PATH}

执行要求：
1. 先改「一、本片通病」：扫描全片全部同类位置统一修正，禁止只改示例帧。
2. 再改「二、逐帧单点修改」：按时间码、帧号与坐标逐处落实，锁死未指出的镜头。
3. 最后改「三、沉淀跨片全局规则」：实际写入对应规范文件并说明写入位置。
4. 导出新版本号视频（严禁覆盖上一版母片），保留旧版供审片台双屏核销。"

LOG_DIR="${HOME}/.cache/video-review/hooks"
mkdir -p "$LOG_DIR"
LOG_FILE="${LOG_DIR}/claude-${SLUG:-project}.log"

run_claude() {
  if [[ -n "${CLAUDE_SESSION_ID:-}" ]]; then
    claude --resume "$CLAUDE_SESSION_ID" -p "$PROMPT"
  else
    claude -p "$PROMPT"
  fi
}

if [[ "${VIDEO_REVIEW_SYNC:-0}" == "1" ]]; then
  run_claude
else
  nohup bash -c '
    if [[ -n "${CLAUDE_SESSION_ID:-}" ]]; then
      exec claude --resume "$CLAUDE_SESSION_ID" -p "$1"
    else
      exec claude -p "$1"
    fi
  ' _ "$PROMPT" >>"$LOG_FILE" 2>&1 </dev/null &
  echo "[video-review] 已在后台唤起 Claude Code 处理 ${SLUG}（日志：${LOG_FILE}）"
fi
