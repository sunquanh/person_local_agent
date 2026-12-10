# -*- coding: utf-8 -*-
"""轻量语义召回原型（纯标准库 TF-IDF + 同义词归一）。

为什么不用 chromadb / 真 embedding：离线机装重依赖 + 下模型权重成本太高，
且记忆事实通常只有几百条，全量 TF-IDF 余弦是毫秒级。本模块与现有
SQLite/FTS 关键词召回并行，只在关键词召回不足时补充（见 memory.recall）。

诚实边界：TF-IDF 本质是词面相似，不是真语义。关键词零重叠时靠同义词表
把「住址/城市/现居」这类个人事实高频问法归一到同一概念 token 才能命中；
表外的新说法仍可能漏召回。原型定位：先验证补充召回的收益，再决定要不要
上真 embedding。开关 config memory.semantic_recall，默认关。
"""
import math
import re
from collections import Counter

# 同义词组：组内任一词出现时，额外注入概念 token（原词保留，不替换）。
# 只收个人事实里高频、且问法与事实说法常不一致的几类，避免误召回面过大。
_SYNONYM_GROUPS = [
    ('__loc__', ('住址', '地址', '城市', '居住', '现居', '住在', '老家', '家乡')),
    ('__job__', ('工作', '职业', '行业', '上班', '从事', '做跨境', '主卖', '经营')),
    ('__like__', ('喜欢', '偏好', '爱好', '爱吃', '讨厌', '不喜欢')),
    ('__mail__', ('邮箱', '邮件地址', 'email', 'mail')),
    ('__phone__', ('电话', '手机', '手机号', '联系方式')),
    ('__family__', ('家人', '老婆', '妻子', '老公', '丈夫', '孩子', '儿子', '女儿', '父母')),
    ('__health__', ('健康', '过敏', '生病', '医院', '体检')),
    ('__money__', ('收入', '工资', '薪水', '预算', '存款')),
]
_SYNONYMS = [(tok, words) for tok, words in _SYNONYM_GROUPS]


def tokenize(text: str) -> list:
    """英文单词 + 中文双字词 + 同义词概念 token。"""
    text = (text or '').lower()
    toks = list(re.findall(r'[a-z0-9_]{2,}', text))
    for run in re.findall(r'[\u4e00-\u9fff]+', text):
        if len(run) == 1:
            toks.append(run)
        else:
            toks.extend(run[i:i + 2] for i in range(len(run) - 1))
    for concept, words in _SYNONYMS:
        if any(w in text for w in words):
            # 概念 token 加权 x3：单次注入会被双字词稀释到阈值以下
            # （实测 x1 时「住址在哪个城市」对「现居深圳…」余弦仅 0.04）
            toks.extend([concept] * 3)
    return toks


def rank(query: str, docs: list, limit: int = 8, min_score: float = 0.12):
    """TF-IDF 余弦排序。docs=[文本,...]，返回 [(下标, 分数)] 降序。

    IDF 在 docs+query 上算（语料小，不单独维护索引；事实增删自动生效）。
    分数低于 min_score 的不返回，避免把无关事实硬塞进上下文。
    """
    q_toks = tokenize(query)
    if not q_toks or not docs:
        return []
    doc_toks = [tokenize(d) for d in docs]
    n = len(docs) + 1
    df = Counter()
    for toks in doc_toks + [q_toks]:
        df.update(set(toks))

    def vec(toks):
        tf = Counter(toks)
        v = {t: (1 + math.log(c)) * math.log(n / (1 + df[t]))
             for t, c in tf.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        return {t: x / norm for t, x in v.items()}

    qv = vec(q_toks)
    scored = []
    for i, toks in enumerate(doc_toks):
        if not toks:
            continue
        dv = vec(toks)
        score = sum(w * dv.get(t, 0.0) for t, w in qv.items())
        if score >= min_score:
            scored.append((i, round(score, 4)))
    scored.sort(key=lambda x: -x[1])
    return scored[:max(0, int(limit))]
