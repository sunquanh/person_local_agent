# -*- coding: utf-8 -*-
"""工作台（三栏布局）测试：/api/jobs 跨会话汇总、批量作业 sid、
10-workbench.js 纯函数（node 跑）、index.html/04-panels.js 挪移静态断言。

只用临时目录、假模型和本机回环服务。不连付费模型，不碰真实工作目录。
"""
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from server.httpd import AgentHTTPServer, AgentServer, Handler  # noqa: E402
from server.runs import RunRegistry  # noqa: E402
from tests.test_runs_stop_undo import _SlowLLM, _config  # noqa: E402


class TestRunsRecent(unittest.TestCase):
    def test_recent_returns_latest_run_per_session_including_finished(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        reg = RunRegistry(root=str(tmp / 'runs'))
        r1, _ = reg.get_or_create('s1', 'me', 'chat', 'req-wb-1')
        time.sleep(0.01)
        r2, _ = reg.get_or_create('s2', 'me', 'chat', 'req-wb-2')
        reg.finish(r1, 'done')
        recent = reg.recent()
        self.assertEqual([r['sid'] for r in recent], ['s2', 's1'])
        by_sid = {r['sid']: r for r in recent}
        self.assertEqual(by_sid['s1']['status'], 'done')
        self.assertEqual(by_sid['s2']['status'], 'running')
        for r in recent:
            self.assertIn('started_at', r)
            self.assertIn('finished_at', r)
            self.assertIn('action', r)
            self.assertNotIn('events', r)  # 汇总不带回放事件

    def test_recent_empty_registry(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        reg = RunRegistry(root=str(tmp / 'runs'))
        self.assertEqual(reg.recent(), [])


class _JobsServer(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.ws = self.tmp / 'ws'
        (self.ws / 'inputs').mkdir(parents=True)
        (self.ws / 'inputs' / 'f1.txt').write_text('a', encoding='utf-8')
        (self.ws / 'inputs' / 'f2.txt').write_text('b', encoding='utf-8')
        self.app = AgentServer(_config(self.ws))
        self.httpd = AgentHTTPServer(('127.0.0.1', 0), Handler)
        self.httpd.agent_server = self.app
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)
        self.thread.start()
        host, port = self.httpd.server_address
        self.base = 'http://%s:%d' % (host, port)

    def tearDown(self):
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
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=5) as got:
            return json.loads(got.read().decode('utf-8'))

    def _post(self, path, body):
        data = json.dumps(body).encode('utf-8')
        req = urllib.request.Request(self.base + path, data=data,
                                     method='POST')
        req.add_header('Content-Type', 'application/json')
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode('utf-8'))

    def _post_raw(self, path, body):
        # /api/chat 返回 SSE 流，不是 JSON
        data = json.dumps(body).encode('utf-8')
        req = urllib.request.Request(self.base + path, data=data,
                                     method='POST')
        req.add_header('Content-Type', 'application/json')
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.read().decode('utf-8')


class TestJobsSummary(_JobsServer):
    def test_jobs_has_cross_session_summary_fields(self):
        d = self._post('/api/batch', {
            'name': '批量作业 wb', 'template': '处理',
            'files': ['inputs/f1.txt', 'inputs/f2.txt'],
            'session_id': 'sess-wb-1',
        })
        self.assertTrue(d.get('ok'), d)
        job = d['job']
        self.assertEqual(job.get('sid'), 'sess-wb-1')
        self.assertEqual(job.get('total'), 2)
        self.assertIn('counts', job)
        jobs = self._get('/api/jobs')
        # 旧字段保持原样（断流续看依赖）
        for k in ('jobs', 'queue', 'running', 'running_sid',
                  'running_title', 'running_owner_is_me', 'started_at'):
            self.assertIn(k, jobs, jobs)
        # 新汇总字段
        self.assertIsInstance(jobs.get('runs'), list)
        self.assertIsInstance(jobs.get('batch'), list)
        self.assertIsInstance(jobs.get('by_session'), dict)
        mine = [j for j in jobs['batch'] if j.get('id') == job['id']]
        self.assertEqual(len(mine), 1)
        bj = mine[0]
        self.assertEqual(bj.get('sid'), 'sess-wb-1')
        self.assertEqual(bj.get('total'), 2)
        self.assertIn('counts', bj)
        self.assertNotIn('items', bj)  # 汇总不带逐项明细
        self.assertEqual(jobs['by_session'].get('sess-wb-1', {}).get('id'),
                         job['id'])

    def test_batch_without_session_id_has_empty_sid(self):
        d = self._post('/api/batch', {
            'name': '无会话作业', 'template': '处理',
            'files': ['inputs/f1.txt'],
        })
        self.assertTrue(d.get('ok'), d)
        self.assertEqual(d['job'].get('sid'), '')
        jobs = self._get('/api/jobs')
        self.assertNotIn('', jobs.get('by_session') or {})


class TestJobsRunsWhileChatting(_JobsServer):
    def test_running_chat_run_appears_in_jobs_runs(self):
        self.app.llm = _SlowLLM(1.2)
        box = {}

        def first():
            try:
                box['text'] = self._post_raw('/api/chat', {
                    'message': '请只回答一次',
                    'client_req_id': 'req-wb-run-01',
                })
            except Exception as e:
                box['err'] = e

        t = threading.Thread(target=first)
        t.start()
        time.sleep(0.3)
        try:
            jobs = self._get('/api/jobs')
            running = [r for r in jobs.get('runs', [])
                       if r.get('status') == 'running']
            self.assertEqual(len(running), 1, jobs)
            self.assertTrue(running[0].get('sid'), jobs)
            self.assertEqual(running[0].get('kind'), 'chat')
        finally:
            t.join(10)
        self.assertNotIn('err', box, box.get('err'))
        jobs = self._get('/api/jobs')
        done = [r for r in jobs.get('runs', [])
                if r.get('status') == 'done']
        self.assertEqual(len(done), 1, jobs)


class TestWorkbenchJs(unittest.TestCase):
    """10-workbench.js 纯函数：node require 后直接断言。"""
    HARNESS = r'''
const wb = require(process.argv[2]);
// renderWorkbench / wbItemHtml 用到的浏览器全局：最小桩
globalThis.esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g,
  (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
globalThis.state = { sessions: [
  { id: 's1', title: '会话一' }, { id: 's2', title: '会话二' } ] };
let renderSessionsCalls = 0;
globalThis.renderSessions = () => { renderSessionsCalls++; };
const els = {};
function mkEl() { return { innerHTML: '', textContent: '' }; }
globalThis.$ = (sel) => { if (!els[sel]) els[sel] = mkEl(); return els[sel]; };
const assert = require('assert');

// wbBatchCounts
assert.deepStrictEqual(wb.wbBatchCounts({ counts: { done: 3, failed: 1 }, total: 5 }),
  { done: 3, failed: 1, total: 5 });
assert.deepStrictEqual(wb.wbBatchCounts({}), { done: 0, failed: 0, total: 0 });
assert.deepStrictEqual(wb.wbBatchCounts(null), { done: 0, failed: 0, total: 0 });

// wbStatusText
assert.strictEqual(wb.wbStatusText('batch', 'running'), '运行中');
assert.strictEqual(wb.wbStatusText('run', 'done'), '已完成');
assert.strictEqual(wb.wbStatusText('run', 'interrupted'), '已中断');
assert.strictEqual(wb.wbStatusText('batch', 'weird'), 'weird');

// wbTimeEpoch / wbTimeLabel
assert.ok(wb.wbTimeEpoch('2026-12-11 10:30:00') > 0);
assert.strictEqual(wb.wbTimeEpoch('not-a-date'), 0);
assert.strictEqual(wb.wbTimeLabel('2026-12-11 10:30:00'), '12-11 10:30');
assert.match(wb.wbTimeLabel(1796959308), /^\d\d-\d\d \d\d:\d\d$/);
assert.strictEqual(wb.wbTimeLabel(''), '');

// wbSortTasks：运行中置顶，其余按时间倒序
const sorted = wb.wbSortTasks([
  { status: 'done', ts: 300 }, { status: 'running', ts: 100 },
  { status: 'done', ts: 200 }, { status: 'running', ts: 50 },
]);
assert.deepStrictEqual(sorted.map((x) => x.ts), [100, 50, 300, 200]);

// wbSessionLineFor
const d = {
  runs: [ { sid: 's2', status: 'running' } ],
  by_session: { s1: { counts: { done: 3, failed: 0 }, total: 5, status: 'done' } },
};
assert.strictEqual(wb.wbSessionLineFor('s1', d), '批量：3/5 已完成');
assert.strictEqual(wb.wbSessionLineFor('s2', d), '对话：运行中');
assert.strictEqual(wb.wbSessionLineFor('s9', d), '');
assert.strictEqual(wb.wbSessionLineFor('s1', null), '');
d.by_session.s1.counts.failed = 1;
assert.strictEqual(wb.wbSessionLineFor('s1', d), '批量：3/5 已完成（1 失败）');

// wbCollectTasks：批量 + 对话运行归一，会话标题从 sessions 取
const items = wb.wbCollectTasks({
  batch: [ { id: 'j1', name: '批量作业', status: 'running',
             counts: { done: 1, failed: 0 }, total: 2,
             created_at: '2026-12-11 10:30:00', sid: 's1' } ],
  runs: [ { id: 'r1', sid: 's2', status: 'done', started_at: 1796959308 } ],
}, globalThis.state.sessions);
assert.strictEqual(items.length, 2);
assert.strictEqual(items[0].kind, 'batch');
assert.deepStrictEqual([items[0].done, items[0].total], [1, 2]);
assert.strictEqual(items[1].name, '会话二');

// wbItemHtml：运行中带圆点 + 进度条 50%
const html = wb.wbItemHtml(items[0], globalThis.state.sessions);
assert.ok(html.includes('run-dot'), html);
assert.ok(html.includes('1/2'), html);
assert.ok(html.includes('width:50%'), html);
assert.ok(html.includes('运行中'), html);

// renderWorkbench：写列表、写运行数、会话行变化才重绘会话列表
const payload = {
  runs: [ { id: 'r9', sid: 's2', status: 'running', started_at: 1796959308 } ],
  batch: [ { id: 'j1', name: '批量作业', status: 'running',
             counts: { done: 1, failed: 0 }, total: 2,
             created_at: '2026-12-11 10:30:00', sid: 's1' } ],
  by_session: { s1: { counts: { done: 1, failed: 0 }, total: 2, status: 'running' } },
};
wb.renderWorkbench(payload);
assert.ok(els['#wbList'].innerHTML.includes('批量作业'));
assert.strictEqual(els['#wbCount'].textContent, '2 运行中');
assert.strictEqual(renderSessionsCalls, 1);
wb.renderWorkbench(payload);  // 同样的数据不再重绘会话列表
assert.strictEqual(renderSessionsCalls, 1);
wb.renderWorkbench({ runs: [], batch: [], by_session: {} });
assert.ok(els['#wbList'].innerHTML.includes('暂无任务'));
assert.strictEqual(els['#wbCount'].textContent, '');
assert.strictEqual(renderSessionsCalls, 2);  // 行从有变无，重绘一次
console.log(JSON.stringify({ ok: true }));
'''

    @unittest.skipUnless(shutil.which('node'), 'node 不可用')
    def test_js_pure_functions(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        harness = tmp / 'wb-harness.js'
        harness.write_text(self.HARNESS, encoding='utf-8')
        js = str(ROOT / 'web' / 'js' / '10-workbench.js')
        proc = subprocess.run(['node', str(harness), js],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(out.get('ok'))


class TestWorkbenchStatic(unittest.TestCase):
    """挪移的静态守门：任务 tab 已出右栏、任务中心已进左栏。"""
    def test_index_html(self):
        html = (ROOT / 'web' / 'index.html').read_text(encoding='utf-8')
        self.assertIn('js/10-workbench.js', html)
        self.assertIn('id="wbList"', html)
        self.assertIn('id="btnWbToggle"', html)
        self.assertIn('id="todoPanel"', html)
        self.assertNotIn('data-tab="todo"', html)
        # todoPanel 已不在右栏里
        rp = html.split('id="rightPanel"')[1]
        self.assertNotIn('id="todoPanel"', rp)

    def test_panels_no_todo_tab(self):
        js = (ROOT / 'web' / 'js' / '04-panels.js').read_text(encoding='utf-8')
        self.assertNotIn('rpTodoN', js)
        self.assertNotIn("'todo'", js)
        self.assertIn('renderWorkbench', js)  # 轮询回包接给任务中心

    def test_css_has_workbench_rules(self):
        css = (ROOT / 'web' / 'app.css').read_text(encoding='utf-8')
        self.assertIn('.wb-list', css)
        self.assertIn('.wb-item', css)
        self.assertIn('@media (max-width:1024px)', css)
        self.assertIn('.t-task', css)


if __name__ == '__main__':
    unittest.main()
