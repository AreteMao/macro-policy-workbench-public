"""核心层：核心指标、关键提法在每期原文里有没有（出现矩阵），以及由它推出的核心信号。

两张表都由人定：config/dict/indicators.toml（指标）、config/dict/silence_phrases.toml（提法）。直接用正则在原文里查，
不依赖对齐，也不依赖 sentence_value 的指标名，写法变了也认得出；每个“有”都指到一句原文。
匹配范围：执行报告全文（含专栏）；指标除去“世界经济金融形势”一节；提法连章节标题也查（2026Q3 的
“六、健全市场化利率形成和传导机制”只在标题里）。先去掉句内空白（旧 PDF 有“8. 9”这种断字）。提法另查例会新闻稿全文。
"""

from __future__ import annotations

import hashlib
import re
import tomllib
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from analysis.corpus import Corpus, squeeze

REPO = Path(__file__).resolve().parent.parent
INDICATORS = REPO / "config" / "dict" / "indicators.toml"
PHRASES = REPO / "config" / "dict" / "silence_phrases.toml"
KINDS = ("growth", "flow", "price", "level")

_UP = "(?:增长|上涨|上升|下降|下跌|回落|负增长|上行|下行|收窄|扩大|升值|贬值|提高|降低)"
_YOY = "(?:同比|比上年同期|比上年|较上年同期|较上年|比去年同期|较去年同期|比去年|名义|实际|累计)"
_SAME = "(?:同比|比上年同期|比上年|较上年同期|比去年同期|较去年同期)"
_PAREN = r"(?:（[^）]{0,24}）|\([^)]{0,24}\))?"
_SUB = "(?:(?!其中)[^，。；]){0,34}"             # 逗号后先出现“其中”的不算：“固定资产投资33.4万亿元，其中知识产权产品投资同比增长9.3%”
_MOVE = rf"(?:{_UP}(?:了|约|为|至)?[^，。；\d]{{0,5}}\d|(?:增加|减少)[^，。；\d]{{0,5}}\d[\d.]*(?:%|个百分点|倍))"   # “增加8万亿元”是新增额，不算增速
_AFTER = r"(?:按[^，]{0,12}，|扣除[^，]{0,12}，|按?[^，。；]{0,4}口径\d?|扣除[^，。；]{0,14}后)?"      # “，按可比口径同比增长”“，扣除留抵退税因素后增长”


def growth(name: str, neg: str = "") -> list[str]:
    """指标名（可带括号、金额）+ 同一分句里的“增长 / 下降……＋数字”；或者逗号后紧跟“同比、比上年、增长、下降……＋数字”；或“增速为＋数字”。"""
    n = f"{neg}(?:{name}){_PAREN}"
    return [rf"{n}{_SUB}?{_MOVE}",
            rf"{n}{_SUB}，{_AFTER}{_YOY}(?:(?!多增|少增|多减|少减|增加|减少)[^，。；]){{0,8}}{_UP}?[^，。；\d]{{0,4}}(?<![多少])(?<!增加)(?<!减少)(?<!多增)(?<!少增)\d",
            rf"{n}{_SUB}，{_AFTER}{_YOY}?[^，。；]{{0,8}}(?:增加|减少)[^，。；\d]{{0,4}}\d[\d.]*(?:%|个百分点)",
            rf"{n}{_SUB}，{_AFTER}{_UP}[^，。；\d]{{0,4}}\d",
            rf"{n}{_SUB}?增速(?:分别)?(?:为|达到?|是)\d",
            rf"{n}(?:(?!其中)[^。；]){{0,40}}，(?:[^，。；]{{0,6}}末)?(?:余额)?(?:同比)?增速(?:分别)?(?:为|达到?|是)\d"]


def flow(name: str, neg: str = "") -> list[str]:
    """新增额 + “同比 / 比上年同期” + “多增、少增、多、少” + 数字；“持平”也算报了。"""
    return [rf"{neg}(?:{name})[^。；]{{0,46}}?{_SAME}[^，。；]{{0,6}}"
            rf"(?:(?:多增|少增|多减|少减|多|少|增加|减少)[^，。；\d]{{0,4}}\d|持平)"]


def price(name: str, neg: str = "") -> list[str]:
    """growth，再加同句隔一两个分句给数的；“持平”也算报了。"""
    n = f"{neg}(?:{name})(?:（[^）]{{0,12}}）)?"
    other = "非食品|食品价格|PPI|CPI|价格指数|企业商品|购进"
    return growth(name, neg) + [
        rf"{n}(?:(?!{other})[^。；]){{0,70}}?(?:同比|累计|平均|全年|上半年|前三季度|季度|涨幅为|降幅为)[^，。；]{{0,8}}"
        rf"(?:(?:上涨|下降|为|涨|降)[^，。；\d]{{0,3}}\d|持平)",
        rf"{n}(?:(?!{other})[^。；]){{0,30}}?[涨降]幅(?:(?!{other})[^。；]){{0,14}}(?:为|[由至][^，。；\d]{{0,8}})-?\d",
        rf"{n}[^，。；]{{0,16}}(?:持平|涨幅为|降幅为)"]


def level(name: str, neg: str = "") -> list[str]:
    """指标名后面跟数字。"""
    return [rf"{neg}(?:{name})[^，。；]{{0,20}}\d"]


_BUILD = {"growth": growth, "flow": flow, "price": price, "level": level}


@dataclass(frozen=True)
class Item:
    kind: str                      # indicator / phrase
    key: str
    group: str
    rx: tuple[re.Pattern, ...]
    gate: re.Pattern               # 先用它粗筛一句里有没有指标名，再跑 rx
    names: tuple[str, ...] = ()
    note: str = ""

    def find(self, text: str) -> re.Match | None:
        """text 已去掉空白。"""
        if not self.gate.search(text):
            return None
        return next((m for r in self.rx for m in [r.search(text)] if m), None)


def _before(part: dict) -> str:
    """指标名前面的限制：not_before 的字不要；only_after 要求在分句开头或紧跟这些字。"""
    out = "".join(f"(?<!{re.escape(w)})" for w in part.get("not_before", []))
    if part.get("only_after"):
        out += "(?:^|(?<=[，。；：、（(“])|" + "|".join(f"(?<={re.escape(w)})" for w in part["only_after"]) + ")"
    return out


def indicator_item(d: dict) -> Item:
    if d["kind"] not in KINDS:
        raise ValueError(f"{d['key']}：kind 只能是 {'、'.join(KINDS)}")
    out: list[str] = []
    names: list[str] = []
    for part in [d, *d.get("also", [])]:
        if part.get("patterns"):
            name = "|".join(part["patterns"])
            names.append(name)
            out += _BUILD[part["kind"]](name, _before(part))
    out += d.get("regex", [])
    if not out:
        raise ValueError(f"{d['key']}：patterns 和 regex 至少要有一个")
    gate = "|".join(names) if names and not d.get("regex") else "|".join(names + [r.split("[^")[0] for r in d.get("regex", [])])
    return Item("indicator", d["key"], d["group"], tuple(re.compile(x) for x in out), re.compile(gate),
                tuple(d.get("names", [])), d.get("note", ""))


def phrase_item(d: dict) -> Item:
    rx = tuple(re.compile(x) for x in d["patterns"])
    return Item("phrase", d["key"], d["group"], rx, re.compile("|".join(d["patterns"])), (), d.get("note", ""))


@lru_cache(maxsize=1)
def load_items() -> tuple[Item, ...]:
    out = [indicator_item(d) for d in tomllib.loads(INDICATORS.read_text(encoding="utf-8"))["indicator"]]
    if PHRASES.exists():
        out += [phrase_item(d) for d in tomllib.loads(PHRASES.read_text(encoding="utf-8"))["phrase"]]
    seen: set[tuple] = set()
    for it in out:
        if (it.kind, it.key) in seen:
            raise ValueError(f"{it.kind} {it.key} 重复")
        seen.add((it.kind, it.key))
    return tuple(out)


def fingerprint() -> str:
    """两张表加本文件的指纹：改了表或写法，出现矩阵要重算。"""
    h = hashlib.sha256()
    for p in (INDICATORS, PHRASES, Path(__file__)):
        h.update(p.read_bytes() if p.exists() else b"")
    return h.hexdigest()[:8]


@dataclass
class Hit:
    present: bool
    sids: list[int] = field(default_factory=list)
    excerpt: str = ""              # 第一处命中的原文片段（去掉空白）


class Presence:
    """执行报告各期、例会各期的出现矩阵，按需算、缓存。"""

    def __init__(self, corpus: Corpus, items: tuple[Item, ...] | None = None) -> None:
        self.corpus = corpus
        self.items = {(it.kind, it.key): it for it in (items if items is not None else load_items())}
        self.periods, self.index, self.version = corpus.periods, corpus.index, corpus.version
        self._text: dict[str, list[tuple[int, str, bool]]] = {}
        self._hit: dict[tuple[str, str, str], Hit] = {}

    def text(self, period: str) -> list[tuple[int, str, bool]]:
        """[(句编号, 去空白的句子, 是不是世界经济一节)]"""
        if period not in self._text:
            self._text[period] = [(s.sid, squeeze(s.text), s.abroad) for s in self.corpus.sents(period)]
        return self._text[period]

    def hit(self, kind: str, key: str, period: str) -> Hit:
        k = (kind, key, period)
        if k not in self._hit:
            it, out = self.items[(kind, key)], Hit(False)
            for sid, t, abroad in self.text(period):
                if abroad and kind == "indicator":
                    continue
                m = it.find(t)
                if m:
                    out.present = True
                    out.sids.append(sid)
                    out.excerpt = out.excerpt or m.group(0)
            if kind == "phrase" and not out.present:             # 正文没有，再看章节标题
                h = next((h for h in (squeeze(t) for _hp, t in self.corpus.heads(period)) if it.find(h)), None)
                if h:
                    out.present, out.excerpt = True, f"标题：{h}"
            self._hit[k] = out
        return self._hit[k]

    def run(self, kind: str, key: str, last: str, since: str | None = None) -> int:
        """从 last 往回连续几期都有。"""
        n, i = 0, self.index[last]
        while i >= 0 and (since is None or self.periods[i] >= since) and self.hit(kind, key, self.periods[i]).present:
            n, i = n + 1, i - 1
        return n

    def seen(self, kind: str, key: str, last: str, n: int) -> int:
        i = self.index[last]
        return sum(self.hit(kind, key, p).present for p in self.periods[max(0, i - n + 1):i + 1])
