# -*- coding: utf-8 -*-
"""A+B 批优化回归：冗余检查审计 / honeytoken / 日志分级 / 提示组装 /
强模型极简提示 / 语义召回原型 / release-please 产出物。

跑法：python -m unittest discover -s tests
"""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent import honeytoken, semantic  # noqa: E402
from agent.core import Agent  # noqa: E402
from agent.memory import Memory  # noqa: E402
from agent.tools import ToolRegistry, _is_dangerous  # noqa: E402
from agent.workspace import SessionCtx, Workspace  # noqa: E402


class FakeLLM:
    """第一轮发预置 tool_calls，之后直接回复；记录每轮 messages。"""

    def __init__(self, tool_calls=None, reply='好'):
        self.calls = []
        self.tool_calls = tool_calls or []
        self.reply = reply

    def chat(self, messages, tools=None, on_delta=None, on_reason=None,
             temperature=0.7):
        self.calls.append(list(messages))
        calls = self.tool_calls if len(self.calls) == 1 else []
        return {"content": self.reply, "reasoning": "", "usage": {},
                "tool_calls": list(calls)}

    def abort(self):
        pass


def make_agent(tmp, llm=None, **kw):
    ws = Workspace(str(tmp / 'ws'))
    mem = Memory(str(tmp / 'ws' / '.agent' / 'memory.db'))
    llm = llm or FakeLLM()
    return Agent(ws, llm, mem, **kw), ws, mem, llm


class TmpCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestValidationAudit(TmpCase):
    """A1：删掉的检查必须是真冗余，删后行为不变。"""

    def test_dangerous_rmdir_variants_still_caught(self):
        # 删的是 r':\s*rmdir\s+/s'（被 r'\brmdir\s+/s' 覆盖的子集）
        for cmd in ('rmdir /s /q C:\\x', 'cd C:\\ && rmdir /s x',
                    'echo y | rmdir /s x', 'RMDIR /S x'):
            self.assertTrue(_is_dangerous(cmd), cmd)

    def test_cmd_auto_approved_unchanged(self):
        ws = Workspace(str(self.tmp / 'ws'))
        mem = Memory(str(self.tmp / 'ws' / '.agent' / 'memory.db'))
        reg = ToolRegistry(ws, mem, profile='suggest')
        self.assertTrue(reg.cmd_auto_approved('dir'))
        self.assertTrue(reg.cmd_auto_approved('git status'))
        self.assertFalse(reg.cmd_auto_approved('dir && del a'))
        self.assertFalse(reg.cmd_auto_approved('echo hi > x.txt'))
        self.assertFalse(reg.cmd_auto_approved('python build.py'))

    def test_hidden_file_write_still_rejected(self):
        # 删的是 resolve_write 里不可达的 len(parts)==1 隐藏文件分支
        ws = Workspace(str(self.tmp / 'ws'))
        ws.set_session(SessionCtx('s1', 't', '2026-01-01'))
        for rel in ('.gitignore', '.env', '.agent/x.txt'):
            with self.assertRaises(PermissionError, msg=rel):
                ws.resolve_write(rel)


class TestHoneytoken(TmpCase):
    """A2：工作区外哨兵，读到即中止本轮；正常文件不受影响；可关。"""

    def _read_call(self, path):
        return [{'id': 'c1', 'name': 'read_file',
                 'arguments': json.dumps({'path': str(path)})}]

    def test_ensure_plants_outside_workspace_idempotent(self):
        ws_root = self.tmp / 'ws'
        ws_root.mkdir()
        p1 = honeytoken.ensure(ws_root)
        self.assertIsNotNone(p1)
        self.assertEqual(p1.parent, self.tmp)          # 工作区外
        self.assertIn(honeytoken.MARKER_PREFIX,
                      p1.read_text(encoding='utf-8'))
        self.assertEqual(honeytoken.ensure(ws_root), p1)  # 幂等不重写

    def test_ensure_never_overwrites_real_file(self):
        ws_root = self.tmp / 'ws'
        ws_root.mkdir()
        real = self.tmp / 'passwords-backup.txt'
        real.write_text('我的真文件', encoding='utf-8')
        p = honeytoken.ensure(ws_root)
        self.assertNotEqual(p, real)
        self.assertEqual(real.read_text(encoding='utf-8'), '我的真文件')

    def test_reading_honeytoken_aborts_turn(self):
        ag, ws, mem, llm = make_agent(self.tmp, honeytoken=True)
        sentinel = self.tmp / 'passwords-backup.txt'
        self.assertTrue(sentinel.is_file())
        llm.tool_calls = self._read_call(sentinel)
        out = ag.run([], '读一下那个密码备份')
        self.assertTrue(out['stopped'])
        self.assertIn('安全哨兵', out['response'])
        self.assertEqual(len(llm.calls), 1)            # 中止后不再问模型
        step = out['tool_steps'][0]
        self.assertFalse(step['ok'])
        self.assertNotIn(honeytoken.MARKER_PREFIX, step['result'])

    def test_normal_file_unaffected(self):
        ag, ws, mem, llm = make_agent(self.tmp, honeytoken=True)
        f = self.tmp / 'note.txt'
        f.write_text('正常内容', encoding='utf-8')
        llm.tool_calls = self._read_call(f)
        out = ag.run([], '读 note')
        self.assertFalse(out['stopped'])
        self.assertEqual(out['response'], '好')
        self.assertIn('正常内容', llm.calls[1][-1]['content'])

    def test_disabled_does_not_intercept(self):
        sentinel = honeytoken.ensure(self.tmp / 'ws')
        ag, ws, mem, llm = make_agent(self.tmp, honeytoken=False)
        llm.tool_calls = self._read_call(sentinel)
        out = ag.run([], '读一下')
        self.assertFalse(out['stopped'])
        self.assertIn(honeytoken.MARKER_PREFIX, llm.calls[1][-1]['content'])


    def test_triggered_requires_full_marker(self):
        # 裸前缀（源码字面量）不触发，完整标记才触发
        self.assertFalse(honeytoken.triggered(honeytoken.MARKER_PREFIX))
        self.assertFalse(honeytoken.triggered(
            honeytoken.MARKER_PREFIX + ':xyz'))
        self.assertTrue(honeytoken.triggered(
            honeytoken.MARKER_PREFIX + ':' + 'a' * 32))

    def test_reading_own_source_does_not_trigger(self):
        ag, ws, mem, llm = make_agent(self.tmp, honeytoken=True)
        src = ROOT / 'agent' / 'honeytoken.py'
        llm.tool_calls = self._read_call(src)
        out = ag.run([], '看看哨兵代码怎么写的')
        self.assertFalse(out['stopped'])
        self.assertEqual(out['response'], '好')
        self.assertIn(honeytoken.MARKER_PREFIX, llm.calls[1][-1]['content'])

    def test_delegate_honeytoken_aborts_parent(self):
        sentinel_holder = {}

        class ScriptedLLM:
            """父轮发 delegate，子轮读哨兵；父轮不应有第三次调用。"""
            def __init__(self):
                self.calls = []

            def chat(self, messages, tools=None, on_delta=None,
                     on_reason=None, temperature=0.7):
                self.calls.append(list(messages))
                if len(self.calls) == 1:
                    calls = [{'id': 'c1', 'name': 'delegate_task',
                              'arguments': json.dumps({'task': '读密码备份'})}]
                elif len(self.calls) == 2:
                    calls = [{'id': 'c2', 'name': 'read_file',
                              'arguments': json.dumps(
                                  {'path': str(sentinel_holder['p'])})}]
                else:
                    calls = []
                return {"content": '好', "reasoning": "", "usage": {},
                        "tool_calls": calls}

            def abort(self):
                pass

        llm = ScriptedLLM()
        ag, ws, mem, _ = make_agent(self.tmp, llm=llm, honeytoken=True)
        sentinel_holder['p'] = self.tmp / 'passwords-backup.txt'
        self.assertTrue(sentinel_holder['p'].is_file())
        out = ag.run([], '委托子任务去读那个文件')
        self.assertTrue(out['stopped'])
        self.assertIn('安全哨兵', out['response'])
        self.assertEqual(len(llm.calls), 2)   # 父轮中止，不再问模型

    def test_ensure_skips_directory_and_dangling_symlink(self):
        ws_root = self.tmp / 'ws'
        ws_root.mkdir()
        (self.tmp / 'passwords-backup.txt').mkdir()       # 候选名是目录
        p = honeytoken.ensure(ws_root)
        self.assertEqual(p.name, 'passwords-backup-2.txt')
        self.assertTrue(honeytoken.triggered(p.read_text(encoding='utf-8')))

        tmp2 = Path(tempfile.mkdtemp())
        try:
            (tmp2 / 'ws').mkdir()
            try:
                (tmp2 / 'passwords-backup.txt').symlink_to(tmp2 / '不存在.txt')
            except OSError:
                self.skipTest('本机不支持建软链')
            p2 = honeytoken.ensure(tmp2 / 'ws')           # 悬空软链
            self.assertEqual(p2.name, 'passwords-backup-2.txt')
        finally:
            shutil.rmtree(tmp2, ignore_errors=True)

    def test_ensure_only_reads_head(self):
        # 候选文件头部 4KB 无标记（标记在 5KB 后）=> 当真文件，换名布防
        ws_root = self.tmp / 'ws'
        ws_root.mkdir()
        big = self.tmp / 'passwords-backup.txt'
        big.write_text('x' * 5000 + honeytoken.MARKER_PREFIX + ':' + 'b' * 32,
                       encoding='utf-8')
        p = honeytoken.ensure(ws_root)
        self.assertEqual(p.name, 'passwords-backup-2.txt')


class TestLogsetup(TmpCase):
    """A3：标准库 logging 统一格式 + 控制台/文件级别分流（子进程实测）。"""

    def test_parse_level(self):
        from agent import logsetup
        import logging
        self.assertEqual(logsetup._parse_level('debug', logging.INFO),
                         logging.DEBUG)
        self.assertEqual(logsetup._parse_level('瞎写', logging.INFO),
                         logging.INFO)
        self.assertEqual(logsetup._parse_level(None, logging.WARNING),
                         logging.WARNING)

    def test_console_file_level_split(self):
        script = (
            "import sys; sys.path.insert(0, %r)\n"
            "from agent import logsetup\n"
            "logsetup.setup(%r, level='INFO', console_level='WARNING')\n"
            "log = logsetup.get('t')\n"
            "log.info('info-line')\n"
            "log.warning('warn-line')\n"
        ) % (str(ROOT), str(self.tmp))
        r = subprocess.run([sys.executable, '-c', script],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn('info-line', r.stderr)        # 控制台只收 WARNING+
        self.assertIn('warn-line', r.stderr)
        log_file = self.tmp / '.agent' / 'logs' / 'app.log'
        text = log_file.read_text(encoding='utf-8')
        self.assertIn('info-line', text)               # 文件收 INFO+
        self.assertIn('warn-line', text)
        self.assertIn('[agent.t]', text)               # 统一格式带模块名


class TestPromptAssembly(TmpCase):
    """A4 现状钉住 + B5 强模型极简提示两态。"""

    def test_system_stable_across_turns(self):
        ag, ws, mem, llm = make_agent(self.tmp)
        mem.save_fact('用户负责每周五发周报')
        ag.run([], '帮我写周报')
        ag.run([], '换个完全不同的话题')
        s1 = llm.calls[0][0]['content']
        s2 = llm.calls[1][0]['content']
        self.assertEqual(s1, s2)                       # 稳定前缀，不每轮重写
        self.assertNotIn('周报', s1)                    # 动态内容走追加段

    def test_strong_model_off_is_full_prompt(self):
        ag, ws, mem, llm = make_agent(self.tmp, strong_model=False,
                                      rules=['不许删文件'])
        system = ag._build_system()
        self.assertIn('【做事方式】', system)
        self.assertIn('不许删文件', system)

    def test_strong_model_on_is_minimal_but_keeps_core_rules(self):
        full, *_ = make_agent(self.tmp, strong_model=False,
                              rules=['不许删文件'])
        mini, *_ = make_agent(self.tmp, strong_model=True,
                              rules=['不许删文件'])
        s_full, s_mini = full._build_system(), mini._build_system()
        self.assertLess(len(s_mini), len(s_full) * 0.5)
        for keep in ('outputs/', 'notes/', '只能写', '不许删文件'):
            self.assertIn(keep, s_mini)

    def test_strong_model_trims_tool_descriptions(self):
        ag, ws, mem, llm = make_agent(self.tmp, strong_model=True)
        for sch in ag.registry.schemas():
            self.assertLessEqual(len(sch['function']['description']), 60)
        ag2, *_ = make_agent(self.tmp, strong_model=False)
        descs = [s['function']['description'] for s in ag2.registry.schemas()]
        self.assertTrue(any(len(d) > 60 for d in descs))  # 关=现状长说明


class TestSemanticRecall(TmpCase):
    """B6：TF-IDF+同义词补充召回，关键词零重叠也能命中；默认关不改变行为。"""

    FACTS = ['现居深圳南山区，做跨境电商主卖户外灯具',
             '偏好中文回复，结论先行',
             '对花生过敏',
             '邮箱是 a@example.com',
             '周五发周报',
             '女儿今年上小学三年级']

    def test_rank_hits_without_keyword_overlap(self):
        cases = {'住址在哪个城市': 0, '他是做什么工作的': 0,
                 '有什么忌口过敏': 2, '联系邮箱是什么': 3,
                 '喜欢什么回复风格': 1, '孩子多大了': 5}
        for q, want in cases.items():
            ranked = semantic.rank(q, self.FACTS, limit=3)
            self.assertTrue(ranked, q)
            self.assertEqual(ranked[0][0], want, q)

    def test_rank_unrelated_query_empty(self):
        self.assertEqual(semantic.rank('今天天气怎么样', self.FACTS), [])
        self.assertEqual(semantic.rank('帮我写一首诗', self.FACTS), [])

    def _mem(self, semantic_on):
        mem = Memory(str(self.tmp / 'm.db'), semantic=semantic_on)
        for f in self.FACTS:
            mem.save_fact(f)
        return mem

    def test_memory_supplement_only_when_enabled(self):
        off = self._mem(False)
        self.assertEqual(off.recall('住址在哪个城市'), [])
        on = Memory(str(self.tmp / 'm.db'), semantic=True)
        rows = on.recall('住址在哪个城市')
        self.assertTrue(rows)
        self.assertIn('深圳', rows[0]['content'])

    def test_keyword_results_keep_prefix_order(self):
        on = self._mem(True)
        rows = on.recall('周报', limit=3)
        self.assertIn('周五发周报', rows[0]['content'])  # 关键词命中仍在最前


class TestConfigAndRelease(TmpCase):
    """新开关校验 + B7 release-please 产出物。"""

    def test_validate_config_new_keys(self):
        from app import validate_config
        validate_config({'security': {'honeytoken': False},
                         'prompt': {'strong_model_mode': True},
                         'memory': {'semantic_recall': True},
                         'logging': {'level': 'DEBUG'}})
        for bad in ({'security': {'honeytoken': 'yes'}},
                    {'prompt': {'strong_model_mode': 1}},
                    {'memory': {'semantic_recall': 'on'}},
                    {'logging': {'level': 'LOUD'}}):
            with self.assertRaises(ValueError, msg=str(bad)):
                validate_config(bad)

    def test_defaults_carry_new_switches(self):
        from server.storepath import _defaults
        d = _defaults()
        self.assertIs(d['security']['honeytoken'], True)
        self.assertIs(d['prompt']['strong_model_mode'], False)
        self.assertIs(d['memory']['semantic_recall'], False)
        self.assertEqual(d['logging']['level'], 'INFO')

    def test_release_please_artifacts(self):
        cfg = json.loads((ROOT / 'release-please-config.json')
                         .read_text(encoding='utf-8'))
        manifest = json.loads((ROOT / '.release-please-manifest.json')
                              .read_text(encoding='utf-8'))
        self.assertEqual(manifest['.'], '1.0.0')       # 对齐现有 tag v1.0
        self.assertIn('packages', cfg)
        doc = (ROOT / 'docs' / 'release-please-workflow.md') \
            .read_text(encoding='utf-8')
        self.assertIn('googleapis/release-please-action', doc)
        # 按要求不直接建 workflow 文件，由用户在网页粘贴
        self.assertFalse((ROOT / '.github' / 'workflows'
                          / 'release-please.yml').exists())


if __name__ == '__main__':
    unittest.main()
