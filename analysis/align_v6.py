"""跨期对比 align_v6：配对层沿用 align_v5，句子画像（processing.slots）进特征和数据更新判断；分类层拆成三列。

配对层（只决定“谁对应谁”）：
  1. 锚点（align.find_anchors）：原样句（norm_hash v2：1.2 与 12、-120 与 120 不再相同）、
     高相似句（字面相似度 ≥ 85、互为最佳；字面相似度里的屏蔽部分改用画像的占位，期限、代码不屏蔽）。
  2. 候选：剩余句子里，本期每句取语义余弦前 5 的上期句，上期每句取前 5 的本期句，再加字面相似度 ≥ 50 的句对。
  3. 打分：特征见 analysis/align_features.py（tmpl_equal、qty_xor、unit_jacc、time_roll 来自句子画像），
     逻辑回归参数读 eval/align_v6_model.json（eval/align_eval.py 训练）。
  4. 分配：权重 logit(p) − logit(阈值)，匈牙利算法一对一，两轮（第一轮配上的并入锚点，重算章节和邻居特征）。
     两句都在“行业分析”的行业小节里、但不是同一个行业的，不参与配对。
  5. 拆分 / 合并：没配上的句子，紧邻的句子已配给某句、且与该句得分过阈值 → split / merge。
分类层（从对应表推出三列，不碰配对本身）：
  6. match：配上了 → paired（拆分 / 合并配上的也是 paired，link 记 split / merge）；
     本期句没配上 → added；上期句没配上 → deleted。
  7. placement：对所有 paired 判断。两句所在章节的亲和度（锚点 + 模型配对一起投票）< 0.25 → moved，否则 same。
     单独一句搬家时亲和度本来就低；整节搬家时整节都配过去，亲和度高，判为 same。
  8. content：norm_hash v2 相同 → identical；否则满足数据更新规则 → data_update；否则 NULL（待分类）。
     待分类改写（match = paired AND content IS NULL）不入库分类：回答时按 policy-rag 的手册判断，
     规则提示（可能只是措辞 / 力度词约定表 / 疑似方向反转）见 analysis/rewrite_hints.py，不回写 content。
     数据更新规则：两句都有数值或句内写了时间，且至少一处数值、方向或时间区间有变；模板相似度 ≥ 0.6；模板的差异里，
     去掉“数据用词”（方向词、比较词、分别、和、单位）以后，剩下的字不超过 4 个。方向反转（多增 → 少增、上行 → 下行，
     以及数值由负转正 -1.7% → 1.7%）
     照样算数据更新，但在 slot_diff 里标 flip，重要性不记 0。宁可多报改写，不藏改动。
     slot_diff 里的数值按指标对位（pair_values：单位类型相同、指标相似，再看种类、期限、位置），
     不是按出现顺序：一句里有几个指标、顺序变了也不会张冠李戴；指标对不上的不标方向反转。
  9. 章节对应：锚点 + 模型配对一起投票。
写入：一字未改、留在原地的句对也写（paired / same / identical，change_type = unchanged），sentence_change 是完整的对应表。
change_type、subtype 是兼容列，由三列推出（derive_change_type；subtype = content，identical 时为空）。
slot_diff：数值和时间的逐项变化（旧值 → 新值）；text_diff：时间、数值换成 ⟨T⟩ ⟨N⟩ 后的字级增删，只显示文字改动。

重要性（0–1）按维度算，取较大者：
  内容：identical 0；data_update 0（方向反转 0.2 × 章节权重）；待分类的改写沿用 v4 / v5 的公式
        章节权重 × (0.5 + 0.5 × (1 − 相似度)) × 表述系数
  位置：moved 0.3 × 章节权重
  新增、删除：0.8 × 章节权重（碰到重点表述 × 1.5）
章节权重含数字密度系数（analysis.align.section_weight，按数据变量个数算）。

用法：
  .venv/bin/python -m analysis.align_v6                 # 所有系列，每期 vs 上一期、vs 去年同期（增量）
  .venv/bin/python -m analysis.align_v6 --recompute     # 删掉 align_v6 的旧结果重算
  .venv/bin/python -m analysis.align_v6 --series pbc_mpr
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import sys
from pathlib import Path

import numpy as np
import psycopg
from rapidfuzz import fuzz
from scipy.optimize import linear_sum_assignment

from analysis.align import (MOVED_BELOW, SLOT_CHARS, SectionVotes, Sent, char_diff, lexsim, pair_lex, phrase_touched,
                            run, section_weight)
from analysis.align_features import EMBED_MODEL, FEATURES, PairContext
from fetcher.common import EXIT_PARTIAL, REPO_ROOT, series_with
from processing.slots import DIRECTION_WORDS, EXTRACTOR, SLOT_N, SLOT_T, TOK_N, TOK_T, UNIT_WORDS

ALIGNER = "align_v6"
MODEL_PATH = REPO_ROOT / "eval" / "align_v6_model.json"
TOPK = 5
LEX_CAND = 50.0
DATA_TMPL_SIM = 60.0          # 数据更新：模板相似度门槛（0–100）
DATA_OTHER_CHARS = 4          # 数据更新：去掉数据用词后，模板差异里允许的字数（两句合计）
RECORD_UNCHANGED = True       # 一字未改、留在原地的句对也写进 sentence_change
W_MOVED, W_FLIP, W_ADDED = 0.3, 0.2, 0.8
METRIC_MIN = 0.5              # 两个数值算“同一指标”的指标上下文相似度下限（slot_diff 对位、方向反转）

# 数据用词：方向词、比较词、并列词、单位（单字单位只留常见的几个，免得把“中国”“人民”里的字当成单位删掉）
_DATA_WORDS = re.compile("|".join(sorted({re.escape(w) for w in (
    DIRECTION_WORDS
    + ("同比", "环比", "相比", "比", "较", "分别", "和", "与", "及", "、")
    + tuple(u for u in UNIT_WORDS if len(u) > 1)
    + ("%", "‰", "倍", "元", "亿", "万", "千", "个", "点", "家", "户", "笔"))}, key=len, reverse=True)))


class Scorer:
    def __init__(self, path=MODEL_PATH) -> None:
        if not path.exists():
            raise SystemExit(f"找不到 {path.name}：先运行 python -m eval.align_eval --refresh 训练 align_v6 的配对模型")
        m = json.loads(path.read_text(encoding="utf-8"))
        if m["features"] != FEATURES:
            raise SystemExit(f"{path.name} 的特征 {m['features']} 与 align_features.FEATURES 不一致：请重跑 python -m eval.align_eval --refresh")
        self.mean, self.scale = np.array(m["mean"]), np.array(m["scale"])
        self.coef, self.b, self.threshold = np.array(m["coef"]), m["intercept"], m["threshold"]

    def prob(self, feats: list[dict]) -> np.ndarray:
        if not feats:
            return np.zeros(0)
        X = np.array([[f[k] for k in FEATURES] for f in feats])
        return 1 / (1 + np.exp(-(((X - self.mean) / self.scale) @ self.coef + self.b)))


def logit(p: float) -> float:
    p = min(max(p, 1e-6), 1 - 1e-6)
    return float(np.log(p / (1 - p)))


# ---------------------------------------------------------------------------
# 配对层（同 align_v5）
# ---------------------------------------------------------------------------

def industry(s) -> str | None:
    """“行业分析”下的小节（如“锂电池行业”）返回行业名，否则 None。"""
    leaf = (s.section or "").split("/")[-1]
    return leaf[:-2] if leaf.endswith("行业") and len(leaf) > 2 else None


def compatible(n, o) -> bool:
    """两句都在行业分析小节里、但分析的不是同一个行业 → 不允许配对。
    行业分析每期换行业，句式套同一个模板（“二是融资方式进一步优化”“综合融资成本下降约N个基点”），
    模型会把人工智能行业的句子配给锂电池行业。名称互相包含或字面相似（医药 / 医药制造、新能源发电 / 清洁能源发电）算同一行业。"""
    a, b = industry(n), industry(o)
    if a is None or b is None:
        return True
    if a in b or b in a:
        return True
    k = len(os.path.commonprefix([a, b]))      # 去掉共同前缀（“30·60”目标下转型发展的煤炭 / 钢铁）再比
    return fuzz.ratio(a[k:], b[k:]) >= 50


def candidates(ctx: PairContext, ni: list[int], oj: list[int]) -> set[tuple[int, int]]:
    if not ni or not oj:
        return set()
    cos = ctx.cos[np.ix_(ni, oj)]
    out = set()
    k = min(TOPK, len(oj))
    for a, row in enumerate(np.argpartition(-cos, k - 1, axis=1)[:, :k]):
        out.update((ni[a], oj[b]) for b in row)
    k = min(TOPK, len(ni))
    for b, col in enumerate(np.argpartition(-cos, k - 1, axis=0)[:k, :].T):
        out.update((ni[a], oj[b]) for a in col)
    lex = lexsim([ctx.new[i] for i in ni], [ctx.old[j] for j in oj])
    out.update((ni[a], oj[b]) for a, b in np.argwhere(lex >= LEX_CAND))
    return out


def assign(ctx: PairContext, scorer: Scorer, ni: list[int], oj: list[int],
           mode: str = "hungarian") -> list[tuple[int, int, float]]:
    """一轮：候选打分 → 一对一分配，返回 (i, j, p)。mode：hungarian（对数几率总和最大）/ greedy（按 p 从高到低）。"""
    cand = sorted((i, j) for i, j in candidates(ctx, ni, oj) if compatible(ctx.new[i], ctx.old[j]))
    p = scorer.prob([ctx.features(i, j) for i, j in cand])
    keep = [(i, j, float(q)) for (i, j), q in zip(cand, p) if q >= scorer.threshold]
    if not keep:
        return []
    if mode == "greedy":
        out, un, uo = [], set(), set()
        for i, j, q in sorted(keep, key=lambda x: -x[2]):
            if i not in un and j not in uo:
                out.append((i, j, q))
                un.add(i)
                uo.add(j)
        return out
    rows = sorted({i for i, _, _ in keep})
    cols = sorted({j for _, j, _ in keep})
    ri, cj = {i: a for a, i in enumerate(rows)}, {j: b for b, j in enumerate(cols)}
    W = np.zeros((len(rows), len(cols)))
    P = {}
    for i, j, q in keep:
        W[ri[i], cj[j]] = logit(q) - logit(scorer.threshold) + 1e-6
        P[(i, j)] = q
    r, c = linear_sum_assignment(W, maximize=True)
    return [(rows[a], cols[b], P[(rows[a], cols[b])]) for a, b in zip(r, c) if W[a, b] > 0]


def pair_up(ctx: PairContext, scorer: Scorer, mode: str = "hungarian"):
    """配对层：返回 (锚点原样句对, 高相似句对, 模型配对, 拆分合并, 章节投票)。"""
    new, old, an = ctx.new, ctx.old, ctx.an
    used_new, used_old = set(an.used_new), set(an.used_old)
    anchor_pairs = [(i, j) for i, j in an.exact] + [(i, j) for i, j, _ in an.high]

    model_pairs: list[tuple[int, int, float]] = []
    for _ in range(2):
        ni = [i for i in range(len(new)) if i not in used_new]
        oj = [j for j in range(len(old)) if j not in used_old]
        got = assign(ctx, scorer, ni, oj, mode)
        if not got:
            break
        model_pairs += got
        used_new.update(i for i, _, _ in got)
        used_old.update(j for _, j, _ in got)
        ctx.set_pairs(anchor_pairs + [(i, j) for i, j, _ in model_pairs])

    by_new = {i: j for i, j, _ in model_pairs} | {i: j for i, j, _ in an.high}
    by_old = {j: i for i, j in by_new.items()}
    extra: list[tuple[int, int, float, str]] = []
    tries_n = [(i, by_new[i + d]) for i in range(len(new)) if i not in used_new
               for d in (-1, 1) if (i + d) in by_new and compatible(new[i], old[by_new[i + d]])]
    tries_o = [(by_old[j + d], j) for j in range(len(old)) if j not in used_old
               for d in (-1, 1) if (j + d) in by_old and compatible(new[by_old[j + d]], old[j])]
    for kind, tries in (("split", tries_n), ("merge", tries_o)):
        if not tries:
            continue
        p = scorer.prob([ctx.features(i, j) for i, j in tries])
        best: dict[int, tuple[float, int, int]] = {}
        for (i, j), q in zip(tries, p):
            key = i if kind == "split" else j            # 每个没配上的句子最多挂一个对象
            if q >= scorer.threshold and q > best.get(key, (0, 0, 0))[0]:
                best[key] = (float(q), i, j)
        for q, i, j in best.values():
            extra.append((i, j, q, kind))
            (used_new if kind == "split" else used_old).add(i if kind == "split" else j)

    votes = SectionVotes([(new[i], old[j]) for i, j in anchor_pairs]
                         + [(new[i], old[j]) for i, j, _ in model_pairs])
    return an.exact, an.high, model_pairs, extra, votes


# ---------------------------------------------------------------------------
# 分类层
# ---------------------------------------------------------------------------

def derive_change_type(match: str, placement: str | None, content: str | None) -> str:
    """三列 → 兼容的 change_type。"""
    if match in ("added", "deleted"):
        return match
    if content != "identical":
        return "modified"
    return "moved" if placement == "moved" else "unchanged"


def _non_data_chars(a: str, b: str) -> int:
    """两个模板（占位已是单字符）的差异里，去掉数据用词和占位以后剩下的字数（两边合计）。"""
    n = 0
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        for seg in (a[i1:i2], b[j1:j2]):
            seg = _DATA_WORDS.sub("", seg)
            n += sum(ch not in SLOT_CHARS for ch in seg)
    return n


def is_data_update(n: Sent, o: Sent, *, slot_changes: list[dict] | None = None) -> bool:
    """两句都有槽位且确有数据或时间变化，再按模板相似度和非数据文字的差异判断。"""
    if not (n.slots.has_slots and o.slots.has_slots):
        return False
    if fuzz.ratio(n.tmpl, o.tmpl) < DATA_TMPL_SIM:
        return False
    if _non_data_chars(o.tmpl, n.tmpl) > DATA_OTHER_CHARS:
        return False
    return bool(slot_diff(n, o) if slot_changes is None else slot_changes)


def _align_seq(a: list, b: list, key) -> list[tuple]:
    """两列槽位按 key 的序列对齐：相同或替换的位置一一对应，多出来的单独成对。"""
    out = []
    sm = difflib.SequenceMatcher(None, [key(x) for x in a], [key(x) for x in b], autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag in ("equal", "replace"):
            for k in range(max(i2 - i1, j2 - j1)):
                out.append((a[i1 + k] if i1 + k < i2 else None, b[j1 + k] if j1 + k < j2 else None))
        elif tag == "delete":
            out += [(x, None) for x in a[i1:i2]]
        else:
            out += [(None, y) for y in b[j1:j2]]
    return out


def metric_sim(a: str, b: str) -> float:
    """两个数值的指标上下文相似度：都写了按字面算；都为空记 0.5（只能靠位置）；一边为空记 0.3。"""
    if not a and not b:
        return 0.5
    if not a or not b:
        return 0.3
    return fuzz.ratio(a, b) / 100


def pair_values(xs: list, ys: list) -> list[tuple]:
    """上期、本期的数据变量一一对应。单位类型相同才能配；两边都写了指标的，指标相似度要 ≥ METRIC_MIN。
    候选里按 指标相似度 + 种类相同 0.2 + 期限相同 0.1 + 位置接近 0.2 求总分最大的一对一（匈牙利算法）。
    配不上的单独成对（只在旧句或只在新句）。返回顺序：按本期句里的顺序，旧句独有的排在最后。"""
    W = np.full((len(xs), len(ys)), -1.0)
    span = max(len(xs), len(ys), 1)
    for a, x in enumerate(xs):
        for b, y in enumerate(ys):
            if x.unit_kind != y.unit_kind:
                continue
            ms = metric_sim(x.metric, y.metric)
            if x.metric and y.metric and ms < METRIC_MIN:
                continue
            W[a, b] = ms + 0.2 * (x.kind == y.kind) + 0.1 * (x.tenor == y.tenor) + 0.2 * (1 - abs(a - b) / span)
    of_new: dict[int, int] = {}
    if W.size:
        for a, b in zip(*linear_sum_assignment(W, maximize=True)):
            if W[a, b] >= 0:
                of_new[int(b)] = int(a)
    used = set(of_new.values())
    return ([(xs[of_new[b]] if b in of_new else None, y) for b, y in enumerate(ys)]
            + [(x, None) for a, x in enumerate(xs) if a not in used])


def is_flip(x, y) -> bool:
    """方向反转：同一指标（指标相似度 ≥ METRIC_MIN，或两边都没写指标）、同一种类，方向词相反（多增 → 少增、上行 → 下行），
    或数值由负转正 / 由正转负（持续时间、个数不算）。"""
    if x.unit_kind != y.unit_kind or x.kind != y.kind or metric_sim(x.metric, y.metric) < METRIC_MIN:
        return False
    if x.direction * y.direction == -1:
        return True
    return (x.kind not in ("duration", "count") and x.value is not None and y.value is not None
            and x.value * y.value < 0)


def slot_diff(n: Sent, o: Sent) -> list[dict]:
    """数值和时间的逐项变化（只列变了的）：旧值 → 新值、方向、方向是否反转。数值按指标对位（pair_values）。"""
    out = []
    for x, y in pair_values(o.slots.data_values, n.slots.data_values):
        if x is not None and y is not None and (
                (x.value, x.value_hi, x.unit, x.direction) == (y.value, y.value_hi, y.unit, y.direction)):
            continue
        ref = y or x
        d = {"slot": "value", "metric": ref.metric, "unit": ref.unit, "kind": ref.kind,
             "old": x.literal if x else None, "new": y.literal if y else None,
             "dir_old": x.direction if x else None, "dir_new": y.direction if y else None}
        if ref.tenor:
            d["tenor"] = ref.tenor
        if x and y and x.unit != y.unit:
            d["unit_old"] = x.unit
        if x and y and x.metric != y.metric and x.metric:
            d["metric_old"] = x.metric
        if x and y and is_flip(x, y):
            d["flip"] = True
        out.append(d)
    tn = [t for t in n.slots.times if t.gran != "vague"]
    to = [t for t in o.slots.times if t.gran != "vague"]
    for x, y in _align_seq(to, tn, key=lambda t: t.role):
        if x is not None and y is not None and (
                (x.t_start, x.t_end) == (y.t_start, y.t_end) if x.t_start and y.t_start else x.raw == y.raw):
            continue
        out.append({"slot": "time", "role": (y or x).role, "old": x.raw if x else None, "new": y.raw if y else None})
    return out


def text_diff(n: Sent, o: Sent) -> list[dict]:
    """时间、数值换成 ⟨T⟩ ⟨N⟩ 之后的字级增删：只剩文字改动。"""
    ops = char_diff(o.masked, n.masked)
    for op in ops:
        op["text"] = op["text"].replace(SLOT_T, TOK_T).replace(SLOT_N, TOK_N)
    return ops


def _paired(n: Sent, o: Sent, votes: SectionVotes, phrases: list[str], sim: float | None,
            score: float | None, link: str | None) -> dict:
    placement = "moved" if votes.affinity(n, o) < MOVED_BELOW else "same"
    sw = section_weight(n)
    if n.hash == o.hash:
        content, sd = "identical", None
        sim, imp_content = 100.0, 0.0
    else:
        sim = pair_lex(n, o) if sim is None else sim
        sd = slot_diff(n, o)
        if is_data_update(n, o, slot_changes=sd):
            content = "data_update"
            imp_content = W_FLIP * sw if any(d.get("flip") for d in sd) else 0.0
        else:
            content = None
            imp_content = sw * (0.5 + 0.5 * (1 - sim / 100)) * (1.5 if phrase_touched(phrases, o.text, n.text) else 1.0)
    imp = max(imp_content, W_MOVED * sw if placement == "moved" else 0.0)
    c = {"match": "paired", "placement": placement, "content": content,
         "change_type": derive_change_type("paired", placement, content),
         "subtype": content if content not in (None, "identical") else None,
         "new": n, "old": o, "similarity": round(sim / 100, 4), "importance": round(min(imp, 1.0), 4),
         "score": None if score is None else round(score, 4), "link": link}
    if content != "identical":
        c["char_diff"] = char_diff(o.text, n.text)
        c["text_diff"] = text_diff(n, o)
        c["slot_diff"] = sd or None
    return c


def classify(ctx: PairContext, phrases: list[str], exact, high, model_pairs, extra, votes,
             score_of: dict[tuple[int, int], float]) -> list[dict]:
    """分类层：对应表 → 每条记录的 match / placement / content、兼容列和重要性。"""
    new, old = ctx.new, ctx.old
    changes: list[dict] = []
    used_new, used_old = set(), set()
    lex_of = {(i, j): s for i, j, s in high}
    rows = ([(i, j, None) for i, j in exact] + [(i, j, None) for i, j, _ in high]
            + [(i, j, None) for i, j, _ in model_pairs] + [(i, j, kind) for i, j, _, kind in extra])
    for i, j, link in rows:
        c = _paired(new[i], old[j], votes, phrases, lex_of.get((i, j)), score_of.get((i, j)), link)
        used_new.add(i)
        used_old.add(j)
        if c["change_type"] == "unchanged" and not RECORD_UNCHANGED:
            continue
        changes.append(c)
    for i, n in enumerate(new):
        if i not in used_new:
            imp = W_ADDED * section_weight(n) * (1.5 if phrase_touched(phrases, None, n.text) else 1.0)
            changes.append({"match": "added", "change_type": "added", "new": n, "old": None,
                            "importance": round(min(imp, 1.0), 4)})
    for j, o in enumerate(old):
        if j not in used_old:
            imp = W_ADDED * section_weight(o) * (1.5 if phrase_touched(phrases, o.text, None) else 1.0)
            changes.append({"match": "deleted", "change_type": "deleted", "new": None, "old": o,
                            "importance": round(min(imp, 1.0), 4)})
    return changes


def align_v6(ctx: PairContext, phrases: list[str], scorer: Scorer,
             mode: str = "hungarian") -> tuple[list[dict], list[dict]]:
    exact, high, model_pairs, extra, votes = pair_up(ctx, scorer, mode)
    score_of = {(i, j): q for i, j, q in model_pairs}
    hp = scorer.prob([ctx.features(i, j) for i, j, _ in high])
    score_of |= {(i, j): float(q) for (i, j, _), q in zip(high, hp)}
    score_of |= {(i, j): q for i, j, q, _ in extra}
    changes = classify(ctx, phrases, exact, high, model_pairs, extra, votes, score_of)
    return changes, votes.correspondences(ctx.new, ctx.old)


def ready(cur, version_id: int) -> bool:
    """这个版本的句向量和画像都齐了才能对比。缺向量时 load_vectors 会补零向量，算出来的配对没有意义，
    而对比算过一次就不再重算，所以宁可先不算。"""
    return cur.execute(
        """SELECT NOT EXISTS (SELECT 1 FROM sentence s WHERE s.version_id = %s AND NOT EXISTS (
                      SELECT 1 FROM sentence_embedding e WHERE e.sentence_id = s.sentence_id AND e.model = %s))
              AND NOT EXISTS (SELECT 1 FROM sentence s WHERE s.version_id = %s AND NOT EXISTS (
                      SELECT 1 FROM sentence_profile p WHERE p.sentence_id = s.sentence_id AND p.extractor = %s))""",
        (version_id, EMBED_MODEL, version_id, EXTRACTOR)).fetchone()[0]


def _fingerprint(aligner: str, extractor: str, embed_model: str, model_sha: str) -> str:
    raw = json.dumps([aligner, extractor, embed_model, model_sha])
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def deps() -> str:
    """对比结果依赖的规则的指纹：对齐器、画像抽取器、向量模型、配对模型文件。变了，已有的对比要重算。"""
    return _fingerprint(ALIGNER, EXTRACTOR, EMBED_MODEL, hashlib.sha256(Path(MODEL_PATH).read_bytes()).hexdigest())


# 迁移 014 以前算的对比没有指纹（deps 为空）。它们是用 slots_v1、这个向量模型和这一版配对模型文件算的，
# 按这个指纹和现在的比：画像抽取器、向量模型或模型文件变了，照样重排（否则这些对比永远不会重算）。
LEGACY_DEPS = _fingerprint("align_v6", "slots_v1", "qwen3.7-text-embedding@1024",
                           "a99c46ba1269af6ac281e0502a07c91b852f02bc7a8210be72f3723c5d4497e0")


def make_fn(scorer: Scorer):
    def fn(cur, new_v: int, base_v: int, phrases: list[str]):
        return align_v6(PairContext.build(cur, new_v, base_v), phrases, scorer)
    return fn


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="同系列跨期逐句对比（align_v6：配对模型 + 句子画像 + 三维分类）")
    ap.add_argument("--series", action="append", help="只对比指定系列（doc_series.code）；默认是 config/series/ 里配置了 align 的系列")
    ap.add_argument("--recompute", action="store_true", help="删掉 align_v6 的旧结果后重算")
    args = ap.parse_args(argv)
    scorer = Scorer()
    failures: list[str] = []
    # autocommit：每组对比算完就提交，中断了不用重算
    with psycopg.connect(dbname=os.environ.get("PGDATABASE", "policydb"), autocommit=True) as conn:
        run(conn, args.series or series_with("align"), args.recompute, aligner=ALIGNER, fn=make_fn(scorer), verbose=True,
            ready=ready, failures=failures, deps=deps(), legacy=LEGACY_DEPS)
    for f in failures:
        print(f"✗ {f}", file=sys.stderr, flush=True)
    return EXIT_PARTIAL if failures else 0


if __name__ == "__main__":
    sys.exit(main())
