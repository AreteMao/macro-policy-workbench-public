"""改写的规则提示（rewrite_hints）：给 compare 的“改写（待分类）”附上线索，不下结论，也不存储。

对象：align_v6 配对上、内容既非原样也非数据更新的句对（sentence_change.match = 'paired' AND content IS NULL）。
库里没有改写标签：回答问题的 Agent 读到改写时，按 policy-rag 的手册（.agents/skills/policy-rag/rewrite_guideline.md）现场判断。

三种提示：
  wording  可能只是措辞：差异只涉及标点、“和 ↔ 、”、编号前缀（一是……十是）、“此外，”“同时，”、括号缩写；
           拆分、合并时把同组的旧句、新句各自连起来比。
  force    力度词约定表：只有一处改动，正好是手册第七节约定表里的一对，提示约定的判法，
           如“适时 → 继续：约定为实质·条件时机”。约定里判为实质的，针对政策表述和已做事项。
  flip     疑似方向反转：删掉一个方向词、加上它的反义词（或旧句有、新句里反义词变多），如“下降 → 上涨”。
           指标对不对得上要读原句确认。
分组：同一组对比里共用一个句子的配对并成一组（连通分量，拆分、合并因此成组），组内各行共用提示；
compare 用 group 标出同组的行。提示现场算，任何系列、期次、相邻期或同比都一样。

用法（终端看某期的提示）：
  .venv/bin/python -m analysis.rewrite_hints 2026Q3
  .venv/bin/python -m analysis.rewrite_hints 2026Q3 --against yoy
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from functools import lru_cache
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
GUIDE = REPO / ".agents" / "skills" / "policy-rag" / "rewrite_guideline.md"
NOTE = "规则提示，不是结论：读新旧两句全文，按 rewrite_guideline.md 判断"


# ---------------------------------------------------------------------------
# 分组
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
    """组的编号：旧句号 > 新句号，如 734+735>150。"""
    return "+".join(str(x) for x in sorted({r["old"] for r in rows})) + ">" + "+".join(
        str(x) for x in sorted({r["new"] for r in rows}))


# ---------------------------------------------------------------------------
# 三种提示
# ---------------------------------------------------------------------------

_ABBR = re.compile(r"[（(][A-Za-z][A-Za-z0-9\-]*[）)]")              # 括号缩写：（PSL）（MLF）
_NUM_PREFIX = re.compile(r"(?<![一二三四五六七八九十统唯])(?:十[一二三四五六七八九]?|[一二三四五六七八九])是")
_CONNECT = re.compile(r"(?:此外|同时)[，,]")
# 标点和空白（不含小数点、连字符、百分号：数字里的这些要保留）
_PUNCT = re.compile(r"[\s，。；：、！？,;:!?“”‘’\"'（）()《》〈〉【】\[\]—…·]")


def wording_norm(t: str) -> str:
    """去掉“可能只是措辞”允许的差异：括号缩写、编号前缀、“此外，”“同时，”、“和”（与顿号互换）、标点。"""
    t = _ABBR.sub("", t)
    t = _NUM_PREFIX.sub("", t)
    t = _CONNECT.sub("", t)
    return _PUNCT.sub("", t.replace("和", "、"))


# 方向词对，两个方向都查。高 / 低只认“高于 / 低于”和紧跟数字的“高 / 低”（“较同期限 Shibor 低 2 个基点”）
_FLIP_WORDS = [("上行", "下行"), ("上升", "下降"), ("上涨", "下降"), ("上涨", "下跌"), ("增长", "下降"), ("增加", "减少"),
               ("走阔", "缩窄"), ("走阔", "收窄"), ("扩大", "收窄"), ("扩大", "缩小"), ("扩大", "回落"), ("回升", "回落"),
               ("多增", "少增"), ("多减", "少减"), ("多增", "多减"), ("少增", "少减"), ("偏高", "偏低"), ("走高", "走低"),
               ("升值", "贬值"), ("加息", "降息"), ("维持", "上调"), ("维持", "下调"), ("上调", "下调"), ("投放", "回笼"),
               ("流入", "流出"), ("净买入", "净卖出"), ("高", "低")]
_HIGH_LOW = {"高": re.compile(r"(?<![提升抬])高(?=于|\d)"), "低": re.compile(r"(?<![降压])低(?=于|\d)")}


def _count(word: str, text: str) -> int:
    return len(_HIGH_LOW[word].findall(text)) if word in _HIGH_LOW else text.count(word)


def flip_hints(old: str, new: str) -> list[tuple[str, str]]:
    """疑似方向反转：[(旧方向, 新方向)]。x 变少、新句里有 y，或 y 变多、旧句里有 x。宁可多提示。"""
    out = []
    for a, b in _FLIP_WORDS:
        for x, y in ((a, b), (b, a)):
            ox, nx, oy, ny = _count(x, old), _count(x, new), _count(y, old), _count(y, new)
            if ((ox > nx and ny > 0) or (ny > oy and ox > 0)) and (x, y) not in out:
                out.append((x, y))
    return out


def force_table(text: str | None = None) -> list[dict]:
    """从手册第七节读力度词约定表：每行展开成若干 (删去的词, 加上的词)。"""
    if text is None:
        return _default_table()
    sec = text.split("## 七、力度词约定表", 1)[1].split("\n## ", 1)[0]
    out = []
    for line in sec.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 5 or not cells[0] or cells[0] == "替换" or set(cells[0]) <= set("-: "):
            continue
        label = cells[1][:2]
        aspects = [] if cells[2] in ("—", "-", "") else [cells[2]]
        direction = "随所修饰的措施" if cells[3].startswith("随措施") else ("看不出" if cells[3].startswith("看不出") else "")
        for alt in cells[0].split(" / "):
            alt = re.sub(r"（[^）]*）", "", alt).strip()
            arrow = "↔" if "↔" in alt else "→"
            a, b = [w.strip().replace("∅", "") for w in alt.split(arrow)]
            for x, y in ((a, b), (b, a)) if arrow == "↔" else ((a, b),):
                out.append({"del": x, "ins": y, "label": label, "aspects": aspects, "direction": direction,
                            "basis": cells[4]})
    return out


@lru_cache(maxsize=1)
def _default_table() -> list[dict]:
    return force_table(GUIDE.read_text(encoding="utf-8"))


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


def looks_like_policy(section: str) -> bool:
    """政策表述或已做事项（力度词约定表里判为实质的几行针对这两类）：内容摘要、下一阶段、货币政策操作。"""
    part = section.split(" > ")[0]
    return bool(_POLICY_SEC.search(section)) or "内容摘要" in part or "货币政策操作" in part


def force_hint(old: str, new: str, section: str = "", table: list[dict] | None = None) -> str | None:
    """只有一处改动、正好是约定表里的一对时，返回约定的判法。"""
    table = _default_table() if table is None else table
    hits = [e for e in table if single_swap(old, new, e["del"], e["ins"])]
    hits.sort(key=lambda e: -len(e["del"] + e["ins"]))
    for e in hits:
        if {e["del"], e["ins"]} == {"合理", "适度"} and old.count("适度宽松") != new.count("适度宽松"):
            continue                                       # “适度宽松”里的“适度”是立场用语，不适用约定表
        swap = f"{e['del'] or '∅'} → {e['ins'] or '∅'}"
        out = f"{swap}：约定为{e['label']}" + (f"·{'、'.join(e['aspects'])}" if e["aspects"] else "")
        if e["label"] == "实质" and e["direction"]:
            out += f"，方向{e['direction']}"
        out += f"（{e['basis']}）"
        if e["label"] == "实质" and not looks_like_policy(section):
            out += "；约定针对政策表述和已做事项，这里按形势或数据判断"
        return out
    return None


def hints_for(old_texts: list[str], new_texts: list[str], section: str = "",
              table: list[dict] | None = None) -> list[dict]:
    """一组改写的提示：[{rule, hint}]，没有就空。几句的组（拆分、合并）把旧句、新句各自连起来比。"""
    old, new = "".join(old_texts), "".join(new_texts)
    out = []
    if wording_norm(old) == wording_norm(new):
        out.append({"rule": "wording", "hint": "可能只是措辞：差异只涉及标点、连接词、编号或括号缩写"
                    + ("（拆分或合并，连起来比）" if len(old_texts) > 1 or len(new_texts) > 1 else "")})
    elif len(old_texts) == 1 and len(new_texts) == 1:
        f = force_hint(old, new, section, table)
        if f:
            out.append({"rule": "force", "hint": f"力度词约定表：{f}"})
    flips = flip_hints(old, new)
    if flips:
        out.append({"rule": "flip", "hint": "疑似方向反转：" + "；".join(f"{a} → {b}" for a, b in flips)
                    + "（是不是同一指标要读原句确认）"})
    return out


# ---------------------------------------------------------------------------
# 一组对比的提示
# ---------------------------------------------------------------------------

def comparison_hints(conn, cid: int) -> dict[tuple[int, int], dict]:
    """(旧句, 新句) → {"group": 组编号或 None, "hints": [...]}，只含待分类改写的行。
    组按这组对比里全部配对行求连通分量（同组可能有数据更新、原样的行）；组里不止一行时给 group。"""
    paired = conn.execute(
        """SELECT sc.old_sentence_id, sc.new_sentence_id, sc.content FROM sentence_change sc
           WHERE sc.comparison_id = %s AND sc.match = 'paired'""", (cid,)).fetchall()
    rows = [{"old": o, "new": n, "content": c} for o, n, c in paired]
    comps = [c for c in components(rows) if any(r["content"] is None for r in c)]
    ids = sorted({x for c in comps for r in c for x in (r["old"], r["new"])})
    sents = {sid: (t, o, hp) for sid, t, o, hp in conn.execute(
        """SELECT s.sentence_id, s.text, s.ordinal, coalesce(b.heading_path, '') FROM sentence s
           JOIN block b ON b.block_id = s.block_id WHERE s.sentence_id = ANY(%s)""", (ids,)).fetchall()}
    out = {}
    for comp in comps:
        olds = sorted({r["old"] for r in comp}, key=lambda i: sents[i][1])
        news = sorted({r["new"] for r in comp}, key=lambda i: sents[i][1])
        h = hints_for([sents[i][0] for i in olds], [sents[i][0] for i in news], sents[news[0]][2])
        key = group_key(comp) if len(comp) > 1 else None
        for r in comp:
            if r["content"] is None:
                out[(r["old"], r["new"])] = {"group": key, "hints": h}
    return out


def main(argv: list[str] | None = None) -> int:
    import psycopg
    ap = argparse.ArgumentParser(description="改写的规则提示（不下结论、不存储）")
    ap.add_argument("period", help="新的一期，如 2026Q3")
    ap.add_argument("--series", default="pbc_mpr")
    ap.add_argument("--against", default="prev", choices=("prev", "yoy"))
    args = ap.parse_args(argv)
    with psycopg.connect(dbname=os.environ.get("PGDATABASE", "policydb")) as conn:
        row = conn.execute(
            """SELECT c.comparison_id FROM comparison c JOIN document d ON d.canonical_version_id = c.new_version_id
               JOIN doc_series ds ON ds.series_id = d.series_id
               WHERE ds.code = %s AND d.period_label = %s AND c.compare_type = %s AND c.aligner = 'align_v6'
               ORDER BY c.created_at DESC LIMIT 1""", (args.series, args.period, args.against)).fetchone()
        if not row:
            raise SystemExit(f"没有 {args.series} {args.period} 对 {args.against} 的 align_v6 对比")
        got = comparison_hints(conn, row[0])
        n = {k: sum(any(h["rule"] == k for h in v["hints"]) for v in got.values()) for k in ("wording", "force", "flip")}
        print(f"{args.series} {args.period}（{args.against}）：待分类改写 {len(got)} 行，带提示 "
              f"{sum(bool(v['hints']) for v in got.values())} 行：可能只是措辞 {n['wording']}，力度词约定表 {n['force']}，"
              f"疑似方向反转 {n['flip']}")
        for (o, nw), v in sorted(got.items(), key=lambda x: x[0][1]):
            for h in v["hints"]:
                print(f"  新{nw}（旧{o}）{' 组' + v['group'] if v['group'] else ''}：{h['hint']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
