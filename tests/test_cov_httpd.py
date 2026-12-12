# -*- coding: utf-8 -*-
"""HTTP 关键路由补测试：会话/任务/记忆/设置/主题/工作区切换/文件。

真回环服务 + 假模型 + 临时工作区。不连付费模型、不碰真实工作目录。
加密相关路径用 AGENT_KEY 环境变量隔离，不读写用户机器密钥文件。
"""
import http.client
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from server.httpd import (  # noqa: E402
    AgentHTTPServer, AgentServer, ConfirmBox, Handler,
    _acquire_instance_lock, _pid_alive, _probe_workbench,
    _release_instance_lock, _split_cmd_args, _think_progress_sender,
    _validate_attachments, _workspace_status)
from tests.test_backend import FakeLLM  # noqa: E402
from tests.test_runs_stop_undo import _config  # noqa: E402


class _HttpBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ws_root = self.tmp / 'ws'
        self.app = AgentServer(_config(self.ws_root))
        self.app.llm = FakeLLM('假模型回复')
        self.httpd = AgentHTTPServer(('127.0.0.1', 0), Handler)
        self.httpd.agent_server = self.app
        self.thread = threading.Thread(target=lambda: self.httpd.serve_forever(poll_interval=0.05),
                                       daemon=True)
        self.thread.start()
        self.port = self.httpd.server_address[1]
        self.addCleanup(self._shutdown)

    def _shutdown(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        self.thread.join(timeout=3)
        try:
            self.app.batch.close()
        except Exception:
            pass
        try:
            from agent.mcp import manager
            manager.stop_all()
        except Exception:
            pass

    def req(self, method, path, body=None, headers=None, raw=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=15)
        data = raw
        hdrs = dict(headers or {})
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode('utf-8')
            hdrs.setdefault('Content-Type', 'application/json')
        path = quote(path, safe="/?&=%-._~:")
        conn.request(method, path, body=data, headers=hdrs)
        resp = conn.getresponse()
        payload = resp.read()
        conn.close()
        return resp.status, dict(resp.getheaders()), payload

    def get_json(self, path, headers=None):
        status, _h, payload = self.req('GET', path, headers=headers)
        return status, json.loads(payload.decode('utf-8'))

    def post_json(self, path, body=None, headers=None):
        status, _h, payload = self.req('POST', path, body=body or {},
                                       headers=headers)
        return status, json.loads(payload.decode('utf-8'))

    def new_session(self, title='测试会话'):
        status, d = self.post_json('/api/session/new', {'title': title})
        self.assertEqual(status, 200, d)
        return d['session']['id']


class TestStaticAndHealth(_HttpBase):
    def test_index_css_js_and_404(self):
        status, headers, payload = self.req('GET', '/')
        self.assertEqual(status, 200)
        self.assertIn(b'<html', payload.lower())
        self.assertEqual(headers.get('X-Content-Type-Options'), 'nosniff')
        status, _h, payload = self.req('GET', '/app.css')
        self.assertEqual(status, 200)
        self.assertTrue(payload)
        # index 引用的第一个 js 应能取到
        import re
        m = re.search(rb'src="/?(js/[^"]+\.js)"',
                      self.req('GET', '/')[2])
        if m:
            status, _h, payload = self.req('GET', '/' + m.group(1).decode())
            self.assertEqual(status, 200)
            self.assertTrue(payload)
        for path in ('/favicon.ico', '/不存在', '/vendor/../config.json',
                     '/js/../../config.json'):
            status, _h, _p = self.req('GET', path)
            self.assertEqual(status, 404, path)
        status, d = self.post_json('/api/不存在', {})
        self.assertEqual(status, 404)

    def test_health_and_config_redacted(self):
        status, d = self.get_json('/api/health')
        self.assertEqual(status, 200)
        self.assertTrue(d['ok'])
        self.assertFalse(d['auth_required'])
        self.assertIn('deps', d)
        self.assertNotIn('api_key', d['model'])
        self.app.config['model']['api_key'] = 'ENC:secretcipher'
        self.app.config.setdefault('server', {})['token'] = 'tok123'
        status, d = self.get_json('/api/config')
        self.assertEqual(status, 200)
        blob = json.dumps(d, ensure_ascii=False)
        self.assertNotIn('secretcipher', blob)
        self.assertNotIn('tok123', blob)
        self.assertIn('已设置（脱敏）', blob)

    def test_model_status_variants(self):
        # 指向本机假 /models 服务 -> reachable
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class Models(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b'{"data":[]}'
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        srv = ThreadingHTTPServer(('127.0.0.1', 0), Models)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.shutdown)
        self.app.config['model']['base_url'] = (
            f'http://127.0.0.1:{srv.server_address[1]}/v1')
        status, d = self.get_json('/api/model/status')
        self.assertTrue(d['reachable'], d)
        # 空地址 / 坏端口 / 连不上
        self.app.config['model']['base_url'] = ''
        _s, d = self.get_json('/api/model/status')
        self.assertFalse(d['reachable'])
        self.assertIn('未配置', d['error'])
        self.app.config['model']['base_url'] = 'http://127.0.0.1:99999/v1'
        _s, d = self.get_json('/api/model/status')
        self.assertFalse(d['reachable'])
        self.assertIn('端口无效', d['error'])
        self.app.config['model']['base_url'] = 'http://127.0.0.1:9/v1'
        _s, d = self.get_json('/api/model/status')
        self.assertFalse(d['reachable'])
        self.assertTrue(d['error'])


class TestSessionRoutes(_HttpBase):
    def test_session_crud_pin_rename_delete(self):
        sid = self.new_session('原标题')
        status, d = self.get_json('/api/sessions')
        self.assertIn(sid, [s['id'] for s in d['sessions']])
        status, d = self.post_json('/api/session/rename',
                                   {'id': sid, 'title': '新标题'})
        self.assertTrue(d['ok'])
        status, d = self.get_json(f'/api/session?id={sid}')
        self.assertEqual(d['session']['title'], '新标题')
        status, d = self.post_json('/api/session/pin',
                                   {'id': sid, 'pinned': True})
        self.assertTrue(d['ok'])
        status, d = self.get_json('/api/sessions')
        mine = [s for s in d['sessions'] if s['id'] == sid][0]
        self.assertTrue(mine.get('pinned'))
        status, d = self.post_json('/api/session/delete', {'id': sid})
        self.assertTrue(d['ok'])
        status, d = self.get_json(f'/api/session?id={sid}')
        self.assertEqual(status, 404)

    def test_session_missing_and_search(self):
        status, _d = self.get_json('/api/session?id=不存在的会话')
        self.assertEqual(status, 404)
        sid = self.new_session('搜索目标会话')
        self.app.sessions.add_message(sid, 'user', '跨境电商报表怎么做')
        self.app.sessions.add_message(sid, 'assistant', '先读表再汇总')
        status, d = self.get_json('/api/search?q=' + quote('跨境电商'))
        self.assertEqual(status, 200)
        self.assertTrue(any('跨境' in json.dumps(r, ensure_ascii=False)
                            for r in d['results']), d)
        status, d = self.get_json('/api/search?q=')
        self.assertEqual(status, 200)

    def test_fork_truncate_regenerate_compact_export(self):
        sid = self.new_session('分叉源')
        for i in range(3):
            self.app.sessions.add_message(sid, 'user', f'问题{i} ' + '长' * 50)
            self.app.sessions.add_message(sid, 'assistant', f'回答{i} ' + '长' * 50)
        status, d = self.post_json('/api/session/fork',
                                   {'id': sid, 'index': 2})
        self.assertEqual(status, 200, d)
        fork_id = d['session']['id']
        self.assertNotEqual(fork_id, sid)
        status, d = self.post_json('/api/session/fork', {'index': 0})
        self.assertEqual(status, 400)
        status, d = self.post_json('/api/session/fork',
                                   {'id': '不存在', 'index': 0})
        self.assertEqual(status, 400)
        # 压缩：6 条可压，清压缩可撤销
        status, d = self.post_json('/api/compact', {'session_id': sid})
        self.assertEqual(status, 200, d)
        self.assertTrue(d['ok'])
        self.assertIn('saved_pct', d['compact'])
        status, d = self.post_json('/api/compact',
                                   {'session_id': sid, 'clear': True})
        self.assertTrue(d['cleared'])
        status, d = self.post_json('/api/compact', {})
        self.assertEqual(status, 400)
        status, d = self.post_json('/api/compact',
                                   {'session_id': '不存在'})
        self.assertEqual(status, 404)
        # regenerate 弹出尾部 assistant
        status, d = self.post_json('/api/session/regenerate', {'id': sid})
        self.assertTrue(d['ok'])
        s = self.app.sessions.load(sid)
        self.assertEqual(s.messages[-1]['role'], 'user')
        status, d = self.post_json('/api/session/regenerate',
                                   {'id': '不存在'})
        self.assertEqual(status, 404)
        # truncate
        status, d = self.post_json('/api/session/truncate',
                                   {'id': sid, 'index': 2})
        self.assertTrue(d['ok'])
        self.assertGreaterEqual(d['removed'], 1)
        self.assertEqual(len(self.app.sessions.load(sid).messages), 2)
        status, d = self.post_json('/api/session/truncate', {'index': 0})
        self.assertEqual(status, 400)
        # 导出 markdown
        status, headers, payload = self.req(
            'GET', f'/api/export_session?id={fork_id}')
        self.assertEqual(status, 200)
        self.assertIn('问题0', payload.decode('utf-8'))


class TestMemoryRoutes(_HttpBase):
    def test_memory_crud_pref_tags(self):
        status, d = self.post_json('/api/memory/add',
                                   {'content': '用户偏好结论先行',
                                    'important': True})
        self.assertTrue(d['ok'])
        status, d = self.get_json('/api/memory')
        facts = [f for f in d['facts'] if '结论先行' in f['content']]
        self.assertEqual(len(facts), 1)
        fid = facts[0]['id']
        status, d = self.post_json('/api/memory/update',
                                   {'id': fid, 'content': '用户偏好先结论后解释'})
        self.assertTrue(d['ok'])
        status, d = self.post_json('/api/memory/important',
                                   {'id': fid, 'important': False})
        self.assertTrue(d['ok'])
        status, d = self.post_json('/api/memory/tags',
                                   {'id': fid, 'tag': '偏好'})
        self.assertTrue(d['ok'])
        status, d = self.post_json('/api/memory/tags',
                                   {'id': fid, 'tags': ['风格', '回复']})
        self.assertTrue(d['ok'])
        status, d = self.post_json('/api/memory/pref',
                                   {'key': '语言', 'value': '中文'})
        self.assertTrue(d['ok'])
        status, d = self.get_json('/api/memory')
        mine = [f for f in d['facts'] if f['id'] == fid][0]
        self.assertIn('先结论', mine['content'])
        self.assertEqual(d['prefs'].get('语言'), '中文')
        status, d = self.post_json('/api/memory/delete', {'id': fid})
        self.assertTrue(d['ok'])
        status, d = self.get_json('/api/memory')
        self.assertNotIn(fid, [f['id'] for f in d['facts']])


class TestSettingsUiWorkspace(_HttpBase):
    def test_ui_theme_roundtrip_and_invalid(self):
        status, d = self.get_json('/api/ui')
        self.assertEqual(status, 200)
        self.assertIn('theme', d)
        status, d = self.post_json('/api/ui', {'theme': 'dark'})
        self.assertEqual(d.get('theme'), 'dark')
        status, d = self.get_json('/api/ui')
        self.assertEqual(d.get('theme'), 'dark')
        status, _h, _p = self.req('POST', '/api/ui', raw=b'[1,2]',
                                  headers={'Content-Type': 'application/json'})
        self.assertEqual(status, 400)

    def test_settings_get_and_save(self):
        status, d = self.get_json('/api/settings')
        self.assertEqual(status, 200)
        for key in ('model', 'security', 'limits', 'workspace', 'mcp'):
            self.assertIn(key, d)
        self.assertEqual(d['model']['key_masked'], '未设置')
        with mock.patch.dict(os.environ, {'AGENT_KEY': 'test-only-key'}):
            status, d = self.post_json('/api/settings', {
                'model': {'name': 'fake2', 'api_key': 'sk-test-only'},
                'prompt': {'role': '助手', 'rules': ['结论先行', '  ']},
                'security': {'profile': 'auto_edit',
                             'session_allow': ['Git Status']},
                'limits': {'max_turns': 9},
                'memory': {'extract': False},
            })
        self.assertEqual(status, 200, d)
        self.assertEqual(d['model']['name'], 'fake2')
        self.assertEqual(d['model']['key_masked'], '已设置')
        self.assertNotIn('sk-test-only', json.dumps(d, ensure_ascii=False))
        self.assertEqual(d['prompt']['rules'], ['结论先行'])
        self.assertEqual(self.app.session_allow, ['git status'])
        # api_key 留空 = 不改
        status, d = self.post_json('/api/settings',
                                   {'model': {'name': 'fake3', 'api_key': ''}})
        self.assertEqual(d['model']['key_masked'], '已设置')

    def test_settings_validation_rejects(self):
        cases = [
            ({'workspace': '不是对象'}, 400),
            ({'workspace': {'root': 123}}, 400),
            ({'model': '不是对象'}, 400),
            ({'limits': {'llm_timeout_s': 'abc'}}, 400),
            ({'limits': {'max_turns': -1}}, 400),
            ({'security': {'session_allow': '不是列表'}}, 400),
            ({'prompt': {'rules': '不是列表'}}, 400),
            ({'mcp': '不是列表'}, 400),
        ]
        for body, want in cases:
            status, d = self.post_json('/api/settings', body)
            self.assertEqual(status, want, (body, d))
        status, _h, _p = self.req('POST', '/api/settings', raw=b'"str"',
                                  headers={'Content-Type': 'application/json'})
        self.assertEqual(status, 400)

    def test_workspace_switch_via_settings(self):
        sid = self.new_session('旧区会话')
        new_root = self.tmp / 'ws2'
        status, d = self.post_json('/api/settings',
                                   {'workspace': {'root': str(new_root)}})
        self.assertEqual(status, 200, d)
        self.assertEqual(Path(d['workspace']['root']), new_root.resolve())
        self.assertTrue((new_root / 'outputs').is_dir())
        # 旧区数据不动，新区是空会话表
        status, d = self.get_json('/api/sessions')
        self.assertNotIn(sid, [s['id'] for s in d['sessions']])
        # 切回旧区会话还在
        status, d = self.post_json(
            '/api/settings', {'workspace': {'root': str(self.ws_root)}})
        self.assertEqual(status, 200, d)
        status, d = self.get_json('/api/sessions')
        self.assertIn(sid, [s['id'] for s in d['sessions']])

    def test_workspace_switch_rejected_while_busy(self):
        self.app._busy = True
        try:
            status, d = self.post_json(
                '/api/settings',
                {'workspace': {'root': str(self.tmp / 'ws3')}})
            self.assertEqual(status, 409, d)
        finally:
            self.app._busy = False
        # 拒绝后仍在旧区
        self.assertEqual(self.app.ws.root, self.ws_root.resolve())

    def test_switching_flag_blocks_writes(self):
        self.app._switching = True
        try:
            status, d = self.post_json('/api/session/new', {'title': 'x'})
            self.assertEqual(status, 409)
            status, d = self.post_json('/api/page/open', {'id': 'p1'})
            self.assertEqual(status, 200)   # 页面登记类放行
        finally:
            self.app._switching = False


class TestFileRoutes(_HttpBase):
    def setUp(self):
        super().setUp()
        (self.ws_root / 'outputs' / '报告.md').write_text(
            '# 报告\n正文内容', encoding='utf-8')
        (self.ws_root / 'outputs' / 'page.html').write_text(
            '<script>alert(1)</script>', encoding='utf-8')
        (self.ws_root / 'notes' / 'pic.png').write_bytes(b'\x89PNGxxxx')
        (self.ws_root / 'notes' / 'data.bin').write_bytes(b'\x00\x01\x02')

    def test_file_serve_range_and_active_ext(self):
        status, headers, payload = self.req(
            'GET', '/api/file?path=' + quote('outputs/报告.md'))
        self.assertEqual(status, 200)
        self.assertIn('正文内容', payload.decode('utf-8'))
        status, headers, payload = self.req(
            'GET', '/api/file?path=' + quote('outputs/报告.md'),
            headers={'Range': 'bytes=0-3'})
        self.assertEqual(status, 206)
        self.assertEqual(len(payload), 4)
        self.assertIn('Content-Range', headers)
        status, headers, payload = self.req(
            'GET', '/api/file?path=' + quote('outputs/报告.md'),
            headers={'Range': 'bytes=99999-'})
        self.assertEqual(status, 416)
        status, headers, _p = self.req(
            'GET', '/api/file?path=' + quote('outputs/page.html'))
        self.assertEqual(headers.get('Content-Security-Policy'), 'sandbox')
        for path, want in (('/api/file?path=' + quote('../config.json'), 400),
                           ('/api/file?path=' + quote('outputs/不存在.md'), 404)):
            status, _h, _p = self.req('GET', path)
            self.assertEqual(status, want, path)

    def test_preview_types(self):
        cases = [('outputs/报告.md', 'text'), ('notes/pic.png', 'image'),
                 ('notes/data.bin', 'binary')]
        for rel, want in cases:
            status, d = self.get_json('/api/preview?path=' + quote(rel))
            self.assertEqual(status, 200, d)
            self.assertEqual(d['type'], want, rel)
        status, d = self.get_json('/api/preview?path=' + quote('../x'))
        self.assertEqual(status, 400)
        status, d = self.get_json('/api/preview?path=' + quote('notes/没.md'))
        self.assertEqual(status, 404)

    def test_tree_workspace_tree_delete(self):
        status, d = self.get_json('/api/workspace/tree')
        tops = [x['name'] for x in d['tree']]
        self.assertIn('outputs', tops)
        status, d = self.get_json('/api/tree?root=ws&path=outputs')
        names = [x['name'] for x in d['items']]
        self.assertIn('报告.md', names)
        status, d = self.get_json('/api/tree?root=ws&path=' + quote('../'))
        self.assertIn('error', d)
        # 删除：白名单外 403、不存在 404、成功 200
        status, d = self.post_json('/api/workspace/delete',
                                   {'path': '.agent/x'})
        self.assertEqual(status, 403)
        status, d = self.post_json('/api/workspace/delete',
                                   {'path': 'outputs/不存在.md'})
        self.assertEqual(status, 404)
        status, d = self.post_json('/api/workspace/delete',
                                   {'path': 'outputs/page.html'})
        self.assertTrue(d['ok'])
        self.assertFalse((self.ws_root / 'outputs' / 'page.html').exists())

    def test_upload_note_project_templates(self):
        status, _h, payload = self.req(
            'POST', '/api/upload?filename=' + quote('素材.txt'),
            raw='上传内容'.encode('utf-8'))
        self.assertEqual(status, 200)
        d = json.loads(payload.decode('utf-8'))
        self.assertTrue(d['ok'])
        self.assertTrue((self.ws_root / d['path']).is_file())
        status, _h, _p = self.req('POST', '/api/upload', raw=b'x')
        self.assertEqual(status, 400)
        status, d = self.post_json('/api/note',
                                   {'name': '我的笔记', 'content': '笔记正文'})
        self.assertTrue(d['ok'], d)
        self.assertIn('笔记正文',
                      (self.ws_root / d['path']).read_text(encoding='utf-8'))
        status, d = self.post_json('/api/note', {'content': '  '})
        self.assertEqual(status, 400)
        status, d = self.get_json('/api/project')
        self.assertEqual([f['rel'] for f in d['files']],
                         ['AGENTS.md', 'notes/AGENTS.md', '.agent/rules.md'])
        status, d = self.post_json('/api/project',
                                   {'rel': 'AGENTS.md', 'content': '# 规则'})
        self.assertTrue(d['ok'])
        status, d = self.get_json('/api/project')
        self.assertIn('# 规则', d['files'][0]['content'])
        status, d = self.post_json('/api/project',
                                   {'rel': 'etc/passwd', 'content': 'x'})
        self.assertEqual(status, 400)
        status, d = self.post_json('/api/templates', {'templates': [
            {'name': '周报', 'content': '写周报'}, {'name': '', 'content': 'x'},
            'junk']})
        self.assertEqual(len(d['templates']), 1)
        status, d = self.get_json('/api/templates')
        self.assertEqual(d['templates'][0]['name'], '周报')

    def test_artifact_versions_diff_restore(self):
        from agent.workspace import SessionCtx
        self.app.ws.set_session(SessionCtx('sess-art', '产物', '2026-12-12'))
        real, rel = self.app.ws.resolve_write('outputs/v.md')
        real.write_text('第一版\n', encoding='utf-8')
        real, rel = self.app.ws.resolve_write('outputs/v.md')
        real.write_text('第二版\n', encoding='utf-8')   # 覆盖前存旧版
        status, d = self.get_json('/api/artifact/versions?path=' + quote(rel))
        self.assertEqual(len(d['versions']), 1, d)
        ts = d['versions'][0]['ts']
        status, d = self.get_json(
            f'/api/artifact/diff?path={quote(rel)}&ts={quote(ts)}')
        self.assertEqual(status, 200, d)
        self.assertGreaterEqual(d['added'] + d['removed'], 1)
        status, _h, payload = self.req(
            'GET', f'/api/artifact/version?path={quote(rel)}&ts={quote(ts)}')
        self.assertIn('第一版', payload.decode('utf-8'))
        status, d = self.post_json('/api/artifact/restore',
                                   {'path': rel, 'ts': ts})
        self.assertTrue(d['ok'], d)
        self.assertIn('第一版', real.read_text(encoding='utf-8'))
        status, d = self.post_json('/api/artifact/restore', {'path': rel})
        self.assertEqual(status, 400)
        status, d = self.get_json('/api/artifact/diff?path=' + quote(rel))
        self.assertEqual(status, 400)

    def test_undo_routes(self):
        from agent.workspace import SessionCtx
        ws = self.app.ws
        ws.set_session(SessionCtx('sess-undo', '撤销', '2026-12-12'))
        turn = ws.begin_turn('sess-undo', '123456789')
        real, rel = ws.resolve_write('notes/undo.txt')
        real.write_text('新内容', encoding='utf-8')
        info = ws.end_turn()
        self.assertIsNotNone(info)
        status, d = self.get_json('/api/undo/list?id=sess-undo')
        self.assertEqual([t['turn'] for t in d['turns']], ['123456789'])
        status, d = self.get_json('/api/undo/list')
        self.assertEqual(status, 400)
        status, d = self.get_json(
            '/api/turn/diff?id=sess-undo&turn=123456789')
        self.assertEqual(status, 200, d)
        self.assertEqual(d['count'], 1)
        status, d = self.post_json('/api/undo',
                                   {'session_id': 'sess-undo',
                                    'turn': '123456789'})
        self.assertTrue(d['ok'], d)
        self.assertFalse(real.exists())   # 新增文件被撤销删除
        status, d = self.post_json('/api/undo', {'session_id': 'x'})
        self.assertEqual(status, 400)
        status, d = self.post_json('/api/undo',
                                   {'session_id': 'sess-undo',
                                    'turn': '999999'})
        self.assertEqual(status, 404)

    def test_export_artifacts_and_backup_zip(self):
        sid = self.new_session('导出会话')
        self.app.sessions.register_artifacts(sid, ['outputs/报告.md'])
        status, _h, payload = self.req(
            'GET', f'/api/export_artifacts?id={sid}')
        self.assertEqual(status, 200)
        names = zipfile.ZipFile(io.BytesIO(payload)).namelist()
        self.assertTrue(any('报告' in n for n in names), names)
        status, _h, _p = self.req('GET', '/api/export_artifacts?id=不存在')
        self.assertEqual(status, 404)
        status, _h, payload = self.req('GET', '/api/backup')
        self.assertEqual(status, 200)
        names = zipfile.ZipFile(io.BytesIO(payload)).namelist()
        self.assertTrue(any(n.endswith('报告.md') for n in names), names[:20])


class TestTaskRoutes(_HttpBase):
    def test_jobs_run_logs_deps_credentials(self):
        status, d = self.get_json('/api/jobs')
        self.assertEqual(status, 200)
        for key in ('jobs', 'queue', 'running', 'runs', 'batch', 'by_session'):
            self.assertIn(key, d)
        status, d = self.get_json('/api/run?id=不存在')
        self.assertIsNone(d['run'])
        status, d = self.get_json('/api/run')
        self.assertIsNone(d['run'])
        status, d = self.get_json('/api/logs?n=abc')
        self.assertEqual(status, 200)
        self.assertIn('lines', d)
        status, d = self.get_json('/api/deps')
        self.assertEqual(status, 200)
        self.assertIn('command_display', d)
        status, d = self.get_json('/api/credentials')
        self.assertEqual(status, 200)
        self.assertFalse(d.get('exists', False))
        status, d = self.post_json('/api/credentials/lock', {})
        self.assertEqual(status, 200)
        status, d = self.post_json('/api/credentials/migrate',
                                   {'passphrase': 'a', 'confirm': 'b'})
        self.assertEqual(status, 400)
        status, d = self.post_json('/api/deps/install', {})
        self.assertEqual(status, 400)   # 未 confirm 不安装
        self.assertIn('确认', d['error'])

    def test_batch_create_control_csv_errors(self):
        (self.ws_root / 'inputs' / 'f1.txt').write_text('a', encoding='utf-8')
        status, d = self.post_json('/api/batch', {
            'name': '作业一', 'template': '处理 {file}',
            'files': ['inputs/f1.txt'], 'preview': True})
        self.assertEqual(status, 200, d)
        jid = d['job']['id']
        status, d = self.get_json(f'/api/batch?id={jid}')
        self.assertEqual(d['job']['id'], jid)
        status, d = self.get_json('/api/batch')
        self.assertIn(jid, [j['id'] for j in d['jobs']])
        status, _h, payload = self.req('GET', f'/api/batch/csv?id={jid}')
        self.assertEqual(status, 200)
        self.assertIn('f1.txt', payload.decode('utf-8-sig'))
        status, d = self.post_json('/api/batch/control',
                                   {'id': jid, 'action': 'cancel'})
        self.assertEqual(status, 200, d)
        status, d = self.post_json('/api/batch/control',
                                   {'id': '../evil', 'action': 'cancel'})
        self.assertEqual(status, 400)
        status, d = self.get_json('/api/batch?id=不存在的作业')
        self.assertIn(status, (400, 404))

    def test_page_stop_extend_confirm_answer_idle(self):
        status, d = self.post_json('/api/page/open', {'id': 'page-1'})
        self.assertEqual(d['pages'], 1)
        status, d = self.post_json('/api/page/alive?id=page-1', {})
        self.assertTrue(d['ok'])
        status, d = self.post_json('/api/page/close?id=page-1', {})
        self.assertEqual(d['pages'], 0)
        status, d = self.post_json('/api/stop', {})
        self.assertEqual(d, {'ok': True, 'running': False})
        status, d = self.post_json('/api/extend', {'seconds': 60})
        self.assertFalse(d['extended'])
        status, d = self.post_json('/api/confirm', {'approved': True})
        self.assertFalse(d['applied'])   # 无待确认 = stale
        status, d = self.post_json('/api/answer', {'answer': 'x'})
        self.assertFalse(d['applied'])

    def test_chat_empty_and_bad_req_id(self):
        status, d = self.post_json('/api/chat', {'message': '  '})
        self.assertEqual(status, 400)
        status, d = self.post_json('/api/chat',
                                   {'message': 'hi', 'client_req_id': '!!'})
        self.assertEqual(status, 400)
        status, d = self.post_json('/api/chat',
                                   {'message': 'hi', 'session_id': '不存在'})
        self.assertEqual(status, 400)

    def test_rag_routes_disabled(self):
        status, d = self.get_json('/api/rag/stats')
        self.assertEqual(status, 200)
        status, d = self.get_json('/api/rag/search?q=' + quote('报表'))
        self.assertEqual(status, 200)
        self.assertIn('results', d)


class TestMcpRoutes(_HttpBase):
    def test_mcp_save_delete_reload_errors(self):
        with mock.patch.dict(os.environ, {'AGENT_KEY': 'test-only-key'}):
            status, d = self.post_json('/api/mcp/save', {'server': {
                'name': 'fake1', 'command': sys.executable,
                'args': '-c pass', 'env': 'KEY=val\n# 注释',
                'enabled': False, 'timeout': 5}})
            self.assertEqual(status, 200, d)
            self.assertEqual(d['servers'][0]['name'], 'fake1')
            # env 落盘为 ENC 密文，响应里也不回明文
            self.assertTrue(
                d['servers'][0]['env']['KEY'].startswith('ENC:'))
            # 同名重复保存被拒
            status, d = self.post_json('/api/mcp/save', {'server': {
                'name': 'fake1', 'command': 'python'}})
            self.assertEqual(status, 400)
            # 坏名字 / 缺命令
            for srv in ({'name': 'bad__name', 'command': 'x'},
                        {'name': 'ok', 'command': ''},
                        {'command': 'x'}):
                status, _d = self.post_json('/api/mcp/save', {'server': srv})
                self.assertEqual(status, 400, srv)
            status, d = self.post_json('/api/mcp/reload', {'name': 'fake1'})
            self.assertEqual(status, 200)
            status, d = self.post_json('/api/mcp/resource',
                                       {'server': 'fake1', 'uri': 'file:///x'})
            self.assertEqual(status, 400)   # 未连接
            status, d = self.post_json('/api/mcp/prompt',
                                       {'server': 'fake1', 'name': 'greet'})
            self.assertEqual(status, 400)
            status, d = self.post_json('/api/mcp/delete', {'name': 'fake1'})
            self.assertTrue(d['ok'])
            self.assertEqual(d['servers'], [])
            status, d = self.post_json('/api/mcp/delete', {'name': 'fake1'})
            self.assertEqual(status, 400)


class TestAuthRoutes(_HttpBase):
    def setUp(self):
        super().setUp()
        self.app.access_token = 'test-token-123'

    def test_unauthenticated_api_and_login_page(self):
        status, d = self.get_json('/api/sessions')
        self.assertEqual(status, 401)
        self.assertTrue(d['auth_required'])
        status, _h, payload = self.req('GET', '/')
        self.assertEqual(status, 401)
        self.assertIn('访问令牌', payload.decode('utf-8'))
        # health 免认证但不泄露工作区/模型
        status, d = self.get_json('/api/health')
        self.assertEqual(status, 200)
        self.assertNotIn('workspace', d)
        self.assertNotIn('model', d)

    def test_bearer_query_cookie_auth(self):
        status, _d = self.get_json(
            '/api/sessions',
            headers={'Authorization': 'Bearer test-token-123'})
        self.assertEqual(status, 200)
        status, _d = self.get_json(
            '/api/sessions', headers={'Authorization': 'Bearer wrong'})
        self.assertEqual(status, 401)
        status, headers, _p = self.req('GET', '/?t=test-token-123')
        self.assertEqual(status, 303)
        self.assertEqual(headers.get('Location'), '/')
        status, _d = self.get_json(
            '/api/sessions',
            headers={'Cookie': 'wbtoken=test-token-123'})
        self.assertEqual(status, 200)

    def test_cookie_mutation_needs_same_origin(self):
        cookie = {'Cookie': 'wbtoken=test-token-123'}
        status, _d = self.post_json('/api/session/new', {'title': 'x'},
                                    headers=cookie)
        self.assertEqual(status, 403)   # cookie 写请求无来源头拒绝
        status, d = self.post_json(
            '/api/session/new', {'title': '同源会话'},
            headers={**cookie,
                     'Origin': f'http://127.0.0.1:{self.port}'})
        self.assertEqual(status, 200, d)
        status, _d = self.post_json(
            '/api/session/new', {'title': 'x'},
            headers={**cookie, 'Origin': 'http://evil.example'})
        self.assertEqual(status, 403)
        # Bearer 写请求不受跨站影响
        status, d = self.post_json(
            '/api/session/new', {'title': 'bearer 会话'},
            headers={'Authorization': 'Bearer test-token-123'})
        self.assertEqual(status, 200, d)


class TestHttpdUnits(unittest.TestCase):
    def test_split_cmd_args(self):
        self.assertEqual(_split_cmd_args('a b c'), ['a', 'b', 'c'])
        self.assertEqual(_split_cmd_args('"C:\\Program Files\\x" -y'),
                         ['C:\\Program Files\\x', '-y'])
        self.assertEqual(_split_cmd_args("x 'a b' y"), ['x', 'a b', 'y'])
        self.assertEqual(_split_cmd_args(''), [])
        self.assertEqual(_split_cmd_args(None), [])

    def test_think_progress_throttle(self):
        sent = []
        send = _think_progress_sender(
            lambda kind, chars=None: sent.append((kind, chars)),
            min_interval_s=60, min_chars=1000)
        send(10)      # 首帧立即发
        send(20)      # 间隔内且增量小：不发
        send(2000)    # 增量够大：发
        self.assertEqual(sent, [('think_progress', 10),
                                ('think_progress', 2000)])

    def test_check_probe_url(self):
        Handler._check_probe_url('http://127.0.0.1:8080/v1')
        Handler._check_probe_url('http://[::1]:8080/v1')
        for bad in ('ftp://127.0.0.1/', 'http://', 'http://169.254.169.254/'):
            with self.assertRaises(ValueError, msg=bad):
                Handler._check_probe_url(bad)

    def test_pid_alive_and_probe(self):
        self.assertTrue(_pid_alive(os.getpid()))
        self.assertFalse(_pid_alive(0))
        self.assertFalse(_probe_workbench('127.0.0.1', 9))

    def test_instance_lock_lifecycle(self):
        with tempfile.TemporaryDirectory() as d:
            lock = _acquire_instance_lock(d, '127.0.0.1', 18080)
            self.assertTrue(Path(lock).is_file())
            data = json.loads(Path(lock).read_text(encoding='utf-8'))
            self.assertEqual(data['pid'], os.getpid())
            _release_instance_lock(lock)
            self.assertFalse(Path(lock).exists())
            # stale 锁（死 pid）可接管
            lock_path = Path(d) / '.agent' / 'server.lock'
            lock_path.write_text(json.dumps(
                {'pid': 99999999, 'host': '127.0.0.1', 'port': 9}),
                encoding='utf-8')
            lock = _acquire_instance_lock(d, '127.0.0.1', 18081)
            self.assertEqual(
                json.loads(Path(lock).read_text())['port'], 18081)
            _release_instance_lock(None)   # 空参数不抛
            # 别人的锁不删
            lock_path.write_text(json.dumps({'pid': 99999999}),
                                 encoding='utf-8')
            _release_instance_lock(str(lock_path))
            self.assertTrue(lock_path.exists())

    def test_confirm_box_resolve_and_disconnect(self):
        sent = []
        app = mock.Mock()
        box = ConfirmBox(lambda kind, **kw: sent.append((kind, kw)), app)
        box.owner = 'owner-1'
        result = {}
        t = threading.Thread(
            target=lambda: result.update(ok=box.confirm('rm -rf x')))
        t.start()
        deadline = time.monotonic() + 5
        while not sent and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(sent[0][0], 'confirm')
        box.resolve(approved=True)
        t.join(timeout=5)
        self.assertTrue(result['ok'])
        # 客户端断开：立即按拒绝/未回答返回，不空等 180s
        box2 = ConfirmBox(lambda kind, **kw: None, app)
        box2.alive = lambda: False
        t0 = time.monotonic()
        self.assertFalse(box2.confirm('danger'))
        self.assertLess(time.monotonic() - t0, 5)
        box3 = ConfirmBox(lambda kind, **kw: None, app)
        box3.alive = lambda: False
        self.assertEqual(box3.ask('问题？', ['A']), '')
        # send 抛错直接拒绝
        def boom(kind, **kw):
            raise RuntimeError('断流')
        self.assertFalse(ConfirmBox(boom, app).confirm('x'))
        self.assertEqual(ConfirmBox(boom, app).ask('x'), '')

    def test_validate_attachments(self):
        with tempfile.TemporaryDirectory() as d:
            from agent.workspace import Workspace
            ws = Workspace(str(Path(d) / 'ws'))
            (ws.root / 'inputs' / 'a.txt').write_text('a')
            (ws.root / 'inputs' / '.env').write_text('SECRET=1')
            out = _validate_attachments(ws, [
                'inputs/a.txt', {'path': 'inputs/a.txt', 'name': '改名.txt'},
                'outputs/b.txt', 'inputs/.env', 'inputs/不存在.txt',
                '../etc/passwd'])
            self.assertEqual(len(out), 2)
            self.assertEqual(out[1]['name'], '改名.txt')
            self.assertEqual(_validate_attachments(ws, None), [])

    def test_workspace_status(self):
        app = mock.Mock()
        app.ws.root = Path('/tmp/ws')
        app.config = {'workspace': {'root': '/tmp/ws'}}
        d = _workspace_status(app)
        self.assertFalse(d['restart_required'])
        app.config = {'workspace': {'root': '/tmp/other'}}
        self.assertTrue(_workspace_status(app)['restart_required'])


class TestChatAndMoreRoutes(_HttpBase):
    def test_chat_sse_roundtrip_persists(self):
        status, _h, payload = self.req('POST', '/api/chat', body={
            'message': '你好，介绍一下', 'client_req_id': 'req-cov-0001'})
        self.assertEqual(status, 200)
        text = payload.decode('utf-8')
        self.assertIn('"type": "result"', text)
        self.assertIn('假模型回复', text)
        status, d = self.get_json('/api/sessions')
        self.assertEqual(len(d['sessions']), 1)
        sid = d['sessions'][0]['id']
        s = self.app.sessions.load(sid)
        roles = [m['role'] for m in s.messages]
        self.assertIn('user', roles)
        self.assertIn('assistant', roles)
        status, d = self.get_json('/api/jobs')
        self.assertTrue(d['jobs'])
        self.assertTrue(d['jobs'][0]['ok'])
        # 同 client_req_id 重发只回放不重跑
        calls_before = len(self.app.llm.calls)
        status, _h, payload = self.req('POST', '/api/chat', body={
            'message': '你好，介绍一下', 'client_req_id': 'req-cov-0001'})
        self.assertEqual(status, 200)
        self.assertEqual(len(self.app.llm.calls), calls_before)

    def test_chat_with_attachment_and_vision_input(self):
        (self.ws_root / 'inputs' / '图.png').write_bytes(b'\x89PNGxxxx')
        (self.ws_root / 'inputs' / '表.txt').write_text('数据', encoding='utf-8')
        status, _h, payload = self.req('POST', '/api/chat', body={
            'message': '看附件',
            'attachments': ['inputs/图.png', 'inputs/表.txt',
                            'outputs/越界.txt']})
        self.assertEqual(status, 200)
        self.assertIn('假模型回复', payload.decode('utf-8'))
        sent = json.dumps(self.app.llm.calls[-1], ensure_ascii=False)
        self.assertIn('inputs/表.txt', sent)
        self.assertNotIn('越界', sent)

    def test_attachment_delete_flow(self):
        (self.ws_root / 'inputs' / 'att.txt').write_text('附件', encoding='utf-8')
        sid = self.new_session('附件会话')
        self.app.sessions.add_message(
            sid, 'user', '带附件',
            extra={'attachments': [{'path': 'inputs/att.txt',
                                    'name': 'att.txt', 'size': 6}]})
        ts = self.app.sessions.load(sid).messages[-1]['ts']
        status, d = self.post_json('/api/attachment/delete',
                                   {'session_id': sid, 'ts': ts,
                                    'path': 'inputs/att.txt'})
        self.assertEqual(status, 200, d)
        self.assertFalse((self.ws_root / 'inputs' / 'att.txt').exists())
        status, d = self.post_json('/api/attachment/delete',
                                   {'session_id': sid})
        self.assertEqual(status, 400)
        status, d = self.post_json('/api/attachment/delete',
                                   {'session_id': '不存在', 'ts': 1,
                                    'path': 'inputs/x.txt'})
        self.assertEqual(status, 404)

    def test_open_folder_mocked(self):
        (self.ws_root / 'outputs' / 'a.md').write_text('x', encoding='utf-8')
        with mock.patch('server.httpd.subprocess.Popen') as popen:
            status, d = self.get_json(
                '/api/open-folder?path=' + quote('outputs/a.md'))
        self.assertEqual(status, 200, d)
        self.assertTrue(d['ok'])
        popen.assert_called_once()
        status, d = self.get_json('/api/open-folder?path=' + quote('../x'))
        self.assertEqual(status, 400)
        status, d = self.get_json(
            '/api/open-folder?path=' + quote('outputs/不存在.md'))
        self.assertEqual(status, 404)

    def test_preview_office_and_pdf(self):
        (self.ws_root / 'outputs' / 'doc.pdf').write_bytes(b'%PDF-1.4 x')
        status, d = self.get_json('/api/preview?path=' + quote('outputs/doc.pdf'))
        self.assertEqual(d['type'], 'pdf')
        (self.ws_root / 'outputs' / 'deck.pptx').write_bytes(b'fake')
        status, d = self.get_json(
            '/api/preview?path=' + quote('outputs/deck.pptx'))
        self.assertIn(d['type'], ('unsupported', 'doc'))
        if importlib_ok('docx'):
            import docx
            doc = docx.Document()
            doc.add_paragraph('Word 预览正文')
            doc.save(str(self.ws_root / 'outputs' / 'w.docx'))
            status, d = self.get_json(
                '/api/preview?path=' + quote('outputs/w.docx'))
            self.assertEqual(d['type'], 'doc')
            self.assertIn('Word 预览正文', d['text'])
        if importlib_ok('openpyxl'):
            import openpyxl
            wb = openpyxl.Workbook()
            wb.active.append(['列A', '列B'])
            wb.active.append([1, 2])
            wb.save(str(self.ws_root / 'outputs' / 't.xlsx'))
            status, d = self.get_json(
                '/api/preview?path=' + quote('outputs/t.xlsx'))
            self.assertEqual(d['type'], 'doc')
            self.assertIn('列A | 列B', d['text'])

    def test_test_llm_and_deps_install_busy(self):
        status, d = self.post_json('/api/test_llm', {})
        self.assertEqual(status, 400)
        status, d = self.post_json('/api/test_llm', {
            'base_url': 'http://169.254.169.254/v1', 'model': 'x'})
        self.assertEqual(status, 400)   # 云元数据地址拒绝探测
        status, d = self.post_json('/api/test_llm', {
            'base_url': 'http://127.0.0.1:9/v1', 'model': 'x'})
        self.assertEqual(status, 502)
        self.assertFalse(d['ok'])
        self.app._busy = True
        try:
            status, d = self.post_json('/api/deps/install',
                                       {'confirm': True})
            self.assertEqual(status, 409)
        finally:
            self.app._busy = False

    def test_stop_extend_confirm_owner_flow(self):
        # 先拿服务端签发的 wbclient cookie 作为 owner 身份
        _s, headers, _p = self.req('GET', '/api/sessions')
        cookie = ''
        for k, v in headers.items():
            if k.lower() == 'set-cookie' and v.startswith('wbclient='):
                cookie = v.split(';')[0]
        self.assertTrue(cookie, headers)
        from server.httpd import Handler as _H  # noqa: F401
        # 用 cookie 请求一次，服务端从签名 cookie 认出 client id；
        # owner 直接设为该 id（从 cookie 值取）
        owner = cookie.split('=', 1)[1].split('.')[0]
        stopped = []
        self.app._running = mock.Mock(
            request_stop=lambda: stopped.append(True))
        self.app._running_owner = owner
        self.app._running_watch = {'deadline': time.monotonic() + 60}
        try:
            status, d = self.post_json('/api/stop', {},
                                       headers={'Cookie': cookie})
            self.assertEqual(status, 200, d)
            self.assertTrue(d['running'])
            self.assertEqual(stopped, [True])
            before = self.app._running_watch['deadline']
            status, d = self.post_json('/api/extend', {'seconds': 120},
                                       headers={'Cookie': cookie})
            self.assertTrue(d['extended'])
            self.assertGreater(self.app._running_watch['deadline'], before)
            # 无 cookie 的别人停不了
            status, d = self.post_json('/api/stop', {})
            self.assertEqual(status, 403)
            # confirm/answer：owner 匹配才 applied
            box = ConfirmBox(lambda kind, **kw: None, self.app)
            box.owner = owner
            self.app._pending_confirm = box
            status, d = self.post_json('/api/confirm', {'approved': True})
            self.assertEqual(status, 403)
            status, d = self.post_json('/api/confirm', {'approved': True},
                                       headers={'Cookie': cookie})
            self.assertTrue(d['applied'])
            self.assertTrue(box.result)
            status, d = self.post_json('/api/answer', {'answer': '选A'},
                                       headers={'Cookie': cookie})
            self.assertTrue(d['applied'])
            self.assertEqual(box.answer, '选A')
        finally:
            self.app._running = None
            self.app._running_owner = ''
            self.app._running_watch = None
            self.app._pending_confirm = None

    def test_page_presence_sse_disconnect(self):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
        conn.request('GET', '/api/page/presence?id=presence-1')
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        self.assertIn('text/event-stream',
                      resp.getheader('Content-Type') or '')
        deadline = time.monotonic() + 5
        while 'presence-1' not in self.app._pages \
                and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertIn('presence-1', self.app._pages)
        resp.close()
        conn.close()
        deadline = time.monotonic() + 12
        while 'presence-1' in self.app._pages \
                and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertNotIn('presence-1', self.app._pages)
        status, d = self.get_json('/api/page/presence')
        self.assertEqual(status, 400)

    def test_serve_binds_and_banner(self):
        from server.httpd import serve
        cfg = _config(self.tmp / 'serve-ws')
        import socket as _sock
        probe = _sock.socket()
        probe.bind(('127.0.0.1', 0))
        free_port = probe.getsockname()[1]
        probe.close()
        server = serve(cfg, host='127.0.0.1', port=free_port)
        try:
            port = server.server_address[1]
            self.assertGreater(port, 0)
            t = threading.Thread(
                target=lambda: server.serve_forever(poll_interval=0.05),
                daemon=True)
            t.start()
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
            conn.request('GET', '/api/health')
            resp = conn.getresponse()
            d = json.loads(resp.read().decode('utf-8'))
            conn.close()
            self.assertTrue(d['ok'])
            self.assertTrue(_probe_workbench('127.0.0.1', port))
        finally:
            server.shutdown()
            server.server_close()

    def test_serve_port_zero_uses_ephemeral_not_config(self):
        # 回归：serve(port=0) 旧逻辑 `port or config端口` 把 0 当未传，
        # 回落到 config 的 9 并递增重试。0 必须表示系统分配临时端口。
        from server.httpd import serve
        cfg = _config(self.tmp / 'serve-zero-ws')
        self.assertEqual(cfg['server']['port'], 9)
        server = serve(cfg, host='127.0.0.1', port=0)
        try:
            port = server.server_address[1]
            self.assertGreater(port, 0)
            self.assertNotIn(port, range(9, 29))  # 非 config 端口及递增段
            self.assertEqual(server.agent_server._bind_port, port)
        finally:
            server.server_close()

    def test_serve_port_zero_tries_once_only(self):
        # 回归：port=0 绑定失败时只试一次，不进 +1..+19 递增重试
        # （否则会去试 1..19 等特权端口），也不回落 config 端口。
        import server.httpd as httpd_mod
        cfg = _config(self.tmp / 'serve-zero-mock-ws')
        cfg['server']['port'] = 18080
        with mock.patch.object(httpd_mod, 'AgentServer',
                               return_value=mock.MagicMock()), \
                mock.patch.object(httpd_mod, 'AgentHTTPServer',
                                  side_effect=OSError('bind 失败')) as ctor:
            with self.assertRaises(RuntimeError):
                httpd_mod.serve(cfg, host='127.0.0.1', port=0)
        self.assertEqual(ctor.call_count, 1)
        self.assertEqual(ctor.call_args[0][0], ('127.0.0.1', 0))


def importlib_ok(name):
    import importlib.util
    return importlib.util.find_spec(name) is not None


if __name__ == '__main__':
    unittest.main()

