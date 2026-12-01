"""待分类改写的分类（rewrite_class）：align_v6 配对上、内容既非原样也非数据更新的句对（content IS NULL）。

分类单位是改动组：同一组对比里，共用一个句子的配对行并成一组（连通分量），拆分、合并因此成组；一组一个标签。
标签：性质（措辞 / 结构 / 换了一件事 / 实质 / 不确定）、改在哪、方向、主题、方向反转、证据、理由、置信度，
定义见 analysis/rewrite_guideline.md（手册）。

流程：
  1. 规则（rules_v1，单独一个 annotation_run，规则文本的哈希记在 prompt_sha256）：
     差异只涉及标点、“和 ↔ 、”、编号前缀（一是……十是）、“此外，”“同时，”、括号缩写的，判措辞（拆分合并判结构），重要性 0；
     只有一处改动、正好是手册第五节力度词约定表里的一对词的，按表判（判为实质的只用于政策表述、已做事项；碰到重点表述的不判）。
     删掉一个方向词、加上它的反义词的，标“疑似方向反转”，连同提示交给模型确认。
  2. 模型（DeepSeek，按手册）：其余各组，每次 5 组，temperature 0，JSON 输出。
     每组给：新旧句全文、字级差异、章节，两边各自前后 2 句，同一段里新增和删除的句子，组内其他配对，规则提示。
     校验：取值合规；证据片段必须是旧句或新句的子串，不是的重标一次，仍不是的改判“不确定”。
  3. 写入 rewrite_label（migrations/010）：键是句对 (old_sentence_id, new_sentence_id)，重算对齐后按句对接回；
     change_id 只记录。sentence_change.content 不回写。
  4. 重要性（存在 output.importance，rag/tools.py 的 compare 有标签时按它排序，同分时改动字数少的在前）：
       措辞、结构 0；换了一件事 按新增算 0.8 × 章节权重（碰到重点表述 × 1.5）；不确定 0.8 × 章节权重（不乘置信度）；
       实质：立场、目标 1.0；力度、工具措施、条件时机、对象范围 0.8；形势判断 0.5；数据口径 0.2（取改在哪里最高的一项）× 章节权重；
       方向反转至少 0.2 × 章节权重（同数据更新里的方向反转）；实质的置信度中 × 0.8，低 × 0.6。
       章节权重同 align_v6（analysis.align.section_weight）；不确定和实质，句子类型不是数据叙述的，不乘数字密度系数。
     相对交接时的起点权重调了四处（试点 2026Q3，DeepSeek 和 Agent 两套标签下结果一致，见 analysis/README.md）：
       对象范围 0.6 → 0.8（试点转推开、纳入新的操作对象，和工具措施一样是政策动作）；
       不确定 0.7 → 0.8 且不乘置信度（“要让人读到”；不确定本来就会标中或低，再乘一次是重复扣分）；
       非数据叙述的句子不乘数字密度系数（这个系数是为数据句设的；新动作句里的数字是动作的一部分）；
       同分按改动字数升序（一两个字的实质改动不再排在大段重写后面）。
     调权重后用 --reweight 重算已存的重要性，不用重新标注。
  下游读 labels()：合并结果（双标一致 / 裁决，eval/merge_rewrite_labels.py 写入）优先，其次规则，其次模型。

配置（.env，不进 git）：DEEPSEEK_API_KEY；DEEPSEEK_BASE_URL（默认 https://api.deepseek.com）；DEEPSEEK_MODEL（默认 deepseek-flash）。

用法（默认只做执行报告 2026Q3 对上一期，试点范围）：
  .venv/bin/python -m analysis.rewrite_class --dry-run                    # 多少组、规则判多少、交给模型多少
  .venv/bin/python -m analysis.rewrite_class                              # 规则 + 模型标注其余（中断后重跑接着做）
  .venv/bin/python -m analysis.rewrite_class --change-ids 538584,538653   # 只让模型标这些行所在的组（试跑，不经规则）
  .venv/bin/python -m analysis.rewrite_class --report                     # 分布、一致性检查、重排后的前 20 条
  .venv/bin/python -m analysis.rewrite_class --reweight                   # 改了权重后重算已存标签的重要性
  .venv/bin/python -m analysis.rewrite_class --export groups.jsonl        # 导出各组（给 Agent 双标用，不含任何标签）
  .venv/bin/python -m analysis.rewrite_class --reference                  # 参照集：金标准里的措辞 / 实质句对跑一遍，报告一致率
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import os
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import psycopg
import requests
from psycopg.types.json import Jsonb

from analysis.align import phrase_touched, section_weight
from analysis.show import render

TASK = "rewrite_class"
ALIGNER = "align_v6"
GUIDE = Path(__file__).resolve().parent / "rewrite_guideline.md"
REPO = Path(__file__).resolve().parent.parent
BATCH = 5
RULES_VERSION = "rules_v1"

LABELS = {"措辞": "rewording", "结构": "structural", "换了一件事": "replaced", "实质": "substantive", "不确定": "uncertain"}
NAMES = {v: k for k, v in LABELS.items()}
KINDS = ("政策表述", "已做事项", "形势判断", "数据叙述")
ASPECTS = ("立场", "力度", "工具措施", "对象范围", "条件时机", "目标", "形势判断", "数据口径")
DIRECTIONS = ("偏松", "偏紧", "中性", "看不出", "转好", "转差", "不变")
TOPICS = ("总量", "价格利率", "结构", "汇率", "金融稳定", "国内经济", "物价", "海外")
CONFIDENCE = ("高", "中", "低")
FIELDS = ("句子类型", "性质", "改在哪", "方向", "主题", "方向反转", "证据", "理由", "置信度")

# 重要性（起点权重，可以调，调了同步改模块说明、手册和 rag/README.md）
W_ADDED, W_FLIP, W_UNCERTAIN = 0.8, 0.2, 0.8          # 新增、方向反转同 align_v6
ASPECT_W = {"立场": 1.0, "目标": 1.0, "力度": 0.8, "工具措施": 0.8, "条件时机": 0.8, "对象范围": 0.8,
            "形势判断": 0.5, "数据口径": 0.2}
CONF_W = {"高": 1.0, "中": 0.8, "低": 0.6}

SYSTEM = """你是严谨的中国货币政策文本标注员。下面每一组是上期和本期《中国货币政策执行报告》里配上了对应关系、但措辞有改动的句子。
请严格按照标注手册，先判句子类型，再判性质和其余字段。只输出一个 JSON 对象：
{"labels": [ {"id": ..., "句子类型": "...", "性质": "...", "改在哪": [...], "方向": "...", "主题": [...],
"方向反转": [{"指标": "...", "旧方向": "...", "新方向": "..."}], "证据": ["..."], "理由": "...", "置信度": "..."}, ... ]}，
顺序与输入一致，不要输出其他内容。证据必须一字不差地摘自该组的旧句或新句。

=== 标注手册 ===
"""


# ---------------------------------------------------------------------------
# 改动组
# ---------------------------------------------------------------------------

def components(rows: list[dict]) -> list[list[dict]]:
    """共用句子的配对行并成一组（连通分量）。rows 每行要有 old、new（句编号）；返回的组保持行的原始顺序。"""
    parent: dict[tuple, tuple] = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for r in rows:
        a, b = find(("o", r["old"])), find(("n", r["new"]))
        if a != b:
            parent[a] = b
    groups: dict[tuple, list[dict]] = {}
    for r in rows:
        groups.setdefault(find(("o", r["old"])), []).append(r)
    return list(groups.values())


def group_key(rows: list[dict]) -> str:
    return "+".join(str(x) for x in sorted({r["old"] for r in rows})) + ">" + "+".join(
        str(x) for x in sorted({r["new"] for r in rows}))


def comparison_of(conn, period: str = "2026Q3", series: str = "pbc_mpr", against: str = "prev") -> dict:
    row = conn.execute(
        """SELECT c.comparison_id, c.compare_type, c.new_version_id, c.base_version_id, d.period_label, b.period_label
           FROM comparison c JOIN document d ON d.canonical_version_id = c.new_version_id
           JOIN document b ON b.canonical_version_id = c.base_version_id JOIN doc_series ds ON ds.series_id = d.series_id
           WHERE ds.code = %s AND d.period_label = %s AND c.compare_type = %s AND c.aligner = %s
           ORDER BY c.created_at DESC LIMIT 1""", (series, period, against, ALIGNER)).fetchone()
    if not row:
        raise SystemExit(f"没有 {series} {period} 对 {against} 的 {ALIGNER} 对比")
    return dict(zip(("cid", "compare_type", "new_version", "base_version", "period", "base_period"), row))


def _sentences(conn, ids) -> dict[int, dict]:
    rows = conn.execute(
        """SELECT s.sentence_id, s.text, coalesce(b.heading_path, ''), s.block_id, s.ordinal, s.version_id
           FROM sentence s JOIN block b ON b.block_id = s.block_id WHERE s.sentence_id = ANY(%s)""", (list(ids),)).fetchall()
    return {r[0]: dict(zip(("id", "text", "section", "block", "ordinal", "version"), r)) for r in rows}


def _context(conn, version: int, ordinals: list[int], skip: set[int], k: int = 2) -> dict:
    lo, hi = min(ordinals), max(ordinals)
    rows = conn.execute("""SELECT sentence_id, ordinal, text FROM sentence WHERE version_id = %s
                           AND (ordinal BETWEEN %s AND %s OR ordinal BETWEEN %s AND %s) ORDER BY ordinal""",
                        (version, lo - k, lo - 1, hi + 1, hi + k)).fetchall()
    return {"前": [t for sid, o, t in rows if o < lo and sid not in skip],
            "后": [t for sid, o, t in rows if o > hi and sid not in skip]}


def load_groups(conn, cmp: dict, change_ids: list[int] | None = None, weights: bool = True) -> list[dict]:
    """这组对比里含待分类改写的改动组，带上下文。weights=False 时不算章节权重（参照集用，省时间）。"""
    cid = cmp["cid"]
    paired = conn.execute(
        """SELECT change_id, old_sentence_id, new_sentence_id, link, content, char_diff, importance
           FROM sentence_change WHERE comparison_id = %s AND match = 'paired' ORDER BY change_id""", (cid,)).fetchall()
    rows = [dict(zip(("change_id", "old", "new", "link", "content", "char_diff", "importance"), r)) for r in paired]
    comps = [c for c in components(rows) if any(r["content"] is None for r in c)]
    if change_ids:
        want = set(change_ids)
        comps = [c for c in comps if want & {r["change_id"] for r in c}]
    if not comps:
        return []
    ids = {x for c in comps for r in c for x in (r["old"], r["new"])}
    sents = _sentences(conn, ids)
    loose = conn.execute(
        """SELECT sc.match, s.sentence_id, s.block_id, s.text FROM sentence_change sc
           JOIN sentence s ON s.sentence_id = coalesce(sc.new_sentence_id, sc.old_sentence_id)
           WHERE sc.comparison_id = %s AND sc.match IN ('added', 'deleted') ORDER BY s.ordinal""", (cid,)).fetchall()
    sw = {}
    phrases = []
    if weights:
        from analysis.align import load
        with conn.cursor() as cur:
            for v in (cmp["new_version"], cmp["base_version"]):
                sw.update({s.id: section_weights(s) for s in load(cur, v)})
        phrases = [r[0] for r in conn.execute("SELECT text FROM phrase")]
    out = []
    for comp in comps:
        olds = sorted({r["old"] for r in comp}, key=lambda i: sents[i]["ordinal"])
        news = sorted({r["new"] for r in comp}, key=lambda i: sents[i]["ordinal"])
        todo = [r for r in comp if r["content"] is None]
        g = {"key": group_key(todo), "cid": cid, "compare_type": cmp["compare_type"], "period": cmp["period"],
             "base_period": cmp["base_period"],
             "old": [sents[i] for i in olds], "new": [sents[i] for i in news],
             "rows": [{"change_id": r["change_id"], "old": r["old"], "new": r["new"], "link": r["link"],
                       "char_diff": r["char_diff"] or [], "align_importance": r["importance"],
                       "sw": sw.get(r["new"], (None, None))[0], "sw_base": sw.get(r["new"], (None, None))[1],
                       "edit_chars": edit_chars(r["char_diff"]),
                       "touched": phrase_touched(phrases, sents[r["old"]]["text"], sents[r["new"]]["text"])}
                      for r in todo],
             "others": [{"old": r["old"], "new": r["new"],
                         "content": {"data_update": "数据更新", "identical": "原样"}.get(r["content"], r["content"]),
                         "old_text": sents[r["old"]]["text"], "new_text": sents[r["new"]]["text"]}
                        for r in comp if r["content"] is not None]}
        g["ctx_old"] = _context(conn, g["old"][0]["version"], [s["ordinal"] for s in g["old"]], set(olds))
        g["ctx_new"] = _context(conn, g["new"][0]["version"], [s["ordinal"] for s in g["new"]], set(news))
        ob, nb = {s["block"] for s in g["old"]}, {s["block"] for s in g["new"]}
        g["para_added"] = [t for m, sid, b, t in loose if m == "added" and b in nb]
        g["para_deleted"] = [t for m, sid, b, t in loose if m == "deleted" and b in ob]
        out.append(g)
    out.sort(key=lambda g: g["new"][0]["ordinal"])
    return out


def texts(g: dict, side: str) -> list[str]:
    return [s["text"] for s in g[side]]


# ---------------------------------------------------------------------------
# 规则
# ---------------------------------------------------------------------------

_ABBR = re.compile(r"[（(][A-Za-z][A-Za-z0-9\-]*[）)]")              # 括号缩写：（PSL）（MLF）
_NUM_PREFIX = re.compile(r"(?<![一二三四五六七八九十统唯])(?:十[一二三四五六七八九]?|[一二三四五六七八九])是")
_CONNECT = re.compile(r"(?:此外|同时)[，,]")
# 标点和空白（不含小数点、连字符、百分号：数字里的这些要保留）
_PUNCT = re.compile(r"[\s，。；：、！？,;:!?“”‘’\"'（）()《》〈〉【】\[\]—…·]")


def wording_norm(t: str) -> str:
    """去掉规则允许的差异：括号缩写、编号前缀、“此外，”“同时，”、“和”（与顿号互换）、标点。"""
    t = _ABBR.sub("", t)
    t = _NUM_PREFIX.sub("", t)
    t = _CONNECT.sub("", t)
    return _PUNCT.sub("", t.replace("和", "、"))


# 疑似方向反转：(旧方向词, 新方向词) 两个方向都查。高 / 低只认“高于 / 低于”和紧跟数字的“高 / 低”（“较同期限 Shibor 低 2 个基点”）
_FLIP_WORDS = [("上行", "下行"), ("上升", "下降"), ("上涨", "下降"), ("上涨", "下跌"), ("增长", "下降"), ("增加", "减少"),
               ("走阔", "缩窄"), ("走阔", "收窄"), ("扩大", "收窄"), ("扩大", "缩小"), ("扩大", "回落"), ("回升", "回落"),
               ("多增", "少增"), ("多减", "少减"), ("多增", "多减"), ("少增", "少减"), ("偏高", "偏低"), ("走高", "走低"),
               ("升值", "贬值"), ("加息", "降息"), ("维持", "上调"), ("维持", "下调"), ("上调", "下调"), ("投放", "回笼"),
               ("流入", "流出"), ("净买入", "净卖出"), ("高", "低")]
_HIGH_LOW = {"高": re.compile(r"(?<![提升抬])高(?=于|\d)"), "低": re.compile(r"(?<![降压])低(?=于|\d)")}


def _count(word: str, text: str) -> int:
    return len(_HIGH_LOW[word].findall(text)) if word in _HIGH_LOW else text.count(word)


def flip_hints(old: str, new: str) -> list[tuple[str, str]]:
    """删掉一个方向词、加上它的反义词（或旧句有、新句里反义词变多）：返回 [(旧方向, 新方向)]。"""
    out = []
    for a, b in _FLIP_WORDS:
        for x, y in ((a, b), (b, a)):
            ox, nx, oy, ny = _count(x, old), _count(x, new), _count(y, old), _count(y, new)
            # x 变少、新句里有 y，或 y 变多、旧句里有 x。宁可多提示：指标对不对得上由模型确认
            if ((ox > nx and ny > 0) or (ny > oy and ox > 0)) and (x, y) not in out:
                out.append((x, y))
    return out


def force_table(text: str | None = None) -> list[dict]:
    """从手册第五节读力度词约定表：每行展开成若干 (删去的词, 加上的词)。"""
    text = GUIDE.read_text(encoding="utf-8") if text is None else text
    sec = text.split("## 五、力度词约定表", 1)[1].split("\n## ", 1)[0]
    out = []
    for line in sec.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 5 or not cells[0] or cells[0] in ("替换",) or set(cells[0]) <= set("-: "):
            continue
        label = cells[1][:2]
        aspects = [] if cells[2] in ("—", "-", "") else [cells[2]]
        direction = "看不出" if cells[3].startswith(("随措施", "看不出")) else ""
        for alt in cells[0].split(" / "):
            alt = re.sub(r"（[^）]*）", "", alt).strip()
            arrow = "↔" if "↔" in alt else "→"
            a, b = [w.strip().replace("∅", "") for w in alt.split(arrow)]
            for x, y in ((a, b), (b, a)) if arrow == "↔" else ((a, b),):
                out.append({"del": x, "ins": y, "label": label, "aspects": aspects, "direction": direction,
                            "entry": cells[0], "example": cells[4]})
    return out


def single_swap(old: str, new: str, a: str, b: str) -> bool:
    """old 里恰好把一处 a 换成 b（a 或 b 可以为空：单独删去或加上）就等于 new。"""
    if a:
        k = old.find(a)
        while k >= 0:
            if old[:k] + b + old[k + len(a):] == new:
                return True
            k = old.find(a, k + 1)
        return False
    k = new.find(b)
    while k >= 0:
        if new[:k] + new[k + len(b):] == old:
            return True
        k = new.find(b, k + 1)
    return False


_POLICY_SEC = re.compile(r"下一阶段|政策思路|政策取向")
_NUM = re.compile(r"\d")


def guess_kind(section: str, text: str) -> str:
    """按章节粗判句子类型（规则和统计用；模型自己判断）。"""
    part = section.split(" > ")[0]
    if _POLICY_SEC.search(section):
        return "政策表述"
    if "展望" in section:
        return "形势判断"
    if "内容摘要" in part:
        return "政策表述"
    if "货币政策操作" in part:
        return "已做事项"
    if _NUM.search(text):
        return "数据叙述"
    if "宏观经济" in part:
        return "形势判断"
    return "已做事项"


def _first_change(g: dict) -> str:
    for r in g["rows"]:
        for op in r["char_diff"]:
            if op["op"] != "eq" and op["text"].strip():
                return op["text"]
    return g["new"][0]["text"][:20]


def rule_label(g: dict, table: list[dict]) -> tuple[dict | None, list[tuple[str, str]]]:
    """返回 (规则标签或 None, 疑似方向反转提示)。"""
    old, new = "".join(texts(g, "old")), "".join(texts(g, "new"))
    hints = flip_hints(old, new)
    kind = guess_kind(g["new"][0]["section"], g["new"][0]["text"])
    base = {"句子类型": kind, "改在哪": [], "方向": "看不出", "主题": [], "方向反转": [], "置信度": "高"}
    if hints:
        return None, hints
    if wording_norm(old) == wording_norm(new):
        multi = len(g["old"]) > 1 or len(g["new"]) > 1
        return {**base, "性质": "结构" if multi else "措辞", "证据": [_first_change(g)],
                "理由": ("拆分或合并，" if multi else "") + "差异只涉及标点、连接词、编号或括号缩写", "规则": "wording"}, hints
    if len(g["rows"]) != 1 or g["rows"][0]["touched"]:
        return None, hints
    o, n = g["old"][0]["text"], g["new"][0]["text"]
    hits = [e for e in table if single_swap(o, n, e["del"], e["ins"])]
    hits.sort(key=lambda e: -len(e["del"] + e["ins"]))
    for e in hits:
        if e["label"] == "实质" and kind not in ("政策表述", "已做事项"):
            return None, hints
        if "适度宽松" in e["del"] + e["ins"] or (e["entry"].startswith("合理") and o.count("适度宽松") != n.count("适度宽松")):
            return None, hints
        ev = e["del"] if e["del"] else e["ins"]
        swap = f"{e['del'] or '∅'} → {e['ins'] or '∅'}"
        return {**base, "性质": e["label"], "改在哪": e["aspects"], "方向": e["direction"] or "看不出",
                "证据": [ev], "理由": f"只有一处改动“{swap}”，按力度词约定表判{e['label']}"
                + ("，方向要看所修饰的措施" if e["direction"] == "看不出" and e["label"] == "实质" else ""),
                "规则": f"force:{swap}"}, hints
    return None, hints


def rules_sha(table_text: str) -> str:
    """规则的指纹：版本号 + 各正则 + 方向词表 + 力度词约定表 + 判断函数源码。规则改了就是新的 run。"""
    src = RULES_VERSION + "".join(r.pattern for r in (_ABBR, _NUM_PREFIX, _CONNECT, _PUNCT, _POLICY_SEC, *_HIGH_LOW.values()))
    src += json.dumps(_FLIP_WORDS, ensure_ascii=False) + table_text
    src += "".join(inspect.getsource(f) for f in (wording_norm, flip_hints, single_swap, guess_kind, rule_label))
    return hashlib.sha256(src.encode()).hexdigest()


def _table_text() -> str:
    return GUIDE.read_text(encoding="utf-8").split("## 五、力度词约定表", 1)[1].split("\n## ", 1)[0]


# ---------------------------------------------------------------------------
# 模型标注
# ---------------------------------------------------------------------------

def prompt_item(i: int, g: dict, hints: list[tuple[str, str]] | None = None) -> dict:
    multi = len(g["rows"]) > 1
    item = {"id": i, "报告期": f"{g['period']}（上期 {g['base_period']}）",
            "旧句": [{"编号": s["id"], "章节": s["section"].replace(" > ", " › "), "原文": s["text"]} for s in g["old"]],
            "新句": [{"编号": s["id"], "章节": s["section"].replace(" > ", " › "), "原文": s["text"]} for s in g["new"]],
            "字级差异": [({"旧句": r["old"], "新句": r["new"]} if multi else {})
                     | {"差异": render(r["char_diff"], False)} for r in g["rows"]],
            "旧句上下文": g["ctx_old"], "新句上下文": g["ctx_new"]}
    if multi:
        item["拆分合并"] = "共用句子的几对配对并成一组，合起来判断"
    if g["para_added"]:
        item["同段本期新增的句子"] = g["para_added"][:6]
    if g["para_deleted"]:
        item["同段上期删除的句子"] = g["para_deleted"][:6]
    if g["others"]:
        item["组内其他配对（不用标）"] = [f"{x['content']}：旧句 {x['old']} → 新句 {x['new']}：{x['new_text'][:120]}"
                                   for x in g["others"]]
    if hints:
        item["规则提示"] = "疑似方向反转：" + "；".join(f"{a} → {b}" for a, b in hints) + "。请确认是不是同一指标，是才填方向反转"
    return item


def _as_list(v) -> list:
    if v is None or v == "":
        return []
    return v if isinstance(v, list) else [v]


def coerce(o: dict) -> dict:
    """把模型输出整理成统一格式（单值写成列表等）；不合规的值原样保留，交给 valid 判断。"""
    out = {k: o.get(k) for k in FIELDS}
    for k in ("改在哪", "主题", "证据", "方向反转"):
        out[k] = _as_list(out[k])
    out["证据"] = [str(x).strip().strip("“”\"'「」") for x in out["证据"]]
    out["方向"] = out["方向"] or "看不出"
    return out


def valid(o: dict) -> bool:
    return (o["性质"] in LABELS and o["句子类型"] in KINDS and set(o["改在哪"]) <= set(ASPECTS)
            and (o["性质"] != "实质" or o["改在哪"]) and o["方向"] in DIRECTIONS and set(o["主题"]) <= set(TOPICS)
            and o["置信度"] in CONFIDENCE and isinstance(o["理由"], str) and o["证据"]
            and all(isinstance(x, dict) and {"指标", "旧方向", "新方向"} <= set(x) for x in o["方向反转"]))


def evidence_ok(o: dict, g: dict) -> bool:
    """证据片段都是旧句或新句的子串（不允许省略号拼接）。"""
    pool = texts(g, "old") + texts(g, "new")
    return bool(o["证据"]) and all(x and "……" not in x and "..." not in x and any(x in t for t in pool)
                                  for x in o["证据"])


def _post(session, cfg, system: str, user: str) -> dict:
    body = {"model": cfg["model"], "temperature": 0, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    r = session.post(f"{cfg['base']}/chat/completions", json=body, timeout=240)
    if r.status_code in (400, 401, 402, 403):
        raise SystemExit(f"DeepSeek 拒绝请求 HTTP {r.status_code}：{r.text[:200]}")
    if r.status_code != 200:
        raise ValueError(f"HTTP {r.status_code}：{r.text[:200]}")
    return json.loads(r.json()["choices"][0]["message"]["content"])


def call(session, cfg, system: str, items: list[dict], note: str = "", attempts: int = 5) -> dict[int, dict]:
    """一次请求标一批组；取值不合规的重试。返回 id → 整理后的输出（证据另行核对）。"""
    user = "请标注以下各组：\n" + "\n".join(json.dumps(x, ensure_ascii=False) for x in items) + (f"\n\n{note}" if note else "")
    delay, err = 2.0, ""
    for _ in range(attempts):
        try:
            out = _post(session, cfg, system, user)["labels"]
            got = {int(o["id"]): coerce(o) for o in out if isinstance(o, dict) and "id" in o}
            bad = [x["id"] for x in items if x["id"] not in got or not valid(got[x["id"]])]
            if not bad:
                return {x["id"]: got[x["id"]] for x in items}
            err = f"返回不完整或取值不合规：{bad[:5]}"
        except (requests.RequestException, ValueError, KeyError, TypeError) as e:
            err = f"{type(e).__name__}: {e}"
        time.sleep(delay)
        delay = min(delay * 2, 60)
    raise RuntimeError(f"重试 {attempts} 次仍失败：{err}")


def label_batch(session, cfg, system: str, batch: list[tuple[int, dict, list]]) -> dict[int, dict]:
    """标一批（≤ BATCH 组），核对证据：不是原句子串的组单独重标一次，仍不合格的改判“不确定”。"""
    items = {i: prompt_item(i, g, h) for i, g, h in batch}
    groups = {i: g for i, g, _ in batch}
    out = call(session, cfg, system, list(items.values()))
    bad = [i for i in out if not evidence_ok(out[i], groups[i])]
    if bad:
        note = ("上次这些组的“证据”不是原句的子串：" + "；".join(f"组 {i}：{out[i]['证据']}" for i in bad)
                + "。请重新标注这些组，证据必须一字不差地从旧句或新句里摘出，不加省略号。")
        again = call(session, cfg, system, [items[i] for i in bad], note)
        for i in bad:
            o = again[i]
            if not evidence_ok(o, groups[i]):
                pool = texts(groups[i], "old") + texts(groups[i], "new")
                keep = [x for x in o["证据"] if x and any(x in t for t in pool)]
                o = {**o, "性质": "不确定", "置信度": "低", "证据": keep or [_first_change(groups[i])],
                     "理由": f"{o['理由']}（证据两次都不是原句子串，改判不确定；原判{o['性质']}）"}
                o["证据核对"] = "未通过"
            else:
                o["证据核对"] = "重标后通过"
            out[i] = o
    return out


# ---------------------------------------------------------------------------
# 重要性、写入、读出
# ---------------------------------------------------------------------------

def section_weights(s) -> tuple[float, float]:
    """(章节权重, 不含数字密度系数的章节权重)。章节权重同 align_v6（analysis.align.section_weight）。"""
    full = section_weight(s)
    nums = s.slots.n_values if s.slots else 0
    return full, full / {0: 1.0, 1: 0.85, 2: 0.6}.get(nums, 0.4)


def edit_chars(char_diff) -> int:
    """改动的字数（删去的 + 加上的），同分排序用：改得少的在前。"""
    return sum(len(op["text"]) for op in char_diff or [] if op["op"] != "eq")


def importance(o: dict, sw: float | None, touched: bool = False, sw_base: float | None = None) -> float:
    """见模块说明第 4 条。sw：章节权重；sw_base：不含数字密度系数的章节权重（缺省同 sw）。"""
    sw = 0.35 if sw is None else sw
    sw_base = sw if sw_base is None else sw_base
    w = sw if o.get("句子类型") == "数据叙述" else sw_base
    lab = o["性质"]
    conf = CONF_W.get(o.get("置信度"), 1.0)
    if lab in ("措辞", "结构"):
        base = 0.0
    elif lab == "换了一件事":
        base = W_ADDED * sw * (1.5 if touched else 1.0)
    elif lab == "不确定":
        base, conf = W_UNCERTAIN * w, 1.0
    else:
        base = max((ASPECT_W.get(a, 0.5) for a in o["改在哪"]), default=0.5) * w
    if o.get("方向反转"):
        base = max(base, W_FLIP * sw)
    return round(min(base * conf, 1.0), 4)


def reweight(conn, cmp: dict) -> int:
    """按现在的权重重算这组对比里已存标签的重要性（各个 run 都算），不重新标注。返回更新的行数。"""
    rows = {(r["old"], r["new"]): r for g in load_groups(conn, cmp) for r in g["rows"]}
    got = conn.execute(
        """SELECT rl.run_id, rl.old_sentence_id, rl.new_sentence_id, rl.output FROM rewrite_label rl
           JOIN annotation_run ar ON ar.run_id = rl.run_id AND ar.task = %s
           WHERE (rl.old_sentence_id, rl.new_sentence_id) IN
                 (SELECT old_sentence_id, new_sentence_id FROM sentence_change WHERE comparison_id = %s)""",
        (TASK, cmp["cid"])).fetchall()
    upd = []
    for run_id, o_id, n_id, o in got:
        r = rows.get((o_id, n_id))
        if r and "性质" in o:
            v = importance(o, r["sw"], r["touched"], r["sw_base"])
            if v != o.get("importance"):
                upd.append((Jsonb({**o, "importance": v}), run_id, o_id, n_id))
    with conn.transaction():
        conn.cursor().executemany("""UPDATE rewrite_label SET output = %s
                                     WHERE run_id = %s AND old_sentence_id = %s AND new_sentence_id = %s""", upd)
    return len(upd)


def _run(conn, role: str, annotator: str, sha: str, params: dict) -> int:
    row = conn.execute("""SELECT run_id FROM annotation_run WHERE task = %s AND annotator = %s AND prompt_sha256 = %s
                          AND params->>'role' = %s ORDER BY run_id DESC LIMIT 1""", (TASK, annotator, sha, role)).fetchone()
    if row:
        return row[0]
    return conn.execute("""INSERT INTO annotation_run (task, annotator, prompt_sha256, params) VALUES (%s, %s, %s, %s)
                           RETURNING run_id""", (TASK, annotator, sha, Jsonb({**params, "role": role}))).fetchone()[0]


def write_group(conn, run_id: int, g: dict, o: dict, extra: dict | None = None) -> None:
    """一组的标签写到组内每一行（句对）；重要性按各行自己的章节权重算。"""
    conn.cursor().executemany(
        """INSERT INTO rewrite_label (run_id, old_sentence_id, new_sentence_id, change_id, compare_type, group_key, label, output)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (run_id, old_sentence_id, new_sentence_id) DO UPDATE SET change_id = EXCLUDED.change_id,
             group_key = EXCLUDED.group_key, label = EXCLUDED.label, output = EXCLUDED.output, created_at = now()""",
        [(run_id, r["old"], r["new"], r["change_id"], g["compare_type"], g["key"], LABELS[o["性质"]],
          Jsonb({**o, **(extra or {}), "importance": importance(o, r["sw"], r["touched"], r["sw_base"])}))
         for r in g["rows"]])


def labels(conn, cid: int, use_merge: bool = True) -> dict[tuple[int, int], dict]:
    """(旧句, 新句) → 标签。按句对接回这组对比的配对行（不看 change_id）。
    优先级：合并结果（双标一致 / 裁决；只认基于最新模型 run 的）> 规则 > 模型；同一角色取最新的 run。"""
    rows = conn.execute(
        """SELECT rl.old_sentence_id, rl.new_sentence_id, rl.label, rl.output, ar.run_id, ar.annotator, ar.params->>'role'
           FROM comparison c JOIN sentence_change sc ON sc.comparison_id = c.comparison_id AND sc.match = 'paired'
           JOIN rewrite_label rl ON rl.old_sentence_id = sc.old_sentence_id AND rl.new_sentence_id = sc.new_sentence_id
                                AND rl.compare_type = c.compare_type
           JOIN annotation_run ar ON ar.run_id = rl.run_id AND ar.task = %s
           WHERE c.comparison_id = %s""", (TASK, cid)).fetchall()
    latest: dict[str, int] = {}
    for *_, run_id, _ann, role in rows:
        latest[role] = max(latest.get(role, 0), run_id)
    out: dict[tuple[int, int], dict] = {}
    for role, source in (("model", None), ("rules", "rules"), ("merge", None)):     # 后写的覆盖先写的
        if role not in latest or (role == "merge" and not use_merge):
            continue
        for o_id, n_id, lab, o, run_id, ann, _r in rows:
            if run_id != latest[role] or _r != role:
                continue
            if role == "merge" and o.get("model_run") != latest.get("model"):
                continue                                         # 模型重标过，合并结果过期
            src = source or (o.get("来源") if role == "merge" else ("deepseek" if ann.startswith("deepseek") else ann))
            out[(o_id, n_id)] = {**o, "label": lab, "性质": NAMES[lab], "来源": src, "run_id": run_id}
    return out


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------

def _core(t: str) -> str:
    return "".join(ch for ch in t if ch.isalnum())


def summary_duplicates(groups: list[dict]) -> list[tuple[dict, dict]]:
    """内容摘要和正文里重复的同一条改动：两边旧句、新句的字面相似度都 ≥ 90。"""
    from rapidfuzz import fuzz
    summ = [g for g in groups if g["new"][0]["section"].startswith("内容摘要")]
    body = [g for g in groups if not g["new"][0]["section"].startswith("内容摘要")]
    out = []
    for a in summ:
        ao, an = _core("".join(texts(a, "old"))), _core("".join(texts(a, "new")))
        for b in body:
            if fuzz.ratio(ao, _core("".join(texts(b, "old")))) >= 90 and fuzz.ratio(an, _core("".join(texts(b, "new")))) >= 90:
                out.append((a, b))
    return out


def report(conn, cmp: dict) -> None:
    groups = load_groups(conn, cmp)
    lab = labels(conn, cmp["cid"])
    rows = [(g, r) for g in groups for r in g["rows"]]
    got = [(g, r, lab.get((r["old"], r["new"]))) for g, r in rows]
    have = [x for x in got if x[2]]
    print(f"{cmp['period']} 对 {cmp['base_period']}（{cmp['compare_type']}，对比 {cmp['cid']}）：待分类改写 {len(rows)} 行，"
          f"{len(groups)} 组；已有标签 {len(have)} 行")
    if not have:
        return
    print("  按性质（行）：", dict(Counter(x[2]["性质"] for x in have)))
    print("  按性质（组）：", dict(Counter(lab[(g["rows"][0]["old"], g["rows"][0]["new"])]["性质"]
                                       for g in groups if (g["rows"][0]["old"], g["rows"][0]["new"]) in lab)))
    print("  按来源（行）：", dict(Counter(x[2]["来源"] for x in have)))
    split = [g for g in groups if len({json.dumps({k: lab.get((r["old"], r["new"]), {}).get(k) for k in ("性质", "改在哪", "方向")},
                                                  ensure_ascii=False) for r in g["rows"]}) > 1]
    print(f"  同组各行标签不一致：{len(split)} 组")
    ev = [x for x in have if not all(any(e in t for t in texts(x[0], "old") + texts(x[0], "new")) for e in x[2]["证据"])]
    print(f"  证据是原句子串：{len(have) - len(ev)} / {len(have)} 行")
    dup = summary_duplicates(groups)
    key = lambda g: lab.get((g["rows"][0]["old"], g["rows"][0]["new"]), {})          # noqa: E731
    bad = [(a, b) for a, b in dup if (key(a).get("性质"), sorted(key(a).get("改在哪", [])), key(a).get("方向"))
           != (key(b).get("性质"), sorted(key(b).get("改在哪", [])), key(b).get("方向"))]
    print(f"  内容摘要与正文重复的句对：{len(dup)} 对，标签（性质 / 改在哪 / 方向）不一致 {len(bad)} 对")
    for a, b in bad:
        print(f"    摘要 {a['key']}：{key(a).get('性质')} {key(a).get('改在哪')} {key(a).get('方向')}"
              f" ｜ 正文 {b['key']}：{key(b).get('性质')} {key(b).get('改在哪')} {key(b).get('方向')}")
    # 以后铺历史时，这类句子能不能只靠规则：有数值、在第一 / 三 / 四部分、没有方向词互换
    cls = [x for x in have if _NUM.search(x[0]["new"][0]["text"] + x[0]["old"][0]["text"])
           and re.match(r"第[一三四]部分", x[0]["new"][0]["section"])
           and not flip_hints("".join(texts(x[0], "old")), "".join(texts(x[0], "new")))]
    print(f"  有数值、在第一 / 三 / 四部分、没有方向词互换：{len(cls)} 行，判为 {dict(Counter(x[2]['性质'] for x in cls))}")
    ranked = sorted(have, key=lambda x: (-x[2]["importance"], x[1]["edit_chars"], x[0]["new"][0]["ordinal"]))
    print("  重排后前 20：")
    for k, (g, r, o) in enumerate(ranked[:20], 1):
        print(f"   {k:>2}. {o['importance']:.2f} 新{r['new']}（旧{r['old']}）{o['性质']}{'·' + '、'.join(o['改在哪']) if o['改在哪'] else ''}"
              f" {o['方向']} ［{o['来源']}］ {o['理由'][:50]}")


# ---------------------------------------------------------------------------
# 参照集
# ---------------------------------------------------------------------------

REF_MAP = {"措辞": "rewording", "结构": "rewording", "实质": "substantive"}


def reference_groups(conn) -> tuple[list[tuple[dict, dict]], int]:
    """金标准里 subtype 为 rewording / substantive、在 align_v6 里仍是“配对且待分类”的句对 → (金标准行, 所在的组)。"""
    from eval.align_gold import resolve_gold
    with conn.cursor() as cur:
        gold, _ = resolve_gold(cur)
    gold = [x for x in gold if x["subtype"] in ("rewording", "substantive")]
    out, cache = [], {}
    for x in gold:
        try:
            cmp = comparison_of(conn, x["new_period"], "pbc_mpr", "prev")
        except SystemExit:
            continue
        if cmp["base_period"] != x["base_period"]:
            continue
        if cmp["cid"] not in cache:
            cache[cmp["cid"]] = load_groups(conn, cmp, weights=False)
        g = next((g for g in cache[cmp["cid"]] for r in g["rows"]
                  if (r["old"], r["new"]) == (x["old_sentence_id"], x["new_sentence_id"])), None)
        if g:
            out.append((x, g))
    return out, len(gold)


# ---------------------------------------------------------------------------
# 命令行
# ---------------------------------------------------------------------------

def _cfg() -> dict:
    return {"base": os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/"),
            "model": os.environ.get("DEEPSEEK_MODEL", "deepseek-flash")}


def _session() -> requests.Session:
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        raise SystemExit("没有找到 DEEPSEEK_API_KEY：请在 .env 里填写")
    s = requests.Session()
    s.headers.update({"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    return s


def run_model(session, cfg, system: str, todo: list[tuple[int, dict, list]], workers: int, on_done) -> None:
    batches = [todo[i:i + BATCH] for i in range(0, len(todo), BATCH)]
    lock = threading.Lock()
    n = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(label_batch, session, cfg, system, b): b for b in batches}
        for f in as_completed(futs):
            out = f.result()
            with lock:
                for i, g, h in futs[f]:
                    on_done(g, out[i], h)
                n += len(out)
                print(f"  {n}/{len(todo)}", flush=True)


def main(argv: list[str] | None = None) -> int:
    from embedding.client import load_dotenv
    ap = argparse.ArgumentParser(description="待分类改写的分类（规则 + DeepSeek）")
    ap.add_argument("--period", default="2026Q3")
    ap.add_argument("--series", default="pbc_mpr")
    ap.add_argument("--against", default="prev", choices=("prev", "yoy"))
    ap.add_argument("--change-ids", help="只让模型标这些 change_id 所在的组（逗号分隔，不经规则）")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--export", help="把各组（不含标签）导出成 JSONL")
    ap.add_argument("--reference", action="store_true", help="参照集：金标准里的措辞 / 实质句对")
    ap.add_argument("--reweight", action="store_true", help="按现在的权重重算已存标签的重要性，不重新标注")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args(argv)
    load_dotenv()
    cfg = _cfg()
    guide = GUIDE.read_text(encoding="utf-8")
    sha = hashlib.sha256((SYSTEM + guide).encode()).hexdigest()
    table = force_table(guide)
    with psycopg.connect(dbname=os.environ.get("PGDATABASE", "policydb"), autocommit=True) as conn:
        if args.reference:
            return reference(conn, cfg, sha, table, args.workers)
        cmp = comparison_of(conn, args.period, args.series, args.against)
        if args.report:
            report(conn, cmp)
            return 0
        if args.reweight:
            print(f"重算重要性：更新 {reweight(conn, cmp)} 行")
            report(conn, cmp)
            return 0
        ids = [int(i) for i in args.change_ids.split(",")] if args.change_ids else None
        groups = load_groups(conn, cmp, ids)
        if args.export:
            with open(args.export, "w", encoding="utf-8") as f:
                for i, g in enumerate(groups):
                    f.write(json.dumps({"group_key": g["key"], "change_ids": [r["change_id"] for r in g["rows"]],
                                        **prompt_item(i, g, rule_label(g, table)[1])}, ensure_ascii=False) + "\n")
            print(f"导出 {len(groups)} 组 → {args.export}")
            return 0
        decided = [(g, *rule_label(g, table)) for g in groups]
        if args.dry_run:
            rest = [(g, h) for g, o, h in decided if o is None]
            print(f"{cmp['period']} 对 {cmp['base_period']}：待分类改写 {sum(len(g['rows']) for g in groups)} 行，{len(groups)} 组")
            print(f"  规则直接判 {len(groups) - len(rest)} 组："
                  f"{dict(Counter(o['性质'] + ('·' + o['规则'] if o['规则'] != 'wording' else '') for g, o, h in decided if o))}")
            print(f"  交给模型 {len(rest)} 组（约 {-(-len(rest) // BATCH)} 次请求），其中带疑似方向反转提示 {sum(bool(h) for _, h in rest)} 组")
            return 0
        if ids is None:
            rule_run = _run(conn, "rules", RULES_VERSION, rules_sha(_table_text()),
                            {"source": "analysis/rewrite_class.py rule_label", "guideline": GUIDE.name})
            with conn.transaction():
                conn.execute("""DELETE FROM rewrite_label WHERE run_id = %s AND (old_sentence_id, new_sentence_id) IN
                                (SELECT old_sentence_id, new_sentence_id FROM sentence_change WHERE comparison_id = %s)""",
                             (rule_run, cmp["cid"]))
                for g, o, h in decided:
                    if o:
                        write_group(conn, rule_run, g, o)
            todo_groups = [(g, h) for g, o, h in decided if o is None]
            print(f"规则 run {rule_run}：直接判 {len(groups) - len(todo_groups)} 组；交给模型 {len(todo_groups)} 组", flush=True)
        else:
            todo_groups = [(g, h) for g, o, h in decided]
        session = _session()
        run_id = _run(conn, "model", cfg["model"], sha, {"base_url": cfg["base"], "temperature": 0, "batch": BATCH,
                                                          "guideline": GUIDE.name})
        done = {r[0] for r in conn.execute("SELECT DISTINCT group_key FROM rewrite_label WHERE run_id = %s", (run_id,))}
        todo = [(i, g, h) for i, (g, h) in enumerate(todo_groups) if g["key"] not in done or ids]
        print(f"模型 run {run_id}（{cfg['model']}）：待标 {len(todo)} 组，已标 {len(todo_groups) - len(todo)} 组", flush=True)

        def save(g, o, h):
            with conn.transaction():
                write_group(conn, run_id, g, o, {"规则提示": [f"{a} → {b}" for a, b in h]} if h else None)

        run_model(session, cfg, SYSTEM + guide, todo, args.workers, save)
        report(conn, cmp)
    return 0


def reference(conn, cfg: dict, sha: str, table: list[dict], workers: int) -> int:
    """参照集跑一遍分类器（规则 + 模型），结果写 eval/rewrite_reference.jsonl，不写库；报告“性质”的一致率。"""
    pairs, total = reference_groups(conn)
    print(f"金标准里措辞 / 实质句对 {total} 对，在 align_v6 里仍是配对且待分类的 {len(pairs)} 对", flush=True)
    results: dict[int, dict] = {}
    todo = []
    for i, (x, g) in enumerate(pairs):
        o, h = rule_label(g, table)
        if o:
            results[i] = {**o, "来源": "rules"}
        else:
            todo.append((i, g, h))
    session = _session()

    def save(g, o, h):
        i = next(i for i, gg, _ in todo if gg is g)
        results[i] = {**o, "来源": cfg["model"]}

    run_model(session, cfg, SYSTEM + GUIDE.read_text(encoding="utf-8"), todo, workers, save)
    path = REPO / "eval" / "rewrite_reference.jsonl"
    agree = Counter()
    with open(path, "w", encoding="utf-8") as f:
        for i, (x, g) in enumerate(pairs):
            o = results[i]
            mapped = REF_MAP.get(o["性质"], "other")
            agree[(x["subtype"], o["性质"])] += 1
            f.write(json.dumps({"id": x["id"], "new_period": x["new_period"], "group_key": g["key"],
                                "gold": x["subtype"], "pred": o["性质"], "mapped": mapped, "agree": mapped == x["subtype"],
                                **{k: o.get(k) for k in FIELDS}, "来源": o["来源"]}, ensure_ascii=False) + "\n")
    n = len(pairs)
    ok = sum(v for (gold, pred), v in agree.items() if REF_MAP.get(pred) == gold)
    sure = sum(v for (gold, pred), v in agree.items() if pred in REF_MAP)
    print(f"“性质”一致率：{ok}/{n} = {ok / max(n, 1):.1%}（不计判为换了一件事 / 不确定的 {n - sure} 对：{ok}/{sure} = {ok / max(sure, 1):.1%}）")
    for gold in ("rewording", "substantive"):
        print(f"  金标准 {gold}：", {pred: v for (g_, pred), v in sorted(agree.items()) if g_ == gold})
    print(f"结果：{path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
