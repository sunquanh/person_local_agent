# -*- coding: utf-8 -*-
"""UI 重设计（双主题）回归测试：主题切换三档、两主题 token 齐全、
确认弹窗同款式、左栏任务状态分组。

只读源码 + node 跑纯函数，不连模型，不碰真实工作目录。
"""
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def read(rel):
    return (ROOT / rel).read_text(encoding='utf-8')


def css_block(css, start_marker):
    """取从 start_marker 开始、到第一个顶层 '}' 为止的块（含括号内规则）。"""
    i = css.index(start_marker)
    depth = 0
    for j in range(i, len(css)):
        if css[j] == '{':
            depth += 1
        elif css[j] == '}':
            depth -= 1
            if depth == 0:
                return css[i:j + 1]
    raise AssertionError('unbalanced braces after ' + start_marker)


class TestThemeResolver(unittest.TestCase):
    """ui-cache.js 纯函数：node require 后直接断言。"""
    HARNESS = r'''
const u = require(process.argv[2]);
const assert = require('assert');
// 三档偏好齐全，顺序即顶栏循环顺序：跟随系统 → 浅色 → 深色
assert.deepStrictEqual(u.THEME_PREFS, ['system', 'light', 'dark']);
// 显式偏好不受系统影响
assert.strictEqual(u.resolveThemePref('dark', false), 'dark');
assert.strictEqual(u.resolveThemePref('dark', true), 'dark');
assert.strictEqual(u.resolveThemePref('light', true), 'light');
assert.strictEqual(u.resolveThemePref('light', false), 'light');
// 跟随系统：按系统深色与否解析
assert.strictEqual(u.resolveThemePref('system', true), 'dark');
assert.strictEqual(u.resolveThemePref('system', false), 'light');
// 空值 / 非法值当 system，不断
assert.strictEqual(u.resolveThemePref('', true), 'dark');
assert.strictEqual(u.resolveThemePref('', false), 'light');
assert.strictEqual(u.resolveThemePref('bogus', true), 'dark');
assert.strictEqual(u.resolveThemePref(null, false), 'light');
assert.strictEqual(u.resolveThemePref(undefined, true), 'dark');
// 标签
assert.strictEqual(u.themePrefLabel('system'), '跟随系统');
assert.strictEqual(u.themePrefLabel('dark'), '深色');
assert.strictEqual(u.themePrefLabel('light'), '浅色');
console.log(JSON.stringify({ ok: true }));
'''

    @unittest.skipUnless(shutil.which('node'), 'node 不可用')
    def test_resolver(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        harness = tmp / 'theme-harness.js'
        harness.write_text(self.HARNESS, encoding='utf-8')
        proc = subprocess.run(['node', str(harness), str(ROOT / 'web' / 'js' / 'ui-cache.js')],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(out.get('ok'))


class TestThemeStatic(unittest.TestCase):
    def test_theme_pref_persists_via_existing_mechanism(self):
        # 偏好走现有 /api/ui + localStorage 机制，不另起一套
        core = read('web/js/01-core.js')
        self.assertIn('function setThemePref(pref)', core)
        self.assertIn("persistUi({ theme: pref })", core)
        self.assertIn("localStorage.setItem(uiCacheKey(state.wsRoot, 'theme'), theme)", core)
        # 顶栏按钮三档循环
        self.assertIn('function toggleTheme()', core)
        seg = core.split('function toggleTheme')[1].split('function applyThemeFrom')[0]
        self.assertIn('THEME_PREFS', seg)
        # 系统切换自动跟变（仅 system 偏好时）
        self.assertIn("matchMedia('(prefers-color-scheme: dark)')", core)
        self.assertIn("getThemePref() === 'system'", core)
        # 生效值经纯函数解析
        self.assertIn('resolveThemePref(pref, systemPrefersDark())', core)
        boot = read('web/js/09-boot.js')
        self.assertIn("ui.theme === 'system'", boot)

    def test_settings_has_three_way_switch(self):
        mem = read('web/js/07-memory.js')
        for pref in ('system', 'light', 'dark'):
            self.assertIn('data-theme-pref="%s"' % pref, mem)
        self.assertIn('setThemePref(el.getAttribute', mem)
        self.assertNotIn("themeBtn.onclick = toggleTheme", mem)

    def test_both_themes_define_full_token_set(self):
        css = read('web/app.css')
        light = css_block(css, ':root{')
        dark = css_block(css, '[data-theme="dark"]{')
        # 浅色（:root）必须定义全部 token
        required = ('--bg --panel --panel2 --panel3 --text --muted --border --border2 '
                    '--accent --accent-strong --accent-strong-h --accent-tint '
                    '--danger-solid --ok --err --warn --ok-text --err-text --warn-text '
                    '--code-bg --code-text --r-xs --r-sm --r-md --r-lg --r-xl --r-pill '
                    '--fs-cap --fs-xs --fs-sm --fs-base --fs-md --fs-lg '
                    '--sp-2 --sp-4 --sp-6 --sp-8 --sp-10 --sp-12 --sp-14 --sp-16 '
                    '--sp-18 --sp-20 --sp-24 --sp-32').split()
        for tok in required:
            self.assertIn(tok + ':', light, '浅色缺 token ' + tok)
        # 深色必须覆盖会变的值：颜色 + 字号 + 间距 + 圆角
        for tok in ('--bg', '--panel', '--panel2', '--panel3', '--text', '--muted',
                    '--border', '--border2', '--accent', '--accent-strong',
                    '--accent-strong-h', '--accent-tint', '--danger-solid',
                    '--ok-text', '--err-text', '--warn-text',
                    '--fs-sm', '--fs-base', '--fs-md', '--fs-lg',
                    '--sp-12', '--sp-14', '--sp-16', '--sp-20',
                    '--r-md', '--r-lg', '--r-xl'):
            self.assertIn(tok + ':', dark, '深色缺 token ' + tok)
        # 两主题同名 token 值不同（确实是两套值，不是复制）
        def val(block, tok):
            m = re.search(re.escape(tok) + r':([^;]+);', block)
            return m.group(1).strip() if m else None
        for tok in ('--bg', '--panel', '--text', '--accent-strong', '--fs-base'):
            self.assertNotEqual(val(light, tok), val(dark, tok), tok)
        # 浅色控件圆角 8px（B 浅色简洁）
        self.assertEqual(val(light, '--r-sm'), '8px')
        # 三段选择器样式在
        self.assertIn('.seg{', css)
        self.assertIn('.seg .btn.on{', css)

    def test_confirm_dialogs_share_style(self):
        # 确认族：次要按钮一律 ghost，主按钮实心 primary，删除类实心 danger
        sess = read('web/js/02-sessions.js')
        self.assertIn('class="btn ghost" id="cdNo"', sess)
        self.assertIn('class="btn danger" id="cdYes"', sess)
        self.assertIn('class="btn ghost" id="pdCancel"', sess)
        self.assertIn('class="btn primary" id="pdOk"', sess)
        inp = read('web/js/06-input.js')
        self.assertIn('class="btn ghost" id="cfNo"', inp)
        self.assertIn('class="btn primary" id="cfYes"', inp)
        mem = read('web/js/07-memory.js')
        self.assertIn('class="btn ghost" id="mfAddCancel"', mem)
        self.assertIn('class="btn ghost" id="edCancel"', mem)
        self.assertIn('class="btn ghost" id="stClose"', mem)
        css = read('web/app.css')
        self.assertIn('.btn.primary{background:var(--accent-strong)', css)
        self.assertIn('.btn.danger{background:var(--danger-solid)', css)
        self.assertIn('.btn.ghost{background:transparent', css)


class TestWorkbenchGrouping(unittest.TestCase):
    """10-workbench.js 分组纯函数：node require 后直接断言。"""
    HARNESS = r'''
const wb = require(process.argv[2]);
globalThis.esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g,
  (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
globalThis.state = { sessions: [ { id: 's1', title: '会话一' } ] };
globalThis.renderSessions = () => {};
const els = {};
function mkEl() { return { innerHTML: '', textContent: '' }; }
globalThis.$ = (sel) => { if (!els[sel]) els[sel] = mkEl(); return els[sel]; };
const assert = require('assert');

// wbGroupOf：运行中 / 已完成 / 闲置三分
assert.strictEqual(wb.wbGroupOf({ status: 'running' }), 'running');
assert.strictEqual(wb.wbGroupOf({ status: 'queued' }), 'running');
assert.strictEqual(wb.wbGroupOf({ status: 'stopping' }), 'running');
assert.strictEqual(wb.wbGroupOf({ status: 'done' }), 'done');
assert.strictEqual(wb.wbGroupOf({ status: 'failed' }), 'idle');
assert.strictEqual(wb.wbGroupOf({ status: 'canceled' }), 'idle');
assert.strictEqual(wb.wbGroupOf({ status: 'paused' }), 'idle');
assert.strictEqual(wb.wbGroupOf({ status: 'uncertain' }), 'idle');
assert.strictEqual(wb.wbGroupOf(null), 'idle');

// wbGroupTasks：顺序运行中→已完成→闲置，空组不出现，组内时间倒序
const groups = wb.wbGroupTasks([
  { status: 'done', ts: 300 }, { status: 'failed', ts: 400 },
  { status: 'running', ts: 100 }, { status: 'done', ts: 200 },
  { status: 'queued', ts: 50 },
]);
assert.deepStrictEqual(groups.map((g) => g.key), ['running', 'done', 'idle']);
assert.deepStrictEqual(groups[0].items.map((x) => x.ts), [100, 50]);
assert.deepStrictEqual(groups[1].items.map((x) => x.ts), [300, 200]);
assert.strictEqual(groups[2].items.length, 1);

// 空输入 → 空分组
assert.deepStrictEqual(wb.wbGroupTasks([]), []);

// wbItemHtml：所有状态都有彩色圆点，运行中仍保留 run-dot（兼容旧断言）
const dotDone = wb.wbItemHtml({ kind: 'run', id: 'r1', sid: 's1', name: 't',
  status: 'done', ts: 1, label: '' }, globalThis.state.sessions);
assert.ok(dotDone.includes('wb-dot-done'), dotDone);
assert.ok(!dotDone.includes('run-dot'), dotDone);
const dotRun = wb.wbItemHtml({ kind: 'run', id: 'r2', sid: 's1', name: 't',
  status: 'running', ts: 1, label: '' }, globalThis.state.sessions);
assert.ok(dotRun.includes('wb-dot-run'), dotRun);
assert.ok(dotRun.includes('run-dot'), dotRun);
const dotErr = wb.wbItemHtml({ kind: 'run', id: 'r3', sid: 's1', name: 't',
  status: 'failed', ts: 1, label: '' }, globalThis.state.sessions);
assert.ok(dotErr.includes('wb-dot-err'), dotErr);

// renderWorkbench：分组标题渲染，空组不渲染
wb.renderWorkbench({
  runs: [ { id: 'r1', sid: 's1', status: 'done', started_at: 1796959308 } ],
  batch: [ { id: 'j1', name: '批量作业', status: 'running',
             counts: { done: 1, failed: 0 }, total: 2,
             created_at: '2026-12-11 10:30:00', sid: 's1' } ],
  by_session: {},
});
const html = els['#wbList'].innerHTML;
assert.ok(html.includes('运行中'), html);
assert.ok(html.includes('已完成'), html);
assert.ok(!html.includes('闲置'), html);  // 空组不渲染标题
assert.ok(html.includes('批量作业'), html);
assert.strictEqual(els['#wbCount'].textContent, '1 运行中');
console.log(JSON.stringify({ ok: true }));
'''

    @unittest.skipUnless(shutil.which('node'), 'node 不可用')
    def test_grouping(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        harness = tmp / 'wb-group-harness.js'
        harness.write_text(self.HARNESS, encoding='utf-8')
        proc = subprocess.run(['node', str(harness), str(ROOT / 'web' / 'js' / '10-workbench.js')],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertTrue(out.get('ok'))

    def test_css_has_group_and_dot_rules(self):
        css = read('web/app.css')
        self.assertIn('.wb-group-label{', css)
        for cls in ('.wb-dot{', '.wb-dot-run{', '.wb-dot-done{',
                    '.wb-dot-err{', '.wb-dot-mut{'):
            self.assertIn(cls, css)


class TestDesignDoc(unittest.TestCase):
    def test_doc_lists_both_themes(self):
        doc = read('docs/ui-redesign.md')
        for token in ('Orca', '浅色简洁', '跟随系统', 'ui.json', 'resolveThemePref',
                      'wbGroupTasks', '运行中', '已完成', '闲置'):
            self.assertIn(token, doc)


if __name__ == '__main__':
    unittest.main()
