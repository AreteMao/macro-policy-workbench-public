"""变化摘要：整份报告对比时 Agent 先读的一页（prepare_comparison 一并生成）。只读库，只写 rag/output/compare/。

  rag/output/compare/pbc_mpr_2026Q3_vs_2026Q2_summary.md

两层：
  第一层  本期目录：内容摘要、第一部分……第五部分，粒度到“部分 > 一级小节”（更下级的不单列，条目里写小节名）；
          上期有、本期找不到对应章节的放在最后一个节点“上期独有章节”。每个节点一行：对应上期哪一节、计数（只计正文）、
          三份文件的行号；轮换内容（专栏、“行业分析”下每期换题目的小节）单列一行，不计入计数，也不进第二层；
          本期的专栏另列要点句。
  第二层  节点内部按变化类型，固定顺序：整块没了、断档、沉默、方向反转、改写、新增和删除、数据更新、原样（只写计数）。
          每类有上限（limits_for），其余写计数。条目：类型、句编号、程序截取的原文片段、对照稿行号。

复用对照稿的 Redline：行、改动组、章节对应、规则提示、删除句归属都和对照稿同一套，节点计数加上轮换内容就是
对照稿该节开头的统计。只做执行报告 pbc_mpr，2016Q1 起（之前锚点少，专栏、行业分析识别不全）；例会 pbc_mpc 不做。

断档、沉默、方向反转、整块没了都是信号，由 analysis/signals.py 算好存在库里，这里只读库、排序、限条数、渲染，不判断：
  核心  严口径（核心指标、提法往回连续 8 期以上都有、本期没有），置顶；
  确认  宽口径里筛过、程序复核通过的；
  宽口径只写计数，“另有 N 条候选，见 signals(scope="broad")”。
这组对比的信号还没算：不现算，prepare_comparison 返回“请用户运行 python -m analysis.signals run”，照常给对照稿和全文。
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from analysis.corpus import Corpus
from analysis.persist import Clause, Metrics, Phrases, clause_at, is_compare, split_clauses
from analysis.rewrite_labels import ASPECTS, LABELS, Label
from analysis.sections import node_of, rotating_at, rotating_unit, segs
from analysis.signals import N_RUN, Result, broad_by, is_strict
from rag import tools
from rag.tools import ALIGNER, QueryError

PROGRAM = "summary_v3"
FIRST_PERIOD = date(2016, 1, 1)
GONE = 85                  # 新分句：和上期全文各句的 partial_ratio 都低于它
PRESENT = 75               # “首次”：过去 FIRST_BACK 期全文里都没有不低于它的
FIRST_BACK = 24
SNIP = 35                  # 原文片段最多几个字（在分句处截断）
CLAUSE_SNIP = 25           # 沉默：数值所在的分句最多几个字
FRESH_SNIP = 60            # 新分句、断档分句最多几个字
FRESH_MAX = 2              # 改写、新增每条最多列几个新分句
POINT_SNIP = 40            # 专栏要点句最多几个字
POINT_MAX = 8              # 每个专栏最多几句要点
DIFF_CTX = 4               # 改写的字级差异：每处改动前后各留几个字
DIFF_MAX = 50              # 改写的字级差异最多几个字
DATA_SLOTS = 1             # 数据更新每条最多列几项
UNJUDGED_MAX = 3           # 已有标签的节里，未判的改写最多列几组（改写不限的节不限）
LIMIT = {"block": None, "gap": 5, "silent": 5, "flip": 5, "rewrite": 8, "added": 5, "deleted": 5, "data": 5}
NODE_APPENDIX = "上期独有章节"

_SUB_NO = re.compile(r"^(?:（[一二三四五六七八九十]+）|\d+\.|[一二三四五六七八九十]+、)")
_POINT = re.compile(r"^(?:[一二三四五六七八九十]+是|首先|下一步)")
_CAPTION = re.compile(r"^[图表].*[^。！？；：]$")
REL_ZH = {"match": "一一对应", "merge": "由上期几节合并", "split": "上期一节拆分而来", "partial": "部分对应",
          "title_only": "只是标题相同（无锚点）", "new": "本期新出现", "dropped": "上期独有"}


def limits_for(hp: str, override: dict | None = None) -> dict:
    """每个节点的上限（None = 不限）：内容摘要、第五部分“二、”的改写、新增、删除不限；第四部分“一、”（世界经济）压得更紧。"""
    parts = segs(hp)
    sub = parts[1] if len(parts) > 1 else ""
    lim = dict(LIMIT)
    if hp == "内容摘要" or (hp.startswith("第五部分") and sub.startswith("二、")):
        lim.update(rewrite=None, added=None, deleted=None)
    elif hp.startswith("第四部分") and sub.startswith("一、"):
        lim.update(rewrite=3, added=2, deleted=2, data=2)
    return {**lim, **(override or {})}


def skip_reason(series: str, period: str) -> str | None:
    """不生成摘要的原因；生成时返回 None。"""
    if series == "pbc_mpc":
        return "例会新闻稿（pbc_mpc）这一轮不做变化摘要"
    if series != "pbc_mpr":
        return f"变化摘要只做执行报告 pbc_mpr，不做 {series}"
    if tools.parse_period(period)[1] < FIRST_PERIOD:
        return "2016 年以前不做变化摘要：章节锚点少，专栏、行业分析识别不全"
    return None


# ---------------------------------------------------------------------------
# 信号：从库里读（或测试时给内存里的结果）
# ---------------------------------------------------------------------------

@dataclass
class Sig:
    """change_signal 的一行，摘要要用的几列。"""
    key: str
    kind: str                      # silent / gap / flip / section / table
    methods: list[str]
    old: list[int]
    new: list[int]
    section: str | None
    item: str | None
    clause: str | None
    char_start: int | None
    char_end: int | None
    names: list[str]
    basis_old: str | None
    basis_new: str | None
    l: int
    k: int
    first: str | None
    in_mpc: bool
    excerpt: str
    detail: dict
    strict: bool
    broad: bool
    confirmed: bool                # 不含严口径
    reason: str = ""               # 确认的理由

    @property
    def core(self) -> bool:
        return "core" in self.methods and self.l >= N_RUN


@dataclass
class Loaded:
    signals: list[Sig]
    deleted: dict[int, dict]       # 删除句 → {"merged_to", "seasonal", …}


def load_signals(conn, cid: int) -> Loaded:
    rows = conn.execute(
        """SELECT signal_key, kind, methods, old_sentence_ids, new_sentence_ids, section, item_key, clause, char_start, char_end,
                  metric_names, basis_old, basis_new, l, k, first_period, in_mpc, excerpt, detail,
                  EXISTS (SELECT 1 FROM signal_strict x WHERE x.signal_id = v.signal_id),
                  EXISTS (SELECT 1 FROM signal_broad x WHERE x.signal_id = v.signal_id),
                  coalesce(verdict = 'gone' AND check_status = 'pass', false), coalesce(verdict_reason, '')
           FROM change_signal_v v WHERE comparison_id = %s ORDER BY signal_id""", (cid,)).fetchall()
    out = [Sig(*r) for r in rows]
    for s in out:
        s.confirmed = s.confirmed and s.broad and not s.strict
    deleted = conn.execute("SELECT deleted FROM signal_status WHERE comparison_id = %s", (cid,)).fetchone()
    return Loaded(out, {int(k): v for k, v in (deleted[0] if deleted else {}).items()})


def from_result(r: Result) -> Loaded:
    """不入库，直接用 analysis.signals 算出来的结果（测试、预览用）。"""
    return Loaded([Sig(s.key, s.kind, sorted(s.methods), s.old, s.new, s.section, s.item_key, s.clause, s.char_start, s.char_end,
                       s.metric_names, s.basis_old, s.basis_new, s.l, s.k, s.first_period, s.in_mpc, s.excerpt, s.detail,
                       is_strict(s), bool(broad_by(s)), False) for s in r.signals], r.deleted)


# ---------------------------------------------------------------------------
# 原文片段（程序截取，不转述）
# ---------------------------------------------------------------------------

def clip(text: str, n: int = SNIP) -> str:
    """整句不超过 n 字就给整句；否则截到 n 字以内最后一个分句标点（不早于一半处），加“…”。"""
    if len(text) <= n:
        return text
    cut = text[:n]
    k = max(cut.rfind(c) for c in "，；：、")
    return (cut[:k] if k >= n // 2 else cut) + "…"


def diff_snip(ops: list[dict], old_text: str, new_text: str) -> str:
    """改写的增删部分：每处改动前后各留 DIFF_CTX 字，中间省略；相同的字不到四成时不给字级差异。"""
    from rag.docfiles import HEAVY
    same = sum(len(op["text"]) for op in ops if op["op"] == "eq")
    if not ops or same < HEAVY * max(len(old_text), len(new_text), 1):
        return f"改动较大，本期：「{clip(new_text, CLAUSE_SNIP)}」"
    out = []
    last = len(ops) - 1
    for i, op in enumerate(ops):
        t = op["text"]
        if op["op"] == "del":
            out.append(f"[-{t}-]")
        elif op["op"] == "ins":
            out.append(f"{{+{t}+}}")
        elif i == 0:
            out.append(("…" + t[-DIFF_CTX:]) if len(t) > DIFF_CTX else t)
        elif i == last:
            out.append((t[:DIFF_CTX] + "…") if len(t) > DIFF_CTX else t)
        else:
            out.append(t if len(t) <= 2 * DIFF_CTX + 1 else t[:DIFF_CTX] + "…" + t[-DIFF_CTX:])
    s = "".join(out)
    return s if len(s) <= DIFF_MAX else s[:DIFF_MAX] + "…"


# ---------------------------------------------------------------------------
# 节点、条目
# ---------------------------------------------------------------------------

@dataclass
class Item:
    sec: str | None             # 对照稿里所在的本期章节（删除句是插回的位置；上期独有章节为 APPENDIX）
    node: str
    typ: str                    # same / moved / data / rewrite / added / deleted（与对照稿相同）
    rows: list
    olds: list[int]
    news: list[int]
    line: int                   # 对照稿行号
    rotating: bool
    importance: float
    flip: bool = False
    label: Label | None = None  # 改写标签（模型判断），没判过为 None
    origin: Item | None = None  # 换了一件事拆成的删除、新增：原来那组改写

    @property
    def key(self) -> tuple:
        return self.line, tuple(self.olds), tuple(self.news)


@dataclass
class Entry:
    kind: str                   # block / gap / silent / flip / rewrite / added / deleted / data
    tag: str
    item: Item
    text: str
    sort: tuple = ()
    info: dict = field(default_factory=dict)
    ids: str = ""               # 断档、整块没了：自己写句编号和行号（同一说法可能在几处）
    lines: list[int] = field(default_factory=list)
    keys: list[tuple] = field(default_factory=list)
    sig: Sig | None = None


@dataclass
class Node:
    hp: str
    items: list[Item] = field(default_factory=list)
    rot_items: list[Item] = field(default_factory=list)
    replaced: list[Item] = field(default_factory=list)            # 标签是“换了一件事”的改写：items 里已拆成删除、新增
    full: dict[str, list[Entry]] = field(default_factory=dict)    # 各类全部条目（不受上限约束）
    lists: dict[str, list[Entry]] = field(default_factory=dict)   # 按上限截取，渲染用
    totals: dict[str, int] = field(default_factory=dict)
    notes: dict[str, str] = field(default_factory=dict)
    candidates: Counter = field(default_factory=Counter)          # 宽口径里没列出来的候选，按类型
    new_units: list[str] = field(default_factory=list)
    old_units: list[str] = field(default_factory=list)

    @property
    def counts(self) -> dict[str, int]:
        c: dict[str, int] = defaultdict(int)
        for it in self.items:
            c[it.typ] += 1
            c["flip"] += it.flip
        return dict(c)

    @property
    def raw_counts(self) -> dict[str, int]:
        """不看标签的计数（换了一件事仍算改写），和对照稿的统计一致。"""
        c: dict[str, int] = defaultdict(int)
        for it in [x for x in self.items if x.origin is None] + self.replaced:
            c[it.typ] += 1
            c["flip"] += it.flip
        return dict(c)

    @property
    def judged(self) -> bool:
        return bool(self.replaced) or any(it.label for it in self.items)

    @property
    def quiet(self) -> bool:
        return not any(self.lists.values()) and not self.new_units and not self.old_units \
            and all(it.typ in ("same", "moved") for it in self.items)


class ChangeSummary:
    """在 Redline 渲染之后算：rl.placed 给每个条目所在章节和对照稿行号。loaded 是这组对比的信号。"""

    def __init__(self, conn, rl, *, offset: int, loaded: Loaded, limit: dict[str, int] | None = None,
                 corpus: Corpus | None = None) -> None:
        from rag.docfiles import APPENDIX
        self.rl, self.new, self.old, self.loaded = rl, rl.new, rl.old, loaded
        self.limit = limit or {}
        self.corpus = corpus or Corpus(conn, self.new.series)
        self.phr, self.met = Phrases(self.corpus), Metrics(self.corpus)
        self.base = self.old.period
        self.keep_new, self.keep_old = self.corpus.lasting(self.new.period), self.corpus.lasting(self.base)
        imp = dict(conn.execute("SELECT change_id, coalesce(importance, 0) FROM sentence_change WHERE comparison_id = %s",
                                (rl.cid,)).fetchall())
        new_pos = {s: i for i, s in enumerate(self.new.order)}
        old_pos = {s: i for i, s in enumerate(self.old.order)}

        self.nodes: dict[str, Node] = {}
        self.line_of_new: dict[int, int] = {}
        for hp in [self.new.sent_hp[s] for s in self.new.order]:
            self._node(self.node_of(hp))
        for sec, e, i in rl.placed:
            if e["kind"] == "del":
                sid = e["sid"]
                rows = [r for r in rl.by_old.get(sid, []) if r.match == "deleted"]
                node = NODE_APPENDIX if sec == APPENDIX else self.node_of(sec)
                it = Item(sec, node, "deleted", rows, [sid], [], offset + i + 1, self.rot_old(sid),
                          max((imp.get(r.change_id, 0) for r in rows), default=0))
            else:
                rows = e["rows"]
                news = sorted({r.new for r in rows if r.new}, key=new_pos.get)
                olds = sorted({r.old for r in rows if r.old}, key=old_pos.get)
                # 两边的句子全在轮换内容里才算轮换；正文句挪进专栏（或反过来）算正文，正文句不会被藏起来
                rot = all(self.rot_new(x) for x in news) and all(self.rot_old(x) for x in olds)
                it = Item(sec, self.node_of(sec), e["typ"], rows, olds, news, offset + i + 1, rot,
                          max(imp.get(r.change_id, 0) for r in rows), bool(e.get("flip")))
                for s in news:
                    self.line_of_new.setdefault(s, it.line)
                if it.typ == "rewrite":
                    it.label = rl.label_of(rows)
            nd = self._node(it.node)
            if it.label and it.label.label == "replaced" and not it.rotating:
                nd.replaced.append(it)
                nd.items += self._split_replaced(it)
            else:
                (nd.rot_items if it.rotating else nd.items).append(it)
        self._units()
        self._points()
        self._place()
        for nd in self.nodes.values():
            self._classify(nd)

    def node_of(self, hp: str | None) -> str:
        return node_of(hp, self.keep_new)

    def rot_new(self, sid: int) -> bool:
        return rotating_at(self.new.sent_hp[sid], self.keep_new) is not None

    def rot_old(self, sid: int) -> bool:
        return rotating_at(self.old.sent_hp[sid], self.keep_old) is not None

    def _node(self, hp: str) -> Node:
        if hp not in self.nodes:
            self.nodes[hp] = Node(hp)
        return self.nodes[hp]

    @staticmethod
    def _split_replaced(it: Item) -> list[Item]:
        """换了一件事：按“删一句 + 增一句”算。"""
        return [Item(it.sec, it.node, "deleted", it.rows, [o], [], it.line, False, it.importance, label=it.label, origin=it)
                for o in it.olds] + \
               [Item(it.sec, it.node, "added", it.rows, [], [n], it.line, False, it.importance, label=it.label, origin=it)
                for n in it.news]

    # ---- 轮换内容 ----
    def _units(self) -> None:
        corr = self.rl.corr
        for hp in dict.fromkeys(self.new.sent_hp[s] for s in self.new.order):
            u = rotating_unit(hp, self.keep_new)
            if u and u not in self._node(self.node_of(u)).new_units:
                self._node(self.node_of(u)).new_units.append(u)
        for hp in dict.fromkeys(self.old.sent_hp[s] for s in self.old.order):
            u = rotating_unit(hp, self.keep_old)
            if not u:
                continue
            key = corr.numpath(u)
            if any(r[0] == "section" and r[3] and (r[3] == key or r[3].startswith(key + "/")) and corr.strong(r)
                   and rotating_at(corr.new_hp.get(r[2]), self.keep_new) is not None for r in corr.rows):
                continue                                   # 本期还有对应的轮换内容（同一专栏延续）
            nd = self._node(self._target(node_of(u, self.keep_old)))
            if u not in nd.old_units:
                nd.old_units.append(u)

    def _target(self, old_node: str) -> str:
        """上期的节点 → 本期节点；对不上的归“上期独有章节”。"""
        to = self.rl.corr.new_of_old(old_node) if old_node != "正文" else None
        if to:
            return self.node_of(to)
        return old_node if old_node in self.nodes else NODE_APPENDIX

    def _points(self) -> None:
        """本期专栏的要点句：每段第一句，“一是、二是……”“首先”“下一步”开头的句子；多于 POINT_MAX 句时先留后一类。"""
        self.points: dict[str, list[int]] = {}
        for nd in self.nodes.values():
            for u in nd.new_units:
                if "专栏" not in segs(u)[-1]:
                    continue
                marked, lead = [], []
                for bid, _o, btype, hp, _t in self.new.blocks:
                    if btype != "paragraph" or not hp or not (hp == u or hp.startswith(u + " > ")):
                        continue
                    for i, (sid, text) in enumerate(self.new.sents.get(bid, [])):
                        if _POINT.match(text):
                            marked.append(sid)
                        elif i == 0 and not _CAPTION.match(text):
                            lead.append(sid)
                marked = marked[:POINT_MAX]
                keep = set(marked + lead[:POINT_MAX - len(marked)])
                self.points[u] = [s for s in self.new.order if s in keep]

    # ---- 信号归到节点 ----
    def _place(self) -> None:
        """每条信号找到它的上期句在对照稿里的条目，归到那个节点。"""
        self.item_of: dict[int, Item] = {}
        for nd in self.nodes.values():
            for it in nd.items + nd.rot_items:
                for o in it.olds:
                    self.item_of.setdefault(o, it)
        self.at: dict[str, list[tuple[Sig, Item | None]]] = defaultdict(list)
        for s in self.loaded.signals:
            if not (s.broad or s.strict):
                continue
            it = next((self.item_of[o] for o in s.old if o in self.item_of), None)
            if it is not None and it.node != NODE_APPENDIX:
                hp = it.node
            elif s.section and s.section in self.rl.corr.old_hp.values():       # 整节没了的：归到上一级对应的本期节点
                hp = self._target(node_of(s.section, self.keep_old))
            elif it is not None:
                hp = it.node
            else:
                hp = next(iter(self.nodes))
            self.at[hp].append((s, it))

    def _block_entry(self, s: Sig, it: Item | None) -> Entry:
        what = "小节没了" if s.kind == "section" else "表格没了"
        n = f"，{len(s.old)} 句" if s.old else ""
        items = [self.item_of[o] for o in s.old if o in self.item_of]
        lines = sorted({x.line for x in items})
        text = f"「{s.clause}」往回 {s.l} 期（{s.first} 起{n}）" + (f"｜上期 {s.section}" if s.section else "")
        return Entry("block", what, it or Item(None, "", "same", [], [], [], 0, False, 0), text, (-s.l,), {}, "",
                     [lines[0], lines[-1]] if len(lines) > 1 else lines, [x.key for x in items if x.typ == "deleted"], s)

    def _old_id(self, it: Item, sid: int) -> str:
        if it.origin:
            return f"{sid}（换了一件事，本期 {'、'.join(map(str, it.origin.news))}）"
        if it.typ == "deleted":
            return str(sid)
        return f"{sid}（{ {'rewrite': '改写', 'data': '数据更新'}.get(it.typ, '原样') }为 {'、'.join(map(str, it.news))}）"

    def _gap_entry(self, s: Sig, it: Item | None) -> Entry:
        tag = "核心" if s.core else "确认"
        items = [(o, self.item_of[o]) for o in s.old if o in self.item_of]
        text = (f"{s.item}｜" if s.core else "") + f"往回 {s.l} 期（{s.first} 起）" + ("｜例会仍有" if s.in_mpc else "")
        text += f"｜{self._where(it) if it else ''}「{clip(s.clause or s.excerpt, FRESH_SNIP)}」" + (f"｜{s.reason}" if s.reason else "")
        return Entry("gap", f"断档·{tag}", it or Item(None, "", "same", [], s.old, [], 0, False, 0), text,
                     (not s.core, s.in_mpc, -s.l, -s.k), {"l": s.l, "k": s.k, "item": s.item, "sids": s.old},
                     "、".join(self._old_id(x, o) for o, x in items) or "（章节标题）", [x.line for _o, x in items],
                     [x.key for _o, x in items], s)

    def _silent_entry(self, s: Sig, it: Item) -> Entry:
        tag = "核心" if s.core else "确认"
        old = self.old.sent_text.get(s.old[0], "")
        cl = clause_at(old, s.char_start, s.char_end) if s.char_start is not None else s.excerpt
        name = s.item if s.core else (s.names[0] if s.names else "")
        text = f"{name} 往回 {s.l} 期（{s.first} 起）｜{self._where(it)}上期「{clip(cl, CLAUSE_SNIP)}」"
        g = s.detail.get("group") or {}
        if g.get("fate") == "rebased":
            text += f"，换比较基准 {s.basis_old or '未写'} → {s.basis_new or '未写'}"
        if g.get("cls") == "b":
            text += f" → 本期没有数值「{self._counterpart(it, cl)}」"
        elif it.typ == "rewrite":
            fresh = min(self.fresh(it.news), default=None, key=lambda x: (not any(
                is_compare(v.cat) and v.start < x[1].end and v.end > x[1].start for v in self.met.at(self.new.period, x[0])), x[2]))
            if fresh:
                text += f" → 本期「{clip(fresh[1].raw, CLAUSE_SNIP)}」"
        if s.reason:
            text += f"｜{s.reason}"
        return Entry("silent", f"沉默·{tag}", it, text, (not s.core, -s.l, -s.k, it.line),
                     {"l": s.l, "k": s.k, "item": s.item, "cls": g.get("cls")}, keys=[it.key], sig=s)

    def _counterpart(self, it: Item, old_clause: str) -> str:
        """数字变定性：本期句里和丢掉的那个分句最像的分句。"""
        from rapidfuzz import fuzz

        from analysis.persist import bare
        parts = [x.strip() for s in it.news for x in re.split(r"[，。；：！？]", self.new.sent_text[s]) if x.strip()]
        return clip(max(parts, key=lambda x: (fuzz.ratio(bare(x), bare(old_clause)), -parts.index(x)), default=""), CLAUSE_SNIP)

    def _flip_entries(self, pairs: list[tuple[Sig, Item]]) -> list[Entry]:
        from analysis.show import render_slots
        by: dict[tuple, list[tuple[Sig, Item]]] = defaultdict(list)
        for s, it in pairs:
            by[it.key].append((s, it))
        out = []
        for lst in by.values():
            it = lst[0][1]
            value = [s for s, _ in lst if "flip_value" in s.methods]
            if value:
                text = render_slots([s.detail["flip_value"]["slot"] for s in value])
                diff = [s.detail["flip_value"]["metric_old"] for s in value if s.detail["flip_value"].get("metric_old")]
                if diff:
                    text += "；指标名不同（上期 " + "、".join(dict.fromkeys(diff)) + "），要读原句"
                tag = "数值反转"
            else:
                tag, text = "疑似反转", lst[0][0].excerpt + (f"｜标签：{it.label.flip or '没有反转'}" if it.label else "")
            out.append(Entry("flip", tag, it, f"{self._where(it)}{text}", (tag != "数值反转", -it.importance, it.line), keys=[it.key]))
        return sorted(out, key=lambda e: e.sort)

    # ---- 新分句、首次 ----
    def fresh(self, news: list[int]) -> list[tuple[int, Clause, float]]:
        """本期句里的新分句（和上期全文的近似度 < GONE），最新的 FRESH_MAX 个，按原文顺序。"""
        out = []
        for s in news:
            for c in split_clauses(self.new.sent_text[s]):
                sim = self.phr.best(c.norm, self.base)
                if sim < GONE and c.norm not in {x[1].norm for x in out}:
                    out.append((s, c, sim))
        keep = sorted(range(len(out)), key=lambda i: (out[i][2], i))[:FRESH_MAX]
        return [out[i] for i in sorted(keep)]

    def first_time(self, sid: int, c: Clause) -> bool:
        return not self.met.data_at(self.new.period, sid, c.start, c.end) and \
            not self.phr.ever(c.norm, self.new.period, FIRST_BACK, PRESENT)

    def _fresh_text(self, news: list[int]) -> str:
        return "".join(f"「{clip(c.raw, FRESH_SNIP)}」" + ("（首次）" if self.first_time(s, c) else "")
                       for s, c, _sim in self.fresh(news))

    # ---- 第二层 ----
    def _ids(self, it: Item) -> str:
        if it.typ == "added":
            return f"〔句 {it.news[0]}〕" + (f"换了一件事（上期 {'、'.join(map(str, it.origin.olds))}）｜" if it.origin else "")
        if it.typ == "deleted":
            return f"〔上期 {it.olds[0]}〕" + (f"换了一件事（本期 {'、'.join(map(str, it.origin.news))}）｜" if it.origin else "")
        return f"〔句 {'、'.join(map(str, it.news))} ← 上期 {'、'.join(map(str, it.olds))}〕"

    def _where(self, it: Item) -> str:
        """所在下级小节（节点下的（一）（二）……）的编号，全名列在节点标题下；删除句按对照稿插回的位置。"""
        if it.node == NODE_APPENDIX:
            hp = self.old.sent_hp[it.olds[0]]
            return f"上期 {hp}｜" if hp else ""
        box = rotating_unit(it.sec, self.keep_new)
        if box:                                     # 正文句挪进了专栏、行业分析
            m = re.match(r"专栏\d+", segs(box)[-1])
            return f"{m.group(0) if m else clip(segs(box)[-1], 8)}｜"
        sub = sub_of(it.sec, self.keep_new)
        return f"{short_sub(sub)}｜" if sub else ""

    def _hints(self, it: Item) -> list[dict]:
        h = next((self.rl.hints[(r.old, r.new)] for r in it.rows if (r.old, r.new) in self.rl.hints), None)
        return h["hints"] if h else []

    def _rewrite_text(self, it: Item) -> str:
        text = self._fresh_text(it.news)
        if not text:
            old_t = "".join(self.old.sent_text[s] for s in it.olds)
            new_t = "".join(self.new.sent_text[s] for s in it.news)
            if len(it.rows) == 1 and it.rows[0].char_diff:
                ops = it.rows[0].char_diff
            else:
                from analysis.align import char_diff
                ops = char_diff(old_t, new_t)
            text = diff_snip(ops, old_t, new_t)
        if it.label:
            lb = it.label
            also = f"兼{'、'.join(lb.where[1:])}" if lb.where[1:] else ""      # 第一项是所在的分组
            head = "".join(f"{x}｜" for x in (lb.direction, also) if x)
            tail = (f"｜反转：{lb.flip}" if lb.flip else "") + (f"｜依据：{lb.basis}" if lb.label == "uncertain" else "")
            return f"{head}{self._where(it)}{text}{tail}"
        hs = [short_hint(h) for h in self._hints(it) if h["rule"] != "flip"]
        return f"{self._where(it)}{text}" + (f"｜提示：{'；'.join(hs)}" if hs else "")

    def _signals(self, nd: Node, lim: dict) -> tuple[dict, dict]:
        """节点里的信号：整块没了、断档、沉默（核心、确认列出来，其余宽口径只记数）、方向反转。"""
        block, gap, silent, flips = [], [], [], []
        for s, it in self.at.get(nd.hp, []):
            if s.kind in ("section", "table"):
                block.append(self._block_entry(s, it))
            elif s.kind == "flip":
                if it is not None:
                    flips.append((s, it))
            elif s.core or s.confirmed:
                if s.kind == "gap":
                    gap.append(self._gap_entry(s, it))
                elif it is not None:
                    silent.append(self._silent_entry(s, it))
            elif s.broad:
                nd.candidates["时有时无" if "core" in s.methods else {"gap": "断档", "silent": "沉默"}[s.kind]] += 1
        full = {"block": sorted(block, key=lambda e: e.sort), "gap": sorted(gap, key=lambda e: e.sort),
                "silent": sorted(silent, key=lambda e: e.sort), "flip": self._flip_entries(flips)}
        return full, {k: v[:lim[k]] for k, v in full.items()}

    def _classify(self, nd: Node) -> None:
        """节点的第二层。改写、数据更新已列在沉默、方向反转里的不再列；删除句已列在断档、沉默、整块没了里的不再列。
        断档里的改写照样列在改写里：断档写的是没了的说法，改写写的是新内容。"""
        from analysis.show import render_slots
        lim = limits_for(nd.hp, self.limit)
        cap = lambda lst, k: lst[:lim[k]]                                                             # noqa: E731
        full, lists = self._signals(nd, lim)
        shown = {k for name in ("silent", "flip") for e in lists[name] for k in e.keys}
        gone = {k for name in ("block", "gap") for e in self._shown(name) for k in e.keys} | shown
        hint_count: Counter = Counter()
        rewrite, unsure, unjudged, added, deleted, data = [], [], [], [], [], []
        for it in nd.items:
            if it.typ == "rewrite":
                if not it.label:
                    rules = {h["rule"] for h in self._hints(it)}
                    hint_count.update(rules or {"none"})
                if it.key in shown or (it.label and it.label.label in ("rewording", "structural")):
                    continue
                lst = unsure if it.label and it.label.label == "uncertain" else \
                    unjudged if nd.judged and not it.label else rewrite
                lst.append(Entry("rewrite", "改写", it, "", by_imp_key(it)))
            elif it.typ == "added":
                added.append(Entry("added", "新增", it, "", by_imp_key(it)))
            elif it.typ == "deleted" and it.key not in gone:
                sid = it.olds[0]
                i = self.loaded.deleted.get(sid, {})
                tags = ([f"可能并入句 {i['merged_to']}"] if i.get("merged_to") else []) + (["季节性"] if i.get("seasonal") else [])
                deleted.append(Entry("deleted", "删除", it, ("｜".join(tags) + "｜" if tags else "")
                                     + f"{self._where(it)}「{clip(self.old.sent_text[sid])}」", by_imp_key(it)))
            elif it.typ == "data" and it.key not in shown:
                slots = [x for r in it.rows for x in (r.slot_diff or []) if x.get("slot") != "time"]
                more = f" 等 {len(slots)} 项" if len(slots) > DATA_SLOTS else ""
                data.append(Entry("data", "数据更新", it,
                                  f"{self._where(it)}{render_slots(slots[:DATA_SLOTS]) or '（只有时间变了）'}{more}",
                                  (it.line,)))
        for k, lst in (("rewrite", rewrite), ("added", added), ("deleted", deleted), ("data", data)):
            lst.sort(key=lambda e: e.sort)
            full[k], lists[k] = lst, cap(lst, k)
        unsure.sort(key=lambda e: e.sort)                        # 不确定的逐条列
        unjudged.sort(key=lambda e: e.sort)
        full["unsure"], lists["unsure"] = unsure, unsure
        full["unjudged"] = unjudged
        lists["unjudged"] = unjudged[:None if lim["rewrite"] is None else min(UNJUDGED_MAX, lim["rewrite"])]
        for e in lists["rewrite"] + lists["unsure"] + lists["unjudged"]:      # “首次”要查 24 期，只算列出来的
            e.text = self._rewrite_text(e.item)
        for e in lists["added"]:
            s = e.item.news[0]
            e.text = f"{self._where(e.item)}{self._fresh_text([s]) or '「' + clip(self.new.sent_text[s]) + '」'}"
        nd.full, nd.lists = full, lists
        nd.totals = {**{k: len(full[k]) for k in ("block", "gap", "silent", "flip")},
                     "rewrite": nd.counts.get("rewrite", 0), "added": len(added),
                     "rewrite_listed": len(rewrite) + len(unsure) + len(unjudged),
                     **{f"lb_{k}": sum(1 for it in nd.items if it.typ == "rewrite" and it.label and it.label.label == k)
                        for k in LABELS},
                     "lb_none": sum(1 for it in nd.items if it.typ == "rewrite" and not it.label),
                     "deleted": len(deleted), "data": nd.counts.get("data", 0), "data_listed": len(data)}
        nd.notes["hints"] = "，".join(f"{zh} {hint_count[k]}" for k, zh in (
            ("wording", "可能只是措辞"), ("force", "力度词约定表"), ("flip", "疑似方向反转"), ("none", "无提示"))
            if hint_count[k])
        for name in ("added", "deleted"):
            if full[name]:
                at = [e.item.line for e in full[name]]
                nd.notes[name] = f"对照稿 {min(at)}–{max(at)}" if len(at) > 1 else f"对照稿 {at[0]}"

    def _shown(self, name: str) -> list[Entry]:
        """全报告列出来的断档、整块没了（同一信号的上期句可能在几处）。"""
        out = []
        for hp, pairs in self.at.items():
            lst = [self._block_entry(s, it) for s, it in pairs if s.kind in ("section", "table")] if name == "block" else \
                [self._gap_entry(s, it) for s, it in pairs if s.kind == "gap" and (s.core or s.confirmed)]
            out += sorted(lst, key=lambda e: e.sort)[:limits_for(hp, self.limit)[name]]
        return out

    # ---- 查找（测试用） ----
    def entries(self, kind: str | None = None) -> list[Entry]:
        """全部节点里已列出的条目（受上限约束）。"""
        return [e for nd in self.nodes.values() for k, lst in nd.lists.items() if kind in (None, k) for e in lst]

    def deleted_body(self) -> list[int]:
        return [it.olds[0] for nd in self.nodes.values() for it in nd.items if it.typ == "deleted" and not it.origin]


def by_imp_key(it: Item) -> tuple:
    return (-it.importance, it.line)


def sub_of(hp: str | None, keep: frozenset[str] = frozenset()) -> str | None:
    """节点下的直接下级小节（轮换内容不算）。"""
    parts = segs(hp)
    i = rotating_at(hp, keep)
    if i is not None:
        parts = parts[:i]
    return parts[2] if len(parts) > 2 else None


def short_sub(sub: str) -> str:
    m = _SUB_NO.match(sub)
    return m.group(0).rstrip("、.") if m else sub[:8]


def short_hint(h: dict) -> str:
    """规则提示的短写：措辞只写结论，约定表去掉依据。"""
    if h["rule"] == "wording":
        return "可能只是措辞"
    return re.sub(r"（[^（）]*）", "", h["hint"].replace("力度词约定表：", "约定表："))


# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------

def _replaced_note(nd: Node) -> str:
    if not nd.replaced:
        return ""
    return (f"（换了一件事 {len(nd.replaced)} 组，按删 {sum(len(x.olds) for x in nd.replaced)}、"
            f"增 {sum(len(x.news) for x in nd.replaced)} 计）")


def _stats(c: dict) -> str:
    moved = c.get("moved", 0)
    return (f"原样 {c.get('same', 0) + moved}" + (f"（含移动 {moved}）" if moved else "")
            + f"·数据更新 {c.get('data', 0)}·改写 {c.get('rewrite', 0)}·新增 {c.get('added', 0)}"
            + f"·删除 {c.get('deleted', 0)}·反转 {c.get('flip', 0)}")


def _n_sent(doc, unit: str, keep: frozenset[str]) -> int:
    return sum(1 for s in doc.order if rotating_unit(doc.sent_hp[s], keep) == unit)


def _sub_counts(doc, unit: str, keep: frozenset[str]) -> str:
    subs: dict[str, int] = {}
    for s in doc.order:
        hp = doc.sent_hp[s] or ""
        if hp.startswith(unit + " > ") and rotating_unit(hp, keep) == unit:
            sub = hp[len(unit) + 3:].split(" > ")[0]
            subs[sub] = subs.get(sub, 0) + 1
    return "、".join(f"{k} {v}" for k, v in subs.items())


def render(cs: ChangeSummary, *, toc: dict, offset: int, new_toc: dict, old_toc: dict, appendix: tuple | None,
           links: dict[str, str], ctype: str) -> list[str]:
    """摘要的行（不含第一行键）。toc 是对照稿正文的行区间（正文下标），offset 换成文件行号。"""
    from rag.docfiles import GEN
    from rag.docfiles import PROGRAM as DOC_PROGRAM
    rl, new, old = cs.rl, cs.new, cs.old
    corr = rl.corr

    def rng(r, off=0):
        return f"{r[0] + off}–{r[1] + off}" if r else "—"

    order = []
    for hp in [new.sent_hp[s] for s in new.order] + list(cs.nodes):
        n = cs.node_of(hp) if hp != NODE_APPENDIX else NODE_APPENDIX
        if n not in order and n in cs.nodes:
            order.append(n)
    if NODE_APPENDIX in order:
        order.remove(NODE_APPENDIX)
        order.append(NODE_APPENDIX)

    tot: dict[str, int] = defaultdict(int)
    for nd in cs.nodes.values():
        for k, v in nd.counts.items():
            tot[k] += v
    rot_new = sum(_n_sent(new, u, cs.keep_new) for nd in cs.nodes.values() for u in nd.new_units)
    rot_old = sum(_n_sent(old, u, cs.keep_old) for nd in cs.nodes.values() for u in nd.old_units)
    merged = sum(1 for sid in cs.deleted_body() if cs.loaded.deleted.get(sid, {}).get("merged_to"))
    seasonal = sum(1 for sid in cs.deleted_body() if cs.loaded.deleted.get(sid, {}).get("seasonal"))
    kind = {"prev": "相邻期", "yoy": "去年同期"}.get(ctype, ctype)
    lim = {**LIMIT, **cs.limit}
    head = [f"# 变化摘要：{new.series_name} {new.period} 对 {old.period}（{kind}）", "",
            f"- 先读本文件；要看原文按条目末尾的“行 N”读对照稿 {links['redline']}，按节点标题下的“本期”“上期”行号读"
            f"本期全文 {links['new']}、上期全文 {links['old']}。不通读。",
            f"- 对齐：{ALIGNER}（comparison {rl.cid}）· 生成：{GEN} · 程序 {PROGRAM}（对照稿 {DOC_PROGRAM}）· 库版本 version_id "
            f"{new.version_id} / {old.version_id}",
            f"- 全报告（只计正文）：{_stats(tot)}；轮换内容 本期 {rot_new} 句、上期 {rot_old} 句（另列，不计入）",
            *_signal_head(cs),
            f"- 正文删除句里可能并入 {merged}、季节性 {seasonal}",
            *_label_head(cs),
            f"- 每节最多列 断档 {lim['gap']}、沉默 {lim['silent']}、方向反转 {lim['flip']}、改写 {lim['rewrite']} 组、新增 {lim['added']}、"
            f"删除 {lim['deleted']}、数据更新 {lim['data']}；内容摘要和第五部分“二”的改写、新增、删除不限，"
            "第四部分“一”改写 3、新增 2、删除 2、数据更新 2",
            "", "## 图例", "",
            f"- 核心：核心指标、关键提法（人工定的表，直接在原文里逐期查）往回连续 {N_RUN} 期以上都有、本期没有。"
            "确认：其他方法抓到、Agent 判过“没了”而且程序复核通过的",
            "- 断档是说法没了，沉默是数字没了，整块没了是连续几期都有的小节、固定表没了；往回 N 期：到上期为止连续几期都有",
            f"- 宽口径另有候选：没列出来的，大部分是误报，用 signals(scope=\"broad\", period=\"{new.period}\") 看，不能直接写进报告；"
            "时有时无：核心项本期没有，但往回不到 8 期",
            "- 数值反转：数据的方向变了（指标名不同时要读原句）；疑似反转：改写里方向词反了（规则提示）",
            f"- 改写、新增先列新分句（和上期全文的近似度低于 {GONE}），（首次）：过去 {FIRST_BACK} 期都没有近似说法；没有新分句的列字级差异",
            "- 可能并入句 N：删除句的长分句在本期句 N 里几乎原样出现，不算断档；季节性：去年同季度有、中间三期没有，不算断档；"
            "例会仍有：同一季度的例会新闻稿里还有近似说法",
            *(["- 改写有标签的按标签汇总（标签来自模型判断，不是人工结论）：实质按“改在哪”分组、写方向；换了一件事按删一句、增一句算；"
               "措辞、结构只写计数；未判的照旧"] if any(
                   nd.judged for nd in cs.nodes.values()) else []),
            "- 〔句 N ← 上期 M〕句编号；「」程序截取的原文片段；[-删-]{+加+} 字级差异；行 N：对照稿行号。"
            "改写、数据更新已列在沉默、反转里的不再列，删除句已列在断档、沉默、整块没了里的不再列",
            "- 节点只计正文；对照稿每节开头的统计含轮换内容"]
    body: list[str] = []
    for hp in order:
        nd = cs.nodes[hp]
        is_app = hp == NODE_APPENDIX
        red = rng(appendix, offset) if is_app else rng(toc.get(hp), offset)
        if is_app:
            title, ohp, rel = "上期独有章节（本期没有对应章节）", None, ""
        else:
            ohp = corr.old_of_new(hp)
            rel = _relation(corr, hp, ohp)
            title = hp
        if is_app and not nd.items and not nd.old_units:
            if appendix:
                body += ["", f"## {title}｜只有轮换内容（专栏、行业分析，已列在各节的“轮换内容”一行）｜对照稿 {red}"]
            continue
        if nd.quiet:
            body += ["", f"## {title}｜{_stats(nd.counts)}" + (f"｜{rel}" if rel else "") + f"｜对照稿 {red}" + _cand(nd, "｜")]
            continue
        lines_ = [f"对照稿 {red}"]
        if not is_app:
            lines_.append(f"本期 {rng(new_toc.get(hp))}")
            lines_.append(f"上期 {rng(old_toc.get(ohp))}" if ohp else "上期 —")
        stats = _stats(nd.counts) + _replaced_note(nd)
        body += ["", f"## {title}", f"- {rel}｜{stats}｜行：{'，'.join(lines_)}" if rel else f"- {stats}｜行：{'，'.join(lines_)}"]
        subs = list(dict.fromkeys(x for x in (sub_of(new.sent_hp[s], cs.keep_new) for s in new.order
                                              if not is_app and cs.node_of(new.sent_hp[s]) == hp) if x))
        if subs:
            body.append("- 下级小节：" + "；".join(clip(x, 14) for x in subs))
        if nd.new_units or nd.old_units:
            parts = []
            for u in nd.new_units:
                sub = _sub_counts(new, u, cs.keep_new)
                parts.append(f"{segs(u)[-1]} {_n_sent(new, u, cs.keep_new)} 句" + (f"（{sub}）" if sub else "")
                             + f"，对照稿 {rng(toc.get(u), offset)}，本期 {rng(new_toc.get(u))}")
            gone = [f"{segs(u)[-1]} {_n_sent(old, u, cs.keep_old)} 句" + (f"（{x}）" if (x := _sub_counts(old, u, cs.keep_old)) else "")
                    for u in nd.old_units]
            rot = len(nd.rot_items)
            body.append("- 轮换内容（不计入）：" + ("本期 " + "；".join(parts) if parts else "本期无")
                        + ("｜上期、本期不再出现：" + "；".join(gone) if gone else "")
                        + (f"｜对照稿里轮换内容的条目 {rot} 条" if rot else ""))
            for u in nd.new_units:
                if cs.points.get(u):
                    m = re.match(r"专栏\d*", segs(u)[-1])
                    body.append(f"  - {m.group(0) if m else segs(u)[-1]}要点：")
                    body += [f"    - 〔句 {s}〕「{clip(new.sent_text[s], POINT_SNIP)}」｜行 {cs.line_of_new[s]}"
                             for s in cs.points[u]]
        body += _section(cs, nd)
    lines = head + ["", "---"] + body
    return lines


def _relation(corr, hp: str, ohp: str | None) -> str:
    from analysis.align import numpath
    gran = "part" if len(segs(hp)) == 1 else "section"
    if ohp:
        r = [x for x in corr.rows if x[0] == gran and x[2] == numpath(hp) and x[3] == numpath(ohp)]
        r = max(r, key=lambda x: (x[4], x[1] != "title_only")) if r else None
        how = f"{REL_ZH.get(r[1], r[1])}，锚点 {r[4]}" if r else "同名"
        return f"上期{'同名' if ohp == hp else ' ' + ohp}（{how}）"
    if corr.is_new(hp):
        return "本期新出现"
    return "上期没有对应章节"


def _label_head(cs: ChangeSummary) -> list[str]:
    """文件头的一行：改写标签判了多少、来自哪。一组都没判过时不写。"""
    c: Counter = Counter()
    src: list[str] = []
    for nd in cs.nodes.values():
        for it in [x for x in nd.items if x.typ == "rewrite"] + nd.replaced:
            c[it.label.label if it.label else "none"] += 1
            if it.label and it.label.source not in src:
                src.append(it.label.source)
    if not src:
        return []
    return ["- 改写标签（正文，按组）：" + "、".join(f"{zh} {c[k]}" for k, zh in LABELS.items()) + f"，未判 {c['none']}；"
            f"标签来自模型判断（{'；'.join(src)}）"]


def _signal_head(cs: ChangeSummary) -> list[str]:
    """文件头：严口径、确认的条目，宽口径候选的条数。"""
    core = [e for nd in cs.nodes.values() for k in ("silent", "gap") for e in nd.full[k] if e.sig.core]
    conf = [e for nd in cs.nodes.values() for k in ("silent", "gap") for e in nd.full[k] if not e.sig.core]
    blocks = [e for nd in cs.nodes.values() for e in nd.full["block"]]
    flips = Counter(e.tag for nd in cs.nodes.values() for e in nd.full["flip"])
    cand: Counter = Counter()
    for nd in cs.nodes.values():
        cand += nd.candidates
    name = lambda e: f"{e.info['item']} {e.info['l']} 期"                                            # noqa: E731
    out = ["- 核心信号（往回连续几期都有、本期没有）："
           + ("；".join(f"{zh} " + "、".join(name(e) for e in sorted(core, key=lambda e: -e.info["l"]) if e.kind == k)
                       for k, zh in (("silent", "沉默"), ("gap", "断档")) if any(e.kind == k for e in core)) or "没有")]
    if blocks:
        out.append("- 整块没了：" + "、".join(f"{e.sig.clause} 往回 {e.sig.l} 期" for e in blocks))
    out.append(f"- 确认 {len(conf)}；方向反转 数值 {flips['数值反转']}、疑似 {flips['疑似反转']}；宽口径另有候选 "
               + ("、".join(f"{k} {v}" for k, v in cand.items()) or "0"))
    return out


def _cand(nd: Node, pre: str = "") -> str:
    return pre + "宽口径另有候选：" + "、".join(f"{k} {v}" for k, v in sorted(nd.candidates.items())) if nd.candidates else ""


TITLE = {"block": "整块没了", "gap": "断档", "silent": "沉默", "flip": "方向反转", "rewrite": "改写", "added": "新增", "deleted": "删除",
         "data": "数据更新"}


def _section(cs: ChangeSummary, nd: Node) -> list[str]:
    out = []
    t = nd.totals
    full = {**{k: t[k] for k in ("block", "gap", "silent", "flip", "added", "deleted")}, "rewrite": t["rewrite_listed"],
            "data": t["data_listed"]}
    for k in ("block", "gap", "silent", "flip", "rewrite", "added", "deleted", "data"):
        lst = nd.lists.get(k, [])
        n = full[k]
        if k == "flip" and nd.candidates:                    # 候选的计数放在断档、沉默后面
            out.append("- " + _cand(nd))
        if not n and not (k in ("rewrite", "data") and t[k]):
            continue
        if k == "rewrite" and nd.judged:
            out += _rewrite_by_label(cs, nd)
            continue
        if k == "rewrite":
            head = f"改写 {t['rewrite']} 组" + (f"（{t['rewrite'] - n} 组已列在上面）" if t["rewrite"] > n else "") \
                + (f"；规则提示：{nd.notes['hints']}" if nd.notes.get("hints") else "")
        elif k == "data":
            head = f"数据更新 {t['data']}" + (f"（{t['data'] - n} 条已列在上面）" if t["data"] > n else "")
        elif k == "deleted":
            head = f"删除 {n} 句（不含已列为断档、沉默、整块没了的）" + (f"，{nd.notes['deleted']}" if nd.notes.get("deleted") else "")
        elif k == "added":
            head = f"新增 {n} 句" + (f"，{nd.notes['added']}" if nd.notes.get("added") else "")
        else:
            head = f"{TITLE[k]} {n}"
        if n > len(lst):
            head += f"；列前 {len(lst)}，其余 {n - len(lst)}" if lst else "；不列"
        out.append(f"- {head}" + ("：" if lst else ""))
        tag = k in ("silent", "flip")                        # 其余几类的标题已说明类型，条目不重复写
        for e in lst:
            if k == "gap":
                out.append(f"  - {e.tag}｜上期句 {e.ids}｜{e.text}" + (f"｜行 {'、'.join(map(str, e.lines))}" if e.lines else ""))
            elif k == "block":
                out.append(f"  - {e.tag}｜{e.text}" + (f"｜行 {'–'.join(map(str, e.lines))}" if e.lines else ""))
            else:
                out.append(f"  - {e.tag if tag else ''}{cs._ids(e.item)}{e.text}｜行 {e.item.line}")
    return out


def _rewrite_by_label(cs: ChangeSummary, nd: Node) -> list[str]:
    """有标签的节：改写按标签汇总。实质按“改在哪”（第一项）分组，写方向；不确定逐条列；措辞、结构只写计数；
    换了一件事已按删一句、增一句列在新增、删除里；未判的写计数，按重要性列前几组。"""
    t = nd.totals
    above = t["rewrite"] - t["lb_rewording"] - t["lb_structural"] - t["rewrite_listed"]
    head = f"- 改写 {t['rewrite']} 组" + (f"（{above} 组已列在上面）" if above > 0 else "") + "：" \
        + "、".join(f"{zh} {t['lb_' + k]}" for k, zh in LABELS.items() if k != "replaced" and t["lb_" + k]) \
        + (f"{'、' if any(t['lb_' + k] for k in LABELS if k != 'replaced') else ''}未判 {t['lb_none']}" if t["lb_none"] else "") \
        + (f"；另有换了一件事 {len(nd.replaced)} 组，按删、增列在下面" if nd.replaced else "")
    out = [head]
    line = lambda e, pad="    ": f"{pad}- {cs._ids(e.item)}{e.text}｜行 {e.item.line}"                   # noqa: E731
    total, shown = nd.full["rewrite"], nd.lists["rewrite"]
    for asp in ASPECTS:
        n = [e for e in total if e.item.label.where[:1] == [asp]]
        lst = [e for e in shown if e.item.label.where[:1] == [asp]]
        if n:
            out.append(f"  - 实质·{asp} {len(n)}" + (f"，列 {len(lst)}" if len(lst) < len(n) else "") + ("：" if lst else ""))
            out += [line(e) for e in lst]
    for k, zh in (("unsure", "不确定"), ("unjudged", "未判")):
        n, lst = nd.full[k], nd.lists[k]
        if n:
            hint = f"；规则提示：{nd.notes['hints']}" if k == "unjudged" and nd.notes.get("hints") else ""
            out.append(f"  - {zh} {len(n)}" + (f"，列前 {len(lst)}" if len(lst) < len(n) else "") + hint + ("：" if lst else ""))
            out += [line(e) for e in lst]
    return out


# ---------------------------------------------------------------------------
# 写文件（prepare_comparison 调用）
# ---------------------------------------------------------------------------

def not_ready(conn, cid: int) -> str | None:
    """这组对比的信号没算过、或是旧规则算的：返回原因；可以用返回 None。"""
    from rag.signals import status_of
    return status_of(conn, cid)


def write(conn, rl, *, out: Path, toc: dict, offset: int, new_r, old_r, appendix, links: dict[str, str], ctype: str,
          guide: str) -> tuple[dict, ChangeSummary]:
    from rag.docfiles import _write
    cs = ChangeSummary(conn, rl, offset=offset, loaded=load_signals(conn, rl.cid))
    lines = render(cs, toc=toc, offset=offset, new_toc=new_r.toc, old_toc=old_r.toc, appendix=appendix, links=links,
                   ctype=ctype)
    name = f"{rl.new.series}_{rl.new.period}_vs_{rl.old.period}_summary.md"
    info = _write(out / "compare" / name, "summary",
                  f"cmp={rl.cid} version_id={rl.new.version_id}/{rl.old.version_id} guide={guide}", lines)
    return info, cs


def build(conn, period: str, loaded: Loaded, series: str = "pbc_mpr", against: str = "prev", *, offset: int = 0,
          **kw) -> ChangeSummary:
    """不写文件，只算摘要（测试用）。offset 是对照稿正文前的行数（0 时“行 N”是正文下标 + 1）。"""
    from rag.docfiles import Redline, _load, _pick, _resolve
    reason = skip_reason(series, period)
    if reason:
        raise QueryError(reason)
    new = _resolve(conn, series, period)
    cid, _ctype, base_vid = _pick(conn, new, against)
    rl = Redline(conn, cid, new, _load(conn, base_vid))
    rl.render()
    return ChangeSummary(conn, rl, offset=offset, loaded=loaded, **kw)
