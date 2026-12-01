"""跨期对比：同一系列的两期文本逐句对齐 → comparison / sentence_change / section_correspondence。

对齐规则（align_v4，先配句子、再推章节）：
  1. 锚点：去标点空白后原样相同的句子（norm_hash），以及相似度 ≥ 85 的句子。分两轮：
     先取没有歧义的——原样句在两期里各只出现一次；高相似句互为最佳、领先第二名 ≥ 5 分——这一轮不用章节信息，
     用它们投票得出章节亲和度；再用亲和度给有歧义的锚点挑对象（“内容摘要”常重复正文的句子，同一句在一期里出现两处）。
     相似度 sim = (原文相似度 + 时间、数值换成占位后的相似度) / 2（占位来自 processing.slots 的句子画像；期限、代码不屏蔽）。
     原样句用 norm_hash v2（processing/numbers.py）：1.2 与 12、-120 与 120 不再算同一句。
  2. 章节对应：本期某一节里的锚点大多落在上期哪一节，这两节就对应。在三个粒度上分别投票：
     小节（完整编号路径）、上一级、部分（第X部分）。锚点稀疏时退回到更粗的粒度。
     亲和度 A(本期节, 上期节) = max_粒度 权重 × 锚点数 / (本期该节锚点总数 + 1)，
     权重：小节 1.0，上一级 0.8，部分 0.6；“+1”让只有一两个锚点的证据打折。
  3. 剩余句子配对：sim ≥ 55 的候选，adj = sim + 20×A + 3×(1−相对位置差)，adj ≥ 72 的按 adj 贪心一对一配对。
     章节只是软信号：没有锚点支撑就不加分；相似度 ≥ 69 的句子不靠章节也能配上。
     上限 20 是在近年 2016–2026 的结果上校准的：15 时同节低相似的真实改写漏配太多，25 时误配明显增加。
  4. 分类：原样锚点且两节亲和度 < 0.25（内容搬到了不对应的章节）→ moved，其余原样句不记录；
     高相似锚点和第 3 步的配对 → modified；模板（时间、数值换成占位）完全一致的改写是“数据更新”，重要性记 0；
     剩余 → added / deleted。
  5. 章节对应作为派生结果写入 section_correspondence（小节、部分两个粒度），
     关系：match 一一对应、merge 由几节合并而来、split 拆到几节、partial 各占一部分、
     title_only 没有锚点但标题高度相似（整节重写，只记录、不加分）、new 新出现、dropped 消失。

重要性（0–1）= 类型权重 × 章节权重 × 数字密度系数 × 改动幅度 × 表述系数：
  类型：modified 1.0，added / deleted 0.8，moved 0.3
  章节：下一阶段/政策思路 1.0，内容摘要 0.9，宏观经济金融展望 0.6，货币政策操作 0.6，其他 0.35；专栏内 ×0.7
  数字密度：句中数据变量 ≥3 个 ×0.4，2 个 ×0.6，1 个 ×0.85（政策表态很少带数字，数据描述句每期都重写；期限、代码、序号不算）
  幅度（仅 modified）：0.5 + 0.5×(1 − sim/100)
  表述：改动涉及 phrase 表里的重点表述（出现或消失）×1.5
已知限制：一句拆成两句、两句并成一句时，只能配上其中一句；“意思相同、措辞重组”的改写字符相似度低，
记为一删一增；2001–2004 年报告每季度几乎全部重写，锚点很少，章节对应基本推不出来。

用法：
  .venv/bin/python -m analysis.align                  # 所有系列，每期 vs 上一期、vs 去年同期
  .venv/bin/python -m analysis.align --series pbc_mpr
  .venv/bin/python -m analysis.align --recompute      # 删掉本对齐器的旧结果重算（调规则时用）
"""

from __future__ import annotations

import argparse
import difflib
import os
import re
import sys
from dataclasses import dataclass

import numpy as np
import psycopg
from psycopg.types.json import Jsonb

from fetcher.common import load_series, series_with
from processing.numbers import norm_hash_v2
from processing.slots import EXTRACTOR, SLOT_N as N1, SLOT_T as T1, Profile, compact, load_profiles
from rapidfuzz import fuzz, process

ALIGNER = "align_v4"
CURRENT_ALIGNER = "align_v6"                      # show / qa 默认读哪个对齐器的结果
ANCHOR_SIM = 85.0                                   # 高相似锚点的门槛
MIN_SIM, MIN_ADJ, SECTION_BONUS, POS_BONUS = 55.0, 72.0, 20.0, 3.0
GRAIN_WEIGHT = {"section": 1.0, "parent": 0.8, "part": 0.6}
MOVED_BELOW = 0.25                                  # 原样句两节亲和度低于此 → moved

_POLICY_NEXT = re.compile(r"下一阶段|政策思路|政策取向")
_HEAD_NUM = re.compile(r"^(第[一二三四五六七八九十]+部分|[一二三四五六七八九十]+(?=[、.．])|"
                       r"[（(][一二三四五六七八九十]+[）)]|\d{1,2}(?=[.．、])|专栏\s*\d+)")


SLOT_CHARS = (T1, N1)             # 模板里 ⟨T⟩ ⟨N⟩ 的单字符占位（processing.slots.compact）

# 读 sentence_change 的三个维度：align_v6 起直接存；旧对齐器（v4 / v5）的行由 change_type、subtype 推出
# （v4 / v5 只对原样句判断搬家，改写配对的 placement 一律按 same 读）
MATCH_SQL = ("coalesce(sc.match, CASE sc.change_type WHEN 'added' THEN 'added' WHEN 'deleted' THEN 'deleted' "
             "ELSE 'paired' END)")
PLACEMENT_SQL = ("CASE WHEN sc.match IS NOT NULL THEN sc.placement WHEN sc.change_type = 'moved' THEN 'moved' "
                 "WHEN sc.change_type IN ('modified', 'unchanged') THEN 'same' END")
CONTENT_SQL = ("CASE WHEN sc.match IS NOT NULL THEN sc.content WHEN sc.change_type IN ('moved', 'unchanged') "
               "THEN 'identical' ELSE sc.subtype END")


@dataclass
class Sent:
    id: int
    text: str
    hash: str             # norm_hash v2（按文本现算，不依赖库里那一列有没有回填）
    pos: float            # 文内相对位置 0–1
    section: str          # section_key（去掉编号的章节名路径）
    numpath: str          # 编号路径，如 第四部分/二/（三）；无编号的层级用章节名
    in_box: bool          # 是否在专栏里
    slots: Profile | None = None   # 时间变量与数据变量（processing.slots）
    masked: str = ""      # 原文里的时间、数值换成单字符占位（标点保留）：字面相似度、分词用
    tmpl: str = ""        # 模板（去标点，占位为单字符）：模板相同 = 只有时间、数值不同

    @classmethod
    def build(cls, sid: int, text: str, pos: float, section: str, heading_path: str, prof: Profile) -> "Sent":
        return cls(sid, text, norm_hash_v2(text), pos, section, numpath(heading_path), "专栏" in heading_path,
                   prof, compact(prof.masked(text)), compact(prof.template))


def numpath(heading_path: str) -> str:
    parts = []
    for seg in heading_path.split(" > ") if heading_path else []:
        m = _HEAD_NUM.match(seg)
        parts.append(m.group(1) if m else seg)
    return "/".join(parts)


def load(cur, version_id: int) -> list[Sent]:
    cur.execute("""SELECT s.sentence_id, s.text, coalesce(b.section_key, ''), coalesce(b.heading_path, '')
                   FROM sentence s JOIN block b ON b.block_id = s.block_id
                   WHERE s.version_id = %s ORDER BY s.ordinal""", (version_id,))
    rows = cur.fetchall()
    profs = load_profiles(cur, version_id)
    missing = sum(r[0] not in profs for r in rows)
    if missing:
        raise SystemExit(f"版本 {version_id} 有 {missing} 句没有 {EXTRACTOR} 画像：先运行 python -m processing.slots")
    n = max(len(rows) - 1, 1)
    return [Sent.build(r[0], r[1], i / n, r[2], r[3], profs[r[0]]) for i, r in enumerate(rows)]


def sec_of(s: Sent) -> str:
    return s.numpath or s.section or "（无章节）"


def grains(sec: str) -> dict[str, str]:
    """一个编号路径在三个粒度上的键：小节（完整路径）、上一级、部分。"""
    parts = sec.split("/")
    return {"section": sec, "parent": "/".join(parts[:-1]) or sec, "part": parts[0]}


class SectionVotes:
    """锚点投票：各粒度上（本期节, 上期节）的锚点数。"""

    def __init__(self, pairs: list[tuple[Sent, Sent]]) -> None:
        self.c = {g: {} for g in GRAIN_WEIGHT}
        self.tn = {g: {} for g in GRAIN_WEIGHT}
        self.to = {g: {} for g in GRAIN_WEIGHT}
        for n, o in pairs:
            gn, go = grains(sec_of(n)), grains(sec_of(o))
            for g in GRAIN_WEIGHT:
                k = (gn[g], go[g])
                self.c[g][k] = self.c[g].get(k, 0) + 1
                self.tn[g][gn[g]] = self.tn[g].get(gn[g], 0) + 1
                self.to[g][go[g]] = self.to[g].get(go[g], 0) + 1

    def affinity(self, n: Sent, o: Sent) -> float:
        gn, go = grains(sec_of(n)), grains(sec_of(o))
        best = 0.0
        for g, w in GRAIN_WEIGHT.items():
            c = self.c[g].get((gn[g], go[g]), 0)
            if c:
                best = max(best, w * c / (self.tn[g][gn[g]] + 1))
        return best

    def correspondences(self, new: list[Sent], old: list[Sent]) -> list[dict]:
        """小节、部分两个粒度上的章节对应（含无锚点的 new / dropped）。"""
        out = []
        for g, gran in (("section", "section"), ("part", "part")):
            nkey = {grains(sec_of(s))[g]: (s.section if g == "section" else s.section.split("/")[0]) for s in new}
            okey = {grains(sec_of(s))[g]: (s.section if g == "section" else s.section.split("/")[0]) for s in old}
            for (pn, po), c in self.c[g].items():
                ns, os_ = c / self.tn[g][pn], c / self.to[g][po]
                rel = ("match" if ns >= 0.6 and os_ >= 0.6 else "merge" if os_ >= 0.6
                       else "split" if ns >= 0.6 else "partial")
                out.append({"granularity": gran, "new_section": pn, "new_section_key": nkey.get(pn),
                            "old_section": po, "old_section_key": okey.get(po), "anchors": c,
                            "new_share": round(ns, 4), "old_share": round(os_, 4), "relation": rel})
            # 没有锚点的节：标题高度相似的新增节与消失节配成 title_only（整节重写；只记录，不参与配对加分）
            lone_new = [pn for pn in nkey if pn not in self.tn[g]]
            lone_old = [po for po in okey if po not in self.to[g]]
            leaf = lambda k: (k or "").split("/")[-1]
            cands = sorted(((fuzz.ratio(leaf(nkey[pn]), leaf(okey[po])), pn == po, pn, po)
                            for pn in lone_new for po in lone_old), reverse=True)
            used_n, used_o = set(), set()
            for r, same_num, pn, po in cands:
                if r < 80 or pn in used_n or po in used_o:
                    continue
                used_n.add(pn)
                used_o.add(po)
                out.append({"granularity": gran, "new_section": pn, "new_section_key": nkey[pn], "old_section": po,
                            "old_section_key": okey[po], "anchors": 0, "new_share": None, "old_share": None,
                            "relation": "title_only"})
            for pn in lone_new:
                if pn not in used_n:
                    out.append({"granularity": gran, "new_section": pn, "new_section_key": nkey[pn], "old_section": None,
                                "old_section_key": None, "anchors": 0, "new_share": None, "old_share": None,
                                "relation": "new"})
            for po in lone_old:
                if po not in used_o:
                    out.append({"granularity": gran, "new_section": None, "new_section_key": None, "old_section": po,
                                "old_section_key": okey[po], "anchors": 0, "new_share": None, "old_share": None,
                                "relation": "dropped"})
        return out


def char_diff(old: str, new: str) -> list[dict]:
    ops = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if tag == "equal":
            ops.append({"op": "eq", "text": old[i1:i2]})
        else:
            if i2 > i1:
                ops.append({"op": "del", "text": old[i1:i2]})
            if j2 > j1:
                ops.append({"op": "ins", "text": new[j1:j2]})
    return ops


def section_weight(s: Sent) -> float:
    """章节权重 × 数字密度系数。"""
    if _POLICY_NEXT.search(s.section):
        w = 1.0
    elif "内容摘要" in s.section:
        w = 0.9
    elif "展望" in s.section or "货币政策操作" in s.section:
        w = 0.6
    else:
        w = 0.35
    nums = s.slots.n_values if s.slots else 0           # 数据变量个数（期限、代码、序号不算）
    w *= {0: 1.0, 1: 0.85, 2: 0.6}.get(nums, 0.4)
    return w * (0.7 if s.in_box else 1.0)


def phrase_touched(phrases: list[str], old: str | None, new: str | None) -> bool:
    return any((p in (old or "")) != (p in (new or "")) for p in phrases)


def _modified(n: Sent, o: Sent, sim: float, phrases: list[str]) -> dict:
    if n.tmpl == o.tmpl:
        imp = 0.0                                          # 只是数据更新（模板相同）
    else:
        imp = section_weight(n) * (0.5 + 0.5 * (1 - sim / 100))
        imp *= 1.5 if phrase_touched(phrases, o.text, n.text) else 1.0
    return {"change_type": "modified", "new": n, "old": o, "similarity": round(sim / 100, 4),
            "importance": round(min(imp, 1.0), 4), "char_diff": char_diff(o.text, n.text)}


@dataclass
class Anchors:
    """锚点阶段的结果（align_v4 第 1–2 步；align_v6 的特征也用它）。"""
    exact: list[tuple[int, int]]                 # 原样句（下标对）
    high: list[tuple[int, int, float]]           # 高相似句（下标对，相似度）
    votes: SectionVotes                          # 全部锚点投票得到的章节亲和度
    used_new: set[int]
    used_old: set[int]
    ni: list[int]                                # 1c 之后、1d 之前剩下的句子下标，与 sim 的行列对应
    oj: list[int]
    sim: np.ndarray


def lexsim(a: list[Sent], b: list[Sent]) -> np.ndarray:
    """字面相似度矩阵：(原文相似度 + 时间数值换成占位后的相似度) / 2，0–100。期限、代码不屏蔽（1 年期 ≠ 5 年期）。"""
    if not a or not b:
        return np.zeros((len(a), len(b)))
    return (process.cdist([x.text for x in a], [x.text for x in b], scorer=fuzz.ratio, workers=-1)
            + process.cdist([x.masked for x in a], [x.masked for x in b], scorer=fuzz.ratio, workers=-1)) / 2


def pair_lex(n: Sent, o: Sent) -> float:
    return (fuzz.ratio(n.text, o.text) + fuzz.ratio(n.masked, o.masked)) / 2


def find_anchors(new: list[Sent], old: list[Sent]) -> Anchors:
    used_new: set[int] = set()
    used_old: set[int] = set()

    # 1. 锚点，分两轮。执行报告的“内容摘要”会重复正文里的句子，同一句在两期里各出现两处；
    #    只按内容配会把“本期摘要”配给“上期正文”。所以先用没有歧义的锚点投票，再用投票结果解歧义。
    by_hash_new: dict[str, list[int]] = {}
    by_hash_old: dict[str, list[int]] = {}
    for i, n in enumerate(new):
        by_hash_new.setdefault(n.hash, []).append(i)
    for j, o in enumerate(old):
        by_hash_old.setdefault(o.hash, []).append(j)
    exact: list[tuple[int, int]] = []
    for h, ns in by_hash_new.items():                       # 1a. 两期里各只出现一次的原样句
        os_ = by_hash_old.get(h, [])
        if len(ns) == 1 and len(os_) == 1:
            exact.append((ns[0], os_[0]))
            used_new.add(ns[0])
            used_old.add(os_[0])

    ni = [i for i in range(len(new)) if i not in used_new and len(by_hash_old.get(new[i].hash, [])) == 0]
    oj = [j for j in range(len(old)) if j not in used_old and len(by_hash_new.get(old[j].hash, [])) == 0]
    sim = lexsim([new[i] for i in ni], [old[j] for j in oj])
    high: list[tuple[int, int, float]] = []
    if sim.size:                                            # 1b. 互为最佳、领先第二名 ≥ 5 分的高相似句
        top2_row = np.sort(sim, axis=1)[:, -2:] if sim.shape[1] > 1 else np.hstack([np.zeros((sim.shape[0], 1)), sim])
        top2_col = np.sort(sim, axis=0)[-2:, :] if sim.shape[0] > 1 else np.vstack([np.zeros((1, sim.shape[1])), sim])
        for a in range(sim.shape[0]):
            b = int(sim[a].argmax())
            s_ = sim[a, b]
            if (s_ >= ANCHOR_SIM and int(sim[:, b].argmax()) == a
                    and s_ - top2_row[a, 0] >= 5 and s_ - top2_col[0, b] >= 5):
                high.append((ni[a], oj[b], float(s_)))
                used_new.add(ni[a])
                used_old.add(oj[b])

    votes = SectionVotes([(new[i], old[j]) for i, j in exact] + [(new[i], old[j]) for i, j, _ in high])

    # 1c. 有歧义的原样句：用第一轮的章节亲和度挑，其次看位置
    for h, ns in by_hash_new.items():
        if len(ns) == 1 and len(by_hash_old.get(h, [])) == 1:
            continue
        for i in sorted(ns, key=lambda i: new[i].pos):
            cands = [j for j in by_hash_old.get(h, []) if j not in used_old]
            if cands:
                j = max(cands, key=lambda j: (votes.affinity(new[i], old[j]), -abs(new[i].pos - old[j].pos)))
                used_new.add(i)
                used_old.add(j)
                exact.append((i, j))

    # 1d. 有歧义的高相似句：相似度 + 章节亲和度，贪心一对一
    ni = [i for i in range(len(new)) if i not in used_new]
    oj = [j for j in range(len(old)) if j not in used_old]
    sim = lexsim([new[i] for i in ni], [old[j] for j in oj])
    amb = sorted(((sim[a, b] + SECTION_BONUS * votes.affinity(new[ni[a]], old[oj[b]]), a, b)
                  for a, b in np.argwhere(sim >= ANCHOR_SIM)), reverse=True)
    for _, a, b in amb:
        i, j = ni[a], oj[b]
        if i in used_new or j in used_old:
            continue
        used_new.add(i)
        used_old.add(j)
        high.append((i, j, float(sim[a, b])))

    # 2. 全部锚点重新投票 → 章节亲和度（用于软加分、moved 判断和章节对应表）
    votes = SectionVotes([(new[i], old[j]) for i, j in exact] + [(new[i], old[j]) for i, j, _ in high])
    return Anchors(exact, high, votes, used_new, used_old, ni, oj, sim)


def align(new: list[Sent], old: list[Sent], phrases: list[str]) -> tuple[list[dict], list[dict]]:
    """返回（句子变化, 章节对应）。"""
    changes: list[dict] = []
    an = find_anchors(new, old)
    exact, high, votes, used_new, used_old, ni, oj, sim = (an.exact, an.high, an.votes, an.used_new, an.used_old,
                                                           an.ni, an.oj, an.sim)
    for i, j in exact:
        if votes.affinity(new[i], old[j]) < MOVED_BELOW:
            changes.append({"change_type": "moved", "new": new[i], "old": old[j], "similarity": 1.0,
                            "importance": round(0.3 * section_weight(new[i]), 4)})
    for i, j, sm in high:
        changes.append(_modified(new[i], old[j], sm, phrases))

    # 3. 剩余句子：句子相似度为主，章节亲和度作连续的软加分
    cand = []
    for a, b in np.argwhere(sim >= MIN_SIM):
        i, j = ni[a], oj[b]
        if i in used_new or j in used_old:
            continue
        n, o = new[i], old[j]
        adj = sim[a, b] + SECTION_BONUS * votes.affinity(n, o) + POS_BONUS * (1 - abs(n.pos - o.pos))
        if adj >= MIN_ADJ:
            cand.append((adj, a, b))
    for adj, a, b in sorted(cand, reverse=True):
        i, j = ni[a], oj[b]
        if i in used_new or j in used_old:
            continue
        used_new.add(i)
        used_old.add(j)
        changes.append(_modified(new[i], old[j], float(sim[a, b]), phrases))

    # 4. 新增 / 删除
    for i, n in enumerate(new):
        if i not in used_new:
            imp = 0.8 * section_weight(n) * (1.5 if phrase_touched(phrases, None, n.text) else 1.0)
            changes.append({"change_type": "added", "new": n, "old": None, "importance": round(min(imp, 1.0), 4)})
    for j, o in enumerate(old):
        if j not in used_old:
            imp = 0.8 * section_weight(o) * (1.5 if phrase_touched(phrases, o.text, None) else 1.0)
            changes.append({"change_type": "deleted", "new": None, "old": o, "importance": round(min(imp, 1.0), 4)})
    return changes, votes.correspondences(new, old)


def _align_v4(cur, new_v: int, base_v: int, phrases: list[str]):
    return align(load(cur, new_v), load(cur, base_v), phrases)


def run(conn, series: list[str] | None, recompute: bool = False,
        aligner: str = ALIGNER, fn=_align_v4, verbose: bool = False, ready=None, failures: list[str] | None = None,
        deps: str | None = None, legacy: str | None = None) -> list[str]:
    """fn(cur, 本期版本, 上期版本, phrases) → (句子变化, 章节对应)；align_v6 传自己的 fn 进来。
    每组对比一个事务（连接是 autocommit 时写完就提交；外层已有事务时是保存点）。
    ready(cur, 版本)：两边都满足才算，没满足的先跳过，下次再算；不给就都算。
    failures：给了列表，某一组出错就记进去、接着算别的；不给就直接抛出。
    deps：算对比用的规则的指纹；已有的对比指纹不同就重算（同一个事务里先删后写，提交之前查到的仍是旧的）。
    legacy：没有指纹的已有对比（迁移 014 以前算的）按这个指纹比；不给就当作没变。"""
    log = []
    if recompute:   # 对比结果是派生数据：删掉本对齐器的旧结果（sentence_change 级联删除）
        with conn.transaction(), conn.cursor() as cur:
            cur.execute("""DELETE FROM comparison c USING text_version v, document d, doc_series s
                           WHERE c.aligner = %s AND v.version_id = c.new_version_id AND d.document_id = v.document_id
                             AND s.series_id = d.series_id AND (%s::text[] IS NULL OR s.code = ANY(%s))""",
                        (aligner, series, series))
            log.append(f"已删除旧对比 {cur.rowcount} 组")
            if verbose:
                print(log[-1], flush=True)
    with conn.cursor() as cur:
        cur.execute("SELECT text FROM phrase")
        phrases = [r[0] for r in cur.fetchall()]
        cur.execute("""SELECT e.period_label, s.code, e.canonical_version_id,
                              p.canonical_version_id, p.period_label, y.canonical_version_id, y.period_label
                       FROM series_edition e JOIN doc_series s ON s.series_id = e.series_id
                       LEFT JOIN document p ON p.document_id = e.prev_document_id
                       LEFT JOIN document y ON y.document_id = e.yoy_document_id
                       WHERE e.canonical_version_id IS NOT NULL AND (%s::text[] IS NULL OR s.code = ANY(%s))
                       ORDER BY s.code, e.period_start""", (series, series))
        editions = cur.fetchall()
    low_weight: dict[str, list[re.Pattern]] = {}
    for label, code, new_v, prev_v, prev_l, yoy_v, yoy_l in editions:
        for ctype, base_v, base_l in (("prev", prev_v, prev_l), ("yoy", yoy_v, yoy_l)):
            if base_v is None:
                continue
            # 系列配置里的低权重句式（例会的出席 / 列席 / 请假名单）：重要性记 0，与数据更新一样默认不显示
            low = low_weight.setdefault(code, [re.compile(p) for p in load_series(code).get("low_weight_patterns", [])])
            try:
                changes = _compare(conn, new_v, base_v, ctype, aligner, fn, phrases, low, ready, deps, legacy)
            except psycopg.OperationalError:
                raise
            except Exception as e:
                if failures is None:
                    raise
                failures.append(f"[{code}] {label} vs {base_l}（{ctype}）：{type(e).__name__}: {e}")
                continue
            if changes is None:
                continue                          # 已经对比过，或还差句向量、画像
            kinds = {k: sum(c["change_type"] == k for c in changes)
                     for k in ("modified", "added", "deleted", "moved", "unchanged")}
            log.append(f"[{code}] {label} vs {base_l}（{ctype}）：改写 {kinds['modified']}，新增 {kinds['added']}，"
                       f"删除 {kinds['deleted']}，移动 {kinds['moved']}"
                       + (f"，原样 {kinds['unchanged']}" if kinds["unchanged"] else ""))
            if verbose:
                print(log[-1], flush=True)
    return log


def _compare(conn, new_v: int, base_v: int, ctype: str, aligner: str, fn, phrases: list[str], low: list, ready,
             deps: str | None, legacy: str | None = None) -> list[dict] | None:
    """算一组对比并写入，一个事务。已经对比过、规则也没变，或输入还没齐（ready）的返回 None。"""
    with conn.transaction(), conn.cursor() as cur:
        old = cur.execute("""SELECT comparison_id, deps FROM comparison
                             WHERE new_version_id = %s AND base_version_id = %s AND aligner = %s""",
                          (new_v, base_v, aligner)).fetchone()
        have = (old[1] if old[1] is not None else legacy) if old else None
        if old and (deps is None or have is None or have == deps):
            return None
        if ready and not (ready(cur, new_v) and ready(cur, base_v)):
            return None
        if old:
            cur.execute("DELETE FROM comparison WHERE comparison_id = %s", (old[0],))
        cur.execute("""INSERT INTO comparison (new_version_id, base_version_id, compare_type, aligner, deps)
                       VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING comparison_id""",
                    (new_v, base_v, ctype, aligner, deps))
        row = cur.fetchone()
        if row is None:
            return None
        cid = row[0]
        changes, corr = fn(cur, new_v, base_v, phrases)
        for c in changes:
            if any(p.search(x.text) for x in (c.get("new"), c.get("old")) if x is not None for p in low):
                c["importance"] = 0.0
        cur.executemany(
            """INSERT INTO section_correspondence (comparison_id, granularity, new_section, new_section_key,
                   old_section, old_section_key, anchors, new_share, old_share, relation)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            [(cid, c["granularity"], c["new_section"], c["new_section_key"], c["old_section"],
              c["old_section_key"], c["anchors"], c["new_share"], c["old_share"], c["relation"]) for c in corr])
        js = lambda v: None if v is None else Jsonb(v)                 # noqa: E731
        cur.executemany(
            """INSERT INTO sentence_change (comparison_id, change_type, new_sentence_id, old_sentence_id,
                                            section_key, similarity, char_diff, importance, subtype, score, link,
                                            match, placement, content, slot_diff, text_diff)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            [(cid, c["change_type"], c["new"].id if c["new"] else None, c["old"].id if c["old"] else None,
              (c["new"] or c["old"]).section or None, c.get("similarity"), js(c.get("char_diff")),
              c["importance"], c.get("subtype"), c.get("score"), c.get("link"),
              c.get("match"), c.get("placement"), c.get("content"), js(c.get("slot_diff")),
              js(c.get("text_diff"))) for c in changes])
    return changes


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="同系列跨期逐句对比")
    ap.add_argument("--series", action="append", help="只对比指定系列（doc_series.code）")
    ap.add_argument("--recompute", action="store_true", help="删掉本对齐器的旧结果后重算")
    args = ap.parse_args(argv)
    with psycopg.connect(dbname=os.environ.get("PGDATABASE", "policydb"), autocommit=True) as conn:
        run(conn, args.series or series_with("align"), args.recompute, verbose=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
