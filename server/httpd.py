# -*- coding: utf-8 -*-
"""HTTP 服务器：静态页面 + API + SSE 聊天流。

并发模型：
- 同一时刻只允许一个 agent 任务在跑（_busy 守卫，快速 409）
- SSE 聊天：agent 在子线程跑，通过回调 + 写锁推帧（delta/tool/confirm/result）
- 看门狗：chat 总时长超限强制 stop 并返回错误，避免 _busy 永久占用
"""
import io
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import select
import socket
import hmac
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from agent import logsetup
from agent.core import Agent, compact_history, estimate_messages
from agent.events import TURN_EVENTS
from agent.llm import LLMClient, LLMError
from agent.memory import Memory
from agent.workspace import Workspace
from server.batch import BatchRunner, valid_job_id
from server.runs import ModelGate
from server.sessions import SessionManager

log = logsetup.get('http')


def _split_cmd_args(s: str) -> list:
    """把“空格分隔的命令参数”拆成数组，支持双/单引号包住带空格的路径。"""
    out, buf, quote = [], '', ''
    for ch in str(s or ''):
        if quote:
            if ch == quote:
                quote = ''
            else:
                buf += ch
        elif ch in ('"', "'"):
            quote = ch
        elif ch.isspace():
            if buf:
                out.append(buf)
                buf = ''
        else:
            buf += ch
    if buf:
        out.append(buf)
    return out


# 打包成 exe 后前端文件在临时解压目录（sys._MEIPASS）里，不在源码目录
if getattr(sys, 'frozen', False):
    WEB_DIR = Path(sys._MEIPASS) / 'web'
else:
    WEB_DIR = Path(__file__).resolve().parent.parent / 'web'

# 脱敏占位符：status_dict / _redacted_config 发给前端的密钥类值统一用它
# 替换原文；前端回传该值时表示"未改动"，保存逻辑须保留旧值、不得加密存盘。
_ENV_MASKED = '已设置（脱敏）'

# 局域网访问的登录页（纯内联，无任何外部资源，离线可用）
_LOGIN_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>工作台 · 需要访问令牌</title>
<style>
/* 圆角与主站 app.css 的 token 对齐（--r-xs:8px、--r-sm:10px、--r-md:12px）；独立文档无 :root 可引用，token 值改了同步这里 */
*{box-sizing:border-box}
body{margin:0;height:100vh;display:flex;align-items:center;justify-content:center;
background:#0f1115;color:#e6e8ee;font:15px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
.card{width:min(92vw,420px);background:#171a21;border:1px solid #262b36;border-radius:12px;
padding:28px 26px;box-shadow:0 12px 40px rgba(0,0,0,.45)}
h1{margin:0 0 6px;font-size:19px;font-weight:600}
p{margin:0 0 18px;color:#8b93a7;font-size:13px}
input{width:100%;padding:11px 13px;border-radius:10px;border:1px solid #2e3542;
background:#0f1218;color:#e6e8ee;font-size:14px;outline:none}
input:focus{border-color:#4c7dff}
button{margin-top:12px;width:100%;padding:11px;border:0;border-radius:10px;cursor:pointer;
background:#4c7dff;color:#fff;font-size:14px;font-weight:600}
button:hover{background:#3f6ee8}
.tip{margin-top:16px;padding-top:14px;border-top:1px solid #242a35;color:#6f7789;font-size:12px;
line-height:1.7;word-break:break-all}
code{color:#9aa6c2;background:#0f1218;padding:1px 5px;border-radius:8px}
</style></head><body>
<div class="card">
  <h1>需要访问令牌</h1>
  <p>该工作台已开启局域网访问保护</p>
  <form method="get" action="/">
    <input name="t" type="password" placeholder="粘贴访问令牌" autofocus autocomplete="off">
    <button type="submit">进入工作台</button>
  </form>
  <div class="tip">令牌保存在工作台目录的 <code>.agent/access_token</code> 文件中，
  也可在启动窗口的横幅里看到。</div>
</div></body></html>"""



def _think_progress_sender(send, min_interval_s=0.5, min_chars=1000):
    """hide 思考心跳帧的节流发送器：回调只收到累计字数（int），

    帧里只有 chars、没有任何思考内容。首帧立即发，之后距上帧 >=0.5s
    或字数新增 >=1000 才再发——长思考期间界面持续有帧，又不刷屏/刷盘。
    """
    state = {'t': None, 'chars': 0}

    def _send(chars):
        chars = int(chars or 0)
        now = time.monotonic()
        if (state['t'] is not None and now - state['t'] < min_interval_s
                and chars - state['chars'] < min_chars):
            return
        state['t'] = now
        state['chars'] = chars
        send('think_progress', chars=chars)

    return _send


def _mcp_status() -> list:
    """MCP 连接状态（B5）：设置页显示，失败只标红不抛错。"""
    try:
        from agent.mcp import manager
        return manager.status()
    except Exception:
        return []


def _workspace_status(app) -> dict:
    """当前运行的工作台目录 vs config 里保存的目录（热切换后应一致；不一致是旧版遗留的待重启路径）。"""
    running = str(app.ws.root)
    configured = str((app.config.get('workspace') or {}).get('root') or running)
    try:
        same = os.path.normcase(os.path.abspath(configured)) == \
            os.path.normcase(os.path.abspath(running))
    except Exception:
        same = configured == running
    return {'root': running, 'configured': configured,
            'restart_required': not same}


class WorkspaceSwitchError(ValueError):
    """工作区热切换被拒绝/失败。status 供 HTTP 层映射（409=任务运行中）。"""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class ConfirmBox:
    """一次请求内的「危险命令确认 / 向用户提问」通道。

    每个请求独立一个，避免旧版全局 _confirm_result 在超时后沿用上一次答案
    （上次点过"允许"，这次没人应答 -> 危险命令自动执行）。
    """

    def __init__(self, send, app):
        self.send = send
        self.app = app
        self.event = threading.Event()
        self.result = False
        self.answer = None
        self.kind = None
        self.alive = None      # 由请求处理器注入：客户端断开则立即返回，不空等
        self.owner = ''        # 发起该轮的浏览器标识（局域网：只认发起人的确认/回答）

    def confirm(self, cmd: str) -> bool:
        self.result = False          # 默认拒绝：超时/异常一律不执行
        self.event.clear()
        self.kind = 'confirm'
        self.app._pending_confirm = self
        try:
            self.send('confirm', command=cmd)
        except Exception:
            return False
        # 与 ask() 同口径：1 秒一片轮询，客户端断开立即按拒绝返回，
        # 不空等满 180s 占着 agent 线程（旧版 event.wait(180) 一次等满）。
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            if self.event.wait(timeout=1):
                return bool(self.result)
            if self.alive is not None:
                try:
                    if not self.alive():
                        log.warning('确认期间客户端断开，按拒绝处理: %s', cmd[:120])
                        return False
                except Exception:
                    pass
        log.warning('危险命令确认超时，按拒绝处理: %s', cmd[:120])
        return False

    def ask(self, question: str, options=None) -> str:
        self.answer = None
        self.event.clear()
        self.kind = 'ask'
        self.app._pending_confirm = self
        try:
            self.send('ask', question=question, options=list(options or []))
        except Exception:
            return ''
        # 180s 上限：超时/客户端断开都按"未回答"继续，绝不冻结整个应用
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            if self.event.wait(timeout=1):
                return self.answer or ''
            if self.alive is not None:
                try:
                    if not self.alive():
                        log.warning('提问期间客户端断开，按未回答继续')
                        return ''
                except Exception:
                    pass
        log.warning('向用户提问超时（180s），按未回答继续')
        return ''

    def resolve(self, approved=None, answer=None):
        if answer is not None:
            self.answer = str(answer)
        if approved is not None:
            self.result = bool(approved)
        self.event.set()



def _validate_attachments(ws, rels):
    """附件白名单：只放行 inputs/ 下真实存在的普通文件（防越界/防系统目录/防敏感文件）。

    兼容旧数据：传入的可以是路径字符串或 {path,name,size} 对象；
    返回统一为 {path, name, size} 对象列表。
    """
    out = []
    for a in (rels or [])[:20]:
        if isinstance(a, dict):
            rel = str(a.get('path') or '')
            name = str(a.get('name') or '')
            size = a.get('size')
        else:
            rel = str(a)
            name = ''
            size = None
        rel = rel.replace('\\', '/').strip()
        if not rel.startswith('inputs/'):
            continue
        try:
            p = (ws.root / rel).resolve()
            p.relative_to(ws.root.resolve())
            if p.is_file() and not ws.is_sensitive(p):
                if not isinstance(size, int):
                    try:
                        size = p.stat().st_size
                    except Exception:
                        size = 0
                out.append({"path": rel, "name": name or p.name, "size": size})
        except Exception:
            continue
    return out


def _path_referenced_anywhere(app, rel: str) -> bool:
    """该路径是否仍被任何会话的附件引用（含当前会话其它消息）。"""
    for m in app.sessions.iter_all_messages():
        for a in (m.get('attachments') or []):
            key = a if isinstance(a, str) else (a or {}).get('path', '')
            if key == rel:
                return True
    return False


def _delete_attachment_ref(app, sid: str, ts: float, path: str):
    """移除会话消息里的附件引用（持久化）；若文件不再被任何会话引用则回收物理文件。

    返回 None 表示成功，否则返回错误信息字符串。
    """
    try:
        if not app.sessions._sdir(sid).is_dir():
            return '会话不存在'
    except ValueError:
        # _sdir 校验 sid 失败（'../..' 之类）：同样按“不存在”处理，不抛 500。
        return '会话不存在'
    try:
        outcome = app.sessions.remove_attachment(sid, ts, path)
    except Exception:
        return '会话不存在'
    if outcome == 'no_message':
        return '消息不存在'
    if outcome == 'no_attachment':
        return '该消息没有此附件'
    # 物理文件回收：仅删 inputs/ 内、且没有任何会话再引用的文件
    if not _path_referenced_anywhere(app, path):
        try:
            p = (app.ws.root / path).resolve()
            p.relative_to(app.ws.root.resolve())
            if p.is_file() and path.startswith('inputs/'):
                p.unlink()
        except Exception:
            pass
    return None


class AgentServer:
    def __init__(self, config: dict, config_path: str = None, program_dir: str = None,
                 also_config_path: str = None):
        self.config = config
        self.config_path = config_path
        self.program_dir = program_dir
        # 办公依赖 vendor/（一键安装目标）优先于系统包，见 agent/deps.py
        from agent import deps as _deps
        self._deps_program_dir = program_dir or str(
            Path(__file__).resolve().parent.parent)
        _deps.ensure_vendor_path(self._deps_program_dir)
        self._deps_installing = False
        self._explicit_config_path = also_config_path
        self._switching = False        # 工作区热切换进行中（写请求暂拒）
        self._switch_lock = threading.Lock()
        # 活动计数：chat/批量创建/依赖安装/凭证操作进行中时切换必须拒绝。
        # 只看 _busy 有竞态窗口（chat 已进 _chat_begin、还没占 busy），
        # 计数与 _switching 在同一把锁下双检，窗口才真正关上。
        self._activity = 0
        self._activity_lock = threading.Lock()
        self._instance_lock_path = None  # serve() 回填
        self._bind_host = None
        self._bind_port = None
        self._credential_values = {}   # 解锁后的明文，只在内存
        self._credentials_unlocked = False
        self._credentials_stale = False  # 解锁后又改了 key，加密文件已过期
        self._config_paths = []
        for _p in (config_path, also_config_path):
            if _p and _p not in self._config_paths:
                self._config_paths.append(_p)
        m = config.get('model', {}) or {}
        w = config.get('workspace', {}) or {}
        limits = config.get('limits', {}) or {}
        self.max_upload_mb = float(limits.get('max_upload_mb', 50))
        self.chat_timeout_s = float(limits.get('chat_timeout_s', 600))

        self.ws = Workspace(w.get('root', os.path.expanduser('~/工作台')),
                            max_upload_mb=self.max_upload_mb)
        _lgc = config.get('logging', {}) or {}
        logsetup.setup(self.ws.root, level=_lgc.get('level', 'INFO'),
                       console_level=_lgc.get('console_level', 'WARNING'))
        self._start_ts = time.time()

        # ── API Key：内存存明文，磁盘永远只存 ENC: ─────────────────
        # 旧版把解密后的明文塞回 config，任何一次保存设置都会把它写进 config.json，
        # 加密形同虚设；这里彻底分开：_api_key_plain 只在内存里。
        self._api_key_plain = self._decrypt_key(m.get('api_key') or '')
        # 内存里的 config 一律只保留 ENC 形态（app.py 启动时会把明文塞进来）
        if m.get('api_key') and not str(m['api_key']).startswith('ENC:'):
            try:
                from encrypt_key import encrypt_key
                m['api_key'] = 'ENC:' + encrypt_key(str(m['api_key']))
            except Exception:
                m['api_key'] = ''
        self.llm = self._make_llm()

        # 角色提示词 + 铁律（自定义系统提示词，注入每轮 system）
        pr = config.get('prompt', {}) or {}
        self.agent_role = str(pr.get('role') or '').strip()
        self.agent_rules = [str(r).strip() for r in (pr.get('rules') or [])
                            if str(r).strip()]
        from agent.rag import Rag
        self.rag = Rag(w.get('root', '') or str(self.ws.root))
        self.memory = Memory(
            str(self.ws.root / '.agent' / 'memory.db'),
            semantic=bool((config.get('memory', {}) or {}).get('semantic_recall', False)))
        self.sessions = SessionManager(str(self.ws.root / '.agent'))
        from server.runs import RunRegistry
        self.runs = RunRegistry(root=str(self.ws.root / '.agent' / 'runs'))
        try:
            slots = int(limits.get('model_slots', 1) or 1)
        except (TypeError, ValueError):
            slots = 1
        # 交互、批量、记忆共用一个模型槽。批量代码会 acquire('batch')，
        # 这里必须先挂上，否则作业一启动就是 AttributeError。
        self.gate = ModelGate(slots)
        self.batch = BatchRunner(self)   # 批量作业（B8）：单 worker 串行执行
        # MCP 客户端（B5）：按 config.mcp.servers 拉起子进程（失败只影响对应 server）
        try:
            from agent.mcp import manager as _mcp
            _mcp.configure(self._servers_for_runtime(
                (config.get('mcp') or {}).get('servers') or []))
        except Exception as e:
            log.warning('MCP 初始化失败（不影响启动）: %s', e)

        self._busy = False
        self._busy_owner = None    # 持有 _busy 的请求凭证（防止误放别人的锁）
        self._busy_lock = threading.Lock()
        self._queue_lock = threading.Lock()  # 排队队列的 append/remove/队首判断
        self._queue = []       # 排队中的 SSE 连接（Handler 实例，按序执行）
        self._jobs = []        # 最近完成的任务（内存，最多 20 条）
        self._running = None   # 当前正在跑的 Agent 实例（/api/stop 用）
        self._running_sid = ''   # 正在跑的会话 id（断流续看：刷新后告知前端“仍在运行”）
        self._running_owner = ''  # 发起该轮的浏览器标识（局域网多人，防止互相停/代确认）
        self._running_watch = None   # {deadline} 当前轮的看门狗（"再等 5 分钟"可延长）
        self._run_started = 0.0
        self._pending_confirm = None   # 当前等待用户回答的 ConfirmBox
        # 浏览器身份由服务端签名，不能信任前端自行写入的 wbclient cookie。
        # 密钥只驻留内存，重启后旧浏览器身份失效；运行任务本来也不会跨重启保留。
        self.client_cookie_key = secrets.token_bytes(32)
        # 审批档位（B4）：本次运行内用户批准过的命令前缀（内存态，不落盘，重启清空）
        self.session_allow = list((config.get('security', {}) or {}).get('session_allow') or [])
        self._current_sid = None
        self.access_token = self._init_token()

        # ── 关网页即退：页面登记表 + 空置倒计时 ────────────────────
        # 前端每个标签页打开时登记，关闭时用 sendBeacon 注销。集合空了再等
        # grace 秒才退，所以刷新页面、多标签、切到别的窗口都不会误杀。
        srv = config.get('server', {}) or {}
        self.auto_exit = bool(srv.get('auto_exit', True))
        try:
            self.auto_exit_grace_s = max(1.0, float(srv.get('auto_exit_grace_s', 10)))
        except (TypeError, ValueError):
            self.auto_exit_grace_s = 10.0
        self._pages = {}            # page_id -> 最后一次心跳时间
        self._presence = {}         # page_id -> presence 长连接数（>0 说明标签页还开着）
        self._pages_seen = False    # 出现过页面才启用，纯 API/CLI 用法不受影响
        self._pages_empty_at = 0.0
        self._exit_lock = threading.Lock()
        self._exiting = False
        self._httpd = None          # serve() 里回填

        log.info('工作台启动: root=%s model=%s', self.ws.root, m.get('name'))
        try:
            from agent import credentials as _cred
            if _cred.credentials_meta(self._credentials_path())['exists']:
                log.info('检测到加密凭证文件，设置页输口令解锁后生效')
                print('🔐 检测到加密凭证文件：打开设置页「安全与数据」输口令解锁')
        except Exception:
            pass

    # ── 模型/密钥 ────────────────────────────────────────────────
    @staticmethod
    def _decrypt_key(raw: str) -> str:
        raw = (raw or '').strip()
        if not raw.startswith('ENC:'):
            return raw
        try:
            from encrypt_key import decrypt_key
            return decrypt_key(raw)
        except Exception as e:
            log.error('API Key 解密失败（密钥文件丢失/换了机器？）: %s', e)
            print(f"⚠️  API Key 解密失败（{e}）。"
                  f"密文依赖 ~/.local_agent_v2.key，换机器后需重新加密。")
            return ''

    # ── MCP 环境变量：与 api_key 同一套 ENC: 机制 ─────────────────
    # 磁盘 config 里只存 ENC: 密文；拉起子进程 / 返回设置页时才在内存里解密。
    # 旧版明文 env 兼容：非 ENC: 值原样保留，下次在设置页保存时自动转密文。
    @staticmethod
    def _encrypt_mcp_env(env: dict) -> dict:
        """落盘前加密。已是 ENC: 的值原样保留（防重复加密）；加密失败抛错，
        调用方拒绝保存，绝不让明文密钥进 config.json。"""
        from encrypt_key import encrypt_key
        out = {}
        for k, v in (env or {}).items():
            s = str(v)
            out[k] = s if s.startswith('ENC:') else 'ENC:' + encrypt_key(s)
        return out

    @staticmethod
    def _decrypt_mcp_env(env: dict) -> dict:
        """内存态解密（供拉起子进程用）。解密失败的值跳过并记日志，
        不把密文当成密钥传给子进程。"""
        out = {}
        for k, v in (env or {}).items():
            s = str(v)
            if s.startswith('ENC:'):
                try:
                    from encrypt_key import decrypt_key
                    s = decrypt_key(s)
                except Exception as e:
                    log.error('MCP 环境变量 %s 解密失败，已跳过: %s', k, e)
                    continue
            out[k] = s
        return out

    def _servers_for_runtime(self, servers) -> list:
        """交给 manager.configure 的 server 列表：env 已解密的新副本。

        config 里存的是 ENC: 形态，manager 拿到密文会原样传给子进程当密钥，
        所以各 configure 调用点都要先过这一层；config 本身不动。
        已解锁的跨机凭证（mcp.<名>.env.<KEY>）覆盖 config 里的同名项：
        迁移后 config 里那项已被移除，运行时靠内存里的凭证值供给。
        """
        out = []
        for s in (servers or []):
            d = dict(s or {})
            env = self._decrypt_mcp_env(d.get('env') or {})
            prefix = 'mcp.%s.env.' % str(d.get('name') or '')
            for k, v in (getattr(self, '_credential_values', None)
                         or {}).items():
                if k.startswith(prefix):
                    env[k[len(prefix):]] = v
            if env:
                d['env'] = env
            out.append(d)
        return out

    def _make_llm(self, model: str = None) -> LLMClient:
        m = self.config.get('model', {}) or {}
        limits = self.config.get('limits', {}) or {}
        return LLMClient(
            m.get('base_url', ''), self._api_key_plain,
            # 会话级临时换模型（B9）：只覆盖模型名，base_url/key/超时沿用全局配置
            str(model or '').strip() or m.get('name', 'qwen'),
            timeout=float(limits.get('llm_timeout_s', 300) or 300),
            thinking=m.get('thinking', 'collapse'),
            max_tokens=int(m.get('max_tokens', 0) or 0))

    def _init_token(self) -> str:
        """局域网访问令牌：只写回环地址时为空（不需要认证）。"""
        srv = self.config.get('server', {}) or {}
        host = str(srv.get('host') or '127.0.0.1')
        if host in ('127.0.0.1', 'localhost', '::1'):
            return ''
        tok = str(srv.get('token') or '').strip()
        if tok:
            return tok
        p = self.ws.root / '.agent' / 'access_token'
        try:
            if p.is_file():
                tok = p.read_text(encoding='utf-8').strip()
            if not tok:
                tok = secrets.token_urlsafe(18)
                p.write_text(tok, encoding='utf-8')
        except OSError:
            tok = secrets.token_urlsafe(18)
        # 令牌只存内存 + .agent/access_token 文件，绝不写进 self.config：
        # _persist 会把 config 全量 dump 到 config.json，而 config.json 可能
        # 被提交进公开仓库，写进去等于公开令牌。固定令牌请直接写 access_token
        # 文件（本函数优先读它），或由用户自行写进 config（自行承担保管责任）。
        return tok

    @property
    def auth_required(self) -> bool:
        return bool(self.access_token)

    # ── 关网页即退 ──────────────────────────────────────────────
    # 页面登记表由前端维护：打开登记、关闭注销、每 5 秒心跳续期。
    # 集合空了才开始计时，所以「刷新」和「多标签」天然安全。

    def page_open(self, pid: str) -> int:
        if not pid:
            return len(self._pages)
        self._pages[pid] = time.time()
        self._pages_seen = True
        self._pages_empty_at = 0.0
        log.info('页面登记 %s（当前 %d 个）', pid, len(self._pages))
        return len(self._pages)

    def page_touch(self, pid: str) -> None:
        # upsert：心跳本身就是"页面活着"的证明。只更新已登记 pid 时，
        # 服务重启后旧标签的心跳全被丢弃，_pages_seen 永不置位，
        # 自动退出 silently 失效（服务再也不退）。
        if not pid:
            return
        if pid not in self._pages:
            self._pages_seen = True
        self._pages[pid] = time.time()
        self._pages_empty_at = 0.0

    def page_close(self, pid: str) -> int:
        if pid:
            self._pages.pop(pid, None)
            log.info('页面注销 %s（剩余 %d 个）', pid, len(self._pages))
        return len(self._pages)

    def page_presence_open(self, pid: str) -> None:
        # presence 长连接接通：标签页活着的直接证明，当成一次心跳。
        if not pid:
            return
        self._presence[pid] = self._presence.get(pid, 0) + 1
        self._pages[pid] = time.time()
        self._pages_seen = True
        self._pages_empty_at = 0.0

    def page_presence_close(self, pid: str) -> None:
        # presence 长连接断开：浏览器/标签页已关。直接从登记表里拿掉——
        # 还活着的页面 5 秒内会发心跳（page_touch）或重连 presence，
        # 10 秒宽限期兜底，不会误杀。
        if not pid:
            return
        n = self._presence.get(pid, 0) - 1
        if n <= 0:
            self._presence.pop(pid, None)
            self._pages.pop(pid, None)
            log.info('页面 presence 断开 %s（剩余 %d 个）', pid, len(self._pages))
        else:
            self._presence[pid] = n

    def start_exit_watchdog(self) -> None:
        if not self.auto_exit:
            log.info('自动退出已关闭（server.auto_exit=false），关网页后服务继续运行')
            return
        threading.Thread(target=self._exit_watchdog, name='auto-exit',
                         daemon=True).start()

    def _exit_watchdog(self) -> None:
        while True:
            time.sleep(0.5)
            if self._exiting or not self._pages_seen:
                continue
            now = time.time()
            # 浏览器崩溃/被强杀不会发 close，靠心跳超时把残留登记清掉。
            # 阈值给到 2 小时：Chrome 会冻结长时间不可见的标签，定时器跟着停，
            # 阈值定小了会把「最小化了一下午」的正常页面当成残留误杀。
            # 真死掉的页面清不掉也不致命，只是服务不会自动退出而已。
            for k, ts in list(self._pages.items()):
                if now - ts > 7200:
                    self._pages.pop(k, None)
                    log.info('页面 %s 心跳超时（2 小时），视为已关闭', k)
            if self._pages:
                self._pages_empty_at = 0.0
                continue
            if not self._pages_empty_at:
                self._pages_empty_at = now
                continue
            if now - self._pages_empty_at >= self.auto_exit_grace_s:
                self._shutdown_by_page()

    def _shutdown_by_page(self) -> None:
        """页面全关且宽限期已过：退出进程，双击启动的 cmd 窗口随之关闭。"""
        with self._exit_lock:
            if self._exiting:
                return
            self._exiting = True
        msg = ('所有页面已关闭，%d 秒内没有新连接，服务自动退出'
               % round(self.auto_exit_grace_s))
        log.info(msg)
        try:
            print('\n' + msg, flush=True)
        except Exception:
            pass
        # 正在跑的一轮先叫停，避免留下写了一半的文件
        try:
            ag = self._running
            if ag is not None:
                ag.request_stop()
                time.sleep(0.3)
        except Exception:
            pass
        try:
            import logging as _logging
            _logging.shutdown()
        except Exception:
            pass
        # 用 _exit 而不是 sys.exit：看门狗在守护线程里，正常退出流程
        # 会被 serve_forever 卡住，进程挂在那里窗口也关不掉。
        os._exit(0)

    def make_agent(self, ctx, send, model: str = None):
        """为一次请求创建独立的 Agent（含独立的确认/提问通道）。

        旧版全局单例 Agent + 全局 on_delta 回调，一旦 _busy 守卫失效就会串会话；
        现在每个请求一个实例，回调闭包各自绑定自己的 SSE 连接。
        """
        m = self.config.get('model', {}) or {}
        sec = self.config.get('security', {}) or {}
        rag_cfg = self.config.get('rag', {}) or {}
        limits = self.config.get('limits', {}) or {}
        box = ConfirmBox(send, self)
        llm = (self._make_llm(model) if str(model or '').strip() else self.llm)
        agent = Agent(
            self.ws, llm, self.memory,
            confirm_callback=box.confirm,
            rag=self.rag if rag_cfg.get('enabled', True) else None,
            rag_top_k=int(rag_cfg.get('top_k', 4) or 4),
            compress_threshold=int(limits.get('compress_threshold_chars', 0) or 0),
            allow_code_exec=bool(sec.get('allow_code_exec', True)),
            profile=str(sec.get('profile') or 'suggest'),
            auto_approve=sec.get('auto_approve') or {},
            session_allow=self.session_allow,
            role_text=self.agent_role, rules=self.agent_rules,
            honeytoken=bool(sec.get('honeytoken', True)),
            strong_model=bool((self.config.get('prompt', {}) or {})
                              .get('strong_model_mode', False)),
            ctx=ctx, vision=bool(m.get('vision', False)),
            context_window=int(m.get('context_window', 0) or 0),
            max_turns=int(limits.get('max_turns', 25) or 25))
        agent.on_ask = box.ask
        return agent, box

    def make_batch_agent(self, ctx):
        """批量作业专用 Agent（B8）：无人值守，不弹确认、不提问。

        - 写入按 auto_edit 档位自动放行（结果写进 outputs/<日期>/<作业名>/）；
        - 命令只走用户预先批准的前缀，其余一律拒绝（fail-closed）；
        - 提问（ask_user）直接返回空，避免无人应答卡 180 秒。
        """
        m = self.config.get('model', {}) or {}
        sec = self.config.get('security', {}) or {}
        rag_cfg = self.config.get('rag', {}) or {}
        limits = self.config.get('limits', {}) or {}
        return Agent(
            self.ws, self.llm, self.memory,
            confirm_callback=lambda label: False,
            rag=self.rag if rag_cfg.get('enabled', True) else None,
            rag_top_k=int(rag_cfg.get('top_k', 4) or 4),
            compress_threshold=int(limits.get('compress_threshold_chars', 0) or 0),
            allow_code_exec=bool(sec.get('allow_code_exec', True)),
            profile='auto_edit',
            auto_approve=sec.get('auto_approve') or {},
            session_allow=self.session_allow,
            role_text=self.agent_role, rules=self.agent_rules,
            honeytoken=bool(sec.get('honeytoken', True)),
            strong_model=bool((self.config.get('prompt', {}) or {})
                              .get('strong_model_mode', False)),
            ctx=ctx, vision=bool(m.get('vision', False)),
            context_window=int(m.get('context_window', 0) or 0),
            max_turns=int(limits.get('max_turns', 25) or 25))

    def maybe_extract_memory(self, sid, full) -> bool:
        """后台记忆提取的准入门（B6）：在同一个模型上多跑一次推理，离线单卡场景
        抢槽明显，所以必须可关、且只在值得时提：

        - 配置 memory.extract=false（设置→运行可关）
        - 短会话（< 6 条）不值得提
        - 已有提取在跑 / 批量作业进行中：不抢同一个推理槽
        """
        if not (self.config.get('memory') or {}).get('extract', True):
            return False
        if len(getattr(full, 'messages', None) or []) < 6:
            return False
        if self.memory.extracting() or self.batch.running():
            return False
        # idle_s：等用户空闲这么久再提取，避免刚回完就占槽挡下一句
        try:
            idle_s = float((self.config.get('memory') or {}).get('idle_s', 15))
        except (TypeError, ValueError):
            idle_s = 15.0
        return bool(self.memory.extract_summary(
            self.llm, sid, full.title, full.messages,
            delay_s=min(300.0, max(0.0, idle_s))))

    # ── 配置保存/热切换 ─────────────────────────────────────────
    def validate_settings_update(self, model: dict = None,
                                 limits: dict = None, rag: dict = None,
                                 security: dict = None,
                                 prompt: dict = None,
                                 memory: dict = None, mcp=None):
        """只校验本次提交的设置字段（不落盘、不改运行时状态）。

        设置保存与工作区热切换同单时必须先过这一关：校验不过直接
        报错、绝不切换，否则接口报保存失败、前端不刷新，用户以为
        还在旧工作区，实际已经切过去了。只验本次字段、不重验未
        触碰的旧字段：旧 config 里若有历史遗留的坏值，不该把人
        锁死在连切换/修复都做不了的状态（前端每次保存都全量提交，
        坏字段在表单里改好后自然会被验到）。抛 ValueError。
        """
        for name, sec in (('model', model), ('limits', limits),
                          ('rag', rag), ('security', security),
                          ('prompt', prompt), ('memory', memory)):
            if sec is not None and not isinstance(sec, dict):
                raise ValueError(f'配置 {name} 必须是对象')
        if mcp is not None and not isinstance(mcp, (list, tuple)):
            raise ValueError('配置 mcp 必须是列表')
        cand = {}
        if model is not None:
            if model.get('api_key') is not None and \
                    not isinstance(model.get('api_key'), str):
                raise ValueError('配置 model.api_key 必须是字符串')
            cand['model'] = {k: v for k, v in model.items()
                             if k != 'api_key'}
        if limits is not None:
            cand['limits'] = dict(limits)
            # validate_config 不覆盖这两项，但 save/_make_llm 会对
            # 它们做 float/int 转换，非数字必须在这里拦下。
            if 'llm_timeout_s' in limits:
                v = limits['llm_timeout_s']
                if isinstance(v, bool):
                    raise ValueError('配置 limits.llm_timeout_s 必须是数字')
                try:
                    num = float(v)
                except (TypeError, ValueError):
                    raise ValueError(
                        f'配置 limits.llm_timeout_s 必须是数字，收到 {v!r}')
                if num < 0:
                    raise ValueError('配置 limits.llm_timeout_s 不能为负')
            if 'max_turns' in limits:
                v = limits['max_turns']
                if isinstance(v, bool):
                    raise ValueError('配置 limits.max_turns 必须是数字')
                try:
                    num = int(v)
                except (TypeError, ValueError):
                    raise ValueError(
                        f'配置 limits.max_turns 必须是数字，收到 {v!r}')
                if num < 0:
                    raise ValueError('配置 limits.max_turns 不能为负')
        if rag is not None:
            cand['rag'] = dict(rag)
        if security is not None:
            sec = dict(security)
            if 'session_allow' in sec and not isinstance(
                    sec['session_allow'], (list, tuple)):
                raise ValueError('配置 security.session_allow 必须是列表')
            sec.pop('session_allow', None)
            if 'auto_approve' in sec and not isinstance(
                    sec['auto_approve'], dict):
                raise ValueError('配置 security.auto_approve 必须是对象')
            cand['security'] = sec
        if prompt is not None:
            rules = prompt.get('rules') or []
            if not isinstance(rules, (list, tuple)):
                raise ValueError('配置 prompt.rules 必须是列表')
            cand['prompt'] = {'role': str(prompt.get('role') or ''),
                              'rules': [str(r) for r in rules]}
        if memory is not None and 'extract' in memory:
            cand['memory'] = {'extract': bool(memory.get('extract', True))}
        from app import validate_config
        validate_config(cand)

    def save_config(self, model: dict = None, limits: dict = None, rag: dict = None,
                    security: dict = None, prompt: dict = None,
                    memory: dict = None):
        """保存配置到 config.json（api_key 自动加密），并热切换到新 LLM。

        关键约定：
        - 前端 api_key 留空 = **保持不变**（旧版会把空串写进去，直接抹掉用户 key）
        - 磁盘上 api_key 永远是 ENC: 密文，明文只存在 self._api_key_plain
        """
        if getattr(self, '_switching', False):
            raise ValueError('工作区切换中，请稍后再保存设置')
        # 落盘前先校验本次字段：非法值绝不写进 config（写进去要到
        # 下次启动 validate_config 才爆，报错离现场太远）。
        self.validate_settings_update(model=model, limits=limits, rag=rag,
                                      security=security, prompt=prompt,
                                      memory=memory)
        _snap = self._snapshot_config_state()
        try:
            if model is not None:
                m = self.config.setdefault('model', {})
                new_key = str(model.get('api_key') or '').strip()
                for k, v in model.items():
                    if k != 'api_key':
                        m[k] = v
                if new_key:                       # 留空表示不修改
                    if new_key.startswith('ENC:'):
                        m['api_key'] = new_key
                        self._api_key_plain = self._decrypt_key(new_key)
                    else:
                        try:
                            from encrypt_key import encrypt_key
                            enc_key = 'ENC:' + encrypt_key(new_key)
                        except Exception as e:
                            # 加密失败绝不退回明文落盘：直接拒绝本次保存，磁盘上
                            # 的旧密文保持不变（否则明文 key 会随 _persist 进 config.json）。
                            log.error('API Key 加密失败，已拒绝保存: %s', e)
                            raise ValueError('密钥加密失败（密钥文件不可写？），已拒绝保存，请检查后重试')
                        m['api_key'] = enc_key
                        self._api_key_plain = new_key
                        if self._credentials_unlocked:
                            # 加密文件里还是旧 key：标过期提醒重新迁移，
                            # 不留口令在内存里自动改写加密文件
                            self._credentials_stale = True
                self.llm = self._make_llm()
                log.info('模型配置已更新: %s @ %s（key=%s）',
                         m.get('name'), m.get('base_url'),
                         '已设置' if self._api_key_plain else '未设置')
            if prompt is not None:
                # 清洗后写回 config：空规则剔除、去首尾空格
                p = self.config.setdefault('prompt', {})
                role = str((prompt or {}).get('role') or '').strip()
                rules = [str(r).strip() for r in ((prompt or {}).get('rules') or [])
                         if str(r).strip()]
                p['role'] = role
                p['rules'] = rules
                self.agent_role = role
                self.agent_rules = rules
            if limits is not None:
                self.config.setdefault('limits', {}).update(limits)
                self.max_upload_mb = float(self.config['limits'].get('max_upload_mb', 50))
                self.chat_timeout_s = float(self.config['limits'].get('chat_timeout_s', 600))
                if 'llm_timeout_s' in (limits or {}):
                    # 模型超时改了要热切换 LLM 客户端，否则得重启才生效
                    self.llm = self._make_llm()
            if rag is not None:
                self.config.setdefault('rag', {}).update(rag)
            if memory is not None:
                # 记忆提取开关（B6）：离线单卡场景关掉可避免后台再占一次推理
                mm = self.config.setdefault('memory', {})
                mm['extract'] = bool(memory.get('extract', True))
            if security is not None:
                from agent.tools import PROFILES
                sec = dict(security or {})
                # session_allow 是内存态（本次运行批准的命令前缀），不落盘
                if 'session_allow' in sec:
                    self.session_allow = [str(x).strip().lower()
                                          for x in (sec.pop('session_allow') or [])
                                          if str(x).strip()][:50]
                if str(sec.get('profile') or 'suggest') not in PROFILES:
                    sec['profile'] = 'suggest'
                self.config.setdefault('security', {}).update(sec)
                log.info('安全配置已更新: profile=%s, auto_approve=%s, 已记住 %s 个命令前缀',
                         self.config['security'].get('profile'),
                         self.config['security'].get('auto_approve'), len(self.session_allow))
            self._persist()
        except Exception:
            self._restore_config_state(_snap)
            raise

    # ── 工作区热切换（免重启）────────────────────────────────────
    def _begin_activity(self) -> bool:
        with self._activity_lock:
            if self._switching:
                return False
            self._activity += 1
            return True

    def _end_activity(self):
        with self._activity_lock:
            self._activity = max(0, self._activity - 1)

    def _switch_blocker(self) -> str:
        """有任务在跑就拒绝切换（简单可测，不做任务迁移）。

        覆盖：交互对话（busy/排队/待确认）、批量作业（含排队待跑）、
        后台记忆提取、运行登记里的 running、依赖安装。
        """
        if self._busy or self._queue or self._running is not None:
            return '有对话任务正在运行，结束后再切换工作区'
        if self._pending_confirm is not None:
            return '有待确认的操作，处理完后再切换工作区'
        if self.batch.active():
            return '有批量作业正在运行或排队，结束后再切换工作区'
        if self.memory.extracting():
            return '后台记忆提取正在进行，稍后再切换工作区'
        if self.runs.running():
            return '有任务正在运行，结束后再切换工作区'
        if getattr(self, '_deps_installing', False):
            return '办公依赖安装中，结束后再切换工作区'
        if getattr(self, '_activity', 0):
            return '有任务正在运行，结束后再切换工作区'
        return ''

    def switch_workspace(self, new_root: str) -> dict:
        """热切换工作区：记忆/会话/RAG/批量/文件根干净交接，旧区数据不动。

        语义与重启一致：新工作区已有 .agent/config.json 就加载它
        （模型/提示词/安全等随之切换；host/port/访问令牌/自动退出是
        进程级设置，重启才变，切换结果里明说）；没有就把当前 config
        写过去。任一步失败保持旧工作区不变并抛 WorkspaceSwitchError，
        不静默降级。任务运行中直接拒绝（409）。
        """
        if not self._switch_lock.acquire(blocking=False):
            raise WorkspaceSwitchError('工作区切换已在进行中', 409)
        with self._activity_lock:
            if self._activity:
                self._switch_lock.release()
                raise WorkspaceSwitchError(
                    '有任务正在运行，结束后再切换工作区', 409)
            self._switching = True
        new_lock = None
        try:
            blocker = self._switch_blocker()
            if blocker:
                raise WorkspaceSwitchError(blocker, 409)
            raw = str(new_root or '').strip()
            if not raw:
                raise WorkspaceSwitchError('工作台路径为空')
            try:
                cand_root = Path(raw).expanduser().resolve()
            except Exception as e:
                raise WorkspaceSwitchError(f'工作台路径无效: {raw}（{e}）')
            if cand_root.is_file():
                raise WorkspaceSwitchError(f'工作台路径是文件不是目录: {cand_root}')
            old_root = Path(self.ws.root).resolve()
            if os.path.normcase(str(cand_root)) == os.path.normcase(str(old_root)):
                # 同目录：只把 config 里可能漂移的 root 同步回来
                if str((self.config.get('workspace') or {}).get('root') or '') \
                        != str(old_root):
                    self.config.setdefault('workspace', {})['root'] = str(old_root)
                    self._persist()
                return {'root': str(old_root), 'switched': False}

            # ── 准备阶段：新组件全建好、校验过，才动旧状态 ──
            try:
                new_ws = Workspace(str(cand_root),
                                   max_upload_mb=self.max_upload_mb)
                probe = cand_root / '.agent' / '.write_probe'
                probe.write_text('ok', encoding='utf-8')
                probe.unlink()
            except (ValueError, PermissionError, OSError) as e:
                raise WorkspaceSwitchError(f'工作台路径不可用: {e}')
            new_live = str(cand_root / '.agent' / 'config.json')
            if os.path.isfile(new_live):
                try:
                    with open(new_live, encoding='utf-8') as f:
                        new_config = json.load(f)
                    if not isinstance(new_config, dict):
                        raise ValueError('配置不是对象')
                    from app import validate_config
                    new_config = validate_config(new_config)
                except Exception as e:
                    raise WorkspaceSwitchError(
                        f'新工作区配置无法加载，已保持旧工作区: {e}')
            else:
                import copy as _copy
                new_config = _copy.deepcopy(self.config)
            new_config.setdefault('workspace', {})['root'] = str(cand_root)
            # 明文 key 在内存里转 ENC（与 __init__ 同口径）；加密失败
            # 直接拒绝切换，绝不把明文或空 key 写进新工作区 config。
            m = new_config.get('model', {}) or {}
            api_key_plain = self._decrypt_key(m.get('api_key') or '')
            if m.get('api_key') and not str(m['api_key']).startswith('ENC:'):
                try:
                    from encrypt_key import encrypt_key
                    m['api_key'] = 'ENC:' + encrypt_key(str(m['api_key']))
                except Exception as e:
                    raise WorkspaceSwitchError(
                        f'新工作区 API Key 加密失败，已保持旧工作区: {e}')
            try:
                from agent.rag import Rag
                new_rag = Rag(str(cand_root))
                new_memory = Memory(
                    str(cand_root / '.agent' / 'memory.db'),
                    semantic=bool((new_config.get('memory', {}) or {})
                                  .get('semantic_recall', False)))
                new_sessions = SessionManager(str(cand_root / '.agent'))
                from server.runs import RunRegistry
                new_runs = RunRegistry(
                    root=str(cand_root / '.agent' / 'runs'))
            except Exception as e:
                raise WorkspaceSwitchError(
                    f'新工作区初始化失败，已保持旧工作区: '
                    f'{type(e).__name__}: {e}')
            # 实例锁：serve 模式下先拿新区的锁（另一实例占着就拒绝），
            # 拿不到锁的降级口径与启动一致（_acquire 返回 None 继续）。
            if self._instance_lock_path:
                try:
                    new_lock = _acquire_instance_lock(
                        cand_root, self._bind_host or '127.0.0.1',
                        self._bind_port or 8080)
                except RuntimeError as e:
                    new_rag.close()
                    raise WorkspaceSwitchError(str(e), 409)

            # ── 提交阶段：换引用；落盘失败整体换回 ──
            old = {
                'ws': self.ws, 'rag': self.rag, 'memory': self.memory,
                'sessions': self.sessions, 'runs': self.runs,
                'config': self.config, 'config_path': self.config_path,
                'config_paths': list(self._config_paths),
                'api_key_plain': self._api_key_plain, 'llm': self.llm,
                'agent_role': self.agent_role,
                'agent_rules': list(self.agent_rules),
                'max_upload_mb': self.max_upload_mb,
                'chat_timeout_s': self.chat_timeout_s,
                'session_allow': list(self.session_allow),
                'credential_values': dict(self._credential_values),
                'credentials_unlocked': self._credentials_unlocked,
                'lock': self._instance_lock_path,
            }
            try:
                self.ws = new_ws
                self.rag = new_rag
                self.memory = new_memory
                self.sessions = new_sessions
                self.runs = new_runs
                self.config = new_config
                self.config_path = new_live
                self._config_paths = [new_live] + (
                    [self._explicit_config_path]
                    if self._explicit_config_path
                    and self._explicit_config_path != new_live else [])
                self._api_key_plain = api_key_plain
                self.llm = self._make_llm()
                pr = new_config.get('prompt', {}) or {}
                self.agent_role = str(pr.get('role') or '').strip()
                self.agent_rules = [str(r).strip()
                                    for r in (pr.get('rules') or [])
                                    if str(r).strip()]
                limits = new_config.get('limits', {}) or {}
                self.max_upload_mb = float(limits.get('max_upload_mb', 50))
                self.chat_timeout_s = float(limits.get('chat_timeout_s', 600))
                self.ws.max_upload_mb = self.max_upload_mb
                self.session_allow = list(
                    (new_config.get('security', {}) or {})
                    .get('session_allow') or [])
                self.batch.rebind(cand_root)
                logsetup.switch_file(cand_root)
                self._jobs = []
                self._current_sid = None
                self._credential_values = {}
                self._credentials_unlocked = False
                self._credentials_stale = False
                self._persist()
                if self.program_dir:
                    from server.storepath import write_pointer
                    write_pointer(self.program_dir, str(cand_root))
            except Exception as e:
                # 回滚：引用、批量台账、日志文件全换回旧区
                self.ws, self.rag = old['ws'], old['rag']
                self.memory, self.sessions = old['memory'], old['sessions']
                self.runs, self.config = old['runs'], old['config']
                self.config_path = old['config_path']
                self._config_paths = old['config_paths']
                self._api_key_plain = old['api_key_plain']
                self.llm = old['llm']
                self.agent_role = old['agent_role']
                self.agent_rules = old['agent_rules']
                self.max_upload_mb = old['max_upload_mb']
                self.chat_timeout_s = old['chat_timeout_s']
                self.session_allow = old['session_allow']
                self._credential_values = old['credential_values']
                self._credentials_unlocked = old['credentials_unlocked']
                try:
                    self.batch.rebind(old_root)
                except Exception:
                    log.exception('切换回滚时批量台账恢复失败')
                logsetup.switch_file(old_root)
                new_rag.close()
                if new_lock:
                    _release_instance_lock(new_lock)
                raise WorkspaceSwitchError(
                    f'工作区切换失败，已保持旧工作区: '
                    f'{type(e).__name__}: {e}')
            # 成功：释放旧锁、起新区锁心跳、关旧 RAG 连接
            if new_lock:
                self._instance_lock_path = new_lock
                threading.Thread(target=_lock_heartbeat_loop,
                                 args=(new_lock,), daemon=True,
                                 name='instance-lock-heartbeat').start()
                if old['lock']:
                    _release_instance_lock(old['lock'])
            try:
                old['rag'].close()
            except Exception:
                pass
            # MCP 按新区配置重连（失败只记日志，与启动同口径）
            try:
                from agent.mcp import manager as _mcp
                _mcp.configure(self._servers_for_runtime(
                    (new_config.get('mcp') or {}).get('servers') or []))
            except Exception as e:
                log.warning('切换工作区后 MCP 初始化失败: %s', e)
            log.info('工作区已热切换: %s -> %s', old_root, cand_root)
            return {'root': str(cand_root), 'switched': True,
                    'restart_notes': '监听地址/访问令牌/自动退出为进程级'
                                     '设置，重启后按新工作区配置生效'}
        finally:
            self._switching = False
            self._switch_lock.release()

    # ── 跨机加密凭证（口令绑定，见 agent/credentials.py）──────────
    def _credentials_path(self):
        cfg = self.config.get('credentials', {}) or {}
        raw = str(cfg.get('file') or '').strip()
        if raw:
            p = Path(raw).expanduser()
            return p if p.is_absolute() else (self.ws.root / p)
        return self.ws.root / '.agent' / 'credentials.enc.json'

    def credentials_status(self) -> dict:
        from agent import credentials as _cred
        meta = _cred.credentials_meta(self._credentials_path())
        meta.update({
            'unlocked': self._credentials_unlocked,
            'keys': sorted(self._credential_values) if
                    self._credentials_unlocked else [],
            'stale': self._credentials_stale,
            'cryptography_available': _cred.cryptography_available(),
            'config_has_key': bool(
                (self.config.get('model', {}) or {}).get('api_key')),
        })
        return meta

    def _apply_credential_values(self, values: dict):
        """解锁/迁移后把明文只放进内存并生效；绝不写回 config/日志。"""
        self._credential_values = dict(values)
        self._credentials_unlocked = True
        self._credentials_stale = False
        if values.get('model.api_key'):
            self._api_key_plain = values['model.api_key']
            self.llm = self._make_llm()
        try:
            from agent.mcp import manager as _mcp
            _mcp.configure(self._servers_for_runtime(
                (self.config.get('mcp') or {}).get('servers') or []))
        except Exception as e:
            log.warning('凭证生效后 MCP 重连失败: %s', e)

    def unlock_credentials(self, passphrase: str) -> dict:
        from agent import credentials as _cred
        values = _cred.load_credentials(self._credentials_path(),
                                        passphrase)
        self._apply_credential_values(values)
        log.info('加密凭证已解锁（%d 项）', len(values))
        return self.credentials_status()

    def lock_credentials(self) -> dict:
        had_key = bool(self._credential_values.get('model.api_key'))
        self._credential_values = {}
        self._credentials_unlocked = False
        if had_key and not (self.config.get('model', {}) or {}).get('api_key'):
            self._api_key_plain = ''
            self.llm = self._make_llm()
        try:
            from agent.mcp import manager as _mcp
            _mcp.configure(self._servers_for_runtime(
                (self.config.get('mcp') or {}).get('servers') or []))
        except Exception as e:
            log.warning('凭证锁定后 MCP 重连失败: %s', e)
        log.info('加密凭证已锁定')
        return self.credentials_status()

    def _collect_config_secrets(self) -> dict:
        """收集 config 里的明文凭据（内存解密，不落盘不记日志）。"""
        values = {}
        if self._api_key_plain:
            values['model.api_key'] = self._api_key_plain
        for srv in (self.config.get('mcp') or {}).get('servers') or []:
            name = str((srv or {}).get('name') or '')
            env = self._decrypt_mcp_env((srv or {}).get('env') or {})
            for k, v in env.items():
                if v:
                    values['mcp.%s.env.%s' % (name, k)] = v
        return values

    def migrate_credentials(self, passphrase: str) -> dict:
        """用户触发的一键迁移：config 凭据 -> 加密文件，验证可解密后
        才从 config 移除。任一步失败 config 原样保留、不自动删。

        加密文件已存在时口令必须能解开它（合并写入，同名覆盖）；
        不存在时以该口令新建。迁移后凭据保持解锁生效，config 里
        model.api_key 置空、MCP env 对应项移除（运行时靠内存值）。
        """
        from agent import credentials as _cred
        path = self._credentials_path()
        values = {}
        if path.is_file():
            values = _cred.load_credentials(path, passphrase)
        collected = self._collect_config_secrets()
        if not collected and not values:
            raise _cred.CredentialsError(
                'config 里没有可迁移的凭据（api_key 与 MCP 环境变量均为空）')
        values.update(collected)
        _cred.save_credentials(path, values, passphrase)
        # 验证：重新读盘解密，逐项对上才许动 config
        back = _cred.load_credentials(path, passphrase)
        if back != values:
            raise _cred.CredentialsError(
                '迁移验证失败（解密结果不一致），config 未改动')
        snap = self._snapshot_config_state()
        try:
            m = self.config.setdefault('model', {})
            if 'model.api_key' in collected:
                m['api_key'] = ''
            for srv in (self.config.get('mcp') or {}).get('servers') or []:
                name = str((srv or {}).get('name') or '')
                env = srv.get('env') or {}
                for k in list(env):
                    if 'mcp.%s.env.%s' % (name, k) in collected:
                        del env[k]
                srv['env'] = env
            self._persist()
        except Exception:
            self._restore_config_state(snap)
            raise
        self._apply_credential_values(values)
        log.info('凭据迁移完成（%d 项已入加密文件，config 已移除）',
                 len(collected))
        status = self.credentials_status()
        status['migrated_keys'] = sorted(collected)
        return status

    def save_mcp_server(self, srv: dict, original_name: str = None):
        """设置页增删改 MCP server：校验 -> 写 config -> 立即重连。

        original_name 非空表示编辑已有项（名字可改，改完旧项删掉）。
        """
        import re as _re
        srv = dict(srv or {})
        name = str(srv.get('name') or '').strip()
        if not name:
            raise ValueError('缺少服务名')
        if not _re.fullmatch(r'[A-Za-z0-9\u4e00-\u9fa5_.-]{1,40}', name) or '__' in name:
            raise ValueError('服务名只能用字母/数字/中文/下划线/点/短横线（1-40 字，不能含 __）')
        command = str(srv.get('command') or '').strip()
        if not command:
            raise ValueError('缺少启动命令（如 npx / python / node / 绝对路径）')
        if '\n' in command or '\r' in command:
            raise ValueError('启动命令不能换行')
        args = srv.get('args')
        if isinstance(args, str):
            args = _split_cmd_args(args)
        args = [str(a) for a in (args or [])]
        env = srv.get('env') or {}
        if isinstance(env, str):
            pairs = {}
            for line in env.splitlines():
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                k, _, v = line.partition('=')
                if k.strip():
                    pairs[k.strip()] = v.strip()
            env = pairs
        if not isinstance(env, dict):
            raise ValueError('环境变量格式不对（应为 KEY=VALUE 每行一条）')
        try:
            timeout = float(srv.get('timeout') or 20)
        except (TypeError, ValueError):
            raise ValueError('超时必须是数字（秒）')
        timeout = min(600.0, max(1.0, timeout))

        mcfg = self.config.setdefault('mcp', {})
        servers = [dict(x) for x in (mcfg.get('servers') or [])]
        old_name = str(original_name or '').strip()
        existing = {str(x.get('name') or '') for x in servers}
        if not old_name and name in existing:
            raise ValueError(f'同名 MCP 服务已存在：{name}（可在该项上点“编辑”）')
        if old_name and old_name != name and name in existing:
            raise ValueError(f'已存在同名 MCP 服务：{name}')
        old = next((x for x in servers
                    if str(x.get('name') or '') in (old_name, name)), {})
        # 脱敏占位符回传 = 不改：status_dict 只给前端占位符，保存时收到占
        # 位符就保留旧的 ENC: 密文；否则占位符会被当成真值加密存盘，覆盖
        # 掉原来的密钥。旧配置里没有该 key 时占位符按空处理（丢弃）。
        old_env = old.get('env') or {}
        if isinstance(old_env, dict):
            for k, v in list(env.items()):
                if v == _ENV_MASKED:
                    if k in old_env:
                        env[k] = old_env[k]
                    else:
                        del env[k]
        rec = {
            'name': name, 'command': command, 'args': args, 'env': env,
            'enabled': bool(srv.get('enabled', old.get('enabled', True))),
            'timeout': timeout,
        }
        servers = [x for x in servers
                   if str(x.get('name') or '') not in (old_name, name)]
        try:
            # 环境变量只存 ENC: 密文（与 api_key 同机制）；加密失败拒绝保存。
            rec['env'] = self._encrypt_mcp_env(env)
        except Exception as e:
            log.error('MCP 环境变量加密失败，已拒绝保存: %s', e)
            raise ValueError('MCP 密钥加密失败（密钥文件不可写？），已拒绝保存，请检查后重试')
        servers.append(rec)
        _old_servers = mcfg.get('servers')
        mcfg['servers'] = servers
        try:
            self._persist()
        except Exception:
            if _old_servers is None:
                mcfg.pop('servers', None)
            else:
                mcfg['servers'] = _old_servers
            raise
        from agent.mcp import manager
        manager.configure(self._servers_for_runtime(servers))
        log.info('MCP 配置已保存: %s -> %s %s', old_name or '(新增)', command,
                 ' '.join(args)[:120])
        return servers

    def delete_mcp_server(self, name: str) -> list:
        """删除一个 MCP server（同时停掉子进程）。"""
        name = str(name or '').strip()
        if not name:
            raise ValueError('缺少服务名')
        mcfg = self.config.setdefault('mcp', {})
        servers = [dict(x) for x in (mcfg.get('servers') or [])]
        keep = [x for x in servers if str(x.get('name') or '') != name]
        if len(keep) == len(servers):
            raise ValueError(f'没有找到 MCP 服务：{name}')
        _old_servers = mcfg.get('servers')
        mcfg['servers'] = keep
        try:
            self._persist()
        except Exception:
            if _old_servers is None:
                mcfg.pop('servers', None)
            else:
                mcfg['servers'] = _old_servers
            raise
        from agent.mcp import manager
        manager.configure(self._servers_for_runtime(keep))
        log.info('MCP 已删除: %s', name)
        return keep

    def set_mcp_enabled(self, toggles):
        """设置页开关 MCP server（B5）：只改 enabled 并按新配置重连。"""
        flag = {str(t.get('name')): bool(t.get('enabled', True))
                for t in (toggles or []) if isinstance(t, dict)}
        if not flag:
            return
        mcfg = self.config.setdefault('mcp', {})
        servers = [dict(s) for s in (mcfg.get('servers') or [])]
        for s in servers:
            nm = str(s.get('name') or '')
            if nm in flag:
                s['enabled'] = flag[nm]
        _old_servers = mcfg.get('servers')
        mcfg['servers'] = servers
        try:
            self._persist()
        except Exception:
            if _old_servers is None:
                mcfg.pop('servers', None)
            else:
                mcfg['servers'] = _old_servers
            raise
        from agent.mcp import manager
        manager.configure(self._servers_for_runtime(servers))
        log.info('MCP 配置已更新: %s',
                 ', '.join(f"{s.get('name')}={'开' if s.get('enabled', True) else '关'}"
                           for s in servers) or '（空）')

    def _snapshot_config_state(self):
        """保存失败回滚用：配置与派生运行时状态的快照。"""
        import copy as _copy
        return {
            'config': _copy.deepcopy(self.config),
            'llm': self.llm,
            'api_key_plain': self._api_key_plain,
            'agent_role': self.agent_role,
            'agent_rules': list(self.agent_rules),
            'max_upload_mb': self.max_upload_mb,
            'chat_timeout_s': self.chat_timeout_s,
            'session_allow': list(self.session_allow),
        }

    def _restore_config_state(self, snap):
        self.config = snap['config']
        self.llm = snap['llm']
        self._api_key_plain = snap['api_key_plain']
        self.agent_role = snap['agent_role']
        self.agent_rules = snap['agent_rules']
        self.max_upload_mb = snap['max_upload_mb']
        self.chat_timeout_s = snap['chat_timeout_s']
        self.session_allow = snap['session_allow']

    def _persist(self):
        """原子写配置。密钥在调用前已是 ENC 形态。不在日志里打印正文。

        写盘失败必须抛错：吞掉异常会让上层误报“已保存并生效”，
        内存与磁盘从此不一致（配置假保存）。

        多路径必须全有或全无：先把所有 tmp 写完再统一 replace；
        任一 replace 失败时把已 replace 的路径用旧内容写回，
        否则内存回滚后磁盘会一新一旧。mkstemp 残留一律清理。
        """
        paths = list(self._config_paths or [])
        if self.config_path and self.config_path not in paths:
            paths.append(self.config_path)
        if not paths:
            return
        import tempfile
        stored = json.loads(json.dumps(self.config))
        _root = str((stored.get('workspace') or {}).get('root') or '')
        if _root and getattr(self, 'program_dir', None):
            from server.storepath import portable_path
            stored.setdefault('workspace', {})['root'] = \
                portable_path(self.program_dir, _root)
        payload = json.dumps(stored, ensure_ascii=False, indent=2)
        # 先备份每路旧内容（不存在记 None，恢复时删除）；读失败直接
        # 中止，此时还没动过任何一路，不会留下半新半旧。
        backups = {}
        try:
            for p in paths:
                try:
                    with open(p, 'rb') as f:
                        backups[p] = f.read()
                except FileNotFoundError:
                    backups[p] = None
        except Exception as e:
            log.error('保存配置失败: %s', type(e).__name__)
            raise OSError(f'保存配置失败（未写入磁盘）: {type(e).__name__}') from e
        tmps = []  # [(tmp, dest)]，写 tmp 阶段失败也要靠它清理
        try:
            for p in paths:
                d = os.path.dirname(p) or '.'
                os.makedirs(d, exist_ok=True)
                fd, tmp = tempfile.mkstemp(dir=d, prefix='config.', suffix='.tmp')
                tmps.append((tmp, p))
                with os.fdopen(fd, 'w', encoding='utf-8') as f:
                    f.write(payload)
            replaced = []
            try:
                for tmp, p in tmps:
                    os.replace(tmp, p)
                    replaced.append(p)
            except Exception:
                # 把已换成新配置的路径逐个写回旧内容；恢复本身失败
                # 只记日志，不掩盖最初的失败原因。
                for p in replaced:
                    try:
                        old = backups.get(p)
                        if old is None:
                            try:
                                os.unlink(p)
                            except FileNotFoundError:
                                pass
                        else:
                            d = os.path.dirname(p) or '.'
                            fd, rtmp = tempfile.mkstemp(
                                dir=d, prefix='config.', suffix='.tmp')
                            try:
                                with os.fdopen(fd, 'wb') as f:
                                    f.write(old)
                                os.replace(rtmp, p)
                            finally:
                                try:
                                    os.unlink(rtmp)
                                except OSError:
                                    pass
                    except Exception:
                        log.error('保存配置失败后恢复旧配置也失败: %s', p)
                raise
        except Exception as e:
            log.error('保存配置失败: %s', type(e).__name__)
            raise OSError(f'保存配置失败（未写入磁盘）: {type(e).__name__}') from e
        finally:
            for tmp, _p in tmps:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def _redacted_config(self) -> dict:
        """配置快照（**脱敏**）：api_key / MCP 环境变量 / 访问令牌一律不外带。

        界面用的是 /api/settings（本身就脱敏）；接口留给排障脚本，但绝不能
        把密钥原样吐出来（之前任何能访问的人都能拿走 MCP 的 env 与密文 key）。
        """
        import copy as _copy
        cfg = _copy.deepcopy(self.config or {})
        m = cfg.get('model')
        if isinstance(m, dict):
            m['api_key'] = _ENV_MASKED if m.get('api_key') else ''
        srv = cfg.get('server')
        if isinstance(srv, dict):
            srv.pop('token', None)
        mcp = cfg.get('mcp')
        if isinstance(mcp, dict):
            for s in (mcp.get('servers') or []):
                if isinstance(s, dict) and s.get('env'):
                    s['env'] = {k: _ENV_MASKED for k in s['env']}
        sec = cfg.get('security')
        if isinstance(sec, dict) and 'session_allow' in sec:
            sec['session_allow'] = len(sec.get('session_allow') or [])
        return cfg

    # ── 危险命令确认 / 向用户提问（agent 线程调用，推帧 + 等用户）───
    # 局域网多人共用时：只有发起该轮的人能回答/停止（owner = 浏览器标识）
    def submit_confirm(self, approved: bool, owner: str = None) -> str:
        """返回 'ok'（已生效）/ 'stale'（已超时或不属于当前轮）/ 'forbidden'（不是发起人）。"""
        box = self._pending_confirm
        if box is None:
            return 'stale'
        if not box.owner or not owner or box.owner != owner:
            log.warning('忽略非发起人的确认应答：owner=%s 请求方=%s', box.owner or '(缺失)', owner or '(缺失)')
            return 'forbidden'
        box.resolve(approved=approved)
        return 'ok'

    def submit_answer(self, text: str, owner: str = None) -> str:
        box = self._pending_confirm
        if box is None:
            return 'stale'
        if not box.owner or not owner or box.owner != owner:
            log.warning('忽略非发起人的提问应答：owner=%s 请求方=%s', box.owner or '(缺失)', owner or '(缺失)')
            return 'forbidden'
        box.resolve(answer=text)
        return 'ok'

    # ── 状态 ─────────────────────────────────────────────────────
    @property
    def busy(self):
        return self._busy

    # ── 会话操作 ─────────────────────────────────────────────────
    def _auto_title(self, message: str) -> str:
        t = ' '.join((message or '').split())
        return t[:20] or '新会话'

    # ── 常用 prompt 模板（工作台 .agent/templates.json，离线本地存储）──
    def _templates_path(self):
        return self.ws.root / '.agent' / 'templates.json'

    def load_templates(self):
        try:
            with open(self._templates_path(), 'r', encoding='utf-8') as f:
                data = json.load(f)
            return [t for t in data.get('templates', []) if isinstance(t, dict)]
        except (OSError, ValueError):
            return []

    def save_templates(self, templates: list):
        p = self._templates_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        clean = []
        for t in templates:
            if not isinstance(t, dict):
                continue
            name = str(t.get('name') or '').strip()[:60]
            content = str(t.get('content') or '').strip()
            if name and content:
                clean.append({"name": name, "content": content})
        import tempfile
        fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix='templates.', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump({"templates": clean}, f, ensure_ascii=False, indent=2)
            os.replace(tmp, p)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # ── 产物元信息 ───────────────────────────────────────────────
    def _artifact_metas(self, rels):
        out = []
        for r in rels:
            m = self.ws.artifact_meta(r)
            if m:
                out.append(m)
            else:
                # 文件确实找不到（被删除/移出工作台）：仍列出并标记 missing，
                # 前端显示「文件已移动」而不是静默消失（用户之前反馈"刷新后变空"）
                name = os.path.basename(str(r).replace('\\', '/'))
                out.append({"rel": r, "name": name, "ext": '', "size": 0,
                            "missing": True})
        return out


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'AgentWorkbench/1.0'

    def setup(self):
        super().setup()
        # 慢客户端（半开连接）无限占 handler 线程：120 秒 socket 超时兜底。
        # SSE 长流不受影响——写超时只会让 send() 吞错，随后 _client_alive
        # 发现断开、退出等待；_client_alive 探测时会暂存并还原本超时。
        try:
            self.connection.settimeout(120)
        except Exception:
            pass

    # ── 辅助 ─────────────────────────────────────────────────────
    @property
    def app(self) -> AgentServer:
        return self.server.agent_server

    def _json(self, obj, code=200, extra_headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _err(self, code, msg):
        self._json({"error": msg}, code)

    def _read_body(self, limit=5 * 1024 * 1024):
        length = int(self.headers.get('Content-Length') or 0)
        if length > limit:
            raise ValueError('body too large')
        return self.rfile.read(length)

    def _read_json_body(self, limit=5 * 1024 * 1024):
        """读请求体并解析为 dict：空体返回 {}，非法 JSON 照旧抛错。"""
        raw = self._read_body(limit=limit)
        return json.loads(raw or b'{}')

    def _is_loopback(self) -> bool:
        """请求是否来自本机（127.0.0.1）。

        局域网访问时“在文件管理器里打开 / 用系统程序打开”实际是在**服务器那台
        机器**上弹窗，远程用户看不到，也不该让远程会话去启动主机程序。
        """
        try:
            host = (self.client_address or ('', ))[0]
        except Exception:
            return False
        return str(host) in ('127.0.0.1', '::1', 'localhost', '::ffff:127.0.0.1')

    def _client_id(self) -> str:
        """读取服务端签名的浏览器标识；拒绝客户端自行伪造/改写的普通 cookie。"""
        ck = self.headers.get('Cookie') or ''
        for part in ck.split(';'):
            k, _, value = part.strip().partition('=')
            if k != 'wbclient':
                continue
            client_id, dot, signature = value.partition('.')
            if dot and re.fullmatch(r'[A-Za-z0-9_-]{16,64}', client_id):
                expected = hmac.new(self.app.client_cookie_key, client_id.encode('ascii'),
                                    'sha256').hexdigest()
                if hmac.compare_digest(signature, expected):
                    return client_id
            break
        # 第一次授权请求即使是 POST，也使用本次响应要签发的身份；
        # 但它绝不会与已有任务 owner 匹配，因此不能代替他人操作。
        return getattr(self, '_issued_client_id', '')

    def _issue_client_cookie(self):
        """首次访问时发放 HttpOnly 的签名身份 cookie，避免由浏览器脚本自报身份。"""
        if self._client_id():
            return
        client_id = secrets.token_urlsafe(24)
        signature = hmac.new(self.app.client_cookie_key, client_id.encode('ascii'),
                             'sha256').hexdigest()
        self._issued_client_id = client_id
        self._pending_client_cookie = f'{client_id}.{signature}'

    def _client_alive(self) -> bool:
        """探测客户端连接是否还活着（浏览器关页/断网时快速退出等待，不占线程）。

        非阻塞 recv + MSG_PEEK：有数据/无数据都视为活着，只有连接已关闭才返回 False。
        探测期间的超时设置用完还原：Handler.setup() 给连接设了 120 秒超时，
        旧版 setblocking(True) 会把它清掉（变回永不超时）。
        """
        try:
            import socket
            old_timeout = self.connection.gettimeout()
            self.connection.settimeout(0)
            try:
                got = self.connection.recv(1, socket.MSG_PEEK)
                # 空字节 = 对端已关闭（FIN），必须视为断开——否则排队任务会挂满超时
                return bool(got)
            except BlockingIOError:
                return True
            except OSError:
                return False
            finally:
                # 还原探测前的超时（而不是 setblocking(True) 清掉它）
                self.connection.settimeout(old_timeout)
        except Exception:
            return True

    # ── 局域网访问令牌 ───────────────────────────────────────────
    def end_headers(self):
        """统一安全响应头与访问令牌/浏览器身份 cookie。"""
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'no-referrer')
        tok = getattr(self, '_pending_cookie', None)
        if tok:
            self._pending_cookie = None
            self.send_header('Set-Cookie',
                             f'wbtoken={tok}; Path=/; HttpOnly; SameSite=Lax; '
                             f'Max-Age=2592000')
        client = getattr(self, '_pending_client_cookie', None)
        if client:
            self._pending_client_cookie = None
            self.send_header('Set-Cookie',
                             f'wbclient={client}; Path=/; HttpOnly; SameSite=Lax; '
                             f'Max-Age=2592000')
        super().end_headers()

    def _auth_ok(self) -> bool:
        """校验访问令牌：Authorization: Bearer / ?t= / cookie 三选一。

        只监听回环地址时 access_token 为空，直接放行（本地单机无认证负担）。
        同时记下认证方式（self._auth_via）：写请求的 CSRF 判定要区分
        cookie（浏览器自动带，需严格同源）与 Bearer/?t=（调用方显式给，
        不受跨站影响），见 _mutation_allowed。
        """
        app = self.app
        tok = app.access_token
        self._auth_via = ''
        if not tok:
            self._auth_via = 'none'
            self._issue_client_cookie()
            return True
        h = self.headers.get('Authorization') or ''
        if h.startswith('Bearer ') and secrets.compare_digest(h[7:].strip(), tok):
            self._auth_via = 'bearer'
            self._issue_client_cookie()
            return True
        qs = parse_qs(urlparse(self.path).query)
        q = (qs.get('t') or [''])[0]
        if q and secrets.compare_digest(q, tok):
            # 首次带 ?t= 访问：种 cookie，之后地址栏不再暴露令牌
            self._auth_via = 'query'
            self._pending_cookie = tok
            self._issue_client_cookie()
            return True
        ck = self.headers.get('Cookie') or ''
        for part in ck.split(';'):
            k, _, v = part.strip().partition('=')
            if k == 'wbtoken' and secrets.compare_digest(v.strip(), tok):
                self._auth_via = 'cookie'
                self._issue_client_cookie()
                return True
        return False

    def _same_origin_request(self, require_header: bool = False) -> bool:
        """验证浏览器写请求的来源。

        无来源头时默认放行（本机脚本/CLI 兼容）；require_header=True 时
        无来源头也拒绝——cookie 认证的写请求必须能证明来源，否则
        no-referrer 的恶意页面仅凭自动带的 cookie 就能跨站改配置。
        """
        source = self.headers.get('Origin') or self.headers.get('Referer')
        if not source:
            return not require_header
        try:
            parsed = urlparse(source)
            host = (self.headers.get('Host') or '').lower()
            return parsed.scheme in ('http', 'https') and parsed.netloc.lower() == host
        except Exception:
            return False

    def _mutation_allowed(self) -> bool:
        """写请求是否放行（CSRF 门禁）。

        - 回环无令牌模式：本机单用户，沿用现有行为。
        - Bearer / ?t= 认证：调用方显式给令牌，浏览器不会自动带，
          不受跨站影响，直接放行（CLI/脚本走 ?t= 不受影响）。
        - cookie 认证：必须严格同源（来源头齐全且匹配），无来源头拒绝。
        """
        if not self.app.access_token:
            return True
        if getattr(self, '_auth_via', '') in ('bearer', 'query'):
            return True
        return self._same_origin_request(require_header=True)

    def _auth_fail(self):
        """未认证：页面请求给登录页，API 请求给 401 JSON。"""
        path = urlparse(self.path).path
        if path.startswith('/api/'):
            return self._json({"error": '需要访问令牌', "auth_required": True}, 401)
        body = _LOGIN_HTML.encode('utf-8')
        self.send_response(401)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


    _POST_ROUTES = {
        '/api/chat': '_post_api_chat',
        '/api/session/new': '_post_api_session_new',
        '/api/session/rename': '_post_api_session_rename',
        '/api/session/delete': '_post_api_session_delete',
        '/api/session/pin': '_post_api_session_pin',
        '/api/session/regenerate': '_post_api_session_regenerate',
        '/api/session/fork': '_post_api_session_fork',
        '/api/session/truncate': '_post_api_session_truncate',
        '/api/note': '_post_api_note',
        '/api/upload': '_post_api_upload',
        '/api/attachment/delete': '_post_api_attachment_delete',
        '/api/page/open': '_post_api_page_open',
        '/api/page/close': '_post_api_page_close',
        '/api/page/alive': '_post_api_page_alive',
        '/api/stop': '_post_api_stop',
        '/api/extend': '_post_api_extend',
        '/api/confirm': '_post_api_confirm',
        '/api/answer': '_post_api_answer',
        '/api/artifact/restore': '_post_api_artifact_restore',
        '/api/batch': '_post_api_batch',
        '/api/batch/control': '_post_api_batch_control',
        '/api/undo': '_post_api_undo',
        '/api/workspace/delete': '_post_api_workspace_delete',
        '/api/ui': '_post_api_ui',
        '/api/settings': '_post_api_settings',
        '/api/deps/install': '_post_api_deps_install',
        '/api/credentials/unlock': '_post_api_credentials_unlock',
        '/api/credentials/lock': '_post_api_credentials_lock',
        '/api/credentials/migrate': '_post_api_credentials_migrate',
        '/api/mcp/reload': '_post_api_mcp_reload',
        '/api/mcp/resource': '_post_api_mcp_resource',
        '/api/mcp/save': '_post_api_mcp_save',
        '/api/mcp/delete': '_post_api_mcp_delete',
        '/api/compact': '_post_api_compact',
        '/api/mcp/prompt': '_post_api_mcp_prompt',
        '/api/project': '_post_api_project',
        '/api/templates': '_post_api_templates',
        '/api/test_llm': '_post_api_test_llm',
        '/api/rag/index': '_post_api_rag_index',
        '/api/memory/delete': '_post_api_memory_delete',
        '/api/memory/update': '_post_api_memory_update',
        '/api/memory/important': '_post_api_memory_important',
        '/api/memory/tags': '_post_api_memory_tags',
        '/api/memory/add': '_post_api_memory_add',
        '/api/memory/pref': '_post_api_memory_pref',
    }

    _GET_ROUTES = {
        '/api/sessions': '_get_api_sessions',
        '/api/session': '_get_api_session',
        '/api/file': '_get_api_file',
        '/api/preview': '_get_api_preview',
        '/api/artifact/versions': '_get_api_artifact_versions',
        '/api/artifact/version': '_get_api_artifact_version',
        '/api/artifact/diff': '_get_api_artifact_diff',
        '/api/open-folder': '_get_api_open_folder',
        '/api/open-file': '_get_api_open_folder',
        '/api/workspace/tree': '_get_api_workspace_tree',
        '/api/memory': '_get_api_memory',
        '/api/health': '_get_api_health',
        '/api/page/presence': '_get_api_page_presence',
        '/api/model/status': '_get_api_model_status',
        '/api/config': '_get_api_config',
        '/api/settings': '_get_api_settings',
        '/api/deps': '_get_api_deps',
        '/api/credentials': '_get_api_credentials',
        '/api/ui': '_get_api_ui',
        '/api/rag/index': '_get_api_rag_index',
        '/api/rag/search': '_get_api_rag_search',
        '/api/tree': '_get_api_tree',
        '/api/search': '_get_api_search',
        '/api/run': '_get_api_run',
        '/api/jobs': '_get_api_jobs',
        '/api/batch': '_get_api_batch',
        '/api/batch/csv': '_get_api_batch_csv',
        '/api/logs': '_get_api_logs',
        '/api/rag/stats': '_get_api_rag_stats',
        '/api/undo/list': '_get_api_undo_list',
        '/api/turn/diff': '_get_api_turn_diff',
        '/api/project': '_get_api_project',
        '/api/templates': '_get_api_templates',
        '/api/export_session': '_get_api_export_session',
        '/api/export_artifacts': '_get_api_export_artifacts',
        '/api/backup': '_get_api_backup',
    }

    # ── GET ──────────────────────────────────────────────────────
    def do_GET(self):
        u = urlparse(self.path)
        path = u.path
        qs = parse_qs(u.query)
        # /api/health 免认证：局域网内探活/排查用，不泄露任何数据
        authed = path == '/api/health' or self._auth_ok()
        if not authed:
            return self._auth_fail()
        # 成功使用 ?t= 登录后马上移除地址栏令牌，避免浏览历史/复制链接泄漏。
        if path in ('/', '/index.html') and (qs.get('t') or [''])[0]:
            self.send_response(303)
            self.send_header('Location', '/')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        try:
            if path == '/' or path == '/index.html':
                return self._static('index.html')
            if path == '/app.css':
                return self._static('app.css')
            if path.startswith('/js/'):
                # 拆分后的前端脚本（web/js/*.js，顺序加载，见 index.html）：
                # 与 /vendor/ 同口径走 _static，越界校验与 no-cache 都在里面。
                return self._static(path.lstrip('/'))
            handler = self._GET_ROUTES.get(path)
            if handler is not None:
                return getattr(self, handler)(qs, path)
            if path.startswith('/vendor/'):
                return self._static(path.lstrip('/'))
            if path == '/favicon.ico':
                return self._err(404, 'not found')
            return self._err(404, 'not found')
        except Exception as e:
            self._err(500, f'{type(e).__name__}: {e}')

    # ── GET 路由方法（各 /api/* 分支）───────────────────────
    def _get_api_sessions(self, qs, path):
        return self._json({"sessions": self.app.sessions.list_all()})

    def _get_api_session(self, qs, path):
        sid = (qs.get('id') or [''])[0]
        try:
            s = self.app.sessions.load(sid)
        except (ValueError, FileNotFoundError):
            return self._err(404, '会话不存在')
        return self._json({"session": {
            "id": s.id, "title": s.title, "created_at": s.created_at,
            "messages": s.messages,
            "compact": s.compact,
            "artifacts": self.app._artifact_metas(s.artifacts)}})

    def _get_api_file(self, qs, path):
        rel = (qs.get('path') or [''])[0]
        return self._serve_file(rel)

    def _get_api_preview(self, qs, path):
        # 站内预览：产物点开不再直接下载/新开页（U6）
        rel = (qs.get('path') or [''])[0]
        return self._preview(rel)

    def _get_api_artifact_versions(self, qs, path):
        rel = (qs.get('path') or [''])[0]
        return self._json({"versions": self.app.ws.list_versions(rel)})

    def _get_api_artifact_version(self, qs, path):
        # 历史版本原始文件（预览/下载）
        rel = (qs.get('path') or [''])[0]
        ts = (qs.get('ts') or [''])[0]
        try:
            p = self.app.ws.version_path(rel, ts)
        except PermissionError as e:
            return self._err(400, str(e))
        except FileNotFoundError as e:
            return self._err(404, str(e))
        return self._send_file(p)

    def _get_api_artifact_diff(self, qs, path):
        # 历史版本与当前的逐行 diff（产物版本对比视图）
        rel = (qs.get('path') or [''])[0]
        ts = (qs.get('ts') or [''])[0]
        if not rel or not ts:
            return self._err(400, '缺少 path / ts')
        try:
            return self._json(self.app.ws.version_diff(rel, ts))
        except PermissionError as e:
            return self._err(400, str(e))
        except FileNotFoundError as e:
            return self._err(404, str(e))

    def _get_api_open_folder(self, qs, path):
        rel = (qs.get('path') or [''])[0]
        return self._open_folder(rel)

    def _get_api_workspace_tree(self, qs, path):
        return self._json({"root": str(self.app.ws.root),
                           "tree": self._workspace_tree()})

    def _get_api_memory(self, qs, path):
        return self._json({"facts": self.app.memory.all_facts(),
                           "prefs": self.app.memory.get_prefs()})

    def _get_api_health(self, qs, path):
        authed = self._auth_ok()
        base = {
            "ok": True,
            "busy": self.app.busy,
            "auth_required": self.app.auth_required,
            "authed": bool(authed),
            "is_loopback": self._is_loopback(),
            "uptime_s": round(time.time() - self.app._start_ts, 1),
            "auto_exit": self.app.auto_exit,
            "auto_exit_grace_s": self.app.auto_exit_grace_s,
            "pages": len(self.app._pages),
        }
        # 免认证探活：只给"活着/忙不忙"，不泄露工作目录与模型地址
        # CORS 只放 /api/health：file:// 兜底页的探活 fetch 来自 origin null，
        # 没有这个头会被浏览器拦下，自动跳回 http://127.0.0.1:8080 永远走不通。
        # 值用 'null' 而不用 '*'：默认配置无 access_token，走完整 health 分支，
        # 响应里有工作目录绝对路径和模型配置，'*' 会让任意网站跨域读走；
        # 探活只看 r.ok 不读 body，'null' 恰好只放行 file:// 页。
        # 其他接口一律不加，避免任意网页跨域读会话/文件。
        if self.app.auth_required and not authed:
            return self._json(base, extra_headers={'Access-Control-Allow-Origin': 'null'})
        from agent.tools import detect_optional_deps
        # health 只探活：不调 rag.stats()（它会全树遍历 inputs/notes
        # 算 pending，而 stats() 从不返回 'ok' 键，这行旧代码恒为
        # True，纯浪费。RAG 统计只在设置页 /api/rag/stats 按需算）
        rag_ok = True
        m = self.app.config.get('model', {}) or {}
        # 免认证接口：绝不能把 api_key（哪怕是 ENC 密文）带出去
        safe_model = {k: v for k, v in m.items() if k != 'api_key'}
        base.update({
            "model": safe_model,
            "context_window": int(m.get('context_window', 0) or 0),
            "workspace": str(self.app.ws.root),
            "deps": detect_optional_deps(),
            "rag_ok": rag_ok,
        })
        return self._json(base, extra_headers={'Access-Control-Allow-Origin': 'null'})

    def _get_api_model_status(self, qs, path):
        """首屏模型连通提示（09-boot.js 的 /api/model/status）：轻量探活。
        只 GET {base_url}/models（OpenAI 兼容的列表接口），2 秒超时；
        不发聊天请求、不带 api_key、不把 key 写进响应。base_url 取自
        服务端自己的配置（聊天本来就要连它），不是请求体，不用再过
        _check_probe_url 那套 SSRF 校验。"""
        m = self.app.config.get('model', {}) or {}
        base_url = (m.get('base_url') or '').rstrip('/')
        name = m.get('name') or ''
        if not base_url:
            return self._json({'reachable': False, 'model': name, 'base_url': '',
                               'error': '地址未配置'})
        try:
            u = urlparse(base_url)
            if u.scheme not in ('http', 'https') or not u.hostname:
                raise ValueError('base_url 无效')
            try:
                port = u.port
            except ValueError:
                # 端口越界/非数字：urlparse 访问 .port 时直接抛
                return self._json({'reachable': False, 'model': name,
                                   'base_url': base_url, 'error': 'base_url 端口无效'})
            if port is not None and not 1 <= port <= 65535:
                # :0 不能静默回落到 80/443，那是另一个服务
                return self._json({'reachable': False, 'model': name,
                                   'base_url': base_url, 'error': 'base_url 端口无效'})
            port = port or (443 if u.scheme == 'https' else 80)
            conn_cls = (http.client.HTTPSConnection if u.scheme == 'https'
                        else http.client.HTTPConnection)
            conn = conn_cls(u.hostname, port, timeout=2)
            try:
                conn.request('GET', (u.path or '') + '/models')
                r = conn.getresponse()
                r.read(64 * 1024)  # 只要状态码，body 读个上限就够，不全量缓冲
                ok = 200 <= r.status < 300
                status = r.status
            finally:
                conn.close()
        except Exception as e:
            return self._json({'reachable': False, 'model': name, 'base_url': base_url,
                               'error': '%s: %s' % (type(e).__name__, e)})
        if not ok:
            return self._json({'reachable': False, 'model': name, 'base_url': base_url,
                               'error': 'HTTP %d' % status})
        return self._json({'reachable': True, 'model': name, 'base_url': base_url})

    def _get_api_config(self, qs, path):
        return self._json(self.app._redacted_config())

    def _get_api_settings(self, qs, path):
        return self._json(self._settings())

    def _get_api_deps(self, qs, path):
        # 办公依赖检测 + 将执行的安装命令（触发前先给用户看，见设置页）
        from agent import deps as _deps
        return self._json(_deps.install_plan(self.app._deps_program_dir))

    def _get_api_credentials(self, qs, path):
        # 只回状态与键名，绝不回明文值
        return self._json(self.app.credentials_status())

    def _get_api_ui(self, qs, path):
        from server.storepath import load_ui
        return self._json(load_ui(str(self.app.ws.root)))

    def _get_api_rag_index(self, qs, path):
        # GET 但有副作用（重建索引）：走写请求的 CSRF 门禁，
        # 否则任意网页一次顶级导航就能凭 cookie 触发。
        if not self._mutation_allowed():
            return self._err(403, '跨站请求已拒绝')
        return self._json(self.app.rag.refresh())

    def _get_api_rag_search(self, qs, path):
        q = (qs.get('q') or [''])[0]
        return self._json({"results": self.app.rag.search(q, 5)})

    def _get_api_tree(self, qs, path):
        return self._json(self._dir_listing(qs))

    def _get_api_search(self, qs, path):
        q = (qs.get('q') or [''])[0]
        return self._json({"results": self.app.sessions.search(q)})

    def _get_api_run(self, qs, path):
        rid = (qs.get('id') or [''])[0]
        sid = (qs.get('sid') or [''])[0]
        req = (qs.get('req') or [''])[0]
        run = None
        if rid:
            run = self.app.runs.by_id(rid)
        elif req:
            run = self.app.runs.for_request(req)
        elif sid:
            run = self.app.runs.for_session(sid)
        return self._json({'run': None if run is None else run.snapshot(0)})

    def _get_api_jobs(self, qs, path):
        cid = self._client_id()
        title = ''
        if self.app._running_sid:
            try:
                title = self.app.sessions.title(self.app._running_sid)
            except Exception:
                title = ''
        payload = {"jobs": self.app._jobs, "queue": len(self.app._queue),
                   "running": bool(self.app._running),
                   "running_sid": self.app._running_sid or '',
                   "running_title": title,
                   "running_owner_is_me": bool(
                       self.app._running_owner and cid
                       and self.app._running_owner == cid),
                   "started_at": self.app._run_started}
        # 跨会话汇总（工作台任务中心用）：运行记录 + 批量作业 + 每会话最新批量进度。
        # 任一汇总失败都不能拖垮原有字段（断流续看依赖 running/running_sid）。
        try:
            payload["runs"] = self.app.runs.recent()
        except Exception:
            payload["runs"] = []
        try:
            batch = self.app.batch.list()
        except Exception:
            batch = []
        payload["batch"] = [{
            "id": j.get("id", ""), "name": j.get("name", ""),
            "status": j.get("status", ""), "counts": j.get("counts") or {},
            "total": j.get("total") or 0, "created_at": j.get("created_at", ""),
            "done_at": j.get("done_at", ""), "sid": j.get("sid") or "",
            "output_dir": j.get("output_dir", ""),
        } for j in batch]
        by_session = {}
        for j in payload["batch"]:  # list() 已按 created_at 倒序，首个即最新
            if j["sid"] and j["sid"] not in by_session:
                by_session[j["sid"]] = j
        payload["by_session"] = by_session
        return self._json(payload)

    def _get_api_batch(self, qs, path):
        # 批量作业（B8）：带 id 返回单个台账（含逐项状态），否则返回列表
        jid = (qs.get('id') or [''])[0]
        if jid:
            try:
                return self._json({"job": self.app.batch.get(jid)})
            except PermissionError as e:
                return self._err(400, str(e))
            except FileNotFoundError as e:
                return self._err(404, str(e))
        return self._json({"jobs": self.app.batch.list(),
                           "running": self.app.batch._cur is not None})

    def _get_api_batch_csv(self, qs, path):
        jid = (qs.get('id') or [''])[0]
        try:
            txt = self.app.batch.to_csv(jid)
        except PermissionError as e:
            return self._err(400, str(e))
        except FileNotFoundError as e:
            return self._err(404, str(e))
        data = ('\ufeff' + txt).encode('utf-8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/csv; charset=utf-8')
        self.send_header(
            'Content-Disposition',
            f'attachment; filename="batch-{jid}.csv"')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        return None

    def _get_api_logs(self, qs, path):
        n = 300
        try:
            n = max(20, min(2000, int((qs.get('n') or ['300'])[0])))
        except ValueError:
            pass
        return self._json({"path": str(logsetup.path(self.app.ws.root)),
                           "lines": logsetup.tail(self.app.ws.root, n)})

    def _get_api_rag_stats(self, qs, path):
        return self._json(self.app.rag.stats())

    def _get_api_undo_list(self, qs, path):
        sid = (qs.get('id') or [''])[0]
        if not sid:
            return self._err(400, '缺少 id')
        return self._json({"turns": self.app.ws.list_turns(sid)})

    def _get_api_turn_diff(self, qs, path):
        sid = (qs.get('id') or [''])[0]
        turn = (qs.get('turn') or [''])[0]
        if not sid or not turn:
            return self._err(400, '缺少 id / turn')
        try:
            return self._json(self.app.ws.turn_diff(sid, turn))
        except FileNotFoundError as e:
            return self._err(404, str(e))

    def _get_api_project(self, qs, path):
        return self._json({"files": self._project_files()})

    def _get_api_templates(self, qs, path):
        return self._json({"templates": self.app.load_templates()})

    def _get_api_export_session(self, qs, path):
        sid = (qs.get('id') or [''])[0]
        return self._export_session(sid)

    def _get_api_export_artifacts(self, qs, path):
        sid = (qs.get('id') or [''])[0]
        return self._export_artifacts_zip(sid)

    def _get_api_backup(self, qs, path):
        return self._backup_zip()


    def _static(self, name):
        # 名字来自 URL（/vendor/../../config.json）：先 resolve 再校验落在
        # WEB_DIR 内，否则 404；原样拼路径会越界读到项目内任意文件。
        try:
            p = (WEB_DIR / name).resolve()
            p.relative_to(WEB_DIR.resolve())
        except (ValueError, RuntimeError, OSError):
            return self._err(404, 'not found')
        if not p.is_file():
            return self._err(404, 'not found')
        body = p.read_bytes()
        ctype = mimetypes.guess_type(name)[0] or 'application/octet-stream'
        self.send_response(200)
        self.send_header('Content-Type', f'{ctype}; charset=utf-8')
        # 禁用缓存：离线机升级后浏览器必须拿到最新 js/*.js、app.css，否则"改了个寂寞"
        self.send_header('Cache-Control', 'no-cache, no-store, must-revalidate')
        self.send_header('Pragma', 'no-cache')
        self.send_header('Expires', '0')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _open_folder(self, rel: str):
        """在系统文件管理器中打开产物所在文件夹并选中该文件（本地桌面应用）。

        参考老版 agent 的 /api/open-folder。仅允许工作台内路径；文件被移动时
        先按文件名自动找回真实位置再打开。

        仅限本机（回环）请求：局域网里从别的机器/手机点这个按钮，弹出的是
        服务器主机的窗口，远程用户既看不到也不应该触发。
        """
        if not self._is_loopback():
            return self._err(403, '该操作在服务器本机执行，远程访问时不可用；'
                                  '请在本机上操作或改用「下载」')
        rel = str(rel).replace('\\', '/').strip()
        if not rel or rel.startswith('/') or '..' in rel.split('/'):
            return self._err(400, '非法路径')
        try:
            candidate = self.app.ws.root / rel
            self.app.ws._reject_symlinks(candidate)
            p = candidate.resolve()
            p.relative_to(self.app.ws.root.resolve())
        except Exception:
            return self._err(400, '路径必须在工作台内且不能包含符号链接')
        if not p.exists():
            m = self.app.ws.artifact_meta(rel)
            if not m:
                return self._err(404, '文件不存在')
            p = (self.app.ws.root / m['rel']).resolve()
        target = str(p)
        try:
            if os.name == 'nt':
                subprocess.Popen(['explorer', '/select,', target])
            elif sys.platform == 'darwin':
                subprocess.Popen(['open', '-R', target])
            else:
                subprocess.Popen(['xdg-open', os.path.dirname(target)])
        except Exception as e:
            return self._err(500, f'无法打开文件夹: {e}')
        return self._json({"ok": True, "opened": rel})

    def _serve_file(self, rel: str):
        """产物/笔记预览下载。仅允许工作台内路径（防越界读取）。"""
        try:
            candidate = self.app.ws.root / rel
            self.app.ws._reject_symlinks(candidate)
            p = candidate.resolve()
            p.relative_to(self.app.ws.root.resolve())
        except Exception:
            return self._err(400, '路径必须在工作台内且不能包含符号链接')
        if not p.is_file():
            return self._err(404, '文件不存在')
        return self._send_file(p)

    # 会执行脚本的类型：必须以独立源 + 禁脚本呈现，否则任何产物 html 都能以
    # 用户身份调用全部接口（局域网模式下最危险的一条）
    _ACTIVE_EXT = {'html', 'htm', 'xhtml', 'shtml', 'svg', 'xml', 'xsl', 'xslt',
                   'js', 'mjs', 'htc'}
    _CHUNK = 256 * 1024

    def _send_file(self, p):
        """分块发送文件：支持 Range（大 PDF/日志不再整份读进内存）。"""
        try:
            size = p.stat().st_size
        except OSError:
            return self._err(404, '文件不可读')
        ext = p.suffix.lower().lstrip('.')
        start, end, code = 0, max(0, size - 1), 200
        m = re.match(r'bytes=(\d*)-(\d*)$', (self.headers.get('Range') or '').strip())
        if m and size > 0:
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            elif m.group(2):
                start = max(0, size - int(m.group(2)))
                end = size - 1
            if start >= size or start > end:
                self.send_response(416)
                self.send_header('Content-Range', f'bytes */{size}')
                self.send_header('Content-Length', '0')
                self.end_headers()
                return None
            end = min(end, size - 1)
            code = 206
        length = max(0, end - start + 1)
        ctype = mimetypes.guess_type(p.name)[0] or 'application/octet-stream'
        if ctype.startswith('text/'):
            ctype += '; charset=utf-8'
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(length))
        self.send_header('Accept-Ranges', 'bytes')
        if code == 206:
            self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
        # 中文文件名: HTTP 头仅 ASCII, 用 RFC 5987 编码(否则 latin-1 抛异常 -> 502)
        from urllib.parse import quote as _quote
        self.send_header('Content-Disposition',
                         f"inline; filename*=UTF-8''{_quote(p.name)}")
        if ext in self._ACTIVE_EXT:
            # sandbox：当作独立源且禁止脚本，但样式/图片照常渲染（报告类 html 仍能看）
            self.send_header('Content-Security-Policy', 'sandbox')
        self.end_headers()
        try:
            with open(p, 'rb') as f:
                if start:
                    f.seek(start)
                remain = length
                while remain > 0:
                    chunk = f.read(min(self._CHUNK, remain))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remain -= len(chunk)
        except (OSError, ValueError) as e:
            log.warning('发送文件中断: %s (%s)', p.name, e)
        return None

    # ── 站内预览（U6 产物内联预览）────────────────────────────
    _IMG_EXT = {'png', 'jpg', 'jpeg', 'gif', 'webp', 'svg', 'bmp', 'ico'}
    _TEXT_EXT = {'md', 'txt', 'csv', 'tsv', 'json', 'log', 'py', 'js', 'ts', 'jsx',
                 'tsx', 'html', 'css', 'scss', 'yaml', 'yml', 'xml', 'sql', 'ini',
                 'cfg', 'conf', 'sh', 'ps1', 'bat', 'toml', 'properties', 'java',
                 'c', 'cpp', 'h', 'hpp', 'go', 'rs', 'vue', 'env.example'}

    def _preview(self, rel: str):
        """返回文件预览负载：文本直接给内容，办公文档抽取文本，图片/PDF 由前端直连 /api/file。

        仅允许工作台内路径（与 _serve_file 同一套越界防护）。
        """
        rel = str(rel).replace('\\', '/').strip()
        if not rel or rel.startswith('/') or '..' in rel.split('/'):
            return self._err(400, '非法路径')
        try:
            candidate = self.app.ws.root / rel
            self.app.ws._reject_symlinks(candidate)
            p = candidate.resolve()
            p.relative_to(self.app.ws.root.resolve())
        except Exception:
            return self._err(400, '路径必须在工作台内且不能包含符号链接')
        if not p.is_file():
            return self._err(404, '文件不存在')
        ext = p.suffix.lower().lstrip('.')
        try:
            size = p.stat().st_size
        except OSError:
            return self._err(404, '文件不可读')
        if ext in self._IMG_EXT:
            return self._json({'type': 'image', 'ext': ext, 'size': size})
        if ext == 'pdf':
            return self._json({'type': 'pdf', 'ext': ext, 'size': size})
        if ext in self._TEXT_EXT:
            cap = 512 * 1024
            # 只读需要的一段：大日志/大 CSV 预览不再整价文件进内存
            with open(p, 'rb') as f:
                raw = f.read(cap + 1)
            return self._json({'type': 'text', 'ext': ext, 'size': size,
                               'text': raw[:cap].decode('utf-8', errors='replace'),
                               'truncated': len(raw) > cap or size > cap})
        if ext == 'docx':
            try:
                import docx
            except ImportError:
                return self._json({'type': 'unsupported', 'ext': ext, 'size': size,
                                   'hint': '缺少 python-docx（pip install python-docx）后可预览正文'})
            d = docx.Document(str(p))
            lines = [x.text for x in d.paragraphs if x.text.strip()]
            for ti, t in enumerate(d.tables, 1):
                lines.append(f'[表格{ti}]')
                for row in list(t.rows)[:80]:
                    lines.append(' | '.join(c.text.strip() for c in row.cells))
            t, tr = self._clip_text('\n'.join(lines))
            return self._json({'type': 'doc', 'ext': ext, 'size': size,
                               'text': t, 'truncated': tr})
        if ext in ('xlsx', 'xlsm'):
            try:
                import openpyxl
            except ImportError:
                return self._json({'type': 'unsupported', 'ext': ext, 'size': size,
                                   'hint': '缺少 openpyxl（pip install openpyxl）后可预览表格'})
            wb = openpyxl.load_workbook(str(p), data_only=True, read_only=True)
            out = []
            for sheet in wb.sheetnames[:3]:
                sx = wb[sheet]
                out.append(f'── 工作表: {sheet} ──')
                n = 0
                for row in sx.iter_rows(values_only=True):
                    if n >= 200:
                        out.append('…（仅预览前 200 行）')
                        break
                    vals = ['' if v is None else str(v) for v in row[:40]]
                    if any(vals):
                        out.append(' | '.join(vals))
                    n += 1
            try:
                wb.close()
            except Exception:
                pass
            t, tr = self._clip_text('\n'.join(out))
            return self._json({'type': 'doc', 'ext': ext, 'size': size,
                               'text': t, 'truncated': tr})
        if ext == 'pptx':
            try:
                from pptx import Presentation
            except ImportError:
                return self._json({'type': 'unsupported', 'ext': ext, 'size': size,
                                   'hint': '缺少 python-pptx（pip install python-pptx）后可预览文字'})
            prs = Presentation(str(p))
            out = []
            for i, slide in enumerate(prs.slides, 1):
                texts = [sh.text for sh in slide.shapes
                         if hasattr(sh, 'text') and sh.text.strip()]
                if texts:
                    out.append(f'── 第 {i} 页 ──\n' + '\n'.join(texts))
            t, tr = self._clip_text('\n'.join(out) or '（无可提取文本）')
            return self._json({'type': 'doc', 'ext': ext, 'size': size,
                               'text': t, 'truncated': tr})
        return self._json({'type': 'binary', 'ext': ext, 'size': size})

    @staticmethod
    def _clip_text(s: str, cap: int = 400_000) -> tuple:
        if len(s) <= cap:
            return s, False
        return s[:cap], True

    # ── POST ─────────────────────────────────────────────────────
    # ── POST（路由分发：各分支见下方 _post_* 方法）──────────────
    def do_POST(self):
        u = urlparse(self.path)
        path = u.path
        qs = parse_qs(u.query)
        if not self._auth_ok():
            return self._auth_fail()
        if not self._mutation_allowed():
            return self._err(403, '跨站请求已拒绝')
        if getattr(self.app, '_switching', False) and path not in (
                '/api/page/open', '/api/page/close', '/api/page/alive',
                '/api/stop', '/api/confirm', '/api/answer'):
            return self._err(409, '工作区切换中，请稍后再试')
        try:
            name = self._POST_ROUTES.get(path)
            if name is not None:
                return getattr(self, name)(qs)
            return self._err(404, 'not found')
        except Exception as e:
            self._err(500, f'{type(e).__name__}: {e}')


    def _post_api_chat(self, qs):
        if not self.app._begin_activity():
            return self._err(409, '工作区切换中，请稍后再试')
        try:
            return self._handle_chat()
        finally:
            self.app._end_activity()

    def _post_api_session_new(self, qs):
        d = self._read_json_body()
        s = self.app.sessions.create(d.get('title') or '新会话')
        return self._json({"session": s.to_meta()})

    def _post_api_session_rename(self, qs):
        d = self._read_json_body()
        self.app.sessions.rename(d['id'], d.get('title') or '新会话')
        return self._json({"ok": True})

    def _post_api_session_delete(self, qs):
        d = self._read_json_body()
        self.app.sessions.delete(d['id'])
        return self._json({"ok": True})

    def _post_api_session_pin(self, qs):
        d = self._read_json_body()
        self.app.sessions.set_pinned(d['id'], bool(d.get('pinned')))
        return self._json({"ok": True})

    def _post_api_session_regenerate(self, qs):
        d = self._read_json_body()
        try:
            self.app.sessions.pop_trailing_assistant(d['id'])
        except (ValueError, FileNotFoundError):
            return self._err(404, '会话不存在')
        return self._json({"ok": True})

    def _post_api_session_fork(self, qs):
        # 从某条消息分叉出新会话（「从这里分支」）
        d = self._read_json_body()
        sid = str(d.get('id') or '')
        if not sid:
            return self._err(400, '缺少 id')
        try:
            s = self.app.sessions.fork(sid, int(d.get('index') or 0))
        except ValueError as e:
            return self._err(400, str(e))
        log.info('会话分叉: %s -> %s (index=%s)', sid, s.id, d.get('index'))
        return self._json({"ok": True, "session": s.to_meta()})

    def _post_api_session_truncate(self, qs):
        # 删除某条及其之后的对话（编辑重发 / 删除该轮）
        d = self._read_json_body()
        sid = str(d.get('id') or '')
        if not sid:
            return self._err(400, '缺少 id')
        removed = self.app.sessions.truncate(sid, int(d.get('index') or 0))
        log.info('会话截断: %s 从 index=%s 起删除 %s 条', sid, d.get('index'), removed)
        return self._json({"ok": True, "removed": removed})

    def _post_api_note(self, qs):
        d = self._read_json_body(limit=2 * 1024 * 1024)
        return self._save_note(d)

    def _post_api_upload(self, qs):
        return self._handle_upload(qs)

    def _post_api_attachment_delete(self, qs):
        d = self._read_json_body()
        return self._attachment_delete(d)

    def _post_api_page_open(self, qs):
        d = self._read_json_body()
        pid = str(d.get('id') or '')[:64]
        n = self.app.page_open(pid)
        return self._json({"ok": True, "pages": n,
                           "auto_exit": self.app.auto_exit,
                           "grace_s": self.app.auto_exit_grace_s})

    def _post_api_page_close(self, qs):
        # sendBeacon 的 body 是 text/plain，id 走 query 最省事
        pid = (qs.get('id') or [''])[0][:64]
        if not pid:
            try:
                pid = str(self._read_json_body()
                          .get('id') or '')[:64]
            except Exception:
                pid = ''
        return self._json({"ok": True, "pages": self.app.page_close(pid)})

    def _post_api_page_alive(self, qs):
        pid = (qs.get('id') or [''])[0][:64]
        self.app.page_touch(pid)
        return self._json({"ok": True})

    def _get_api_page_presence(self, qs, path):
        """presence 长连接（SSE）：标签页活着的直接证明。

        前端每个标签页登记后持一条；浏览器/标签页一关，连接就断，
        服务端几秒内注销该页，不用等 sendBeacon，也不靠 2 小时心跳超时。
        最小化的标签页连接不断，不会被误判。断开重连时当成心跳。
        """
        pid = (qs.get('id') or [''])[0][:64]
        if not pid:
            return self._err(400, '缺少 id')
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Connection', 'keep-alive')
        self.send_header('X-Accel-Buffering', 'no')
        self.end_headers()
        app = self.app
        app.page_presence_open(pid)
        try:
            while True:
                # 对端关闭时连接变可读且 recv 为空：立刻发现，不用等下一次写失败。
                try:
                    r, _, _ = select.select([self.connection], [], [], 5.0)
                except (OSError, ValueError):
                    break
                if r:
                    try:
                        # 消费掉（对端正常不会发数据；只剩 FIN 时 recv 为空）
                        if not self.connection.recv(1):
                            break
                    except OSError:
                        break
                try:
                    self.wfile.write(b': ping\n\n')
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError, ValueError):
                    break
        finally:
            app.page_presence_close(pid)
        return None

    def _post_api_stop(self, qs):
        ag = self.app._running
        if ag is None:
            return self._json({"ok": True, "running": False})
        cid = self._client_id()
        owner = self.app._running_owner or ''
        # 局域网多人：只能停自己发起的那一轮（否则 B 会随手把 A 的任务停了）
        if not owner or not cid or owner != cid:
            return self._err(403, '任务发起者身份缺失或不匹配，拒绝停止')
        ag.request_stop()
        return self._json({"ok": True, "running": True})

    def _post_api_extend(self, qs):
        # 「再等 5 分钟」：延长当前轮的看门狗（不做就没有这轮了，只能重试）
        d = self._read_json_body()
        try:
            add = max(60, min(3600, int(d.get('seconds') or 300)))
        except (TypeError, ValueError):
            add = 300
        w = self.app._running_watch
        if not w:
            return self._json({"ok": True, "extended": False})
        cid = self._client_id()
        owner = self.app._running_owner or ''
        if not owner or not cid or owner != cid:
            return self._err(403, '任务发起者身份缺失或不匹配，拒绝延长')
        w['deadline'] += add
        log.info('看门狗延长 +%ss（%s）', add, cid or '本机')
        return self._json({"ok": True, "extended": True, "seconds": add})

    def _post_api_confirm(self, qs):
        d = self._read_json_body()
        st = self.app.submit_confirm(bool(d.get('approved')), self._client_id())
        if st == 'forbidden':
            return self._err(403, '只能由发起该任务的浏览器确认')
        return self._json({"ok": True, "applied": st == 'ok'})

    def _post_api_answer(self, qs):
        d = self._read_json_body()
        st = self.app.submit_answer(str(d.get('answer') or ''), self._client_id())
        if st == 'forbidden':
            return self._err(403, '只能由发起该任务的浏览器回答')
        return self._json({"ok": True, "applied": st == 'ok'})

    def _post_api_artifact_restore(self, qs):
        # 恢复产物到某个历史版本（恢复前当前版会先存一版，可再反悔）
        d = self._read_json_body()
        rel = str(d.get('path') or '')
        ts = str(d.get('ts') or '')
        if not rel or not ts:
            return self._err(400, '缺少 path / ts')
        try:
            r = self.app.ws.restore_version(rel, ts)
        except PermissionError as e:
            return self._err(400, str(e))
        except FileNotFoundError as e:
            return self._err(404, str(e))
        except ValueError as e:
            return self._err(400, str(e))
        log.info('产物版本恢复: %s <- %s', rel, ts)
        return self._json({"ok": True, **r})

    def _post_api_batch(self, qs):
        # 创建批量作业（B8）
        d = self._read_json_body()
        if not self.app._begin_activity():
            return self._err(409, '工作区切换中，请稍后再试')
        try:
            job = self.app.batch.create(d.get('name'), d.get('template'),
                                        d.get('files'),
                                        bool(d.get('preview')),
                                        str(d.get('session_id')
                                            or d.get('sid') or ''))
        except PermissionError as e:
            return self._err(400, str(e))
        except FileNotFoundError as e:
            return self._err(404, str(e))
        except ValueError as e:
            return self._err(400, str(e))
        finally:
            self.app._end_activity()
        log.info('批量作业创建: %s (%d 项)', job['name'], len(job['items']))
        return self._json({"ok": True, "job": self.app.batch._summary(job)})

    def _post_api_batch_control(self, qs):
        # 暂停 / 继续 / 取消 / 重试失败项
        d = self._read_json_body()
        jid = str(d.get('id') or '')
        action = str(d.get('action') or '')
        if not valid_job_id(jid):
            return self._err(400, '非法作业 id')
        try:
            job = self.app.batch.control(jid, action)
        except PermissionError as e:
            return self._err(400, str(e))
        except FileNotFoundError as e:
            return self._err(404, str(e))
        except ValueError as e:
            return self._err(400, str(e))
        return self._json({"ok": True, "job": self.app.batch._summary(job)})

    def _post_api_undo(self, qs):
        d = self._read_json_body()
        sid = str(d.get('session_id') or '')
        turn = str(d.get('turn') or '')
        if not sid or not turn:
            return self._err(400, '缺少 session_id / turn')
        try:
            r = self.app.ws.undo_turn(sid, turn)
        except FileNotFoundError as e:
            return self._err(404, str(e))
        except Exception as e:
            return self._err(500, f'撤销失败: {e}')
        if r.get('refused'):
            # 文件已被用户改过、正确拒绝覆盖：不得标记已撤销，
            # 更不能让前端弹“已撤销”。
            return self._json({"ok": False, **r}, 409)
        try:
            self.app.sessions.mark_turn_undone(sid, turn)
        except Exception as e:
            log.warning('标记撤销状态失败: %s', e)
        log.info('撤销第 %s 轮: 还原 %s 个 / 删除 %s 个',
                 turn, r.get('restored'), r.get('removed'))
        return self._json({"ok": True, **r})

    def _post_api_workspace_delete(self, qs):
        d = self._read_json_body()
        return self._workspace_delete(d.get('path', ''))

    def _post_api_ui(self, qs):
        from server.storepath import save_ui
        d = self._read_json_body()
        if not isinstance(d, dict):
            return self._err(400, '界面偏好必须是对象')
        saved = save_ui(str(self.app.ws.root), d)
        return self._json(saved)

    def _post_api_settings(self, qs):
        d = self._read_json_body()
        if not isinstance(d, dict):
            return self._err(400, '设置必须是对象')
        ws_sec = d.get('workspace')
        if ws_sec is not None and not isinstance(ws_sec, dict):
            return self._err(400, '配置 workspace 必须是对象')
        if (ws_sec or {}).get('root') is not None and \
                not isinstance((ws_sec or {}).get('root'), str):
            return self._err(400, '配置 workspace.root 必须是字符串')
        # 校验前置：同单既改工作区又改模型等字段时，先把全部字段
        # 验完，校验不过直接报错、绝不切换——否则先切后存失败，
        # 接口报保存失败、前端不刷新，用户以为还在旧区，实际已切。
        try:
            self.app.validate_settings_update(
                model=d.get('model'), limits=d.get('limits'),
                rag=d.get('rag'), security=d.get('security'),
                prompt=d.get('prompt'), memory=d.get('memory'),
                mcp=d.get('mcp'))
        except ValueError as e:
            return self._err(
                400, f'设置校验失败，未保存、未切换工作区: {e}')
        # 工作台目录：热切换免重启（任务运行中拒绝，见 switch_workspace）。
        # 先切换、再 save_config：同一次保存里的模型等修改落到新工作区
        # 的 config 上（设置页文案已明示）；切换被拒时整单不保存。
        wsr = str((ws_sec or {}).get('root') or '').strip()
        switched = False
        if wsr:
            try:
                if self.app.program_dir:
                    from server.storepath import abspath_from_program
                    wsr = abspath_from_program(self.app.program_dir, wsr)
                switched = bool(
                    self.app.switch_workspace(wsr).get('switched'))
            except WorkspaceSwitchError as e:
                return self._err(e.status, str(e))
        try:
            self.app.save_config(model=d.get('model'),
                                 limits=d.get('limits'),
                                 rag=d.get('rag'),
                                 security=d.get('security'),
                                 prompt=d.get('prompt'),
                                 memory=d.get('memory'))
            if d.get('mcp') is not None:
                self.app.set_mcp_enabled(d.get('mcp') or [])
        except Exception as e:
            if switched:
                # 校验已前置，走到这里只剩落盘/加密等残余失败：
                # 工作区确实已切，必须明说并让前端刷新到新区，
                # 绝不能只报「保存失败」误导用户以为还在旧区。
                return self._json({
                    'error': f'已切换到新工作区（{self.app.ws.root}），'
                             f'但设置保存失败: {e}。页面将刷新到新工作'
                             f'区，请检查后重新保存。',
                    'workspace_switched': True,
                    'workspace': _workspace_status(self.app)}, 500)
            return self._err(500, f'设置保存失败: {e}')
        return self._json(self._settings())

    def _post_api_deps_install(self, qs):
        # 一键安装办公依赖：必须带 confirm=true（前端先展示完整命令、
        # 用户确认后才发），绝不自动联网；任务运行中拒绝，避免 pip
        # 写 vendor/ 时与正在 import 的 agent 撞车。
        d = self._read_json_body()
        from agent import deps as _deps
        plan = _deps.install_plan(self.app._deps_program_dir)
        if not d.get('confirm'):
            return self._err(400, '安装前需先确认命令：' +
                             (plan['command_display'] or '（无需安装）'))
        if self.app.busy or self.app.batch.running():
            return self._err(409, '有任务正在运行，结束后再安装依赖')
        if self.app._deps_installing:
            return self._err(409, '依赖安装已在进行中')
        if not self.app._begin_activity():
            return self._err(409, '工作区切换中，请稍后再试')
        self.app._deps_installing = True
        try:
            result = _deps.install_deps(self.app._deps_program_dir)
        finally:
            self.app._deps_installing = False
            self.app._end_activity()
        return self._json(result, 200 if result['ok'] else 502)

    def _post_api_credentials_unlock(self, qs):
        d = self._read_json_body()
        from agent.credentials import CredentialsError
        if not self.app._begin_activity():
            return self._err(409, '工作区切换中，请稍后再试')
        try:
            return self._json(self.app.unlock_credentials(
                str(d.get('passphrase') or '')))
        except CredentialsError as e:
            return self._err(400, str(e))
        finally:
            self.app._end_activity()

    def _post_api_credentials_lock(self, qs):
        self._read_json_body()
        return self._json(self.app.lock_credentials())

    def _post_api_credentials_migrate(self, qs):
        d = self._read_json_body()
        pw = str(d.get('passphrase') or '')
        if pw != str(d.get('confirm') or ''):
            return self._err(400, '两次输入的口令不一致')
        from agent.credentials import CredentialsError
        if not self.app._begin_activity():
            return self._err(409, '工作区切换中，请稍后再试')
        try:
            return self._json(self.app.migrate_credentials(pw))
        except CredentialsError as e:
            return self._err(400, str(e))
        finally:
            self.app._end_activity()

    def _post_api_mcp_reload(self, qs):
        # 手动重连某个 MCP server（B5）
        d = self._read_json_body()
        from agent.mcp import manager as _mcp_mgr
        ok = _mcp_mgr.restart(str(d.get('name') or ''))
        return self._json({'ok': ok, 'mcp': _mcp_status()})

    def _post_api_mcp_resource(self, qs):
        # 读取 MCP resource 内容（B5 补：resources/read）
        d = self._read_json_body()
        from agent.mcp import McpError, manager as _mcp_mgr
        try:
            txt = _mcp_mgr.read_resource(str(d.get('server') or ''),
                                         str(d.get('uri') or ''))
        except McpError as e:
            return self._err(400, str(e))
        return self._json({'ok': True, 'text': txt})

    def _post_api_mcp_save(self, qs):
        # 设置页新增/编辑 MCP server（无需手改 config.json）
        d = self._read_json_body()
        srv = d.get('server') or d
        try:
            servers = self.app.save_mcp_server(
                srv, str(d.get('original_name') or ''))
        except ValueError as e:
            return self._err(400, str(e))
        return self._json({"ok": True, "mcp": _mcp_status(),
                           "servers": servers})

    def _post_api_mcp_delete(self, qs):
        d = self._read_json_body()
        try:
            servers = self.app.delete_mcp_server(str(d.get('name') or ''))
        except ValueError as e:
            return self._err(400, str(e))
        return self._json({"ok": True, "mcp": _mcp_status(),
                           "servers": servers})

    def _post_api_compact(self, qs):
        # 手动压缩本会话历史（长会话主动释放上下文）
        return self._compact_session()

    def _post_api_mcp_prompt(self, qs):
        # 取 MCP prompt 文本（B5 补：prompts/get），前端一键填进输入框
        d = self._read_json_body()
        from agent.mcp import McpError, manager as _mcp_mgr
        try:
            txt = _mcp_mgr.get_prompt(str(d.get('server') or ''),
                                      str(d.get('name') or ''))
        except McpError as e:
            return self._err(400, str(e))
        return self._json({'ok': True, 'text': txt})

    def _post_api_project(self, qs):
        d = self._read_json_body()
        return self._save_project_file(str(d.get('rel') or ''), str(d.get('content') or ''))

    def _post_api_templates(self, qs):
        d = self._read_json_body(limit=1024 * 1024)
        self.app.save_templates(d.get('templates') or [])
        return self._json({"ok": True, "templates": self.app.load_templates()})

    def _post_api_test_llm(self, qs):
        return self._test_llm()

    def _post_api_rag_index(self, qs):
        return self._json(self.app.rag.refresh())

    def _post_api_memory_delete(self, qs):
        d = self._read_json_body()
        self.app.memory.delete_fact(int(d.get('id', 0)))
        return self._json({"ok": True})

    def _post_api_memory_update(self, qs):
        d = self._read_json_body()
        self.app.memory.update_fact(int(d.get('id', 0)), d.get('content', ''))
        return self._json({"ok": True})

    def _post_api_memory_important(self, qs):
        d = self._read_json_body()
        self.app.memory.set_important(int(d.get('id', 0)), bool(d.get('important')))
        return self._json({"ok": True})

    def _post_api_memory_tags(self, qs):
        d = self._read_json_body()
        tags = d.get('tags')
        if tags is None:
            self.app.memory.add_tag(int(d.get('id', 0)), d.get('tag', ''))
        else:
            self.app.memory.set_tags(int(d.get('id', 0)), tags)
        return self._json({"ok": True})

    def _post_api_memory_add(self, qs):
        d = self._read_json_body()
        self.app.memory.save_fact(d.get('content', ''), source=d.get('source', 'manual'),
                                  important=bool(d.get('important')))
        return self._json({"ok": True})

    def _post_api_memory_pref(self, qs):
        d = self._read_json_body()
        self.app.memory.save_pref(d.get('key', ''), d.get('value', ''))
        return self._json({"ok": True})


    # ── 工作台目录浏览/删除 ──────────────────────────────────────
    def _workspace_tree(self):
        """返回 inputs/outputs/notes 目录树（排除隐藏/系统目录）。"""
        root = self.app.ws.root

        def walk(p, rel):
            items = []
            try:
                names = sorted(os.listdir(p), key=lambda x: (not (p / x).is_dir(), x.lower()))
            except PermissionError:
                return items
            for name in names:
                if name.startswith('.'):
                    continue
                fp = p / name
                r = f"{rel}/{name}" if rel else name
                try:
                    if fp.is_symlink():
                        continue
                    if fp.is_dir():
                        items.append({"type": "dir", "name": name, "path": r,
                                      "children": walk(fp, r)})
                    else:
                        st = fp.stat()
                        items.append({"type": "file", "name": name, "path": r,
                                      "size": st.st_size, "mtime": int(st.st_mtime)})
                except Exception:
                    continue
            return items

        tree = []
        for top in ('inputs', 'outputs', 'notes'):
            p = root / top
            if p.is_symlink():
                continue
            if p.is_dir():
                tree.append({"type": "dir", "name": top, "path": top,
                             "children": walk(p, top)})
        return tree

    def _workspace_delete(self, rel: str):
        """删除工作台内文件/空目录。仅限 inputs/outputs/notes，系统目录不可删。"""
        rel = str(rel).replace('\\', '/').strip()
        if not rel or rel.startswith('/') or '..' in rel.split('/'):
            return self._err(400, '非法路径')
        top = rel.split('/')[0]
        if top not in ('inputs', 'outputs', 'notes'):
            return self._err(403, '只能删除 inputs/outputs/notes 下的内容')
        try:
            candidate = self.app.ws.root / rel
            self.app.ws._reject_symlinks(candidate)
            p = candidate.resolve()
            p.relative_to(self.app.ws.root.resolve())
        except Exception:
            return self._err(400, '路径必须在工作台内且不能包含符号链接')
        if not p.exists():
            return self._err(404, '文件不存在')
        try:
            if p.is_dir():
                if any(p.iterdir()):
                    return self._err(400, '目录非空，请先清空后再删')
                p.rmdir()
            else:
                p.unlink()
        except Exception as e:
            return self._err(500, f'删除失败: {e}')
        return self._json({"ok": True})

    # ── 上传 ─────────────────────────────────────────────────────
    def _handle_upload(self, qs):
        filename = (qs.get('filename') or [''])[0]
        if not filename:
            return self._err(400, '缺少 filename 参数')
        try:
            data = self._read_body(limit=int(self.app.max_upload_mb * 1024 * 1024))
        except ValueError:
            return self._err(413, f'文件超过大小限制 {self.app.max_upload_mb}MB')
        p = self.app.ws.upload_path(filename)
        p.write_bytes(data)
        rel = str(p.relative_to(self.app.ws.root)).replace('\\', '/')
        # 上传后后台增量索引（RAG 开启时）：不阻塞上传响应，下一次提问即可检索到新文件
        try:
            if (self.app.config.get('rag') or {}).get('enabled'):
                threading.Thread(target=self.app.rag.refresh, daemon=True).start()
        except Exception as e:
            log.debug('上传后增量索引失败: %s', e)
        return self._json({"ok": True, "path": rel, "name": p.name, "size": len(data)})

    # ── 附件删除 ────────────────────────────────────────────────
    def _attachment_delete(self, d: dict):
        """POST /api/attachment/delete：移除消息引用 + 回收无引用文件。"""
        sid = str(d.get('session_id') or '')
        try:
            ts = float(d.get('ts') or 0)
        except (TypeError, ValueError):
            ts = 0
        path = str(d.get('path') or '').replace('\\', '/').strip()
        if not sid or not ts or not path:
            return self._err(400, '缺少参数（session_id/ts/path）')
        err = _delete_attachment_ref(self.app, sid, ts, path)
        if err:
            return self._err(404, err)
        return self._json({"ok": True})

    # ── SSE 聊天 ─────────────────────────────────────────────────
    def _build_user_input(self, message: str, valid_att: list):
        """拼装发给模型的用户输入（含附件说明；多模态时返回 parts 列表）。"""
        text = message
        if valid_att:
            lines = ["\n\n【用户本次上传的附件】请按需读取这些文件来回答（工作台内相对路径）："]
            lines += [f"- {a['path']}" for a in valid_att]
            text = message + "\n".join(lines)
        vision = bool((self.app.config.get('model', {}) or {}).get('vision', False))
        if not vision:
            return text
        imgs = [a for a in valid_att
                if str(a.get('path', '')).lower().rsplit('.', 1)[-1]
                in ('png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp')]
        if not imgs:
            return text
        parts = [{"type": "text", "text": text}]
        for a in imgs[:4]:
            try:
                p = (self.app.ws.root / a['path']).resolve()
                p.relative_to(self.app.ws.root.resolve())
                if p.stat().st_size > 8 * 1024 * 1024:
                    continue
                import base64
                ext = p.suffix.lower().lstrip('.')
                mime = 'image/png' if ext == 'png' else 'image/jpeg' if ext in ('jpg', 'jpeg') else f'image/{ext}'
                b64 = base64.b64encode(p.read_bytes()).decode('ascii')
                parts.append({"type": "image_url",
                              "image_url": {"url": f"data:{mime};base64,{b64}"}})
            except Exception:
                continue
        return parts if len(parts) > 1 else text

    def _follow_existing_run(self, run):
        """同一个 client_req_id 再进来：只回放，不重新执行。

        跟随到 run 结束为止（上限对齐单轮超时），期间发心跳保活；
        旧版 600×0.2 秒硬上限会让长任务重连后约 120 秒断流。
        """
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Connection', 'close')
        self.end_headers()
        self._sse_started = True
        try:
            self.connection.settimeout(None)
        except Exception:
            pass
        cursor = 0
        deadline = time.monotonic() + float(
            getattr(self.app, 'chat_timeout_s', 600) or 600)
        last_ping = time.monotonic()
        while time.monotonic() < deadline:
            snap = run.snapshot(cursor)
            for ev in snap['events']:
                try:
                    payload = json.dumps(ev, ensure_ascii=False)
                    self.wfile.write(f'data: {payload}\n\n'.encode('utf-8'))
                    self.wfile.flush()
                except Exception:
                    return
            cursor = snap['cursor']
            if run.status not in ('queued', 'running', 'stopping', 'awaiting_confirm'):
                tail = json.dumps({
                    'type': 'run', 'id': run.id, 'status': run.status,
                    'action': run.action,
                }, ensure_ascii=False)
                try:
                    self.wfile.write(f'data: {tail}\n\n'.encode('utf-8'))
                    self.wfile.flush()
                except Exception:
                    pass
                return
            if time.monotonic() - last_ping >= 10:
                last_ping = time.monotonic()
                try:
                    self.wfile.write(b': ping\n\n')
                    self.wfile.flush()
                except Exception:
                    return
            time.sleep(0.2)

    def _chat_begin(self):
        """解析请求、建/取会话、落盘用户消息、发 SSE 头。
        已回响应（400/去重跟随）时返回 None，调用方直接 return；
        否则返回本轮上下文。"""
        app = self.app
        d = self._read_json_body()
        message = (d.get('message') or '').strip()
        mode = d.get('mode') or 'craft'
        regenerate = bool(d.get('regenerate'))
        if not message:
            self._err(400, '消息为空')
            return None

        # 附件：前端随消息带上用户已上传的文件（inputs/ 等工作台内路径）
        # 校验只放行工作台内真实存在的普通文件（防越界/防敏感文件），
        # 然后注入到发给模型的消息上下文里，让 AI 知道并读取附件。
        valid_att = _validate_attachments(app.ws, d.get('attachments'))

        req_id = str(d.get('client_req_id') or '').strip()
        if req_id and not re.fullmatch(r'[A-Za-z0-9_-]{8,64}', req_id):
            self._err(400, '非法 client_req_id')
            return None
        # 同一个请求再进来时，不能先新建一个空会话。
        if req_id:
            existing = app.runs.for_request(req_id)
            if existing is not None:
                self._follow_existing_run(existing)
                return None

        sid = d.get('session_id') or ''
        if sid:
            try:
                session = app.sessions.load(sid)
            except Exception:
                self._err(400, '会话不存在')
                return None
        else:
            session = app.sessions.create(app._auto_title(message))
        sid = session.id
        # 会话标题自动更新：新会话（无消息、默认标题）首条消息 -> 取消息前 20 字。
        # 已有内容/用户手动命名过的会话不覆盖。
        if not session.messages and session.title in ('新会话', ''):
            new_title = app._auto_title(message)
            app.sessions.rename(sid, new_title)
            session.title = new_title
        app._current_sid = sid
        req_id = str(d.get('client_req_id') or '').strip()
        if req_id and not re.fullmatch(r'[A-Za-z0-9_-]{8,64}', req_id):
            self._err(400, '非法 client_req_id')
            return None
        run, created = app.runs.get_or_create(
            sid, self._client_id(), 'chat', req_id)
        self._run = run
        self._detached = False
        if not created:
            self._follow_existing_run(run)
            return None

        user_input = self._build_user_input(message, valid_att)
        history = self._session_history(session)

        # 先落盘用户消息：即使随后断流/刷新/崩溃，这一轮提问也不会丢
        if not regenerate:
            user_extra = {'attachments': valid_att} if valid_att else None
            app.sessions.add_message(sid, 'user', message, extra=user_extra)

        # SSE 头
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache')
        # SSE 流结束即断开，前端 fetch reader 收到 done 才正常收尾
        self.send_header('Connection', 'close')
        self.end_headers()
        self._sse_started = True
        return {
            'd': d, 'message': message, 'mode': mode,
            'regenerate': regenerate, 'valid_att': valid_att,
            'sid': sid, 'session': session,
            'user_input': user_input, 'history': history,
        }


    def _chat_wait_turn(self, app, token, raw_send, dequeue):
        """排队等模型槽位。拿到返回 True；超时/断连已回响应，返回 False。"""
        # ── 排队：单任务串行，后到者先推 queued 帧再等待 ──────
        # 队列的 append/remove/队首判断全程持 _queue_lock：裸 list 操作
        # 单步虽原子，但"判断队首→占 busy"的组合判断会交错。
        with app._queue_lock:
            app._queue.append(self)
            queued = len(app._queue) > 1 or app.busy
            position = len(app._queue)
        if queued:
            raw_send(f"data: {json.dumps({'type': 'queued', 'position': position}, ensure_ascii=False)}\n\n".encode('utf-8'))
        wait_t0 = time.monotonic()
        wait_tick = 0
        while True:
            with app._queue_lock:
                at_head = bool(app._queue) and app._queue[0] is self
                busy = app.busy
            if at_head and not busy:
                break
            if time.monotonic() - wait_t0 > app.chat_timeout_s:
                dequeue()
                raw_send(f"data: {json.dumps({'type': 'error', 'message': '排队超时，已取消。请重试。'}, ensure_ascii=False)}\n\n".encode('utf-8'))
                return False
            # 死连接感知：客户端已断开则退出排队，不挂满超时时间占线程
            wait_tick += 1
            if wait_tick % 4 == 0 and not self._client_alive():
                dequeue()
                return False
            time.sleep(0.5)
        with app._busy_lock:
            app._busy = True
            app._busy_owner = token
            dequeue()
        return True


    def _chat_run_agent(self, app, agent, history, user_input, mode,
                        message, result_box, run_t0, release_busy):
        """在独立线程里跑 Agent 一轮（拿模型槽 -> agent.run -> 记 jobs 台账）。"""
        held = False
        try:
            # 与批量作业共用模型槽：交互优先，拿不到槽就不跑第二遍。
            _holders = app.gate.holders()
            _t_gate = time.monotonic()
            held = app.gate.acquire(
                'chat', timeout=app.chat_timeout_s,
                stop=lambda: agent.stop_requested())
            _gate_wait = time.monotonic() - _t_gate
            if _gate_wait > 0.5:
                log.info('模型槽等待 %.1fs（等待时占槽: %s）——'
                         '后台记忆提取/批量作业占槽时前台会在此排队',
                         _gate_wait, ','.join(_holders) or '无')
            if not held:
                if agent.stop_requested():
                    result_box['r'] = {
                        'response': '', 'reasoning': '',
                        'tool_steps': [], 'artifacts': [],
                        'stopped': True, 'stop_uncertain': False,
                        'usage': {}, 'todos': [], 'context': {},
                        'citations': [],
                    }
                    result_box['ok'] = True
                else:
                    result_box['e'] = '未获得模型槽位（等待超时）'
                return
            result_box['r'] = agent.run(history, user_input, mode=mode)
            result_box['ok'] = True
        except LLMError as e:
            if agent.stop_requested():
                # 主动停止触发的中止不是失败：走 result 帧，
                # run 标 stopped（core 正常路径已先接住，这里兜底）。
                result_box['r'] = {
                    'response': '', 'reasoning': '',
                    'tool_steps': [], 'artifacts': [],
                    'stopped': True, 'stop_uncertain': False,
                    'usage': {}, 'todos': [], 'context': {},
                    'citations': [],
                }
                result_box['ok'] = True
            else:
                result_box['e'] = str(e)
                log.warning('对话失败(LLM): %s', e)
        except Exception as e:
            result_box['e'] = f'{type(e).__name__}: {e}'
            log.exception('对话失败: %s', e)
        finally:
            if held:
                try:
                    app.gate.release('chat')
                except Exception:
                    pass
            release_busy()
            r = result_box.get('r')
            app._jobs.insert(0, {
                'message': message[:200],
                'ok': 'r' in result_box,
                'response': (r.get('response') if r else '')[:200],
                'elapsed_s': round(time.monotonic() - run_t0, 1),
                'done_at': time.strftime('%H:%M:%S'),
            })
            del app._jobs[20:]



    def _handle_chat(self):
        app = self.app
        self._sse_started = False
        self._owns_run = False
        token = object()          # 本请求的 busy 持有凭证（防止误放别人的锁）
        released = {'v': False}

        def release_busy():
            if released['v']:
                return
            released['v'] = True
            with app._busy_lock:
                if app._busy_owner is token:
                    app._busy_owner = None
                    app._busy = False

        def _dequeue():
            """把自己移出排队队列（持 _queue_lock，兜底 ValueError）。"""
            with app._queue_lock:
                try:
                    app._queue.remove(self)
                except ValueError:
                    pass

        try:
            ctx = self._chat_begin()
            if ctx is None:
                return
            d = ctx['d']
            message = ctx['message']
            mode = ctx['mode']
            regenerate = ctx['regenerate']
            valid_att = ctx['valid_att']
            sid = ctx['sid']
            session = ctx['session']
            user_input = ctx['user_input']
            history = ctx['history']


            send_lock = threading.Lock()
            _last_run_save = {'t': 0.0}

            def send(kind, **data):
                if kind not in TURN_EVENTS:
                    # 开发期显眼提示；生产不因一个坏帧打死整轮对话
                    log.error('未登记的 SSE 事件类型: %s', kind)
                current = getattr(self, '_run', None)
                if current is not None:
                    current.add(kind, **data)
                    # 落盘节流：旧版每个 delta 帧都整文件重写 run 记录
                    # （最多 200 个事件的 JSON），生成越快写盘越密。
                    # delta/think 每秒至多存一次，其余帧（tool/result/
                    # error 等）立即存，断流续看最多丢 1 秒增量。
                    _now = time.monotonic()
                    if (kind not in ('delta', 'think', 'think_progress')
                            or _now - _last_run_save['t'] >= 1.0):
                        _last_run_save['t'] = _now
                        app.runs.save(current)
                payload = json.dumps({"type": kind, **data}, ensure_ascii=False)
                with send_lock:
                    try:
                        self.wfile.write(f"data: {payload}\n\n".encode('utf-8'))
                        self.wfile.flush()
                    except Exception:
                        pass

            def raw_send(blob: bytes):
                with send_lock:
                    try:
                        self.wfile.write(blob)
                        self.wfile.flush()
                    except Exception:
                        pass

            if not self._chat_wait_turn(app, token, raw_send, _dequeue):
                return


            # ── 每个请求一个独立 Agent（回调各自绑定本连接，不串会话）──
            # 变量名 sctx：避免与上面 _chat_begin 返回的 ctx dict 重名
            sctx = app.sessions.session_ctx(session)
            agent, box = app.make_agent(sctx, send, model=d.get('model'))
            box.alive = self._client_alive          # 提问时感知断开，不空等 180s
            box.owner = self._client_id()           # 局域网：只有发起者能确认/回答/停止
            app._running = agent
            self._owns_run = True
            app._running_sid = sid                  # 断流续看：供 /api/jobs 报告“仍在运行”
            app._running_owner = box.owner
            app._run_started = time.time()
            agent.reset_stop()
            agent.on_delta = lambda t: send('delta', text=t)
            agent.on_tool = lambda n, a, ok, r, arts, ms=None: send(
                'tool', name=n, args=a, ok=ok, result=r, artifacts=arts, ms=ms)
            agent.on_tool_start = lambda n, a: send('tool_start', name=n, args=a)
            agent.on_todo = lambda items: send('todo', items=items)
            # collapse/keep：思考增量走 think 帧进折叠块。
            # hide：core 不再把思考原文给 on_think，只回调累计字数，
            # 这里节流推 think_progress 心跳帧（不含内容），治零帧假死。
            agent.on_think = lambda t: send('think', text=t)
            agent.on_think_progress = _think_progress_sender(send)

            result_box = {}
            run_t0 = time.monotonic()

            t = threading.Thread(
                target=lambda: self._chat_run_agent(
                    app, agent, history, user_input, mode, message,
                    result_box, run_t0, release_busy),
                daemon=True)
            t.start()

            # 等待 + 看门狗（周期性心跳保活，防止长任务连接被中间设备掐断）
            t0 = time.monotonic()
            heart = 0
            warned = False
            watch = {'deadline': t0 + app.chat_timeout_s}
            app._running_watch = watch
            disconnected = False
            while not result_box and time.monotonic() < watch['deadline']:
                t.join(0.5)
                heart += 1
                if heart % 20 == 0:
                    raw_send(b': ping\n\n')
                # 运行期断连检测：排队期有，运行期旧版没有——关页后 handler
                # 会等满超时才退出，白白占线程、agent 也继续烧模型。
                if heart % 4 == 0 and not self._client_alive():
                    # 刷新或断线不停止、不重新执行。停止写 socket，任务继续到结束。
                    disconnected = True
                    self._detached = True
                    if getattr(self, '_run', None):
                        self._run.touch(action='连接已断开，任务仍在执行')
                        app.runs.save(self._run)
                # 快到时先问一声：离线大模型的长任务很常见，给用户「再等 5 分钟」的机会
                if (not warned and app.chat_timeout_s >= 120
                        and time.monotonic() > watch['deadline'] - app.chat_timeout_s * 0.2):
                    warned = True
                    send('warn',
                         message=(f'本轮已运行 {int(time.monotonic() - t0)} 秒，'
                                  f'接近 {int(app.chat_timeout_s)} 秒上限；'
                                  f'内网大模型的长任务可点「再等 5 分钟」。'),
                         extendable=True)
            if not result_box:
                agent.request_stop()
                t.join(2)
                still = t.is_alive()
                if getattr(self, '_run', None):
                    app.runs.finish(self._run, 'uncertain' if still else 'stopped')
                send('error',
                     message=(('已请求停止，但执行线程仍未退出，结果不确定。'
                               if still else
                               f'任务执行超时（{int(app.chat_timeout_s)} 秒），已强制终止。')
                              + '可在 设置 → 运行 调大「单轮超时」后重试。'),
                     limit_s=int(app.chat_timeout_s))
                if still:
                    log.warning('看门狗超时后 agent 线程 2 秒内未退出，继续后台收尾')
                return

            app._running = None
            app._running_sid = ''
            app._running_owner = ''
            app._running_watch = None

            if 'e' in result_box:
                if getattr(self, '_run', None):
                    app.runs.finish(self._run, 'failed')
                send('error', message=result_box['e'])
                return
            r = result_box.get('r')
            if getattr(self, '_run', None) and self._run.status == 'running':
                if r and r.get('stop_uncertain'):
                    app.runs.finish(self._run, 'uncertain')
                elif r and r.get('stopped'):
                    app.runs.finish(self._run, 'stopped')
                else:
                    app.runs.finish(self._run, 'done')
            if not r:
                return

            # 持久化：回复 + 产物 + 思考过程 + 本轮快照（可撤销）。
            # 用户消息已在开跑前落盘；重新生成（regenerate）时不重复记录。
            extra = {"tool_steps": r['tool_steps'], "artifacts": r['artifacts']}
            if r.get('reasoning'):
                extra['thinking'] = r['reasoning']
            if r.get('snapshot'):
                extra['snapshot'] = r['snapshot']
            if r.get('todos'):
                extra['todos'] = r['todos']
            if r.get('context'):
                extra['context'] = r['context']
            if r.get('citations'):
                extra['citations'] = r['citations']
            app.sessions.add_message(sid, 'assistant', r['response'], extra=extra)
            app.sessions.register_artifacts(sid, r['artifacts'])
            # 内存里补齐本轮两条消息（与落盘内容一致），后续写日志与记忆
            # 提取直接复用 session，不再 load（此前一轮 load 三次）。
            if not regenerate:
                session.messages.append({'role': 'user', 'content': message,
                                         'ts': time.time()})
            session.messages.append({'role': 'assistant', 'content': r['response'],
                                     'ts': time.time(),
                                     'tool_steps': r.get('tool_steps') or []})
            app.sessions.write_work_log(sid, message, r['tool_steps'], r['response'],
                                        title=session.title)
            # 后台记忆提取（独立线程；LLMClient 已是线程安全，不会干扰前台）
            # 离线单卡/单槽模型下这次提取要再占一次推理，所以：
            #   ① 用户关了「自动提取记忆」就不跑；② 会话太短（<6 条）没东西可提；
            #   ③ 上一次提取还在跑就跳过（避免排队抢槽）；④ 批量作业期间不提取。
            try:
                app.maybe_extract_memory(sid, session)
            except Exception:
                pass

            send('result', response=r['response'], stopped=r['stopped'],
                 stop_uncertain=bool(r.get('stop_uncertain')),
                 artifacts=app._artifact_metas(r['artifacts']), session_id=sid,
                 elapsed_s=round(time.monotonic() - t0, 1),
                 usage=r.get('usage') or {},
                 context=r.get('context') or {},
                 todos=r.get('todos') or [],
                 citations=r.get('citations') or [],
                 snapshot=r.get('snapshot'))
        except Exception as e:
            log.exception('聊天处理异常: %s', e)
            if self._sse_started:
                # SSE 头已发出，再写 HTTP 头会污染流 -> 只能发错误帧
                # detail：堆栈尾部（本地单机工具，供“查看详情”展开排查）
                try:
                    import traceback as _tb
                    _detail = _tb.format_exc()[-4000:]
                except Exception:
                    _detail = ''
                try:
                    self.wfile.write(f"data: {json.dumps({'type': 'error', 'message': f'{type(e).__name__}: {e}', 'detail': _detail}, ensure_ascii=False)}\n\n".encode('utf-8'))
                    self.wfile.flush()
                except Exception:
                    pass
            else:
                self._err(500, f'{type(e).__name__}: {e}')
        finally:
            release_busy()
            if getattr(self, '_owns_run', False):
                app._running = None
                app._running_sid = ''
                app._running_owner = ''
                app._running_watch = None
                app._pending_confirm = None
            _dequeue()

    def log_message(self, fmt, *args):
        pass  # 静默访问日志，避免刷屏


# ── 设置/测试 ───────────────────────────────────────────────
    # ── 会话历史（含手动压缩点）──────────────────────────────────
    @staticmethod
    def _session_history(session) -> list:
        """给模型的历史：手动压缩点之前的只发摘要，完整对话仍在前端展示。"""
        msgs = session.messages or []
        cp = session.compact or {}
        upto = int(cp.get('upto') or 0)
        summary = str(cp.get('summary') or '').strip()
        if summary and 0 < upto <= len(msgs):
            kept = [m for m in msgs[upto:]
                    if m.get('role') in ('user', 'assistant')]
            return [{"role": "user",
                     "content": "【早前对话已压缩·以下摘要概括了更早的内容】\n"
                                + summary}] + kept
        return [m for m in msgs if m.get('role') in ('user', 'assistant')]

    def _compact_session(self):
        """POST /api/compact：手动把本会话早期历史压成摘要。

        - 不动 messages.json（用户仍能看到完整对话，可导出/搜索）
        - 只写 compact.json，下一轮起按「摘要 + 最近 N 条」发绡模型
        - clear=true 则撤销压缩
        """
        d = self._read_json_body()
        sid = str(d.get('session_id') or '')
        if not sid:
            return self._err(400, '缺少 session_id')
        try:
            s = self.app.sessions.load(sid)
        except Exception:
            return self._err(404, '会话不存在')
        if d.get('clear'):
            had = self.app.sessions.clear_compact(sid)
            log.info('撤销手动压缩: %s（%s）', sid, '原本有' if had else '本来就没有')
            return self._json({"ok": True, "cleared": had, "compact": None})
        if self.app.busy and self.app._running_sid == sid:
            return self._err(400, '任务正在运行，结束后再压缩')
        history = [m for m in s.messages if m.get('role') in ('user', 'assistant')]
        if len(history) < 4:
            return self._err(400, '会话太短，至少 4 条消息才需要压缩')
        keep = d.get('keep_recent')
        keep = max(2, min(20, int(keep or 6)))
        # 历史不够长时收缩保留条数：否则 4~7 条的会话压缩点为空，用户点了只会收到 400
        keep = min(keep, max(2, len(history) - 2))
        prefix, recent, cut = compact_history(history, keep)
        summary = '\n\n'.join(str(m.get('content') or '') for m in prefix).strip()
        if not summary:
            return self._err(400, '没有可压缩的内容（都是工具记录）')
        # 压缩点换算回“原始 messages 下标”，之后追新消息也不会错位
        raw_idx = [i for i, m in enumerate(s.messages)
                   if m.get('role') in ('user', 'assistant')]
        upto = raw_idx[cut] if cut < len(raw_idx) else len(s.messages)
        before_chars = sum(len(str(m.get('content') or '')) for m in history)
        after_view = [{"role": "user", "content": summary}] + recent
        after_chars = sum(len(str(m.get('content') or '')) for m in after_view)
        stats = {
            "before_msgs": len(history), "after_msgs": len(after_view),
            "before_chars": before_chars, "after_chars": after_chars,
            "est_tokens": estimate_messages(after_view),
            # 一并落盘：刷新页面后按钮标题仍能显示省了多少
            "saved_pct": (round((1 - after_chars / before_chars) * 100)
                          if before_chars else 0),
        }
        rec = self.app.sessions.set_compact(sid, summary, upto, stats)
        rec.update(stats)
        log.info('手动压缩: %s %d 条 -> %d 条（%d -> %d 字符，省 %s%%）',
                 sid, stats['before_msgs'], stats['after_msgs'],
                 before_chars, after_chars, rec['saved_pct'])
        return self._json({"ok": True, "compact": rec})

    def _settings(self):
        m = self.app.config.get('model', {}) or {}
        limits = self.app.config.get('limits', {}) or {}
        rag = self.app.config.get('rag', {}) or {}
        sec = self.app.config.get('security', {}) or {}
        key = m.get('api_key') or ''
        try:
            rag_stats = self.app.rag.stats()
        except Exception:
            rag_stats = {}
        return {
            "model": {
                "name": m.get('name', ''),
                "base_url": m.get('base_url', ''),
                "key_set": bool(self.app._api_key_plain or key),
                "key_masked": '已设置' if (self.app._api_key_plain or key) else '未设置',
                "thinking": m.get('thinking', 'collapse'),
                "max_tokens": int(m.get('max_tokens', 0) or 0),
                "context_window": int(m.get('context_window', 0) or 0),
                "vision": bool(m.get('vision', False)),
            },
            "security": {
                "allow_code_exec": bool(sec.get('allow_code_exec', True)),
                "profile": str(sec.get('profile') or 'suggest'),
                "auto_approve": {
                    "write_outputs": bool((sec.get('auto_approve') or {}).get('write_outputs', True)),
                    "write_notes": bool((sec.get('auto_approve') or {}).get('write_notes', True)),
                    "delete_move": bool((sec.get('auto_approve') or {}).get('delete_move', False)),
                    "run_other_cmds": bool((sec.get('auto_approve') or {}).get('run_other_cmds', False)),
                },
                "session_allow": list(self.app.session_allow),
            },
            "mcp": _mcp_status(),
            "limits": {
                "max_upload_mb": self.app.max_upload_mb,
                "chat_timeout_s": self.app.chat_timeout_s,
                "compress_threshold_chars": limits.get('compress_threshold_chars', 0),
                "llm_timeout_s": float(limits.get('llm_timeout_s', 300) or 300),
                "max_turns": int(limits.get('max_turns', 25) or 25),
            },                "rag": {
                    "enabled": bool(rag.get('enabled', True)),
                    "top_k": int(rag.get('top_k', 4) or 4),
                    "stats": rag_stats,
                },
                "memory": {
                    "extract": bool((self.app.config.get('memory') or {})
                                   .get('extract', True)),
                },
            "prompt": {
                "role": self.app.agent_role,
                "rules": self.app.agent_rules,
            },
            "workspace": _workspace_status(self.app),
            "server": {k: v for k, v in (self.app.config.get('server', {}) or {}).items()
                       if k != 'token'},
            "is_loopback": self._is_loopback(),
            "auth_required": self.app.auth_required,
            "token_file": str(self.app.ws.root / '.agent' / 'access_token')
            if self.app.auth_required else '',
        }

    # ── 项目指令（AGENTS.md）────────────────────────────────────
    _PROJECT_FILES = ('AGENTS.md', 'notes/AGENTS.md', '.agent/rules.md')

    def _project_files(self):
        out = []
        for rel in self._PROJECT_FILES:
            p = (self.app.ws.root / rel)
            try:
                txt = p.read_text(encoding='utf-8', errors='replace') if p.is_file() else ''
            except OSError:
                txt = ''
            out.append({"rel": rel, "content": txt})
        return out

    def _save_project_file(self, rel: str, content: str):
        if rel not in self._PROJECT_FILES:
            return self._err(400, '不支持的项目指令文件')
        if len(content) > 20000:
            return self._err(400, '项目指令过长（上限 20000 字符）')
        p = self.app.ws.root / rel
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            import tempfile
            fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix='.agents.', suffix='.tmp')
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(content)
            os.replace(tmp, p)
        except OSError as e:
            return self._err(500, f'保存失败: {e}')
        log.info('项目指令已保存: %s（%d 字符）', rel, len(content))
        return self._json({"ok": True, "rel": rel, "chars": len(content)})

    def _test_llm(self):
        d = self._read_json_body(limit=64 * 1024)
        if not d.get('base_url') or not d.get('model'):
            return self._err(400, '缺少 base_url 或 model')
        # SSRF 纵深：base_url 完全取自请求体。本地/局域网模型地址是本功能的
        # 正常用途（示例配置就是 127.0.0.1），回环与私网不拦，边界靠访问令牌；
        # 但云元数据（169.254/16）与不可路由地址一律不许探。http.client 不跟
        # 随重定向，解析到的 IP 即连接目标；DNS 在检查与连接之间变化的
        # TOCTOU 残留已注明（要根治需在连接层校验，见 _check_probe_url）。
        try:
            self._check_probe_url(str(d['base_url']))
        except ValueError as e:
            return self._err(400, str(e))
        test = LLMClient(d['base_url'], d.get('api_key', ''), d['model'], timeout=30)
        t0 = time.monotonic()
        try:
            r = test.chat([{"role": "user", "content": "回复 ping 即可"}])
            return self._json({"ok": True,
                               "elapsed_s": round(time.monotonic() - t0, 2),
                               "content": (r.get('content') or '')[:120]})
        except LLMError as e:
            return self._json({"ok": False, "error": str(e)}, 502)
        except Exception as e:
            return self._json({"ok": False, "error": f'{type(e).__name__}: {e}'}, 502)

    @staticmethod
    def _check_probe_url(url: str):
        """校验 _test_llm 的探测目标：只放行 http/https，且解析到的任一
        地址不得是未指定/链路本地（含云元数据 169.254/16）/组播/保留段
        或 0.0.0.0/8；解析失败直接拒绝（fail-closed）。

        回环与私网地址有意放行：本地与局域网模型是本功能的正常用途，
        其边界由访问令牌守。残留风险：DNS 在本检查与实际连接之间变化
        （TOCTOU），根治需在连接层对解析结果校验，本轮未做。
        """
        u = urlparse(url)
        if u.scheme not in ('http', 'https'):
            raise ValueError('base_url 只允许 http/https')
        host = (u.hostname or '').strip()
        if not host:
            raise ValueError('base_url 缺少主机名')
        port = u.port or (443 if u.scheme == 'https' else 80)
        try:
            infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
        except OSError as e:
            raise ValueError(f'无法解析主机名 {host}（{e}）')
        blocked = []
        for _fam, _typ, _proto, _canon, sockaddr in infos:
            try:
                ip = ipaddress.ip_address(sockaddr[0])
            except ValueError:
                continue
            # 回环先放行：CPython 里 ::1 的 is_reserved 为真（::/8 保留段），
            # 若先判保留段会把 IPv6 回环误杀；回环本就是允许的本地模型地址。
            if ip.is_loopback:
                continue
            if (ip.is_unspecified or ip.is_link_local or ip.is_multicast
                    or ip.is_reserved
                    or (isinstance(ip, ipaddress.IPv4Address)
                        and ip in ipaddress.ip_network('0.0.0.0/8'))):
                blocked.append(str(ip))
        if blocked:
            raise ValueError(f'base_url 解析到不可探测的地址：{", ".join(blocked)}')

    def _dir_listing(self, qs: dict) -> dict:
        """文件树（懒加载，一次一层）。root: ws=工作台 home=用户目录 drive=磁盘根。"""
        root_kind = (qs.get('root') or ['ws'])[0]
        rel = (qs.get('path') or [''])[0]
        if root_kind == 'home':
            root = os.path.expanduser('~')
        elif root_kind == 'drive':
            root = os.path.abspath(os.sep)
        else:
            root = self.app.ws.root
        try:
            base = Path(root)
            candidate = base / rel
            if Path(rel).is_absolute() or '..' in Path(rel).parts:
                raise ValueError('非法相对路径')
            current = base
            for part in Path(rel).parts:
                if part in ('', '.'):
                    continue
                current = current / part
                if current.is_symlink():
                    raise ValueError('不允许通过符号链接浏览')
            p = candidate.resolve()
            p.relative_to(base.resolve())
        except Exception:
            return {"error": '非法路径', "root": str(root), "path": rel}
        if not p.is_dir():
            return {"root": str(root), "path": rel, "items": []}
        items = []
        try:
            names = sorted(os.listdir(p), key=lambda x: (not (p / x).is_dir(), x.lower()))
        except OSError:
            names = []
        for name in names:
            if name.startswith('.'):
                continue
            fp = p / name
            try:
                if fp.is_symlink():
                    continue
                if fp.is_dir():
                    items.append({"type": "dir", "name": name})
                else:
                    st = fp.stat()
                    items.append({"type": "file", "name": name, "size": st.st_size,
                                  "mtime": int(st.st_mtime)})
            except Exception:
                pass
        return {"root": str(root), "path": rel, "items": items}

    # ── 导出/备份 ───────────────────────────────────────────────
    def _export_session(self, sid: str):
        try:
            s = self.app.sessions.load(sid)
            md = self.app.sessions.export_markdown(sid)
            body = md.encode('utf-8')
            from urllib.parse import quote as _quote
            fname = f"{s.title or '会话'}.md"
            self.send_response(200)
            self.send_header('Content-Type', 'text/markdown; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Content-Disposition',
                             f"attachment; filename*=UTF-8''{_quote(fname)}")
            self.end_headers()
            self.wfile.write(body)
        except Exception as e:
            self._err(500, f'{type(e).__name__}: {e}')

    def _save_note(self, d: dict):
        """把 AI 回答一键存为笔记：notes/<日期>/<文件名>.md（复用写白名单目录）。"""
        content = (d.get('content') or '').strip()
        name = str(d.get('name') or '').strip() or '笔记'
        if not content:
            return self._err(400, '内容为空')
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', '_', name)[:60]
        date = time.strftime('%Y-%m-%d')
        dpath = self.app.ws.root / 'notes' / date
        try:
            dpath.mkdir(parents=True, exist_ok=True)
        except OSError:
            return self._err(500, 'notes 目录创建失败')
        p = dpath / (name if name.endswith('.md') else name + '.md')
        n = 1
        while p.exists():
            p = dpath / f"{name}_{n}.md"
            n += 1
        import tempfile as _tmp
        fd, tmp = _tmp.mkstemp(dir=str(dpath), prefix=p.name + '.', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(f"# {name}\n\n{content}\n")
            os.replace(tmp, p)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            return self._err(500, '笔记写入失败')
        rel = str(p.relative_to(self.app.ws.root)).replace('\\', '/')
        return self._json({"ok": True, "path": rel, "name": p.name})

    def _tmp_zip_path(self):
        """临时 zip 路径（.agent/tmp）：先写盘再流式发，不把整个包留在内存里。"""
        d = self.app.ws.root / '.agent' / 'tmp'
        d.mkdir(parents=True, exist_ok=True)
        return d / f'zip-{secrets.token_hex(6)}.zip'

    def _send_zip(self, tmp_path, fname: str):
        """流式发送临时 zip，无论成败都删除（几百 MB 的工作台备份不再爆内存）。"""
        from urllib.parse import quote as _quote
        try:
            size = tmp_path.stat().st_size
            self.send_response(200)
            self.send_header('Content-Type', 'application/zip')
            self.send_header('Content-Length', str(size))
            self.send_header('Content-Disposition',
                             f"attachment; filename*=UTF-8''{_quote(fname)}")
            self.end_headers()
            with open(tmp_path, 'rb') as f:
                while True:
                    chunk = f.read(self._CHUNK)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (OSError, ValueError) as e:
            log.warning('zip 下载中断: %s', e)
        finally:
            try:
                tmp_path.unlink()
            except OSError:
                pass
        return None

    def _export_artifacts_zip(self, sid: str):
        """把本会话全部产出物打包为 zip 下载（写临时文件后流式发送）。"""
        import zipfile
        try:
            s = self.app.sessions.load(sid)
        except Exception:
            return self._err(404, '会话不存在')
        root = self.app.ws.root
        tmp = self._tmp_zip_path()
        try:
            with zipfile.ZipFile(tmp, 'w', zipfile.ZIP_DEFLATED) as z:
                for rel in s.artifacts:
                    try:
                        p = (root / rel).resolve()
                        p.relative_to(root.resolve())
                        if p.is_file():
                            z.write(p, str(rel).replace('/', os.sep))
                    except Exception:
                        continue
        except OSError as e:
            return self._err(500, f'打包失败: {e}')
        return self._send_zip(tmp, f"{s.title or '会话'}-产出物.zip")

    def _backup_zip(self):
        import zipfile
        root = self.app.ws.root
        tmp = self._tmp_zip_path()
        try:
            with zipfile.ZipFile(tmp, 'w', zipfile.ZIP_DEFLATED) as z:
                for dirpath, _dirs, files in os.walk(root):
                    for name in files:
                        fp = os.path.join(dirpath, name)
                        rel = os.path.relpath(fp, root).replace('\\', '/')
                        try:
                            z.write(fp, rel)
                        except Exception:
                            continue
        except OSError as e:
            return self._err(500, f'备份失败: {e}')
        return self._send_zip(tmp, 'workbench-backup.zip')


class AgentHTTPServer(ThreadingHTTPServer):
    """端口独占的 HTTP 服务。

    Windows 上 SO_REUSEADDR 的语义是「允许抢占已绑定的端口」，不是 Unix 的
    TIME_WAIT 复用——开着它会让第二个实例静默绑定成功，两个进程抢同一个端口，
    用户看到的是「刷新后一会儿新版本一会儿旧版本」。所以 NT 上必须关掉。
    """
    allow_reuse_address = (os.name != 'nt')
    allow_reuse_port = False
    daemon_threads = True

    def server_close(self):
        # 正常退出时删实例锁；崩溃/os._exit 残留的锁由下次启动的探活接管。
        try:
            _release_instance_lock(
                getattr(getattr(self, 'agent_server', None),
                        '_instance_lock_path', None))
        except Exception:
            pass
        super().server_close()


def _probe_workbench(host: str, port: int) -> bool:
    """指定地址上是不是已有一个工作台（/api/health 的特征字段）。

    与 start.py 的 looks_like_workbench 同口径：只认字段，不认状态码。
    """
    probe_host = '127.0.0.1' if host in ('0.0.0.0', '', '::') else host
    try:
        import urllib.request
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open('http://%s:%d/api/health' % (probe_host, port),
                         timeout=2.0) as r:
            data = json.loads(r.read().decode('utf-8', 'replace'))
        return (isinstance(data, dict) and data.get('ok') is True
                and 'auth_required' in data and 'uptime_s' in data)
    except Exception:
        return False


def _pid_alive(pid: int) -> bool:
    """pid 对应的进程是否还活着（Windows 上信号语义不同，查不到就当活着）。"""
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True


def _acquire_instance_lock(ws_root, host: str, port: int):
    """工作台实例锁：防两个进程同跑一个工作台目录（会话/快照/MCP 全会打架）。

    锁文件在 <工作台>/.agent/server.lock，O_EXCL 独占创建，内容是
    {pid, host, port}。返回锁路径；拿不到且确认已有活实例时抛 RuntimeError；
    锁文件本身写不下时警告并返回 None（降级运行，不因锁机制拦启动）。
    stale 锁（崩溃、os._exit 残留）靠探活 + pid + 锁文件心跳 mtime 三重判定后接管：
    探活命中、或 pid 活着且锁心跳新鲜时拒绝启动并明说删锁办法，绝不静默双开；
    锁 60 秒没续期则接管（持有进程已死/僵死，或 PID 被别的进程重用）。
    """
    lock_path = Path(ws_root) / '.agent' / 'server.lock'
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        log.warning('实例锁目录不可写，跳过实例锁: %s', e)
        return None
    payload = json.dumps({'pid': os.getpid(), 'host': host, 'port': port,
                          'started': time.strftime('%Y-%m-%d %H:%M:%S')})
    for _ in range(6):
        try:
            fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.write(fd, payload.encode('utf-8'))
            finally:
                os.close(fd)
            return lock_path
        except FileExistsError:
            pass
        except OSError as e:
            log.warning('实例锁创建失败，跳过实例锁: %s', e)
            return None
        # 锁已存在：对方可能正在启动（锁已建、端口未绑），等一会儿再探活。
        try:
            old = json.loads(lock_path.read_text(encoding='utf-8'))
        except Exception:
            old = {}
        old_host = str(old.get('host') or '127.0.0.1')
        try:
            old_port = int(old.get('port') or 0)
        except (TypeError, ValueError):
            old_port = 0
        try:
            old_pid = int(old.get('pid') or 0)
        except (TypeError, ValueError):
            old_pid = 0
        if old_port and _probe_workbench(old_host, old_port):
            raise RuntimeError(
                f'已有工作台实例在运行（{old_host}:{old_port}），不用再起一个。')
        if old_pid and not _pid_alive(old_pid):
            break  # 进程已死：stale 锁，接管
        try:
            _age = time.time() - lock_path.stat().st_mtime
        except OSError:
            _age = 0.0
        if _age > 60:
            # 锁文件 60 秒没人续期：持有进程已死/僵死，或 PID 被别的进程重用；
            # 端口探活已确认没人在服务，接管。
            break
        # pid 活着但探活失败：对方可能正在启动（锁已建、端口未绑），
        # 再等几轮；6 轮后仍探不到才拒绝（宁可拒绝双开，不冒险接管）。
        last_old_pid = old_pid
        time.sleep(0.4)
    else:
        if last_old_pid and _pid_alive(last_old_pid):
            raise RuntimeError(
                f'疑似已有工作台实例在运行（PID {last_old_pid}），'
                f'为防双开已拒绝启动。确认没有实例在跑后，'
                f'可删除 {lock_path} 再启动。')
    # 接管 stale 锁
    try:
        lock_path.unlink()
    except OSError:
        pass
    try:
        fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, payload.encode('utf-8'))
        finally:
            os.close(fd)
        return lock_path
    except OSError as e:
        log.warning('实例锁接管失败，跳过实例锁: %s', e)
        return None


def _lock_heartbeat_loop(lock_path):
    """实例锁心跳：每 10 秒续一下锁文件 mtime。

    续之前先读锁内容核对 pid（与 _release_instance_lock 同口径）：锁已被
    新实例接管/删掉就停掉，不续别人的锁。文件读不到（已删/被接管）也停。
    下次启动靠 mtime 超期判断 stale，不用只信 pid——pid 可能被重用。
    """
    while True:
        time.sleep(10.0)
        old = None
        for _ in range(3):  # 瞬时读失败（如文件被短暂锁定）重试，别一次就停
            try:
                old = json.loads(Path(lock_path).read_text(encoding='utf-8'))
                break
            except Exception:
                time.sleep(0.1)
        if old is None or int(old.get('pid') or 0) != os.getpid():
            return
        try:
            os.utime(lock_path)
        except OSError:
            pass


def _release_instance_lock(lock_path):
    """删实例锁；只删自己的（退出期间若已有新实例接管，不动它的锁）。"""
    if not lock_path:
        return
    try:
        old = json.loads(Path(lock_path).read_text(encoding='utf-8'))
        if int(old.get('pid') or 0) != os.getpid():
            return
    except Exception:
        return
    try:
        os.unlink(lock_path)
    except OSError:
        pass


def serve(config: dict, host: str = None, port: int = None, config_path: str = None,
          program_dir: str = None, also_config_path: str = None):
    app = AgentServer(config, config_path=config_path, program_dir=program_dir,
                      also_config_path=also_config_path)
    bind_host = host or config.get('server', {}).get('host', '127.0.0.1')
    # port=0 是显式要求系统分配临时端口，不能用 `port or ...` 当未传
    # 回落到 config 端口；只有 port=None 才读 config。
    bind_port = port if port is not None else int(
        config.get('server', {}).get('port', 8080))

    # 端口冲突时自动尝试递增端口（+1..+19），而不是直接崩溃
    # WinError 10048 = 地址已被使用 / WinError 10013 = 权限拒绝（Hyper-V 端口保留）
    # 例外：bind_port=0 只试一次（系统分配），递增会去试 1..19 特权端口。
    candidates = [0] if bind_port == 0 else range(bind_port, bind_port + 20)
    tried = []
    last_err = None
    server = None
    bound_port = None
    for p in candidates:
        try:
            server = AgentHTTPServer((bind_host, p), Handler)
            bound_port = p
            break
        except OSError as e:
            last_err = e
            tried.append(p)
            continue
    if server is None:
        if bind_port == 0:
            raise RuntimeError(
                f"系统分配临时端口失败（错误：{last_err}）。"
                f"请用 --port 指定其他端口。已尝试：{tried}")
        raise RuntimeError(
            f"端口 {bind_port}-{bind_port + 19} 全部不可用（最后一次错误：{last_err}）。"
            f"请用 --port 指定其他端口，或关闭占用端口的程序。已尝试：{tried}")
    # 0 代表系统分配临时端口：横幅与实例锁都要记实际端口，不是 0。
    bound_port = server.server_address[1]
    # 绑上端口后再拿实例锁：锁里记实际端口，探活才能找到这台；
    # 若已有活实例，关掉刚绑的 server 再拒绝，不留第二个进程。
    try:
        app._instance_lock_path = _acquire_instance_lock(
            app.ws.root, bind_host, bound_port)
    except RuntimeError:
        try:
            server.server_close()
        except Exception:
            pass
        raise
    if getattr(app, '_instance_lock_path', None):
        # 锁心跳线程（daemon，随进程走；正常退出删锁，utime 报错自跳过）
        threading.Thread(target=_lock_heartbeat_loop,
                         args=(app._instance_lock_path,),
                         name='instance-lock-heartbeat', daemon=True).start()
    server.agent_server = app
    app._httpd = server
    app._bind_host = bind_host
    app._bind_port = bound_port
    app.start_exit_watchdog()
    if bind_port and bound_port != bind_port:
        print(f"[WARN] 端口 {bind_port} 被占用，已改用 {bound_port}")
    _print_banner(app, bind_host, bound_port)
    return server


def _print_banner(app, host: str, port: int):
    lan = host not in ('127.0.0.1', 'localhost', '::1')
    local = f"http://{'127.0.0.1' if lan else host}:{port}/"
    print("─" * 58)
    print(f"  工作台已启动   {local}")
    if lan:
        import socket as _s
        ips = []
        try:
            for info in _s.getaddrinfo(_s.gethostname(), None, _s.AF_INET):
                ip = info[4][0]
                if ip not in ips and not ip.startswith('127.'):
                    ips.append(ip)
        except Exception:
            pass
        for ip in ips:
            print(f"  局域网访问     http://{ip}:{port}/")
        if app.auth_required:
            print(f"  访问令牌       {app.access_token}")
            print(f"  （也保存在 {app.ws.root / '.agent' / 'access_token'}）")
    print(f"  工作台目录     {app.ws.root}")
    print(f"  模型           {app.config.get('model', {}).get('name', '')} @ "
          f"{app.config.get('model', {}).get('base_url', '')}")
    print("─" * 58)
