"""跨期句对的特征（align_v6 的配对打分用；eval/align_eval.py 用它在金标准上训练和评估）。

一组对比（本期版本 vs 上期版本）建一个 PairContext：读两期句子、句向量，跑一遍 v4 的锚点阶段（原样句 + 高相似句），
然后对任意句对 (i, j) 算特征。特征分六组（align_v6：masked_equal → tmpl_equal、num_xor → qty_xor，加 unit_jacc、time_roll）：

  语义    cos          句向量余弦（qwen3.7-text-embedding@1024，已归一化）
          cos_gap_new  cos 减去本期句 i 与其他上期句的最高余弦（> 0 表示 j 是 i 的语义最近邻且领先多少）
          cos_gap_old  同上，从上期句 j 这一侧看
  字面    lex          字面相似度：(原文 + 时间数值换成占位后) 的 ratio 平均，0–1（占位来自 processing.slots 的句子画像）
          lex_partial  占位后短句在长句里的最佳局部匹配（扩写、缩写、拆分时高）
          tmpl_equal   模板完全相同（只有时间、数值不同；期限、代码不屏蔽，1 年期 ≠ 5 年期）
  词      tok_jacc     词集合的 IDF 加权 Jaccard（占位后分词，两字及以上的词）
          noun_jacc    名词（含专名、动名词、外文）的 IDF 加权 Jaccard
          noun_excl    两句各自独有名词的 IDF 份额取较大者（主体不同：人工智能 vs 锂电池、美国 vs 欧元区）
  数据    qty_xor      一句有数据变量、另一句没有（定性主题句 vs 数据句，规则 10；序号、期限、代码不算数据变量）
          len_ratio    短句长度 / 长句长度
          unit_jacc    两句数值单位类型（% / 个百分点 / 金额 …）的重合度；有一句没有数值时为 0
          time_roll    两句的时间变量正好错开一个报告期间隔（3月末 → 6月末、一季度 → 上半年）；有一句没写时间时为 0
  章节    affinity     锚点投票得到的章节亲和度（v4 的 A）
          same_sec     编号路径完全相同
          sec_title    两句所在小节标题的字面相似度
          pos_diff     文内相对位置之差（只算不进模型：金标准里 C 类正例恰好是“内容搬远了”的句对，
                       学出来的系数是正的——越远越像——这是抽样造成的，用到整期对齐会奖励远距离误配）
  邻居    nb_anchor    i 前后 3 句里有锚点的句子，其锚点对象落在 j 前后 3 句、且前后顺序一致的份额
          nb_cos       (i−1, j−1)、(i+1, j+1) 两对邻句余弦的平均（整段改写、没有锚点时也能看出段落对应）
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from functools import lru_cache

import numpy as np
from rapidfuzz import fuzz

from analysis.align import SLOT_CHARS, SectionVotes, Sent, find_anchors, load
from processing.slots import Profile, month_index

EMBED_MODEL = "qwen3.7-text-embedding@1024"
FEATURES = ["cos", "cos_gap_new", "cos_gap_old",
            "lex", "lex_partial", "tmpl_equal",
            "tok_jacc", "noun_jacc", "noun_excl",
            "qty_xor", "len_ratio", "unit_jacc", "time_roll",
            "affinity", "same_sec", "sec_title",
            "nb_anchor", "nb_cos"]
NB_WINDOW = 3
_NOUN_FLAGS = ("n", "vn", "eng")         # n 开头的都算（n nr ns nt nz ng…）


def load_vectors(cur, version_id: int, n: int, model: str = EMBED_MODEL) -> np.ndarray:
    """与 load() 同序的句向量矩阵；缺向量的句子为零向量。"""
    cur.execute("""SELECT s.ordinal, e.embedding::text FROM sentence s
                   LEFT JOIN sentence_embedding e ON e.sentence_id = s.sentence_id AND e.model = %s
                   WHERE s.version_id = %s ORDER BY s.ordinal""", (model, version_id))
    rows = cur.fetchall()
    if len(rows) != n:
        raise ValueError(f"版本 {version_id}：句子数 {len(rows)} ≠ {n}")
    dim = next((len(v.strip("[]").split(",")) for _, v in rows if v), 1024)
    out = np.zeros((n, dim), dtype=np.float32)
    for k, (_, v) in enumerate(rows):
        if v:
            out[k] = np.fromstring(v.strip("[]"), sep=",")
    return out


@lru_cache(maxsize=1)
def _pseg():
    from processing.text import _jieba
    _jieba()                               # 加载政策术语词典
    import jieba.posseg as pseg
    return pseg


@dataclass
class Words:
    toks: frozenset[str]
    nouns: frozenset[str]


@lru_cache(maxsize=200_000)
def words(masked: str) -> Words:
    """分词（输入是时间数值换成占位后的句子），按文本缓存（同一版本会出现在多组对比里）。
    期限、代码（1年期、M2、DR007）保留为词。"""
    toks, nouns = set(), set()
    for w, flag in _pseg().cut(masked):
        w = w.strip()
        if len(w) < 2 or any(c in w for c in SLOT_CHARS) or not any(ch.isalnum() for ch in w):
            continue
        toks.add(w)
        if flag.startswith(_NOUN_FLAGS):
            nouns.add(w)
    return Words(frozenset(toks), frozenset(nouns))


def wjacc(a: frozenset[str], b: frozenset[str], idf: dict[str, float]) -> float:
    u = a | b
    if not u:
        return 0.0
    return sum(idf.get(w, 1.0) for w in a & b) / sum(idf.get(w, 1.0) for w in u)


def excl_share(a: frozenset[str], b: frozenset[str], idf: dict[str, float]) -> float:
    """a、b 各自独有词的 IDF 份额，取较大者。"""
    def share(x, y):
        tot = sum(idf.get(w, 1.0) for w in x)
        return sum(idf.get(w, 1.0) for w in x - y) / tot if tot else 0.0
    return max(share(a, b), share(b, a))


def leaf(s: Sent) -> str:
    return (s.section or "").split("/")[-1]


def unit_jacc(a: Profile, b: Profile) -> float:
    ua, ub = {q.unit_kind for q in a.data_values}, {q.unit_kind for q in b.data_values}
    return len(ua & ub) / len(ua | ub) if ua and ub else 0.0


def time_roll(n: Profile, o: Profile, gap: int) -> float:
    """本期句的时间变量比上期句正好晚一个报告期间隔（gap 个月），或起点相同、终点晚 gap 个月（一季度 → 上半年）。
    两句都要在句内写了时间；时间完全相同的不算。"""
    if gap <= 0 or not (n.explicit_ref and o.explicit_ref):
        return 0.0
    if (n.ref_start, n.ref_end) == (o.ref_start, o.ref_end):
        return 0.0
    ds = month_index(n.ref_start) - month_index(o.ref_start)
    de = month_index(n.ref_end) - month_index(o.ref_end)
    return float((ds, de) == (gap, gap) or (ds == 0 and de == gap))


def period_gap(cur, new_version: int, old_version: int) -> int:
    """两个版本所属报告期起点相差的月数（上一期一般是 3，去年同期是 12）。"""
    cur.execute("""SELECT v.version_id, d.period_start FROM text_version v JOIN document d ON d.document_id = v.document_id
                   WHERE v.version_id = ANY(%s)""", ([new_version, old_version],))
    ps = dict(cur.fetchall())
    if ps.get(new_version) is None or ps.get(old_version) is None:
        return 0
    return month_index(ps[new_version]) - month_index(ps[old_version])


@dataclass
class PairContext:
    new: list[Sent]
    old: list[Sent]
    nvec: np.ndarray
    ovec: np.ndarray
    gap: int = 0                     # 两期报告期相差的月数（time_roll 用）
    cos: np.ndarray = field(init=False)

    @classmethod
    def build(cls, cur, new_version: int, old_version: int) -> "PairContext":
        new, old = load(cur, new_version), load(cur, old_version)
        return cls(new, old, load_vectors(cur, new_version, len(new)), load_vectors(cur, old_version, len(old)),
                   period_gap(cur, new_version, old_version))

    def __post_init__(self) -> None:
        self.nidx = {s.id: i for i, s in enumerate(self.new)}
        self.oidx = {s.id: j for j, s in enumerate(self.old)}
        self.cos = self.nvec @ self.ovec.T
        # 每行 / 每列的最高、次高余弦（算 cos_gap 用）
        k = min(2, self.cos.shape[1])
        self._row_top = -np.sort(-self.cos, axis=1)[:, :k]
        self._row_arg = self.cos.argmax(axis=1)
        k = min(2, self.cos.shape[0])
        self._col_top = -np.sort(-self.cos, axis=0)[:k, :]
        self._col_arg = self.cos.argmax(axis=0)
        self.an = find_anchors(self.new, self.old)
        self.set_pairs([(i, j) for i, j in self.an.exact] + [(i, j) for i, j, _ in self.an.high])
        # 两期句子合起来算 IDF（本组对比内的文档频率）
        df: dict[str, int] = {}
        for side, sents in (("n", self.new), ("o", self.old)):
            for k_, s in enumerate(sents):
                w = self._words(side, k_)
                for t in w.toks:
                    df[t] = df.get(t, 0) + 1
        n = len(self.new) + len(self.old)
        self.idf = {t: math.log((n + 1) / (c + 1)) + 1 for t, c in df.items()}

    def set_pairs(self, pairs: list[tuple[int, int]]) -> None:
        """更新已确定的配对（锚点，以及 align_v6 第一轮配上的句对）：邻居一致性和章节亲和度都据此计算。"""
        self.partner = dict(pairs)
        self.votes = SectionVotes([(self.new[i], self.old[j]) for i, j in pairs])

    def _words(self, side: str, k: int) -> Words:
        return words((self.new if side == "n" else self.old)[k].masked)

    def _gap_new(self, i: int, j: int) -> float:
        c = self.cos[i, j]
        if self.cos.shape[1] < 2:
            return float(c)
        other = self._row_top[i, 1] if self._row_arg[i] == j else self._row_top[i, 0]
        return float(c - other)

    def _gap_old(self, i: int, j: int) -> float:
        c = self.cos[i, j]
        if self.cos.shape[0] < 2:
            return float(c)
        other = self._col_top[1, j] if self._col_arg[j] == i else self._col_top[0, j]
        return float(c - other)

    def _nb_anchor(self, i: int, j: int) -> float:
        coherent = anchored = 0
        for d in range(-NB_WINDOW, NB_WINDOW + 1):
            p = self.partner.get(i + d) if d else None
            if p is None:
                continue
            anchored += 1
            if abs(p - j) <= NB_WINDOW and (p - j) * d > 0:
                coherent += 1
        return coherent / (anchored + 1)

    def _nb_cos(self, i: int, j: int) -> float:
        vals = [float(self.cos[i + d, j + d]) for d in (-1, 1)
                if 0 <= i + d < len(self.new) and 0 <= j + d < len(self.old)]
        return sum(vals) / len(vals) if vals else 0.0

    def features(self, i: int, j: int) -> dict[str, float]:
        n, o = self.new[i], self.old[j]
        mn, mo = n.masked, o.masked
        short, long_ = sorted((mn, mo), key=len)
        wn, wo = self._words("n", i), self._words("o", j)
        return {
            "cos": float(self.cos[i, j]),
            "cos_gap_new": self._gap_new(i, j),
            "cos_gap_old": self._gap_old(i, j),
            "lex": (fuzz.ratio(n.text, o.text) + fuzz.ratio(mn, mo)) / 200,
            "lex_partial": fuzz.partial_ratio(short, long_) / 100 if short else 0.0,
            "tmpl_equal": float(n.tmpl == o.tmpl),
            "tok_jacc": wjacc(wn.toks, wo.toks, self.idf),
            "noun_jacc": wjacc(wn.nouns, wo.nouns, self.idf),
            "noun_excl": excl_share(wn.nouns, wo.nouns, self.idf),
            "qty_xor": float((n.slots.n_values > 0) != (o.slots.n_values > 0)),
            "len_ratio": min(len(n.text), len(o.text)) / max(len(n.text), len(o.text), 1),
            "unit_jacc": unit_jacc(n.slots, o.slots),
            "time_roll": time_roll(n.slots, o.slots, self.gap),
            "affinity": self.votes.affinity(n, o),
            "same_sec": float(bool(n.numpath) and n.numpath == o.numpath),
            "sec_title": fuzz.ratio(leaf(n), leaf(o)) / 100,
            "pos_diff": abs(n.pos - o.pos),
            "nb_anchor": self._nb_anchor(i, j),
            "nb_cos": self._nb_cos(i, j),
        }

    def features_by_id(self, new_sid: int, old_sid: int) -> dict[str, float]:
        return self.features(self.nidx[new_sid], self.oidx[old_sid])
