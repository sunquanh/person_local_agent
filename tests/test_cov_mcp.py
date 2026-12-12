# -*- coding: utf-8 -*-
"""MCP 客户端补测试：假 MCP server 子进程（stdio JSON-RPC）真握手。

覆盖 agent/mcp.py：render_content 降级、握手/工具/资源/提示词、
业务错误不重试、超时不重启、进程退出自动重启一次、Manager 配置启停。
只用临时目录与本机子进程，不联网、不碰真实工作区。
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent.mcp import McpError, McpManager, McpServer, render_content  # noqa: E402

FAKE_SERVER = r'''
import json, sys, time
mode = sys.argv[1] if len(sys.argv) > 1 else 'ok'
counter = sys.argv[2] if len(sys.argv) > 2 else ''
def bump():
    if counter:
        try:
            n = int(open(counter).read() or 0)
        except Exception:
            n = 0
        open(counter, 'w').write(str(n + 1))
def send(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + '\n')
    sys.stdout.flush()
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get('method')
    mid = msg.get('id')
    if mid is None:
        continue  # notification
    if mode == 'garbage' and method == 'initialize':
        sys.stdout.write('这不是 JSON 的日志行\n')
        send({'jsonrpc': '2.0', 'method': 'notifications/progress',
              'params': {}})
        sys.stdout.flush()
    if method == 'initialize':
        if mode == 'hang_init':
            time.sleep(5)
            send({'jsonrpc': '2.0', 'id': mid, 'result': {}})
        elif mode == 'init_error':
            send({'jsonrpc': '2.0', 'id': mid,
                  'error': {'code': -32000, 'message': '拒绝握手'}})
        else:
            send({'jsonrpc': '2.0', 'id': mid,
                  'result': {'protocolVersion': '2024-11-05'}})
    elif method == 'tools/list':
        send({'jsonrpc': '2.0', 'id': mid, 'result': {'tools': [
            {'name': 'echo', 'description': '回声 ' + 'x' * 300,
             'inputSchema': {'type': 'object',
                             'properties': {'text': {'type': 'string'}}}},
            {'name': '', 'description': '无名工具应被跳过'},
            {'name': 'boom', 'description': '业务错误'},
            {'name': 'iserr', 'description': 'isError 结果'},
            {'name': 'big', 'description': '超长结果'},
            {'name': 'slow', 'description': '慢工具'},
            {'name': 'die', 'description': '调用即退出'},
        ]}})
    elif method in ('resources/list', 'prompts/list'):
        if mode == 'no_optional':
            send({'jsonrpc': '2.0', 'id': mid,
                  'error': {'code': -32601, 'message': 'method not found'}})
        elif method == 'resources/list':
            send({'jsonrpc': '2.0', 'id': mid, 'result': {'resources': [
                {'uri': 'file:///a.txt', 'name': 'a', 'mimeType': 'text/plain'},
                {'uri': 'file:///b.bin', 'name': 'b'},
            ]}})
        else:
            send({'jsonrpc': '2.0', 'id': mid, 'result': {'prompts': [
                {'name': 'greet', 'description': '问候 ' + 'y' * 200}]}})
    elif method == 'resources/read':
        uri = (msg.get('params') or {}).get('uri', '')
        if uri.endswith('.bin'):
            contents = [{'blob': 'QUJD', 'mimeType': 'application/octet-stream'},
                        'not-a-dict', {}]
        elif uri.endswith('big'):
            contents = [{'text': '资' * 20000}]
        elif uri.endswith('empty'):
            contents = []
        else:
            contents = [{'text': '资源正文'}, {'text': '第二段'}]
        send({'jsonrpc': '2.0', 'id': mid, 'result': {'contents': contents}})
    elif method == 'prompts/get':
        if (msg.get('params') or {}).get('name') == 'big':
            send({'jsonrpc': '2.0', 'id': mid, 'result': {'messages': [
                {'content': {'type': 'text', 'text': '提' * 20000}}]}})
            continue
        send({'jsonrpc': '2.0', 'id': mid, 'result': {'messages': [
            {'content': {'type': 'text', 'text': '你好，世界'}},
            {'content': {'type': 'image', 'data': 'xx'}},
            {'content': '纯字符串内容'},
            {'content': {'type': 'text', 'text': ''}},
        ]}})
    elif method == 'tools/call':
        params = msg.get('params') or {}
        tool = params.get('name')
        args = params.get('arguments') or {}
        bump()
        if tool == 'die':
            sys.stderr.write('die 工具故意退出\n')
            sys.stderr.flush()
            sys.exit(3)
        if tool == 'slow':
            time.sleep(5)
        if tool == 'boom':
            send({'jsonrpc': '2.0', 'id': mid,
                  'error': {'code': -32602, 'message': '参数不对'}})
        elif tool == 'iserr':
            send({'jsonrpc': '2.0', 'id': mid, 'result': {
                'isError': True,
                'content': [{'type': 'text', 'text': '工具内部失败'}]}})
        elif tool == 'big':
            send({'jsonrpc': '2.0', 'id': mid, 'result': {'content': [
                {'type': 'text', 'text': '长' * 20000}]}})
        else:
            send({'jsonrpc': '2.0', 'id': mid, 'result': {'content': [
                {'type': 'text',
                 'text': 'echo:' + str(args.get('text', ''))}]}})
    else:
        send({'jsonrpc': '2.0', 'id': mid,
              'error': {'code': -32601, 'message': 'unknown ' + str(method)}})
'''


def _wait_status(server, want, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if server.status == want:
            return True
        time.sleep(0.02)
    return False


class _McpBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.script = self.tmp / 'fake_mcp.py'
        self.script.write_text(FAKE_SERVER, encoding='utf-8')
        self.counter = self.tmp / 'counter.txt'
        self._servers = []
        self.addCleanup(self._stop_all)

    def _stop_all(self):
        for s in self._servers:
            try:
                s.stop()
            except Exception:
                pass

    def _cfg(self, name='fake', mode='ok', **kw):
        cfg = {'name': name, 'command': sys.executable,
               'args': [str(self.script), mode, str(self.counter)],
               'timeout': 5}
        cfg.update(kw)
        return cfg

    def _server(self, mode='ok', **kw):
        s = McpServer(self._cfg(mode=mode, **kw))
        self._servers.append(s)
        return s

    def _connected(self, mode='ok', **kw):
        s = self._server(mode=mode, **kw)
        self.assertTrue(s.start(), s.error)
        self.assertEqual(s.status, 'connected')
        return s

    def _count(self):
        try:
            return int(self.counter.read_text() or 0)
        except Exception:
            return 0


class TestRenderContent(unittest.TestCase):
    def test_all_content_types(self):
        out = render_content([
            {'type': 'text', 'text': '你好'},
            {'type': 'text', 'text': ''},          # 空文本被过滤
            {'type': 'image', 'data': 'abcd', 'mimeType': 'image/png'},
            {'type': 'resource_link', 'uri': 'file:///x'},
            {'resource': {'uri': 'file:///y'}},
            {'type': 'audio'},
            '裸字符串',
            42,
        ])
        self.assertIn('你好', out)
        self.assertIn('[图片 image/png，4 字符 base64', out)
        self.assertIn('[资源：', out)
        self.assertIn('[不支持的内容类型: audio]', out)
        self.assertIn('裸字符串', out)
        self.assertIn('42', out)
        self.assertNotIn('\n\n', out)

    def test_empty_and_none(self):
        self.assertEqual(render_content(None), '')
        self.assertEqual(render_content([]), '')

    def test_error_business_flag(self):
        self.assertFalse(McpError('x').business)
        self.assertTrue(McpError('x', business=True).business)


class TestMcpServerConfig(_McpBase):
    def test_cfg_defaults_and_coercion(self):
        s = McpServer({'name': '  ', 'command': ' cmd ', 'args': [1, 'a'],
                       'env': {'K': 3}, 'timeout': 0})
        self.assertEqual(s.name, 'unnamed')
        self.assertEqual(s.command, 'cmd')
        self.assertEqual(s.args, ['1', 'a'])
        self.assertEqual(s.env, {'K': '3'})
        self.assertEqual(s.timeout, 20.0)   # 0 回落默认
        self.assertTrue(s.enabled)
        self.assertEqual(s.status, 'stopped')
        s2 = McpServer(None)
        self.assertEqual(s2.name, 'unnamed')
        self.assertFalse(McpServer({'enabled': False}).enabled)

    def test_start_without_command(self):
        s = McpServer({'name': 'x'})
        self.assertFalse(s.start())
        self.assertEqual(s.status, 'error')
        self.assertIn('未配置 command', s.error)

    def test_start_bad_command(self):
        s = McpServer({'name': 'x',
                       'command': str(self.tmp / '不存在的可执行文件')})
        self.assertFalse(s.start())
        self.assertEqual(s.status, 'error')
        self.assertIn('启动失败', s.error)

    def test_status_dict_masks_env_and_truncates(self):
        s = self._connected(env={'SECRET_KEY': 'shhh'})
        d = s.status_dict()
        self.assertEqual(d['env'], {'SECRET_KEY': '已设置（脱敏）'})
        self.assertNotIn('shhh', json.dumps(d, ensure_ascii=False))
        echo = [t for t in d['tools'] if t['name'] == 'echo'][0]
        self.assertLessEqual(len(echo['description']), 200)
        self.assertEqual(d['resources'][0]['uri'], 'file:///a.txt')
        self.assertLessEqual(len(d['prompts'][0]['description']), 120)
        self.assertEqual(d['status'], 'connected')


class TestMcpHandshake(_McpBase):
    def test_handshake_lists_tools_resources_prompts(self):
        s = self._connected()
        names = [t['name'] for t in s.tools]
        self.assertIn('echo', names)
        self.assertEqual(len(s.resources), 2)
        self.assertEqual(s.prompts[0]['name'], 'greet')

    def test_optional_capabilities_missing_still_connects(self):
        s = self._connected(mode='no_optional')
        self.assertEqual(s.resources, [])
        self.assertEqual(s.prompts, [])
        self.assertTrue(s.tools)

    def test_garbage_and_notification_lines_ignored(self):
        s = self._connected(mode='garbage')
        self.assertEqual(s.call('echo', {'text': 'hi'}), 'echo:hi')

    def test_init_error_marks_error_and_stops(self):
        s = self._server(mode='init_error')
        self.assertFalse(s.start())
        self.assertEqual(s.status, 'error')
        self.assertIn('拒绝握手', s.error)
        self.assertIsNone(s.proc)

    def test_stop_clears_tools_unless_silent(self):
        s = self._connected()
        s.stop(silent=True)
        self.assertTrue(s.tools)          # silent 保留工具列表（握手失败路径用）
        s2 = self._connected()
        s2.stop()
        self.assertEqual(s2.tools, [])
        self.assertEqual(s2.status, 'stopped')

    def test_write_when_not_connected_raises(self):
        s = self._server()
        with self.assertRaises(McpError) as cm:
            s._write({'jsonrpc': '2.0'})
        self.assertIn('未连接', str(cm.exception))


class TestMcpCall(_McpBase):
    def test_call_echo(self):
        s = self._connected()
        self.assertEqual(s.call('echo', {'text': '中文'}), 'echo:中文')
        self.assertEqual(s.call('echo', None), 'echo:')

    def test_call_is_error_prefix(self):
        s = self._connected()
        out = s.call('iserr', {})
        self.assertTrue(out.startswith('❌ MCP 返回错误：'), out)
        self.assertIn('工具内部失败', out)

    def test_call_truncates_long_result(self):
        s = self._connected()
        out = s.call('big', {})
        self.assertIn('已截断，共 20000 字符', out)
        self.assertLess(len(out), 12100)

    def test_business_error_not_retried(self):
        s = self._connected()
        before = self._count()
        with self.assertRaises(McpError) as cm:
            s.call('boom', {})
        self.assertTrue(cm.exception.business)
        self.assertIn('参数不对', str(cm.exception))
        # 业务错误只调一次：非幂等工具不能执行两遍
        self.assertEqual(self._count(), before + 1)
        self.assertEqual(s.status, 'connected')

    def test_timeout_not_restarted(self):
        s = self._connected(timeout=1)
        proc = s.proc
        with self.assertRaises(McpError) as cm:
            s.call('slow', {})
        self.assertIn('超时', str(cm.exception))
        self.assertIs(s.proc, proc)   # 超时不重启（可能真在长跑）

    def test_process_exit_auto_restarts_once_and_retries(self):
        # die 工具每次都退出：重启后重试仍退出 -> 抛错，但证明走了重启路径
        s = self._connected()
        first_proc = s.proc
        with self.assertRaises(McpError) as cm:
            s.call('die', {})
        self.assertIn('进程已退出', str(cm.exception))
        self.assertIsNot(s.proc, first_proc)
        self.assertEqual(self._count(), 2)   # 原调用 + 重启后重试各一次

    def test_call_when_stopped_auto_starts(self):
        s = self._server()
        self.assertEqual(s.status, 'stopped')
        self.assertEqual(s.call('echo', {'text': 'x'}), 'echo:x')
        self.assertEqual(s.status, 'connected')

    def test_call_unstartable_raises_with_reason(self):
        s = McpServer({'name': 'bad', 'command': ''})
        with self.assertRaises(McpError) as cm:
            s.call('echo', {})
        self.assertIn('连接失败', str(cm.exception))
        self.assertIn('未配置 command', str(cm.exception))

    def test_read_resource_text_blob_empty(self):
        s = self._connected()
        self.assertEqual(s.read_resource('file:///a.txt'), '资源正文\n第二段')
        blob = s.read_resource('file:///b.bin')
        self.assertIn('二进制资源', blob)
        self.assertIn('4 字符 base64', blob)
        self.assertEqual(s.read_resource('file:///empty'), '（资源内容为空）')

    def test_get_prompt_mixed_content(self):
        s = self._connected()
        out = s.get_prompt('greet', {'who': 'x'})
        self.assertIn('你好，世界', out)
        self.assertIn('[image]', out)
        self.assertIn('纯字符串内容', out)


class TestMcpManager(_McpBase):
    def setUp(self):
        super().setUp()
        self.mgr = McpManager()
        self.addCleanup(self.mgr.stop_all)

    def _configure_connected(self, **kw):
        servers = self.mgr.configure([self._cfg(**kw)])
        self.assertEqual(len(servers), 1)
        self.assertTrue(_wait_status(servers[0], 'connected'),
                        servers[0].error)
        return servers[0]

    def test_configure_connects_and_tool_specs(self):
        self._configure_connected()
        specs = self.mgr.tool_specs()
        names = [n for n, _d, _p, _f in specs]
        self.assertIn('mcp__fake__echo', names)
        self.assertNotIn('mcp__fake__', names)   # 无名工具跳过
        echo = [x for x in specs if x[0] == 'mcp__fake__echo'][0]
        self.assertLessEqual(len(echo[1]), 500)
        self.assertEqual(echo[2]['type'], 'object')
        result = echo[3]({'text': '经注册表'})
        self.assertEqual(result.text, 'echo:经注册表')
        self.assertTrue(result.ok)

    def test_tool_spec_fn_wraps_mcp_error(self):
        self._configure_connected()
        boom = [x for x in self.mgr.tool_specs()
                if x[0] == 'mcp__fake__boom'][0]
        result = boom[3]({})
        self.assertFalse(result.ok)
        self.assertIn('参数不对', result.text)

    def test_status_sorted_and_masked(self):
        self.mgr.configure([self._cfg(name='zeta', enabled=False),
                            self._cfg(name='alpha', enabled=False)])
        st = self.mgr.status()
        self.assertEqual([x['name'] for x in st], ['alpha', 'zeta'])
        # disabled 不拉起进程
        self.assertTrue(all(x['status'] == 'stopped' for x in st))
        self.assertEqual(self.mgr.tool_specs(), [])

    def test_configure_removes_dropped_server(self):
        s = self._configure_connected()
        self.mgr.configure([])
        self.assertEqual(self.mgr.status(), [])
        self.assertEqual(s.status, 'stopped')

    def test_configure_same_sig_keeps_connection(self):
        s = self._configure_connected()
        proc = s.proc
        again = self.mgr.configure([self._cfg(timeout=9)])
        self.assertIs(again[0], s)
        self.assertIs(s.proc, proc)      # 同签名不重连
        self.assertEqual(s.timeout, 9.0)  # 但 timeout 更新

    def test_configure_same_sig_disable_stops(self):
        s = self._configure_connected()
        self.mgr.configure([self._cfg(enabled=False)])
        self.assertFalse(s.enabled)
        self.assertIsNone(s.proc)

    def test_configure_changed_command_replaces(self):
        s = self._configure_connected()
        servers = self.mgr.configure(
            [self._cfg(mode='no_optional')])
        self.assertIsNot(servers[0], s)
        self.assertTrue(_wait_status(servers[0], 'connected'))
        self.assertEqual(servers[0].resources, [])

    def test_configure_ignores_nameless(self):
        self.assertEqual(self.mgr.configure([{'command': 'x'}, None, {}]), [])

    def test_read_resource_and_prompt_via_manager(self):
        self._configure_connected()
        self.assertEqual(self.mgr.read_resource('fake', 'file:///a.txt'),
                         '资源正文\n第二段')
        self.assertIn('你好', self.mgr.get_prompt('fake', 'greet'))
        with self.assertRaises(McpError):
            self.mgr.read_resource('不存在', 'file:///a.txt')
        with self.assertRaises(McpError):
            self.mgr.get_prompt('不存在', 'greet')

    def test_restart_named_and_all(self):
        s = self._configure_connected()
        self.assertTrue(self.mgr.restart('fake'))
        self.assertEqual(s.status, 'connected')
        self.assertTrue(self.mgr.restart())          # 全部
        self.assertTrue(self.mgr.restart('不存在'))  # 无目标视为成功

    def test_restart_disabled_skipped(self):
        self.mgr.configure([self._cfg(enabled=False)])
        self.assertTrue(self.mgr.restart('fake'))
        self.assertEqual(self.mgr.status()[0]['status'], 'stopped')

    def test_stop_all_clears(self):
        self._configure_connected()
        self.mgr.stop_all()
        self.assertEqual(self.mgr.status(), [])


class TestMcpInternals(_McpBase):
    def test_request_unknown_method_business_error(self):
        s = self._connected()
        with self.assertRaises(McpError) as cm:
            s._request('nope/method', {}, 5)
        self.assertTrue(cm.exception.business)
        self.assertIn('unknown', str(cm.exception))

    def test_try_list_failure_returns_empty(self):
        s = self._connected(mode='no_optional')
        self.assertEqual(s._try_list('resources/list', 'resources'), [])

    def test_read_loop_marks_connected_server_error_on_exit(self):
        s = self._connected()
        s.proc.kill()
        self.assertTrue(_wait_status(s, 'error'))
        self.assertIn('进程已退出', s.error)

    def test_stderr_tail_in_exit_error(self):
        s = self._connected()
        with self.assertRaises(McpError) as cm:
            s._request('tools/call', {'name': 'die', 'arguments': {}}, 5)
        self.assertIn('die 工具故意退出', str(cm.exception))

    def test_start_unexpected_exception_not_stuck_starting(self):
        s = self._server()
        with mock.patch.object(McpServer, '_request',
                               side_effect=RuntimeError('意外')):
            self.assertFalse(s.start())
        self.assertEqual(s.status, 'error')
        self.assertIn('初始化异常', s.error)

    def test_env_passed_to_child(self):
        # env 里的值应进子进程：用 echo 工具回显不了 env，
        # 改用启动即把 env 写进 counter 文件的脚本验证
        script = self.tmp / 'env_mcp.py'
        script.write_text(
            "import os, sys\n"
            "open(sys.argv[1], 'w').write(os.environ.get('MY_MARK', ''))\n"
            "sys.argv = [sys.argv[0], 'ok', '']\n"
            + FAKE_SERVER,
            encoding='utf-8')
        out = self.tmp / 'env_out.txt'
        s = McpServer({'name': 'envtest', 'command': sys.executable,
                       'args': [str(script), str(out)],
                       'env': {'MY_MARK': '标记值'}, 'timeout': 5})
        self._servers.append(s)
        self.assertTrue(s.start(), s.error)
        self.assertEqual(out.read_text(encoding='utf-8'), '标记值')


class TestMcpEdgeBranches(_McpBase):
    def test_handshake_timeout_error_has_retry_hint(self):
        s = self._server(mode='hang_init', timeout=1)
        self.assertFalse(s.start())
        self.assertEqual(s.status, 'error')
        self.assertIn('超时', s.error)
        self.assertIn('重连', s.error)

    def test_read_resource_and_prompt_truncate(self):
        s = self._connected()
        out = s.read_resource('file:///big')
        self.assertIn('已截断，共 20000 字符', out)
        out = s.get_prompt('big')
        self.assertIn('已截断', out)
        self.assertLess(len(out), 12100)

    def test_stop_falls_back_to_kill(self):
        s = self._server()
        proc = mock.Mock()
        proc.stdin.close.side_effect = OSError('已关')
        proc.terminate.side_effect = RuntimeError('terminate 失败')
        s.proc = proc
        s.status = 'connected'
        s.stop()
        proc.kill.assert_called_once()
        self.assertIsNone(s.proc)
        self.assertEqual(s.status, 'stopped')

    def test_read_loops_without_proc_return(self):
        s = self._server()
        s.proc = None
        s._read_loop()      # 无进程直接返回，不抛
        s._drain_stderr()
        self.assertEqual(list(s._stderr_tail), [])

    def test_write_oserror_wrapped(self):
        s = self._server()
        proc = mock.Mock()
        proc.stdin.write.side_effect = OSError('管道破裂')
        s.proc = proc
        with self.assertRaises(McpError) as cm:
            s._write({'jsonrpc': '2.0'})
        self.assertIn('写入失败', str(cm.exception))

    def test_request_when_proc_stopped_mid_wait(self):
        s = self._connected()
        real_write = s._write

        def write_then_stop(msg):
            real_write(msg)
            s.proc = None   # 等待期间进程被停掉
        with mock.patch.object(s, '_write', side_effect=write_then_stop):
            with self.assertRaises(McpError) as cm:
                s._request('tools/call',
                           {'name': 'slow', 'arguments': {}}, 5)
        self.assertIn('进程已停止', str(cm.exception))

    def test_call_restart_failure_reports_both(self):
        s = self._connected()
        with mock.patch.object(
                s, '_request',
                side_effect=McpError('进程已退出')), \
                mock.patch.object(s, 'start', return_value=False):
            s.error = '拉不起来'
            with self.assertRaises(McpError) as cm:
                s.call('echo', {})
        self.assertIn('重启失败: 拉不起来', str(cm.exception))

    def test_configure_same_sig_reconnects_when_disconnected(self):
        mgr = McpManager()
        self.addCleanup(mgr.stop_all)
        servers = mgr.configure([self._cfg(enabled=False)])
        s = servers[0]
        self.assertEqual(s.status, 'stopped')
        mgr.configure([self._cfg(enabled=True)])   # 同签名、未连接 -> 后台拉起
        self.assertTrue(_wait_status(s, 'connected'), s.error)


if __name__ == '__main__':
    unittest.main()
