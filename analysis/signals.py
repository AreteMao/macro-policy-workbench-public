"""信号：少了什么、断了什么、反了什么。一组对比算一次、存一份（change_signal），严、宽、确认三个口径是三个视图。

  .venv/bin/python -m analysis.signals run               # 增量：没算过、规则或核心表变了、标签变了的对比
  .venv/bin/python -m analysis.signals run --recompute   # 全部重算
  .venv/bin/python -m analysis.signals run --period 2026Q3
  .venv/bin/python -m analysis.signals status

几种方法取并集，同一件事合成一条，methods 记下是哪几种抓到的：
  core        核心指标、关键提法（analysis/presence.py），往回都有、本期没有
  claim       全文对全文的差集（analysis/claims.py）：上期报过、本期没报的比较和水平值
  group       按改动组、按指标比（原 summary_v2 的沉默 a、b、c、d）
  clause      断档分句：上期的分句，本期全文没有近似说法
  topic       话题断：整句删了，句子链条够长，按说法不够强
  section     整个小节没了；table 固定表没了（analysis/blocks.py）
  flip_value  数值反转；flip_word 疑似反转（规则提示）
  label       改写标签的“改在哪”含数据口径
全部存，不按门槛删；门槛只在视图里用（migrations/013）。只用本期和往期的文本，不看未来；“之后又出现”不存，查询时再算。
范围：pbc_mpr、align_v6、报告期 2016Q1 起，相邻期和同比都算。写库只在这个模块（和 signal_review、rewrite_labels）。
不 import rag。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from rapidfuzz import fuzz, process

from analysis import presence as core_layer
from analysis.blocks import BLOCK_RUN, Blocks
from analysis.chain import ALIGNER, Chain
from analysis.claims import CLAIM_FROM, Claims, domestic
from analysis.corpus import Corpus, squeeze
from analysis.persist import (
    Metrics, Phrases, Value, bare, base_ok, clause_at, is_compare, same_metric, split_clauses)
from analysis.presence import Presence
from analysis.rewrite_hints import comparison_hints, components, group_key
from analysis.rewrite_labels import comparison_labels, group_label, has_table
from analysis.sections import layer_of, rotating_at

PROGRAM = "signals_v1"
SERIES = "pbc_mpr"
FIRST_PERIOD = "2016Q1"
N_RUN = 8                  # 核心信号：往回连续 N 期；断档·强、话题断也用它
K_SEEN = 6                 # 断档·中：过去 N 期里至少几期
K_BROAD = 4                # 宽口径：过去 N 期里至少几期（claim、group 的 a 和 c、clause）
K_LEVEL = 5                # group 的 d 类：水平值指标过去 N 期里至少几期
GONE = 85                  # 说法没了：和本期全文各句的 partial_ratio 都低于它；例会仍有也用这个阈值
PRESENT = 75               # 说法在某一期出现过
REWORDED = 72              # 和本期某个分句的 fuzz.ratio 不低于它：可能换了说法
MERGE_MIN = 90             # 可能并入：删除句的长分句在本期某句里的 partial_ratio 下限
SNIP = 60

METHODS = ("core", "claim", "group", "clause", "topic", "section", "table", "flip_value", "flip_word", "label")
PARAMS = {"N": N_RUN, "k": K_SEEN, "k_broad": K_BROAD, "k_level": K_LEVEL, "gone": GONE, "present": PRESENT,
          "reworded": REWORDED, "merge": MERGE_MIN, "block_run": BLOCK_RUN}


def strict_cut(n: int) -> int:
    """断档的严历史门槛，按分句长度（去标点后的字数）。"""
    return 96 if n <= 12 else 90 if n <= 18 else 82


# ---------------------------------------------------------------------------
# 一条信号
# ---------------------------------------------------------------------------

@dataclass
class Signal:
    kind: str                                  # silent / gap / flip / section / table
    methods: set[str]
    period: str
    base_period: str
    old: list[int] = field(default_factory=list)
    new: list[int] = field(default_factory=list)
    group_key: str | None = None
    section: str | None = None
    layer: str | None = None
    domestic: bool = True
    rotating: bool = False
    item_key: str | None = None
    clause: str | None = None
    char_start: int | None = None
    char_end: int | None = None
    metric_names: list[str] = field(default_factory=list)
    category: str | None = None
    basis_old: str | None = None
    basis_new: str | None = None
    literal_old: str | None = None
    literal_new: str | None = None
    unit: str | None = None
    direction_old: int | None = None
    direction_new: int | None = None
    l: int = 0
    k: int = 0
    l_strict: int | None = None
    k_strict: int | None = None
    chain_l: int | None = None
    first_period: str | None = None
    reworded: bool = False
    seasonal: bool = False
    merged_to: int | None = None
    in_mpc: bool = False
    moved_to: int | None = None
    excerpt: str = ""
    detail: dict = field(default_factory=dict)      # 各方法自己的期数、分类：{"core": {"l":…, "k":…}, "claim": …, "group": {"cls":…, "fate":…}}
    values: set[tuple[int, int]] = field(default_factory=set)   # (句, 第几个数值)，合并同一件事时用，不存
    disc: tuple = ()                                # 稳定键里区分同类信号的部分

    @property
    def key(self) -> str:
        """稳定键：期次、类型、旧句编号、分句位置或（指标、类别、基准）的哈希。重算以后同一条信号键不变，判断才接得上。"""
        raw = json.dumps([self.period, self.base_period, self.kind, sorted(self.old), list(self.disc)], ensure_ascii=False)
        return hashlib.sha256(raw.encode()).hexdigest()[:20]


@dataclass
class Row:
    """sentence_change 的一行。"""
    change_id: int
    match: str
    content: str | None
    old: int | None
    new: int | None
    slot_diff: list | None


@dataclass
class Group:
    key: str
    olds: list[int]
    news: list[int]
    typ: str                       # same / data / rewrite
    rows: list[Row]


@dataclass
class Result:
    comparison_id: int
    period: str
    base_period: str
    signals: list[Signal]
    deleted: dict[int, dict]       # 删除句 → {"merged_to", "seasonal", "chain_l", "first"}，摘要的删除列表用
    labels_stamp: str = ""

    def count(self) -> dict[str, int]:
        c = Counter(m for s in self.signals for m in s.methods)
        return {m: c[m] for m in METHODS}


# ---------------------------------------------------------------------------
# 计算
# ---------------------------------------------------------------------------

class Engine:
    """一个系列的材料，跨对比共用缓存。"""

    def __init__(self, conn, series: str = SERIES, *, corpus: Corpus | None = None, mpc: Corpus | None = None,
                 chain: Chain | None = None, until: str | None = None) -> None:
        self.conn, self.series = conn, series
        self.corpus = corpus or Corpus(conn, series, until=until)
        self.mpc = mpc or Corpus(conn, "pbc_mpc", until=until)
        self.chain = chain or Chain(conn, series)
        self.presence, self.mpc_presence = Presence(self.corpus), Presence(self.mpc)
        self.phrases, self.mpc_phrases = Phrases(self.corpus), Phrases(self.mpc)
        self.metrics, self.claims, self.blocks = Metrics(self.corpus), Claims(self.corpus), Blocks(self.corpus)

    def overlay(self, period: str, sids: set[int]) -> Engine:
        """造题：在内存里去掉 period 的几句，其余材料共用。"""
        return Engine(self.conn, self.series, corpus=self.corpus.drop(period, sids), mpc=self.mpc, chain=self.chain)

    # ---- 入口 ----
    def comparison(self, period: str, against: str = "prev") -> tuple[int, str, str]:
        row = self.conn.execute(
            """SELECT c.comparison_id, c.base_version_id FROM comparison c
               WHERE c.new_version_id = %s AND c.aligner = %s AND c.compare_type = %s ORDER BY c.created_at DESC LIMIT 1""",
            (self.corpus.version[period], ALIGNER, against)).fetchone()
        if not row:
            raise ValueError(f"没有 {self.series} {period} 对 {against} 的 {ALIGNER} 对比")
        return row[0], period, self.corpus.period_of_version[row[1]]

    def compute(self, cid: int, period: str, base: str) -> Result:
        return _Comparison(self, cid, period, base).run()


class _Comparison:
    """一组对比的全部信号。"""

    def __init__(self, eng: Engine, cid: int, period: str, base: str) -> None:
        self.eng, self.cid, self.period, self.base = eng, cid, period, base
        self.corpus, self.met, self.phr = eng.corpus, eng.metrics, eng.phrases
        self.old, self.new = self.corpus.by_id(base), self.corpus.by_id(period)
        self.keep_old, self.keep_new = self.corpus.lasting(base), self.corpus.lasting(period)
        self.pos = {s.sid: i for i, s in enumerate(self.corpus.sents(base))}
        self.out: list[Signal] = []
        self.rows = self._rows()
        self._groups()

    # ---- 对齐 ----
    def _rows(self) -> list[Row]:
        rows = [Row(*r) for r in self.eng.conn.execute(
            """SELECT change_id, match, content, old_sentence_id, new_sentence_id, slot_diff FROM sentence_change
               WHERE comparison_id = %s ORDER BY change_id""", (self.cid,)).fetchall()]
        gone = self.corpus.dropped(self.period)
        if not gone:
            return rows
        out = [r for r in rows if r.new not in gone]                         # 造题：配的本期句去掉了，旧句按删除算
        still = {r.old for r in out if r.old}
        lost = dict.fromkeys(r.old for r in rows if r.new in gone and r.old and r.old not in still)
        return out + [Row(0, "deleted", None, o, None, None) for o in lost]

    def _groups(self) -> None:
        self.group_of: dict[int, Group] = {}
        self.groups: list[Group] = []
        paired = [{"old": r.old, "new": r.new, "row": r} for r in self.rows if r.match == "paired"]
        for comp in components(paired):
            rs = [x["row"] for x in comp]
            contents = {r.content for r in rs}
            typ = "same" if contents == {"identical"} else "data" if contents <= {"identical", "data_update"} else "rewrite"
            g = Group(group_key(comp), sorted({r.old for r in rs}, key=lambda s: self.pos.get(s, 0)), sorted({r.new for r in rs}), typ, rs)
            self.groups.append(g)
            for o in g.olds:
                self.group_of[o] = g
        self.deleted = list(dict.fromkeys(r.old for r in self.rows if r.match == "deleted" and r.old not in self.group_of))
        self.info: dict[int, dict] = {s: self._deleted_info(s) for s in self.deleted}

    def _deleted_info(self, sid: int) -> dict:
        L, first = self.eng.chain.run(sid)
        return {"merged_to": self._merged(sid), "seasonal": self.eng.chain.seasonal(sid), "chain_l": L, "first": first}

    def _merged(self, sid: int) -> int | None:
        """删除句去标点后最长的两个分句（≥ 10 字），在本期某句里几乎原样出现的那句。"""
        if not hasattr(self, "_new_bare"):
            sents = self.corpus.sents(self.period)
            self._new_bare = ([s.sid for s in sents], [bare(s.text) for s in sents])
        ids, texts = self._new_bare
        best = None
        for c in sorted((c.norm for c in split_clauses(self.old[sid].text, formula=True)), key=lambda c: -len(c))[:2]:
            r = process.extractOne(c, texts, scorer=fuzz.partial_ratio, score_cutoff=MERGE_MIN)
            if r and (best is None or r[1] > best[1]):
                best = (ids[r[2]], r[1])
        return best[0] if best else None

    def rotating_old(self, sid: int) -> bool:
        return rotating_at(self.old[sid].hp, self.keep_old) is not None

    def rotating_new(self, sid: int) -> bool:
        return rotating_at(self.new[sid].hp, self.keep_new) is not None

    def body(self, g: Group) -> bool:
        """正文：两边的句子不全在轮换内容里。"""
        return not (all(self.rotating_new(s) for s in g.news) and all(self.rotating_old(s) for s in g.olds))

    def signal(self, kind: str, method: str, olds: list[int], **kw) -> Signal:
        sid = olds[0] if olds else None
        s = Signal(kind, {method}, self.period, self.base, old=list(olds), **kw)
        if sid is not None:
            g = self.group_of.get(sid)
            s.section = s.section or self.old[sid].hp
            s.rotating = self.rotating_old(sid)
            if g:
                s.group_key, s.new = g.key, list(g.news)
            elif sid in self.info:
                i = self.info[sid]
                s.chain_l, s.seasonal, s.merged_to = i["chain_l"], i["seasonal"], i["merged_to"]
        s.layer = layer_of(s.section)
        return s

    # ---- 顺序：先单项，再让 core、label 往上合并 ----
    def run(self) -> Result:
        self._claim()
        self._group()
        self._clause()
        self._topic()
        self._core()
        self._blocks()
        self._flips()
        stamp = self._labels()
        return Result(self.cid, self.period, self.base, self.out, self.info, stamp)

    def _by_value(self, vals: set[tuple[int, int]]) -> Signal | None:
        return next((s for s in self.out if s.kind == "silent" and s.values & vals), None)

    # ---- claim：全文对全文 ----
    def _claim(self) -> None:
        if self.base < CLAIM_FROM:
            return
        for c, every in self.eng.claims.lost(self.base, self.period):
            sents = self.old[c.sid]
            L, K = self.eng.claims.run(c, self.base), self.eng.claims.seen(c, self.base, N_RUN)
            olds = list(dict.fromkeys(x.sid for x in every))
            s = self.signal("silent", "claim", olds, metric_names=list(c.names), category=c.m, basis_old=c.basis,
                            literal_old=c.literal, unit=c.unit, direction_old=c.direction, char_start=c.start, char_end=c.end,
                            l=L, k=K, domestic=domestic(sents.text, c.start, sents.abroad),
                            excerpt=self._snip(c.sid, c.start, c.end),
                            detail={"claim": {"l": L, "k": K, "k_name": self.eng.claims.named(c, self.base, N_RUN), "m": c.m}},
                            values={(x.sid, x.idx) for x in every},
                            disc=("claim", c.names[0], c.m, c.base))
            s.first_period = self._first(L)
            self.out.append(s)

    def _first(self, run: int) -> str | None:
        i = self.corpus.index[self.base] - run + 1
        return self.corpus.periods[i] if run and i >= 0 else None

    def _snip(self, sid: int, start: int, end: int) -> str:
        t = clause_at(self.old[sid].text, start, end)
        return t if len(t) <= SNIP else t[:SNIP] + "…"

    # ---- group：按改动组、按指标（原 summary_v2 的沉默） ----
    def _group(self) -> None:
        for g in self.groups:
            if g.typ != "same" and self.body(g):
                self._group_one(g.olds, g.news, False)
        for sid in self.deleted:
            if not self.rotating_old(sid):
                self._group_one([sid], [], True)

    def _group_one(self, olds: list[int], news: list[int], is_deleted: bool) -> None:
        seen: set[tuple] = set()
        fates = []
        for sid in olds:
            for v in self.met.at(self.base, sid):
                if is_compare(v.cat) and v.norm and v.key not in seen:
                    seen.add(v.key)
                    fates.append((v, *self._fate(v, news)))
        to_words = not is_deleted and any(v.cat for s in olds for v in self.met.at(self.base, s)) \
            and not any(v.cat for s in news for v in self.met.at(self.period, s))
        levels = self._levels_gone(olds)
        for v, fate, to in fates:
            if fate == "kept":
                continue
            K, L = self._persist(v)
            cls = "b" if to_words and fate == "lost" else "c" if is_deleted else "a"
            self._add_group(olds, v, cls, fate, K, L, to)
        for v, K, L in levels:
            if to_words:
                self._add_group(olds, v, "b", "lost", K, L, None)
            elif v.cat == "level" and K >= K_LEVEL and not any(v.norm in t for t in self.phr.pool(self.period)[1]):
                self._add_group(olds, v, "d", "lost", K, L, None)

    def _add_group(self, olds: list[int], v: Value, cls: str, fate: str, K: int, L: int, to: Value | None) -> None:
        info = {"cls": cls, "fate": fate, "k": K, "l": L}
        s = self._by_value({(v.sid, v.idx)})
        if s is None:
            text, hp_abroad = self.old[v.sid].text, self.old[v.sid].abroad
            s = self.signal("silent", "group", [v.sid], metric_names=[v.norm], category=v.cat, basis_old=v.basis,
                            literal_old=v.literal, unit=v.unit, direction_old=v.direction, char_start=v.start, char_end=v.end,
                            l=L, k=K, domestic=domestic(text, v.start, hp_abroad), excerpt=self._snip(v.sid, v.start, v.end),
                            values={(v.sid, v.idx)}, disc=("group", v.norm, v.cat, v.base, v.idx))
            s.first_period = self._first(L)
            self.out.append(s)
        elif fate != "moved":
            s.methods.add("group")
        s.detail["group"] = info
        if to is not None:
            s.basis_new = to.basis if fate == "rebased" else s.basis_new
            s.moved_to = to.sid

    def _fate(self, v: Value, news: list[int]) -> tuple[str, Value | None]:
        """上期一个比较类数值在本期的下落：同组还在 kept / 挪到别处 moved / 换比较基准 rebased / 没了 lost。"""
        p = self.period
        same = self.met.same(v, p)
        ok = [w for w in same if base_ok(v, w)]
        here = next((w for w in ok if w.sid in news), None)
        if here:
            return "kept", here
        listed = self.met.enumerated(v, p)
        here = next((w for w in listed if w.sid in news), None)
        if here:
            return "kept", here
        if ok or listed:
            return "moved", (ok or listed)[0]
        if same:
            return "rebased", next((w for w in same if w.sid in news), same[0])
        return "lost", None

    def _persist(self, v: Value) -> tuple[int, int]:
        return self.met.seen(v.norm, v.cat, self.base, N_RUN), self.met.run(v.norm, v.cat, self.base)

    def _levels_gone(self, olds: list[int]) -> list[tuple[Value, int, int]]:
        """不带比较的数值（水平值、占比）里，本期全文的数值里找不到同一指标的。"""
        out, seen = [], set()
        for sid in olds:
            for v in self.met.at(self.base, sid):
                if v.cat is None or is_compare(v.cat) or not v.norm or v.key in seen:
                    continue
                seen.add(v.key)
                if not any(same_metric(v.norm, w.norm) for w in self.met.of(self.period)):
                    out.append((v, *self._persist(v)))
        return out

    # ---- clause：断档分句 ----
    def _clause(self) -> None:
        self.gone: dict[int, list[Signal]] = defaultdict(list)      # 上期句 → 断掉的分句
        self.clauses: dict[int, int] = {}                           # 上期句 → 可查的分句数（话题断用）
        now = list(dict.fromkeys(c.norm for s in self.corpus.sents(self.period) for c in split_clauses(s.text, formula=True)))
        mpc = self.period in self.eng.mpc.index
        done: dict[str, Signal] = {}
        for sent in self.corpus.sents(self.base):
            cs = [c for c in split_clauses(sent.text) if not self.met.data_at(self.base, sent.sid, c.start, c.end)]
            self.clauses[sent.sid] = len(cs)
            for c in cs:
                if self.phr.near(c.norm, self.period, GONE):
                    continue
                if c.norm in done:
                    s = done[c.norm]
                    if sent.sid not in s.old:
                        s.old.append(sent.sid)
                        s.detail["clause"]["at"].append([sent.sid, c.start, c.end])
                    self.gone[sent.sid].append(s)
                    continue
                cut = strict_cut(len(c.norm))
                L, K = self.phr.run(c.norm, self.base, PRESENT), self.phr.seen(c.norm, self.base, N_RUN, PRESENT)
                near = process.extractOne(c.norm, now, scorer=fuzz.ratio, score_cutoff=REWORDED)
                s = self.signal("gap", "clause", [sent.sid], clause=c.raw, char_start=c.start, char_end=c.end, l=L, k=K,
                                l_strict=self.phr.run(c.norm, self.base, cut),
                                k_strict=self.phr.seen(c.norm, self.base, N_RUN, cut), reworded=near is not None,
                                in_mpc=mpc and self.eng.mpc_phrases.near(c.norm, self.period, GONE),
                                domestic=not sent.abroad, excerpt=c.raw if len(c.raw) <= SNIP else c.raw[:SNIP] + "…",
                                detail={"clause": {"l": L, "k": K, "at": [[sent.sid, c.start, c.end]]}},
                                disc=("clause", c.start))
                s.first_period = self._first(L)
                done[c.norm] = s
                self.gone[sent.sid].append(s)
                self.out.append(s)

    def _topic(self) -> None:
        """话题断：正文的删除句按句子链条连续 N 期，按说法不够强也不够中；各分句在本期都还有近似说法的不算。"""
        for sid in self.deleted:
            i = self.info[sid]
            if self.rotating_old(sid) or i["chain_l"] < N_RUN or i["seasonal"] or i["merged_to"]:
                continue
            got = self.gone.get(sid, [])
            if any(s.detail["clause"]["l"] >= N_RUN or s.detail["clause"]["k"] >= K_SEEN for s in got):
                continue
            if not got and self.clauses.get(sid):
                continue
            t = self.old[sid].text
            s = self.signal("gap", "topic", [sid], l=i["chain_l"], k=len(self.eng.chain.seen(sid, N_RUN)), first_period=i["first"],
                            domestic=not self.old[sid].abroad, excerpt=t if len(t) <= SNIP else t[:SNIP] + "…",
                            detail={"topic": {"l": i["chain_l"]}}, disc=("topic",))
            self.out.append(s)

    # ---- core：核心指标、关键提法 ----
    def _core(self) -> None:
        pr = self.eng.presence
        for (kind, key) in pr.items:
            if pr.hit(kind, key, self.period).present or not pr.hit(kind, key, self.base).present:
                continue
            L, K = pr.run(kind, key, self.base), pr.seen(kind, key, self.base, N_RUN)
            hit = pr.hit(kind, key, self.base)
            s = self._core_value(key, hit.sids) if kind == "indicator" else self._core_clause(key, hit.sids)
            if s is None:
                sid = hit.sids[0] if hit.sids else None
                s = self.signal("silent" if kind == "indicator" else "gap", "core", hit.sids, excerpt=hit.excerpt,
                                domestic=True, disc=("core", key))
                if sid is None:
                    s.section = "章节标题"
                if kind == "phrase":
                    s.clause = hit.excerpt
                self.out.append(s)
            s.methods.add("core")
            s.item_key, s.l, s.k, s.first_period = key, L, K, self._first(L)
            s.detail["core"] = {"l": L, "k": K, "item": key, "excerpt": hit.excerpt}
            if kind == "phrase" and self.period in self.eng.mpc.index:
                s.in_mpc = s.in_mpc or self.eng.mpc_presence.hit("phrase", key, self.period).present

    def _core_value(self, key: str, sids: list[int]) -> Signal | None:
        """核心指标的命中落在哪个数值上；那个数值已经是一条信号的，合成一条。"""
        it = self.eng.presence.items[("indicator", key)]
        for sid in sids:
            text = self.old[sid].text
            keep = [i for i, ch in enumerate(text) if not ch.isspace()]           # 去空白后的下标 → 原下标
            m = it.find(squeeze(text))
            if not m:
                continue
            at = keep[m.end() - 1]
            v = next((v for v in self.met.at(self.base, sid) if v.start <= at < v.end), None)
            s = self._by_value({(sid, v.idx)}) if v else None
            if s is not None and "core" not in s.methods:
                return s
        return None

    def _core_clause(self, key: str, sids: list[int]) -> Signal | None:
        it = self.eng.presence.items[("phrase", key)]
        for sid in sids:
            text = self.old[sid].text
            keep = [i for i, ch in enumerate(text) if not ch.isspace()]
            m = it.find(squeeze(text))
            if not m:
                continue
            a, b = keep[m.start()], keep[m.end() - 1]
            for s in self.gone.get(sid, []):
                at = next((x for x in s.detail["clause"]["at"] if x[0] == sid), None)
                if at and at[1] <= a < at[2] and "core" not in s.methods and a <= b:
                    return s
        return None

    # ---- 整块没了 ----
    def _blocks(self) -> None:
        for g in self.eng.blocks.lost(self.base, self.period):
            under = [s.sid for s in self.corpus.sents(self.base) if s.hp and (s.hp == g.hp or s.hp.startswith(g.hp + " > "))] \
                if g.kind == "section" else []
            s = Signal(g.kind, {g.kind}, self.period, self.base, old=under, section=g.section,
                       layer=layer_of(g.section), clause=g.hp if g.kind == "table" else g.hp.split(" > ")[-1],
                       metric_names=[g.name], l=g.run, k=g.seen, first_period=g.first, excerpt=g.hp.split(" > ")[-1],
                       detail={g.kind: {"l": g.run, "k": g.seen, "sentences": len(under)}}, disc=(g.kind, g.name))
            s.rotating = rotating_at(g.section, self.keep_old) is not None
            s.domestic = not any(self.old[x].abroad for x in under[:1])
            self.out.append(s)

    # ---- 方向反转 ----
    def _flips(self) -> None:
        hints = comparison_hints(self.eng.conn, self.cid)
        for g in self.groups:
            if g.typ == "same" or not self.body(g):
                continue
            slots = [x for r in g.rows for x in (r.slot_diff or []) if x.get("flip")]
            for i, x in enumerate(slots):
                name = x.get("metric") or ""
                s = self.signal("flip", "flip_value", g.olds, metric_names=[n for n in (name, x.get("metric_old")) if n],
                                category=x.get("kind"), literal_old=x.get("old"), literal_new=x.get("new"), unit=x.get("unit"),
                                direction_old=x.get("dir_old"), direction_new=x.get("dir_new"),
                                excerpt=f"{name} {x.get('old')}{x.get('unit_old', x.get('unit', ''))} → {x.get('new')}{x.get('unit', '')}",
                                detail={"flip_value": {"slot": x, "metric_old": x.get("metric_old")}},
                                disc=("flip_value", name, x.get("old"), i))
                s.domestic = not self.old[g.olds[0]].abroad
                self.out.append(s)
            if not slots and g.typ == "rewrite":
                h = next((hints[(r.old, r.new)] for r in g.rows if (r.old, r.new) in hints), None)
                fl = [x["hint"] for x in (h["hints"] if h else []) if x["rule"] == "flip"]
                if fl:
                    s = self.signal("flip", "flip_word", g.olds, excerpt=fl[0].replace("疑似方向反转：", ""),
                                    detail={"flip_word": {"hint": fl[0]}}, disc=("flip_word",))
                    s.domestic = not self.old[g.olds[0]].abroad
                    self.out.append(s)

    # ---- 标签：改在哪含数据口径 ----
    def _labels(self) -> str:
        labels = comparison_labels(self.eng.conn, self.cid)
        for g in self.groups:
            lb = group_label(g.rows, labels)
            if lb is None or "数据口径" not in lb.where or not self.body(g):
                continue
            own = [s for s in self.out if s.kind == "silent" and s.group_key == g.key
                   and s.methods & {"claim", "group", "core"}]
            info = {"basis": lb.basis, "direction": lb.direction, "source": lb.source}
            for s in own:
                s.methods.add("label")
                s.detail["label"] = info
            if not own:
                t = self.old[g.olds[0]].text
                s = self.signal("silent", "label", g.olds, excerpt=lb.basis or t[:SNIP], detail={"label": info}, disc=("label",))
                s.domestic = not self.old[g.olds[0]].abroad
                self.out.append(s)
        return labels_stamp(labels)


def labels_stamp(labels: dict) -> str:
    """这组对比的标签的指纹：标签变了，label 一类要重算。"""
    if not labels:
        return ""
    raw = json.dumps(sorted((o, n, x.run, x.label, x.where) for (o, n), x in labels.items()), ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()[:8]


# ---------------------------------------------------------------------------
# 三个口径（和 migrations/013 的视图同一套门槛；视图是准的，这里给不入库时的测试和造题用）
# ---------------------------------------------------------------------------

def is_strict(s: Signal) -> bool:
    return ("core" in s.methods and s.l >= N_RUN) or "flip_value" in s.methods


def broad_by(s: Signal) -> set[str]:
    """让这条信号进宽口径的方法。"""
    out = s.methods & {"core", "topic", "flip_value", "flip_word", "label"}
    c = s.detail.get("claim")
    if "claim" in s.methods and s.domestic and s.category != "delta" and max(c["k"], c["k_name"]) >= K_BROAD:
        out.add("claim")
    g = s.detail.get("group")
    if "group" in s.methods and g["fate"] != "moved" and (g["cls"] in "bd" or g["k"] >= K_BROAD):
        out.add("group")
    if "clause" in s.methods and s.detail["clause"]["k"] >= K_BROAD:
        out.add("clause")
    if s.methods & {"section", "table"} and s.l >= BLOCK_RUN:
        out |= s.methods & {"section", "table"}
    return out


# ---------------------------------------------------------------------------
# 写库
# ---------------------------------------------------------------------------

_COLS = ("signal_key", "comparison_id", "program", "kind", "methods", "old_sentence_ids", "new_sentence_ids", "group_key", "section",
         "layer", "domestic", "rotating", "item_key", "clause", "char_start", "char_end", "metric_names", "category", "basis_old",
         "basis_new", "literal_old", "literal_new", "unit", "direction_old", "direction_new", "l", "k", "l_strict", "k_strict",
         "chain_l", "first_period", "reworded", "seasonal", "merged_to", "in_mpc", "moved_to", "excerpt", "detail")


def _record(s: Signal, cid: int, jsonb) -> tuple:
    return (s.key, cid, PROGRAM, s.kind, sorted(s.methods, key=METHODS.index), s.old, s.new, s.group_key, s.section, s.layer,
            s.domestic, s.rotating, s.item_key, s.clause, s.char_start, s.char_end, s.metric_names, s.category, s.basis_old,
            s.basis_new, s.literal_old, s.literal_new, s.unit, s.direction_old, s.direction_new, s.l, s.k, s.l_strict, s.k_strict,
            s.chain_l, s.first_period, s.reworded, s.seasonal, s.merged_to, s.in_mpc, s.moved_to, s.excerpt, jsonb(s.detail))


def params(stamp: str) -> dict:
    return {**PARAMS, "fingerprint": core_layer.fingerprint(), "labels": stamp}


def write(conn, r: Result) -> None:
    """一组对比一个事务：先删这组旧行，再写新行，再写 signal_status。"""
    from psycopg.types.json import Jsonb
    with conn.transaction():
        conn.execute("DELETE FROM change_signal WHERE comparison_id = %s", (r.comparison_id,))
        with conn.cursor() as cur:
            cur.executemany(f"INSERT INTO change_signal ({', '.join(_COLS)}) VALUES ({', '.join(['%s'] * len(_COLS))})",
                            [_record(s, r.comparison_id, Jsonb) for s in r.signals])
        conn.execute(
            """INSERT INTO signal_status (comparison_id, program, params, counts, deleted, computed_at)
               VALUES (%s, %s, %s, %s, %s, now())
               ON CONFLICT (comparison_id) DO UPDATE SET program = excluded.program, params = excluded.params,
                   counts = excluded.counts, deleted = excluded.deleted, computed_at = excluded.computed_at""",
            (r.comparison_id, PROGRAM, Jsonb(params(r.labels_stamp)), Jsonb(r.count()),
             Jsonb({str(k): v for k, v in r.deleted.items()})))


def write_presence(conn, eng: Engine) -> int:
    """出现矩阵：没算过、或核心表变了的文本版本重算。返回写了几个版本。"""
    fp, n = core_layer.fingerprint(), 0
    for corpus, pr, kinds in ((eng.corpus, eng.presence, ("indicator", "phrase")), (eng.mpc, eng.mpc_presence, ("phrase",))):
        items = [k for k in pr.items if k[0] in kinds]
        have = dict(conn.execute("SELECT version_id, count(*) FROM signal_presence WHERE series = %s AND fingerprint = %s GROUP BY 1",
                                 (corpus.series, fp)).fetchall())
        todo = [p for p in corpus.periods if have.get(corpus.version[p], 0) != len(items)]
        with conn.transaction():
            for p in todo:
                conn.execute("DELETE FROM signal_presence WHERE version_id = %s", (corpus.version[p],))
                with conn.cursor() as cur:
                    cur.executemany(
                        """INSERT INTO signal_presence (item_kind, item_key, version_id, series, present, sentence_ids, excerpt, fingerprint)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                        [(k, key, corpus.version[p], corpus.series, h.present, h.sids, h.excerpt, fp)
                         for k, key in items for h in [pr.hit(k, key, p)]])
        n += len(todo)
    return n


def targets(conn, period: str | None = None) -> list[tuple[int, str, str, str]]:
    """要算的对比：(comparison_id, 本期, 上期, 类型)，按期次。"""
    return conn.execute(
        """SELECT DISTINCT ON (n.period_start, c.compare_type) c.comparison_id, n.period_label, o.period_label, c.compare_type
           FROM comparison c JOIN document n ON n.canonical_version_id = c.new_version_id
           JOIN document o ON o.canonical_version_id = c.base_version_id
           JOIN doc_series ds ON ds.series_id = n.series_id
           WHERE ds.code = %s AND c.aligner = %s AND c.compare_type IN ('prev', 'yoy') AND n.period_label >= %s
             AND (%s::text IS NULL OR n.period_label = %s)
           ORDER BY n.period_start, c.compare_type, c.created_at DESC, c.comparison_id DESC""",
        (SERIES, ALIGNER, FIRST_PERIOD, period, period)).fetchall()


class PartialFailure(Exception):
    """个别对比没算成，其余已写入。"""


def fresh(status: tuple | None, stamp: str) -> bool:
    return status is not None and status[0] == PROGRAM and status[1] == params(stamp)


def run(conn, *, recompute: bool = False, period: str | None = None, log=print) -> int:
    """补算，返回算了几组对比。库里没有表时提示并返回 0（流水线不因此中断）。"""
    if not has_table(conn, "change_signal"):
        log("库里没有 change_signal：先执行 psql -d policydb -f migrations/013_change_signal.sql，这一步跳过")
        return 0
    t0 = time.monotonic()
    eng = Engine(conn)
    log(f"出现矩阵：重算 {write_presence(conn, eng)} 个文本版本")
    done = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT comparison_id, program, params FROM signal_status").fetchall()}
    n, failed = 0, []
    for cid, new, old, ctype in targets(conn, period):
        if not recompute and fresh(done.get(cid), labels_stamp(comparison_labels(conn, cid))):
            continue
        try:
            r = eng.compute(cid, new, old)
            write(conn, r)
        except Exception as e:                        # 一组出错不影响别的期；连接断了会在下一组再抛出
            if conn.closed:
                raise
            failed.append(f"{new} 对 {old}（{ctype}）：{type(e).__name__}: {e}")
            log(f"✗ {failed[-1]}")
            continue
        n += 1
        log(f"{new} 对 {old}（{ctype}）：{len(r.signals)} 条，" + "，".join(f"{k} {v}" for k, v in r.count().items() if v))
    log(f"算了 {n} 组对比，{time.monotonic() - t0:.0f} 秒" + (f"；失败 {len(failed)} 组" if failed else ""))
    if failed:
        raise PartialFailure(failed)
    return n


def status(conn) -> list[str]:
    """每组对比算没算、过期没有、各方法条数。"""
    if not has_table(conn, "signal_status"):
        return ["库里没有 signal_status：先执行 psql -d policydb -f migrations/013_change_signal.sql"]
    rows = {r[0]: r[1:] for r in conn.execute("SELECT comparison_id, program, params, counts, computed_at FROM signal_status").fetchall()}
    newer = dict(conn.execute(
        """SELECT c.comparison_id, max(v.created_at) FROM comparison c JOIN document n ON n.canonical_version_id = c.new_version_id
           JOIN document d ON d.series_id = n.series_id AND d.period_start < n.period_start
           JOIN text_version v ON v.version_id = d.canonical_version_id GROUP BY 1""").fetchall())
    out = []
    for cid, new, old, ctype in targets(conn):
        st = rows.get(cid)
        if not st:
            out.append(f"{new} 对 {old}（{ctype}）：没算")
            continue
        why = []
        if not fresh((st[0], st[1]), labels_stamp(comparison_labels(conn, cid))):
            why.append("规则、核心表或标签变了，运行 run 补算")
        if newer.get(cid) and newer[cid] > st[3]:
            why.append("往期文本版本变了，L、K 可能变，建议 --recompute")
        out.append(f"{new} 对 {old}（{ctype}）：" + "，".join(f"{k} {v}" for k, v in st[2].items() if v) + (f"｜{'；'.join(why)}" if why else ""))
    return out


def main(argv: list[str] | None = None) -> int:
    import psycopg
    ap = argparse.ArgumentParser(description="信号：计算入库")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("run", help="补算")
    p.add_argument("--recompute", action="store_true")
    p.add_argument("--period")
    sub.add_parser("status", help="每组对比算没算")
    args = ap.parse_args(argv)
    with psycopg.connect(dbname=os.environ.get("PGDATABASE", "policydb"), autocommit=True) as conn:
        if args.cmd == "status":
            print("\n".join(status(conn)))
        else:
            try:
                run(conn, recompute=getattr(args, "recompute", False), period=getattr(args, "period", None))
            except PartialFailure:
                from fetcher.common import EXIT_PARTIAL
                return EXIT_PARTIAL
    return 0


if __name__ == "__main__":
    sys.exit(main())
