# -*- coding: utf-8 -*-
"""耗时打点 + 慢点修复回归：

- 每轮一行「本轮耗时」汇总（组装分段/首字/生成/工具/上下文规模）
- 记忆提取频率门：新增 <6 条不重复提取（旧版每轮提取占模型槽）
- 记忆提取空闲延迟：等待期间前台拿槽，提取放弃不挡人
- RAG df 只查查询词后结果不变
- ModelGate 记录持有者 kind
"""
import logging
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path


def _capture(logger_name):
    records = []

    class _H(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    lg = logging.getLogger(logger_name)
    h = _H()
    lg.addHandler(h)
    old = lg.level
    lg.setLevel(logging.INFO)
    return records, lg, h, old


class TestTimingLog(unittest.TestCase):
    def test_run_logs_timing_summary(self):
        from agent.core import Agent
        from agent.memory import Memory
        from agent.workspace import Workspace

        class FakeLLM:
            model = 'fake-model'

            def chat(self, messages, tools=None, on_delta=None, on_reason=None,
                     **kw):
                if on_delta:
                    on_delta('你')
                    on_delta('好')
                return {'content': '你好', 'tool_calls': [], 'usage': {}}

            def abort(self):
                pass

        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / 'ws'
            root.mkdir()
            ws = Workspace(str(root))
            mem = Memory(os.path.join(d, 'm.db'))
            agent = Agent(ws, FakeLLM(), mem)
            records, lg, h, old = _capture('agent.core')
            try:
                out = agent.run([], '你好')
            finally:
                lg.removeHandler(h)
                lg.setLevel(old)
            self.assertEqual(out['response'], '你好')
            lines = [r for r in records if r.startswith('本轮耗时')]
            self.assertEqual(len(lines), 1, records)
            line = lines[0]
            for key in ('model=fake-model', '总=', '组装=', 'RAG=', '记忆=',
                        '首字=', '生成=', '工具=', '模型调用=1次',
                        '各段首字=', '最大停顿=', '工具往返=0轮',
                        '上下文=', '字符/', '条'):
                self.assertIn(key, line)


class TestExtractGate(unittest.TestCase):
    def _mem(self, d, gate=None):
        from agent.memory import Memory
        return Memory(os.path.join(d, 'm.db'), gate=gate)

    def test_frequency_guard(self):
        calls = []

        class FakeLLM:
            def chat(self, *a, **k):
                calls.append(1)
                return {'content': '## 摘要\n测试\n## 事实\n无\n## 偏好\n无'}

        with tempfile.TemporaryDirectory() as d:
            mem = self._mem(d)
            hist = [{'role': 'user', 'content': '消息%d' % i} for i in range(8)]
            self.assertTrue(mem.extract_summary(FakeLLM(), 's1', 't', hist))
            deadline = time.time() + 5
            while mem.extracting() and time.time() < deadline:
                time.sleep(0.02)
            self.assertEqual(len(calls), 1)
            # 新增 2 条 <6：跳过，不再占槽跑推理
            hist2 = hist + [{'role': 'user', 'content': 'a'},
                            {'role': 'assistant', 'content': 'b'}]
            self.assertFalse(mem.extract_summary(FakeLLM(), 's1', 't', hist2))
            self.assertEqual(len(calls), 1)
            # 新增满 6 条：允许再提
            hist3 = hist + [{'role': 'user', 'content': 'x%d' % i}
                            for i in range(6)]
            self.assertTrue(mem.extract_summary(FakeLLM(), 's1', 't', hist3))
            deadline = time.time() + 5
            while mem.extracting() and time.time() < deadline:
                time.sleep(0.02)
            self.assertEqual(len(calls), 2)

    def test_failure_rolls_back_watermark(self):
        # 复审 B1：提取失败后水位回滚，新增 2 条即可重试，不被频率门挡
        class Boom:
            def chat(self, *a, **k):
                raise RuntimeError('llm down')

        class Ok:
            def chat(self, *a, **k):
                return {'content': '## 摘要\n测试\n## 事实\n无\n## 偏好\n无'}

        with tempfile.TemporaryDirectory() as d:
            mem = self._mem(d)
            hist = [{'role': 'user', 'content': '消息%d' % i} for i in range(8)]
            self.assertTrue(mem.extract_summary(Boom(), 's1', 't', hist))
            deadline = time.time() + 5
            while mem.extracting() and time.time() < deadline:
                time.sleep(0.02)
            hist2 = hist + [{'role': 'user', 'content': 'a'},
                            {'role': 'assistant', 'content': 'b'}]
            self.assertTrue(mem.extract_summary(Ok(), 's1', 't', hist2),
                            '失败后 +2 条应可重试')
            deadline = time.time() + 5
            while mem.extracting() and time.time() < deadline:
                time.sleep(0.02)

    def test_idle_delay_yields_to_chat(self):
        from server.runs import ModelGate
        gate = ModelGate(1)
        calls = []

        class FakeLLM:
            def chat(self, *a, **k):
                calls.append(1)
                return {'content': '## 摘要\n测试\n## 事实\n无\n## 偏好\n无'}

        with tempfile.TemporaryDirectory() as d:
            mem = self._mem(d, gate=gate)
            hist = [{'role': 'user', 'content': '消息%d' % i} for i in range(8)]
            # 提取先等空闲 0.3s；期间前台拿槽并占住，提取应放弃
            self.assertTrue(mem.extract_summary(
                FakeLLM(), 's1', 't', hist, delay_s=0.3))
            self.assertTrue(gate.acquire('chat', timeout=2))
            # 提取等槽上限 15s 太长：本测试只验它没抢跑推理，
            # 释放后它会拿到槽完成——断言释放前 calls 为空即可
            time.sleep(0.8)
            self.assertEqual(calls, [], '前台占槽时提取不应跑推理')
            gate.release('chat')
            deadline = time.time() + 5
            while mem.extracting() and time.time() < deadline:
                time.sleep(0.02)


class TestRagDfQueryOnly(unittest.TestCase):
    def test_search_still_works(self):
        from agent.rag import Rag
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / 'inputs').mkdir()
            (root / 'notes').mkdir()
            (root / 'inputs' / 'a.md').write_text(
                '数据分析报告：本季度销售额增长明显。\n\n' * 5, encoding='utf-8')
            (root / 'inputs' / 'b.md').write_text(
                '天气预报：明天晴天适合出行。\n\n' * 5, encoding='utf-8')
            rag = Rag(root)
            rag.refresh()
            hits = rag.search('数据分析报告', 4)
            self.assertTrue(hits)
            self.assertEqual(hits[0]['path'], 'inputs/a.md')
            # 查询词不在 df 里：不报错、返回空
            self.assertEqual(rag.search('量子纠缠实验', 4), [])


class TestThinkSplitterStreaming(unittest.TestCase):
    def test_long_think_emits_incrementally(self):
        # 中途停顿根源：旧版思考块整块缓冲到 </think> 才发出，
        # 长思考期间前端零帧。修后应增量推送 reason。
        from agent.llm import ThinkSplitter
        events = []
        sp = ThinkSplitter(on_content=lambda t: events.append(('c', t)),
                           on_reason=lambda t: events.append(('r', t)))
        sp.push('第一条。')
        sp.push('<think>')
        for i in range(20):
            sp.push('思考片段%d，继续分析这个问题。' % i * 5)
        reasons = [t for k, t in events if k == 'r']
        self.assertTrue(reasons, '思考未闭合时就应增量推送')
        sp.push('</think>\n\n第二条继续。')
        sp.finish()
        content = ''.join(t for k, t in events if k == 'c')
        self.assertIn('第二条继续', content)
        self.assertNotIn('思考片段', content)

    def test_unclosed_transition_still_splits(self):
        from agent.llm import ThinkSplitter
        events = []
        sp = ThinkSplitter(on_content=lambda t: events.append(('c', t)),
                           on_reason=lambda t: events.append(('r', t)))
        sp.push('<think>' + '思考内容。' * 200 + '\n\n好的，这是最终答案。')
        sp.finish()
        content = ''.join(t for k, t in events if k == 'c')
        self.assertIn('最终答案', content)
        self.assertNotIn('思考内容', content)


class TestGateHolders(unittest.TestCase):
    def test_holders_tracked(self):
        from server.runs import ModelGate
        gate = ModelGate(1)
        self.assertEqual(gate.holders(), [])
        self.assertTrue(gate.acquire('memory'))
        self.assertEqual(gate.holders(), ['memory'])
        self.assertEqual(gate.stats()['holders'], ['memory'])
        gate.release('memory')
        self.assertEqual(gate.holders(), [])


if __name__ == '__main__':
    unittest.main()
