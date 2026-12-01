"""整块没了：往回连续几期都有的小节、固定表，本期没有。

小节  标题去掉编号和标点，和本期所有小节标题的 fuzz.ratio 最高 < GONE，而且往回连续 RUN 期以上都有近似标题（≥ SAME）。专栏不算。
表格  表题去掉“表 N”和期次，同样的办法，阈值 TABLE / TABLE。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from rapidfuzz import fuzz

from analysis.corpus import Corpus, squeeze
from analysis.sections import segs, title

SEC_GONE, SEC_SAME = 60, 70
TABLE_GONE, TABLE_SAME = 75, 75
BLOCK_RUN = 4

_PERIODIC = re.compile(
    r"^表\d{0,2}(?=20\d\d年|\D|$)|\d{4}年(?:以来|末)?|第?[一二三四]季度末?|前三季度|[上下]半年|前两个月|全年|\d+[-~～—至]\d+月|\d+月末?|[年季月]末")


@dataclass(frozen=True)
class Gone:
    kind: str                      # section / table
    hp: str                        # 小节的章节路径；表格为表题原文
    name: str                      # 归一后的标题
    run: int                       # 往回连续几期（含上期）
    seen: int                      # 近 8 期里有几期
    first: str                     # 最早一期
    section: str | None            # 小节自己的路径；表格所在的章节路径


def table_name(caption: str) -> str:
    """去掉表号、期次、括号里的说明（“利率互换（含标准利率互换）交易情况”和“利率互换交易情况”是一张表）、标点。"""
    t = _PERIODIC.sub("", re.sub(r"[（(].*?[)）]", "", squeeze(caption)))        # 旧 PDF 的“表1 0 201 6年”先去空白
    return re.sub(r"[，。；：、《》“”]", "", t)


class Blocks:
    def __init__(self, corpus: Corpus) -> None:
        self.corpus = corpus
        self._sec: dict[str, list[tuple[str, str]]] = {}
        self._tab: dict[str, list[tuple[str, str]]] = {}

    def sections(self, period: str) -> list[tuple[str, str]]:
        """[(章节路径, 归一标题)]，专栏及其下级不算。"""
        if period not in self._sec:
            out = [(hp, title(segs(hp)[-1])) for hp, _t in self.corpus.heads(period) if hp and "专栏" not in hp]
            self._sec[period] = [(hp, n) for hp, n in out if n]
        return self._sec[period]

    def tables(self, period: str) -> list[tuple[str, str]]:
        if period not in self._tab:
            out = [(t, table_name(t)) for _hp, t in self.corpus.captions(period)]
            self._tab[period] = [(t, n) for t, n in out if n]
        return self._tab[period]

    def _lost(self, kind: str, of, old: str, new: str, gone: int, same: int) -> list[Gone]:
        now = [n for _hp, n in of(new)]
        near = lambda n, p, cut: any(fuzz.ratio(n, x) >= cut for _hp, x in of(p))        # noqa: E731
        out, done = [], set()
        ps = self.corpus.periods
        at = {} if kind == "section" else {t: hp for hp, t in self.corpus.captions(old)}
        for hp, n in of(old):
            if n in done or any(fuzz.ratio(n, x) >= gone for x in now):
                continue
            done.add(n)
            i = self.corpus.index[old]
            run = 0
            while i >= 0 and near(n, ps[i], same):
                run, i = run + 1, i - 1
            seen = sum(near(n, p, same) for p in self.corpus.back(old, 8))
            out.append(Gone(kind, hp, n, run, seen, ps[i + 1], at.get(hp) if kind == "table" else hp))
        return out

    def lost(self, old: str, new: str) -> list[Gone]:
        """全部没了的小节、表格，不按 run 筛。"""
        return self._lost("section", self.sections, old, new, SEC_GONE, SEC_SAME) + \
            self._lost("table", self.tables, old, new, TABLE_GONE, TABLE_SAME)
