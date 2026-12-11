# -*- coding: utf-8 -*-
"""批量作业（B8）：把"一个文件夹"变成一等公民。

办公场景的真实需求不是"聊一句做一份"，而是"把这个目录下 50 份合同的关键
条款抽到一张 Excel"。批量作业把这种重复任务变成有台账的一等公民：

    .agent/jobs/<job_id>/
    ├── job.json      # 模板提示词、输入文件列表、状态（真源）
    └── items.jsonl   # 每项: file / status / output / error / elapsed（只追加台账）

执行模型：
- 单 worker 串行（本地模型吞吐有限），每项一个独立 Agent + 独立上下文，互不污染。
- 与前台聊天**并发**运行：workspace 的会话上下文是线程局部的，LLMClient 线程安全，
  因此不抢 _busy 守卫（否则长批次会让交互请求排队超时）。
- 批量作业不弹确认框：写入按 auto_edit 档位自动放行，命令一律拒绝（fail-closed）。
- 支持暂停 / 继续 / 取消 / 重试失败项；重启后未跑完的作业置为暂停，不自动烧模型。
"""
import csv
import io
import json
import re
import threading
import time
import uuid
from pathlib import Path

from agent.logsetup import get
from agent.workspace import SessionCtx, sanitize_slug

log = get('batch')

_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,64}$')
_KEEP_TEXT = 20000        # 单项结果正文保留上限（job.json 体积控制）
_PREVIEW_N = 3            # 「先跑前 3 项预览」的项数


def valid_job_id(job_id: str) -> bool:
    return bool(_ID_RE.match(str(job_id or '')))


class BatchRunner:
    """批量作业执行器：内存索引 + 磁盘台账（磁盘为真）。"""

    def __init__(self, app):
        self.app = app
        self.root = Path(app.ws.root) / '.agent' / 'jobs'
        try:
            self.root.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            log.error('批量作业目录创建失败: %s', e)
        self.jobs = {}              # id -> job dict（items 也在其中）
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stop = False
        self._cur = None            # (job_id, item_idx) 正在跑的项
        self._cur_agent = None      # 正在跑的 Agent（取消时 request_stop）
        self._load()
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name='batch-worker')
        self._thread.start()

    def close(self):
        """停掉后台线程并等它退出。调用方应在删除工作目录之前调用。"""
        self._stop = True
        self._wake.set()
        thread = getattr(self, '_thread', None)
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=5)
            if thread.is_alive():
                raise RuntimeError('批量作业线程在停止后仍未退出')

    # ── 磁盘读写 ──────────────────────────────────────────────
    def running(self) -> bool:
        """是否有批量项正在执行（用于避免后台记忆提取与批量抢同一个推理槽）。"""
        return self._cur is not None

    def active(self) -> bool:
        """有正在跑或排队待跑的作业（工作区热切换的拒绝条件）。

        只看 _cur 不够：两项之间 _cur 短暂为 None，但作业还没跑完，
        这时切走会让 worker 拿新工作区的 ws 跑旧作业的文件。
        """
        if self._cur is not None:
            return True
        with self._lock:
            return any(j.get('status') in ('running', 'pending')
                       for j in self.jobs.values())

    def rebind(self, root) -> None:
        """工作区热切换：台账根换到新工作区并重新加载其作业。

        调用方须保证 active() 为 False。旧工作区的作业台账原地保留，
        切回去时重新 _load 即可恢复（未跑完的按重启口径置暂停）。
        """
        with self._lock:
            self.root = Path(root) / '.agent' / 'jobs'
            try:
                self.root.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                log.error('批量作业目录创建失败: %s', e)
            self.jobs = {}
            self._load()
        self._wake.set()

    def _dir(self, job_id: str) -> Path:
        if not valid_job_id(job_id):
            raise PermissionError(f'非法作业 id: {job_id}')
        return self.root / job_id

    def _load(self):
        if not self.root.is_dir():
            return
        for d in self.root.iterdir():
            if not d.is_dir() or not valid_job_id(d.name):
                continue
            try:
                job = json.loads((d / 'job.json').read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            if not isinstance(job, dict) or not job.get('id'):
                continue
            # 重启后不自动烧模型：未跑完的置为暂停，等用户点「继续」。
            # 项级 running 同样是 stale 的（当时那项的 worker 随进程死了）：
            # 不复位成 pending 的话，_next 永远跳过它、收尾条件又永远不满，
            # 作业卡在"paused 但永远跑不完"。
            if job.get('status') in ('running', 'pending'):
                job['status'] = 'paused'
                job['note'] = '服务重启，已暂停；点「继续」接着跑'
                for it in job.get('items') or []:
                    if it.get('status') == 'running':
                        it['status'] = 'pending'
                        it['error'] = ''
            self.jobs[job['id']] = job
        if self.jobs:
            log.info('批量作业恢复: %d 个台账', len(self.jobs))

    def _persist(self, job: dict):
        # 持锁写盘：_run_item 曾在锁外调 _persist，与 control() 的写盘
        # 共用同一 job.json.tmp，内容会交错、replace 后剩半截 JSON。
        # RLock：已持锁的调用方重入无碍。
        with self._lock:
            d = self._dir(job['id'])
            d.mkdir(parents=True, exist_ok=True)
            tmp = d / 'job.json.tmp'
            tmp.write_text(json.dumps(job, ensure_ascii=False, indent=1),
                           encoding='utf-8')
            tmp.replace(d / 'job.json')

    def _ledger(self, job: dict, item: dict):
        """items.jsonl：只追加的执行台账（事后排查/统计用）。"""
        try:
            with open(self._dir(job['id']) / 'items.jsonl', 'a',
                      encoding='utf-8') as f:
                f.write(json.dumps(item, ensure_ascii=False) + '\n')
        except OSError:
            pass

    # ── 对外 API ─────────────────────────────────────────────
    def list(self) -> list:
        with self._lock:
            out = [self._summary(j) for j in self.jobs.values()]
        out.sort(key=lambda j: j.get('created_at') or '', reverse=True)
        return out

    @staticmethod
    def _summary(job: dict) -> dict:
        items = job.get('items') or []
        cnt = {s: 0 for s in ('pending', 'running', 'done', 'failed', 'canceled')}
        for it in items:
            cnt[it.get('status') or 'pending'] = cnt.get(
                it.get('status') or 'pending', 0) + 1
        j = {k: v for k, v in job.items() if k != 'items'}
        j['counts'] = cnt
        j['total'] = len(items)
        return j

    def get(self, job_id: str) -> dict:
        if not valid_job_id(job_id):
            raise PermissionError(f'非法作业 id: {job_id}')
        with self._lock:
            job = self.jobs.get(job_id)
        if not job:
            raise FileNotFoundError(f'作业不存在: {job_id}')
        return job

    def create(self, name: str, template: str, files: list,
               preview: bool = False, sid: str = '') -> dict:
        name = str(name or '').strip() or f'批量作业 {time.strftime("%m-%d %H:%M")}'
        template = str(template or '').strip()
        if not template:
            raise ValueError('缺少模板提示词（每项要做什么）')
        files = [str(f).replace('\\', '/').strip() for f in (files or [])]
        files = [f for f in files if f]
        if not files:
            raise ValueError('没有选择输入文件')
        if len(files) > 200:
            raise ValueError('单个作业最多 200 个文件')
        day = time.strftime('%Y-%m-%d')
        slug = sanitize_slug(name, 'job')
        output_dir = f'outputs/{day}/{slug}/'
        excluded = []
        kept = []
        for f in files:
            # 作业会把结果写进自己的输出目录。把该目录和 .agent 台账排除，
            # 避免下一轮把刚写出的文件又当成输入。
            if (f.startswith('.agent/') or '/.agent/' in f
                    or f.startswith(output_dir)):
                excluded.append(f)
                continue
            kept.append(f)
        files = kept
        if not files:
            raise ValueError('没有可处理的输入文件（已排除作业自身输出和 .agent）')
        # 逐个校验：必须是工作台内可读的真实文件
        for f in files:
            if f.startswith('/') or '..' in f.split('/') or re.match(r'^[A-Za-z]:', f):
                raise PermissionError(f'非法文件路径: {f}')
            try:
                p = self.app.ws.resolve_read(f)
            except PermissionError:
                raise PermissionError(f'无法读取该文件: {f}')
            if not p.is_file():
                raise FileNotFoundError(f'文件不存在: {f}')
        jid = time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:6]
        now = time.strftime('%Y-%m-%d %H:%M:%S')
        job = {
            'id': jid,
            'name': name[:80],
            'template': template,
            'files': files,
            'preview': bool(preview),
            'sid': str(sid or '')[:128],
            'status': 'running',
            'note': '',
            'created_at': now,
            'done_at': '',
            'output_dir': output_dir,
            'overwrite_rule': ('结果写入该输出目录，不覆盖输入文件。'
                               '只重试失败项；已取消的项不会重跑。'),
            'excluded': excluded,
            'items': [{
                'idx': i, 'file': f, 'status': 'pending',
                'elapsed': 0.0, 'error': '', 'response': '', 'artifacts': [],
            } for i, f in enumerate(files)],
        }
        with self._lock:
            self.jobs[jid] = job
            self._persist(job)
        self._wake.set()
        log.info('批量作业创建: %s（%d 项）', name, len(files))
        return job

    def control(self, job_id: str, action: str) -> dict:
        job = self.get(job_id)
        action = str(action or '').strip()
        with self._lock:
            if action == 'pause':
                if job['status'] == 'running':
                    job['status'] = 'paused'
                    job['note'] = ''
            elif action == 'resume':
                if job['status'] in ('paused', 'running'):
                    if any(i['status'] in ('pending', 'running')
                           for i in job['items']):
                        job['status'] = 'running'
                        job['note'] = ''
                        self._wake.set()
            elif action == 'cancel':
                job['status'] = 'canceled'
                job['note'] = '已取消'
                for it in job['items']:
                    if it['status'] in ('pending', 'running'):
                        it['status'] = 'canceled'
                ag = self._cur_agent if self._cur and self._cur[0] == job_id else None
                if ag is not None:
                    try:
                        ag.request_stop()
                    except Exception:
                        pass
            elif action == 'retry':
                # 只重试明确失败、且没有已落盘输出的项。
                # 取消、结果不确定、或上次已经写出文件的，不自动再跑。
                # 已取消的作业整体不复活（取消期间被异常改成 failed 的项
                # 也不能借重试重跑）。
                n = 0
                if job.get('status') == 'canceled':
                    self._persist(job)
                    return job
                for it in job['items']:
                    if it['status'] != 'failed' or it.get('outcome') in (
                            'uncertain', 'canceled'):
                        continue
                    arts = [a for a in (it.get('artifacts') or []) if a]
                    if (any((self.app.ws.root / a).is_file() for a in arts)
                            or self._has_unregistered_output(job, it)):
                        it['status'] = 'skipped'
                        it['outcome'] = 'skipped'
                        it['error'] = ('上次已产生输出，未重复写入。'
                                       '外部命令等无法判定的副作用也不会自动重试。')
                        continue
                    it['status'] = 'pending'
                    it['error'] = ''
                    it['outcome'] = ''
                    n += 1
                if n:
                    job['status'] = 'running'
                    job['note'] = ''
                    self._wake.set()
            else:
                raise ValueError(f'未知动作: {action}')
            self._persist(job)
        return job

    def _has_unregistered_output(self, job: dict, item: dict) -> bool:
        """输出目录里已有与输入同 stem 的文件（写过但未登记为产物）。

        名字只认 stem 相等或以 stem 开头（大小写不敏感），不用子串，
        否则短 stem（如 a）会误命中 summary 之类无关文件。另按 item
        的 started_at 过滤 mtime：开跑之前就存在的同名旧文件不是
        本次写出的，不算；started_at 缺失/不可解析时退回只按名字判。
        """
        out_dir = str(job.get('output_dir') or '').strip()
        if not out_dir:
            return False
        stem = Path(str(item.get('file') or '')).stem
        if not stem:
            return False
        stem_cf = stem.casefold()
        started_epoch = None
        raw_started = str(item.get('started_at') or '').strip()
        if raw_started:
            try:
                started_epoch = time.mktime(
                    time.strptime(raw_started, '%Y-%m-%d %H:%M:%S'))
            except (ValueError, OverflowError):
                started_epoch = None
        base = self.app.ws.root / out_dir
        try:
            if not base.is_dir():
                return False
            for p in base.rglob('*'):
                if not p.is_file():
                    continue
                p_stem_cf = p.stem.casefold()
                if not (p_stem_cf == stem_cf
                        or p_stem_cf.startswith(stem_cf)):
                    continue
                if started_epoch is not None:
                    try:
                        mtime = p.stat().st_mtime
                    except OSError:
                        continue
                    if mtime < started_epoch - 2:
                        continue
                return True
        except OSError:
            return False
        return False

    def to_csv(self, job_id: str) -> str:
        job = self.get(job_id)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(['序号', '输入文件', '状态', '耗时(秒)', '错误', '产物', '结果'])
        for it in job.get('items') or []:
            w.writerow([it['idx'] + 1, it['file'], it.get('status', ''),
                        it.get('elapsed', 0), it.get('error', ''),
                        ' / '.join(it.get('artifacts') or []),
                        (it.get('response') or '').replace('\r', ' ')])
        return buf.getvalue()

    # ── worker ───────────────────────────────────────────────
    def _next(self):
        """挑下一个要跑的 (job, item) 并原子认领；没有就返回 None。

        认领（pending→running + 登记 _cur + 落盘）在同一把锁内完成：
        旧版只在锁内"挑"，_run_item 在锁外改状态，中间 control('cancel')
        能把该项标 canceled 却拦不住它随后开跑（且 _cur_agent 还没挂上，
        request_stop 也递不到）。
        """
        with self._lock:
            for job in self.jobs.values():
                if job.get('status') != 'running':
                    continue
                for it in job['items']:
                    if it['status'] == 'pending':
                        it['status'] = 'running'
                        it['error'] = ''
                        it['started_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
                        self._cur = (job['id'], it['idx'])
                        self._persist(job)
                        return job, it
                # 没有待办项：收尾
                if not any(i['status'] == 'running' for i in job['items']):
                    failed_n = sum(1 for i in job['items']
                                   if i['status'] == 'failed')
                    job['status'] = 'done'
                    job['done_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
                    # 全失败也落 done（已无待办、是终态），但备注写清失败数，
                    # 否则界面上"已完成"看起来像全成功。
                    job['note'] = (f'{failed_n} 项失败，见条目错误信息'
                                   if failed_n else (job.get('note') or ''))
                    self._persist(job)
        return None

    def _loop(self):
        while not self._stop:
            picked = None
            try:
                picked = self._next()
            except Exception:
                log.exception('批量作业调度异常')
            if not picked:
                self._wake.wait(1.0)
                self._wake.clear()
                continue
            job, item = picked
            try:
                self._run_item(job, item)
            except Exception as e:
                log.exception('批量作业执行异常: %s', item.get('file'))
                with self._lock:
                    # 取消期间的异常（多为 abort 中止）绝不能盖成 failed，
                    # 否则点重试会把已取消的项重新执行。
                    if (job.get('status') == 'canceled'
                            or item.get('status') == 'canceled'):
                        item['status'] = 'canceled'
                        item['outcome'] = 'canceled'
                        item['error'] = item.get('error') or '已停止'
                    elif '中止' in str(e):
                        if item.get('artifacts'):
                            item['status'] = 'uncertain'
                            item['outcome'] = 'uncertain'
                            item['error'] = '已停止，但输出结果不确定，不会自动重试'
                        else:
                            item['status'] = 'canceled'
                            item['outcome'] = 'canceled'
                            item['error'] = '已停止'
                    else:
                        item['status'] = 'failed'
                        item['error'] = f'{type(e).__name__}: {e}'
            finally:
                # 收尾落盘失败也不能杀死 worker 线程：否则整个批量停摆且无声。
                # _persist/_ledger 自身的异常在此消化、记日志，循环继续。
                try:
                    with self._lock:
                        self._cur = None
                        self._cur_agent = None
                        # 预览模式：前 3 项跑完先停，等用户看结果再继续
                        if (job.get('preview') and job.get('status') == 'running'
                                and not job.get('previewed')):
                            done_n = sum(1 for i in job['items']
                                         if i['status'] == 'done')
                            rest = sum(1 for i in job['items']
                                       if i['status'] == 'pending')
                            if done_n >= _PREVIEW_N and rest:
                                job['previewed'] = True
                                job['status'] = 'paused'
                                job['note'] = (f'预览完成：前 {done_n} 项已跑完，'
                                               f'点「继续」执行其余 {rest} 项')
                        self._persist(job)
                        self._ledger(job, dict(item))
                except Exception:
                    log.exception('批量作业收尾持久化失败: %s', item.get('file'))
            self._wake.set()

    def _run_item(self, job: dict, item: dict):
        """跑单项：独立 Agent + 独立上下文（互不污染）。

        认领已在 _next 内完成（status 已是 running、_cur 已登记），
        这里不再碰状态；结果写回时持锁，并以 job 的取消状态为准。
        """
        from datetime import date
        ctx = SessionCtx(f"batch-{job['id']}", job['name'],
                         date.today().strftime('%Y-%m-%d'))
        agent = self.app.make_batch_agent(ctx)
        with self._lock:
            self._cur_agent = agent
        agent.reset_stop()
        agent.on_delta = None
        agent.on_tool = None
        agent.on_tool_start = None
        agent.on_todo = None
        agent.on_think = None
        agent.on_think_progress = None  # 批量无人看界面，不推心跳帧
        agent.on_ask = None        # 批量不向用户提问（无人应答会卡 180s）

        t0 = time.monotonic()
        total = len(job['items'])
        prompt = (
            f"批量作业「{job['name']}」第 {item['idx'] + 1}/{total} 项。\n\n"
            f"{job['template']}\n\n"
            f"本次只处理这一个文件：{item['file']}\n"
            f"要求：\n"
            f"1. 先读取该文件（用工作台内相对路径）；\n"
            f"2. 按模板要求产出结果，把结果写入 outputs/（文件名包含原文件名）；\n"
            f"3. 最后用一两句话给出结论。"
        )
        try:
            # 模型槽位：批量让位于交互对话（gate 按优先级排队），
            # 不再像旧版那样与前台请求抢同一个推理槽。
            gate_ok = self.app.gate.acquire('batch', timeout=3600,
                                            stop=lambda: agent.stop_requested()
                                            or job.get('status') == 'canceled')
            if not gate_ok:
                r = {'stopped': True, 'response': '', 'artifacts': []}
            else:
                try:
                    r = agent.run([], prompt, mode='craft')
                finally:
                    self.app.gate.release('batch')
        finally:
            with self._lock:
                self._cur_agent = None
        item['elapsed'] = round(time.monotonic() - t0, 1)

        # 结果写回持锁：取消可能恰好落在 agent.run 返回之后，control 已把
        # job/item 标 canceled；此时再写 done 会把"已取消"盖回去。
        with self._lock:
            if job.get('status') == 'canceled':
                item['status'] = 'canceled'
                item['outcome'] = 'canceled'
                item['error'] = item.get('error') or '已停止'
                arts = [a.get('rel', '') if isinstance(a, dict) else str(a)
                        for a in (r.get('artifacts') or [])]
                if any(arts):
                    item['artifacts'] = [a for a in arts if a]
            elif r.get('stopped'):
                arts = [a.get('rel', '') if isinstance(a, dict) else str(a)
                        for a in (r.get('artifacts') or [])]
                item['artifacts'] = [a for a in arts if a]
                if item['artifacts'] or r.get('stop_uncertain'):
                    item['status'] = 'uncertain'
                    item['outcome'] = 'uncertain'
                    item['error'] = '已停止，但输出或子进程结果不确定，不会自动重试'
                else:
                    item['status'] = 'canceled'
                    item['outcome'] = 'canceled'
                    item['error'] = '已停止'
            else:
                item['status'] = 'done'
                item['response'] = str(r.get('response') or '')[:_KEEP_TEXT]
                item['artifacts'] = [a.get('rel', '') if isinstance(a, dict) else str(a)
                                     for a in (r.get('artifacts') or [])]
        log.info('批量作业 %s 项 %d/%d: %s -> %s (%.1fs)',
                 job['name'], item['idx'] + 1, total, item['file'],
                 item['status'], item['elapsed'] or 0)
