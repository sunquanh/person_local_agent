# -*- coding: utf-8 -*-
"""C 批 4：Briefcase 配置自检（TOML 可解析/sources 存在/入口可导入）。

Windows 构建本身无法在本机实测，见 docs/briefcase-packaging.md。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class TestBriefcaseConfig(unittest.TestCase):
    def test_pyproject_parses_and_sources_exist(self):
        try:
            import tomllib
        except ImportError:      # Python 3.10 及以下无 tomllib
            self.skipTest('tomllib 不可用（Python < 3.11）')
        data = tomllib.loads((ROOT / 'pyproject.toml').read_text(
            encoding='utf-8'))
        app = data['tool']['briefcase']['app']['localagent']
        for src in app['sources']:
            self.assertTrue((ROOT / src).exists(), src)
        # 五个办公依赖随包，与 local_agent.spec hiddenimports 同清单
        self.assertEqual(sorted(app['requires']),
                         ['Pillow', 'openpyxl', 'pypdf', 'python-docx',
                          'python-pptx'])
        self.assertTrue(app['windows']['console_app'])

    def test_entry_package_importable(self):
        import localagent.__main__ as entry
        self.assertTrue(callable(entry.main))

    def test_pyinstaller_path_untouched(self):
        spec = (ROOT / 'local_agent.spec').read_text(encoding='utf-8')
        self.assertIn("hiddenimports=['docx', 'openpyxl', 'pptx', "
                      "'pypdf', 'PIL']", spec)


if __name__ == '__main__':
    unittest.main()
