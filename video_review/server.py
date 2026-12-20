"""Local-first pure-stdlib HTTP server and data store for frame-accurate video review."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import fcntl
import hashlib
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
import secrets
import shutil
import stat as stat_mod
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__
from .proxy import ensure_review_proxy, has_symlink_between, probe_video_meta, resolve_ffmpeg_bin
from .srt import srt_to_script_markdown

PACKAGE_DIR = Path(__file__).resolve().parent
REPO_ROOT = PACKAGE_DIR.parent
ASSETS_DIR = REPO_ROOT / 'assets'

DEFAULT_HOST = '127.0.0.1'
DEFAULT_PORT = 18741
MAX_POST_BYTES = 2 * 1024 * 1024
WAITER_TTL_SEC = 8.0
WAITERS_FILENAME = '.review_waiters.json'
SOURCE_MAP_FILENAME = 'source_map.json'
_RESERVED_REVIEW_JSONS = {'history.json', SOURCE_MAP_FILENAME, 'meta.json'}
_VIDEO_REVIEW_CONFIG_KEYS = {
    'root_dir',
    'default_aspect',
    'default_fps',
    'proxy_short_side',
    'proxy_max_keep',
    'proxy_threshold_mb',
    'on_submit_cmd',
}

VIDEO_EXTS = {'.mp4', '.mov', '.m4v', '.webm'}
# Strictly exclude active document formats (.svg, .html, .js) from media streaming
MEDIA_STREAM_EXTS = {
    '.mp4', '.mov', '.m4v', '.webm',
    '.jpg', '.jpeg', '.png', '.webp', '.gif',
    '.mp3', '.m4a', '.wav', '.aac', '.flac',
}

_STAGE_SUBDIRS = {
    '成片', '制作中', '最终交付', '发布原件', '导出', '预览',
    'exports', 'export', 'renders', 'render', 'output', 'outputs',
    'cuts', 'preview', 'previews', 'final',
}

_EXCLUDED_DIRS = {
    '素材', '原作品取材', '工程', 'pip', '来源原片', '转写', '资料包',
    '镜头缓存', 'cache', 'clips', 'segments', 'mattes', 'overlays',
    'frames', 'temp', 'tmp', 'raw', 'footage', 'assets',
    '.git', '.svn', '.venv', 'venv', 'node_modules', '__pycache__',
    '.review', '.staging', 'staging',
}

_SCRIPT_CANDIDATE_NAMES = (
    'script.md',
    'shots.md',
    'storyboard.md',
    '正文.md',
    '分镜.md',
    '口播.md',
    '本片工作单.md',
)

_WRITE_LOCK = threading.Lock()


@dataclass
class ReviewConfig:
    root_dir: Path
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    default_aspect: str = '9:16'
    default_fps: float = 30.0
    proxy_short_side: int = 540
    proxy_max_keep: int = 3
    proxy_threshold_mb: int = 14
    on_submit_cmd: str = ''
    csrf_token: str = field(default_factory=lambda: '')


def default_workspace_dir() -> Path:
    """Return the zero-config default workspace directory (`~/.video-review/workspace`)."""
    return Path.home() / '.video-review' / 'workspace'


def _is_video_review_config(raw: Any) -> bool:
    return isinstance(raw, dict) and bool(set(raw.keys()) & _VIDEO_REVIEW_CONFIG_KEYS)


def sanitize_project_slug(raw: str) -> str:
    """Normalize a project slug into a safe single-segment directory name."""
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', '-', str(raw or '').strip())
    cleaned = re.sub(r'\s+', '-', cleaned).strip('.-_ ')
    if not cleaned or cleaned in ('.', '..'):
        return 'untitled-video'
    return cleaned[:80]


def load_config(
    *,
    config_path: str | Path | None = None,
    root_dir: str | Path | None = None,
    host: str | None = None,
    port: int | None = None,
) -> ReviewConfig:
    """Load ReviewConfig with priority: explicit --dir -> VIDEO_REVIEW_DIR -> cwd video-review config.json -> ~/.video-review/workspace."""
    raw: dict[str, Any] = {}
    cfg_base_dir = Path.cwd()
    chosen_cfg: Path | None = None
    explicit_cfg = False

    if config_path:
        chosen_cfg = Path(config_path).expanduser().resolve()
        if not chosen_cfg.is_file():
            raise FileNotFoundError(f'配置文件不存在: {chosen_cfg}')
        loaded = json.loads(chosen_cfg.read_text(encoding='utf-8'))
        if not isinstance(loaded, dict):
            raise ValueError('配置文件顶层必须为 JSON 对象')
        raw = loaded
        cfg_base_dir = chosen_cfg.parent
        explicit_cfg = True
    else:
        cwd_cfg = Path.cwd() / 'config.json'
        if cwd_cfg.is_file() and not cwd_cfg.is_symlink():
            try:
                loaded = json.loads(cwd_cfg.read_text(encoding='utf-8'))
                if _is_video_review_config(loaded):
                    raw = loaded
                    chosen_cfg = cwd_cfg
                    cfg_base_dir = cwd_cfg.parent
            except Exception:
                raw = {}

    env_dir = (os.environ.get('VIDEO_REVIEW_DIR') or '').strip()

    if root_dir is not None and str(root_dir).strip():
        resolved_root = Path(root_dir).expanduser().resolve()
    elif explicit_cfg and raw.get('root_dir'):
        r_cand = Path(str(raw['root_dir'])).expanduser()
        resolved_root = (cfg_base_dir / r_cand).resolve() if not r_cand.is_absolute() else r_cand.resolve()
    elif env_dir:
        resolved_root = Path(env_dir).expanduser().resolve()
    elif chosen_cfg is not None:
        if raw.get('root_dir'):
            r_cand = Path(str(raw['root_dir'])).expanduser()
            resolved_root = (cfg_base_dir / r_cand).resolve() if not r_cand.is_absolute() else r_cand.resolve()
        else:
            resolved_root = cfg_base_dir.resolve()
    else:
        resolved_root = default_workspace_dir().resolve()

    final_host = str(host or raw.get('host') or DEFAULT_HOST).strip() or DEFAULT_HOST
    final_port = int(port if port is not None else raw.get('port', DEFAULT_PORT))
    aspect = str(raw.get('default_aspect') or '9:16').strip()
    if aspect not in ('9:16', '16:9', 'off'):
        aspect = '9:16'

    return ReviewConfig(
        root_dir=resolved_root,
        host=final_host,
        port=final_port,
        default_aspect=aspect,
        default_fps=max(1.0, min(240.0, float(raw.get('default_fps', 30.0)))),
        proxy_short_side=max(240, min(1080, int(raw.get('proxy_short_side', 540)))),
        proxy_max_keep=max(1, min(20, int(raw.get('proxy_max_keep', 3)))),
        proxy_threshold_mb=max(0, int(raw.get('proxy_threshold_mb', 14))),
        on_submit_cmd=str(raw.get('on_submit_cmd') or '').strip(),
    )


def _load_or_create_csrf_token(explicit: str = '') -> str:
    if explicit and len(explicit) >= 16:
        return explicit
    try:
        cache_dir = Path.home() / '.cache' / 'video-review'
        cache_dir.mkdir(parents=True, exist_ok=True)
        tok_file = cache_dir / '.csrf_token'
        if tok_file.is_file() and not tok_file.is_symlink():
            existing = tok_file.read_text(encoding='utf-8').strip()
            if len(existing) >= 24:
                return existing
        tok = secrets.token_urlsafe(24)
        tok_file.write_text(tok + '\n', encoding='utf-8')
        try:
            os.chmod(tok_file, 0o600)
        except OSError:
            pass
        return tok
    except OSError:
        return secrets.token_urlsafe(24)


def _locked_json_mutate(path: Path, default_factory: Callable[[], Any], mutator: Callable[[Any], Any]) -> Any:
    """Thread + flock guarded read-modify-write via unique tempfile and atomic os.replace."""
    if path.parent.exists() and path.parent.is_symlink():
        raise ValueError(f'目标父目录不允许为符号链接: {path.parent}')
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.parent / f'.{path.name}.lock'
    with _WRITE_LOCK, lock_path.open('w', encoding='utf-8') as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        cur = default_factory()
        if path.is_file() and not path.is_symlink():
            try:
                cur = json.loads(path.read_text(encoding='utf-8'))
            except Exception:
                cur = default_factory()
        updated = mutator(cur)
        with tempfile.NamedTemporaryFile(
            'w', encoding='utf-8', dir=str(path.parent), prefix=f'.{path.name}.', suffix='.tmp', delete=False
        ) as tf:
            json.dump(updated, tf, ensure_ascii=False, indent=2)
            tf.write('\n')
            tmp_name = tf.name
        os.replace(tmp_name, path)
        return updated


def _atomic_write_text(path: Path, content: str) -> None:
    if path.parent.exists() and path.parent.is_symlink():
        raise ValueError(f'目标父目录不允许为符号链接: {path.parent}')
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.parent / f'.{path.name}.lock'
    with _WRITE_LOCK, lock_path.open('w', encoding='utf-8') as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        with tempfile.NamedTemporaryFile(
            'w', encoding='utf-8', dir=str(path.parent), prefix=f'.{path.name}.', suffix='.tmp', delete=False
        ) as tf:
            tf.write(content)
            tmp_name = tf.name
        os.replace(tmp_name, path)


def _read_json(path: Path, default: Any) -> Any:
    if not path.is_file() or path.is_symlink():
        return default
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return default


def _fmt_size(num_bytes: int) -> str:
    mb = num_bytes / (1024 * 1024)
    if mb >= 1024:
        return f'{mb / 1024:.2f} GB'
    if mb >= 1:
        return f'{mb:.1f} MB'
    return f'{max(1, round(num_bytes / 1024))} KB'


def _now_local_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec='seconds')


def _now_local_short() -> str:
    return datetime.now().astimezone().strftime('%Y-%m-%d %H:%M')


def _is_approved_decision(decision: str) -> bool:
    return str(decision or '').strip().lower() in ('定稿通过', '通过', 'approved', 'approve')


def sanitize_comment_item(raw: Any, idx: int) -> dict[str, Any] | None:
    """Validate and normalize a single review comment (schema v2.1)."""
    if not isinstance(raw, dict):
        return None
    content = str(raw.get('content') or '').strip()[:2000]
    if not content:
        return None
    scope = str(raw.get('scope') or 'point').strip()
    if scope not in ('point', 'film_wide', 'global_rule'):
        scope = 'point'
    try:
        ts = round(max(0.0, min(86400.0, float(raw.get('timestamp_sec') or 0.0))), 3)
    except (TypeError, ValueError):
        ts = 0.0
    try:
        fno = max(0, min(3_000_000, int(float(raw.get('frame_no') or 0))))
    except (TypeError, ValueError):
        fno = 0

    pin_raw = raw.get('pin')
    pin = None
    if isinstance(pin_raw, dict):
        try:
            canvas_raw = pin_raw.get('canvas')
            if isinstance(canvas_raw, (list, tuple)) and len(canvas_raw) == 2:
                cw = max(16, min(16384, int(round(float(canvas_raw[0])))))
                ch = max(16, min(16384, int(round(float(canvas_raw[1])))))
            else:
                cw, ch = 1080, 1920

            has_norm = ('x_norm' in pin_raw and 'y_norm' in pin_raw)
            has_px = ('x' in pin_raw and 'y' in pin_raw)
            if has_norm:
                xn = round(max(0.0, min(1.0, float(pin_raw['x_norm']))), 4)
                yn = round(max(0.0, min(1.0, float(pin_raw['y_norm']))), 4)
                px = max(0, min(cw, int(round(float(pin_raw['x']))) if has_px else int(round(xn * cw))))
                py = max(0, min(ch, int(round(float(pin_raw['y']))) if has_px else int(round(yn * ch))))
                pin = {'x_norm': xn, 'y_norm': yn, 'x': px, 'y': py, 'canvas': [cw, ch]}
            elif has_px:
                px = max(0, min(cw, int(round(float(pin_raw['x'])))))
                py = max(0, min(ch, int(round(float(pin_raw['y'])))))
                xn = round(px / cw, 4)
                yn = round(py / ch, 4)
                pin = {'x_norm': xn, 'y_norm': yn, 'x': px, 'y': py, 'canvas': [cw, ch]}
        except (TypeError, ValueError):
            pin = None

    cid = re.sub(r'[^A-Za-z0-9_-]', '', str(raw.get('id') or ''))[:36] or f'CMT-{idx:03d}'
    return {
        'id': cid,
        'timestamp_sec': ts,
        'frame_no': fno,
        'pin': pin,
        'shot_id': str(raw.get('shot_id') or '整镜')[:40],
        'technique_id': str(raw.get('technique_id') or '')[:40],
        'scope': scope,
        'global_target': str(raw.get('global_target') or '')[:100] if scope == 'global_rule' else '',
        'category': str(raw.get('category') or '画面构图')[:24],
        'content': content,
        'status': str(raw.get('status') or 'open')[:24],
    }


def _canonical_cut_key(stem: str) -> tuple[str, bool]:
    """Merge master video and lightweight proxy / preview variants into one logical version key."""
    s = stem.strip()
    is_prev = False
    if re.search(r'\.[0-9a-f]{6,12}\.review540p$', s, re.I):
        s = re.sub(r'\.[0-9a-f]{6,12}\.review540p$', '', s, flags=re.I)
        is_prev = True
    elif s.lower().endswith('.review540p'):
        s = s[:-len('.review540p')]
        is_prev = True
    elif re.search(r'[-_][0-9a-f]{6,12}[-_]540p$', s, re.I):
        s = re.sub(r'[-_][0-9a-f]{6,12}[-_]540p$', '', s, flags=re.I)
        is_prev = True
    if re.search(
        r'[-_](?:(?:1080p[-_])?(?:720p|540p)?预览|预览[-_](?:1080p|720p|540p)|preview(?:[-_](?:1080p|720p|540p))?|proxy(?:[-_](?:540p|720p))?)$',
        s,
        re.I,
    ):
        s = re.sub(
            r'[-_](?:(?:1080p[-_])?(?:720p|540p)?预览|预览[-_](?:1080p|720p|540p)|preview(?:[-_](?:1080p|720p|540p))?|proxy(?:[-_](?:540p|720p))?)$',
            '',
            s,
            flags=re.I,
        )
        is_prev = True
    s = re.sub(r'[-_](?:1080p|720p|540p|4k)$', '', s, flags=re.I)
    return (s.strip('-_ ') or stem), is_prev


def _human_version_title(canon: str, proj_slug: str = '') -> str:
    s = canon
    short_proj = re.sub(r'^\d{4}-\d{2}(?:-\d{2})?-', '', proj_slug or '')
    for pref in filter(None, [proj_slug, short_proj]):
        if s.lower().startswith(pref.lower()) and len(s) > len(pref) + 1:
            s = s[len(pref):].lstrip('-_ ·')
    s = re.sub(r'^(v\d+|r\d+|c\d+[-_]r\d+|c\d+[-_]v\d+)[-_]+(.+)$', r'\1 · \2', s, flags=re.I)
    return s.strip() or canon


def _parse_all_time_intervals(raw: str) -> list[list[float | None]]:
    out: list[list[float | None]] = []
    for m in re.finditer(r'(\d+):(\d+(?:\.\d+)?)\s*[–\-~至]\s*(\d+):(\d+(?:\.\d+)?)', raw):
        s0 = round(int(m.group(1)) * 60 + float(m.group(2)), 2)
        s1 = round(int(m.group(3)) * 60 + float(m.group(4)), 2)
        out.append([s0, s1])
    if out:
        return out
    for m in re.finditer(r'(\d+(?:\.\d+)?)\s*[–\-~至]\s*(\d+(?:\.\d+)?)\s*s', raw, re.I):
        out.append([round(float(m.group(1)), 2), round(float(m.group(2)), 2)])
    if out:
        return out
    mm_single = re.search(r'(\d+):(\d+(?:\.\d+)?)', raw)
    if mm_single:
        return [[round(int(mm_single.group(1)) * 60 + float(mm_single.group(2)), 2), None]]
    sec_single = re.search(r'(\d+(?:\.\d+)?)\s*s\b', raw, re.I)
    if sec_single:
        return [[round(float(sec_single.group(1)), 2), None]]
    return [[0.0, None]]


def parse_shots_from_markdown(text: str) -> list[dict[str, Any]]:
    """Extract clickable storyboard/script rows with timestamps from Markdown tables or bullet lists."""
    if not text:
        return []

    rows: list[dict[str, Any]] = []
    headers: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith('|'):
            headers = []
            continue
        cells = [c.strip() for c in line.strip('|').split('|')]
        if not cells:
            continue
        if all(re.match(r'^:?-+:?$', c or '-') for c in cells):
            continue
        if not headers:
            # Verify header looks like a storyboard / script table
            joined = ' '.join(cells).lower()
            if any(k in joined for k in ('时间', '镜', '段', '口播', '台词', '画面', 'time', 'shot', 'spoken', 'visual', 'line', 'scene')):
                headers = cells
            continue

        row_map = {headers[i]: (cells[i] if i < len(cells) else '') for i in range(len(headers))}
        low_map = {k.lower(): v for k, v in row_map.items()}

        def _pick(*keys: str) -> str:
            for k in keys:
                if k in row_map and row_map[k]:
                    return row_map[k]
                if k.lower() in low_map and low_map[k.lower()]:
                    return low_map[k.lower()]
            for hk, hv in row_map.items():
                hl = hk.lower()
                for k in keys:
                    if k.lower() in hl and hv:
                        return hv
            return ''

        shot_col = _pick('镜号/成片区间', '镜号', '镜', '段落', 'shot', 'scene', 'segment') or cells[0]
        shot_id = shot_col.split('/')[0].strip() if '/' in shot_col else (shot_col or f'S{len(rows) + 1:02d}')
        time_source = _pick('时间码', '时间', '区间', 'timecode', 'time') or shot_col
        intervals = _parse_all_time_intervals(time_source)
        start_sec = float(intervals[0][0] or 0.0)
        end_sec = float(intervals[0][1]) if intervals[0][1] is not None else None
        tech = _pick('手法 ID', '手法', 'technique', 'style') or ''
        spoken = _pick('口播/原话', '口播', '台词', '文案', 'spoken', 'dialogue', 'narration', 'line')
        visual = _pick('构图与入/停/退', '画面动作/素材', '画面', '视觉', 'visual', 'action', 'notes')
        if spoken or visual:
            rows.append({
                'id': shot_id[:32],
                'sec': start_sec,
                'end_sec': end_sec,
                'intervals': intervals,
                'tech': tech[:32],
                'spoken': spoken,
                'visual': visual,
            })

    if rows:
        return rows[:100]

    # Fallback: timestamped bullet lines like `- 00:02.0 [S02] spoken text`
    for idx, raw_line in enumerate(text.splitlines(), 1):
        m = re.match(
            r'^\s*[-*]\s*`?(\d+:\d+(?:\.\d+)?(?:\s*[–\-~]\s*\d+:\d+(?:\.\d+)?)?|\d+(?:\.\d+)?s)`?\s*(?:\[([^\]]+)\])?\s*(.+)$',
            raw_line,
        )
        if m:
            ivs = _parse_all_time_intervals(m.group(1))
            rows.append({
                'id': (m.group(2) or f'S{len(rows) + 1:02d}').strip()[:32],
                'sec': float(ivs[0][0] or 0.0),
                'end_sec': float(ivs[0][1]) if ivs[0][1] is not None else None,
                'intervals': ivs,
                'tech': '',
                'spoken': m.group(3).strip(),
                'visual': '',
            })
    return rows[:100]


def _extract_markdown_title(text: str, fallback: str) -> str:
    for line in text.splitlines()[:20]:
        m = re.match(r'^#\s+(.+?)\s*$', line.strip())
        if m:
            title = m.group(1).strip()
            if title:
                return title[:120]
    return fallback


def _discover_script_file(proj_dir: Path) -> Path | None:
    for name in _SCRIPT_CANDIDATE_NAMES:
        cand = proj_dir / name
        if cand.is_file() and not cand.is_symlink():
            return cand
    for cand in sorted(proj_dir.iterdir()):
        if cand.is_file() and not cand.is_symlink() and cand.suffix.lower() == '.md' and not cand.name.startswith('.'):
            if cand.name.lower() != 'readme.md':
                return cand
    return None


def _parse_single_byte_range(range_header: str, file_size: int) -> tuple[int, int] | None:
    """RFC 9110 §14.1.2 single-range parser; rejects multi-range, `bytes=-`, and oversized values."""
    hdr = range_header.strip()
    m_full = re.fullmatch(r'bytes=(\d{1,16})-(\d{0,16})', hdr)
    if m_full:
        start = int(m_full.group(1))
        end = int(m_full.group(2)) if m_full.group(2) else (file_size - 1)
        if start >= file_size or start > end:
            return None
        return start, min(end, file_size - 1)
    m_suf = re.fullmatch(r'bytes=-(\d{1,16})', hdr)
    if m_suf:
        suffix = int(m_suf.group(1))
        if suffix <= 0:
            return None
        return max(0, file_size - suffix), file_size - 1
    return None


def stream_file_with_range(handler: BaseHTTPRequestHandler, path: Path) -> None:
    """Stream a regular file with RFC 9110 HTTP 206 single-range support and O_NOFOLLOW."""
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(str(path), flags)
    fh = os.fdopen(fd, 'rb')
    with fh:
        st = os.fstat(fh.fileno())
        if not stat_mod.S_ISREG(st.st_mode):
            handler.send_response(404)
            handler.end_headers()
            return
        file_size = st.st_size
        ctype = mimetypes.guess_type(str(path))[0] or 'application/octet-stream'
        range_header = handler.headers.get('Range')
        start, end = 0, max(0, file_size - 1)
        status = 200

        if range_header and file_size > 0:
            parsed_rng = _parse_single_byte_range(range_header, file_size)
            if parsed_rng is None:
                handler.send_response(416)
                handler.send_header('Content-Range', f'bytes */{file_size}')
                handler.send_header('X-Content-Type-Options', 'nosniff')
                handler.end_headers()
                return
            start, end = parsed_rng
            status = 206

        length = max(0, end - start + 1) if file_size > 0 else 0
        handler.send_response(status)
        handler.send_header('Content-Type', ctype)
        handler.send_header('X-Content-Type-Options', 'nosniff')
        handler.send_header('Accept-Ranges', 'bytes')
        handler.send_header('Content-Length', str(length))
        handler.send_header('Cache-Control', 'private, max-age=60')
        if status == 206:
            handler.send_header('Content-Range', f'bytes {start}-{end}/{file_size}')
        handler.end_headers()

        if length == 0:
            return
        fh.seek(start)
        remaining = length
        while remaining > 0:
            chunk = fh.read(min(256 * 1024, remaining))
            if not chunk:
                break
            handler.wfile.write(chunk)
            remaining -= len(chunk)


def format_handoff_prompt(
    project: dict[str, Any],
    ver_label: str,
    items: list[dict[str, Any]],
    decision: str,
    *,
    video_path: str = '',
    resolution: str = '',
) -> str:
    """Format a structured Markdown revision handoff grouped by three-tier scope."""
    wide = [c for c in items if c.get('scope') == 'film_wide']
    pts = sorted([c for c in items if c.get('scope') == 'point'], key=lambda x: float(x.get('timestamp_sec') or 0))
    rules = [c for c in items if c.get('scope') == 'global_rule']

    def _fmt_ts(sec: float) -> str:
        s = max(0.0, float(sec or 0.0))
        return f'{int(s // 60):02d}:{int(s % 60):02d}.{int(round((s % 1) * 100)):02d}'

    lines = [
        f'# 审片结论：{decision}｜《{project["title"]}》',
        '',
        f'- 项目标识：`{project["slug"]}`',
        f'- 受审版本：{ver_label}',
        f'- 项目目录：`{project.get("project_dir") or ""}`',
    ]
    if video_path:
        lines.append(f'- 对应视频：`{video_path}`')
    if resolution:
        lines.append(f'- 视频规格：{resolution}')
    lines.append('')

    if _is_approved_decision(decision):
        lines.append('当前版本已确认定稿通过，无需继续修改。请保留当前成片作为交付母版。')
        return '\n'.join(lines)

    lines.append(f'## 一、本片通病（须扫描全片全部同类处统一修改，禁止只改示例帧，共 {len(wide)} 项）')
    if wide:
        for i, c in enumerate(wide, 1):
            lines.append(
                f'{i}. [{c.get("category") or "通用"}] {c.get("content")}（参考时间点 {_fmt_ts(c.get("timestamp_sec") or 0)}）'
            )
    else:
        lines.append('（无）')

    lines.append('')
    lines.append(f'## 二、逐帧单点修改（按时间码升序逐处落实，共 {len(pts)} 项）')
    if pts:
        for i, c in enumerate(pts, 1):
            pin = c.get('pin')
            pin_str = ''
            if isinstance(pin, dict) and 'x' in pin and 'y' in pin:
                canvas = pin.get('canvas') if isinstance(pin.get('canvas'), list) and len(pin['canvas']) == 2 else [1080, 1920]
                xn = pin.get('x_norm')
                yn = pin.get('y_norm')
                norm_part = f' / 归一化({xn:.2f},{yn:.2f})' if isinstance(xn, (int, float)) and isinstance(yn, (int, float)) else ''
                pin_str = f' · {canvas[0]}×{canvas[1]}坐标({pin["x"]},{pin["y"]}){norm_part}'
            shot_str = c.get('shot_id') or '整镜'
            tech_str = f' {c.get("technique_id")}' if c.get('technique_id') else ''
            lines.append(
                f'{i}. [{_fmt_ts(c.get("timestamp_sec") or 0)} · 第{c.get("frame_no") or 0}帧 · '
                f'{shot_str}{tech_str}{pin_str}] '
                f'[{c.get("category") or "画面"}] {c.get("content")}'
            )
    else:
        lines.append('（无）')

    lines.append('')
    lines.append(f'## 三、沉淀跨片全局规则（改完本片后同步写回对应规范文件，共 {len(rules)} 项）')
    if rules:
        for i, c in enumerate(rules, 1):
            target = c.get('global_target') or 'editing-rules.md'
            lines.append(f'{i}. [目标规范：{target}] {c.get("content")}')
    else:
        lines.append('（无）')

    return '\n'.join(lines)


def _waiters_file(root_dir: Path) -> Path:
    return root_dir.resolve() / WAITERS_FILENAME


def _prune_waiter_entries(entries: Any, *, now_ts: float, ttl_sec: float = WAITER_TTL_SEC) -> tuple[list[dict[str, Any]], bool]:
    """Filter out malformed or expired waiter entries; return `(active_list, changed)`."""
    if not isinstance(entries, list):
        return [], bool(entries)
    active: list[dict[str, Any]] = []
    changed = False
    for item in entries:
        if not isinstance(item, dict):
            changed = True
            continue
        wid = str(item.get('waiter_id') or '').strip()
        if not wid:
            changed = True
            continue
        hb_ts = item.get('heartbeat_ts')
        if not isinstance(hb_ts, (int, float)):
            hb_iso = str(item.get('heartbeat_at') or '').strip()
            try:
                hb_ts = datetime.fromisoformat(hb_iso).timestamp()
            except Exception:
                changed = True
                continue
        if (now_ts - float(hb_ts)) > ttl_sec:
            changed = True
            continue
        active.append({
            'waiter_id': wid,
            'slug': str(item.get('slug') or '').strip(),
            'pid': int(item.get('pid') or 0),
            'started_at': str(item.get('started_at') or ''),
            'heartbeat_at': str(item.get('heartbeat_at') or ''),
            'heartbeat_ts': round(float(hb_ts), 3),
        })
    return active, changed


def upsert_waiter(
    root_dir: Path,
    waiter_id: str,
    slug: str = '',
    *,
    pid: int | None = None,
    started_at: str | None = None,
    ttl_sec: float = WAITER_TTL_SEC,
) -> dict[str, Any]:
    """Register or renew an active agent waiter heartbeat in `<root_dir>/.review_waiters.json`."""
    wpath = _waiters_file(root_dir)
    now_ts = time.time()
    now_iso = _now_local_iso()
    clean_slug = str(slug or '').strip()
    entry = {
        'waiter_id': str(waiter_id),
        'slug': clean_slug,
        'pid': int(pid if pid is not None else os.getpid()),
        'started_at': started_at or now_iso,
        'heartbeat_at': now_iso,
        'heartbeat_ts': round(now_ts, 3),
    }

    def _mutate(prev: Any) -> dict[str, Any]:
        raw_list = prev.get('waiters') if isinstance(prev, dict) else (prev if isinstance(prev, list) else [])
        active, _ = _prune_waiter_entries(raw_list, now_ts=now_ts, ttl_sec=ttl_sec)
        kept = [it for it in active if it['waiter_id'] != entry['waiter_id']]
        kept.append(entry)
        return {'schema_version': '1.0', 'waiters': kept}

    _locked_json_mutate(wpath, dict, _mutate)
    return entry


def remove_waiter(root_dir: Path, waiter_id: str, *, ttl_sec: float = WAITER_TTL_SEC) -> None:
    """Remove a waiter entry on clean completion, timeout, or interruption."""
    wpath = _waiters_file(root_dir)
    if not wpath.exists() and not wpath.parent.is_dir():
        return
    now_ts = time.time()

    def _mutate(prev: Any) -> dict[str, Any]:
        raw_list = prev.get('waiters') if isinstance(prev, dict) else (prev if isinstance(prev, list) else [])
        active, _ = _prune_waiter_entries(raw_list, now_ts=now_ts, ttl_sec=ttl_sec)
        kept = [it for it in active if it['waiter_id'] != waiter_id]
        return {'schema_version': '1.0', 'waiters': kept}

    try:
        _locked_json_mutate(wpath, dict, _mutate)
    except OSError:
        return


def read_agent_status(root_dir: Path, slug: str = '', *, ttl_sec: float = WAITER_TTL_SEC) -> dict[str, Any]:
    """Return active agent-waiter connectivity status; auto-prunes expired entries (>8s)."""
    wpath = _waiters_file(root_dir)
    now_ts = time.time()
    doc = _read_json(wpath, {})
    raw_list = doc.get('waiters') if isinstance(doc, dict) else (doc if isinstance(doc, list) else [])
    active, changed = _prune_waiter_entries(raw_list, now_ts=now_ts, ttl_sec=ttl_sec)

    if changed and wpath.is_file() and not wpath.is_symlink():
        def _prune_disk(prev: Any) -> dict[str, Any]:
            plist = prev.get('waiters') if isinstance(prev, dict) else (prev if isinstance(prev, list) else [])
            kept, _ = _prune_waiter_entries(plist, now_ts=time.time(), ttl_sec=ttl_sec)
            return {'schema_version': '1.0', 'waiters': kept}
        try:
            _locked_json_mutate(wpath, dict, _prune_disk)
        except OSError:
            pass

    target_slug = str(slug or '').strip()
    slugs = sorted({it['slug'] for it in active if it['slug']})
    if not active:
        matching = False
    elif not target_slug:
        matching = True
    else:
        matching = any((not it['slug']) or (it['slug'] == target_slug) for it in active)

    return {
        'ok': True,
        'connected': len(active) > 0,
        'active_count': len(active),
        'slugs': slugs,
        'matching': matching,
    }


def _validate_regular_video_file(raw: str | Path) -> Path | None:
    """Validate that `raw` points to a real regular video file (no symlink leaf)."""
    raw_str = str(raw or '')
    if not raw_str or '\x00' in raw_str:
        return None
    cand = Path(raw_str).expanduser()
    if cand.is_symlink() or cand.name.startswith('._'):
        return None
    try:
        real = cand.resolve(strict=True)
        st = os.lstat(real)
    except (OSError, ValueError):
        return None
    if not stat_mod.S_ISREG(st.st_mode):
        return None
    if real.suffix.lower() not in VIDEO_EXTS:
        return None
    return real


class ReviewStore:
    """Manages project discovery, media allow-listing, comments, and submission handoffs."""

    def __init__(self, config: ReviewConfig) -> None:
        self.config = config
        self.root_dir = config.root_dir.resolve()
        self.csrf_token = _load_or_create_csrf_token(config.csrf_token)

    def allowed_media_roots(self) -> list[Path]:
        if self.root_dir.is_dir() and not self.root_dir.is_symlink():
            return [self.root_dir]
        return []

    def _load_source_map(self, proj_dir: Path) -> dict[str, Any]:
        smap = proj_dir / '.review' / SOURCE_MAP_FILENAME
        doc = _read_json(smap, {})
        return doc if isinstance(doc, dict) else {}

    def _load_source_map_videos(self, proj_dir: Path) -> list[Path]:
        doc = self._load_source_map(proj_dir)
        sources = doc.get('sources')
        if not isinstance(sources, list):
            return []
        valid: list[Path] = []
        seen: set[Path] = set()
        for entry in sources:
            if not isinstance(entry, dict):
                continue
            raw_p = str(entry.get('path') or '').strip()
            if not raw_p or not Path(raw_p).is_absolute():
                continue
            real_p = _validate_regular_video_file(raw_p)
            if real_p and real_p not in seen:
                seen.add(real_p)
                valid.append(real_p)
        return valid

    def _collect_registered_external_videos(self) -> set[Path]:
        allowed: set[Path] = set()
        if not self.root_dir.is_dir() or self.root_dir.is_symlink():
            return allowed
        candidate_dirs: list[Path] = [self.root_dir]
        try:
            for entry in self.root_dir.iterdir():
                if entry.is_symlink() or not entry.is_dir():
                    continue
                if entry.name.startswith('.') or entry.name.lower() in _EXCLUDED_DIRS:
                    continue
                candidate_dirs.append(entry)
        except OSError:
            pass
        for pdir in candidate_dirs:
            for vp in self._load_source_map_videos(pdir):
                allowed.add(vp)
        return allowed

    def resolve_allowed_media(self, raw: str) -> Path | None:
        if not raw or '\x00' in raw:
            return None
        cand_raw = Path(raw).expanduser()
        if cand_raw.is_symlink() or cand_raw.name.startswith('._'):
            return None
        try:
            p = cand_raw.resolve(strict=True)
            st = os.lstat(p)
        except (OSError, ValueError):
            return None
        if not stat_mod.S_ISREG(st.st_mode) or p.suffix.lower() not in MEDIA_STREAM_EXTS:
            return None
        for root in self.allowed_media_roots():
            if p.is_relative_to(root) and not has_symlink_between(root, p):
                return p
        if p.suffix.lower() in VIDEO_EXTS and p in self._collect_registered_external_videos():
            return p
        return None

    def _has_direct_videos(self, directory: Path) -> bool:
        try:
            for item in directory.iterdir():
                if (
                    item.is_file()
                    and not item.is_symlink()
                    and not item.name.startswith('.')
                    and item.suffix.lower() in VIDEO_EXTS
                ):
                    return True
        except OSError:
            return False
        return False

    def _discover_project_dirs(self) -> list[tuple[Path, bool]]:
        """Return list of `(proj_dir, shallow_only)` tuples.

        `shallow_only=True` is used when `root_dir` has direct videos AND also child
        project subdirectories, so the root project doesn't swallow child projects' videos.
        """
        if not self.root_dir.is_dir() or self.root_dir.is_symlink():
            return []

        child_dirs: list[Path] = []
        try:
            for entry in sorted(self.root_dir.iterdir()):
                if entry.is_symlink() or not entry.is_dir():
                    continue
                if entry.name.startswith('.') or entry.name.lower() in _EXCLUDED_DIRS:
                    continue
                child_dirs.append(entry)
        except OSError:
            return []

        stage_children = [d for d in child_dirs if d.name.lower() in _STAGE_SUBDIRS or d.name in _STAGE_SUBDIRS]
        non_stage_children = [d for d in child_dirs if d not in stage_children]

        non_stage_project_children: list[Path] = []
        for cd in non_stage_children:
            if self._find_video_files(cd) or (cd / '.review').is_dir():
                non_stage_project_children.append(cd)

        root_has_direct = self._has_direct_videos(self.root_dir)
        root_has_script = _discover_script_file(self.root_dir) is not None
        root_has_review = (self.root_dir / '.review').is_dir()
        root_has_stage_videos = any(bool(self._find_video_files(sd)) for sd in stage_children)

        results: list[tuple[Path, bool]] = []
        if not non_stage_project_children:
            if root_has_direct or root_has_stage_videos or root_has_review or root_has_script:
                results.append((self.root_dir, False))
            return results

        if root_has_direct or root_has_stage_videos:
            results.append((self.root_dir, True))
        for cd in non_stage_project_children:
            results.append((cd, False))
        return results

    def _find_video_files(self, proj_dir: Path, *, shallow_only: bool = False) -> list[Path]:
        found: list[Path] = []
        seen: set[Path] = set()
        if not proj_dir.is_dir() or proj_dir.is_symlink():
            return []

        def _scan_dir(base: Path, max_depth: int) -> None:
            if not base.is_dir() or base.is_symlink():
                return
            for root, dirs, files in os.walk(base, followlinks=False):
                rpath = Path(root)
                rel_depth = len(rpath.relative_to(base).parts)
                if rel_depth > max_depth:
                    dirs[:] = []
                    continue
                dirs[:] = [
                    d for d in sorted(dirs)
                    if d != '.review'
                    and (d == '.review_proxies' or (not d.startswith('.') and d.lower() not in _EXCLUDED_DIRS and d not in _EXCLUDED_DIRS))
                    and not (rpath / d).is_symlink()
                ]
                for fn in sorted(files):
                    if fn.startswith('.') or fn.startswith('._'):
                        continue
                    fp_raw = rpath / fn
                    if fp_raw.is_symlink() or fp_raw.suffix.lower() not in VIDEO_EXTS:
                        continue
                    try:
                        fp = fp_raw.resolve()
                    except OSError:
                        continue
                    if fp in seen or has_symlink_between(self.root_dir, fp):
                        continue
                    seen.add(fp)
                    found.append(fp)

        if shallow_only:
            _scan_dir(proj_dir, max_depth=0)
            for sub_name in ('.review_proxies', *_STAGE_SUBDIRS):
                sub = proj_dir / sub_name
                if sub.is_dir() and not sub.is_symlink():
                    _scan_dir(sub, max_depth=2)
        else:
            _scan_dir(proj_dir, max_depth=3)

        for ext_video in self._load_source_map_videos(proj_dir):
            if ext_video not in seen:
                seen.add(ext_video)
                found.append(ext_video)

        return found

    def _discover_versions(self, proj_dir: Path, slug: str, *, shallow_only: bool = False) -> list[dict[str, Any]]:
        found = self._find_video_files(proj_dir, shallow_only=shallow_only)
        if not found:
            return []

        file_stats: dict[Path, os.stat_result] = {}
        for p in found:
            try:
                file_stats[p] = p.stat()
            except OSError:
                continue

        # Group master and 540p proxy/preview variants under the same canonical cut key
        groups: dict[str, dict[str, Any]] = {}
        for p in found:
            st = file_stats.get(p)
            if st is None:
                continue
            canon, is_prev = _canonical_cut_key(p.stem)
            grp = groups.setdefault(canon, {'canon': canon, 'preview': None, 'master': None, 'mtime': 0.0})
            if is_prev or '.review_proxies' in p.parts:
                if grp['preview'] is None or st.st_size < file_stats[grp['preview']].st_size:
                    grp['preview'] = p
            else:
                grp['mtime'] = max(grp['mtime'], st.st_mtime)
                if grp['master'] is None or st.st_mtime >= file_stats[grp['master']].st_mtime:
                    grp['master'] = p
            if grp['mtime'] == 0.0:
                grp['mtime'] = st.st_mtime

        ordered = sorted(groups.values(), key=lambda g: (g['mtime'], g['canon']), reverse=True)
        versions: list[dict[str, Any]] = []
        emitted: set[str] = set()
        for grp in ordered[:24]:
            preview_p: Path | None = grp['preview']
            master_p: Path | None = grp['master']
            play_p: Path | None = preview_p or master_p
            anchor_p: Path | None = master_p or preview_p
            if not play_p or not anchor_p:
                continue

            play_st = file_stats[play_p]
            anchor_st = file_stats[anchor_p]
            try:
                anchor_rel = str(anchor_p.relative_to(proj_dir))
            except ValueError:
                anchor_rel = anchor_p.name
            # Version ID anchored to master file so generating a 540p proxy preserves comments
            vid = hashlib.sha1(f'{anchor_rel}:{anchor_st.st_size}:{int(anchor_st.st_mtime)}'.encode('utf-8')).hexdigest()[:12]
            if vid in emitted:
                continue
            emitted.add(vid)

            short_title = _human_version_title(grp['canon'], slug)
            updated_str = datetime.fromtimestamp(grp['mtime']).astimezone().strftime('%m-%d %H:%M')
            hd_path_str = str(master_p) if (master_p and preview_p and master_p != preview_p) else ''
            hd_size_str = _fmt_size(file_stats[master_p].st_size) if hd_path_str else ''
            is_light = bool(preview_p is not None or play_st.st_size <= self.config.proxy_threshold_mb * 1024 * 1024)

            versions.append({
                'id': vid,
                'name': grp['canon'],
                'short_title': short_title,
                'label': f'{short_title}（{updated_str}）',
                'path': str(play_p),
                'master_path': str(anchor_p),
                'hd_path': hd_path_str,
                'hd_size_label': hd_size_str,
                'size_bytes': play_st.st_size,
                'size_label': _fmt_size(play_st.st_size),
                'is_lightweight': is_light,
                'updated_at': updated_str,
            })
        return versions

    def _load_reviews(self, proj_dir: Path) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]], dict[str, dict[str, Any]]]:
        rev_dir = proj_dir / '.review'
        if not rev_dir.is_dir() or rev_dir.is_symlink():
            return {}, [], {}

        by_ver: dict[str, list[dict[str, Any]]] = {}
        ver_meta: dict[str, dict[str, Any]] = {}
        history: list[dict[str, Any]] = []

        hist_doc = _read_json(rev_dir / 'history.json', [])
        if isinstance(hist_doc, list):
            for entry in hist_doc:
                if isinstance(entry, dict) and entry.get('submitted_at'):
                    history.append({
                        'submission_id': str(entry.get('submission_id') or ''),
                        'version_id': str(entry.get('version_id') or ''),
                        'version_label': str(entry.get('version_label') or ''),
                        'decision': str(entry.get('decision') or ''),
                        'submitted_at': str(entry.get('submitted_at') or ''),
                        'submitted_ts': float(entry.get('submitted_ts') or 0.0),
                        'item_count': int(entry.get('item_count') or 0),
                        'handoff_prompt': str(entry.get('handoff_prompt') or ''),
                    })

        seen_hist_keys = {(h['version_id'], h['submitted_at'], h['decision']) for h in history}

        for jf in sorted(rev_dir.glob('*.json'), reverse=True):
            if jf.name.startswith('.') or jf.name in _RESERVED_REVIEW_JSONS or jf.is_symlink():
                continue
            doc = _read_json(jf, {})
            if not isinstance(doc, dict):
                continue
            vid = str(doc.get('version_id') or jf.stem)
            raw_items = doc.get('items') if isinstance(doc.get('items'), list) else []
            clean_items = [x for idx, it in enumerate(raw_items, 1) if (x := sanitize_comment_item(it, idx)) is not None]
            by_ver[vid] = clean_items
            ver_meta[vid] = {
                'version_label': str(doc.get('version_label') or vid),
                'decision': str(doc.get('decision') or ''),
                'submitted_at': str(doc.get('submitted_at') or ''),
                'submitted_ts': float(doc.get('submitted_ts') or 0.0),
                'updated_at': str(doc.get('updated_at') or ''),
                'handoff_prompt': str(doc.get('handoff_prompt') or ''),
            }
            sub_at = str(doc.get('submitted_at') or '')
            dec = str(doc.get('decision') or '')
            if sub_at and (vid, sub_at, dec) not in seen_hist_keys:
                seen_hist_keys.add((vid, sub_at, dec))
                history.append({
                    'submission_id': str(doc.get('submission_id') or ''),
                    'version_id': vid,
                    'version_label': str(doc.get('version_label') or vid),
                    'decision': dec,
                    'submitted_at': sub_at,
                    'submitted_ts': float(doc.get('submitted_ts') or 0.0),
                    'item_count': len(clean_items),
                    'handoff_prompt': str(doc.get('handoff_prompt') or ''),
                })

        history.sort(key=lambda h: (float(h.get('submitted_ts') or 0.0), h.get('submitted_at') or ''), reverse=True)
        return by_ver, history[:20], ver_meta

    def _build_project(self, proj_dir: Path, *, shallow_only: bool = False) -> dict[str, Any]:
        slug = proj_dir.name
        script_file = _discover_script_file(proj_dir)
        script_text = ''
        if script_file:
            try:
                script_text = script_file.read_text(encoding='utf-8', errors='ignore')
            except OSError:
                script_text = ''

        smap_title = str(self._load_source_map(proj_dir).get('title') or '').strip()
        title = _extract_markdown_title(script_text, smap_title or slug)
        shots = parse_shots_from_markdown(script_text) if script_text else []
        versions = self._discover_versions(proj_dir, slug, shallow_only=shallow_only)
        comments_by_ver, history, ver_meta = self._load_reviews(proj_dir)

        latest_ver = versions[0] if versions else None
        latest_vid = latest_ver['id'] if latest_ver else 'draft'
        latest_meta = ver_meta.get(latest_vid, {})
        latest_comments = comments_by_ver.get(latest_vid, [])
        latest_decision = latest_meta.get('decision') or ''

        if _is_approved_decision(latest_decision):
            status = 'approved'
            stage_badge = '已定稿'
            tab_group = 'approved'
        elif latest_comments or latest_decision:
            status = 'needs_revision'
            stage_badge = f'待返修 · {len(latest_comments)} 条' if latest_comments else '待返修'
            tab_group = 'pending'
        else:
            status = 'pending_review'
            stage_badge = f'待审 · {latest_ver["short_title"]}' if latest_ver else '暂无样片'
            tab_group = 'pending'

        fps = self.config.default_fps
        return {
            'slug': slug,
            'title': title,
            'project_dir': str(proj_dir),
            'script_path': str(script_file) if script_file else '',
            'script_excerpt': script_text[:8000] if script_text else '',
            'fps': fps,
            'status': status,
            'stage_badge': stage_badge,
            'tab_group': tab_group,
            'versions': versions,
            'shots': shots,
            'comments_by_version': comments_by_ver,
            'review_history': history,
            'latest_decision': latest_decision,
            'latest_submitted_at': latest_meta.get('submitted_at') or '',
            'open_comment_count': len(latest_comments),
        }

    def collect_projects(self) -> list[dict[str, Any]]:
        proj_dirs = self._discover_project_dirs()
        projects = [self._build_project(pd, shallow_only=sh) for pd, sh in proj_dirs]
        # Pending items first, then most recently updated version
        def _sort_key(p: dict[str, Any]) -> tuple[int, str]:
            pri = 0 if p.get('tab_group') != 'approved' else 1
            upd = (p['versions'][0]['updated_at'] if p.get('versions') else '')
            return (pri, upd)

        projects.sort(key=lambda p: (0 if p.get('tab_group') != 'approved' else 1, p.get('slug') or ''))
        return projects

    def get_project(self, slug: str) -> dict[str, Any] | None:
        clean = str(slug or '').strip()
        if not clean:
            return None
        for p in self.collect_projects():
            if p['slug'] == clean:
                return p
        return None

    def save_comments(
        self,
        slug: str,
        version_id: str,
        version_label: str,
        raw_items: list[Any],
    ) -> dict[str, Any]:
        proj = self.get_project(slug)
        if not proj:
            raise KeyError('未找到该项目')
        ver_id = re.sub(r'[^A-Za-z0-9_.-]', '_', str(version_id or 'draft').strip())[:48] or 'draft'
        ver_lbl = str(version_label or ver_id)[:120]
        clean_items = [x for idx, it in enumerate(raw_items, 1) if (x := sanitize_comment_item(it, idx)) is not None]
        rev_file = Path(proj['project_dir']) / '.review' / f'{ver_id}.json'

        def _mutate(prev: dict[str, Any]) -> dict[str, Any]:
            return {
                'schema_version': '2.1',
                'slug': slug,
                'title': proj['title'],
                'version_id': ver_id,
                'version_label': ver_lbl,
                'updated_at': _now_local_iso(),
                'submitted_at': prev.get('submitted_at') or '',
                'decision': prev.get('decision') or '',
                'handoff_prompt': prev.get('handoff_prompt') or '',
                'items': clean_items,
            }

        _locked_json_mutate(rev_file, dict, _mutate)
        return {
            'ok': True,
            'saved_path': str(rev_file),
            'count': len(clean_items),
            'items': clean_items,
        }

    def _run_submit_hook(self, env_extra: dict[str, str]) -> dict[str, Any]:
        cmd = self.config.on_submit_cmd
        if not cmd:
            return {'configured': False, 'ran': False}
        env = dict(os.environ)
        env.update(env_extra)
        try:
            proc = subprocess.run(
                cmd,
                shell=True,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            return {
                'configured': True,
                'ran': True,
                'returncode': proc.returncode,
                'stdout': (proc.stdout or '').strip()[:400],
                'stderr': (proc.stderr or '').strip()[:400],
            }
        except Exception as exc:
            return {'configured': True, 'ran': False, 'error': str(exc)[:240]}

    def submit_review(
        self,
        slug: str,
        version_id: str,
        version_label: str,
        decision: str,
        raw_items: list[Any],
    ) -> dict[str, Any]:
        proj = self.get_project(slug)
        if not proj:
            raise KeyError('未找到该项目')

        ver_id = re.sub(r'[^A-Za-z0-9_.-]', '_', str(version_id or 'draft').strip())[:48] or 'draft'
        ver_lbl = str(version_label or ver_id)[:120]
        dec = str(decision or '需修改').strip()[:24]
        clean_items = [x for idx, it in enumerate(raw_items, 1) if (x := sanitize_comment_item(it, idx)) is not None]

        versions = proj.get('versions') or []
        matched_ver = next((v for v in versions if v.get('id') == ver_id), None)
        if versions and ver_id != 'draft' and matched_ver is None:
            raise LookupError('受审版本已变更或被移走，请刷新页面核对最新版本后再提交')
        if versions and _is_approved_decision(dec) and matched_ver is not None and versions[0]['id'] != ver_id:
            raise PermissionError('历史版本不可定稿，请先切回最新版本')

        video_path = str((matched_ver or {}).get('master_path') or (matched_ver or {}).get('path') or '')
        meta = probe_video_meta(Path(video_path)) if video_path else {}
        res_str = ''
        if meta.get('width') and meta.get('height'):
            fps_part = f' · {meta["fps"]}fps' if meta.get('fps') else ''
            res_str = f'{meta["width"]}×{meta["height"]}{fps_part}'

        handoff = format_handoff_prompt(
            proj,
            ver_lbl,
            clean_items,
            dec,
            video_path=video_path,
            resolution=res_str,
        )

        proj_dir = Path(proj['project_dir'])
        rev_dir = proj_dir / '.review'
        rev_file = rev_dir / f'{ver_id}.json'
        handoff_file = rev_dir / 'latest-handoff.md'
        history_file = rev_dir / 'history.json'
        submitted_at = _now_local_short()
        submitted_ts = round(time.time(), 4)
        submission_id = secrets.token_hex(6)
        updated_iso = _now_local_iso()

        def _mutate_ver(_prev: dict[str, Any]) -> dict[str, Any]:
            return {
                'schema_version': '2.1',
                'submission_id': submission_id,
                'slug': slug,
                'title': proj['title'],
                'version_id': ver_id,
                'version_label': ver_lbl,
                'video_path': video_path,
                'updated_at': updated_iso,
                'submitted_at': submitted_at,
                'submitted_ts': submitted_ts,
                'decision': dec,
                'items': clean_items,
                'handoff_prompt': handoff,
            }

        _locked_json_mutate(rev_file, dict, _mutate_ver)
        _atomic_write_text(handoff_file, handoff + '\n')

        def _mutate_history(prev: Any) -> list[dict[str, Any]]:
            arr = prev if isinstance(prev, list) else []
            arr.insert(0, {
                'submission_id': submission_id,
                'version_id': ver_id,
                'version_label': ver_lbl,
                'decision': dec,
                'submitted_at': submitted_at,
                'submitted_ts': submitted_ts,
                'item_count': len(clean_items),
                'handoff_prompt': handoff,
            })
            return arr[:30]

        _locked_json_mutate(history_file, list, _mutate_history)

        hook_info = self._run_submit_hook({
            'VIDEO_REVIEW_SLUG': slug,
            'VIDEO_REVIEW_TITLE': proj['title'],
            'VIDEO_REVIEW_DECISION': dec,
            'VIDEO_REVIEW_VERSION_ID': ver_id,
            'VIDEO_REVIEW_VERSION_LABEL': ver_lbl,
            'VIDEO_REVIEW_HANDOFF_PATH': str(handoff_file),
            'VIDEO_REVIEW_JSON_PATH': str(rev_file),
            'VIDEO_REVIEW_PROJECT_DIR': str(proj_dir),
        })

        return {
            'ok': True,
            'saved_path': str(rev_file),
            'handoff_path': str(handoff_file),
            'handoff_prompt': handoff,
            'submitted_at': submitted_at,
            'decision': dec,
            'hook': hook_info,
        }

    def get_latest_feedback(self, slug: str) -> dict[str, Any] | None:
        proj = self.get_project(slug)
        if not proj:
            return None

        proj_dir = Path(proj['project_dir'])
        handoff_file = proj_dir / '.review' / 'latest-handoff.md'
        latest_ver = proj['versions'][0] if proj.get('versions') else None
        latest_vid = latest_ver['id'] if latest_ver else 'draft'
        latest_lbl = latest_ver['label'] if latest_ver else '当前草稿'

        history = proj.get('review_history') or []
        latest_sub = history[0] if history else None
        cur_items = (proj.get('comments_by_version') or {}).get(latest_vid, [])

        # If there is a submitted review on the latest version, return it;
        # else if latest version has unsaved/draft comments, format those;
        # else fall back to most recent historical submission.
        is_draft = False
        if latest_sub and latest_sub.get('version_id') == latest_vid:
            decision = latest_sub.get('decision') or '需修改'
            submitted_at = latest_sub.get('submitted_at') or ''
            ver_id = latest_vid
            ver_label = latest_sub.get('version_label') or latest_lbl
            items = cur_items
            handoff_md = (
                handoff_file.read_text(encoding='utf-8').strip()
                if handoff_file.is_file() and not handoff_file.is_symlink()
                else latest_sub.get('handoff_prompt') or ''
            )
        elif cur_items:
            is_draft = True
            decision = '草稿未提交'
            submitted_at = ''
            ver_id = latest_vid
            ver_label = latest_lbl
            items = cur_items
            video_path = str((latest_ver or {}).get('master_path') or (latest_ver or {}).get('path') or '')
            handoff_md = format_handoff_prompt(proj, ver_label, items, '需修改（草稿）', video_path=video_path)
        elif latest_sub:
            decision = latest_sub.get('decision') or ''
            submitted_at = latest_sub.get('submitted_at') or ''
            ver_id = latest_sub.get('version_id') or latest_vid
            ver_label = latest_sub.get('version_label') or latest_lbl
            items = (proj.get('comments_by_version') or {}).get(ver_id, [])
            handoff_md = latest_sub.get('handoff_prompt') or ''
        else:
            decision = '暂无审片记录'
            submitted_at = ''
            ver_id = latest_vid
            ver_label = latest_lbl
            items = []
            handoff_md = ''

        counts = {
            'total': len(items),
            'film_wide': sum(1 for c in items if c.get('scope') == 'film_wide'),
            'point': sum(1 for c in items if c.get('scope') == 'point'),
            'global_rule': sum(1 for c in items if c.get('scope') == 'global_rule'),
        }
        return {
            'ok': True,
            'slug': proj['slug'],
            'title': proj['title'],
            'project_dir': proj['project_dir'],
            'status': proj['status'],
            'version_id': ver_id,
            'version_label': ver_label,
            'decision': decision,
            'submitted_at': submitted_at,
            'is_draft': is_draft,
            'counts': counts,
            'items': items,
            'handoff_markdown': handoff_md,
            'handoff_path': str(handoff_file) if handoff_file.is_file() else '',
        }

    def list_pending(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p in self.collect_projects():
            if p.get('status') == 'approved':
                continue
            latest_ver = p['versions'][0] if p.get('versions') else None
            latest_vid = latest_ver['id'] if latest_ver else 'draft'
            items = (p.get('comments_by_version') or {}).get(latest_vid, [])
            out.append({
                'slug': p['slug'],
                'title': p['title'],
                'status': p['status'],
                'stage_badge': p['stage_badge'],
                'latest_version': latest_ver['short_title'] if latest_ver else '',
                'latest_version_id': latest_vid if latest_ver else '',
                'counts': {
                    'total': len(items),
                    'film_wide': sum(1 for c in items if c.get('scope') == 'film_wide'),
                    'point': sum(1 for c in items if c.get('scope') == 'point'),
                    'global_rule': sum(1 for c in items if c.get('scope') == 'global_rule'),
                },
                'latest_submitted_at': p.get('latest_submitted_at') or '',
                'project_dir': p['project_dir'],
            })
        return out

    def get_agent_status(self, slug: str = '') -> dict[str, Any]:
        return read_agent_status(self.root_dir, slug)

    def register_video(
        self,
        video_path: Path,
        *,
        project_slug: str = '',
        title: str = '',
        srt_path: Path | None = None,
        script_path: Path | None = None,
        copy_video: bool = False,
        merge_gap: float = 0.6,
    ) -> dict[str, Any]:
        """Register a local video into a project with zero-copy external allow-listing by default."""
        real_video = _validate_regular_video_file(video_path)
        if not real_video:
            raise FileNotFoundError(f'视频文件不存在、为符号链接或格式不支持（支持 mp4/mov/m4v/webm）: {video_path}')

        self.root_dir.mkdir(parents=True, exist_ok=True)
        slug = sanitize_project_slug(project_slug or real_video.stem)
        proj_dir = (self.root_dir / slug).resolve()
        if not proj_dir.is_relative_to(self.root_dir) or proj_dir == self.root_dir:
            raise ValueError(f'非法项目标识: {project_slug}')
        proj_dir.mkdir(parents=True, exist_ok=True)
        rev_dir = proj_dir / '.review'
        rev_dir.mkdir(parents=True, exist_ok=True)

        in_project = real_video.is_relative_to(proj_dir) and not has_symlink_between(proj_dir, real_video)
        effective_video = real_video
        if in_project:
            mode = 'in_place'
        elif copy_video:
            mode = 'copied'
            dst = proj_dir / real_video.name
            if dst.exists() and dst.is_symlink():
                raise ValueError(f'目标位置不允许为符号链接: {dst}')
            need_copy = True
            if dst.is_file():
                s1, s2 = real_video.stat(), dst.stat()
                if s1.st_size == s2.st_size and int(s1.st_mtime) == int(s2.st_mtime):
                    need_copy = False
            if need_copy:
                with tempfile.NamedTemporaryFile(dir=str(proj_dir), prefix='.copy-', suffix=real_video.suffix, delete=False) as tf:
                    tmp_dst = Path(tf.name)
                try:
                    shutil.copy2(real_video, tmp_dst)
                    os.replace(tmp_dst, dst)
                finally:
                    if tmp_dst.exists():
                        tmp_dst.unlink(missing_ok=True)
            effective_video = dst.resolve()
        else:
            mode = 'external_ref'
            smap_file = rev_dir / SOURCE_MAP_FILENAME
            now_iso = _now_local_iso()
            canon_label, _ = _canonical_cut_key(real_video.stem)

            def _mutate_smap(prev: Any) -> dict[str, Any]:
                doc = prev if isinstance(prev, dict) else {}
                sources = doc.get('sources') if isinstance(doc.get('sources'), list) else []
                kept = [
                    s for s in sources
                    if isinstance(s, dict) and str(s.get('path') or '').strip() != str(real_video)
                ]
                kept.append({
                    'path': str(real_video),
                    'label': canon_label,
                    'registered_at': now_iso,
                })
                out: dict[str, Any] = {
                    'schema_version': '1.0',
                    'updated_at': now_iso,
                    'sources': kept,
                }
                final_title = title.strip() or str(doc.get('title') or '').strip()
                if final_title:
                    out['title'] = final_title
                return out

            _locked_json_mutate(smap_file, dict, _mutate_smap)

        if title.strip() and mode != 'external_ref':
            smap_file = rev_dir / SOURCE_MAP_FILENAME
            now_iso = _now_local_iso()

            def _mutate_title(prev: Any) -> dict[str, Any]:
                doc = prev if isinstance(prev, dict) else {}
                doc.setdefault('schema_version', '1.0')
                doc['updated_at'] = now_iso
                doc['title'] = title.strip()
                doc.setdefault('sources', [])
                return doc

            _locked_json_mutate(smap_file, dict, _mutate_title)

        out_script_path = ''
        if srt_path is not None:
            srt_cand = Path(srt_path).expanduser()
            if not srt_cand.is_file() or srt_cand.is_symlink():
                raise FileNotFoundError(f'字幕文件不存在或为符号链接: {srt_path}')
            md_text = srt_to_script_markdown(
                srt_cand.resolve(),
                title=title.strip() or slug,
                merge_gap=merge_gap,
            )
            target_script = proj_dir / 'script.md'
            _atomic_write_text(target_script, md_text)
            out_script_path = str(target_script)
        elif script_path is not None:
            sc_cand = Path(script_path).expanduser()
            if not sc_cand.is_file() or sc_cand.is_symlink():
                raise FileNotFoundError(f'脚本文件不存在或为符号链接: {script_path}')
            sc_real = sc_cand.resolve()
            target_script = proj_dir / 'script.md'
            if sc_real != target_script.resolve():
                _atomic_write_text(target_script, sc_real.read_text(encoding='utf-8-sig', errors='ignore'))
            out_script_path = str(target_script)
        else:
            existing_script = _discover_script_file(proj_dir)
            if existing_script:
                out_script_path = str(existing_script)

        proj = self.get_project(slug)
        return {
            'ok': True,
            'slug': slug,
            'title': (proj or {}).get('title') or title.strip() or slug,
            'workspace_dir': str(self.root_dir),
            'project_dir': str(proj_dir),
            'video_path': str(effective_video),
            'mode': mode,
            'script_path': out_script_path,
            'version_count': len((proj or {}).get('versions') or []),
        }

    def ensure_proxy_for_version(self, slug: str, version_id: str, *, force: bool = True) -> dict[str, Any]:
        proj = self.get_project(slug)
        if not proj:
            raise KeyError('未找到该项目')
        ver = next((v for v in proj.get('versions') or [] if v['id'] == version_id), None)
        if not ver:
            raise KeyError('未找到该视频版本')
        src_raw = ver.get('hd_path') or ver.get('master_path') or ver['path']
        mp = self.resolve_allowed_media(src_raw)
        if not mp:
            raise FileNotFoundError('源视频不存在或不在允许目录')
        res = ensure_review_proxy(
            mp,
            project_dir=Path(proj['project_dir']),
            allowed_root=self.root_dir,
            allow_external_source=not mp.is_relative_to(self.root_dir),
            short_side=self.config.proxy_short_side,
            max_keep=self.config.proxy_max_keep,
            threshold_mb=self.config.proxy_threshold_mb,
            force=force,
        )
        return {
            'ok': True,
            'proxy_path': str(res['proxy_path']),
            'reused': bool(res.get('reused')),
            'size_bytes': int(res['size_bytes']),
            'size_label': _fmt_size(int(res['size_bytes'])),
        }

    def page_shell(self, selected_slug: str | None = None) -> str:
        projects = self.collect_projects()
        target = next((p for p in projects if p['slug'] == selected_slug), None) if selected_slug else None
        missing_slug = selected_slug if (selected_slug and not target) else ''
        if not target and projects:
            target = projects[0]
        bootstrap = {
            'version': __version__,
            'csrf_token': self.csrf_token,
            'root_dir': str(self.root_dir),
            'ffmpeg_available': bool(resolve_ffmpeg_bin()),
            'default_aspect': self.config.default_aspect,
            'synced_at': datetime.now().astimezone().strftime('%H:%M'),
            'projects': projects,
            'initial_slug': target['slug'] if target else '',
            'missing_slug': missing_slug,
        }
        tpl = (ASSETS_DIR / 'index.html').read_text(encoding='utf-8')
        noscript = f'<noscript><h1>{html.escape(target["title"] if target else "视频逐帧审片台")}</h1></noscript>'
        return (
            tpl.replace('__NOSCRIPT_PREVIEW__', noscript)
            .replace('__BOOTSTRAP_JSON__', json.dumps(bootstrap, ensure_ascii=False).replace('</', '<\\/'))
        )


class WorkbenchHTTPServer(ThreadingHTTPServer):
    request_queue_size = 128
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], handler_cls: type[BaseHTTPRequestHandler], store: ReviewStore) -> None:
        self.store = store
        super().__init__(server_address, handler_cls)


class ReviewWorkbenchHandler(BaseHTTPRequestHandler):
    timeout = 20

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    @property
    def store(self) -> ReviewStore:
        return self.server.store  # type: ignore[attr-defined]

    def _allowed_hosts(self) -> set[str]:
        hosts = {'127.0.0.1', 'localhost', '::1', '[::1]'}
        cfg_host = (self.store.config.host or '').strip().lower()
        if cfg_host and cfg_host not in ('0.0.0.0', '::'):
            hosts.add(cfg_host)
        return hosts

    def _check_host(self) -> bool:
        raw_host = (self.headers.get('Host') or '').strip().lower()
        if not raw_host:
            return False
        if raw_host.startswith('['):
            host = raw_host.split(']')[0] + ']'
        else:
            host = raw_host.split(':')[0]
        return host in self._allowed_hosts()

    def _check_origin(self) -> bool:
        origin = (self.headers.get('Origin') or '').strip().lower()
        if not origin:
            return True
        parsed = urlparse(origin)
        if parsed.scheme != 'http':
            return False
        ohost = (parsed.hostname or '').lower()
        return ohost in self._allowed_hosts() or f'[{ohost}]' in self._allowed_hosts()

    def _verify_write_request(self) -> tuple[bool, int, str]:
        if not self._check_host():
            return False, 403, '非法 Host 请求头'
        if not self._check_origin():
            return False, 403, '拒绝跨源写请求'
        ctype = (self.headers.get('Content-Type') or '').split(';')[0].strip().lower()
        if ctype != 'application/json':
            return False, 415, 'Content-Type 必须为 application/json'
        tok = (self.headers.get('X-Workbench-Token') or '').strip()
        if not tok or not secrets.compare_digest(tok, self.store.csrf_token):
            return False, 403, '缺少有效工作台令牌，请刷新页面重试'
        return True, 200, ''

    def _send_bytes(self, data: bytes, ctype: str, status: int = 200, cache_control: str = 'no-store') -> None:
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Length', str(len(data)))
        if cache_control:
            self.send_header('Cache-Control', cache_control)
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, obj: dict[str, Any], status: int = 200) -> None:
        self._send_bytes(json.dumps(obj, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8', status)

    def _send_html(self, body: str, status: int = 200) -> None:
        self._send_bytes(body.encode('utf-8'), 'text/html; charset=utf-8', status)

    def do_GET(self) -> None:
        if not self._check_host():
            return self._send_json({'ok': False, 'error': 'forbidden host'}, 403)
        parsed = urlparse(self.path)
        path = parsed.path

        if path == '/favicon.ico':
            return self._send_bytes(b'', 'image/x-icon', 204)

        if path == '/health':
            return self._send_json({
                'ok': True,
                'service': 'video-review',
                'version': __version__,
                'root_dir': str(self.store.root_dir),
                'ffmpeg_available': bool(resolve_ffmpeg_bin()),
            })

        if path == '/api/csrf':
            return self._send_json({'ok': True, 'csrf_token': self.store.csrf_token})

        if path == '/api/agent-status':
            qs = parse_qs(parsed.query)
            slug = (qs.get('slug') or [''])[0].strip()
            return self._send_json(self.store.get_agent_status(slug))

        if path in ('/assets/app.css', '/assets/app.js'):
            fname = path.split('/')[-1]
            asset = ASSETS_DIR / fname
            if not asset.is_file():
                return self._send_json({'ok': False, 'error': 'asset not found'}, 404)
            ctype = 'text/css; charset=utf-8' if fname.endswith('.css') else 'application/javascript; charset=utf-8'
            return self._send_bytes(asset.read_bytes(), ctype, cache_control='no-cache')

        if path in ('/api/projects', '/api/films'):
            projects = self.store.collect_projects()
            return self._send_json({
                'ok': True,
                'synced_at': datetime.now().astimezone().strftime('%H:%M'),
                'ffmpeg_available': bool(resolve_ffmpeg_bin()),
                'projects': projects,
                'films': projects,
            })

        m_fb = re.fullmatch(r'/api/projects/([^/]+)/latest-feedback', path)
        if m_fb:
            slug = unquote(m_fb.group(1)).strip()
            fb = self.store.get_latest_feedback(slug)
            if not fb:
                return self._send_json({'ok': False, 'error': '未找到该项目'}, 404)
            return self._send_json(fb)

        m_proj = re.fullmatch(r'/api/project/([^/]+)', path)
        if m_proj:
            slug = unquote(m_proj.group(1)).strip()
            proj = self.store.get_project(slug)
            if not proj:
                return self._send_json({'ok': False, 'error': '未找到该项目'}, 404)
            return self._send_json({'ok': True, 'project': proj})

        if path == '/media':
            qs = parse_qs(parsed.query)
            raw = (qs.get('path') or [''])[0]
            mp = self.store.resolve_allowed_media(raw)
            if not mp:
                return self._send_json({'ok': False, 'error': 'media not found or outside allowed root'}, 404)
            try:
                stream_file_with_range(self, mp)
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                return
            except OSError:
                return self._send_json({'ok': False, 'error': 'media open failed'}, 404)
            return

        if path == '/' or path.startswith('/project/') or path.startswith('/film/'):
            slug = None
            if path.startswith('/project/'):
                slug = unquote(path[len('/project/'):]).strip('/')
            elif path.startswith('/film/'):
                slug = unquote(path[len('/film/'):]).strip('/')
            else:
                qs = parse_qs(parsed.query)
                q_proj = (qs.get('project') or [''])[0].strip()
                if q_proj:
                    slug = q_proj
            return self._send_html(self.store.page_shell(slug))

        return self._send_json({'ok': False, 'error': 'not found'}, 404)

    def do_POST(self) -> None:
        ok_req, err_code, err_msg = self._verify_write_request()
        if not ok_req:
            return self._send_json({'ok': False, 'error': err_msg}, err_code)

        parsed = urlparse(self.path)
        try:
            length = int(self.headers.get('Content-Length') or '0')
        except ValueError:
            return self._send_json({'ok': False, 'error': '非法 Content-Length'}, 400)
        if length < 0 or length > MAX_POST_BYTES:
            return self._send_json({'ok': False, 'error': '请求体过大'}, 413)

        try:
            body = json.loads(self.rfile.read(length).decode('utf-8') or '{}')
            if not isinstance(body, dict):
                raise ValueError('JSON 顶层必须为对象')
        except Exception as exc:
            return self._send_json({'ok': False, 'error': f'JSON 解析失败: {exc}'}, 400)

        try:
            if parsed.path == '/api/comments/save':
                slug = str(body.get('slug') or '').strip()
                raw_items = body.get('items')
                if not slug or not isinstance(raw_items, list):
                    return self._send_json({'ok': False, 'error': '缺少项目标识或批注数组'}, 400)
                res = self.store.save_comments(
                    slug,
                    str(body.get('version_id') or 'draft'),
                    str(body.get('version_label') or ''),
                    raw_items,
                )
                return self._send_json(res)

            if parsed.path == '/api/review/submit':
                slug = str(body.get('slug') or '').strip()
                if not slug:
                    return self._send_json({'ok': False, 'error': '缺少项目标识'}, 400)
                raw_items = body.get('items') if isinstance(body.get('items'), list) else []
                res = self.store.submit_review(
                    slug,
                    str(body.get('version_id') or 'draft'),
                    str(body.get('version_label') or ''),
                    str(body.get('decision') or '需修改'),
                    raw_items,
                )
                return self._send_json(res)

            if parsed.path == '/api/ensure-proxy':
                slug = str(body.get('slug') or '').strip()
                ver_id = str(body.get('version_id') or '').strip()
                if not slug or not ver_id:
                    return self._send_json({'ok': False, 'error': '缺少项目或版本标识'}, 400)
                res = self.store.ensure_proxy_for_version(slug, ver_id, force=True)
                return self._send_json(res)

            return self._send_json({'ok': False, 'error': 'unknown endpoint'}, 404)
        except KeyError as exc:
            return self._send_json({'ok': False, 'error': str(exc).strip("'")}, 404)
        except LookupError as exc:
            return self._send_json({'ok': False, 'error': str(exc)}, 409)
        except PermissionError as exc:
            return self._send_json({'ok': False, 'error': str(exc)}, 400)
        except FileNotFoundError as exc:
            return self._send_json({'ok': False, 'error': str(exc)}, 404)
        except RuntimeError as exc:
            return self._send_json({'ok': False, 'error': str(exc)}, 503)
        except Exception as exc:
            return self._send_json({'ok': False, 'error': str(exc)}, 400)


def create_server(config: ReviewConfig) -> WorkbenchHTTPServer:
    store = ReviewStore(config)
    return WorkbenchHTTPServer((config.host, config.port), ReviewWorkbenchHandler, store)


def run_server(config: ReviewConfig, *, open_browser: bool = False) -> None:
    srv = create_server(config)
    url = f'http://{config.host}:{config.port}'
    print(f'Video review workbench listening on {url}', flush=True)
    print(f'Watching directory: {config.root_dir}', flush=True)
    if open_browser:
        import webbrowser
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('\nShutting down video review workbench.', flush=True)
    finally:
        srv.server_close()
