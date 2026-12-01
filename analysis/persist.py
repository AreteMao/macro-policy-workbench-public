"""跨期持续性：一个说法（分句）、一个指标，过去哪些期出现过。信号（analysis/signals.py）和变化摘要（rag/summary.py）用，只读。

说法  按分句算，不按句子链条：某一期只要有一句和这个分句近似（rapidfuzz.fuzz.partial_ratio），就算它在那一期出现。
      句子链条长，说法不一定一直在（639“总量和结构双重功能”链条 10 期、说法 7 期）；句内删掉一个分句，链条也看不到。
指标  按 sentence_value 的指标名、数值类别、比较基准算：“同一指标”见 same_metric，比较基准归成同比、年内、环比三类。
      指标名是抽取器从数值左边截的原文，列举句（“甲、乙、丙分别同比增长……”）每个数都记成最后一项，
      所以另按原文查一次（enumerated）。
材料都从 Corpus 取。
"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass

from rapidfuzz import fuzz, process

from analysis.corpus import Corpus

CLAUSE_MIN = 10            # 分句去标点后不少于 10 字
METRIC_MIN = 85            # 同一指标：指标名归一后相等，或 fuzz.ratio 不低于 85
METRIC_FROM = "2010Q1"     # 指标的持续性往回算到 2010Q1
PRESENT = 75               # 说法在某一期出现过的近似度下限（缓存按它算一次，更严的门槛直接比分数）

PUNCT = re.compile(r"[\s，。；：、！？,;:!?“”‘’\"'（）()《》〈〉【】\[\]—…·]")
_SPLIT = re.compile(r"[，。；：！？,;:!?]")
_ENUM = re.compile(r"^[一二三四五六七八九十]+是")
_FORMULA = re.compile(r"^(?:按照|根据|截至|中国人民银行将?按照|要按照)|(?:战略|统一|决策)部署$|以习近平|全面贯彻")     # 套话


# ---------------------------------------------------------------------------
# 分句
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Clause:
    raw: str                    # 原文（去掉开头的“一是、二是……”）
    norm: str                   # 去标点
    start: int                  # 在句子里的字符位置
    end: int


def bare(text: str) -> str:
    return PUNCT.sub("", text)


def split_clauses(text: str, *, formula: bool = False) -> list[Clause]:
    """按，。；：！？拆成分句，去掉开头的“一是、二是……”；去标点后不足 CLAUSE_MIN 字的、套话（formula=False 时）不要。"""
    out, a = [], 0
    for m in [*_SPLIT.finditer(text), None]:
        b = m.start() if m else len(text)
        seg = text[a:b]
        start = a + len(seg) - len(seg.lstrip())
        raw = seg.strip()
        k = _ENUM.match(raw)
        if k:
            raw, start = raw[k.end():], start + k.end()
        norm = bare(raw)
        if len(norm) >= CLAUSE_MIN and (formula or not _FORMULA.search(raw)):
            out.append(Clause(raw, norm, start, start + len(raw)))
        a = m.end() if m else b
    return out


class Phrases:
    """各期全文的句子（去标点）；查分句在某一期有没有近似的句子。"""

    def __init__(self, corpus: Corpus) -> None:
        self.corpus = corpus
        self.periods, self.index = corpus.periods, corpus.index
        self._pool: dict[str, tuple[list[int], list[str]]] = {}
        self._best: dict[tuple[str, str], float] = {}

    def pool(self, period: str) -> tuple[list[int], list[str]]:
        if period not in self._pool:
            texts = sorted((bare(s.text) for s in self.corpus.sents(period)), key=lambda t: (len(t), t))
            self._pool[period] = ([len(t) for t in texts], texts)
        return self._pool[period]

    def best(self, norm: str, period: str, cutoff: int = 0) -> float:
        """这一期全文里和分句最近似的一句的相似度；低于 cutoff 返回 0。
        比分句短得多的句子（不到 cutoff%）不参加：partial_ratio 拿短的去长的里找，短句会被当成全部命中。"""
        lens, texts = self.pool(period)
        k = bisect_left(lens, len(norm) * (cutoff or PRESENT) / 100)
        r = process.extractOne(norm, texts[k:], scorer=fuzz.partial_ratio, score_cutoff=cutoff)
        return r[1] if r else 0.0

    def near(self, norm: str, period: str, cutoff: int) -> bool:
        """cutoff ≥ PRESENT：同一分句同一期只算一次分数。"""
        key = (norm, period)
        if key not in self._best:
            self._best[key] = self.best(norm, period, PRESENT)
        return self._best[key] >= max(cutoff, PRESENT)

    def run(self, norm: str, last: str, cutoff: int) -> int:
        """往回连续几期都有（从 last 这一期算起）。"""
        n, i = 0, self.index[last]
        while i >= 0 and self.near(norm, self.periods[i], cutoff):
            n, i = n + 1, i - 1
        return n

    def seen(self, norm: str, last: str, n: int, cutoff: int) -> int:
        """到 last 为止的 n 期里，有几期出现过。"""
        return sum(self.near(norm, p, cutoff) for p in self.corpus.back(last, n))

    def ever(self, norm: str, before: str, n: int, cutoff: int) -> bool:
        """before 之前的 n 期里出现过没有。"""
        i = self.index[before]
        return any(self.near(norm, p, cutoff) for p in reversed(self.periods[max(0, i - n):i]))


# ---------------------------------------------------------------------------
# 指标
# ---------------------------------------------------------------------------

YOY = {"同比", "比上年同期", "较上年同期", "较去年同期", "比去年同期", "比上年", "较上年", "较去年", "比去年"}
YTD = {"较上年末", "比上年末", "比年初", "较年初", "较去年末", "比去年末"}
COMPARE_KINDS = ("growth", "delta", "flow_diff")
LEVEL_KINDS = ("level", "stock", "flow")
NOT_DATA = ("tenor", "duration")       # 期限、时长：不算数据

_PAREN = re.compile(r"[（(].*?[)）]")
_LEAD = re.compile(r"^(?:全国|我国|其中|全部)+")
_TAIL = re.compile(r"(?:余额|总额|规模|增量累计|累计|价格指数|指数)$")
_QUOTE = re.compile(r"[（(].*?[)）]|[\s“”‘’\"']")


def basis_class(basis: str | None) -> str | None:
    """比较基准归类：同比 / 年内 / 环比（其余非空的）；没有基准返回 None。"""
    if not basis:
        return None
    return "同比" if basis in YOY else "年内" if basis in YTD else "环比"


def norm_metric(name: str | None) -> str:
    """指标名归一：去括号内容、标点、空白和开头的“全国、我国、其中、全部”。"""
    t = PUNCT.sub("", _PAREN.sub("", name or ""))
    return _LEAD.sub("", t) or t


def same_metric(a: str, b: str) -> bool:
    """同一指标（都已归一）：相等，或 fuzz.ratio ≥ METRIC_MIN。不用前缀、后缀包含：
    “进出口”会匹配到“对共建‘一带一路’国家进出口”，“服务贸易”会匹配到“服务贸易出口”。
    “食品价格”和“非食品价格”只差一个“非”（ratio 88.9），是两个指标。"""
    if not a or not b:
        return False
    return a == b or (a.startswith("非") == b.startswith("非") and fuzz.ratio(a, b) >= METRIC_MIN)


def core_name(name: str) -> str:
    """去掉“余额、总额、指数……”这类尾巴的指标名（列举句里常省略），不短于 3 个字。"""
    while True:
        t = _TAIL.sub("", name)
        if t == name or len(t) < 3:
            return name
        name = t


def category(kind: str, basis: str | None) -> str | None:
    """数值类别：growth / delta / flow_diff；其余带比较基准的记 basis；水平值（level、stock、flow）记 level；
    占比 share；期限、时长返回 None。"""
    if kind in COMPARE_KINDS:
        return kind
    if kind in NOT_DATA:
        return None
    if basis:
        return "basis"
    return "level" if kind in LEVEL_KINDS else kind


def is_compare(cat: str | None) -> bool:
    return cat in COMPARE_KINDS or cat == "basis"


@dataclass(frozen=True)
class Value:
    sid: int
    idx: int
    metric: str
    norm: str
    kind: str
    cat: str | None
    basis: str | None
    literal: str
    unit: str
    start: int
    end: int
    direction: int | None = None

    @property
    def base(self) -> str | None:
        return basis_class(self.basis)

    @property
    def key(self) -> tuple:
        return self.norm, self.cat, self.base


def base_ok(old: Value, new: Value) -> bool:
    """比较基准一致；旧值没有基准时不要求。"""
    return old.base is None or old.base == new.base


class Metrics:
    """METRIC_FROM 起各期的句中数值，按期读。"""

    def __init__(self, corpus: Corpus) -> None:
        self.corpus = corpus
        self.periods = [p for p in corpus.periods if p >= METRIC_FROM]
        self.index = {p: i for i, p in enumerate(self.periods)}
        self._of: dict[str, list[Value]] = {}
        self._sid: dict[str, dict[int, list[Value]]] = {}
        self._names: dict[tuple[str, str], list[str]] = {}
        self._has: dict[tuple[str, str, str], bool] = {}

    def of(self, period: str) -> list[Value]:
        if period not in self._of:
            self._of[period] = [Value(sid, idx, metric, norm_metric(metric), kind, category(kind, basis), basis, lit, unit, a, b, d)
                                for sid, idx, metric, kind, basis, lit, unit, a, b, d in self.corpus.values(period)]
        return self._of[period]

    def at(self, period: str, sid: int) -> list[Value]:
        if period not in self._sid:
            d: dict[int, list[Value]] = defaultdict(list)
            for v in self.of(period):
                d[v.sid].append(v)
            self._sid[period] = d
        return self._sid[period].get(sid, [])

    def names(self, period: str, cat: str) -> list[str]:
        key = (period, cat)
        if key not in self._names:
            self._names[key] = sorted({v.norm for v in self.of(period) if v.cat == cat and v.norm})
        return self._names[key]

    def has(self, norm: str, cat: str, period: str) -> bool:
        """这一期全文报过“同一指标、同一类别”的数值没有。"""
        key = (norm, cat, period)
        if key not in self._has:
            ns = self.names(period, cat)
            self._has[key] = bool(norm) and (norm in ns or any(same_metric(norm, x) for x, _s, _i in process.extract(
                norm, ns, scorer=fuzz.ratio, score_cutoff=METRIC_MIN, limit=5)))
        return self._has[key]

    def run(self, norm: str, cat: str, last: str) -> int:
        n, i = 0, self.index.get(last, -1)
        while i >= 0 and self.has(norm, cat, self.periods[i]):
            n, i = n + 1, i - 1
        return n

    def seen(self, norm: str, cat: str, last: str, n: int) -> int:
        i = self.index.get(last, -1)
        return sum(self.has(norm, cat, p) for p in self.periods[max(0, i - n + 1):i + 1]) if i >= 0 else 0

    def data_at(self, period: str, sid: int, start: int, end: int) -> bool:
        """这一段（字符位置）里有没有抽取出的数值；期限（7 天期）不算。"""
        return any(v.kind != "tenor" and v.start < end and v.end > start for v in self.at(period, sid))

    def same(self, v: Value, period: str) -> list[Value]:
        """这一期全文里同一指标、同一类别的数值（不管基准）。"""
        return [w for w in self.of(period) if w.cat == v.cat and same_metric(v.norm, w.norm)]

    def enumerated(self, v: Value, period: str) -> list[Value]:
        """列举句：同一分句里指标名后面紧跟“、和及分别”，类别、基准一致的数值。"""
        core = core_name(v.norm)
        if len(core) < 3:
            return []
        pat = re.compile(re.escape(core) + r"(?:余额|总额)?(?:、|和|及|分别)")
        text = self.corpus.by_id(period)
        return [w for w in self.of(period)
                if w.cat == v.cat and base_ok(v, w) and pat.search(_QUOTE.sub("", clause_at(text[w.sid].text, w.start, w.end)))]


def clause_at(text: str, start: int, end: int) -> str:
    """数值所在的分句：从前一个分句标点之后到后一个分句标点之前。"""
    a = max((m.end() for m in _SPLIT.finditer(text, 0, start)), default=0)
    m = _SPLIT.search(text, end)
    return text[a:m.start() if m else len(text)].strip()
