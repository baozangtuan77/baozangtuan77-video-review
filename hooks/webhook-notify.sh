#!/usr/bin/env bash
# video-review 提交后发送通用 Webhook 通知给剪辑师或群机器人（L3 协作通知模板）
#
# 配置方式（在 config.json 中设置 on_submit_cmd）：
#   "on_submit_cmd": "WEBHOOK_URL='https://example.com/webhook' /path/to/baozangtuan77-video-review/hooks/webhook-notify.sh"
#
# 可选环境变量：
#   WEBHOOK_URL     - 必填，目标 Webhook URL（支持群机器人或自定义接收端）
#   WEBHOOK_FORMAT  - 可选：generic（默认）| feishu | slack
set -euo pipefail

if [[ -z "${WEBHOOK_URL:-}" ]]; then
  echo "[video-review] 未设置 WEBHOOK_URL，跳过 Webhook 通知。" >&2
  exit 1
fi

if ! command -v curl >/dev/null 2>&1; then
  echo "[video-review] 未检测到 curl，无法发送 Webhook。" >&2
  exit 1
fi

PAYLOAD="$(python3 - <<'PY'
import json
import os
from pathlib import Path

slug = os.environ.get('VIDEO_REVIEW_SLUG', '')
title = os.environ.get('VIDEO_REVIEW_TITLE', slug)
decision = os.environ.get('VIDEO_REVIEW_DECISION', '需修改')
ver_label = os.environ.get('VIDEO_REVIEW_VERSION_LABEL', '')
handoff_path = os.environ.get('VIDEO_REVIEW_HANDOFF_PATH', '')
fmt = (os.environ.get('WEBHOOK_FORMAT') or 'generic').strip().lower()

excerpt = ''
if handoff_path:
    p = Path(handoff_path)
    if p.is_file() and not p.is_symlink():
        excerpt = p.read_text(encoding='utf-8', errors='ignore').strip()[:1800]

summary = f"[审片通知] 《{title}》({slug}) · {decision}\n版本：{ver_label}\n返修单：{handoff_path}"
if excerpt:
    summary = f"{summary}\n\n{excerpt}"

if fmt == 'feishu':
    body = {'msg_type': 'text', 'content': {'text': summary}}
elif fmt == 'slack':
    body = {'text': summary}
else:
    body = {
        'event': 'video_review.submitted',
        'slug': slug,
        'title': title,
        'decision': decision,
        'version_label': ver_label,
        'handoff_path': handoff_path,
        'text': summary,
    }

print(json.dumps(body, ensure_ascii=False))
PY
)"

curl -fsS -m 10 \
  -H 'Content-Type: application/json; charset=utf-8' \
  -d "$PAYLOAD" \
  "$WEBHOOK_URL" >/dev/null

echo "[video-review] 已发送 Webhook 通知：${VIDEO_REVIEW_SLUG:-unknown} (${VIDEO_REVIEW_DECISION:-})"
