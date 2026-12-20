"""Unified CLI for the local-first video review workbench."""
from __future__ import annotations

import argparse
import http.client
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Sequence
from urllib.parse import quote
import webbrowser

from . import __version__
from .proxy import ensure_review_proxy, generate_demo_videos, resolve_ffmpeg_bin
from .server import (
    DEFAULT_HOST,
    DEFAULT_PORT,
    REPO_ROOT,
    ReviewConfig,
    ReviewStore,
    VIDEO_EXTS,
    _atomic_write_text,
    _fmt_size,
    _now_local_iso,
    _read_json,
    default_workspace_dir,
    load_config,
    remove_waiter,
    run_server,
    upsert_waiter,
)
from .srt import srt_to_script_markdown


DEMO_SCRIPT_MD = """# 6 秒竖屏审片演示片

> 这是一个用于体验逐帧审片台的虚构演示脚本，无版权限制。在右栏「口播」Tab 点击任意时间码，即可直接跳转到对应画面。

| 镜号 | 时间码 | 口播/原话 | 画面动作与重点 |
|---|---|---|---|
| S01 | 00:00-00:02 | 先看前两秒，主标题区要稳住视线，不要贴近顶部状态栏。 | 顶部蓝色标题条入场，上方留出 11.5% 顶部安全区。 |
| S02 | 00:02-00:04 | 切到中段看动态色块和帧号步进，按左右方向键可以逐帧微调。 | 画面中部色块水平移动，同时显示精确时间码与帧号。 |
| S03 | 00:04-00:06 | 最后两秒重点检查底部主字幕区：V1 故意偏低，V2 已上移避开底部禁区。 | 按 C 键开启同帧双屏对照，再按 G 键叠加 9:16 安全区标尺。 |
"""


def _ensure_root_for_cli(cfg: ReviewConfig, *, explicit_dir: str | None, create_if_default: bool = True) -> bool:
    """Ensure workspace root exists when using default zero-config workspace."""
    if cfg.root_dir.is_dir():
        return True
    if create_if_default and not (explicit_dir and str(explicit_dir).strip()):
        cfg.root_dir.mkdir(parents=True, exist_ok=True)
        return True
    return False


def _check_server_health(host: str, port: int, timeout: float = 1.5) -> dict[str, Any] | None:
    conn: http.client.HTTPConnection | None = None
    try:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.request('GET', '/health', headers={'Host': f'{host}:{port}'})
        resp = conn.getresponse()
        raw = resp.read()
        if resp.status != 200:
            return None
        data = json.loads(raw.decode('utf-8'))
        if isinstance(data, dict) and data.get('ok') and data.get('service') == 'video-review':
            return data
        return None
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _ensure_background_server(cfg: ReviewConfig) -> dict[str, Any]:
    """Ensure a local video-review HTTP server is running on `cfg.host:cfg.port`."""
    base_url = f'http://{cfg.host}:{cfg.port}'
    existing = _check_server_health(cfg.host, cfg.port)
    if existing is not None:
        running_root = str(existing.get('root_dir') or '')
        warning = ''
        if running_root:
            try:
                if Path(running_root).resolve() != cfg.root_dir.resolve():
                    warning = (
                        f'端口 {cfg.port} 上已有审片台监听目录 {running_root}（与当前工作区 {cfg.root_dir} 不同）；'
                        '如需独立监听当前工作区，请改用其他 --port。'
                    )
            except OSError:
                pass
        return {
            'status': 'reused',
            'url': base_url,
            'pid': None,
            'root_dir': running_root or str(cfg.root_dir),
            'warning': warning,
        }

    log_dir = Path.home() / '.cache' / 'video-review'
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f'server-{cfg.port}.log'

    env = dict(os.environ)
    repo_str = str(REPO_ROOT)
    cur_pp = env.get('PYTHONPATH', '')
    if repo_str not in cur_pp.split(os.pathsep):
        env['PYTHONPATH'] = f'{repo_str}{os.pathsep}{cur_pp}' if cur_pp else repo_str

    cmd = [
        sys.executable,
        '-m',
        'video_review',
        'serve',
        '--dir',
        str(cfg.root_dir),
        '--host',
        cfg.host,
        '--port',
        str(cfg.port),
    ]

    with log_path.open('a', encoding='utf-8') as lf:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=lf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
            env=env,
        )

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            break
        health = _check_server_health(cfg.host, cfg.port, timeout=0.6)
        if health is not None:
            return {
                'status': 'started',
                'url': base_url,
                'pid': proc.pid,
                'root_dir': str(health.get('root_dir') or cfg.root_dir),
                'log_path': str(log_path),
                'warning': '',
            }
        time.sleep(0.15)

    return {
        'status': 'failed',
        'url': base_url,
        'pid': proc.pid if proc.poll() is None else None,
        'root_dir': str(cfg.root_dir),
        'log_path': str(log_path),
        'warning': f'后台审片服务未在 5 秒内通过健康检查，请查看日志：{log_path}',
    }


def _cmd_serve(args: argparse.Namespace) -> int:
    cfg = load_config(
        config_path=args.config,
        root_dir=args.dir,
        host=args.host,
        port=args.port,
    )
    if not _ensure_root_for_cli(cfg, explicit_dir=args.dir, create_if_default=True):
        sys.stderr.write(f'错误：目录不存在: {cfg.root_dir}\n')
        return 1
    run_server(cfg, open_browser=bool(args.open))
    return 0


def _cmd_pending(args: argparse.Namespace) -> int:
    cfg = load_config(config_path=args.config, root_dir=args.dir)
    if not _ensure_root_for_cli(cfg, explicit_dir=args.dir, create_if_default=True):
        sys.stderr.write(f'错误：目录不存在: {cfg.root_dir}\n')
        return 1
    store = ReviewStore(cfg)
    items = store.list_pending()
    if args.json:
        print(json.dumps({'ok': True, 'root_dir': str(cfg.root_dir), 'count': len(items), 'pending': items}, ensure_ascii=False, indent=2))
        return 0
    if not items:
        print('当前目录下没有待审或待返修项目。')
        return 0
    print(f'待审 / 待返修项目（共 {len(items)} 个，根目录：{cfg.root_dir}）：\n')
    for it in items:
        c = it['counts']
        ver_part = f' | 最新版：{it["latest_version"]}' if it['latest_version'] else ' | 暂无视频'
        cmt_part = (
            f' | 批注 {c["total"]} 条（通病 {c["film_wide"]} / 单点 {c["point"]} / 全局规则 {c["global_rule"]}）'
            if c['total']
            else ''
        )
        print(f'- {it["slug"]}（{it["title"]}）[{it["stage_badge"]}]{ver_part}{cmt_part}')
    return 0


def _cmd_handoff(args: argparse.Namespace) -> int:
    cfg = load_config(config_path=args.config, root_dir=args.dir)
    if not cfg.root_dir.is_dir():
        sys.stderr.write(f'错误：目录不存在: {cfg.root_dir}\n')
        return 1
    store = ReviewStore(cfg)
    fb = store.get_latest_feedback(args.slug)
    if not fb:
        sys.stderr.write(f'错误：未找到项目 `{args.slug}`（扫描目录：{cfg.root_dir}）\n')
        return 1
    if args.json:
        print(json.dumps(fb, ensure_ascii=False, indent=2))
        return 0
    md = fb.get('handoff_markdown') or ''
    if not md:
        print(f'项目 `{fb["slug"]}`（{fb["title"]}）当前暂无审片批注或提交记录。')
        return 0
    print(md)
    return 0


def _cmd_srt2script(args: argparse.Namespace) -> int:
    srt_path = Path(args.srt).expanduser()
    if not srt_path.is_file() or srt_path.is_symlink():
        sys.stderr.write(f'错误：字幕文件不存在或为符号链接: {srt_path}\n')
        return 1
    md = srt_to_script_markdown(
        srt_path.resolve(),
        title=args.title or '',
        merge_gap=args.merge_gap,
    )
    if args.output:
        out_path = Path(args.output).expanduser().resolve()
        _atomic_write_text(out_path, md)
        if args.json:
            print(json.dumps({'ok': True, 'srt': str(srt_path.resolve()), 'output': str(out_path)}, ensure_ascii=False, indent=2))
        else:
            print(f'已生成口播对照表：{out_path}')
    else:
        if args.json:
            print(json.dumps({'ok': True, 'srt': str(srt_path.resolve()), 'markdown': md}, ensure_ascii=False, indent=2))
        else:
            sys.stdout.write(md)
    return 0


def _cmd_register(args: argparse.Namespace) -> int:
    cfg = load_config(
        config_path=args.config,
        root_dir=args.dir,
        host=args.host,
        port=args.port,
    )
    cfg.root_dir.mkdir(parents=True, exist_ok=True)
    store = ReviewStore(cfg)

    try:
        reg = store.register_video(
            Path(args.video),
            project_slug=args.project or '',
            title=args.title or '',
            srt_path=Path(args.srt) if args.srt else None,
            script_path=Path(args.script) if args.script else None,
            copy_video=bool(args.copy),
            merge_gap=float(args.merge_gap),
        )
    except Exception as exc:
        sys.stderr.write(f'登记视频失败: {exc}\n')
        return 1

    server_info: dict[str, Any] = {
        'status': 'skipped',
        'url': f'http://{cfg.host}:{cfg.port}',
        'pid': None,
        'root_dir': str(cfg.root_dir),
        'warning': '',
    }
    if args.ensure_server:
        server_info = _ensure_background_server(cfg)

    review_url = f'http://{cfg.host}:{cfg.port}/?project={quote(reg["slug"])}'
    reg['review_url'] = review_url
    reg['server'] = server_info

    if args.open:
        try:
            webbrowser.open(review_url)
        except Exception:
            pass

    if args.json:
        print(json.dumps(reg, ensure_ascii=False, indent=2))
        return 0

    mode_label = {'in_place': '项目内原位使用', 'copied': '已复制到项目目录', 'external_ref': '零拷贝安全外部引用'}[reg['mode']]
    print(f'已登记项目：{reg["slug"]}（{reg["title"]}）')
    print(f'  视频模式：{mode_label} -> {reg["video_path"]}')
    if reg.get('script_path'):
        print(f'  口播脚本：{reg["script_path"]}')
    print(f'  直达审片：{review_url}')
    if server_info.get('warning'):
        print(f'  提示：{server_info["warning"]}')
    return 0


def _project_history_signature(proj_dir: Path) -> tuple[int, str, float, str, str, str]:
    hist = _read_json(proj_dir / '.review' / 'history.json', [])
    if not isinstance(hist, list) or not hist:
        return (0, '', 0.0, '', '', '')
    top = hist[0] if isinstance(hist[0], dict) else {}
    return (
        len(hist),
        str(top.get('submission_id') or ''),
        float(top.get('submitted_ts') or 0.0),
        str(top.get('submitted_at') or ''),
        str(top.get('decision') or ''),
        str(top.get('version_id') or ''),
    )


def _snapshot_submissions(store: ReviewStore, target_slug: str = '') -> dict[str, tuple[int, str, float, str, str, str]]:
    snaps: dict[str, tuple[int, str, float, str, str, str]] = {}
    for pdir, _shallow in store._discover_project_dirs():
        slug = pdir.name
        if target_slug and slug != target_slug:
            continue
        snaps[slug] = _project_history_signature(pdir)
    if target_slug and target_slug not in snaps:
        cand = store.root_dir / target_slug
        if cand.is_dir() and not cand.is_symlink():
            snaps[target_slug] = _project_history_signature(cand)
    return snaps


def wait_for_submission(
    cfg: ReviewConfig,
    *,
    slug: str = '',
    timeout_sec: float = 300.0,
    poll_interval: float = 0.4,
    heartbeat_interval: float = 2.0,
) -> dict[str, Any]:
    """Block until a new `/api/review/submit` arrives or timeout expires, maintaining waiter heartbeat."""
    cfg.root_dir.mkdir(parents=True, exist_ok=True)
    store = ReviewStore(cfg)
    target_slug = str(slug or '').strip()
    waiter_id = f'w-{os.getpid()}-{secrets.token_hex(4)}'
    started_iso = _now_local_iso()

    baseline = _snapshot_submissions(store, target_slug)
    stop_requested = False
    prev_handlers: dict[int, Any] = {}

    if threading.current_thread() is threading.main_thread():
        def _handle_signal(_signum: int, _frame: Any) -> None:
            nonlocal stop_requested
            stop_requested = True

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _handle_signal)
            except Exception:
                pass

    upsert_waiter(cfg.root_dir, waiter_id, target_slug, pid=os.getpid(), started_at=started_iso)
    last_hb = time.monotonic()
    deadline = time.monotonic() + max(0.0, float(timeout_sec))

    try:
        while not stop_requested:
            now_mono = time.monotonic()
            if now_mono - last_hb >= heartbeat_interval:
                upsert_waiter(cfg.root_dir, waiter_id, target_slug, pid=os.getpid(), started_at=started_iso)
                last_hb = now_mono

            current = _snapshot_submissions(store, target_slug)
            matched_slug = ''
            for s, sig_val in current.items():
                prev_sig = baseline.get(s, (0, '', 0.0, '', '', ''))
                if sig_val != prev_sig and sig_val[0] > 0:
                    matched_slug = s
                    break

            if matched_slug:
                fb = store.get_latest_feedback(matched_slug)
                if fb:
                    return {
                        'ok': True,
                        'status': 'submitted',
                        'slug': fb['slug'],
                        'title': fb['title'],
                        'decision': fb['decision'],
                        'version_id': fb['version_id'],
                        'version_label': fb['version_label'],
                        'submitted_at': fb['submitted_at'],
                        'counts': fb['counts'],
                        'comments': fb['items'],
                        'handoff_markdown': fb['handoff_markdown'],
                        'handoff_path': fb['handoff_path'],
                    }

            if now_mono >= deadline:
                break
            sleep_sec = min(poll_interval, max(0.02, deadline - now_mono))
            time.sleep(sleep_sec)

        if stop_requested:
            return {
                'ok': True,
                'status': 'interrupted',
                'slug': target_slug,
                'hint': '已中断审片等待并清理连接状态。',
            }

        slug_hint = target_slug or '<slug>'
        return {
            'ok': True,
            'status': 'timeout',
            'slug': target_slug,
            'timeout_sec': timeout_sec,
            'hint': (
                f'等待超时（{int(timeout_sec)} 秒内未收到新的审片提交）。'
                f'用户可继续在浏览器审片，提交后说「审完了」，再运行 python3 -m video_review handoff {slug_hint} 拉取返修单。'
            ),
        }
    finally:
        remove_waiter(cfg.root_dir, waiter_id)
        for sig, prev in prev_handlers.items():
            try:
                signal.signal(sig, prev)
            except Exception:
                pass


def _cmd_wait(args: argparse.Namespace) -> int:
    cfg = load_config(config_path=args.config, root_dir=args.dir)
    if not _ensure_root_for_cli(cfg, explicit_dir=args.dir, create_if_default=True):
        sys.stderr.write(f'错误：目录不存在: {cfg.root_dir}\n')
        return 1
    result = wait_for_submission(
        cfg,
        slug=args.slug or '',
        timeout_sec=float(args.timeout),
    )
    if args.format == 'markdown':
        if result.get('status') == 'submitted':
            print(result.get('handoff_markdown') or '')
        else:
            print(result.get('hint') or '')
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _cmd_proxy(args: argparse.Namespace) -> int:
    target = Path(args.target).expanduser().resolve()
    if not target.exists():
        sys.stderr.write(f'错误：目标不存在: {target}\n')
        return 1

    if target.is_file():
        video_path = target
        proj_dir = target.parent
    elif target.is_dir():
        candidates = sorted(
            [
                p for p in target.rglob('*')
                if p.is_file()
                and not p.is_symlink()
                and not p.name.startswith('.')
                and p.suffix.lower() in VIDEO_EXTS
                and '.review_proxies' not in p.parts
                and '.review540p' not in p.name.lower()
            ],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if not candidates:
            sys.stderr.write(f'错误：目录中未找到可转码的母片视频: {target}\n')
            return 1
        video_path = candidates[0]
        proj_dir = target
    else:
        sys.stderr.write(f'错误：不支持的目标类型: {target}\n')
        return 1

    try:
        res = ensure_review_proxy(
            video_path,
            project_dir=proj_dir,
            short_side=args.short_side,
            max_keep=args.max_keep,
            force=True if args.force else False,
        )
    except Exception as exc:
        sys.stderr.write(f'代理生成失败: {exc}\n')
        return 1

    if args.json:
        out = {
            'ok': True,
            'source': str(video_path),
            'proxy_path': str(res['proxy_path']),
            'reused': bool(res.get('reused')),
            'skipped_small': bool(res.get('skipped_small')),
            'size_bytes': int(res['size_bytes']),
            'size_label': _fmt_size(int(res['size_bytes'])),
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        status_note = '原片体积已足够轻量，直接复用' if res.get('skipped_small') else ('已复用缓存代理' if res.get('reused') else '已生成 540p 代理')
        print(f'{status_note}：{_fmt_size(int(res["size_bytes"]))}')
        print(f'路径：{res["proxy_path"]}')
    return 0


def _cmd_demo(args: argparse.Namespace) -> int:
    out_dir = Path(args.out).expanduser().resolve() if args.out else (REPO_ROOT / 'examples' / 'demo-short-video')
    out_dir.mkdir(parents=True, exist_ok=True)
    script_path = out_dir / 'script.md'
    if not script_path.exists() or args.overwrite_script:
        script_path.write_text(DEMO_SCRIPT_MD, encoding='utf-8')

    if not resolve_ffmpeg_bin():
        sys.stderr.write('未检测到本机 ffmpeg：已写入演示脚本 script.md，但未能生成 demo_v1.mp4 / demo_v2.mp4。\n')
        sys.stderr.write('安装 ffmpeg 后重新运行 `python3 -m video_review demo`，或直接把任意 .mp4 放入该目录。\n')
        return 1

    try:
        files = generate_demo_videos(out_dir)
    except Exception as exc:
        sys.stderr.write(f'生成演示视频失败: {exc}\n')
        return 1

    print(f'已生成演示项目：{out_dir}')
    for f in files:
        print(f'  - {f.name} ({_fmt_size(f.stat().st_size)})')
    print(f'  - {script_path.name}')
    print(f'\n运行体验：python3 -m video_review serve --dir "{out_dir.parent}" --open')
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog='python3 -m video_review',
        description='本地优先、Agent 就绪的视频逐帧审片台（纯 Python 标准库）',
    )
    ap.add_argument('--version', action='version', version=f'video-review {__version__}')
    sub = ap.add_subparsers(dest='cmd', required=True)

    p_serve = sub.add_parser('serve', help='启动本地逐帧审片 HTTP 服务')
    p_serve.add_argument('--dir', default=None, help=f'视频项目根目录或单个视频文件夹（默认 {default_workspace_dir()}）')
    p_serve.add_argument('--host', default=None, help=f'监听地址（默认 {DEFAULT_HOST}）')
    p_serve.add_argument('--port', type=int, default=None, help=f'监听端口（默认 {DEFAULT_PORT}）')
    p_serve.add_argument('--config', default=None, help='配置文件路径（默认自动识别当前目录 video-review config.json）')
    p_serve.add_argument('--open', action='store_true', help='启动后自动在浏览器中打开审片台')
    p_serve.set_defaults(func=_cmd_serve)

    p_register = sub.add_parser('register', help='将本地视频（和可选字幕/脚本）一键登记送审并确保审片台运行')
    p_register.add_argument('--video', required=True, help='视频文件路径（支持 mp4/mov/m4v/webm）')
    p_register.add_argument('--project', default=None, help='项目标识 slug（默认按视频文件名推导）')
    p_register.add_argument('--title', default=None, help='片名标题')
    p_register.add_argument('--srt', default=None, help='可选 .srt 字幕文件路径，自动转为口播对照表 script.md')
    p_register.add_argument('--script', default=None, help='可选已有脚本/分镜 Markdown 路径，复制到项目目录')
    p_register.add_argument('--copy', action='store_true', help='将外部视频复制到项目目录（默认零拷贝安全引用）')
    p_register.add_argument('--merge-gap', type=float, default=0.6, help='转换 .srt 时合并相邻字幕的最大间隔秒数（默认 0.6）')
    p_register.add_argument('--dir', default=None, help='审片工作区根目录')
    p_register.add_argument('--config', default=None, help='配置文件路径')
    p_register.add_argument('--host', default=None, help=f'审片台监听地址（默认 {DEFAULT_HOST}）')
    p_register.add_argument('--port', type=int, default=None, help=f'审片台端口（默认 {DEFAULT_PORT}）')
    p_register.add_argument('--ensure-server', dest='ensure_server', action='store_true', default=True, help='自动检测并后台拉起审片台服务（默认开启）')
    p_register.add_argument('--no-server', '--no-ensure-server', dest='ensure_server', action='store_false', help='仅登记项目，不自动检测或启动审片台服务')
    p_register.add_argument('--open', action='store_true', help='自动在浏览器打开直达审片页')
    p_register.add_argument('--json', action='store_true', help='以 JSON 格式输出登记结果')
    p_register.set_defaults(func=_cmd_register)

    p_wait = sub.add_parser('wait', help='实时等待用户在浏览器提交返修或定稿，并回流结构化返修包')
    p_wait.add_argument('slug', nargs='?', default='', help='可选：仅等待指定项目 slug；省略则监听工作区任意项目')
    p_wait.add_argument('--dir', default=None, help='审片工作区根目录')
    p_wait.add_argument('--config', default=None, help='配置文件路径')
    p_wait.add_argument('--timeout', type=float, default=300.0, help='最长等待秒数（默认 300，超时后优雅退出码 0）')
    p_wait.add_argument('--format', choices=('json', 'markdown'), default='json', help='输出格式（默认 json）')
    p_wait.set_defaults(func=_cmd_wait)

    p_srt = sub.add_parser('srt2script', help='将标准 .srt 字幕转为审片台右栏「口播」Tab 原生可跳帧 Markdown 表格')
    p_srt.add_argument('srt', help='输入 .srt 字幕文件路径')
    p_srt.add_argument('--output', '-o', default=None, help='输出 Markdown 文件路径（省略则打印到 stdout）')
    p_srt.add_argument('--title', default=None, help='自定义片名标题（默认使用字幕文件名）')
    p_srt.add_argument('--merge-gap', type=float, default=0.6, help='相邻字幕自动合并的最大间隔秒数（默认 0.6，设 0 禁用合并）')
    p_srt.add_argument('--json', action='store_true', help='以 JSON 格式输出结果')
    p_srt.set_defaults(func=_cmd_srt2script)

    p_pending = sub.add_parser('pending', help='列出所有待审或待返修的视频项目')
    p_pending.add_argument('--dir', default=None, help='视频项目根目录或单个视频文件夹路径')
    p_pending.add_argument('--config', default=None, help='配置文件路径')
    p_pending.add_argument('--json', action='store_true', help='以 JSON 格式输出')
    p_pending.set_defaults(func=_cmd_pending)

    p_handoff = sub.add_parser('handoff', help='输出指定项目的最新结构化返修单')
    p_handoff.add_argument('slug', help='项目标识（目录名）')
    p_handoff.add_argument('--dir', default=None, help='视频项目根目录或单个视频文件夹路径')
    p_handoff.add_argument('--config', default=None, help='配置文件路径')
    p_handoff.add_argument('--json', action='store_true', help='以 JSON 格式输出完整反馈数据')
    p_handoff.set_defaults(func=_cmd_handoff)

    p_proxy = sub.add_parser('proxy', help='为高码率视频或项目最新版本生成 540p 轻量审片代理')
    p_proxy.add_argument('target', help='视频文件路径或项目目录路径')
    p_proxy.add_argument('--short-side', type=int, default=540, help='短边缩放像素（默认 540）')
    p_proxy.add_argument('--max-keep', type=int, default=3, help='同项目最多保留最近几版代理（默认 3）')
    p_proxy.add_argument('--force', action='store_true', help='即使原片小于阈值也强制转码')
    p_proxy.add_argument('--json', action='store_true', help='以 JSON 格式输出结果')
    p_proxy.set_defaults(func=_cmd_proxy)

    p_demo = sub.add_parser('demo', help='生成 6 秒竖屏无版权演示项目（需本机安装 ffmpeg）')
    p_demo.add_argument('--out', default=None, help='输出目录（默认 ./examples/demo-short-video）')
    p_demo.add_argument('--overwrite-script', action='store_true', help='覆盖已有 script.md')
    p_demo.set_defaults(func=_cmd_demo)

    return ap


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == '__main__':
    raise SystemExit(main())
