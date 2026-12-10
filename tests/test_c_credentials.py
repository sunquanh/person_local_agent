# -*- coding: utf-8 -*-
"""C 批 3：跨机加密凭证（往返/错口令/篡改/迁移/明文不外泄）。"""
import base64
import copy
import json
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent import credentials as cred  # noqa: E402
from server.httpd import AgentServer  # noqa: E402

SECRET = 'sk-plain-secret-xyz-123'
PW = 'correct horse battery'


class TestCrypto(unittest.TestCase):
    def test_roundtrip(self):
        doc = cred.encrypt_credentials(
            {'model.api_key': SECRET, 'mcp.a.env.K': 'v1'}, PW)
        self.assertNotIn(SECRET, json.dumps(doc))
        self.assertEqual(cred.decrypt_credentials(doc, PW),
                         {'model.api_key': SECRET, 'mcp.a.env.K': 'v1'})

    def test_wrong_passphrase(self):
        doc = cred.encrypt_credentials({'a': 'b'}, PW)
        with self.assertRaises(cred.CredentialsError):
            cred.decrypt_credentials(doc, 'wrong passphrase')

    def test_tamper_detected(self):
        doc = cred.encrypt_credentials({'a': SECRET}, PW)
        for mutate in (
                lambda d: d.update(ciphertext=base64.b64encode(
                    bytes([base64.b64decode(d['ciphertext'])[0] ^ 1])
                    + base64.b64decode(d['ciphertext'])[1:]).decode()),
                lambda d: d['kdf'].update(n=16384),          # 头部篡改
                # 算法名冒充/降级（与当前算法互换，两种环境都成立）
                lambda d: d['cipher'].update(
                    name='hmac-sha256-ctr-etm'
                    if d['cipher']['name'] == 'aes-256-gcm'
                    else 'aes-256-gcm'),
        ):
            d2 = copy.deepcopy(doc)
            mutate(d2)
            with self.assertRaises(cred.CredentialsError):
                cred.decrypt_credentials(d2, PW)

    def test_kdf_params_capped_by_total_work(self):
        # 复审 B2：恶意文件把 KDF 参数拉满，解锁必须快速抛
        # CredentialsError，不能裸 ValueError（500）或烧几十倍 CPU。
        doc = cred.encrypt_credentials({'a': 'b'}, PW)
        for n, r, p in ((2 ** 20, 32, 16),   # 单参数全拉满
                        (2 ** 20, 8, 1),     # 旧版在此裸抛 ValueError
                        (32768, 8, 16),      # 内存合格、工作量超限
                        (131072, 16, 1)):    # 工作量合格、内存超限
            d2 = copy.deepcopy(doc)
            d2['kdf'].update(n=n, r=r, p=p)
            with self.assertRaises(cred.CredentialsError) as cm:
                cred.decrypt_credentials(d2, PW)
            self.assertIn('KDF 参数异常', str(cm.exception))

    def test_derive_bare_valueerror_converted(self):
        doc = cred.encrypt_credentials({'a': 'b'}, PW)
        with mock.patch.object(cred.hashlib, 'scrypt',
                               side_effect=ValueError(
                                   'memory limit exceeded')):
            with self.assertRaises(cred.CredentialsError):
                cred.decrypt_credentials(doc, PW)

    def test_short_passphrase_refused(self):
        with self.assertRaises(cred.CredentialsError):
            cred.encrypt_credentials({'a': 'b'}, 'short')

    def test_file_roundtrip_and_meta(self):
        tmp = Path(tempfile.mkdtemp())
        path = tmp / 'credentials.enc.json'
        meta = cred.save_credentials(path, {'model.api_key': SECRET}, PW)
        self.assertNotIn(SECRET, path.read_text(encoding='utf-8'))
        self.assertEqual(cred.load_credentials(path, PW),
                         {'model.api_key': SECRET})
        m = cred.credentials_meta(path)
        self.assertTrue(m['exists'])
        self.assertEqual(m['algorithm'], meta['algorithm'])


@unittest.skipUnless(cred.cryptography_available(),
                     '未装 cryptography，AES-GCM 路径跳过')
class TestAesGcm(unittest.TestCase):
    def test_aes_gcm_roundtrip_and_tamper(self):
        doc = cred.encrypt_credentials({'model.api_key': SECRET}, PW)
        self.assertEqual(doc['cipher']['name'], 'aes-256-gcm')
        self.assertNotIn(SECRET, json.dumps(doc))
        self.assertEqual(cred.decrypt_credentials(doc, PW),
                         {'model.api_key': SECRET})
        with self.assertRaises(cred.CredentialsError):
            cred.decrypt_credentials(doc, 'wrong passphrase')
        # 密文篡改检出
        d2 = copy.deepcopy(doc)
        raw = bytearray(base64.b64decode(d2['ciphertext']))
        raw[0] ^= 1
        d2['ciphertext'] = base64.b64encode(bytes(raw)).decode()
        with self.assertRaises(cred.CredentialsError):
            cred.decrypt_credentials(d2, PW)
        # 降级冒充：改成标准库算法名 + 伪造 tag，头部认证须拦下
        d3 = copy.deepcopy(doc)
        d3['cipher']['name'] = 'hmac-sha256-ctr-etm'
        d3['tag'] = base64.b64encode(b'\x00' * 32).decode()
        with self.assertRaises(cred.CredentialsError):
            cred.decrypt_credentials(d3, PW)


def _cfg(root):
    return {
        'model': {'base_url': 'http://127.0.0.1:9/v1',
                  'api_key': SECRET, 'name': 'm1'},
        'workspace': {'root': str(root)},
        'server': {'host': '127.0.0.1', 'port': 8080, 'auto_exit': False},
        'limits': {}, 'memory': {}, 'prompt': {}, 'security': {},
        'logging': {}, 'credentials': {'file': ''},
        'mcp': {'servers': [{'name': 'demo', 'command': 'true',
                             'args': [], 'env': {'TOKEN': 'mcp-secret-9'},
                             'enabled': False, 'timeout': 5}]},
    }


class TestMigration(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.ws = self.tmp / 'ws'
        cfg_path = self.ws / '.agent' / 'config.json'
        cfg_path.parent.mkdir(parents=True)
        cfg_path.write_text(json.dumps(_cfg(self.ws)), encoding='utf-8')
        self.cfg_path = cfg_path
        # MCP manager 是全局单例：迁移/解锁会 configure，测试里打桩
        patcher = mock.patch('agent.mcp.manager')
        self.mcp = patcher.start()
        self.addCleanup(patcher.stop)
        self.app = AgentServer(_cfg(self.ws), config_path=str(cfg_path),
                               program_dir=str(self.tmp))

    def tearDown(self):
        try:
            self.app.batch.close()
            self.app.rag.close()
        except Exception:
            pass

    def test_migrate_success_removes_from_config(self):
        with self.assertLogs('agent', level='INFO') as logs:
            status = self.app.migrate_credentials(PW)
        self.assertNotIn(SECRET, '\n'.join(logs.output))
        self.assertNotIn('mcp-secret-9', '\n'.join(logs.output))
        self.assertNotIn(SECRET, json.dumps(status))
        self.assertEqual(sorted(status['migrated_keys']),
                         ['mcp.demo.env.TOKEN', 'model.api_key'])
        on_disk = self.cfg_path.read_text(encoding='utf-8')
        self.assertNotIn(SECRET, on_disk)
        self.assertEqual(json.loads(on_disk)['model']['api_key'], '')
        self.assertEqual(
            json.loads(on_disk)['mcp']['servers'][0]['env'], {})
        # 运行时仍生效（内存值），且 MCP 运行时 env 能拿到
        self.assertEqual(self.app._api_key_plain, SECRET)
        rt = self.app._servers_for_runtime(
            self.app.config['mcp']['servers'])
        self.assertEqual(rt[0]['env']['TOKEN'], 'mcp-secret-9')
        # 锁定后 key 清除；错口令解锁失败；对口令恢复
        self.app.lock_credentials()
        self.assertEqual(self.app._api_key_plain, '')
        with self.assertRaises(cred.CredentialsError):
            self.app.unlock_credentials('wrong passphrase')
        self.app.unlock_credentials(PW)
        self.assertEqual(self.app._api_key_plain, SECRET)

    def test_migrate_failure_keeps_config(self):
        # 先建一个口令不同的加密文件，迁移时口令对不上 -> config 不动
        cred.save_credentials(self.app._credentials_path(),
                              {'old': 'x'}, 'another passphrase')
        before = self.cfg_path.read_bytes()
        with self.assertRaises(cred.CredentialsError):
            self.app.migrate_credentials(PW)
        self.assertEqual(self.cfg_path.read_bytes(), before)
        self.assertEqual(self.app._api_key_plain, SECRET)

    def test_status_never_contains_values(self):
        self.app.migrate_credentials(PW)
        blob = json.dumps(self.app.credentials_status())
        self.assertNotIn(SECRET, blob)
        self.assertNotIn('mcp-secret-9', blob)
        self.assertIn('model.api_key', blob)   # 只回键名


if __name__ == '__main__':
    unittest.main()
