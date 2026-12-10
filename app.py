# -*- coding: utf-8 -*-
"""加菲猫的工作室入口。

用法:
    python app.py [--port 8080] [--host 127.0.0.1] [--config config.json]

首次运行请先复制 config.example.json 为 config.json 并填写模型与工作台路径。
浏览器访问 http://127.0.0.1:8080
"""
import argparse
import json
import os
import sys
import webbrowser

try:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')
except Exception:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
# 打包成 exe（PyInstaller 单文件）后，__file__ 指向临时解压目录；
# 配置文件放 exe 旁边，运行时取 exe 所在目录；前端等数据文件走解压目录。
if getattr(sys, 'frozen', False):
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
    RESOURCE_DIR = sys._MEIPASS
else:
    BASE_DIR = HERE
    RESOURCE_DIR = HERE
sys.path.insert(0, HERE)

def check_env(cfg: dict) -> bool:
    """启动环境检测：工作台目录 / 可选办公库 / 前端资源 / 模型服务连通性。

    离线机排查问题时先看这段输出（是否缺依赖、盘符是否存在、模型是否可达）。
    返回 False 表示工作台目录不可用（无法继续）。
    """
    import importlib
    import socket as _sock
    from pathlib import Path as _P
    from urllib.parse import urlparse as _up

    print("\n── 环境检测 ────────────────────────────────────")
    print(f"  Python: {sys.version.split()[0]}")

    # 1) 工作台目录（盘符不存在/不可写时给出明确提示，而不是裸 traceback）
    root = (cfg.get('workspace', {}) or {}).get('root', '')
    try:
        _P(root).mkdir(parents=True, exist_ok=True)
        print(f"  ✅ 工作台目录: {root}")
    except Exception as e:
        print(f"  ❌ 工作台目录创建失败: {root}")
        print(f"     原因: {e}")
        print("     请检查盘符是否存在（如 D: 未挂载）、目录是否可写，"
              "或修改 config.json 的 workspace.root")
        print("──────────────────────────────────────────────────────")
        return False

    # 2) 可选办公库（之前离线装过的包会被自动复用，缺的给提示）
    try:
        from agent.tools import detect_optional_deps
        deps = detect_optional_deps()
    except Exception:
        deps = {}
    labels = {'python-docx': 'Word 读写', 'openpyxl': 'Excel 读写',
              'python-pptx': 'PPT 读取', 'pypdf': 'PDF 处理', 'Pillow': '图片处理'}
    for name, avail in deps.items():
        if avail:
            print(f"  ✅ {name}（{labels.get(name, '')}）已安装")
        else:
            print(f"  ⚠️ {name}（{labels.get(name, '')}）未安装，相关工具不可用")
            print(f"     安装: 设置页「安全与数据」一键安装（装到程序目录 vendor/），"
                  f"或把 wheels 放进程序目录 wheels/ 后离线安装")

    # 3) 前端资源
    missing = [f for f in ('markdown-it.min.js', 'highlight.min.js', 'github.min.css')
               if not (_P(RESOURCE_DIR) / 'web' / 'vendor' / f).is_file()]
    if missing:
        print(f"  ⚠️ 前端资源缺失: {', '.join(missing)}（web/vendor 目录被删了？）")
    else:
        print("  ✅ 前端资源完整（markdown-it / highlight.js）")

    # 4) 模型服务连通性（TCP 探测，仅提示当前状态）
    base_url = (cfg.get('model', {}) or {}).get('base_url', '')
    try:
        u = _up(base_url)
        host = u.hostname or '127.0.0.1'
        port = u.port or (443 if u.scheme == 'https' else 80)
        _sock.create_connection((host, port), timeout=1).close()
        print(f"  ✅ 模型服务可达: {base_url}")
    except Exception as e:
        print(f"  ⚠️ 模型服务当前不可达: {base_url or '(未配置)'}")
        print(f"     原因: {e}")
        print("     （内网模型未启动时属正常，启动后可在设置页点『测试连接』）")
    print("──────────────────────────────────────────────────────")
    return True


def _coerce_int(value, field: str) -> int:
    """配配置里的整数：拒绝 bool/float/非数字字符串，数字字符串转 int。"""
    if isinstance(value, bool):
        raise ValueError(f'配置 {field} 必须是整数，收到布尔值')
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip('-').isdigit():
        return int(value.strip())
    raise ValueError(f'配置 {field} 必须是整数，收到 {value!r}')


def _coerce_number(value, field: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f'配置 {field} 必须是数字，收到布尔值')
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            pass
    raise ValueError(f'配置 {field} 必须是数字，收到 {value!r}')


def validate_config(cfg: dict) -> dict:
    """校验合并后的配置：已知字段的类型/范围不对就抛错，绝不带病启动。

    未知 section/key 原样放过（向前兼容）；字符串型的数字只接受纯数字
    串并转回 int/float，其余一律拒绝——旧版不校验时，port 写成 "abc"
    会在绑定时崩、max_tokens 写错会在对话中途崩，报错离现场很远。
    """
    if not isinstance(cfg, dict):
        raise ValueError('配置顶层必须是对象')
    sections = {'model': dict, 'workspace': dict, 'server': dict,
                'limits': dict, 'rag': dict, 'memory': dict,
                'prompt': dict, 'mcp': dict, 'security': dict,
                'logging': dict, 'credentials': dict}
    for name, typ in sections.items():
        if name in cfg and not isinstance(cfg[name], typ):
            raise ValueError(f'配置 {name} 必须是对象，收到 {cfg[name]!r}')
    model = cfg.get('model') or {}
    for k in ('base_url', 'api_key', 'name'):
        if k in model and not isinstance(model[k], str):
            raise ValueError(f'配置 model.{k} 必须是字符串')
    if 'context_window' in model:
        model['context_window'] = _coerce_int(model['context_window'],
                                              'model.context_window')
        if model['context_window'] < 0:
            raise ValueError('配置 model.context_window 不能为负')
    if 'max_tokens' in model:
        model['max_tokens'] = _coerce_int(model['max_tokens'], 'model.max_tokens')
        if model['max_tokens'] < 0:
            raise ValueError('配置 model.max_tokens 不能为负数（0 表示不限）')
    if 'thinking' in model and not isinstance(model['thinking'], str):
        raise ValueError('配置 model.thinking 必须是字符串')
    ws = cfg.get('workspace') or {}
    if 'root' in ws:
        if not isinstance(ws['root'], str) or not ws['root'].strip():
            raise ValueError('配置 workspace.root 必须是非空字符串')
    srv = cfg.get('server') or {}
    if 'host' in srv and not isinstance(srv['host'], str):
        raise ValueError('配置 server.host 必须是字符串')
    if 'port' in srv:
        srv['port'] = _coerce_int(srv['port'], 'server.port')
        if not 1 <= srv['port'] <= 65535:
            raise ValueError(f"配置 server.port 超出范围：{srv['port']}")
    if 'auto_exit' in srv and not isinstance(srv['auto_exit'], bool):
        raise ValueError('配置 server.auto_exit 必须是布尔值')
    if 'auto_exit_grace_s' in srv:
        srv['auto_exit_grace_s'] = _coerce_number(srv['auto_exit_grace_s'],
                                                 'server.auto_exit_grace_s')
        if srv['auto_exit_grace_s'] < 0:
            raise ValueError('配置 server.auto_exit_grace_s 不能为负')
    if 'hide_console' in srv and not isinstance(srv['hide_console'], bool):
        raise ValueError('配置 server.hide_console 必须是布尔值')
    lim = cfg.get('limits') or {}
    for k in ('max_upload_mb', 'chat_timeout_s', 'compress_threshold_chars'):
        if k in lim:
            lim[k] = _coerce_number(lim[k], f'limits.{k}')
            if lim[k] < 0:
                raise ValueError(f'配置 limits.{k} 不能为负')
    sec = cfg.get('security') or {}
    if 'honeytoken' in sec and not isinstance(sec['honeytoken'], bool):
        raise ValueError('配置 security.honeytoken 必须是布尔值')
    prm = cfg.get('prompt') or {}
    if 'strong_model_mode' in prm and not isinstance(prm['strong_model_mode'], bool):
        raise ValueError('配置 prompt.strong_model_mode 必须是布尔值')
    mem = cfg.get('memory') or {}
    if 'semantic_recall' in mem and not isinstance(mem['semantic_recall'], bool):
        raise ValueError('配置 memory.semantic_recall 必须是布尔值')
    lgc = cfg.get('logging') or {}
    for k in ('level', 'console_level'):
        if k in lgc and str(lgc[k]).strip().upper() not in (
                'DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'):
            raise ValueError(f'配置 logging.{k} 必须是 DEBUG/INFO/WARNING/ERROR/CRITICAL')
    cred = cfg.get('credentials') or {}
    if 'file' in cred and not isinstance(cred['file'], str):
        raise ValueError('配置 credentials.file 必须是字符串')
    rag = cfg.get('rag') or {}
    if 'enabled' in rag and not isinstance(rag['enabled'], bool):
        raise ValueError('配置 rag.enabled 必须是布尔值')
    if 'top_k' in rag:
        rag['top_k'] = _coerce_int(rag['top_k'], 'rag.top_k')
        if rag['top_k'] <= 0:
            raise ValueError('配置 rag.top_k 必须大于 0')
    return cfg


def _hide_console_window(windll=None) -> bool:
    """Windows 下隐藏控制台窗口（启动成功后调用，best-effort）。

    用 ShowWindow(SW_HIDE) 而不是 FreeConsole：控制台还在，
    print/报错照常写，只是窗口看不见。没控制台（无窗 exe 等）
    或任何失败都返回 False，不抛错。windll 参数供测试注入假对象。
    """
    if windll is None:
        if os.name != 'nt':
            return False
        try:
            import ctypes
            windll = ctypes.windll
        except Exception:
            return False
    try:
        hwnd = windll.kernel32.GetConsoleWindow()
        if not hwnd:
            return False
        windll.user32.ShowWindow(hwnd, 0)  # SW_HIDE
        return True
    except Exception:
        return False


def main():
    ap = argparse.ArgumentParser(description='加菲猫的工作室')
    ap.add_argument('--host', default=None)
    ap.add_argument('--port', type=int, default=None)
    ap.add_argument('--config', default=None,
                    help='显式配置文件。相对路径相对程序目录，不随启动目录变化')
    ap.add_argument('--workspace', default=None,
                    help='工作目录。相对路径相对程序目录。会话和配置都在这里')
    ap.add_argument('--no-browser', action='store_true')
    ap.add_argument('--keep-alive', action='store_true',
                    help='关闭所有网页后不退出服务（默认会在 10 秒后退出）')
    args = ap.parse_args()

    from server.storepath import StorePathError, prepare_launch
    try:
        launch = prepare_launch(BASE_DIR, config_arg=args.config,
                                workspace_arg=args.workspace)
        cfg = launch.config
        cfg = validate_config(cfg)
    except (ValueError, StorePathError) as e:
        print(f"\n❌ {e}")
        sys.exit(1)
    if args.host:
        cfg.setdefault('server', {})['host'] = args.host
    if args.port:
        cfg.setdefault('server', {})['port'] = args.port
    if args.keep_alive:
        cfg.setdefault('server', {})['auto_exit'] = False

    # API Key 自动解密：兼容老项目 ENC: 前缀约定
    api_key = cfg.get('model', {}).get('api_key') or ''
    if api_key.startswith('ENC:'):
        try:
            from encrypt_key import decrypt_key
            cfg['model']['api_key'] = decrypt_key(api_key)
            print('🔓 API Key 已从配置文件解密')
        except Exception as e:
            print(f"⚠️  API Key 解密失败（{e}），将以空 key 启动，请在设置/配置中重新加密")
            cfg['model']['api_key'] = ''

    # 办公依赖 vendor/（设置页一键安装目标）要在环境检测前进 sys.path，
    # 否则装好的包会被报成未安装（与 AgentServer 同口径，见 agent/deps.py）
    try:
        from agent import deps as _deps
        _deps.ensure_vendor_path(BASE_DIR)
    except Exception:
        pass

    # 启动环境检测：工作台目录不可用（盘符缺失等）时明确提示并退出，避免裸 traceback
    if not check_env(cfg):
        sys.exit(1)

    from server.httpd import serve
    try:
        server = serve(cfg, host=args.host, port=args.port,
                       config_path=launch.config_path,
                       program_dir=BASE_DIR,
                       also_config_path=launch.explicit_config_path)
    except OSError as e:
        print(f"\n❌ 启动失败: {e}")
        print("   原因: 端口被其他程序占用")
        print("   解决方法:")
        print(f"     1. 换端口启动: python app.py --port 8081")
        print(f"     2. 查看谁占了端口: netstat -ano | findstr :8080")
        print(f"     3. 关闭占用端口的程序")
        sys.exit(1)
    except Exception as e:
        print(f"\n❌ 启动失败: {e}")
        sys.exit(1)
    host, port = server.server_address[:2]
    # 0.0.0.0 不能直接点开，浏览器统一用回环地址打开
    open_host = '127.0.0.1' if host in ('0.0.0.0', '', '::') else host
    url = f'http://{open_host}:{port}'
    print('\n   按 Ctrl+C 停止\n')
    if not args.no_browser:
        try:
            opened = webbrowser.open(url)
        except Exception:
            opened = False
        srv = cfg.get('server') or {}
        if opened and srv.get('auto_exit', True) and srv.get('hide_console', True):
            print('   窗口将隐藏；关掉所有网页后服务自动退出')
            _hide_console_window()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\n已停止。')
        server.server_close()


if __name__ == '__main__':
    main()
