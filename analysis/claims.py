"""全文对全文的差集（claim）：上期全文报过、本期全文没报的“指标 + 比较方式”。宁可多报。

指标名从原文分句取，不以 sentence_value.metric 为主：从分句开头取到第一个比较词、变化词之前，去掉时间词和“其中、全国”这类开头、
“余额、总额、增速”这类结尾；分句没有主语（“，同比增长7%”）时借前一分句的主语，再加 metric；“甲、乙分别……”拆成多个名字；
括号里的英文缩写也算一个名字；同义归一（居民消费价格 = CPI……）。
本期有没有：只拿第一个名字去严格相等地找（没有就进），往期有没有（K、L）用全部名字、允许很像（ratio ≥ 88）。
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass

from rapidfuzz import fuzz, process

from analysis.corpus import Corpus
from analysis.persist import basis_class

CLAIM_FROM = "2010Q1"
NAME_MIN = 88              # 往期有没有：名字很像的下限（5 字以上、长度差 ≤ 2）

_SPLIT = re.compile(r"[，。；：！？,;:!?]")
_SYN = [(re.compile(a), b) for a, b in (
    (r"居民消费价格(总水平|总指数|指数)?", "CPI"), (r"国内生产总值", "GDP"), (r"广义货币(供应量)?", "M2"), (r"狭义货币(供应量)?", "M1"),
    (r"流通中(的)?(货币|现金)", "M0"), (r"工业(生产者|品)出厂价格(指数)?", "PPI"), (r"工业生产者购进价格(指数)?", "PPIRM"),
    (r"企业商品价格(指数)?", "CGPI"), (r"社会消费(品)?(商品和服务)?零售总额", "社消零售"), (r"各项贷款", "贷款"), (r"各项存款", "存款"),
    (r"货物(贸易)?进出口", "进出口"), (r"对(共建)?一带一路(沿线)?(国家)?", "对一带一路国家"),
    (r"地方(本级)?(财政|一般公共预算)收入", "地方收入"), (r"中央(本级)?(财政|一般公共预算)收入", "中央收入"),
    (r"规模以上", "规上"), (r"企业(实现)?利润(总额)?", "企业利润"), (r"(全社会)?固定资产投资(完成额)?", "固定资产投资"), (r"不变价(格)?", ""),
    (r"实际(利用|使用)外(商直接投资|资)(金额)?", "实际使用外资"), (r"社会融资(总量|规模)", "社会融资规模"), (r"普惠小微企业贷款", "普惠小微贷款"),
)]
_COUNTRY = re.compile(
    r"美国|美联储|美元指数|美债|欧元区|欧洲|欧央行|英国|日本|德国|法国|印度|巴西|俄罗斯|南非|韩国|越南|印尼|墨西哥|土耳其|发达经济体|"
    r"新兴(市场)?经济体|全球|世界|国际货币基金|道琼斯|纳斯达克|标普|日经|布伦特|伦敦|Libor|LIBOR|黄金|原油")
_TIME = re.compile(
    r"(截至|期末|当季|当年|初步核算|初步统计|今年以来|年初以来|当月|单月|\d{4}年(以来|全年|末)?|20\d\d|前?(\d+|一|二|三|四)(个)?季度(末)?|"
    r"第[一二三四]季度(末)?|上半年|下半年|前三季度|全年|\d+[-~—至到]\d+月(份)?|\d+月(份|末)?|年末|季末|月末|上年|去年|同期)")
_LEAD = re.compile(
    r"^((中国)?人民银行监测的|金融机构累计|企业累计|其中|此外|同时|另外|从[^，]{1,10}看|分[^，]{1,8}看|全国|我国|全部|全社会|按[^，]{1,10}计算|"
    r"[一二三四五六七八九]是|具体来看|总体|全市场|年内)+")
_CMP = re.compile(
    r"(延续|温和|平稳|稳定(?!基金|性)|稳步|总体(?!水平)|增势|明显|快速|较快|维持|有所|进一步|逐步|大幅|小幅|显著|趋于|略有|运行|同比|环比|"
    r"较|比(?!重|例|价)|名义|扣除|实际(?!使用|利用)|累计|平均(?!利率|价)|分别|继续|持续|保持|均|约|略|仅|又|再|增长|增加|减少|下降|上涨|下跌|"
    r"上升|回升|回落|提高|提升|降低|扩大|收窄|放缓|加快|升值|贬值|下行|上行|多增|少增|多减|少减|快于|高于|低于|占|为|达|收于|报|"
    r"由(?!于)|先[升降]|转[为正负跌涨降升])")
_CAUSE = re.compile(r"^.*(?:带动|推动|拉动|促使|导致|使得|影响下|作用下)(?=.{2})")       # “推动食品价格上涨”：主语是“食品价格”
_TAIL = re.compile(r"(余额|总额|累计|完成额|增量累计|增量|金额|增速|涨幅|降幅|增幅|指数|平均|的)$")
_JUNK = {"", "人民币", "扣除价格因素", "扣除价格因素实际", "两年", "全年", "增速", "余额", "涨幅", "降幅", "金额", "成交", "成交金额", "占比",
         "比重", "总额", "规模", "数量", "分别", "利差", "增量", "增幅"}
_SHARED = re.compile(r"[A-Z]{2,}\d?$|(贷款|存款|投资|出口|进口|收入|支出|利率|汇率|中间价|指数|价格|GDP|增加值|销售额|销售面积)$")


def measure(kind: str, basis: str | None) -> str | None:
    """growth 增速 / flow 新增额同比（flow_diff 和带基准的金额）/ delta 二阶 / level 水平值；期限、占比等返回 None。"""
    if kind in ("growth", "delta"):
        return kind
    if kind == "flow_diff" or (basis and kind in ("level", "stock", "flow", "share")):
        return "flow"
    return "level" if kind in ("level", "stock", "flow") else None


def clean(s: str) -> tuple[str, list[str]]:
    """名字归一，另给括号里的英文缩写。"""
    ab = [a.replace(" ", "") for a in re.findall(r"[（(]\s*([A-Z][A-Za-z0-9 ]{0,8})\s*[）)]", s)]
    s = re.sub(r"[（(].*?[)）]|[“”‘’\"'·\s、]", "", s)
    s = _LEAD.sub("", _CAUSE.sub("", _TIME.sub("", s)))
    for rx, to in _SYN:
        s = rx.sub(to, s)
    for _ in range(3):
        s = _TAIL.sub("", s)
    return re.sub(r"(M\d|CPI|PPI|GDP|CGPI)\1+", r"\1", s), ab


def _junk(name: str) -> bool:
    """没有主体的名字；“，同口径1同比增长9.8%”的“同口径”也是。"""
    return name in _JUNK or bool(re.search(r"口径\d?$", name))


def canon(text: str) -> str:
    """整句做同义归一（找同名句子用）：去空白、引号，居民消费价格 → CPI……"""
    t = re.sub(r"[\s“”‘’\"']", "", text)
    for rx, to in _SYN:
        t = rx.sub(to, t)
    return t


def names(text: str, start: int, metric: str) -> list[str]:
    """一个数值的指标名候选（归一后），第一个最可信。"""
    a = max((m.end() for m in _SPLIT.finditer(text, 0, start)), default=0)
    left = text[a:start]
    m = _CMP.search(left)
    raw = left[:m.start()] if m else left
    parts = re.split(r"、|和|及|与", raw) if "分别" in left else [raw]
    if len(parts) > 1 and len(parts[-1]) >= 2:        # 共用尾巴：“美国、英国CPI”“科技贷款、绿色贷款”各自成名
        t = _SHARED.search(parts[-1])
        parts = [p + (t.group(0) if t and not p.endswith(t.group(0)) else "") for p in parts]
    mc = _CMP.search(metric, 2) if len(metric) > 2 else None
    metric = metric[:mc.start()] if mc else metric
    prev = ""
    head = clean(parts[0])[0]
    if len(head) < 2 or _junk(head):                # 这个分句没有主语（“，同比增长7%”“，由二季度上涨1.2%转为”），借前一分句的
        e = a - 1
        b0 = max((m.end() for m in _SPLIT.finditer(text, 0, max(e, 0))), default=0)
        pc = text[b0:max(e, 0)]
        at = [x.start() for x in (_CMP.search(pc, 2), re.search(r"(?<![A-Za-z])\d", pc)) if x]      # “（M2）余额”的 2 不是数值
        prev = pc[:min(at)] if at else pc
    out: list[str] = []
    for p in [*parts, metric, prev]:
        n, ab = clean(p)
        out += [x for x in [n, *ab] if len(x) >= 2 and not _junk(x)]
    return list(dict.fromkeys(out))


@dataclass(frozen=True)
class Claim:
    sid: int
    idx: int
    names: tuple[str, ...]
    m: str                         # growth / flow / delta / level
    base: str | None               # 同比 / 年内 / 环比 / None
    basis: str | None
    literal: str
    unit: str
    start: int
    end: int
    direction: int | None

    @property
    def key(self) -> tuple:
        return self.m, self.base, self.names[0]


_COMPAT = {"同比": ("同比", None), "年内": ("年内",), "环比": ("环比",), None: ("同比", "年内", "环比", None)}


class Claims:
    """各期全文的比较和水平值，按期算、缓存。"""

    def __init__(self, corpus: Corpus) -> None:
        self.corpus = corpus
        self.periods = [p for p in corpus.periods if p >= CLAIM_FROM]
        self.index = {p: i for i, p in enumerate(self.periods)}
        self._of: dict[str, list[Claim]] = {}
        self._idx: dict[str, dict[tuple, set[str]]] = {}
        self._pool: dict[tuple, tuple[set[str], list[str]]] = {}
        self._has: dict[tuple, bool] = {}

    def of(self, period: str) -> list[Claim]:
        if period not in self._of:
            text = {s.sid: s.text for s in self.corpus.sents(period)}
            out = []
            for sid, idx, metric, kind, basis, lit, unit, a, b, d in self.corpus.values(period):
                m = measure(kind, basis)
                ns = names(text[sid], a, metric) if m else []
                if ns:
                    out.append(Claim(sid, idx, tuple(ns), m, basis_class(basis) if m != "level" else None, basis, lit, unit, a, b, d))
            self._of[period] = out
        return self._of[period]

    def _index(self, period: str) -> dict[tuple, set[str]]:
        if period not in self._idx:
            d: dict[tuple, set[str]] = defaultdict(set)
            for c in self.of(period):
                d[(c.m, c.base)].update(c.names)
            self._idx[period] = d
        return self._idx[period]

    def _bases(self, c: Claim, period: str) -> set:
        out = set(_COMPAT[c.base])
        if period.endswith("Q4") and c.base in ("同比", "年内"):     # 四季度“比上年末”和同比是一回事
            out |= {"同比", "年内", None}
        return out

    def reported(self, c: Claim, period: str) -> bool:
        """这一期报了没有：第一个名字严格相等。"""
        idx = self._index(period)
        return any(c.names[0] in idx.get((c.m, b), ()) for b in self._bases(c, period))

    def has(self, c: Claim, period: str) -> bool:
        """往期有没有：任一名字相等，或很像（5 字以上、ratio ≥ NAME_MIN、长度差 ≤ 2）。"""
        key = (period, c.m, c.base, c.names)
        if key not in self._has:
            pk = (period, c.m, c.base)
            if pk not in self._pool:
                idx = self._index(period)
                s = set().union(*(idx.get((c.m, b), set()) for b in self._bases(c, period)))
                self._pool[pk] = (s, sorted(s))
            s, lst = self._pool[pk]
            ok = any(n in s for n in c.names)
            if not ok:
                for n in c.names:
                    r = process.extractOne(n, lst, scorer=fuzz.ratio, score_cutoff=NAME_MIN) if len(n) >= 5 else None
                    if r and abs(len(r[0]) - len(n)) <= 2:
                        ok = True
                        break
            self._has[key] = ok
        return self._has[key]

    def run(self, c: Claim, last: str) -> int:
        n, i = 0, self.index.get(last, -1)
        while i >= 0 and self.has(c, self.periods[i]):
            n, i = n + 1, i - 1
        return n

    def seen(self, c: Claim, last: str, n: int) -> int:
        i = self.index.get(last, -1)
        return sum(self.has(c, p) for p in self.periods[max(0, i - n + 1):i + 1]) if i >= 0 else 0

    def named(self, c: Claim, last: str, n: int) -> int:
        """近 n 期里有几期提过这个指标，不管类别和基准（“服务贸易逆差”有的期报金额、有的期报增速）：第一个名字严格相等。"""
        i = self.index.get(last, -1)
        out = 0
        for p in self.periods[max(0, i - n + 1):i + 1] if i >= 0 else []:
            idx = self._index(p)
            out += any(c.names[0] in s for (m, _b), s in idx.items() if m != "delta")
        return out

    def lost(self, old: str, new: str) -> list[tuple[Claim, list[Claim]]]:
        """上期全文有、本期全文没有的：[(第一处, 全部出处)]，按（类别、基准、第一个名字）去重。"""
        out: dict[tuple, list[Claim]] = {}
        for c in self.of(old):
            if c.key in out:
                out[c.key].append(c)
            elif not self.reported(c, new):
                out[c.key] = [c]
        return [(v[0], v) for v in out.values()]


def domestic(text: str, start: int, abroad: bool) -> bool:
    """数值前 60 字里没有国家、国际机构、国际商品，也不在“世界经济”一节。"""
    return not abroad and not _COUNTRY.search(text[max(0, start - 60):start])
