# -*- coding: utf-8 -*-
"""C 批 2：切换工作区免重启（成功/任务中拒绝/无效路径保持旧区）。"""
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from server.httpd import (AgentServer, Handler,  # noqa: E402
                          WorkspaceSwitchError)


def _cfg(root):
    return {
        'model': {'base_url': 'http://127.0.0.1:9/v1', 'api_key': '',
                  'name': 'm1'},
        'workspace': {'root': str(root)},
        'server': {'host': '127.0.0.1', 'port': 8080, 'auto_exit': False},
        'limits': {}, 'memory': {}, 'prompt': {}, 'security': {},
        'logging': {},
    }


class TestWorkspaceSwitch(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.prog = self.tmp / 'prog'
        self.prog.mkdir()
        self.a = self.tmp / '区A'
        self.b = self.tmp / '区B'
        cfg_path = self.a / '.agent' / 'config.json'
        cfg_path.parent.mkdir(parents=True)
        cfg_path.write_text(json.dumps(_cfg(self.a)), encoding='utf-8')
        self.app = AgentServer(_cfg(self.a), config_path=str(cfg_path),
                               program_dir=str(self.prog))

    def tearDown(self):
        try:
            self.app.batch.close()
        except Exception:
            pass
        try:
            self.app.rag.close()
        except Exception:
            pass

    def test_switch_success_lands_in_new_workspace(self):
        s_old = self.app.sessions.create('旧区会话')
        self.app.memory.save_fact('旧区事实甲', source='test')
        r = self.app.switch_workspace(str(self.b))
        self.assertTrue(r['switched'])
        self.assertEqual(Path(self.app.ws.root), self.b.resolve())
        # 新会话/记忆落新区，旧区数据原地不动
        s_new = self.app.sessions.create('新区会话')
        self.assertEqual([x['title'] for x in self.app.sessions.list_all()],
                         ['新区会话'])
        self.assertEqual(self.app.memory.all_facts(), [])
        self.app.memory.save_fact('新区事实乙', source='test')
        self.assertTrue((self.b / '.agent' / 'memory.db').is_file())
        # 配置与指针指向新区
        self.assertEqual(self.app.config['workspace']['root'],
                         str(self.b.resolve()))
        self.assertTrue((self.b / '.agent' / 'config.json').is_file())
        pointer = (self.prog / '.workspace-root').read_text(
            encoding='utf-8').strip()
        self.assertIn('区B', pointer)
        # 切回旧区：旧会话与旧记忆还在
        self.app.switch_workspace(str(self.a))
        titles = [x['title'] for x in self.app.sessions.list_all()]
        self.assertEqual(titles, ['旧区会话'])
        facts = [f['content'] for f in self.app.memory.all_facts()]
        self.assertIn('旧区事实甲', facts)
        self.assertNotEqual(s_old.id, s_new.id)

    def test_switch_rejected_while_busy(self):
        self.app._busy = True
        try:
            with self.assertRaises(WorkspaceSwitchError) as cm:
                self.app.switch_workspace(str(self.b))
            self.assertEqual(cm.exception.status, 409)
        finally:
            self.app._busy = False
        self.assertEqual(Path(self.app.ws.root), self.a.resolve())
        self.assertFalse((self.b / '.agent' / 'config.json').exists())

    def test_switch_rejected_while_batch_active(self):
        self.app.batch.jobs['j1'] = {'id': 'j1', 'status': 'pending',
                                     'items': []}
        with self.assertRaises(WorkspaceSwitchError) as cm:
            self.app.switch_workspace(str(self.b))
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(Path(self.app.ws.root), self.a.resolve())

    def test_switch_rejected_while_activity(self):
        # chat 刚进门、还没占 busy 的窗口靠活动计数关上
        self.assertTrue(self.app._begin_activity())
        try:
            with self.assertRaises(WorkspaceSwitchError) as cm:
                self.app.switch_workspace(str(self.b))
            self.assertEqual(cm.exception.status, 409)
        finally:
            self.app._end_activity()
        self.assertEqual(Path(self.app.ws.root), self.a.resolve())

    def test_invalid_path_keeps_old_workspace(self):
        f = self.tmp / '是个文件'
        f.write_text('x', encoding='utf-8')
        with self.assertRaises(WorkspaceSwitchError):
            self.app.switch_workspace(str(f))
        self.assertEqual(Path(self.app.ws.root), self.a.resolve())
        self.assertEqual(self.app.config['workspace']['root'], str(self.a))
        # 旧区仍可正常建会话
        self.app.sessions.create('仍可用')
        self.assertEqual(len(self.app.sessions.list_all()), 1)

    def test_broken_new_config_keeps_old_workspace(self):
        (self.b / '.agent').mkdir(parents=True)
        (self.b / '.agent' / 'config.json').write_text(
            '{不是json', encoding='utf-8')
        with self.assertRaises(WorkspaceSwitchError):
            self.app.switch_workspace(str(self.b))
        self.assertEqual(Path(self.app.ws.root), self.a.resolve())

    def test_new_workspace_config_is_loaded(self):
        (self.b / '.agent').mkdir(parents=True)
        cfg = _cfg(self.b)
        cfg['model']['name'] = '新区模型'
        cfg['prompt'] = {'role': '新区角色', 'rules': ['新区铁律']}
        (self.b / '.agent' / 'config.json').write_text(
            json.dumps(cfg, ensure_ascii=False), encoding='utf-8')
        self.app.switch_workspace(str(self.b))
        self.assertEqual(self.app.config['model']['name'], '新区模型')
        self.assertEqual(self.app.agent_role, '新区角色')
        self.assertEqual(self.app.agent_rules, ['新区铁律'])

    def _post_settings(self, payload):
        # 不起真 HTTP：构造 Handler 壳，捕获 _err/_json 响应
        h = object.__new__(Handler)
        h.server = types.SimpleNamespace(agent_server=self.app)
        h._read_json_body = lambda: payload
        out = {}
        h._err = lambda code, msg: out.update(code=code, error=msg)
        h._json = lambda obj, code=200: out.update(code=code, body=obj)
        h._settings = lambda: {'ok': True}
        h._post_api_settings({})
        return out

    def test_settings_invalid_field_does_not_switch(self):
        # 复审 B1：同单改工作区 + 非法字段 -> 报错且工作区未切，
        # 不能先切后存失败误导用户以为还在旧区。
        for bad in ({'limits': {'max_upload_mb': 'abc'}},
                    {'model': {'max_tokens': -1}},
                    {'rag': {'top_k': 0}}):
            payload = dict(bad, workspace={'root': str(self.b)})
            out = self._post_settings(payload)
            self.assertEqual(out['code'], 400, bad)
            self.assertIn('未切换工作区', out['error'])
            self.assertEqual(Path(self.app.ws.root), self.a.resolve())
            self.assertFalse((self.b / '.agent' / 'config.json').exists())

    def test_settings_save_failure_after_switch_says_switched(self):
        # 校验已前置，残余落盘失败：响应必须明说已切换并带
        # workspace_switched 标记让前端刷新到新区。
        with mock.patch.object(self.app, 'save_config',
                               side_effect=OSError('disk full')):
            out = self._post_settings(
                {'workspace': {'root': str(self.b)},
                 'model': {'name': '新区模型名'}})
        self.assertEqual(out['code'], 500)
        self.assertTrue(out['body']['workspace_switched'])
        self.assertIn('已切换到新工作区', out['body']['error'])
        self.assertEqual(Path(self.app.ws.root), self.b.resolve())

    def test_settings_switch_and_save_lands_in_new_config(self):
        out = self._post_settings(
            {'workspace': {'root': str(self.b)},
             'model': {'name': '同单新模型'}})
        self.assertEqual(out['code'], 200)
        self.assertEqual(Path(self.app.ws.root), self.b.resolve())
        on_disk = json.loads(
            (self.b / '.agent' / 'config.json').read_text(
                encoding='utf-8'))
        self.assertEqual(on_disk['model']['name'], '同单新模型')

    def test_same_root_is_noop(self):
        r = self.app.switch_workspace(str(self.a))
        self.assertFalse(r['switched'])
        self.assertEqual(Path(self.app.ws.root), self.a.resolve())


if __name__ == '__main__':
    unittest.main()
