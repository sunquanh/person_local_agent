# -*- coding: utf-8 -*-
"""Briefcase 入口：转调既有 app.main()，不复制启动逻辑。

Briefcase 把 sources 拷进 app_packages/ 后，本文件位于
app_packages/localagent/__main__.py，app.py / agent / server / web
都在 app_packages/ 下；把父目录加进 sys.path 后即可按源码形态导入，
app.py 里的 BASE_DIR（其所在目录）也正好指向 app_packages/。
"""
import os
import sys

_PARENT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PARENT not in sys.path:
    sys.path.insert(0, _PARENT)


def main():
    import app
    app.main()


if __name__ == '__main__':
    main()
