# -*- coding: utf-8 -*-
"""工作台模型补测试：路径白名单/快照撤销/版本/diff/产物找回。

覆盖 agent/workspace.py。只用临时目录；符号链接用例在无权限环境 skip。
"""
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import sys
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent.workspace import (  # noqa: E402
    SessionCtx, Workspace, _decode_text, _diff_payload, _diff_side,
    sanitize_slug)


class _WsBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.ws = Workspace(str(self.tmp / 'ws'))
        self.ctx = SessionCtx('sess-ws-1234', '我的会话/标题', '2026-12-12')
        self.ws.set_session(self.ctx)

    def write(self, rel, content):
        real, real_rel = self.ws.resolve_write(rel)
        real.write_text(content, encoding='utf-8')
        return real, real_rel


class TestPureFunctions(unittest.TestCase):
    def test_sanitize_slug(self):
        self.assertEqual(sanitize_slug('正常标题', 'fb'), '正常标题')
        self.assertEqual(sanitize_slug('a/b:c*d?e', 'fb'), 'a_b_c_d_e')
        self.assertEqual(sanitize_slug('  ...  ', 'fb'), 'fb')
        self.assertEqual(sanitize_slug('', 'fb'), 'fb')
        self.assertEqual(sanitize_slug(None, 'fb'), 'fb')
        self.assertEqual(len(sanitize_slug('长' * 100, 'fb')), 40)

    def test_decode_text(self):
        self.assertEqual(_decode_text('中文'.encode('utf-8')), '中文')
        self.assertEqual(_decode_text('中文'.encode('gbk')), '中文')
        self.assertIsNone(_decode_text(b'\xff\xfe\x00\x01\x80\x81'))

    def test_diff_payload_text_binary_truncate(self):
        d = _diff_payload('a\nb\nc\n'.encode(), 'a\nB\nc\nd\n'.encode())
        self.assertFalse(d['binary'])
        self.assertEqual(d['added'], 2)     # B 和 d
        self.assertEqual(d['removed'], 1)   # b
        tags = [line['t'] for line in d['lines']]
        self.assertIn('+', tags)
        self.assertIn('-', tags)
        d = _diff_payload(b'\xff\x00\x01', b'\xff\x00\x02\x03')
        self.assertTrue(d['binary'])
        self.assertEqual((d['size_before'], d['size_after']), (3, 4))
        old = '\n'.join(f'行{i}' for i in range(1000)).encode()
        new = '\n'.join(f'改{i}' for i in range(1000)).encode()
        d = _diff_payload(old, new)
        self.assertTrue(d['truncated'])
        self.assertLessEqual(len(d['lines']), 400)

    def test_diff_side_fold_and_kinds(self):
        old = '\n'.join(['头'] + [f'同{i}' for i in range(30)] + ['旧尾'])
        new = '\n'.join(['头'] + [f'同{i}' for i in range(30)] + ['新尾'])
        d = _diff_side(old, new)
        self.assertEqual(d['folds'], 1)     # 长未改区段折叠
        fold = [r for r in d['rows'] if r['t'] == '≋'][0]
        self.assertEqual(fold['n'], 25)     # equal 块 31 行 - 两端各 3 行上下文
        self.assertTrue(any(r['t'] == '~' for r in d['rows']))
        d = _diff_side('a\nb\n', 'a\nb\nc\n')
        self.assertTrue(any(r['t'] == '+' and r['r'] == 'c'
                            for r in d['rows']))
        d = _diff_side('a\nb\nc\n', 'a\n')
        self.assertTrue(any(r['t'] == '-' for r in d['rows']))
        self.assertFalse(d['truncated'])

    def test_diff_side_truncate_limit(self):
        old = '\n'.join(f'旧{i}' for i in range(100))
        new = '\n'.join(f'新{i}' for i in range(100))
        d = _diff_side(old, new, limit=10)
        self.assertTrue(d['truncated'])
        self.assertEqual(len(d['rows']), 10)


class TestWorkspaceInit(_WsBase):
    def test_dirs_created_and_ctx(self):
        for d in ('inputs', 'outputs', 'notes', '.agent'):
            self.assertTrue((self.ws.root / d).is_dir())
        self.assertEqual(self.ctx.slug, '我的会话_标题')
        self.ws.clear_session()
        self.assertIsNone(self.ws._ctx)
        with self.assertRaises(PermissionError):
            self.ws.resolve_write('outputs/x.md')   # 无会话上下文拒绝写

    def test_init_bad_root(self):
        blocker = self.tmp / 'file.txt'
        blocker.write_text('x')
        with self.assertRaises((PermissionError, ValueError, OSError)):
            Workspace(str(blocker / 'sub'))


class TestResolveWrite(_WsBase):
    def test_routes(self):
        _real, rel = self.write('outputs/a.md', 'x')
        self.assertEqual(rel, 'outputs/2026-12-12/我的会话_标题/a.md')
        self.assertEqual(self.ctx.aliases['outputs/a.md'], rel)
        _real, rel = self.write('bare.md', 'x')
        self.assertTrue(rel.endswith('/bare.md'))
        self.assertIn('outputs/bare.md', self.ctx.aliases)
        _real, rel = self.write('notes/知识.md', 'x')
        self.assertEqual(rel, 'notes/知识.md')
        _real, rel = self.write('sub/dir/deep.md', 'x')
        self.assertIn('sub/dir/deep.md', rel)

    def test_rejects(self):
        for bad in ('', '/abs/x.md', 'C:/x.md', '../x.md', 'outputs/../x.md',
                    'inputs/x.md', '.agent/x.md', '.hidden/x.md',
                    'outputs/.env', 'notes/secret.txt', 'outputs/id_rsa'):
            with self.assertRaises(PermissionError, msg=bad):
                self.ws.resolve_write(bad)

    def test_resolve_managed(self):
        real, rel = self.ws.resolve_managed('outputs/sub')
        self.assertEqual(rel, 'outputs/sub')
        with self.assertRaises(FileNotFoundError):
            self.ws.resolve_managed('outputs/不存在', must_exist=True)
        for bad in ('inputs/x', '../x', '/x', 'notes/.env', ''):
            with self.assertRaises(PermissionError, msg=bad):
                self.ws.resolve_managed(bad)

    def test_resolve_read_alias_outside_sensitive(self):
        real, _rel = self.write('outputs/read-me.md', '内容')
        self.assertEqual(self.ws.resolve_read('outputs/read-me.md'), real)
        outside = self.tmp / 'outside.txt'
        outside.write_text('外部', encoding='utf-8')
        self.assertEqual(self.ws.resolve_read(str(outside)),
                         outside.resolve())
        (self.ws.root / 'notes' / '.env').write_text('SECRET=1')
        with self.assertRaises(PermissionError):
            self.ws.resolve_read('notes/.env')
        with self.assertRaises(FileNotFoundError):
            self.ws.resolve_read('notes/不存在.txt')
        with self.assertRaises(IsADirectoryError):
            self.ws.resolve_read('notes')

    def test_is_sensitive(self):
        for name in ('.env', 'a.pem', 'id_rsa', 'my_secret.txt',
                     'credentials.json', '.git/config', 'wallet.dat'):
            self.assertTrue(self.ws.is_sensitive(name), name)
        for name in ('report.md', 'data.xlsx', 'notes.txt'):
            self.assertFalse(self.ws.is_sensitive(name), name)

    def test_symlink_rejected(self):
        target = self.tmp / 'outside-dir'
        target.mkdir()
        link = self.ws.root / 'notes' / 'linkdir'
        try:
            os.symlink(target, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest('当前环境不允许建符号链接')
        with self.assertRaises(PermissionError):
            self.ws.resolve_write('notes/linkdir/evil.md')
        with self.assertRaises(PermissionError):
            self.ws.resolve_managed('notes/linkdir/x')
        self.assertFalse((target / 'evil.md').exists())


class TestSnapshotUndo(_WsBase):
    def test_begin_end_undo_new_and_modified(self):
        self.write('notes/keep.txt', '原内容')
        turn = self.ws.begin_turn('sess-ws-1234', '100001')
        self.assertEqual(turn, '100001')
        self.ws.note_untracked('run_command')
        self.ws.note_untracked('run_command')   # 去重
        real_new, _ = self.write('notes/new.txt', '新增')
        real_keep, _ = self.write('notes/keep.txt', '改后')
        info = self.ws.end_turn()
        self.assertEqual(info['count'], 2)
        self.assertIn('limits', info)           # 外部命令限制明说
        turns = self.ws.list_turns('sess-ws-1234')
        self.assertEqual([t['turn'] for t in turns], ['100001'])
        diff = self.ws.turn_diff('sess-ws-1234', '100001')
        statuses = {f['rel']: f['status'] for f in diff['files']}
        self.assertEqual(statuses['notes/new.txt'], 'added')
        self.assertEqual(statuses['notes/keep.txt'], 'modified')
        result = self.ws.undo_turn('sess-ws-1234', '100001')
        self.assertFalse(result['refused'])
        self.assertEqual(result['removed'], 1)
        self.assertEqual(result['restored'], 1)
        self.assertFalse(real_new.exists())
        self.assertEqual(real_keep.read_text(encoding='utf-8'), '原内容')
        self.assertEqual(self.ws.list_turns('sess-ws-1234'), [])

    def test_nested_turn_reuses_outer(self):
        outer = self.ws.begin_turn('sess-ws-1234', '100002')
        inner = self.ws.begin_turn('sess-ws-1234', '999999')
        self.assertEqual(inner, outer)          # 嵌套复用外层快照
        self.write('notes/nested.txt', 'x')
        self.assertIsNone(self.ws.end_turn())   # 内层 end 不落 journal
        info = self.ws.end_turn()
        self.assertEqual(info['turn'], '100002')
        self.assertEqual(info['count'], 1)
        self.assertIsNone(self.ws.end_turn())   # 没 begin 就 end

    def test_end_turn_no_writes_none(self):
        self.ws.begin_turn('sess-ws-1234', '100003')
        self.assertIsNone(self.ws.end_turn())

    def test_undo_conflict_refused(self):
        self.write('notes/c.txt', '原')
        self.ws.begin_turn('sess-ws-1234', '100004')
        real, _ = self.write('notes/c.txt', '本轮改')
        self.ws.end_turn()
        real.write_text('用户后来又改了', encoding='utf-8')
        result = self.ws.undo_turn('sess-ws-1234', '100004')
        self.assertTrue(result['refused'])
        self.assertEqual(result['conflicts'], ['notes/c.txt'])
        self.assertEqual(real.read_text(encoding='utf-8'), '用户后来又改了')

    def test_undo_invalid_turn_and_missing(self):
        for bad in ('../..', 'abc', '', '12/34'):
            with self.assertRaises(ValueError, msg=bad):
                self.ws.undo_turn('sess-ws-1234', bad)
        with self.assertRaises(FileNotFoundError):
            self.ws.undo_turn('sess-ws-1234', '424242')
        with self.assertRaises(FileNotFoundError):
            self.ws.turn_diff('sess-ws-1234', '424242')

    def test_undo_tampered_journal_backup_name(self):
        self.write('notes/t.txt', '原')
        self.ws.begin_turn('sess-ws-1234', '100005')
        self.write('notes/t.txt', '改')
        self.ws.end_turn()
        journal = (self.ws.root / '.agent' / 'snapshots' / 'sess-ws-1234'
                   / '100005' / 'journal.json')
        data = json.loads(journal.read_text(encoding='utf-8'))
        data['entries'][0]['backup'] = '../../outside.bak'
        journal.write_text(json.dumps(data), encoding='utf-8')
        result = self.ws.undo_turn('sess-ws-1234', '100005')
        self.assertEqual(result['failed'], ['notes/t.txt'])
        self.assertEqual(result['restored'], 0)

    def test_list_turns_skips_corrupt(self):
        self.ws.begin_turn('sess-ws-1234', '100006')
        self.write('notes/x.txt', 'x')
        self.ws.end_turn()
        bad = (self.ws.root / '.agent' / 'snapshots' / 'sess-ws-1234'
               / '100007')
        bad.mkdir(parents=True)
        (bad / 'journal.json').write_text('不是JSON', encoding='utf-8')
        turns = self.ws.list_turns('sess-ws-1234')
        self.assertEqual([t['turn'] for t in turns], ['100006'])
        self.assertEqual(self.ws.list_turns('没有的会话'), [])

    def test_claim_conflict_between_turns(self):
        self.ws.begin_turn('sess-a', '200001')
        self.ws._claim('notes/shared.txt')
        # 另一轮（模拟另一线程的 snap）抢同一文件被拒
        snap = self.ws._tl.snap
        self.ws._tl.snap = {'sid': 'sess-b', 'turn': '200002',
                            'dir': snap['dir'], 'entries': [], 'seen': set()}
        with self.assertRaises(PermissionError):
            self.ws._claim('notes/shared.txt')
        self.ws._tl.snap = snap
        self.ws.end_turn()   # 无 entries -> None，但释放 claim
        self.assertEqual(self.ws._claims, {})

    def test_prune_snapshots(self):
        base = self.ws.root / '.agent' / 'snapshots' / 'sess-x'
        for i in range(5):
            d = base / f'30000{i}'
            d.mkdir(parents=True)
            (d / 'journal.json').write_text('{}', encoding='utf-8')
            os.utime(d, (time.time() + i, time.time() + i))
        self.ws.prune_snapshots(keep=2)
        remaining = sorted(p.name for p in base.iterdir())
        self.assertEqual(remaining, ['300003', '300004'])
        self.ws.prune_snapshots(keep=2)   # 再跑不报错


class TestVersions(_WsBase):
    def test_version_save_list_restore_diff(self):
        real, rel = self.write('outputs/v.md', '第一版\n')
        self.assertEqual(self.ws.list_versions(rel), [])
        real, rel = self.write('outputs/v.md', '第二版\n')
        versions = self.ws.list_versions(rel)
        self.assertEqual(len(versions), 1)
        ts = versions[0]['ts']
        self.assertEqual(self.ws.version_path(rel, ts).read_text(
            encoding='utf-8'), '第一版\n')
        diff = self.ws.version_diff(rel, ts)
        self.assertEqual(diff['rel'], rel)
        self.assertIn('side', diff)
        result = self.ws.restore_version(rel, ts)
        self.assertEqual(result, {'restored': rel, 'from': ts})
        self.assertEqual(real.read_text(encoding='utf-8'), '第一版\n')
        # 恢复前当前版也存了一版，可再反悔
        self.assertGreaterEqual(len(self.ws.list_versions(rel)), 2)

    def test_version_path_validation(self):
        for rel, ts in (('../x', '20260101'), ('outputs/x', '../etc'),
                        ('outputs/x', '.hidden'), ('outputs/x', '')):
            with self.assertRaises(PermissionError, msg=(rel, ts)):
                self.ws.version_path(rel, ts)
        with self.assertRaises(FileNotFoundError):
            self.ws.version_path('outputs/x.md', '20260101-000000')
        self.assertEqual(self.ws.list_versions('../非法'), [])
        self.assertEqual(self.ws.list_versions('outputs/没有.md'), [])

    def test_version_cap_keeps_10(self):
        real, rel = self.write('outputs/cap.md', 'v0')
        for i in range(1, 15):
            # 同秒覆盖靠 -n 后缀区分；直接调 _version_save 更快更稳
            real.write_text(f'v{i}', encoding='utf-8')
            self.ws._version_save(real, rel)
        self.assertLessEqual(len(self.ws.list_versions(rel)), 10)


class TestUploadAndArtifacts(_WsBase):
    def test_upload_path_dedup(self):
        p1 = self.ws.upload_path('素材.txt')
        p1.write_text('a', encoding='utf-8')
        p2 = self.ws.upload_path('素材.txt')
        self.assertNotEqual(p1, p2)
        self.assertIn('_1', p2.name)
        p3 = self.ws.upload_path('../../evil.sh')
        self.assertEqual(p3.parent.parent.name, 'inputs')  # 只取 basename
        self.assertEqual(p3.name, 'evil.sh')

    def test_artifact_meta_and_find(self):
        real, rel = self.write('outputs/meta.md', '内容')
        meta = self.ws.artifact_meta(rel)
        self.assertEqual(meta['name'], 'meta.md')
        self.assertEqual(meta['ext'], 'md')
        self.assertGreater(meta['size'], 0)
        # 登记路径失效时按文件名找回
        meta = self.ws.artifact_meta('outputs/旧位置/meta.md')
        self.assertEqual(meta['rel'], rel)
        self.assertEqual(self.ws.artifact_meta('outputs/根本没有.md'), {})

    def test_artifact_meta_rejects_non_file(self):
        # 回归：空路径/'.'/已存在目录不是产物文件，必须返回 {}，
        # 不能把工作台根或目录的 stat 当产物元信息（size 为目录大小）。
        (self.ws.root / 'outputs' / '子目录').mkdir(parents=True, exist_ok=True)
        for rel in ('', '.', 'outputs', 'outputs/子目录', 'notes'):
            self.assertEqual(self.ws.artifact_meta(rel), {}, rel)
        # 真实产物文件仍正常返回（不误伤）
        real, rel = self.write('outputs/真产物.md', '内容')
        self.assertEqual(self.ws.artifact_meta(rel)['name'], '真产物.md')

    def test_inside(self):
        self.assertTrue(self.ws._inside(self.ws.root / 'notes', self.ws.root))
        self.assertFalse(self.ws._inside(self.tmp, self.ws.root))


if __name__ == '__main__':
    unittest.main()
