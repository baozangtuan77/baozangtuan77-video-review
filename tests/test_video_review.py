"""Comprehensive unit and HTTP integration tests for video_review."""
from __future__ import annotations

import http.client
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from video_review import cli, proxy, srt
from video_review.server import (
    REPO_ROOT,
    ReviewConfig,
    ReviewStore,
    create_server,
    load_config,
    parse_shots_from_markdown,
    read_agent_status,
    sanitize_comment_item,
    upsert_waiter,
)


def _write_dummy_mp4(path: Path, payload: bytes | None = None, mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = payload if payload is not None else (b'\x00\x00\x00\x18ftypmp42' + b'A' * 2048)
    path.write_bytes(data)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


class _TestServerMixin:
    def start_test_server(self, root_dir: Path, **kwargs):
        cfg = ReviewConfig(
            root_dir=root_dir,
            host='127.0.0.1',
            port=0,
            csrf_token='test-csrf-token-1234567890abcdef',
            **kwargs,
        )
        srv = create_server(cfg)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        return srv, port, cfg.csrf_token

    def http_request(
        self,
        port: int,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | str | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        hdrs = {'Host': f'127.0.0.1:{port}'}
        if headers:
            hdrs.update(headers)
        if isinstance(body, str):
            body = body.encode('utf-8')
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        resp_hdrs = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, resp_hdrs, data


class TestMediaStreamingAndSecurity(unittest.TestCase, _TestServerMixin):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.proj = self.root / 'proj-alpha'
        self.media = _write_dummy_mp4(self.proj / 'cut_v1.mp4', payload=bytes(range(256)) * 16)
        self.outside = Path(tempfile.mkstemp(suffix='.mp4')[1])
        self.outside.write_bytes(b'SECRET_OUTSIDE_FILE')
        self.srv, self.port, self.token = self.start_test_server(self.root)

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.outside.unlink(missing_ok=True)
        self.tmp.cleanup()

    def test_http_206_single_range_and_416(self) -> None:
        from urllib.parse import quote
        qpath = f'/media?path={quote(str(self.media))}'

        # Full 200
        status, hdrs, data = self.http_request(self.port, 'GET', qpath)
        self.assertEqual(status, 200)
        self.assertEqual(hdrs.get('x-content-type-options'), 'nosniff')
        self.assertEqual(hdrs.get('accept-ranges'), 'bytes')
        self.assertEqual(len(data), 4096)

        # Single byte range
        status, hdrs, data = self.http_request(self.port, 'GET', qpath, headers={'Range': 'bytes=10-29'})
        self.assertEqual(status, 206)
        self.assertEqual(hdrs.get('content-range'), 'bytes 10-29/4096')
        self.assertEqual(len(data), 20)
        self.assertEqual(data, bytes(range(10, 30)))

        # Suffix byte range
        status, hdrs, data = self.http_request(self.port, 'GET', qpath, headers={'Range': 'bytes=-16'})
        self.assertEqual(status, 206)
        self.assertEqual(hdrs.get('content-range'), 'bytes 4080-4095/4096')
        self.assertEqual(len(data), 16)

        # Multi-range must be rejected with 416
        status, hdrs, _ = self.http_request(self.port, 'GET', qpath, headers={'Range': 'bytes=0-10,20-30'})
        self.assertEqual(status, 416)
        self.assertEqual(hdrs.get('content-range'), 'bytes */4096')

        # Malformed bytes=- must be 416
        status, _, _ = self.http_request(self.port, 'GET', qpath, headers={'Range': 'bytes=-'})
        self.assertEqual(status, 416)

        # Start >= file_size must be 416
        status, _, _ = self.http_request(self.port, 'GET', qpath, headers={'Range': 'bytes=99999-'})
        self.assertEqual(status, 416)

    def test_symlink_and_outside_and_html_blocked(self) -> None:
        from urllib.parse import quote

        # Symlink pointing outside root
        sym_file = self.proj / 'escape.mp4'
        sym_file.symlink_to(self.outside)
        status, _, _ = self.http_request(self.port, 'GET', f'/media?path={quote(str(sym_file))}')
        self.assertEqual(status, 404)

        # Symlinked directory pointing outside
        sym_dir = self.proj / 'escape_dir'
        sym_dir.symlink_to(self.outside.parent)
        status, _, _ = self.http_request(self.port, 'GET', f'/media?path={quote(str(sym_dir / self.outside.name))}')
        self.assertEqual(status, 404)

        # Direct outside path
        status, _, _ = self.http_request(self.port, 'GET', f'/media?path={quote(str(self.outside))}')
        self.assertEqual(status, 404)

        # Active HTML/SVG files strictly forbidden on /media
        bad_svg = self.proj / 'xss.svg'
        bad_svg.write_text('<svg/>', encoding='utf-8')
        status, _, _ = self.http_request(self.port, 'GET', f'/media?path={quote(str(bad_svg))}')
        self.assertEqual(status, 404)

    def test_host_origin_csrf_guards(self) -> None:
        # Bad Host on GET
        status, _, _ = self.http_request(self.port, 'GET', '/health', headers={'Host': 'evil.example.com'})
        self.assertEqual(status, 403)

        payload = json.dumps({'slug': 'proj-alpha', 'version_id': 'draft', 'items': []})
        # Missing CSRF token
        status, _, _ = self.http_request(
            self.port, 'POST', '/api/comments/save',
            headers={'Content-Type': 'application/json'},
            body=payload,
        )
        self.assertEqual(status, 403)

        # Cross-origin POST rejected even with valid CSRF token
        status, _, _ = self.http_request(
            self.port, 'POST', '/api/comments/save',
            headers={
                'Content-Type': 'application/json',
                'X-Workbench-Token': self.token,
                'Origin': 'http://evil.example.com',
            },
            body=payload,
        )
        self.assertEqual(status, 403)

        # Wrong Content-Type rejected with 415
        status, _, _ = self.http_request(
            self.port, 'POST', '/api/comments/save',
            headers={
                'Content-Type': 'text/plain',
                'X-Workbench-Token': self.token,
            },
            body=payload,
        )
        self.assertEqual(status, 415)

        # Valid POST succeeds
        status, _, raw = self.http_request(
            self.port, 'POST', '/api/comments/save',
            headers={
                'Content-Type': 'application/json',
                'X-Workbench-Token': self.token,
                'Origin': f'http://127.0.0.1:{self.port}',
            },
            body=payload,
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw)['ok'])


class TestProjectDiscoveryAndVersionMerging(unittest.TestCase):
    def test_single_folder_mode_and_script_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / 'my-single-video'
            root.mkdir()
            now = time.time()
            _write_dummy_mp4(root / 'cut_v1.mp4', mtime=now - 10)
            _write_dummy_mp4(root / 'cut_v2.mp4', mtime=now)
            (root / 'script.md').write_text(
                '# 测试单文件夹项目\n\n'
                '| 镜号 | 时间码 | 口播/原话 | 画面动作 |\n'
                '|---|---|---|---|\n'
                '| S01 | 00:00-00:03 | 开场第一句 | 标题渐入 |\n'
                '| S02 | 00:03-00:06 | 第二段要点 | 放大特写 |\n',
                encoding='utf-8',
            )
            store = ReviewStore(ReviewConfig(root_dir=root))
            projects = store.collect_projects()
            self.assertEqual(len(projects), 1)
            p = projects[0]
            self.assertEqual(p['slug'], 'my-single-video')
            self.assertEqual(p['title'], '测试单文件夹项目')
            self.assertEqual(len(p['versions']), 2)
            self.assertEqual(p['versions'][0]['name'], 'cut_v2')
            self.assertEqual(p['versions'][1]['name'], 'cut_v1')
            self.assertEqual(len(p['shots']), 2)
            self.assertEqual(p['shots'][1]['sec'], 3.0)

    def test_multi_project_mode_and_proxy_merge_preserves_version_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p1 = root / 'ep01-intro'
            p2 = root / 'ep02-outro'
            now = time.time()
            _write_dummy_mp4(p1 / 'ep01_v1.mp4', payload=b'0' * 4096, mtime=now)
            _write_dummy_mp4(p2 / 'ep02_v1.mov', payload=b'1' * 4096, mtime=now)

            store = ReviewStore(ReviewConfig(root_dir=root))
            projs = store.collect_projects()
            self.assertEqual({p['slug'] for p in projs}, {'ep01-intro', 'ep02-outro'})

            ep1_before = store.get_project('ep01-intro')
            assert ep1_before is not None
            vid_before = ep1_before['versions'][0]['id']
            self.assertEqual(ep1_before['versions'][0]['hd_path'], '')

            # Save a comment on the master version
            store.save_comments('ep01-intro', vid_before, 'ep01_v1', [
                {'timestamp_sec': 1.2, 'scope': 'point', 'content': '字幕左移 20px'}
            ])

            # Now simulate generating a 540p proxy inside .review_proxies/
            _write_dummy_mp4(
                p1 / '.review_proxies' / 'ep01_v1.abcdef1234.review540p.mp4',
                payload=b'P' * 1024,
                mtime=now + 5,
            )

            ep1_after = store.get_project('ep01-intro')
            assert ep1_after is not None
            # Merged into 1 logical version, version_id identical, comments preserved, hd_path points to master
            self.assertEqual(len(ep1_after['versions']), 1)
            ver = ep1_after['versions'][0]
            self.assertEqual(ver['id'], vid_before)
            self.assertIn('.review540p.mp4', ver['path'])
            self.assertTrue(ver['hd_path'].endswith('ep01_v1.mp4'))
            self.assertEqual(len(ep1_after['comments_by_version'][vid_before]), 1)


class TestNormalizedCoordinatesAndReviewFlow(unittest.TestCase, _TestServerMixin):
    def test_sanitize_portrait_landscape_and_legacy_pins(self) -> None:
        # Landscape 1920x1080 normalized pin
        c_land = sanitize_comment_item({
            'timestamp_sec': 4.25,
            'frame_no': 128,
            'pin': {'x_norm': 0.5, 'y_norm': 0.25, 'canvas': [1920, 1080]},
            'scope': 'point',
            'content': '横屏居中偏上调整',
        }, 1)
        assert c_land is not None
        self.assertEqual(c_land['pin'], {'x_norm': 0.5, 'y_norm': 0.25, 'x': 960, 'y': 270, 'canvas': [1920, 1080]})

        # Portrait 540x960 normalized pin with out-of-bounds clamped
        c_port = sanitize_comment_item({
            'timestamp_sec': 1.0,
            'pin': {'x_norm': 1.5, 'y_norm': -0.2, 'canvas': [540, 960]},
            'content': '边界测试',
        }, 2)
        assert c_port is not None
        self.assertEqual(c_port['pin'], {'x_norm': 1.0, 'y_norm': 0.0, 'x': 540, 'y': 0, 'canvas': [540, 960]})

        # Legacy pixel-only pin defaults to 1080x1920 and derives x_norm/y_norm
        c_old = sanitize_comment_item({
            'timestamp_sec': 2.0,
            'pin': {'x': 540, 'y': 960},
            'content': '兼容旧坐标',
        }, 3)
        assert c_old is not None
        self.assertEqual(c_old['pin']['x_norm'], 0.5)
        self.assertEqual(c_old['pin']['y_norm'], 0.5)
        self.assertEqual(c_old['pin']['canvas'], [1080, 1920])

    def test_submit_three_tier_handoff_hook_and_history_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = root / 'demo-clip'
            now = time.time()
            _write_dummy_mp4(proj / 'clip_v1.mp4', mtime=now - 10)
            _write_dummy_mp4(proj / 'clip_v2.mp4', mtime=now)
            hook_out = root / 'hook_env.txt'

            srv, port, token = self.start_test_server(
                root,
                on_submit_cmd=f'printf "%s|%s" "$VIDEO_REVIEW_SLUG" "$VIDEO_REVIEW_DECISION" > "{hook_out}"',
            )
            try:
                # Fetch projects
                st, _, raw = self.http_request(port, 'GET', '/api/projects')
                self.assertEqual(st, 200)
                projs = json.loads(raw)['projects']
                v_latest = projs[0]['versions'][0]
                v_older = projs[0]['versions'][1]
                self.assertEqual(v_latest['name'], 'clip_v2')

                hdrs = {
                    'Content-Type': 'application/json',
                    'X-Workbench-Token': token,
                }

                # Historical version approval MUST be blocked (400)
                st_hist, _, raw_hist = self.http_request(
                    port, 'POST', '/api/review/submit', headers=hdrs,
                    body=json.dumps({
                        'slug': 'demo-clip',
                        'version_id': v_older['id'],
                        'version_label': v_older['label'],
                        'decision': '定稿通过',
                        'items': [],
                    }),
                )
                self.assertEqual(st_hist, 400)
                self.assertFalse(json.loads(raw_hist)['ok'])

                # Submit 3-tier revision on latest version
                items = [
                    {
                        'id': 'CMT-1',
                        'timestamp_sec': 1.5,
                        'frame_no': 45,
                        'pin': {'x_norm': 0.5, 'y_norm': 0.8, 'canvas': [1920, 1080]},
                        'scope': 'point',
                        'category': '花字字幕',
                        'content': '此处标题上移 30px',
                    },
                    {
                        'id': 'CMT-2',
                        'timestamp_sec': 3.0,
                        'frame_no': 90,
                        'scope': 'film_wide',
                        'category': 'BGM/音效',
                        'content': '全片 BGM 人声段再压低 3dB',
                    },
                    {
                        'id': 'CMT-3',
                        'timestamp_sec': 4.0,
                        'frame_no': 120,
                        'scope': 'global_rule',
                        'global_target': 'editing-rules.md#字幕安全区',
                        'category': '画面构图',
                        'content': '以后横屏字幕统一放在 82% 安全线以上',
                    },
                ]
                st_sub, _, raw_sub = self.http_request(
                    port, 'POST', '/api/review/submit', headers=hdrs,
                    body=json.dumps({
                        'slug': 'demo-clip',
                        'version_id': v_latest['id'],
                        'version_label': v_latest['label'],
                        'decision': '需修改',
                        'items': items,
                    }),
                )
                self.assertEqual(st_sub, 200)
                sub = json.loads(raw_sub)
                self.assertTrue(sub['ok'])
                self.assertTrue(Path(sub['handoff_path']).is_file())
                handoff_txt = Path(sub['handoff_path']).read_text(encoding='utf-8')
                self.assertIn('一、本片通病', handoff_txt)
                self.assertIn('全片 BGM 人声段再压低 3dB', handoff_txt)
                self.assertIn('二、逐帧单点修改', handoff_txt)
                self.assertIn('1920×1080坐标(960,864) / 归一化(0.50,0.80)', handoff_txt)
                self.assertIn('三、沉淀跨片全局规则', handoff_txt)
                self.assertIn('editing-rules.md#字幕安全区', handoff_txt)

                # Verify on_submit_cmd hook ran
                self.assertTrue(hook_out.is_file())
                self.assertEqual(hook_out.read_text(encoding='utf-8'), 'demo-clip|需修改')

                # Verify schema v2.1 persisted
                ver_doc = json.loads(Path(sub['saved_path']).read_text(encoding='utf-8'))
                self.assertEqual(ver_doc['schema_version'], '2.1')

                # Verify GET /api/projects/<slug>/latest-feedback
                st_fb, _, raw_fb = self.http_request(port, 'GET', '/api/projects/demo-clip/latest-feedback')
                self.assertEqual(st_fb, 200)
                fb = json.loads(raw_fb)
                self.assertEqual(fb['counts'], {'total': 3, 'film_wide': 1, 'point': 1, 'global_rule': 1})
                self.assertIn('1920×1080坐标(960,864)', fb['handoff_markdown'])

                # Verify CLI `pending` & `handoff`
                buf_p = io.StringIO()
                with mock.patch('sys.stdout', buf_p):
                    rc = cli.main(['pending', '--dir', str(root), '--json'])
                self.assertEqual(rc, 0)
                pending_json = json.loads(buf_p.getvalue())
                self.assertEqual(pending_json['count'], 1)
                self.assertEqual(pending_json['pending'][0]['slug'], 'demo-clip')

                buf_h = io.StringIO()
                with mock.patch('sys.stdout', buf_h):
                    rc = cli.main(['handoff', 'demo-clip', '--dir', str(root)])
                self.assertEqual(rc, 0)
                self.assertIn('此处标题上移 30px', buf_h.getvalue())

                # Approve latest version -> should disappear from pending
                st_ok, _, raw_ok = self.http_request(
                    port, 'POST', '/api/review/submit', headers=hdrs,
                    body=json.dumps({
                        'slug': 'demo-clip',
                        'version_id': v_latest['id'],
                        'version_label': v_latest['label'],
                        'decision': '定稿通过',
                        'items': [],
                    }),
                )
                self.assertEqual(st_ok, 200)
                self.assertTrue(json.loads(raw_ok)['ok'])

                buf_p2 = io.StringIO()
                with mock.patch('sys.stdout', buf_p2):
                    rc = cli.main(['pending', '--dir', str(root), '--json'])
                self.assertEqual(rc, 0)
                self.assertEqual(json.loads(buf_p2.getvalue())['count'], 0)
            finally:
                srv.shutdown()
                srv.server_close()


class TestProxyEngineAndDesensitization(unittest.TestCase):
    def test_proxy_graceful_error_without_ffmpeg(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = _write_dummy_mp4(Path(td) / 'big_video.mp4')
            with mock.patch('video_review.proxy.resolve_ffmpeg_bin', return_value=None):
                with self.assertRaises(RuntimeError) as ctx:
                    proxy.ensure_review_proxy(src, force=True)
                self.assertIn('ffmpeg', str(ctx.exception))

    def test_proxy_real_transcode_if_ffmpeg_available(self) -> None:
        if not proxy.resolve_ffmpeg_bin():
            self.skipTest('ffmpeg not installed')
        demo_v1 = REPO_ROOT / 'examples' / 'demo-short-video' / 'demo_v1.mp4'
        if not demo_v1.is_file():
            self.skipTest('demo_v1.mp4 not present')
        with tempfile.TemporaryDirectory() as td:
            proj = Path(td) / 'clip'
            proj.mkdir()
            copied = proj / 'clip_v1.mp4'
            copied.write_bytes(demo_v1.read_bytes())
            res = proxy.ensure_review_proxy(copied, project_dir=proj, allowed_root=Path(td), max_keep=2, force=True)
            out_p = Path(res['proxy_path'])
            self.assertTrue(out_p.is_file())
            self.assertIn('.review_proxies', out_p.parts)
            self.assertTrue(out_p.name.endswith('.review540p.mp4'))
            meta = proxy.probe_video_meta(out_p)
            if meta:
                self.assertEqual(meta.get('width'), 540)
                self.assertEqual(meta.get('height'), 960)

    def test_repository_open_source_hygiene(self) -> None:
        # Generic open-source hygiene patterns (no personal or internal literals).
        forbidden_regexes = [
            (r'(?:/Users/|/home/|C:\\Users\\)[A-Za-z0-9._-]+', 'hardcoded user home path'),
            (r'/Volumes/[A-Za-z0-9._-]+', 'hardcoded external volume path'),
            (r'\b(?:sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})\b', 'secret token'),
            (r'https?://[a-z0-9-]+\.feishu\.cn/', 'hardcoded workspace url'),
        ]

        scan_exts = {'.py', '.html', '.css', '.js', '.md', '.json', '.sh'}
        hits: list[str] = []
        for path in REPO_ROOT.rglob('*'):
            if not path.is_file() or '.git' in path.parts or '__pycache__' in path.parts:
                continue
            if path.suffix.lower() not in scan_exts:
                continue
            if path.resolve() == Path(__file__).resolve():
                continue
            text = path.read_text(encoding='utf-8', errors='ignore')
            rel = str(path.relative_to(REPO_ROOT))
            for pattern, label in forbidden_regexes:
                if re.search(pattern, text):
                    hits.append(f'{rel}: matched {label}')
        self.assertEqual(hits, [], f'Open-source hygiene violations detected: {hits}')

    def test_parse_shots_fallback_bullets(self) -> None:
        shots = parse_shots_from_markdown('- 00:01.5 [S01] 开场打招呼\n- 00:04.0 [S02] 结尾引导\n')
        self.assertEqual(len(shots), 2)
        self.assertEqual(shots[0]['sec'], 1.5)
        self.assertEqual(shots[1]['id'], 'S02')

    def test_hooks_shell_syntax_and_executable(self) -> None:
        hooks_dir = REPO_ROOT / 'hooks'
        expected = {'claude-code-auto.sh', 'codex-auto.sh', 'webhook-notify.sh'}
        found = {p.name for p in hooks_dir.glob('*.sh')}
        self.assertTrue(expected.issubset(found), f'Missing hook scripts: {expected - found}')
        for name in sorted(expected):
            script = hooks_dir / name
            self.assertTrue(os.access(script, os.X_OK), f'Hook script not executable: {script}')
            proc = subprocess.run(['bash', '-n', str(script)], capture_output=True, text=True, timeout=10)
            self.assertEqual(proc.returncode, 0, f'bash -n failed for {name}: {proc.stderr}')


class TestDefaultWorkspaceSrtRegisterAndRealtimeWait(unittest.TestCase, _TestServerMixin):
    def test_default_workspace_resolution_priority(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            fake_home = base / 'home'
            fake_home.mkdir()
            work_cwd = base / 'cwd'
            work_cwd.mkdir()
            env_ws = base / 'env-ws'
            env_ws.mkdir()
            cli_ws = base / 'cli-ws'
            cli_ws.mkdir()

            orig_cwd = Path.cwd()
            try:
                os.chdir(work_cwd)
                with mock.patch.dict(os.environ, {'HOME': str(fake_home)}, clear=False):
                    os.environ.pop('VIDEO_REVIEW_DIR', None)

                    # 1) Unrelated config.json in cwd -> ignored, falls back to ~/.video-review/workspace
                    (work_cwd / 'config.json').write_text('{"name": "unrelated-app", "port": 3000}', encoding='utf-8')
                    cfg_default = load_config()
                    self.assertEqual(cfg_default.root_dir, (fake_home / '.video-review' / 'workspace').resolve())

                    # 2) Valid video-review config.json in cwd -> used
                    (work_cwd / 'config.json').write_text(
                        json.dumps({'default_aspect': '16:9'}),
                        encoding='utf-8',
                    )
                    cfg_cwd = load_config()
                    self.assertEqual(cfg_cwd.root_dir, work_cwd.resolve())
                    self.assertEqual(cfg_cwd.default_aspect, '16:9')

                    # 3) VIDEO_REVIEW_DIR env overrides cwd config.json root
                    with mock.patch.dict(os.environ, {'VIDEO_REVIEW_DIR': str(env_ws)}, clear=False):
                        cfg_env = load_config()
                        self.assertEqual(cfg_env.root_dir, env_ws.resolve())

                        # 4) Explicit --dir overrides VIDEO_REVIEW_DIR
                        cfg_cli = load_config(root_dir=cli_ws)
                        self.assertEqual(cfg_cli.root_dir, cli_ws.resolve())
            finally:
                os.chdir(orig_cwd)

    def test_srt2script_bom_crlf_html_merge_and_parse_shots(self) -> None:
        raw_srt = (
            '\ufeff1\r\n'
            '00:00:00,000 --> 00:00:01,500\r\n'
            '{\\an8}<i>第一句开场</i>\r\n'
            '第二行补充\r\n'
            '\r\n'
            '2\r\n'
            '00:00:01,900 --> 00:00:03,200\r\n'
            '<font color="#fff">紧接合并 &amp; 保留|竖线</font>\r\n'
            '\r\n'
            '3\r\n'
            '00:00:04,600 --> 00:00:06,100\r\n'
            '间隔超过阈值，独立成段。\r\n'
        )
        with tempfile.TemporaryDirectory() as td:
            srt_file = Path(td) / 'sample.srt'
            out_md = Path(td) / 'script.md'
            srt_file.write_bytes(raw_srt.encode('utf-8'))

            buf = io.StringIO()
            with mock.patch('sys.stdout', buf):
                rc = cli.main(['srt2script', str(srt_file), '--output', str(out_md), '--merge-gap', '0.6'])
            self.assertEqual(rc, 0)
            self.assertTrue(out_md.is_file())

            md_text = out_md.read_text(encoding='utf-8')
            self.assertIn('## 画面与转场', md_text)
            self.assertIn('| 镜号 | 时间 | 画面与字幕要点 | 口播原文 |', md_text)
            self.assertNotIn('<i>', md_text)
            self.assertNotIn('{\\an8}', md_text)
            self.assertIn('&', md_text)

            # Verify native parsing by审片台 right-pane 口播 Tab
            shots = parse_shots_from_markdown(md_text)
            self.assertEqual(len(shots), 2)
            self.assertEqual(shots[0]['id'], 'S01')
            self.assertEqual(shots[0]['sec'], 0.0)
            self.assertEqual(shots[0]['end_sec'], 3.2)
            self.assertIn('第一句开场 第二行补充', shots[0]['spoken'])
            self.assertIn('紧接合并', shots[0]['spoken'])
            self.assertEqual(shots[1]['id'], 'S02')
            self.assertEqual(shots[1]['sec'], 4.6)
            self.assertIn('独立成段', shots[1]['spoken'])

            # merge-gap 0 disables merging
            md_no_merge = srt.srt_to_script_markdown(srt_file, merge_gap=0.0)
            self.assertEqual(len(parse_shots_from_markdown(md_no_merge)), 3)

    def test_register_zero_copy_external_video_srt_and_security(self) -> None:
        from urllib.parse import quote

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            workspace = base / 'workspace'
            ext_dir = base / 'external-exports'
            ext_video = _write_dummy_mp4(ext_dir / 'promo_v1.mp4', payload=bytes(range(256)) * 8)
            ext_secret = _write_dummy_mp4(ext_dir / 'unregistered_secret.mp4', payload=b'SECRET_DATA_1234')
            ext_srt = ext_dir / 'promo_v1.srt'
            ext_srt.write_text(
                '1\n00:00:00,000 --> 00:00:02,500\n外部视频零拷贝送审测试\n',
                encoding='utf-8',
            )

            buf = io.StringIO()
            with mock.patch('sys.stdout', buf):
                rc = cli.main([
                    'register',
                    '--video', str(ext_video),
                    '--project', 'promo-demo',
                    '--title', '零拷贝测试片',
                    '--srt', str(ext_srt),
                    '--dir', str(workspace),
                    '--no-server',
                    '--json',
                ])
            self.assertEqual(rc, 0)
            reg = json.loads(buf.getvalue())
            self.assertTrue(reg['ok'])
            self.assertEqual(reg['slug'], 'promo-demo')
            self.assertEqual(reg['mode'], 'external_ref')
            self.assertFalse((workspace / 'promo-demo' / 'promo_v1.mp4').exists())
            self.assertTrue((workspace / 'promo-demo' / '.review' / 'source_map.json').is_file())
            self.assertTrue((workspace / 'promo-demo' / 'script.md').is_file())

            srv, port, _token = self.start_test_server(workspace)
            try:
                # Project discovered with external version & converted shots
                st, _, raw = self.http_request(port, 'GET', '/api/projects')
                self.assertEqual(st, 200)
                projs = json.loads(raw)['projects']
                self.assertEqual(len(projs), 1)
                self.assertEqual(projs[0]['slug'], 'promo-demo')
                self.assertEqual(projs[0]['title'], '零拷贝测试片')
                self.assertEqual(len(projs[0]['versions']), 1)
                self.assertEqual(len(projs[0]['shots']), 1)

                # Registered external video streams with HTTP 206
                st_m, hdrs_m, data_m = self.http_request(
                    port, 'GET', f'/media?path={quote(str(ext_video.resolve()))}',
                    headers={'Range': 'bytes=0-15'},
                )
                self.assertEqual(st_m, 206)
                self.assertEqual(hdrs_m.get('content-range'), 'bytes 0-15/2048')
                self.assertEqual(data_m, bytes(range(16)))

                # Unregistered sibling video in same external folder MUST remain blocked (404)
                st_blk, _, _ = self.http_request(port, 'GET', f'/media?path={quote(str(ext_secret.resolve()))}')
                self.assertEqual(st_blk, 404)

                # URL ?project=<slug> pre-selects target project in SSR bootstrap
                st_page, _, raw_page = self.http_request(port, 'GET', '/?project=promo-demo')
                self.assertEqual(st_page, 200)
                self.assertIn('"initial_slug": "promo-demo"', raw_page.decode('utf-8'))

                # Replacing registered external file with symlink MUST be blocked (O_NOFOLLOW / is_symlink)
                ext_video.unlink()
                ext_video.symlink_to(ext_secret)
                st_sym, _, _ = self.http_request(port, 'GET', f'/media?path={quote(str(ext_video))}')
                self.assertEqual(st_sym, 404)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_wait_realtime_wakeup_agent_status_and_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            proj = root / 'live-clip'
            _write_dummy_mp4(proj / 'cut_v1.mp4')

            srv, port, token = self.start_test_server(root)
            try:
                # 1) Offline initially
                st0, _, raw0 = self.http_request(port, 'GET', '/api/agent-status?slug=live-clip')
                self.assertEqual(st0, 200)
                s0 = json.loads(raw0)
                self.assertFalse(s0['connected'])
                self.assertFalse(s0['matching'])
                self.assertEqual(s0['active_count'], 0)

                # 2) Start wait in background thread
                cfg = ReviewConfig(root_dir=root)
                holder: dict[str, object] = {}

                def _run_wait() -> None:
                    holder['res'] = cli.wait_for_submission(
                        cfg,
                        slug='live-clip',
                        timeout_sec=10.0,
                        poll_interval=0.1,
                        heartbeat_interval=1.0,
                    )

                wt = threading.Thread(target=_run_wait, daemon=True)
                wt.start()

                # Wait briefly until /api/agent-status turns green
                connected_seen = False
                for _ in range(30):
                    _, _, raw_on = self.http_request(port, 'GET', '/api/agent-status?slug=live-clip')
                    s_on = json.loads(raw_on)
                    if s_on.get('connected') and s_on.get('matching'):
                        connected_seen = True
                        self.assertEqual(s_on['active_count'], 1)
                        self.assertEqual(s_on['slugs'], ['live-clip'])
                        break
                    time.sleep(0.05)
                self.assertTrue(connected_seen, 'Expected /api/agent-status to switch to connected=True')

                # Non-matching slug check
                _, _, raw_other = self.http_request(port, 'GET', '/api/agent-status?slug=other-clip')
                s_other = json.loads(raw_other)
                self.assertTrue(s_other['connected'])
                self.assertFalse(s_other['matching'])

                # Fetch version id and simulate browser POST /api/review/submit
                _, _, raw_p = self.http_request(port, 'GET', '/api/projects')
                ver = json.loads(raw_p)['projects'][0]['versions'][0]
                t_submit = time.monotonic()
                st_sub, _, _ = self.http_request(
                    port,
                    'POST',
                    '/api/review/submit',
                    headers={'Content-Type': 'application/json', 'X-Workbench-Token': token},
                    body=json.dumps({
                        'slug': 'live-clip',
                        'version_id': ver['id'],
                        'version_label': ver['label'],
                        'decision': '需修改',
                        'items': [
                            {'timestamp_sec': 1.2, 'frame_no': 36, 'scope': 'film_wide', 'content': '全片字号放大'},
                            {'timestamp_sec': 2.5, 'frame_no': 75, 'scope': 'point', 'content': '此处上移 24px'},
                        ],
                    }),
                )
                self.assertEqual(st_sub, 200)

                wt.join(timeout=3.0)
                elapsed = time.monotonic() - t_submit
                self.assertFalse(wt.is_alive(), 'wait_for_submission should wake up immediately')
                self.assertLess(elapsed, 2.0)

                wres = holder.get('res')
                assert isinstance(wres, dict)
                self.assertEqual(wres['status'], 'submitted')
                self.assertEqual(wres['slug'], 'live-clip')
                self.assertEqual(wres['decision'], '需修改')
                self.assertEqual(wres['version_id'], ver['id'])
                self.assertEqual(wres['counts'], {'total': 2, 'film_wide': 1, 'point': 1, 'global_rule': 0})
                self.assertEqual(len(wres['comments']), 2)
                self.assertIn('全片字号放大', wres['handoff_markdown'])
                self.assertTrue(Path(wres['handoff_path']).is_file())

                # Heartbeat MUST be cleaned up right after wakeup
                _, _, raw_after = self.http_request(port, 'GET', '/api/agent-status?slug=live-clip')
                self.assertFalse(json.loads(raw_after)['connected'])

                # 3) Stale waiter (>8s) automatically expired and pruned
                upsert_waiter(root, 'stale-waiter', 'live-clip')
                wpath = root / '.review_waiters.json'
                wdoc = json.loads(wpath.read_text(encoding='utf-8'))
                wdoc['waiters'][0]['heartbeat_ts'] = time.time() - 20.0
                wpath.write_text(json.dumps(wdoc), encoding='utf-8')
                st_stale = read_agent_status(root, 'live-clip')
                self.assertFalse(st_stale['connected'])
                self.assertEqual(st_stale['active_count'], 0)

                # 4) Timeout graceful exit code 0 via CLI
                buf_to = io.StringIO()
                with mock.patch('sys.stdout', buf_to):
                    rc_to = cli.main(['wait', 'live-clip', '--dir', str(root), '--timeout', '0.5', '--format', 'json'])
                self.assertEqual(rc_to, 0)
                to_doc = json.loads(buf_to.getvalue())
                self.assertEqual(to_doc['status'], 'timeout')
                self.assertEqual(to_doc['slug'], 'live-clip')
                self.assertIn('hint', to_doc)
                self.assertFalse(read_agent_status(root, 'live-clip')['connected'])
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == '__main__':
    unittest.main()
