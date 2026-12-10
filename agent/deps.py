# -*- coding: utf-8 -*-
"""五个办公依赖的一键安装（用户点击才触发，绝不自动联网）。

布局（程序目录旁，不污染系统环境）::

    <程序目录>/vendor/   pip --target 的安装目标，启动时优先加入 sys.path
    <程序目录>/wheels/   离线机手动放置 .whl 的目录

离线策略：wheels/ 里只要有 .whl，就用 ``--no-index --find-links wheels``
只从本地装（本地优先、结果可预期，也不会偷偷联网）；没有 wheels 才走
默认索引联网安装。安装用当前解释器 ``sys.executable -m pip``，装完在
子进程里逐个 import 验证（子进程带 PYTHONPATH=vendor，避免本进程已
import 的旧版本冒充新装结果）。

冻结 exe（PyInstaller）下 sys.executable 是 exe 本身、没有 pip，且五个
库已随包打包（local_agent.spec hiddenimports），此时拒绝安装并明说。
"""
import importlib
import importlib.metadata
import importlib.util
import os
import shlex
import subprocess
import sys
from pathlib import Path

from agent.logsetup import get

log = get('deps')

# (import 名, pip 发行名, 用途)
OFFICE_DEPS = (
    ('docx', 'python-docx', 'Word 读写'),
    ('openpyxl', 'openpyxl', 'Excel 读写'),
    ('pptx', 'python-pptx', 'PPT 读写'),
    ('pypdf', 'pypdf', 'PDF 处理'),
    ('PIL', 'Pillow', '图片处理'),
)

_INSTALL_TIMEOUT_S = 600


def vendor_dir(program_dir) -> Path:
    return Path(program_dir) / 'vendor'


def wheels_dir(program_dir) -> Path:
    return Path(program_dir) / 'wheels'


def ensure_vendor_path(program_dir) -> str:
    """把 vendor/ 放到 sys.path 最前（存在才加），返回该路径字符串。

    优先于系统 site-packages：用户点一键安装装的就是这一份，检测与
    实际 import 必须指向同一份，否则会出现「装了却说没装」。
    """
    v = str(vendor_dir(program_dir))
    if os.path.isdir(v) and v not in sys.path:
        sys.path.insert(0, v)
        importlib.invalidate_caches()
    return v


def _local_wheels(program_dir) -> list:
    d = wheels_dir(program_dir)
    if not d.is_dir():
        return []
    return sorted(p.name for p in d.glob('*.whl'))


def _dist_version(dist_name: str, vendor: Path, origin: str) -> str:
    """版本号：来源是 vendor 时读 vendor 里的 dist-info，避免把系统里
    另一份同名包的版本安到本地这份头上；系统来源走 importlib.metadata。"""
    if origin == 'vendor':
        norm = dist_name.replace('-', '_').lower()
        for info in vendor.glob('*.dist-info'):
            stem = info.name[:-len('.dist-info')]
            name, _, ver = stem.rpartition('-')
            if name.replace('-', '_').lower() == norm and ver:
                return ver
        return ''
    try:
        return importlib.metadata.version(dist_name)
    except Exception:
        return ''


def deps_status(program_dir) -> list:
    """逐项报告：是否可用、版本、来源（vendor/系统/未安装）。

    只做 find_spec 定位、不真正 import（import 五个办公库不便宜，
    设置页打开就要刷这个列表）；真正的可用性以安装后子进程
    import 验证为准，find_spec 找到但 import 崩的情况会在那一步暴露。
    """
    ensure_vendor_path(program_dir)
    vendor = vendor_dir(program_dir)
    out = []
    for mod, dist, label in OFFICE_DEPS:
        spec = None
        try:
            spec = importlib.util.find_spec(mod)
        except Exception:
            spec = None
        origin_path = ''
        if spec is not None:
            origin_path = spec.origin or ''
            if not origin_path and spec.submodule_search_locations:
                origin_path = list(spec.submodule_search_locations)[0]
        if spec is None:
            source = 'missing'
        else:
            try:
                Path(origin_path).resolve().relative_to(vendor.resolve())
                source = 'vendor'
            except (ValueError, OSError):
                source = 'system'
        out.append({
            'module': mod, 'package': dist, 'label': label,
            'available': spec is not None,
            'version': _dist_version(dist, vendor, source) if spec else '',
            'source': source,
            'origin': origin_path,
        })
    return out


def missing_packages(program_dir) -> list:
    return [d['package'] for d in deps_status(program_dir)
            if not d['available']]


def build_install_command(program_dir, packages=None,
                          executable=None) -> list:
    """构造 pip 命令（不执行）。packages 为空表示装缺失的那些。

    命令会在触发前完整展示给用户确认，所以这里必须是最终形态：
    本地有 wheels 就 --no-index 只用本地，没有才联网走默认索引。
    """
    pkgs = list(packages) if packages else missing_packages(program_dir)
    cmd = [executable or sys.executable, '-m', 'pip', 'install',
           '--target', str(vendor_dir(program_dir)),
           '--disable-pip-version-check', '--no-warn-script-location']
    if _local_wheels(program_dir):
        cmd += ['--no-index', '--find-links', str(wheels_dir(program_dir))]
    cmd += pkgs
    return cmd


def command_display(cmd) -> str:
    """给人看的命令串。Windows 用 list2cmdline 引号规则，其余 shlex。"""
    if os.name == 'nt':
        return subprocess.list2cmdline(cmd)
    return shlex.join(cmd)


def install_plan(program_dir) -> dict:
    """设置页展示用：状态 + 将执行的完整命令 + 离线说明。"""
    status = deps_status(program_dir)
    missing = [d['package'] for d in status if not d['available']]
    wheels = _local_wheels(program_dir)
    cmd = build_install_command(program_dir, missing) if missing else []
    return {
        'deps': status,
        'missing': missing,
        'vendor_dir': str(vendor_dir(program_dir)),
        'wheels_dir': str(wheels_dir(program_dir)),
        'local_wheels': wheels,
        'mode': ('local-wheels' if wheels else 'online-index'),
        'command': cmd,
        'command_display': command_display(cmd) if cmd else '',
        'frozen': bool(getattr(sys, 'frozen', False)),
        'offline_hint': (
            '离线安装：把五个包及其依赖的 .whl 文件放进 %s，'
            '再点安装——程序会只从该目录装（--no-index），不联网。'
            'wheels 需与当前 Python 版本/平台匹配（cp311/cp312、win_amd64 等）。'
            % wheels_dir(program_dir)),
    }


def _verify_imports(program_dir, runner) -> list:
    """子进程逐个 import 验证，返回与 deps_status 同形的逐项结果。

    子进程 PYTHONPATH 只加 vendor：验证的是「装进 vendor 的这一份
    能不能 import」，系统里恰好有同名包时不冒充成功——但来源标注
    仍按本进程 find_spec 的实际解析结果走，两边口径在结果里分开。
    """
    vendor = str(vendor_dir(program_dir))
    env = dict(os.environ)
    env['PYTHONPATH'] = vendor + (
        os.pathsep + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')
    results = []
    status = {d['package']: d for d in deps_status(program_dir)}
    for mod, dist, label in OFFICE_DEPS:
        code = 'import %s' % mod
        try:
            r = runner([sys.executable, '-c', code], capture_output=True,
                       text=True, timeout=60, env=env)
            ok = r.returncode == 0
            err = '' if ok else (r.stderr or r.stdout or '').strip()[-300:]
        except Exception as e:
            ok, err = False, '%s: %s' % (type(e).__name__, e)
        base = dict(status[dist])
        base['available'] = ok
        base['verify_error'] = err
        results.append(base)
    return results


def install_deps(program_dir, runner=None) -> dict:
    """执行安装（调用方必须先把命令给用户确认）。runner 供测试注入。

    返回 {ok, command, command_display, results(逐项), error, hint}。
    pip 失败（离线无网/wheels 不全等）不静默降级：ok=False + pip 输出
    尾部 + 手动放 wheels 的说明；逐项结果仍以 import 验证为准报告。
    """
    runner = runner or subprocess.run
    plan = install_plan(program_dir)
    if plan['frozen']:
        return {'ok': False, 'command': [], 'command_display': '',
                'results': plan['deps'],
                'error': '当前是打包 exe（无 pip），五个办公库已随包内置；'
                         '如仍缺失请换新版 exe，不要在此安装',
                'hint': plan['offline_hint']}
    if not plan['missing']:
        return {'ok': True, 'command': [], 'command_display': '',
                'results': plan['deps'], 'error': '',
                'hint': '五个办公依赖都已可用，无需安装'}
    cmd = plan['command']
    vendor_dir(program_dir).mkdir(parents=True, exist_ok=True)
    log.info('办公依赖安装开始（用户触发）: %s', plan['command_display'])
    try:
        r = runner(cmd, capture_output=True, text=True,
                   timeout=_INSTALL_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return {'ok': False, 'command': cmd,
                'command_display': plan['command_display'],
                'results': deps_status(program_dir),
                'error': '安装超时（%d 秒），已中止；网络慢或索引不可达时'
                         '可改用离线 wheels' % _INSTALL_TIMEOUT_S,
                'hint': plan['offline_hint']}
    except Exception as e:
        return {'ok': False, 'command': cmd,
                'command_display': plan['command_display'],
                'results': deps_status(program_dir),
                'error': '无法执行 pip：%s: %s' % (type(e).__name__, e),
                'hint': plan['offline_hint']}
    ensure_vendor_path(program_dir)
    importlib.invalidate_caches()
    results = _verify_imports(program_dir, runner)
    if r.returncode != 0:
        tail = ((r.stderr or '') + '\n' + (r.stdout or '')).strip()[-1500:]
        log.warning('办公依赖安装失败 rc=%s', r.returncode)
        return {'ok': False, 'command': cmd,
                'command_display': plan['command_display'],
                'results': results,
                'error': 'pip 安装失败（退出码 %s）。常见原因：离线无网、'
                         'wheels 不全或与 Python 版本/平台不匹配。\n%s'
                         % (r.returncode, tail),
                'hint': plan['offline_hint']}
    ok = all(d['available'] for d in results)
    log.info('办公依赖安装结束: %s',
             ', '.join('%s=%s' % (d['package'],
                                  'ok' if d['available'] else 'FAIL')
                       for d in results))
    return {'ok': ok, 'command': cmd,
            'command_display': plan['command_display'],
            'results': results,
            'error': '' if ok else 'pip 已完成但有个别包 import 验证失败，见逐项结果',
            'hint': '' if ok else plan['offline_hint']}
