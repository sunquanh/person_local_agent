# -*- coding: utf-8 -*-
"""工具集补测试：文件/代码/记忆/办公/协作工具真执行断言。

覆盖 agent/tools.py 各工具的成功与失败分支。只用临时工作区，
子进程只跑本机 echo/python，不联网。办公库缺失时对应项 skip。
"""
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent.memory import Memory  # noqa: E402
from agent.tools import (  # noqa: E402
    Tool, ToolRegistry, ToolResult, _blank_stdio, _closest_snippets,
    _decode, _is_dangerous, _kill_process_tree, _read_text_best_effort,
    _wait_subprocess, detect_optional_deps)
from agent.workspace import SessionCtx, Workspace  # noqa: E402

HAS_DOCX = importlib.util.find_spec('docx') is not None
HAS_XLSX = importlib.util.find_spec('openpyxl') is not None


class _ToolsBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ws = Workspace(str(self.tmp / 'ws'))
        self.ws.set_session(SessionCtx('sess-tools-1', '工具测试', '2026-12-12'))
        self.mem = Memory(str(self.tmp / 'ws' / '.agent' / 'memory.db'))
        self.reg = self._registry()

    def _registry(self, **kw):
        kw.setdefault('profile', 'trusted')
        return ToolRegistry(self.ws, self.mem, **kw)

    def run_tool(self, name, args=None, reg=None):
        tool = (reg or self.reg).get(name)
        self.assertIsNotNone(tool, f'工具未注册: {name}')
        return tool.execute(args or {})


class TestToolPrimitives(unittest.TestCase):
    def test_result_ok_inference_and_fail(self):
        self.assertTrue(ToolResult('完成').ok)
        self.assertFalse(ToolResult('❌ 失败').ok)
        self.assertFalse(ToolResult('⛔ 拒绝').ok)
        self.assertFalse(ToolResult('⏱️ 超时').ok)
        self.assertTrue(ToolResult('❌ 但显式 ok', ok=True).ok)
        r = ToolResult.fail('坏了', code='bad', hint='重试')
        self.assertEqual(r.text, '❌ 坏了')
        self.assertFalse(r.ok)
        self.assertEqual(r.to_dict(),
                         {'text': '❌ 坏了', 'artifacts': [],
                          'ok': False, 'code': 'bad'})
        self.assertEqual(ToolResult.fail('❌ 已有前缀').text, '❌ 已有前缀')
        self.assertEqual(ToolResult(None).text, '')

    def test_tool_schema_and_execute_wrapping(self):
        t = Tool('echo', '说明', {'type': 'object'}, lambda a: 'hi ' + a['x'])
        sch = t.schema()
        self.assertEqual(sch['function']['name'], 'echo')
        self.assertEqual(t.execute({'x': 'y'}).text, 'hi y')
        self.assertEqual(t.execute(None).text.startswith('❌ 工具执行失败'), True)

        def boom(a):
            raise ValueError('炸了')
        r = Tool('boom', '', {}, boom).execute({})
        self.assertFalse(r.ok)
        self.assertIn('ValueError: 炸了', r.text)
        r2 = Tool('r', '', {}, lambda a: ToolResult('原样', artifacts=['a'])).execute({})
        self.assertEqual(r2.artifacts, ['a'])

    def test_is_dangerous(self):
        for cmd in ('rm -rf /tmp/x', 'git push origin main', 'DROP TABLE users',
                    'Remove-Item -Recurse x', 'shutdown /s', 'format C:'):
            self.assertTrue(_is_dangerous(cmd), cmd)
        for cmd in ('ls -la', 'git status', 'echo hello', 'python check.py'):
            self.assertFalse(_is_dangerous(cmd), cmd)

    def test_decode_fallbacks(self):
        self.assertEqual(_decode(b''), '')
        self.assertEqual(_decode('中文'.encode('utf-8')), '中文')
        self.assertEqual(_decode('中文'.encode('gbk')), '中文')

    def test_read_text_best_effort_gbk(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'a.txt'
            p.write_bytes('中文内容'.encode('gbk'))
            text, enc = _read_text_best_effort(p)
            self.assertEqual(text, '中文内容')
            self.assertEqual(enc, 'gb18030')

    def test_detect_optional_deps_shape(self):
        deps = detect_optional_deps()
        self.assertEqual(set(deps), {'python-docx', 'openpyxl', 'python-pptx',
                                     'pypdf', 'Pillow'})
        self.assertTrue(all(isinstance(v, bool) for v in deps.values()))
        self.assertEqual(deps['python-docx'], HAS_DOCX)

    def test_closest_snippets(self):
        text = 'alpha line\nbeta target line\ngamma line\n'
        hits = _closest_snippets(text, 'beta target lin')
        self.assertTrue(hits)
        self.assertIn('beta', hits[0])
        self.assertEqual(_closest_snippets('', 'x'), [])
        self.assertEqual(_closest_snippets(text, ''), [])
        self.assertEqual(_closest_snippets(text, 'zzzzzzzzzz'), [])

    def test_blank_stdio(self):
        proc = subprocess.Popen([sys.executable, '-c', 'pass'],
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,
                                stdin=subprocess.PIPE)
        out, err = _blank_stdio(proc)
        self.assertEqual((out, err), (b'', b''))
        proc.wait(timeout=5)
        fake = types.SimpleNamespace(stdout=None, stderr=None, stdin=None,
                                     encoding='utf-8')
        self.assertEqual(_blank_stdio(fake), ('', ''))

    def test_kill_process_tree_real(self):
        proc = subprocess.Popen(
            [sys.executable, '-c', 'import time; time.sleep(30)'],
            start_new_session=(os.name != 'nt'))
        _kill_process_tree(proc)
        self.assertIsNotNone(proc.wait(timeout=10))

    def test_wait_subprocess_finished_and_input(self):
        proc = subprocess.Popen(
            [sys.executable, '-c',
             'import sys; print(sys.stdin.read().upper())'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        out, err, outcome = _wait_subprocess(proc, 10, input_data='abc')
        self.assertEqual(outcome, 'finished')
        self.assertIn('ABC', out)

    def test_wait_subprocess_timeout(self):
        proc = subprocess.Popen(
            [sys.executable, '-c', 'import time; time.sleep(30)'],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=(os.name != 'nt'))
        _out, _err, outcome = _wait_subprocess(proc, 0.5)
        self.assertEqual(outcome, 'timeout')
        self.assertIsNotNone(proc.poll())

    def test_wait_subprocess_stopped_and_uncertain(self):
        proc = subprocess.Popen(
            [sys.executable, '-c', 'import time; time.sleep(30)'],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=(os.name != 'nt'))
        _o, _e, outcome = _wait_subprocess(proc, 30, stop_check=lambda: True)
        self.assertEqual(outcome, 'stopped')

        # stop_check 抛错按不停处理，进程自己结束
        proc2 = subprocess.Popen([sys.executable, '-c', 'print(1)'],
                                 stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)

        def bad_check():
            raise RuntimeError('x')
        out, _e, outcome = _wait_subprocess(proc2, 10, stop_check=bad_check)
        self.assertEqual((outcome, out.strip()), ('finished', '1'))

        # uncertain：杀不掉（poll 恒 None）且 communicate 抛错
        fake = mock.Mock()
        fake.communicate.side_effect = [subprocess.TimeoutExpired('x', 1),
                                        RuntimeError('收不回')]
        fake.poll.return_value = None
        fake.stdout = fake.stderr = fake.stdin = None
        fake.encoding = 'utf-8'
        with mock.patch('agent.tools._kill_process_tree'):
            out, err, outcome = _wait_subprocess(
                fake, 30, stop_check=lambda: True)
        self.assertEqual(outcome, 'uncertain')
        self.assertEqual((out, err), ('', ''))


class TestApprovalPolicy(_ToolsBase):
    def test_write_auto_approved_matrix(self):
        ro = self._registry(profile='readonly')
        self.assertFalse(ro.write_auto_approved('write_file', 'outputs/a.md'))
        for profile in ('auto_edit', 'trusted'):
            reg = self._registry(profile=profile)
            self.assertTrue(reg.write_auto_approved('delete_file', 'notes/a'))
        sg = self._registry(profile='suggest')
        self.assertTrue(sg.write_auto_approved('write_file', 'outputs/a.md'))
        self.assertTrue(sg.write_auto_approved('write_file', 'notes/a.md'))
        self.assertFalse(sg.write_auto_approved('write_file', 'inputs/a.md'))
        self.assertFalse(sg.write_auto_approved('delete_file', 'outputs/a'))
        sg2 = self._registry(profile='suggest',
                             auto_approve={'write_outputs': False,
                                           'delete_move': True})
        self.assertFalse(sg2.write_auto_approved('write_file', 'outputs/a'))
        self.assertTrue(sg2.write_auto_approved('move_file', 'outputs/a'))

    def test_cmd_auto_approved_matrix(self):
        sg = self._registry(profile='suggest')
        self.assertTrue(sg.cmd_auto_approved('git status'))
        self.assertTrue(sg.cmd_auto_approved('ls -la'))
        self.assertFalse(sg.cmd_auto_approved('python evil.py'))
        self.assertFalse(sg.cmd_auto_approved('echo x > /tmp/y'))  # 重定向
        self.assertFalse(sg.cmd_auto_approved('dir && del x'))     # 连接符
        self.assertFalse(sg.cmd_auto_approved('rm -rf x'))
        self.assertFalse(sg.cmd_auto_approved(''))
        tr = self._registry(profile='trusted')
        self.assertTrue(tr.cmd_auto_approved('python anything.py'))
        self.assertFalse(tr.cmd_auto_approved('git push'))  # 危险永不自动
        ro = self._registry(profile='readonly')
        self.assertFalse(ro.cmd_auto_approved('ls'))
        bad = self._registry(profile='不存在的档位')
        self.assertEqual(bad.profile, 'suggest')

    def test_remember_cmd(self):
        reg = self._registry(profile='suggest')
        reg.remember_cmd('python  check.py')
        self.assertIn('python check.py', reg.session_allow)
        self.assertTrue(reg.cmd_auto_approved('python check.py'))
        reg.remember_cmd('python check.py')   # 不重复记
        self.assertEqual(reg.session_allow.count('python check.py'), 1)
        reg.remember_cmd('rm -rf /')          # 危险不记
        self.assertNotIn('rm -rf /', reg.session_allow)
        reg.remember_cmd('   ')
        self.assertEqual(len(reg.session_allow), 1)

    def test_schemas_strong_model_truncates_desc(self):
        normal = self._registry()
        strong = self._registry(strong_model=True)
        n_desc = normal.schemas()[0]['function']['description']
        s_desc = strong.schemas()[0]['function']['description']
        self.assertLessEqual(len(s_desc), 60)
        self.assertLess(len(s_desc), len(n_desc))
        self.assertEqual(len(normal.schemas()), len(strong.schemas()))
        self.assertIsNone(normal.get('不存在的工具'))

    def test_no_code_exec_no_delegate_registration(self):
        reg = self._registry(allow_code_exec=False, allow_delegate=False)
        self.assertIsNone(reg.get('run_command'))
        self.assertIsNone(reg.get('execute_python'))
        self.assertIsNone(reg.get('delegate_task'))
        self.assertIsNotNone(reg.get('read_file'))


class TestFileTools(_ToolsBase):
    def test_write_read_edit_roundtrip(self):
        r = self.run_tool('write_file', {'path': 'outputs/report.md',
                                         'content': '第一行\n第二行\n'})
        self.assertTrue(r.ok, r.text)
        self.assertEqual(len(r.artifacts), 1)
        rel = r.artifacts[0]
        self.assertTrue((self.ws.root / rel).is_file())
        # 别名回读：AI 写的 outputs/report.md 能读到会话子目录真文件
        r = self.run_tool('read_file', {'path': 'outputs/report.md'})
        self.assertIn('第一行', r.text)
        r = self.run_tool('edit_file', {'path': 'outputs/report.md',
                                        'old': '第二行', 'new': '改后行'})
        self.assertTrue(r.ok, r.text)
        self.assertIn('改后行',
                      self.run_tool('read_file',
                                    {'path': 'outputs/report.md'}).text)

    def test_read_file_paging_and_offset_beyond(self):
        self.run_tool('write_file', {'path': 'notes/long.txt',
                                     'content': '0123456789' * 10})
        r = self.run_tool('read_file', {'path': 'notes/long.txt',
                                        'offset': 90, 'limit': 5})
        self.assertIn('从第 90 字符起', r.text)
        self.assertIn('offset=95', r.text)   # 续读提示
        r = self.run_tool('read_file', {'path': 'notes/long.txt',
                                        'offset': 9999})
        self.assertIn('已到文件末尾', r.text)
        r = self.run_tool('read_file', {'path': 'notes/long.txt',
                                        'offset': '坏值', 'limit': '坏值'})
        self.assertIn('0123456789', r.text)  # 坏参数回落默认

    def test_read_file_too_big_and_missing_and_sensitive(self):
        p = self.ws.root / 'notes' / 'big.bin'
        p.write_bytes(b'x' * 2048)
        r = self.run_tool('read_file', {'path': 'notes/big.bin', 'max_mb': 0})
        self.assertIn('文件过大', r.text)
        r = self.run_tool('read_file', {'path': 'notes/不存在.txt'})
        self.assertFalse(r.ok)
        (self.ws.root / '.env').write_text('SECRET=1', encoding='utf-8')
        r = self.run_tool('read_file', {'path': '.env'})
        self.assertFalse(r.ok)
        self.assertIn('敏感', r.text)

    def test_edit_file_errors(self):
        self.run_tool('write_file', {'path': 'notes/e.txt',
                                     'content': 'foo bar foo\n'})
        r = self.run_tool('edit_file', {'path': 'notes/e.txt',
                                        'old': '', 'new': 'x'})
        self.assertFalse(r.ok)
        self.assertIn('必须提供 old', r.text)
        r = self.run_tool('edit_file', {'path': 'notes/e.txt',
                                        'old': 'foo', 'new': 'baz'})
        self.assertFalse(r.ok)
        self.assertIn('出现 2 次', r.text)
        r = self.run_tool('edit_file', {'path': 'notes/e.txt', 'old': 'foo',
                                        'new': 'baz', 'all': True})
        self.assertIn('替换 2 处', r.text)
        r = self.run_tool('edit_file', {'path': 'notes/e.txt',
                                        'old': 'foo bar baz', 'new': 'x'})
        self.assertFalse(r.ok)
        self.assertIn('找不到', r.text)
        self.assertIn('最相近的片段', r.text)

    def test_list_dir_glob_grep(self):
        (self.ws.root / 'notes' / 'a.md').write_text('关键词甲', encoding='utf-8')
        (self.ws.root / 'notes' / 'b.txt').write_text('别的', encoding='utf-8')
        (self.ws.root / 'notes' / '.env').write_text('SECRET=1', encoding='utf-8')
        (self.ws.root / 'notes' / 'sub').mkdir()
        r = self.run_tool('list_dir', {'path': 'notes'})
        self.assertIn('a.md', r.text)
        self.assertIn('sub', r.text)
        self.assertNotIn('.env', r.text)     # 敏感文件连名字都不列
        r = self.run_tool('list_dir', {'path': 'notes/a.md'})
        self.assertFalse(r.ok)               # 不是目录
        r = self.run_tool('glob_search', {'pattern': r'.*\.md$',
                                          'path': 'notes'})
        self.assertIn('a.md', r.text)
        r = self.run_tool('glob_search', {'pattern': '不存在的模式zzz',
                                          'path': 'notes'})
        self.assertIn('未找到', r.text)
        r = self.run_tool('glob_search', {'pattern': 'env', 'path': 'notes'})
        self.assertNotIn('.env', r.text)
        r = self.run_tool('grep_search', {'pattern': '关键词',
                                          'path': 'notes'})
        self.assertIn('a.md:1:', r.text)
        r = self.run_tool('grep_search', {'pattern': 'SECRET',
                                          'path': 'notes'})
        self.assertIn('未找到', r.text)       # .env 内容 grep 不出来

    def test_mkdir_move_delete(self):
        r = self.run_tool('mkdir', {'path': 'outputs/subdir'})
        self.assertTrue(r.ok, r.text)
        self.run_tool('write_file', {'path': 'notes/m.txt', 'content': 'm'})
        r = self.run_tool('move_file', {'path': 'notes/m.txt',
                                        'to': 'notes/m2.txt'})
        self.assertTrue(r.ok, r.text)
        self.assertTrue((self.ws.root / 'notes' / 'm2.txt').is_file())
        self.run_tool('write_file', {'path': 'notes/m.txt', 'content': 'm'})
        r = self.run_tool('move_file', {'path': 'notes/m.txt',
                                        'to': 'notes/m2.txt'})
        self.assertFalse(r.ok)
        self.assertIn('目标已存在', r.text)
        r = self.run_tool('delete_file', {'path': 'notes/m2.txt'})
        self.assertTrue(r.ok, r.text)
        self.assertFalse((self.ws.root / 'notes' / 'm2.txt').exists())
        # 非空目录删不掉，空目录可以
        (self.ws.root / 'outputs' / 'subdir' / 'x.txt').write_text('x')
        r = self.run_tool('delete_file', {'path': 'outputs/subdir'})
        self.assertFalse(r.ok)
        self.assertIn('目录非空', r.text)
        (self.ws.root / 'outputs' / 'subdir' / 'x.txt').unlink()
        r = self.run_tool('delete_file', {'path': 'outputs/subdir'})
        self.assertIn('已删除空目录', r.text)
        # inputs 不在 managed 白名单
        r = self.run_tool('delete_file', {'path': 'inputs/x.txt'})
        self.assertFalse(r.ok)


class TestCodeTools(_ToolsBase):
    def test_run_command_success_and_nonzero(self):
        r = self.run_tool('run_command', {'command': 'echo hello-tools'})
        self.assertTrue(r.ok, r.text)
        self.assertIn('hello-tools', r.text)
        self.assertIn('(exit 0)', r.text)
        r = self.run_tool('run_command', {'command': 'exit 3'})
        self.assertFalse(r.ok)
        self.assertIn('(exit 3)', r.text)

    def test_run_command_stderr_and_truncation(self):
        cmd = (f'"{sys.executable}" -c "import sys; '
               f'print(\'out-line\'); print(\'err-line\', file=sys.stderr)"')
        r = self.run_tool('run_command', {'command': cmd})
        self.assertIn('[stderr]', r.text)
        self.assertIn('err-line', r.text)
        cmd = f'"{sys.executable}" -c "print(\'o\'*9000)"'
        r = self.run_tool('run_command', {'command': cmd})
        self.assertIn('已截断', r.text)
        self.assertLess(len(r.text), 8300)

    def test_run_command_dangerous_gates(self):
        # 无确认回调：拒绝且不执行
        r = self.run_tool('run_command', {'command': 'rm -rf /tmp/whatever'})
        self.assertFalse(r.ok)
        self.assertIn('危险命令被拒绝', r.text)
        # 回调拒绝
        reg = self._registry(confirm_callback=lambda cmd: False)
        r = self.run_tool('run_command', {'command': 'git push'},
                          reg=reg)
        self.assertIn('用户拒绝执行', r.text)
        # 回调批准后真执行（echo 冒充：危险词在 echo 参数里，无副作用）
        seen = []
        reg = self._registry(
            confirm_callback=lambda cmd: seen.append(cmd) or True)
        r = self.run_tool('run_command',
                          {'command': 'echo git push 演示'}, reg=reg)
        self.assertEqual(seen, ['echo git push 演示'])
        self.assertTrue(r.ok, r.text)
        # pre_approved 不重复弹窗
        reg.pre_approved.add('echo git push 演示')
        r = self.run_tool('run_command',
                          {'command': 'echo git push 演示'}, reg=reg)
        self.assertTrue(r.ok, r.text)
        self.assertEqual(len(seen), 1)

    def test_run_command_timeout_and_bad_timeout(self):
        cmd = f'"{sys.executable}" -c "import time; time.sleep(10)"'
        r = self.run_tool('run_command', {'command': cmd, 'timeout': 1})
        self.assertFalse(r.ok)
        self.assertIn('超时', r.text)
        r = self.run_tool('run_command', {'command': 'echo ok',
                                          'timeout': '坏值'})
        self.assertTrue(r.ok, r.text)

    def test_run_command_truncation_keeps_stderr_tail(self):
        # 回归：stdout 超长时旧逻辑 body[:8000] 把拼在尾部的 stderr
        # 整个截掉，报错原因丢失。截断必须保留尾部 stderr。
        # 标记用拼接构造，避免出现在命令回显里造成假绿
        cmd = (f'"{sys.executable}" -c "import sys; '
               f'print(\'o\' * 9000); '
               f'print(\'ERR-TAIL\' + \'-MARKER\', file=sys.stderr); '
               f'sys.exit(3)"')
        r = self.run_tool('run_command', {'command': cmd})
        self.assertFalse(r.ok, r.text[:200])
        self.assertIn('ERR-TAIL-MARKER', r.text)
        self.assertIn('[stderr]', r.text)
        self.assertIn('已截断', r.text)
        self.assertLess(len(r.text), 9000)

    def test_run_command_timeout_keeps_partial_output(self):
        # 回归：超时分支旧逻辑只回超时提示，命令已产生的
        # stdout/stderr 全丢，无法判断卡在哪一步。
        # 标记用拼接构造，避免出现在命令回显里造成假绿
        cmd = (f'"{sys.executable}" -c "import sys, time; '
               f'print(\'partial\' + \'-out\', flush=True); '
               f'print(\'partial\' + \'-err\', file=sys.stderr, flush=True); '
               f'time.sleep(10)"')
        r = self.run_tool('run_command', {'command': cmd, 'timeout': 1})
        self.assertFalse(r.ok)
        self.assertIn('超时', r.text)
        self.assertIn('partial-out', r.text)
        self.assertIn('partial-err', r.text)

    def test_run_command_stopped(self):
        hooks = types.SimpleNamespace(stop_requested=lambda: True)
        reg = self._registry(hooks=hooks)
        cmd = f'"{sys.executable}" -c "import time; time.sleep(10)"'
        r = self.run_tool('run_command', {'command': cmd}, reg=reg)
        self.assertFalse(r.ok)
        self.assertEqual(r.code, 'stopped')

    def test_execute_python_ok_error_timeout(self):
        r = self.run_tool('execute_python',
                          {'code': 'print(6 * 7)'})
        self.assertEqual(r.text.strip(), '42')
        r = self.run_tool('execute_python',
                          {'code': 'raise ValueError("演示错误")'})
        self.assertIn('ValueError', r.text)
        self.assertIn('演示错误', r.text)
        r = self.run_tool('execute_python',
                          {'code': 'import time; time.sleep(10)',
                           'timeout': 1})
        self.assertFalse(r.ok)
        self.assertIn('超时', r.text)
        r = self.run_tool('execute_python', {'code': 'pass'})
        self.assertEqual(r.text, '(无输出)')

    def test_execute_python_frozen_rejected(self):
        with mock.patch.object(sys, 'frozen', True, create=True):
            r = self.run_tool('execute_python', {'code': 'print(1)'})
        self.assertFalse(r.ok)
        self.assertIn('exe 版不支持', r.text)


class TestMemoryAndCollabTools(_ToolsBase):
    def test_memory_save_recall(self):
        r = self.run_tool('memory_save',
                          {'content': '用户在深圳做跨境电商'})
        self.assertIn('已记住', r.text)
        r = self.run_tool('memory_recall', {'query': '跨境电商'})
        self.assertIn('深圳', r.text)
        r = self.run_tool('memory_recall', {'query': '火星基地计划zzz'})
        self.assertIn('没有相关内容', r.text)

    def test_todo_normalizes_and_hooks(self):
        got = []
        hooks = types.SimpleNamespace(update_todos=got.append)
        reg = self._registry(hooks=hooks)
        r = self.run_tool('todo', {'items': [
            {'text': '第一步', 'status': 'done'},
            {'text': '第二步', 'status': 'doing'},
            '第三步',
            {'text': '  ', 'status': 'done'},
            {'text': '第四步', 'status': '怪状态'},
        ]}, reg=reg)
        self.assertIn('1/4 完成', r.text)
        self.assertIn('[x] 第一步', r.text)
        self.assertIn('[~] 第二步', r.text)
        self.assertEqual(len(got[0]), 4)
        self.assertEqual(got[0][-1]['status'], 'pending')
        r = self.run_tool('todo', {'items': []}, reg=reg)
        self.assertFalse(r.ok)

    def test_ask_user_paths(self):
        r = self.run_tool('ask_user', {'question': ''})
        self.assertFalse(r.ok)
        r = self.run_tool('ask_user', {'question': '选哪个？'})
        self.assertIn('无法向用户提问', r.text)
        hooks = types.SimpleNamespace(
            on_ask=lambda q, opts: '选A' if opts else '')
        reg = self._registry(hooks=hooks)
        r = self.run_tool('ask_user',
                          {'question': '选哪个？', 'options': ['A', 'B']},
                          reg=reg)
        self.assertEqual(r.text, '用户回答：选A')
        hooks2 = types.SimpleNamespace(on_ask=lambda q, opts: '')
        reg2 = self._registry(hooks=hooks2)
        r = self.run_tool('ask_user', {'question': '选哪个？'}, reg=reg2)
        self.assertIn('用户未回答', r.text)

    def test_plan_and_final_answer(self):
        got = []
        hooks = types.SimpleNamespace(update_todos=got.append)
        reg = self._registry(hooks=hooks)
        r = self.run_tool('plan', {
            'goal': '做报表',
            'steps': [{'action': '读数据'}, '写报表', {'action': ''}],
            'exit_condition': '报表生成'}, reg=reg)
        self.assertIn('目标: 做报表', r.text)
        self.assertIn('退出条件: 报表生成', r.text)
        self.assertEqual(len(got[0]), 2)
        self.run_tool('write_file', {'path': 'outputs/final.md',
                                     'content': 'x'})
        r = self.run_tool('final_answer', {
            'answer': '结论在这里', 'summary': '一句话',
            'artifacts': ['outputs/final.md', 'outputs/不存在.md']})
        self.assertIn('任务完成', r.text)
        self.assertIn('结论在这里', r.text)
        self.assertEqual(len(r.artifacts), 1)

    def test_delegate_task_errors_and_success(self):
        r = self.run_tool('delegate_task', {'task': ''})
        self.assertIn('缺少 task', r.text)
        r = self.run_tool('delegate_task', {'task': '查一下'})
        self.assertIn('LLM未初始化', r.text)

        captured = {}

        class FakeSubAgent:
            def __init__(self, **kw):
                captured.update(kw)

            def run(self, history, prompt, mode=None, max_turns=None):
                captured['prompt'] = prompt
                captured['mode'] = mode
                return {'response': '子任务结论', 'artifacts': ['outputs/a.md']}

        reg = self._registry(llm=object())
        with mock.patch('agent.core.Agent', FakeSubAgent):
            r = self.run_tool('delegate_task',
                              {'task': '查数据', 'context': '背景'},
                              reg=reg)
        self.assertIn('子任务结论', r.text)
        self.assertEqual(r.artifacts, ['outputs/a.md'])
        self.assertFalse(captured['allow_delegate'])   # 防递归
        self.assertFalse(captured['allow_code_exec'])
        self.assertIn('背景', captured['prompt'])
        self.assertEqual(captured['mode'], 'craft')

        class HoneySubAgent(FakeSubAgent):
            def run(self, *a, **kw):
                return {'response': '哨兵警告', 'honeytoken': True}
        with mock.patch('agent.core.Agent', HoneySubAgent):
            r = self.run_tool('delegate_task', {'task': 'x'}, reg=reg)
        self.assertFalse(r.ok)
        self.assertEqual(r.code, 'honeytoken')

        class BoomSubAgent(FakeSubAgent):
            def run(self, *a, **kw):
                raise RuntimeError('子任务炸了')
        with mock.patch('agent.core.Agent', BoomSubAgent):
            r = self.run_tool('delegate_task', {'task': 'x'}, reg=reg)
        self.assertFalse(r.ok)
        self.assertIn('子任务执行失败', r.text)

    def test_register_mcp_specs_dedup_and_bad_params(self):
        from agent import mcp as mcp_mod
        specs = [
            ('mcp__s__echo', '说明', {'type': 'object', 'properties': {}},
             lambda a: ToolResult('mcp-ok')),
            ('read_file', '重名应跳过', {'type': 'object'},
             lambda a: ToolResult('不该覆盖')),
            ('mcp__s__bad', '参数坏', 'not-a-dict',
             lambda a: ToolResult('bad-ok')),
        ]
        with mock.patch.object(mcp_mod.manager, 'tool_specs',
                               return_value=specs):
            reg = self._registry()
        self.assertEqual(self.run_tool('mcp__s__echo', {}, reg=reg).text,
                         'mcp-ok')
        self.assertEqual(reg.get('mcp__s__bad').parameters,
                         {'type': 'object', 'properties': {}})
        # read_file 没被 MCP 重名工具覆盖
        self.assertIn('读取', reg.get('read_file').description)


class TestOfficeTools(_ToolsBase):
    @unittest.skipUnless(HAS_DOCX, '无 python-docx')
    def test_write_read_word_blocks(self):
        r = self.run_tool('write_word', {
            'path': 'outputs/doc.docx', 'title': '大标题',
            'blocks': [
                {'type': 'heading', 'level': 2, 'text': '章节一'},
                {'type': 'para', 'text': '正文段落'},
                {'type': 'bullet', 'text': '要点甲'},
                {'type': 'number', 'text': '编号一'},
                {'type': 'quote', 'text': '引用句'},
                {'type': 'code', 'text': 'print(1)'},
                {'type': 'table', 'rows': [['列A', '列B'], ['1', None]]},
                '不是dict的块',
            ]})
        self.assertTrue(r.ok, r.text)
        rel = r.artifacts[0]
        r = self.run_tool('read_word', {'path': rel})
        for needle in ('大标题', '章节一', '正文段落', '要点甲',
                       '[表格1]', '列A | 列B'):
            self.assertIn(needle, r.text)

    @unittest.skipUnless(HAS_DOCX, '无 python-docx')
    def test_write_word_legacy_content(self):
        r = self.run_tool('write_word', {
            'path': 'outputs/legacy.docx',
            'content': '# 一级标题\n普通行\n## 二级'})
        self.assertTrue(r.ok, r.text)
        r = self.run_tool('read_word', {'path': r.artifacts[0]})
        self.assertIn('一级标题', r.text)
        self.assertIn('普通行', r.text)

    @unittest.skipUnless(HAS_XLSX, '无 openpyxl')
    def test_write_read_excel_paging(self):
        rows = [['姓名', '分数']] + [[f'人{i}', i] for i in range(10)]
        r = self.run_tool('write_excel', {'path': 'outputs/t.xlsx',
                                          'sheet': '成绩', 'rows': rows})
        self.assertTrue(r.ok, r.text)
        self.assertIn('11 行', r.text)
        rel = r.artifacts[0]
        r = self.run_tool('read_excel', {'path': rel})
        self.assertIn('工作表: 成绩 (11 行', r.text)
        self.assertIn('姓名 | 分数', r.text)
        r = self.run_tool('read_excel', {'path': rel, 'offset': 9,
                                         'max_rows': 1})
        self.assertIn('人8', r.text)
        self.assertIn('还有 1 行', r.text)
        # 指定不存在的工作表回落第一张
        r = self.run_tool('read_excel', {'path': rel, 'sheet': '不存在'})
        self.assertIn('成绩', r.text)
        r = self.run_tool('read_excel', {'path': rel, 'offset': '坏',
                                         'max_rows': '坏'})
        self.assertIn('姓名', r.text)

    @unittest.skipUnless(HAS_XLSX, '无 openpyxl')
    def test_write_excel_empty_rows(self):
        r = self.run_tool('write_excel', {'path': 'outputs/empty.xlsx',
                                          'rows': []})
        self.assertTrue(r.ok, r.text)
        self.assertIn('0 行', r.text)

    def test_read_image_paths(self):
        img = self.ws.root / 'notes' / 'pic.png'
        img.write_bytes(b'\x89PNG' + b'x' * 100)
        r = self.run_tool('read_image', {'path': 'notes/pic.png'})
        self.assertIn('未开启图片理解', r.text)
        reg = self._registry(vision=True)
        r = self.run_tool('read_image', {'path': 'notes/pic.png'}, reg=reg)
        self.assertTrue(r.ok, r.text)
        self.assertTrue(r.image.endswith('pic.png'))
        (self.ws.root / 'notes' / 'a.txt').write_text('x')
        r = self.run_tool('read_image', {'path': 'notes/a.txt'})
        self.assertIn('不是支持的图片格式', r.text)
        big = self.ws.root / 'notes' / 'big.png'
        with open(big, 'wb') as f:
            f.seek(8 * 1024 * 1024)
            f.write(b'x')
        r = self.run_tool('read_image', {'path': 'notes/big.png'})
        self.assertIn('图片过大', r.text)

    def test_ppt_tools_with_fake_pptx(self):
        """python-pptx 未装时用假模块验证注册与生成逻辑（真库行为另行实机验）。"""
        saved = {}

        class FakeTextFrame:
            def __init__(self):
                self.paragraphs = [types.SimpleNamespace(text='', level=0,
                                                         runs=[])]
                self.text = ''

            def clear(self):
                self.paragraphs = [types.SimpleNamespace(text='', level=0,
                                                         runs=[])]

            def add_paragraph(self):
                p = types.SimpleNamespace(text='', level=0, runs=[])
                self.paragraphs.append(p)
                return p

        class FakeSlide:
            def __init__(self):
                self.shapes = types.SimpleNamespace(
                    title=types.SimpleNamespace(text=''))
                self.placeholders = [
                    types.SimpleNamespace(text=''),
                    types.SimpleNamespace(text='', text_frame=FakeTextFrame())]
                self.notes_slide = types.SimpleNamespace(
                    notes_text_frame=types.SimpleNamespace(text=''))

        class FakeSlides(list):
            def add_slide(self, layout):
                s = FakeSlide()
                self.append(s)
                return s

        class FakePrs:
            def __init__(self):
                self.slide_width = 100
                self.slide_layouts = [object(), object()]
                self.slides = FakeSlides()
                self._slides = self.slides

            def save(self, path):
                saved['path'] = path
                saved['slides'] = self._slides
                Path(path).write_bytes(b'fake-pptx')

        fake_pptx = types.ModuleType('pptx')
        fake_pptx.Presentation = FakePrs
        fake_util = types.ModuleType('pptx.util')
        fake_util.Pt = lambda n: n
        fake_pptx.util = fake_util
        with mock.patch.dict(sys.modules,
                             {'pptx': fake_pptx, 'pptx.util': fake_util}):
            reg = self._registry()
            r = self.run_tool('write_ppt', {
                'path': 'outputs/deck.pptx', 'title': '封面',
                'subtitle': '副标题',
                'slides': [{'title': '第一页', 'bullets': ['要点1', '要点2'],
                            'notes': '备注'},
                           '不是dict']}, reg=reg)
            self.assertTrue(r.ok, r.text)
            self.assertIn('2 页', r.text)   # 封面 + 1 内容页
            self.assertEqual(saved['slides'][0].shapes.title.text, '封面')
            self.assertEqual(saved['slides'][1].shapes.title.text, '第一页')
            r = self.run_tool('write_ppt', {'path': 'outputs/x.pptx',
                                            'slides': []}, reg=reg)
            self.assertFalse(r.ok)
            self.assertIn('至少需要一页', r.text)

            class FakeReadPrs:
                def __init__(self, path):
                    shape = lambda t: types.SimpleNamespace(text=t)  # noqa: E731
                    self.slides = [
                        types.SimpleNamespace(
                            shapes=[shape('第一页标题'), shape('  ')]),
                        types.SimpleNamespace(shapes=[shape('第二页')]),
                    ]
            fake_pptx.Presentation = FakeReadPrs
            deck = self.ws.root / 'notes' / 'deck.pptx'
            deck.write_bytes(b'fake')
            r = self.run_tool('read_ppt', {'path': 'notes/deck.pptx'},
                              reg=reg)
            self.assertIn('── 第 1 页 ──', r.text)
            self.assertIn('第一页标题', r.text)
            self.assertIn('第二页', r.text)


class TestToolsEdgeBranches(_ToolsBase):
    def test_stop_now_hook_raising(self):
        def bad():
            raise RuntimeError('x')
        reg = self._registry(hooks=types.SimpleNamespace(stop_requested=bad))
        self.assertFalse(reg._stop_now())
        self.assertFalse(self._registry()._stop_now())

    def test_list_dir_caps_at_200(self):
        d = self.ws.root / 'notes' / 'many'
        d.mkdir()
        for i in range(205):
            (d / f'f{i:03d}.txt').write_text('x')
        r = self.run_tool('list_dir', {'path': 'notes/many'})
        self.assertIn('共 205 项，仅显示前 200', r.text)

    def test_grep_caps_at_100(self):
        (self.ws.root / 'notes' / 'hits.txt').write_text(
            '\n'.join(f'命中行{i}' for i in range(150)), encoding='utf-8')
        r = self.run_tool('grep_search', {'pattern': '命中行',
                                          'path': 'notes'})
        self.assertEqual(len(r.text.splitlines()), 100)

    def test_move_directory(self):
        src = self.ws.root / 'notes' / 'dir1'
        src.mkdir()
        (src / 'a.txt').write_text('a')
        r = self.run_tool('move_file', {'path': 'notes/dir1',
                                        'to': 'notes/dir2'})
        self.assertTrue(r.ok, r.text)
        self.assertTrue((self.ws.root / 'notes' / 'dir2' / 'a.txt').is_file())

    def test_managed_existing_alias(self):
        r = self.run_tool('write_file', {'path': 'outputs/alias.md',
                                         'content': 'x'})
        real_rel = r.artifacts[0]
        # 别名 outputs/alias.md 应解析到会话子目录真文件
        _real, rel = self.reg._managed_existing('outputs/alias.md')
        self.assertEqual(rel, real_rel)

    def test_register_mcp_failure_does_not_break_registry(self):
        from agent import mcp as mcp_mod
        with mock.patch.object(mcp_mod.manager, 'tool_specs',
                               side_effect=RuntimeError('mcp 炸了')):
            reg = self._registry()
        self.assertIsNotNone(reg.get('read_file'))

    def test_delegate_inherits_parent_readonly(self):
        captured = {}

        class FakeSubAgent:
            def __init__(self, **kw):
                pass

            def run(self, history, prompt, mode=None, max_turns=None):
                captured['mode'] = mode
                return {'response': 'ok', 'artifacts': []}

        hooks = types.SimpleNamespace(_read_only=True)
        reg = self._registry(llm=object(), hooks=hooks)
        with mock.patch('agent.core.Agent', FakeSubAgent):
            r = self.run_tool('delegate_task', {'task': '只读查'}, reg=reg)
        self.assertIn('ok', r.text)
        self.assertEqual(captured['mode'], 'ask')   # 父级只读子级也只读


if __name__ == '__main__':
    unittest.main()
