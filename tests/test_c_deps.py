# -*- coding: utf-8 -*-
"""C 批 1：办公依赖一键安装（命令构造/检测/离线失败，mock subprocess）。"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent import deps  # noqa: E402


class _R:
    def __init__(self, rc=0, out='', err=''):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


class TestDeps(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        # 检测口径隔离：假装五个全缺失，避免本机装没装影响断言
        patcher = mock.patch.object(
            deps, 'deps_status',
            lambda pd: [{'module': m, 'package': d, 'label': lb,
                         'available': False, 'version': '',
                         'source': 'missing', 'origin': ''}
                        for m, d, lb in deps.OFFICE_DEPS])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_command_online_targets_vendor(self):
        cmd = deps.build_install_command(str(self.tmp))
        self.assertEqual(cmd[:3], [sys.executable, '-m', 'pip'])
        self.assertIn('--target', cmd)
        self.assertEqual(cmd[cmd.index('--target') + 1],
                         str(self.tmp / 'vendor'))
        self.assertNotIn('--no-index', cmd)
        for pkg in ('python-docx', 'openpyxl', 'python-pptx', 'pypdf',
                    'Pillow'):
            self.assertIn(pkg, cmd)

    def test_command_local_wheels_offline_only(self):
        (self.tmp / 'wheels').mkdir()
        (self.tmp / 'wheels' / 'openpyxl-3.1.5-py2.py3-none-any.whl').write_bytes(b'x')
        cmd = deps.build_install_command(str(self.tmp))
        self.assertIn('--no-index', cmd)
        self.assertEqual(cmd[cmd.index('--find-links') + 1],
                         str(self.tmp / 'wheels'))
        plan = deps.install_plan(str(self.tmp))
        self.assertEqual(plan['mode'], 'local-wheels')
        self.assertIn('wheels', plan['offline_hint'])
        self.assertIn('--no-index', plan['command_display'])

    def test_install_offline_failure_is_explicit(self):
        calls = []

        def runner(cmd, **kw):
            calls.append(cmd)
            if '-m' in cmd:      # pip 本体：模拟离线无网
                return _R(1, '', 'ERROR: Could not find a version '
                                'that satisfies the requirement')
            return _R(1, '', 'ModuleNotFoundError')   # import 验证

        r = deps.install_deps(str(self.tmp), runner=runner)
        self.assertFalse(r['ok'])
        self.assertIn('pip 安装失败', r['error'])
        self.assertIn('wheels', r['hint'])
        self.assertEqual(len(r['results']), 5)
        self.assertTrue(all(not d['available'] for d in r['results']))
        # pip 只跑一次，之后是 5 次逐项 import 验证
        self.assertEqual(sum(1 for c in calls if '-m' in c), 1)
        self.assertEqual(sum(1 for c in calls if '-c' in c), 5)

    def test_install_success_verifies_each(self):
        def runner(cmd, **kw):
            return _R(0)

        r = deps.install_deps(str(self.tmp), runner=runner)
        self.assertTrue(r['ok'], r)
        self.assertTrue(all(d['available'] for d in r['results']))

    def test_install_timeout(self):
        def runner(cmd, **kw):
            raise subprocess.TimeoutExpired(cmd, kw.get('timeout'))

        r = deps.install_deps(str(self.tmp), runner=runner)
        self.assertFalse(r['ok'])
        self.assertIn('超时', r['error'])


class TestDepsStatusReal(unittest.TestCase):
    def test_status_shape_and_vendor_priority(self):
        tmp = Path(tempfile.mkdtemp())
        rows = deps.deps_status(str(tmp))
        self.assertEqual([r['package'] for r in rows],
                         ['python-docx', 'openpyxl', 'python-pptx',
                          'pypdf', 'Pillow'])
        for r in rows:
            self.assertIn(r['source'], ('vendor', 'system', 'missing'))
            self.assertEqual(r['available'], r['source'] != 'missing')
        # vendor 目录存在时被放到 sys.path 最前
        (tmp / 'vendor').mkdir()
        v = deps.ensure_vendor_path(str(tmp))
        self.assertEqual(sys.path[0], v)
        sys.path.remove(v)


if __name__ == '__main__':
    unittest.main()
