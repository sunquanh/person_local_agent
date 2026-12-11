"""确认弹窗按钮与右侧冗余入口回归测试（2026-12-11 用户截图反馈）."""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


class ModalFixTest(unittest.TestCase):
    def test_confirm_danger_is_solid_red(self):
        js = read("web/js/02-sessions.js")
        # 删除按钮：实心 danger，不再叠加 primary（避免权重混淆）
        self.assertIn('class="btn danger" id="cdYes"', js)
        self.assertNotIn("btn primary danger", js)
        # 取消按钮：幽灵按钮
        self.assertIn('class="btn ghost" id="cdNo"', js)
        # 顺序：取消在左、删除在右
        self.assertLess(js.index("cdNo"), js.index("cdYes"))
        css = read("web/app.css")
        self.assertIn(".btn.danger{background:var(--danger-solid)", css)

    def test_all_confirm_dialogs_share_style(self):
        # 所有确认弹窗都走 confirmDialog，样式统一改一处即全改
        for rel in ("web/js/02-sessions.js", "web/js/05-chat.js",
                    "web/js/06-input.js"):
            self.assertIn("confirmDialog(", read(rel))

    def test_right_panel_no_duplicate_entries(self):
        html = read("web/index.html")
        js = read("web/js/04-panels.js")
        for token in ("rpEmptyNew", "rpEmptySettings"):
            self.assertNotIn(token, html)
            self.assertNotIn(token, js)
        # 左侧唯一入口仍在
        self.assertIn('id="btnNew"', html)
        self.assertIn('id="btnSettings"', html)
        # 右侧空态提示文案仍在，只是没了按钮
        self.assertIn("rp-empty", html)


if __name__ == "__main__":
    unittest.main()
