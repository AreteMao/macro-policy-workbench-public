"""一个系列各期的文本材料：句子、句中数值、标题、表题。按期读库、缓存；各种信号方法都从这里取，不各自查库。

until   只看到这一期为止（“不看未来”的测试用）；
drop()  复制一份，在内存里去掉某一期的几句（造题查漏报用），不写库。
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass

from analysis.sections import ROTATE_RUN, abroad, segs, title

EXTRACTOR = "slots_v3"


@dataclass(frozen=True)
class Sent:
    sid: int
    text: str                      # 换行换成空格，字符位置不变
    hp: str | None
    para: int                      # block_id

    @property
    def abroad(self) -> bool:
        return abroad(self.hp)


class Corpus:
    def __init__(self, conn, series: str = "pbc_mpr", *, until: str | None = None) -> None:
        self.conn, self.series = conn, series
        rows = [r for r in conn.execute(
            """SELECT d.period_label, d.canonical_version_id FROM document d JOIN doc_series ds ON ds.series_id = d.series_id
               WHERE ds.code = %s AND d.canonical_version_id IS NOT NULL ORDER BY d.period_start""", (series,))
            if until is None or r[0] <= until]
        self.periods: list[str] = [r[0] for r in rows]
        self.version: dict[str, int] = dict(rows)
        self.period_of_version = {v: p for p, v in self.version.items()}
        self.index = {p: i for i, p in enumerate(self.periods)}
        self._sents: dict[str, list[Sent]] = {}
        self._vals: dict[str, list[tuple]] = {}
        self._heads: dict[str, list[tuple[str, str]]] = {}
        self._caps: dict[str, list[str]] = {}
        self._tables: dict[str, list[str]] = {}
        self._lasting: dict[str, frozenset[str]] = {}
        self._dropped: dict[str, frozenset[int]] = {}

    def back(self, period: str, n: int) -> list[str]:
        """到 period 为止的 n 期（含 period）。"""
        i = self.index[period]
        return self.periods[max(0, i - n + 1):i + 1]

    def prev(self, period: str) -> str | None:
        i = self.index[period]
        return self.periods[i - 1] if i else None

    # ---- 句子 ----
    def sents(self, period: str) -> list[Sent]:
        if period not in self._sents:
            self._sents[period] = [Sent(sid, t.replace("\n", " "), hp, bid) for sid, t, hp, bid in self.conn.execute(
                """SELECT s.sentence_id, s.text, b.heading_path, b.block_id FROM sentence s JOIN block b ON b.block_id = s.block_id
                   WHERE s.version_id = %s ORDER BY s.ordinal""", (self.version[period],))]
        return self._sents[period]

    def by_id(self, period: str) -> dict[int, Sent]:
        return {s.sid: s for s in self.sents(period)}

    # ---- 句中数值：(句, idx, 指标名, kind, basis, 数字, 单位, 起, 止, 方向) ----
    def values(self, period: str) -> list[tuple]:
        if period not in self._vals:
            self._vals[period] = self.conn.execute(
                """SELECT v.sentence_id, v.idx, coalesce(v.metric, ''), v.kind, v.basis, coalesce(v.literal, ''),
                          coalesce(v.unit, ''), v.char_start, v.char_end, v.direction
                   FROM sentence_value v JOIN sentence s ON s.sentence_id = v.sentence_id
                   WHERE s.version_id = %s AND v.extractor = %s ORDER BY s.ordinal, v.idx""",
                (self.version[period], EXTRACTOR)).fetchall()
        return self._vals[period]

    # ---- 标题、表题、表格文字 ----
    def heads(self, period: str) -> list[tuple[str, str]]:
        """[(章节路径, 标题原文)]，全文顺序。"""
        if period not in self._heads:
            self._heads[period] = [(hp or t, t.replace("\n", " ").strip()) for hp, t in self.conn.execute(
                "SELECT heading_path, text FROM block WHERE version_id = %s AND block_type = 'heading' ORDER BY ordinal",
                (self.version[period],))]
        return self._heads[period]

    def captions(self, period: str) -> list[tuple[str, str]]:
        """[(所在章节路径, 表题)]（“表 N ……”，“（续）”不要）。"""
        if period not in self._caps:
            self._caps[period] = [(hp, t) for hp, t in self.conn.execute(
                """SELECT heading_path, replace(text, E'\\n', ' ') FROM block WHERE version_id = %s AND block_type = 'caption'
                   AND text ~ '^\\s*表' ORDER BY ordinal""", (self.version[period],)) if "（续）" not in t]
        return self._caps[period]

    def tables(self, period: str) -> list[str]:
        if period not in self._tables:
            self._tables[period] = [t for (t,) in self.conn.execute(
                "SELECT text FROM block WHERE version_id = %s AND block_type = 'table' ORDER BY ordinal",
                (self.version[period],))]
        return self._tables[period]

    # ---- 轮换：行业分析里连续几期都有的小节算正文 ----
    def _industry(self, period: str) -> frozenset[str]:
        out = set()
        for hp, _t in self.heads(period):
            s = segs(hp)
            for i, seg in enumerate(s):
                if "行业分析" in seg and i == len(s) - 1 and title(seg) != "行业分析":
                    out.add(title(seg))                       # “（七）房地产行业分析”自成一节
                if i and "行业分析" in s[i - 1] and i == len(s) - 1 and "专栏" not in seg:
                    out.add(title(seg))
        return frozenset(out)

    def lasting(self, period: str) -> frozenset[str]:
        """到 period 为止连续 ROTATE_RUN 期以上都有的行业分析小节（归一后的名字）。只看本期和往期。"""
        if period not in self._lasting:
            ps = self.back(period, ROTATE_RUN)
            self._lasting[period] = frozenset.intersection(*(self._industry(p) for p in ps)) if len(ps) == ROTATE_RUN \
                else frozenset()
        return self._lasting[period]

    # ---- 造题 ----
    def drop(self, period: str, sids: set[int]) -> Corpus:
        """去掉 period 的几句（句子和它们的数值），其余共用缓存。"""
        c = copy.copy(self)
        c._sents = dict(self._sents)
        c._vals = dict(self._vals)
        c._sents[period] = [s for s in self.sents(period) if s.sid not in sids]
        c._vals[period] = [v for v in self.values(period) if v[0] not in sids]
        c._dropped = {**self._dropped, period: frozenset(sids)}
        return c

    def dropped(self, period: str) -> frozenset[int]:
        return self._dropped.get(period, frozenset())


def squeeze(text: str) -> str:
    return re.sub(r"\s+", "", text)
