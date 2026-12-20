"""Lightweight 540p frame-accurate proxy transcoder & demo generator.

Pure standard library; ffmpeg / ffprobe are optional runtime tools detected via
PATH (`shutil.which`) with common macOS / Linux fallbacks.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
from typing import Any

_PROXY_LOCK = threading.Lock()


def resolve_ffmpeg_bin() -> str | None:
    """Locate an executable ffmpeg binary, or return None if unavailable."""
    candidates = [
        shutil.which('ffmpeg') or '',
        '/opt/homebrew/bin/ffmpeg',
        '/usr/local/bin/ffmpeg',
        '/usr/bin/ffmpeg',
    ]
    for cand in candidates:
        if cand and Path(cand).is_file() and os.access(cand, os.X_OK):
            return cand
    return None


def resolve_ffprobe_bin() -> str | None:
    """Locate an executable ffprobe binary, or return None if unavailable."""
    candidates = [
        shutil.which('ffprobe') or '',
        '/opt/homebrew/bin/ffprobe',
        '/usr/local/bin/ffprobe',
        '/usr/bin/ffprobe',
    ]
    for cand in candidates:
        if cand and Path(cand).is_file() and os.access(cand, os.X_OK):
            return cand
    return None


def has_symlink_between(root: Path, target: Path) -> bool:
    """Return True if root, target, or any intermediate path component is a symlink."""
    if root.is_symlink() or target.is_symlink():
        return True
    try:
        rel = target.relative_to(root)
    except ValueError:
        return True
    cur = root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def probe_video_meta(video_path: Path) -> dict[str, Any]:
    """Probe basic video metadata (width, height, fps, duration) using ffprobe if available."""
    ffprobe = resolve_ffprobe_bin()
    if not ffprobe or not video_path.is_file() or video_path.is_symlink():
        return {}
    try:
        proc = subprocess.run(
            [
                ffprobe,
                '-v', 'error',
                '-select_streams', 'v:0',
                '-show_entries', 'stream=width,height,r_frame_rate,avg_frame_rate:format=duration',
                '-of', 'json',
                str(video_path),
            ],
            capture_output=True,
            text=True,
            timeout=8,
            check=True,
        )
        data = json.loads(proc.stdout or '{}')
        streams = data.get('streams') or []
        fmt = data.get('format') or {}
        out: dict[str, Any] = {}
        if streams and isinstance(streams[0], dict):
            s0 = streams[0]
            if s0.get('width'):
                out['width'] = int(s0['width'])
            if s0.get('height'):
                out['height'] = int(s0['height'])
            rate_str = str(s0.get('avg_frame_rate') or s0.get('r_frame_rate') or '')
            if '/' in rate_str:
                num, den = rate_str.split('/', 1)
                if float(den) > 0:
                    fps_val = float(num) / float(den)
                    if 1.0 <= fps_val <= 240.0:
                        out['fps'] = round(fps_val, 3)
        if fmt.get('duration'):
            dur = float(fmt['duration'])
            if dur >= 0:
                out['duration'] = round(dur, 3)
        return out
    except Exception:
        return {}


def _safe_proxy_stem(stem: str) -> str:
    """Keep canonical cut stem intact while removing path-unsafe control characters."""
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]', '_', stem).strip()
    return cleaned[:80] or 'video'


def ensure_review_proxy(
    source_video: Path,
    *,
    project_dir: Path | None = None,
    allowed_root: Path | None = None,
    allow_external_source: bool = False,
    short_side: int = 540,
    max_keep: int = 3,
    threshold_mb: int = 14,
    force: bool = False,
) -> dict[str, Any]:
    """Generate or reuse a lightweight short-side-540p frame-accurate review proxy.

    - Adapts automatically to both portrait (9:16) and landscape (16:9) aspect ratios.
    - Encodes with `-g 15 -keyint_min 15` (0.5s keyframes at 30fps) and `+faststart`
      for instant browser seeking and single-frame stepping.
    - Uses threading.Lock + fcntl.flock + atomic os.replace to prevent races.
    - Keeps only the newest `max_keep` proxies inside `<project_dir>/.review_proxies/`.
    """
    if not source_video.is_file() or source_video.is_symlink():
        raise FileNotFoundError(f'源视频不存在或为符号链接: {source_video}')

    src_real = source_video.resolve()
    if allowed_root is not None and not allow_external_source:
        root_real = allowed_root.resolve()
        if not src_real.is_relative_to(root_real) or has_symlink_between(root_real, src_real):
            raise ValueError('源视频不在允许的项目根目录范围内')

    src_stat = src_real.stat()
    if not force and src_stat.st_size <= max(0, threshold_mb) * 1024 * 1024:
        return {
            'proxy_path': src_real,
            'reused': True,
            'skipped_small': True,
            'size_bytes': src_stat.st_size,
        }

    ffmpeg_bin = resolve_ffmpeg_bin()
    if not ffmpeg_bin:
        raise RuntimeError(
            '未检测到本机 ffmpeg，无法生成 540p 轻量代理（安装后重启或重试即可；未安装 ffmpeg 仍可直接播放原画视频）。'
        )

    proj_root = (project_dir.resolve() if project_dir is not None else src_real.parent)
    if allowed_root is not None:
        root_real = allowed_root.resolve()
        if not proj_root.is_relative_to(root_real) or has_symlink_between(root_real, proj_root):
            raise ValueError('代理输出目录不在允许的项目根目录范围内')

    proxy_dir = proj_root / '.review_proxies'
    if proxy_dir.exists() and proxy_dir.is_symlink():
        raise ValueError(f'代理输出目录不允许为符号链接: {proxy_dir}')
    proxy_dir.mkdir(parents=True, exist_ok=True)

    sig = hashlib.sha1(f'{src_real.name}:{src_stat.st_size}:{int(src_stat.st_mtime)}'.encode('utf-8')).hexdigest()[:10]
    stem = _safe_proxy_stem(src_real.stem)
    proxy_path = proxy_dir / f'{stem}.{sig}.review540p.mp4'

    short_px = max(240, min(1080, int(short_side)))
    # Portrait (iw < ih): width = min(short_px, iw), height = -2
    # Landscape/Square (iw >= ih): width = -2, height = min(short_px, ih)
    scale_expr = (
        f"scale=w='if(lt(iw,ih),min({short_px},iw),-2)'"
        f":h='if(lt(iw,ih),-2,min({short_px},ih))'"
    )

    lock_file = proxy_dir / '.proxy.lock'
    with _PROXY_LOCK, lock_file.open('w', encoding='utf-8') as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        if proxy_path.is_file() and not proxy_path.is_symlink() and proxy_path.stat().st_size > 4096:
            os.utime(proxy_path, None)
            return {
                'proxy_path': proxy_path,
                'reused': True,
                'skipped_small': False,
                'size_bytes': proxy_path.stat().st_size,
            }

        fd, tmp_name = tempfile.mkstemp(dir=str(proxy_dir), prefix='.transcode-', suffix='.mp4')
        os.close(fd)
        tmp_out = Path(tmp_name)
        try:
            cmd = [
                ffmpeg_bin,
                '-y',
                '-hide_banner',
                '-loglevel', 'error',
                '-i', str(src_real),
                '-vf', scale_expr,
                '-r', '30',
                '-c:v', 'libx264',
                '-preset', 'veryfast',
                '-crf', '28',
                '-g', '15',
                '-keyint_min', '15',
                '-pix_fmt', 'yuv420p',
                '-c:a', 'aac',
                '-b:a', '96k',
                '-movflags', '+faststart',
                str(tmp_out),
            ]
            subprocess.run(cmd, check=True, timeout=300, capture_output=True, text=True)
            if not tmp_out.is_file() or tmp_out.stat().st_size < 1024:
                raise RuntimeError('转码输出文件异常过小')
            os.replace(tmp_out, proxy_path)
        except subprocess.CalledProcessError as exc:
            err_detail = (exc.stderr or exc.stdout or str(exc)).strip()[:240]
            raise RuntimeError(f'ffmpeg 转码失败: {err_detail}') from exc
        finally:
            if tmp_out.exists():
                tmp_out.unlink(missing_ok=True)

        keep_n = max(1, int(max_keep))
        proxies = sorted(
            [p for p in proxy_dir.glob('*.review540p.mp4') if not p.name.startswith('._') and not p.is_symlink()],
            key=lambda x: x.stat().st_mtime,
            reverse=True,
        )
        for old_p in proxies[keep_n:]:
            old_p.unlink(missing_ok=True)

    return {
        'proxy_path': proxy_path,
        'reused': False,
        'skipped_small': False,
        'size_bytes': proxy_path.stat().st_size,
    }


def _find_demo_font() -> str:
    """Return a clean system font path for ffmpeg drawtext, or empty string if unavailable."""
    candidates = [
        '/System/Library/Fonts/Supplemental/Arial.ttf',
        '/System/Library/Fonts/Helvetica.ttc',
        '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
        '/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf',
    ]
    for p in candidates:
        if Path(p).is_file():
            return p
    return ''


def generate_demo_videos(target_dir: Path) -> list[Path]:
    """Generate two tiny (<150KB each) 6-second 540x960 30fps demo clips for instant testing.

    Creates `demo_v1.mp4` and `demo_v2.mp4` with distinct visual cues so users can
    immediately try frame stepping, coordinate pinning, safe-zone overlays, and
    side-by-side version comparison (`C`).
    """
    ffmpeg_bin = resolve_ffmpeg_bin()
    if not ffmpeg_bin:
        raise RuntimeError('未检测到 ffmpeg，无法自动生成演示视频（可直接把你自己的 .mp4 放入目录审片）。')

    target_dir.mkdir(parents=True, exist_ok=True)
    font_path = _find_demo_font()
    font_opt = f"fontfile='{font_path}':" if font_path else ''

    specs = [
        (
            'demo_v1.mp4',
            'color=c=#141A24:s=540x960:r=30:d=6',
            '#2563EB',
            'DEMO V1  ROUGH CUT',
            'CHECK SUBTITLE ZONE (BOTTOM)',
            '440',
            0,
        ),
        (
            'demo_v2.mp4',
            'color=c=#122026:s=540x960:r=30:d=6',
            '#10B981',
            'DEMO V2  REVISED',
            'SUBTITLE LIFTED + SAFE MARGIN',
            '523.25',
            2,
        ),
    ]

    outputs: list[Path] = []
    base_mtime = int(os.path.getmtime(target_dir)) if target_dir.exists() else 0
    for idx, (fname, bg_src, accent, title_txt, sub_txt, tone_hz, offset_sec) in enumerate(specs):
        out_path = target_dir / fname
        # Animated progress bar + moving marker + safe-zone sample card + running timer
        box_y = 740 if idx == 0 else 650
        vf_parts = [
            f"drawbox=x=36:y=110:w=468:h=72:color={accent}@0.25:t=fill",
            f"drawbox=x=36:y=110:w=468:h=72:color={accent}@0.9:t=2",
            f"drawbox=x=48:y={box_y}:w=444:h=86:color=#0B0C0F@0.75:t=fill",
            f"drawbox=x=48:y={box_y}:w=444:h=86:color=#FBBF24@0.85:t=2",
            f"drawbox=x='48+mod(t*74,380)':y=420:w=64:h=64:color={accent}@0.9:t=fill",
            "drawbox=x=36:y=890:w=468:h=10:color=#FFFFFF@0.2:t=fill",
            f"drawbox=x=36:y=890:w='max(4,min(468,468*t/6))':h=10:color={accent}:t=fill",
        ]
        # Check if drawtext filter is supported
        has_drawtext = False
        try:
            chk = subprocess.run(
                [ffmpeg_bin, '-hide_banner', '-filters'],
                capture_output=True,
                text=True,
                timeout=5,
            )
            has_drawtext = ' drawtext ' in (chk.stdout or '')
        except Exception:
            has_drawtext = False

        if has_drawtext:
            vf_parts.extend([
                f"drawtext={font_opt}text='{title_txt}':fontcolor=#ECEFF4:fontsize=26:x=(w-text_w)/2:y=133",
                f"drawtext={font_opt}text='%{{pts\\:hms}}':fontcolor=#ECEFF4:fontsize=44:x=(w-text_w)/2:y=310",
                f"drawtext={font_opt}text='FRAME %{{n}}':fontcolor=#94A3B8:fontsize=22:x=(w-text_w)/2:y=368",
                f"drawtext={font_opt}text='{sub_txt}':fontcolor=#FDE68A:fontsize=20:x=(w-text_w)/2:y={box_y + 32}",
            ])

        vf = ','.join(vf_parts)
        cmd = [
            ffmpeg_bin,
            '-y',
            '-hide_banner',
            '-loglevel', 'error',
            '-f', 'lavfi',
            '-i', bg_src,
            '-f', 'lavfi',
            '-i', f'sine=frequency={tone_hz}:sample_rate=44100:duration=6',
            '-vf', vf,
            '-af', 'volume=0.05',
            '-c:v', 'libx264',
            '-preset', 'veryfast',
            '-crf', '34',
            '-g', '15',
            '-keyint_min', '15',
            '-pix_fmt', 'yuv420p',
            '-c:a', 'aac',
            '-b:a', '32k',
            '-movflags', '+faststart',
            str(out_path),
        ]
        subprocess.run(cmd, check=True, timeout=60, capture_output=True, text=True)
        if base_mtime:
            os.utime(out_path, (base_mtime + offset_sec, base_mtime + offset_sec))
        outputs.append(out_path)

    return outputs
