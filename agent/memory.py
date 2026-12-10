# -*- coding: utf-8 -*-
"""持久记忆（SQLite，纯标准库）。

- facts: 关键事实（从会话中提取/用户明确告知），带关键词召回
- prefs: 用户偏好（如"报告用中文写""周报放周五发"）
- summaries: 会话摘要（每条会话一条，跨会话可追溯）

注入: 每次对话把相关记忆（recall(query) 按关键词评分）+ 用户偏好 + 近期会话摘要
拼进 system prompt，让模型"记得"之前的事。问记忆本身且召回为空时，回退到
最新重要事实（见 _asks_about_memory），避免模型误称“没有记忆”。
"""
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
import time
from datetime import datetime

from agent.logsetup import get

log = get('memory')

_STOPWORDS = set("的了是我你他她它们这那有在要和与跟就都对给把被让请帮我我们您一个等".strip())

_LOCK = threading.Lock()


def _split_words(text: str):
    """简易分词：英文单词 + 中文双字词（独字成词时保留单字），去掉停用词。

    中文单字到处命中是召回噪声的主要来源；双字词仍用子串匹配，
    故“周报”不再拆成“周”“报”两处命中。"""
    words = []
    for m in re.finditer(r'[a-zA-Z0-9_]{2,}', text or ''):
        w = m.group(0).lower()
        if w not in _STOPWORDS:
            words.append(w)
    for m in re.finditer(r'[\u4e00-\u9fff]+', text or ''):
        run = m.group(0)
        if len(run) == 1:
            if run not in _STOPWORDS:
                words.append(run)
        else:
            for i in range(len(run) - 1):
                words.append(run[i:i + 2])
    return words


# 问记忆本身的泛问（如“你有什么记忆”“你还记得我吗”）：事实文本里很少出现
# “记忆/记得”这类词，关键词召回几乎命中不了，召回为空时直接回“没有记忆”
# 是误导。触发这类问法且召回为空时，build_context 回退到最新重要事实。
# 记得/记住类分支要求 12 字内出现疑问标记（吗/呢/什么/多少/哪些/？），
# 否则“你记得帮我发一下报表”“请记住我的邮箱是…”这类指令也会误触发。
_MEMORY_QUESTION_RE = re.compile(
    r'记忆|知道多少|关于我的信息|记不记得|知不知道|记得的|记住的|'
    r'(你.{0,2}记得|你.{0,2}记住|记得我|记住我|了解我|对我了解|知道我)'
    r'[^。！\n]{0,12}(吗|呢|什么|多少|哪些|？|\?)')


def _asks_about_memory(text: str) -> bool:
    return bool(text) and _MEMORY_QUESTION_RE.search(text) is not None


class Memory:
    def __init__(self, db_path: str, gate=None, semantic: bool = False):
        # 语义补充召回（TF-IDF 原型，config memory.semantic_recall，默认关）：
        # 只在关键词召回不足时补充，不改变关键词命中的排序与结果集前缀。
        self.semantic = bool(semantic)
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self.db = db_path
        # 模型槽位（可选）：记忆提取让位于交互对话，不再与前台抢卡
        self._gate = gate
        # 提取中标记：离线单卡/单槽模型下，一次提取会占着推理槽，
        # 上一次没跑完就不要再排新的（否则前后台抢同一个槽，用户侧明显变慢）
        self._extracting = threading.Event()
        # 上次提取时各会话的消息条数：新增不足 6 条不重复提取。
        # 旧版每轮结束都提取一次、占模型槽跑一整次推理，用户紧接着
        # 发下一句就要在槽位队列里等它跑完（发「你好」等 30 秒的主嫌）。
        self._last_extract_at = {}
        self._init_schema()

    def extracting(self) -> bool:
        """是否已有一次记忆提取在进行中。"""
        return self._extracting.is_set()

    @contextmanager
    def _conn(self):
        """每次操作一个短连接，用完就关（旧版 `with conn` 只 commit 不 close，
        高频对话下会攒一堆未关闭连接）。"""
        conn = sqlite3.connect(self.db, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self):
        with self._conn() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS facts(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                content TEXT NOT NULL,
                source TEXT DEFAULT '',
                important INTEGER DEFAULT 0,
                tags TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                access_count INTEGER DEFAULT 0)""")
            c.execute("""CREATE TABLE IF NOT EXISTS prefs(
                key TEXT PRIMARY KEY, value TEXT NOT NULL,
                updated_at TEXT NOT NULL)""")
            c.execute("""CREATE TABLE IF NOT EXISTS summaries(
                session_id TEXT PRIMARY KEY,
                title TEXT DEFAULT '',
                summary TEXT NOT NULL,
                created_at TEXT NOT NULL)""")
            # 旧库迁移：facts 表缺 important/tags 列时补上
            cols = [r[1] for r in c.execute('PRAGMA table_info(facts)').fetchall()]
            if 'important' not in cols:
                c.execute('ALTER TABLE facts ADD COLUMN important INTEGER DEFAULT 0')
            if 'tags' not in cols:
                c.execute('ALTER TABLE facts ADD COLUMN tags TEXT DEFAULT ""')
            # 检索索引：召回不再每次对话都全表扫描 + Python 打分
            try:
                c.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING
                    fts5(id UNINDEXED, body, tokenize='unicode61')""")
                if not c.execute('SELECT count(*) FROM facts_fts').fetchone()[0]:
                    for r in c.execute('SELECT id, content FROM facts').fetchall():
                        self._fts_put(c, r['id'], r['content'])
            except sqlite3.OperationalError:
                pass   # 无 FTS5 的旧 SQLite：recall 回退到全表扫描

    @staticmethod
    def _fts_put(c, fact_id, content):
        """把一条记忆写进 FTS 索引（中文按二元组切词，与查询侧一致）。"""
        try:
            body = ' '.join(_split_words(content))
            c.execute('DELETE FROM facts_fts WHERE id=?', (fact_id,))
            c.execute('INSERT INTO facts_fts(id, body) VALUES(?,?)', (fact_id, body))
        except sqlite3.OperationalError:
            pass

    @staticmethod
    def _fts_del(c, fact_id):
        try:
            c.execute('DELETE FROM facts_fts WHERE id=?', (fact_id,))
        except sqlite3.OperationalError:
            pass

    # ── facts ────────────────────────────────────────────────────
    @staticmethod
    def _norm(s: str) -> str:
        """归一化：去空白/标点/统一小写，用于相似度比较。"""
        return re.sub(r"[\s\u3000，。、；：！？,.;:!?()（）\[\]{}'\"“”‘’\-—_]+", "",
                      str(s or '')).lower()

    @staticmethod
    def _similar(a: str, b: str) -> float:
        """文本相似度 0~1（最长公共子串占短句长度比例）。

        对"同一信息的小变体"（增删几个字、换词）识别准确：
        "门禁回归每周五跑一次" vs "门禁回归每周五执行" -> 0.78；
        "用户负责门禁测试" vs "用户负责周报整理"     -> 0.57（不合并）。
        长文本（>120 字）不做子串匹配，返回 0 避免误伤。
        """
        na, nb = Memory._norm(a), Memory._norm(b)
        if not na or not nb:
            return 0.0
        if na == nb:
            return 1.0
        m, n = len(na), len(nb)
        if m > 120 or n > 120:
            return 0.0
        prev = [0] * (n + 1)
        best = 0
        for i in range(1, m + 1):
            cur = [0] * (n + 1)
            ci = na[i - 1]
            for j in range(1, n + 1):
                if ci == nb[j - 1]:
                    cur[j] = prev[j - 1] + 1
                    if cur[j] > best:
                        best = cur[j]
            prev = cur
        return best / min(m, n)

    def save_fact(self, content: str, source: str = "", important: bool = False):
        """存一条关键事实；自动去重：完全重复只更新时间戳，高度相似合并为一条。

        合并规则：保留内容较长者（重要标记取 OR），来源合并，时间戳更新。
        避免同一信息（含语义相近的小变体）记多遍。
        """
        content = (content or '').strip()
        if not content:
            return
        now = datetime.now().isoformat(timespec='seconds')
        imp = 1 if important else 0
        with _LOCK, self._conn() as c:
            # 1) 完全重复 -> 只更新时间戳（重要标记沿用已存值）
            row = c.execute("SELECT id, important FROM facts WHERE content=?",
                            (content,)).fetchone()
            if row:
                c.execute("UPDATE facts SET updated_at=? WHERE id=?", (now, row['id']))
                return
            # 2) 高度相似 -> 合并到已有条
            rows = c.execute(
                "SELECT id, content, source, important FROM facts").fetchall()
            for r in rows:
                if Memory._similar(content, r['content']) >= 0.75:
                    keep = content if len(content) >= len(r['content']) else r['content']
                    # 来源合并（去重拼接，不丢任何来源）
                    merged_src = []
                    for s in ((r['source'] or ''), source):
                        if s and s not in merged_src:
                            merged_src.append(s)
                    new_imp = 1 if (r['important'] or imp) else 0
                    c.execute(
                        "UPDATE facts SET content=?, source=?, important=?, updated_at=? "
                        "WHERE id=?", (keep, ' / '.join(merged_src), new_imp, now, r['id']))
                    if keep != (r['content'] or ''):
                        Memory._fts_put(c, r['id'], keep)
                    return
            # 3) 新增
            cur = c.execute(
                "INSERT INTO facts(content, source, important, created_at, updated_at) "
                "VALUES(?,?,?,?,?)", (content, source, imp, now, now))
            Memory._fts_put(c, cur.lastrowid, content)

    def save_facts(self, contents, source: str = ""):
        for x in contents or []:
            self.save_fact(x, source)

    def update_fact(self, fact_id: int, content: str):
        """手动编辑事实内容。"""
        content = (content or '').strip()
        if not content:
            return
        now = datetime.now().isoformat(timespec='seconds')
        with _LOCK, self._conn() as c:
            c.execute("UPDATE facts SET content=?, updated_at=? WHERE id=?",
                      (content, now, fact_id))
            Memory._fts_put(c, fact_id, content)

    def set_important(self, fact_id: int, important: bool):
        """标记/取消重要记忆。"""
        with _LOCK, self._conn() as c:
            c.execute("UPDATE facts SET important=? WHERE id=?",
                      (1 if important else 0, fact_id))

    @staticmethod
    def _normalize_tags(tags) -> str:
        """标签规范化：去空白/去重/截断，返回逗号分隔串。"""
        out = []
        for t in (tags or []):
            t = re.sub(r'[\s,，;；]+', '', str(t)).strip()
            if t and t not in out:
                out.append(t[:20])
        return ','.join(out)

    def set_tags(self, fact_id: int, tags):
        """给事实设置标签（覆盖式，传空列表清空）。"""
        s = self._normalize_tags(tags)
        now = datetime.now().isoformat(timespec='seconds')
        with _LOCK, self._conn() as c:
            c.execute("UPDATE facts SET tags=?, updated_at=? WHERE id=?",
                      (s, now, fact_id))

    def add_tag(self, fact_id: int, tag: str):
        """给事实追加一个标签（去重）。"""
        with _LOCK, self._conn() as c:
            row = c.execute("SELECT tags FROM facts WHERE id=?", (fact_id,)).fetchone()
            if not row:
                return
            cur = [t for t in (row['tags'] or '').split(',') if t]
            tag = re.sub(r'[\s,，;；]+', '', str(tag)).strip()[:20]
            if tag and tag not in cur:
                cur.append(tag)
                now = datetime.now().isoformat(timespec='seconds')
                c.execute("UPDATE facts SET tags=?, updated_at=? WHERE id=?",
                          (','.join(cur), now, fact_id))

    @staticmethod
    def _row_with_tags(r) -> dict:
        """sqlite Row -> dict，并把逗号分隔的 tags 拆成列表。"""
        d = dict(r)
        d['tags'] = [t for t in (d.get('tags') or '').split(',') if t]
        return d

    def recall(self, query: str, limit: int = 8) -> list:
        """按关键词评分召回相关事实；重要记忆优先、最新优先。"""
        words = _split_words(query)
        if not words:
            return []
        cols = ("id, content, source, important, tags, created_at, updated_at, "
                "access_count")
        with _LOCK, self._conn() as c:
            rows = None
            # 先说 FTS 把候选缩小（几百条记忆里只拿命中的那几条）
            try:
                match = ' OR '.join('"%s"' % w.replace('"', '') for w in words[:12])
                ids = [r['id'] for r in c.execute(
                    'SELECT id FROM facts_fts WHERE facts_fts MATCH ? LIMIT 500',
                    (match,)).fetchall()]
                if ids:
                    q = ','.join('?' * len(ids))
                    rows = c.execute(f"SELECT {cols} FROM facts WHERE id IN ({q})",
                                     ids).fetchall()
                else:
                    rows = []
            except sqlite3.OperationalError:
                rows = None
            if rows is None:
                rows = c.execute(f"SELECT {cols} FROM facts").fetchall()
        scored = []
        for r in rows:
            s = sum(1 for w in words if w in r['content'].lower())
            if s > 0:
                scored.append((s, r))
        # 两段稳定排序：先按 updated_at 降序，再按（分数、重要度）降序，
        # 同分同重要度时最新优先（单键无法对字符串时间取负）。
        scored.sort(key=lambda x: x[1]['updated_at'], reverse=True)
        scored.sort(key=lambda x: (-x[0], -x[1]['important']))
        picked = [r for _s, r in scored[:limit]]
        if self.semantic and len(picked) < limit:
            picked += self._semantic_supplement(query, picked, cols,
                                                limit - len(picked))
        out = []
        ids = []
        for r in picked:
            out.append(self._row_with_tags(r))
            ids.append(r['id'])
        if ids:
            with _LOCK, self._conn() as c:
                c.executemany("UPDATE facts SET access_count=access_count+1 WHERE id=?",
                              [(i,) for i in ids])
        return out

    def _semantic_supplement(self, query, picked, cols, need: int) -> list:
        """TF-IDF 语义补充：对全部事实排序，跳过已选中的，取前 need 条。

        失败（表为空/异常）返回空，不影响关键词召回主路径。
        """
        try:
            from agent import semantic as _sem
            with _LOCK, self._conn() as c:
                rows = c.execute(f"SELECT {cols} FROM facts").fetchall()
            seen = {r['id'] for r in picked}
            ranked = _sem.rank(query, [r['content'] for r in rows],
                               limit=len(rows))
            out = []
            for idx, _score in ranked:
                if rows[idx]['id'] in seen:
                    continue
                out.append(rows[idx])
                if len(out) >= need:
                    break
            return out
        except Exception as e:
            log.warning('语义补充召回失败（已忽略）: %s', e)
            return []

    def all_facts(self, limit: int = 200) -> list:
        with _LOCK, self._conn() as c:
            rows = c.execute(
                "SELECT id, content, source, important, tags, created_at, updated_at, "
                "access_count FROM facts ORDER BY important DESC, updated_at DESC LIMIT ?",
                (limit,)).fetchall()
        return [self._row_with_tags(r) for r in rows]

    def delete_fact(self, fact_id: int):
        with _LOCK, self._conn() as c:
            c.execute("DELETE FROM facts WHERE id=?", (fact_id,))
            Memory._fts_del(c, fact_id)

    # ── prefs ────────────────────────────────────────────────────
    def save_pref(self, key: str, value: str):
        now = datetime.now().isoformat(timespec='seconds')
        with _LOCK, self._conn() as c:
            c.execute(
                "INSERT INTO prefs(key, value, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=?, updated_at=?",
                (key, value, now, value, now))

    def get_prefs(self) -> dict:
        with self._conn() as c:
            rows = c.execute("SELECT key, value FROM prefs ORDER BY updated_at DESC").fetchall()
        return {r['key']: r['value'] for r in rows}

    # ── summaries ────────────────────────────────────────────────
    def save_summary(self, session_id: str, title: str, summary: str):
        now = datetime.now().isoformat(timespec='seconds')
        with _LOCK, self._conn() as c:
            c.execute(
                "INSERT INTO summaries(session_id, title, summary, created_at) VALUES(?,?,?,?) "
                "ON CONFLICT(session_id) DO UPDATE SET title=?, summary=?, created_at=?",
                (session_id, title, summary, now, title, summary, now))

    def recent_summaries(self, limit: int = 5) -> list:
        with self._conn() as c:
            rows = c.execute(
                "SELECT session_id, title, summary, created_at FROM summaries "
                "ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    # ── 注入上下文 ───────────────────────────────────────────────
    def build_context(self, user_input: str, limit_facts: int = 6) -> str:
        """拼装注入 system 的记忆上下文（相关事实 + 偏好 + 近期摘要）。"""
        parts = []
        facts = self.recall(user_input, limit=limit_facts)
        fallback = False
        if not facts and _asks_about_memory(user_input):
            # 泛问记忆：关键词召回命中不了事实文本，回退到最新重要事实，
            # 否则模型只能说“没有记忆”。all_facts 已按重要、最新排序。
            facts = self.all_facts(limit=limit_facts)
            fallback = True
            if facts:  # 与 recall 一致：被注入的事实 access_count+1
                with _LOCK, self._conn() as c:
                    c.executemany(
                        "UPDATE facts SET access_count=access_count+1 WHERE id=?",
                        [(f['id'],) for f in facts])
        if facts:
            lines = "\n".join(
                ("- ⭐ " if f.get('important') else "- ") + f['content']
                for f in facts)
            label = "【长期记忆·最近的重要事实】" if fallback else "【长期记忆·相关事实】"
            parts.append(f"{label}\n{lines}")
        prefs = self.get_prefs()
        if prefs:
            plines = "\n".join(f"- {k}: {v}" for k, v in prefs.items())
            parts.append(f"【用户偏好】\n{plines}")
        sums = self.recent_summaries(limit=3)
        if sums:
            slines = "\n".join(f"- ({s['created_at'][:10]}) {s['title']}: {s['summary'][:120]}"
                               for s in sums)
            parts.append(f"【近期任务回顾】\n{slines}")
        return "\n\n".join(parts)

    # ── 会话摘要提取（后台线程，LLM 不可用则跳过）──────────────────
    def extract_summary(self, llm, session_id: str, title: str, history: list,
                        max_len: int = 6000, delay_s: float = 0):
        """用 LLM 从会话历史提取摘要 + 关键事实 + 偏好，异步落库。

        delay_s：先等用户空闲这么久再抢槽（config memory.idle_s，
        此前只在 config.example 里定义、从未接线）。等待期间用户发
        新消息，前台先拿槽，提取随后拿不到槽就放弃本轮，不挡人。
        """
        n_msgs = len(history or [])
        last = self._last_extract_at.get(session_id)
        if last is not None and n_msgs - last < 6:
            log.debug('记忆提取跳过（会话 %s 新增 %d 条 < 6）',
                      session_id, n_msgs - last)
            return False
        self._last_extract_at[session_id] = n_msgs
        history = list(history or [])   # 副本：延迟期间新消息不混入本批

        def _work():
            self._extracting.set()
            _t0 = time.monotonic()
            _done = {'ok': False}
            try:
                if delay_s and delay_s > 0:
                    time.sleep(float(delay_s))
                text = ""
                for m in history[-40:]:
                    role = m.get('role')
                    c = (m.get('content') or '')[:600]
                    if c:
                        text += f"[{role}] {c}\n"
                if not text.strip():
                    return
                text = text[-max_len:]
                prompt = (
                    "请阅读以下人机对话，输出三部分（用标记分隔）：\n"
                    "## 摘要\n一句话总结本次任务及结果。\n"
                    "## 事实\n每行一条，列出值得长期记住的关键事实（用户身份/项目/决策/偏好等）。没有则写\"无\"。\n"
                    "## 偏好\n每行一条，列出用户的明确偏好（格式/风格/习惯）。没有则写\"无\"。\n\n"
                    f"对话：\n{text}"
                )
                _t_gate = time.monotonic()
                if self._gate is not None and not self._gate.acquire('memory', timeout=15):
                    log.info('记忆提取放弃（会话 %s 等模型槽 %.1fs 未拿到，'
                             '前台优先）', session_id,
                             time.monotonic() - _t_gate)
                    return   # 前台/批量正忙：本轮不提，下轮再说
                log.info('记忆提取开始（会话 %s，等槽 %.1fs）',
                         session_id, time.monotonic() - _t_gate)
                try:
                    r = llm.chat([{"role": "user", "content": prompt}], temperature=0.3)
                finally:
                    if self._gate is not None:
                        self._gate.release('memory')
                out = (r.get('content') or '').strip()
                if not out:
                    return
                _done['ok'] = True   # 拿到有效输出才算提取成功
                summary, facts, prefs = self._parse_extract(out)
                if summary:
                    self.save_summary(session_id, title, summary)
                if facts:
                    self.save_facts(facts, source=f"session:{session_id}")
                for p in prefs:
                    if ':' in p:
                        k, v = p.split(':', 1)
                        self.save_pref(k.strip()[:60], v.strip()[:300])
            except Exception as e:
                # 记忆提取失败不影响主流程，但要留日志（原先静默吞错）
                log.warning('记忆提取失败（会话 %s）: %s', session_id, e)
            finally:
                if not _done['ok'] and \
                        self._last_extract_at.get(session_id) == n_msgs:
                    # 放弃/失败/空输出：回滚水位，下一轮可重试这批内容，
                    # 不被频率门挡满 6 条（复审 B1）
                    if last is None:
                        self._last_extract_at.pop(session_id, None)
                    else:
                        self._last_extract_at[session_id] = last
                log.info('记忆提取结束（会话 %s，本次共 %.1fs）',
                         session_id, time.monotonic() - _t0)
                self._extracting.clear()

        threading.Thread(target=_work, daemon=True).start()
        return True

    @staticmethod
    def _parse_extract(text: str):
        summary, facts, prefs = "", [], []
        section = None
        for line in text.splitlines():
            line = line.strip().lstrip('#').strip()
            if line.startswith('摘要'):
                section = 's'
                continue
            if line.startswith('事实'):
                section = 'f'
                continue
            if line.startswith('偏好'):
                section = 'p'
                continue
            if not line or line in ('无', '无。', 'N/A'):
                continue
            if section == 's':
                summary = line
            elif section == 'f':
                facts.append(line.lstrip('- '))
            elif section == 'p':
                prefs.append(line.lstrip('- '))
        return summary, facts, prefs
