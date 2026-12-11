# -*- coding: utf-8 -*-
"""thinking=hide 卡顿三项修复回归：

1. 提示词条件化：hide 不教模型输出思考标签，collapse/keep 开标签修好；
   强模型极简提示 hide 时追加一句不输出思考过程。
2. hide 心跳帧：llm 始终回调 on_reason，core 只报累计字数，
   思考原文绝不进 on_think / 心跳帧；batch/子Agent 默认无心跳回调。
3. 打点补字段：隐藏思考字数 + 可见/含思考最大间隔。
"""
import os
import tempfile
import unittest
from pathlib import Path


def _make_agent(d, llm, strong_model=False):
    from agent.core import Agent
    from agent.memory import Memory
    from agent.workspace import Workspace
    root = Path(d) / 'ws'
    root.mkdir(exist_ok=True)
    ws = Workspace(str(root))
    mem = Memory(os.path.join(d, 'm.db'))
    return Agent(ws, llm, mem, strong_model=strong_model)


class _FakeLLM:
    model = 'fake-model'

    def __init__(self, thinking='collapse', reason_chunks=(), content='你好'):
        self.thinking = thinking
        self.reason_chunks = list(reason_chunks)
        self.content = content

    def chat(self, messages, tools=None, on_delta=None, on_reason=None, **kw):
        for t in self.reason_chunks:
            if on_reason:
                on_reason(t)
        if on_delta:
            on_delta(self.content)
        return {'content': self.content, 'reasoning': '',
                'tool_calls': [], 'usage': {}}

    def abort(self):
        pass


class TestPromptThinkingMode(unittest.TestCase):
    def test_hide_prompt_no_think_tag_instruction(self):
        with tempfile.TemporaryDirectory() as d:
            agent = _make_agent(d, _FakeLLM(thinking='hide'))
            prompt = agent._build_system()
            self.assertIn('直接给答案，不要输出思考过程', prompt)
            self.assertNotIn('<think>', prompt)
            self.assertNotIn('thinking...</think>', prompt)

    def test_collapse_and_keep_prompt_fixed_open_tag(self):
        for mode in ('collapse', 'keep'):
            with tempfile.TemporaryDirectory() as d:
                agent = _make_agent(d, _FakeLLM(thinking=mode))
                prompt = agent._build_system()
                self.assertIn('<think>...</think>', prompt, mode)
                self.assertNotIn('thinking...</think>', prompt, mode)
                self.assertNotIn('不要输出思考过程', prompt, mode)

    def test_minimal_prompt_hide_appends_no_thinking(self):
        with tempfile.TemporaryDirectory() as d:
            agent = _make_agent(d, _FakeLLM(thinking='hide'),
                                strong_model=True)
            prompt = agent._build_system()
            self.assertIn('直接给答案，不要输出思考过程或思考标签。', prompt)
            self.assertNotIn('<think>', prompt)

    def test_minimal_prompt_collapse_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            agent = _make_agent(d, _FakeLLM(thinking='collapse'),
                                strong_model=True)
            prompt = agent._build_system()
            self.assertNotIn('不要输出思考过程', prompt)
            self.assertNotIn('<think>', prompt)


class TestHideHeartbeat(unittest.TestCase):
    SECRET = '绝密思考原文XYZ'

    def test_hide_only_char_count_heartbeat_no_content(self):
        from server.httpd import _think_progress_sender
        chunks = [self.SECRET + '第一段', '继续想' + self.SECRET, '想完了']
        with tempfile.TemporaryDirectory() as d:
            agent = _make_agent(d, _FakeLLM(thinking='hide',
                                            reason_chunks=chunks))
            think_texts, frames = [], []
            agent.on_think = think_texts.append
            agent.on_think_progress = _think_progress_sender(
                lambda kind, **kw: frames.append({'type': kind, **kw}),
                min_interval_s=0, min_chars=1)
            out = agent.run([], '你好')
            self.assertEqual(out['response'], '你好')
            # 思考原文不进 on_think，也不进任何心跳帧
            self.assertEqual(think_texts, [])
            self.assertTrue(frames)
            for f in frames:
                self.assertEqual(f['type'], 'think_progress')
                self.assertEqual(set(f), {'type', 'chars'})
                self.assertNotIn(self.SECRET, str(f))
            counts = [f['chars'] for f in frames]
            self.assertEqual(counts, sorted(counts))
            self.assertEqual(counts[-1], sum(len(c) for c in chunks))

    def test_collapse_still_pushes_think_content(self):
        with tempfile.TemporaryDirectory() as d:
            agent = _make_agent(d, _FakeLLM(
                thinking='collapse', reason_chunks=[self.SECRET]))
            think_texts, progress = [], []
            agent.on_think = think_texts.append
            agent.on_think_progress = progress.append
            agent.run([], '你好')
            self.assertIn(self.SECRET, ''.join(think_texts))
            self.assertEqual(progress, [])

    def test_progress_sender_throttles(self):
        from server.httpd import _think_progress_sender
        frames = []
        send = _think_progress_sender(
            lambda kind, **kw: frames.append((kind, kw)))
        send(0)
        send(10)     # 0.5s 内且新增 <1000：节流掉
        send(20)
        self.assertEqual(frames, [('think_progress', {'chars': 0})])
        send(2000)   # 新增 >=1000：立即发
        self.assertEqual(frames[-1], ('think_progress', {'chars': 2000}))

    def test_llm_hide_still_callbacks_reason_but_returns_empty(self):
        # llm 层：hide 也回调 on_reason（供上层计数），但返回 reasoning 为空不落盘
        import io
        import json as _json
        from agent.llm import LLMClient
        lines = [
            {'choices': [{'delta': {'reasoning_content': self.SECRET}}]},
            {'choices': [{'delta': {'content': '答案'}}]},
        ]
        body = ''.join('data: ' + _json.dumps(x, ensure_ascii=False) + '\n\n'
                       for x in lines) + 'data: [DONE]\n\n'

        class FakeResp:
            status = 200
            headers = {'Content-Type': 'text/event-stream'}

            def __init__(self):
                self._io = io.BytesIO(body.encode('utf-8'))

            def readline(self):
                return self._io.readline()

            def read(self, n=-1):
                return self._io.read(n)

        class FakeConn:
            def request(self, *a, **k):
                pass

            def getresponse(self):
                return FakeResp()

        client = LLMClient('http://127.0.0.1:9/v1', thinking='hide')
        reasons, deltas = [], []
        r = client._chat_io(FakeConn(), '/chat/completions', {}, {},
                            deltas.append, reasons.append,
                            keep_reason=False, state={'aborted': False})
        self.assertEqual(reasons, [self.SECRET])
        self.assertEqual(r['reasoning'], '')
        self.assertEqual(r['content'], '答案')

    def test_default_agent_has_no_progress_callback(self):
        # batch/子Agent 路径：新 Agent 默认无心跳回调，不会被心跳帧污染
        with tempfile.TemporaryDirectory() as d:
            agent = _make_agent(d, _FakeLLM(thinking='hide'))
            self.assertIsNone(agent.on_think_progress)


class TestTimingFields(unittest.TestCase):
    def test_log_has_hidden_chars_and_both_gap_kinds(self):
        import logging
        import re
        import time as _time

        class SlowThinkLLM(_FakeLLM):
            def chat(self, messages, tools=None, on_delta=None,
                     on_reason=None, **kw):
                on_delta('你')
                for _ in range(5):       # 正文停顿期间思考帧持续到达
                    _time.sleep(0.05)
                    on_reason('想' * 10)
                on_delta('好')
                return {'content': '你好', 'reasoning': '',
                        'tool_calls': [], 'usage': {}}

        records = []

        class _H(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        with tempfile.TemporaryDirectory() as d:
            agent = _make_agent(d, SlowThinkLLM(thinking='hide'))
            lg = logging.getLogger('agent.core')
            h = _H()
            lg.addHandler(h)
            old = lg.level
            lg.setLevel(logging.INFO)
            try:
                agent.run([], '你好')
            finally:
                lg.removeHandler(h)
                lg.setLevel(old)
        lines = [r for r in records if r.startswith('本轮耗时')]
        self.assertEqual(len(lines), 1, records)
        line = lines[0]
        # 原有字段不删
        for key in ('总=', '首字=', '生成=', '工具=', '最大停顿=',
                    '工具往返=', '上下文='):
            self.assertIn(key, line)
        # 新字段：隐藏思考字数精确、两种间隔口径可分清思考 vs 断流
        self.assertIn('隐藏思考=50字', line)
        visible = float(re.search(r'可见最大停顿=([0-9.]+)s', line).group(1))
        with_reason = float(
            re.search(r'含思考最大间隔=([0-9.]+)s', line).group(1))
        self.assertGreaterEqual(visible, 0.2)
        self.assertLess(with_reason, visible)


if __name__ == '__main__':
    unittest.main()
