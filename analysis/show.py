"""在终端里查看某一期的跨期变化，按重要性排序，带字级差异（红色删除、绿色新增）。

用法：
  .venv/bin/python -m analysis.show 2026Q2                 # vs 上一期，前 20 条
  .venv/bin/python -m analysis.show 2026Q2 --yoy --top 50  # vs 去年同期
  .venv/bin/python -m analysis.show 2026Q2 --type added    # 只看新增（added / deleted / modified 内容有变 / moved 搬了位置）
  .venv/bin/python -m analysis.show 2026Q2 --data          # 连“只是数据更新”的改写也显示
  .venv/bin/python -m analysis.show 2026Q2 --sections      # 章节对应：哪些节对上了、搬家、拆分、合并、新出现
  .venv/bin/python -m analysis.show 2026Q2 --sections --all   # 连只有 1 个锚点的部分对应 / 合并 / 拆分也显示

内容摘要与正文重复的句子，改动几乎相同时只显示一次，后面列出所有出处。
align_v6 的记录分两块显示：上面是数据变化（旧值 → 新值，来自 slot_diff），下面是文字改动（模板上的字级增删）。
标签由三个维度组成：内容（改写 / 数据更新 / 原样）+ 位置（搬家）；一字未改、留在原地的句对（unchanged）不显示。
"""

from __future__ import annotations

import argparse
import os
import sys

import psycopg
from rapidfuzz import fuzz

from .align import CONTENT_SQL, CURRENT_ALIGNER, MATCH_SQL, PLACEMENT_SQL

RED, GREEN, DIM, BOLD, RESET = "\033[31m", "\033[32m", "\033[2m", "\033[1m", "\033[0m"
LABEL = {"modified": "改写", "added": "新增", "deleted": "删除", "moved": "移动"}
TYPE_SQL = {                                   # --type 的筛选条件（按三个维度）
    "added": f"{MATCH_SQL} = 'added'",
    "deleted": f"{MATCH_SQL} = 'deleted'",
    "moved": f"{PLACEMENT_SQL} = 'moved'",
    "modified": f"{MATCH_SQL} = 'paired' AND {CONTENT_SQL} IS DISTINCT FROM 'identical'",
}
UNCHANGED_SQL = f"({MATCH_SQL} = 'paired' AND {PLACEMENT_SQL} = 'same' AND {CONTENT_SQL} IS NOT DISTINCT FROM 'identical')"
CONTENT_LABEL = {"data_update": "数据更新", "rewording": "措辞改写", "substantive": "实质改写", None: "改写"}


def label(match: str, placement: str | None, content: str | None) -> str:
    if match in ("added", "deleted"):
        return LABEL[match]
    if content == "identical":
        return "移动" if placement == "moved" else "原样"
    return CONTENT_LABEL.get(content, "改写") + ("·搬家" if placement == "moved" else "")


def _arrow(d: int | None) -> str:
    return {1: "↑", -1: "↓"}.get(d or 0, "")


def render_slots(slot_diff) -> str:
    """数据变化：指标 旧值 → 新值；方向反转单独标出。"""
    parts = []
    for d in slot_diff or []:
        if d.get("slot") == "time":
            parts.append(f"时间 {d.get('old') or '—'} → {d.get('new') or '—'}")
            continue
        name = d.get("metric") or ""
        if d.get("tenor") and d["tenor"] not in name:
            name += f"（{d['tenor']}）"
        old = f"{_arrow(d.get('dir_old'))}{d['old']}{d.get('unit_old', d.get('unit', ''))}" if d.get("old") else "—"
        new = f"{_arrow(d.get('dir_new'))}{d['new']}{d.get('unit', '')}" if d.get("new") else "—"
        parts.append(f"{name} {old} → {new}".strip() + ("（方向反转）" if d.get("flip") else ""))
    return "；".join(parts)


def render(diff, color: bool) -> str:
    out = []
    for op in diff:
        t = op["text"]
        if op["op"] == "eq":
            out.append(t)
        elif op["op"] == "del":
            out.append(f"{RED}[-{t}-]{RESET}" if color else f"[-{t}-]")
        else:
            out.append(f"{GREEN}{{+{t}+}}{RESET}" if color else f"{{+{t}+}}")
    return "".join(out)


REL = {"match": "对应", "merge": "合并而来", "split": "拆分", "partial": "部分对应",
       "title_only": "仅标题相同", "new": "新出现", "dropped": "消失"}


def show_sections(conn, cid: int, period: str, base: str, color: bool, show_all: bool = False) -> None:
    for gran, title in (("part", "部分"), ("section", "小节")):
        rows = conn.execute(
            """SELECT relation, new_section, new_section_key, old_section, old_section_key, anchors, new_share
               FROM section_correspondence WHERE comparison_id = %s AND granularity = %s
               ORDER BY coalesce(new_section, old_section), anchors DESC""", (cid, gran)).fetchall()
        print(f"{BOLD if color else ''}{period} vs {base} · {title}{RESET if color else ''}")
        hidden = 0
        for rel, ns, nk, os_, ok, an, sh in rows:
            if gran == "section" and rel in ("match", "title_only") and ns == os_:
                continue                                   # 小节层面只列有变化的：编号变了、拆合、新出现、消失
            if not show_all and an == 1 and rel in ("partial", "merge", "split"):
                hidden += 1                                # 只有一句搬了家，不说明两节对应
                continue
            moved = rel in ("match", "merge", "split", "partial") and ns != os_
            tag = REL[rel] + ("（编号变化）" if moved else "")
            left = f"{ns}「{(nk or '').split('/')[-1][:18]}」" if ns else "—"
            right = f"{os_}「{(ok or '').split('/')[-1][:18]}」" if os_ else "—"
            ev = f"{an} 个锚点，占本节 {sh:.0%}" if an else "无锚点"
            print(f"  {tag:<10} 本期 {left}  ←  上期 {right}  （{ev}）")
        if hidden:
            print(f"  {DIM if color else ''}（另有 {hidden} 处只有 1 个锚点的部分对应 / 合并 / 拆分，加 --all 显示）{RESET if color else ''}")
        print()


def _core(t: str | None) -> str:
    return "".join(ch for ch in (t or "") if ch.isalnum())


def dedupe(rows, top: int):
    """内容摘要常重复正文：同类型、新旧两句都几乎相同（去标点后相似度 ≥ 90）的变化合并，保留重要性最高的一条。
    返回 [(行, [出处…])]，最多 top 组。"""
    groups: list[tuple[tuple, list[str], str, str]] = []
    for r in rows:
        ctype, sec, old, new = r[0], r[3] or "", _core(r[4]), _core(r[5])
        for g in groups:
            if (g[0][0] == ctype and (not old or fuzz.ratio(old, g[2]) >= 90)
                    and (not new or fuzz.ratio(new, g[3]) >= 90)):
                if sec not in g[1]:
                    g[1].append(sec)
                break
        else:
            if len(groups) >= top:
                continue                         # 已满：后面的只用来给已有组补出处
            groups.append((r, [sec], old, new))
    return [(g[0], g[1]) for g in groups]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="查看某一期的跨期变化")
    ap.add_argument("period", help="期间，如 2026Q2")
    ap.add_argument("--series", default="pbc_mpr")
    ap.add_argument("--yoy", action="store_true", help="对比去年同期（默认上一期）")
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--type", choices=list(TYPE_SQL), help="只看一类：added / deleted / modified（内容有变）/ moved（搬了位置）")
    ap.add_argument("--data", action="store_true", help="包含只是数据更新的改写")
    ap.add_argument("--aligner", default=CURRENT_ALIGNER, help=f"读哪个对齐器的结果（默认 {CURRENT_ALIGNER}）")
    ap.add_argument("--sections", action="store_true", help="显示章节对应（锚点投票结果）而不是句子变化")
    ap.add_argument("--all", action="store_true", help="--sections 时连只有 1 个锚点的部分对应也显示")
    args = ap.parse_args(argv)
    color = sys.stdout.isatty()

    with psycopg.connect(dbname=os.environ.get("PGDATABASE", "policydb")) as conn:
        row = conn.execute(
            """SELECT c.comparison_id, b.period_label
               FROM series_edition e JOIN doc_series s ON s.series_id = e.series_id
               JOIN comparison c ON c.new_version_id = e.canonical_version_id
               JOIN text_version bv ON bv.version_id = c.base_version_id
               JOIN document b ON b.document_id = bv.document_id
               WHERE s.code = %s AND e.period_label = %s AND c.compare_type = %s AND c.aligner = %s
                 AND b.canonical_version_id = c.base_version_id
               ORDER BY c.created_at DESC LIMIT 1""",
            (args.series, args.period, "yoy" if args.yoy else "prev", args.aligner)).fetchone()
        if row is None:
            print(f"没有找到这一期的对比结果（先运行 python -m analysis.{CURRENT_ALIGNER}）")
            return 1
        cid, base = row
        if args.sections:
            show_sections(conn, cid, args.period, base, color, args.all)
            return 0
        legacy = args.aligner < "align_v5"    # v4 没有子类型：重要性 0 的改写都是数据更新
        stats = conn.execute(
            f"""SELECT {MATCH_SQL}, {PLACEMENT_SQL}, {CONTENT_SQL}, count(*) FROM sentence_change sc
                WHERE comparison_id = %s GROUP BY 1, 2, 3""", (cid,)).fetchall()
        cnt = lambda f: sum(k for m, p, c, k in stats if f(m, p, c))          # noqa: E731
        paired = cnt(lambda m, p, c: m == "paired")
        changed = cnt(lambda m, p, c: m == "paired" and c != "identical")
        data_upd = cnt(lambda m, p, c: m == "paired" and c == "data_update")
        moved = cnt(lambda m, p, c: m == "paired" and p == "moved")
        data_only, low = conn.execute(
            f"""SELECT count(*) FILTER (WHERE {MATCH_SQL} = 'paired' AND importance = 0
                                          AND ({CONTENT_SQL} = 'data_update' OR (%s AND {CONTENT_SQL} IS NULL))),
                       count(*) FILTER (WHERE importance = 0 AND NOT %s AND {CONTENT_SQL} IS DISTINCT FROM 'data_update'
                                          AND {CONTENT_SQL} IS DISTINCT FROM 'identical')
                FROM sentence_change sc WHERE comparison_id = %s""", (legacy, legacy, cid)).fetchone()
        print(f"{BOLD if color else ''}{args.series} {args.period} vs {base}{RESET if color else ''}  "
              f"配对 {paired}（内容有变 {changed}，其中数据更新 {data_upd}；搬了位置 {moved}）  "
              f"新增 {cnt(lambda m, p, c: m == 'added')}  删除 {cnt(lambda m, p, c: m == 'deleted')}"
              f"（默认不显示：数据更新 {data_only}" + (f"，其他重要性为 0 的 {low}" if low else "")
              + "；--data 可看）\n")
        where = TYPE_SQL[args.type] if args.type else "TRUE"
        rows = conn.execute(
            f"""SELECT {MATCH_SQL}, {PLACEMENT_SQL}, {CONTENT_SQL}, sc.importance, sc.similarity, sc.section_key,
                       o.text, n.text, sc.char_diff, sc.slot_diff, sc.text_diff
                FROM sentence_change sc
                LEFT JOIN sentence o ON o.sentence_id = sc.old_sentence_id
                LEFT JOIN sentence n ON n.sentence_id = sc.new_sentence_id
                WHERE sc.comparison_id = %s AND NOT {UNCHANGED_SQL} AND ({where}) AND (%s OR sc.importance > 0)
                ORDER BY sc.importance DESC, coalesce(n.ordinal, o.ordinal)""",
            (cid, args.data)).fetchall()
        rows = [(label(m, p, c), imp, sim, sec, old, new, diff, sd, td, m, c)
                for m, p, c, imp, sim, sec, old, new, diff, sd, td in rows]
        for k, ((tag, imp, sim, sec, old, new, diff, sd, td, m, c), secs) in enumerate(dedupe(rows, args.top), 1):
            head = f"{k:>2}. {tag}  重要性 {imp:.2f}" + (f"  相似度 {sim:.2f}" if sim is not None else "")
            where_ = "；".join(secs) + (f"（{len(secs)} 处）" if len(secs) > 1 else "")
            print(f"{BOLD if color else ''}{head}{RESET if color else ''}  {DIM if color else ''}{where_}{RESET if color else ''}")
            if m == "paired" and c != "identical":
                if sd:
                    print("    数据：" + render_slots(sd))
                if td is not None:
                    if any(op["op"] != "eq" for op in td):
                        print("    文字：" + render(td, color))
                    elif not sd:
                        print("    " + render(diff, color))
                else:
                    print("    " + render(diff, color))            # 旧对齐器没有 slot_diff / text_diff
            elif m == "added":
                print("    " + (f"{GREEN}{new}{RESET}" if color else f"{{+{new}+}}"))
            elif m == "deleted":
                print("    " + (f"{RED}{old}{RESET}" if color else f"[-{old}-]"))
            else:
                print("    " + new)
            print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
