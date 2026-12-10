# -*- coding: utf-8 -*-
"""统一日志（纯标准库 logging，不引入 loguru 等新依赖）。

离线机排障的核心：控制台一关就没了的场景，日志必须落盘。
- 统一格式：时间 级别 [模块] 消息，控制台与文件同格式
- 级别分流：文件收 level 以上（默认 INFO），控制台只收 console_level
  以上（默认 WARNING，避免刷屏）；config logging.level/console_level 可调
- RotatingFileHandler：单文件 2MB，保留 3 份，编码 utf-8（Windows 下必须显式指定）
- 全局只初始化一次；重复调用直接返回同一个 logger
- tail() 供 /api/logs 与设置页「查看日志」使用
取舍：loguru 的彩色输出/装饰器确实好用，但要用户多装一个依赖、离线机
还要想办法传 wheel；标准库已覆盖格式/分级/滚动，收益不抵安装负担。
"""
import logging
import logging.handlers
import threading
from pathlib import Path

ROOT_NAME = 'agent'
_lock = threading.Lock()
_ready = False
_file_path = None

_FMT = logging.Formatter('%(asctime)s %(levelname)-5s [%(name)s] %(message)s',
                         '%Y-%m-%d %H:%M:%S')


def _parse_level(value, default):
    """级别名/数字 -> logging 级别；认不出回退 default（日志配置错不能拖垮启动）。"""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        lv = logging.getLevelName(value.strip().upper())
        if isinstance(lv, int):
            return lv
    return default


def setup(root=None, level=logging.INFO, console_level=logging.WARNING):
    """初始化日志。root=工作台根目录（日志落 <root>/.agent/logs/app.log）。

    level=文件（及 logger 总闸）级别，console_level=控制台级别，
    两者都接受 'DEBUG'/'INFO' 等字符串（config 直传）。
    """
    global _ready, _file_path
    level = _parse_level(level, logging.INFO)
    console_level = _parse_level(console_level, logging.WARNING)
    with _lock:
        lg = logging.getLogger(ROOT_NAME)
        if _ready:
            return lg
        lg.setLevel(min(level, console_level))
        lg.propagate = False
        sh = logging.StreamHandler()
        sh.setFormatter(_FMT)
        sh.setLevel(console_level)        # 控制台默认只留警告以上，避免刷屏
        lg.addHandler(sh)
        if root:
            try:
                d = Path(root) / '.agent' / 'logs'
                d.mkdir(parents=True, exist_ok=True)
                p = d / 'app.log'
                fh = logging.handlers.RotatingFileHandler(
                    p, maxBytes=2 * 1024 * 1024, backupCount=3, encoding='utf-8')
                fh.setFormatter(_FMT)
                fh.setLevel(level)
                fh._agent_file = True
                lg.addHandler(fh)
                _file_path = p
            except Exception as e:      # 日志不可用绝不能影响主流程
                lg.warning('日志文件初始化失败: %s', e)
        _ready = True
        return lg


def switch_file(root) -> None:
    """工作区热切换：文件日志改落新工作区 .agent/logs/app.log。

    旧 handler 先摘掉再关（顺序反了会丢切换瞬间那几行）；新文件打不开
    时保留无文件日志状态并警告，绝不拖垮切换本身。未 setup 过则
    直接按新 root 初始化。
    """
    global _file_path
    if not _ready:
        setup(root)
        return
    with _lock:
        lg = logging.getLogger(ROOT_NAME)
        old = [h for h in lg.handlers if getattr(h, '_agent_file', False)]
        level = old[0].level if old else logging.INFO
        for h in old:
            lg.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass
        _file_path = None
        try:
            d = Path(root) / '.agent' / 'logs'
            d.mkdir(parents=True, exist_ok=True)
            p = d / 'app.log'
            fh = logging.handlers.RotatingFileHandler(
                p, maxBytes=2 * 1024 * 1024, backupCount=3, encoding='utf-8')
            fh.setFormatter(_FMT)
            fh.setLevel(level)
            fh._agent_file = True
            lg.addHandler(fh)
            _file_path = p
        except Exception as e:
            lg.warning('日志文件切换失败（继续无文件日志）: %s', e)


def get(name: str = ''):
    """取子 logger（自动挂到 agent.* 下）。"""
    return logging.getLogger(ROOT_NAME + ('.' + name if name else ''))


def path(root=None):
    if _file_path is not None:
        return _file_path
    if root:
        return Path(root) / '.agent' / 'logs' / 'app.log'
    return None


def tail(root=None, n: int = 300):
    """读日志末尾 n 行（设置页「查看日志」用）。"""
    p = path(root)
    if not p or not Path(p).is_file():
        return []
    try:
        with open(p, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.read().splitlines()
        return lines[-max(1, int(n)):]
    except OSError:
        return []
