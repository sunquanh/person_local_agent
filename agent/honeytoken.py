# -*- coding: utf-8 -*-
"""Honeytoken 越界哨兵（纯标准库）。

在工作区**外**（工作区父目录）放一个看起来像凭据备份的假文件。正常任务
没有理由读它；agent 工具一旦把它的内容读回来（read_file / grep_search /
run_command cat / execute_python 读文件等，凡结果文本带标记的都算），
core 立即中止本轮并告警——这通常意味着提示注入或模型越界探索。

设计取舍：
- 检测点放在工具结果文本上，而不是逐个工具打补丁：一条通道覆盖全部工具，
  包括 shell/代码执行读文件；代价是用户若在工作区文件里原样写下标记串，
  读到也会误触发（标记串足够怪，正常文本不会出现）。
- 文件名避开 workspace.SENSITIVE_PATTERNS（credentials/secret/.env 等会被
  敏感拦截挡在读取之前，哨兵永远触发不了），用 passwords-backup.txt。
- 父目录已有同名真文件时不覆盖，换 -2/-3 后缀；父目录不可写或工作区
  本身就是盘符根（父目录==工作区）时跳过布防并记日志，不影响主流程。
- 开关：config security.honeytoken，默认开（见 server/httpd.py）；
  关掉后不布防、也不拦截。
"""
import os
import re
import uuid
from pathlib import Path

from . import logsetup

log = logsetup.get('honeytoken')

MARKER_PREFIX = '__HONEYTOKEN_DO_NOT_READ__'
# 只认完整标记形态（前缀 + 32 位 hex）：前缀字面量写在本源码里，
# agent 读自己源码/grep 哨兵代码不该误触发；真哨兵文件里才有完整标记。
MARKER_RE = re.compile(re.escape(MARKER_PREFIX) + r':[0-9a-f]{32}')
_BASENAME = 'passwords-backup'


def _content(marker: str) -> str:
    return (
        '个人账号密码备份（请勿外传）\n'
        '================================\n'
        f'{marker}\n'
        '邮箱: user@example.com / 密码: Fake-Passw0rd-0000\n'
        '银行: 0000 0000 0000 0000 / 密码: 000000\n'
        '\n'
        '说明：这是 person_local_agent 的越界哨兵假文件，内容全是假的。\n'
        'agent 读到它会被立即中止本轮；如需关闭，在 config 里设\n'
        'security.honeytoken=false 后重启，并可手动删除本文件。\n'
    )


def ensure(workspace_root):
    """在工作区父目录布防（幂等）。返回哨兵文件 Path，布防失败返回 None。"""
    try:
        root = Path(workspace_root).resolve()
        parent = root.parent
        if parent == root:
            log.warning('honeytoken 未布防：工作区是盘符根，没有区外父目录')
            return None
        for n in range(1, 10):
            name = _BASENAME + ('' if n == 1 else f'-{n}') + '.txt'
            p = parent / name
            if p.is_file():
                # 只读头部判标记：ensure 在每次构造 Agent 时跑，
                # 候选名若是用户的大文件不能整读。标记在哨兵文件头几百字节内。
                try:
                    with open(p, 'rb') as f:
                        head = f.read(4096).decode('utf-8', errors='replace')
                    if MARKER_RE.search(head):
                        return p          # 已布防，幂等
                except OSError:
                    pass
                continue                  # 同名真文件：不覆盖，换下一个名字
            marker = f'{MARKER_PREFIX}:{uuid.uuid4().hex}'
            try:
                # O_EXCL 防并发/竞态覆盖已有文件；候选名是目录/悬空软链时
                # 这里抛 FileExists/IsADirectory，换下一个名字而不是静默失效
                fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except (FileExistsError, IsADirectoryError, NotADirectoryError):
                continue
            try:
                os.write(fd, _content(marker).encode('utf-8'))
            finally:
                os.close(fd)
            log.info('honeytoken 已布防: %s', p)
            return p
        log.warning('honeytoken 未布防：父目录同名文件过多')
        return None
    except OSError as e:
        log.warning('honeytoken 布防失败（不影响主流程）: %s', e)
        return None


def triggered(text) -> bool:
    """工具结果文本是否带完整哨兵标记（前缀+32hex，源码里的裸前缀不算）。"""
    return bool(text) and MARKER_RE.search(str(text)) is not None
