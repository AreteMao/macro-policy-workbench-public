"""重点表述：config/phrases.toml → phrase 表，并重建 phrase_occurrence。

phrase_occurrence 是派生数据，每次全量重建（逐个短语匹配）。清单里删掉的短语会从 phrase 表删除（连带其出现记录）。
匹配时忽略引号：原文常写成 不搞“大水漫灌”，清单里写 不搞大水漫灌 也能匹配上。

时间线默认按每处出现的时间指向画（analysis/orientation.py：规则能判断的直接标，其余由 DeepSeek 标注）：
█ 前瞻（下一阶段的立场）  ▓ 当期执行  ░ 只在回顾里出现  · 未出现或只涉及别国 / 宏观审慎等。
同一格有多种时只显示最靠前的一种（前瞻 > 当期 > 回顾）。回顾历史的说法（“到1996年底，适度从紧的货币政策收到明显成效”）
因此不会被当成当期立场，但仍以 ░ 留在图上；宽松时期真实的反向操作（2010Q1“两次上调存款准备金率”）显示为 ▓。
没有时间指向标注时退回按章节近似（--by-section）：立场类只统计内容摘要和展望部分、不含专栏。

用法：
  .venv/bin/python -m analysis.phrases                          # 同步清单、重建出现记录
  .venv/bin/python -m analysis.phrases --timeline               # 表述 × 期间矩阵
  .venv/bin/python -m analysis.phrases --timeline --category stance
  .venv/bin/python -m analysis.phrases --timeline --by-section    # 不用时间指向，按章节近似
  .venv/bin/python -m analysis.phrases --timeline --everywhere    # 全文，出现即算
"""

from __future__ import annotations

import os
import re
import sys
import tomllib

import psycopg

from fetcher.common import REPO_ROOT

PHRASES_FILE = REPO_ROOT / "config" / "phrases.toml"
QUOTES = "[“”‘’「」『』\"']"                       # 匹配前从句子和表述里去掉
STANCE_PART = "^(内容摘要|.*(趋势|展望|预测|结论与政策).*)$"   # 表态部分的部分名（section_key 第一段）


def strip_quotes(t: str) -> str:
    return re.sub(QUOTES, "", t)


def load_config() -> dict:
    with open(PHRASES_FILE, "rb") as f:
        return tomllib.load(f)


def load_phrases() -> list[dict]:
    items = load_config().get("phrase", [])
    texts = [p["text"] for p in items]
    dup = {t for t in texts if texts.count(t) > 1}
    if dup:
        raise SystemExit(f"phrases.toml 有重复短语：{', '.join(sorted(dup))}")
    return items


def sync(conn) -> dict:
    items = load_phrases()
    with conn.transaction(), conn.cursor() as cur:
        for p in items:
            cur.execute("""INSERT INTO phrase (text, category, polarity, note) VALUES (%s, %s, %s, %s)
                           ON CONFLICT (text) DO UPDATE
                              SET category = EXCLUDED.category, polarity = EXCLUDED.polarity, note = EXCLUDED.note""",
                        (p["text"], p.get("category"), p.get("polarity"), p.get("note")))
        cur.execute("DELETE FROM phrase WHERE NOT (text = ANY(%s))", ([p["text"] for p in items],))
        removed = cur.rowcount
        cur.execute("TRUNCATE phrase_occurrence")
        cur.execute("SELECT phrase_id, text FROM phrase")
        excludes = {p["text"]: p.get("exclude", []) for p in items}
        total = 0
        for pid, text in cur.fetchall():
            core = strip_quotes(text)
            pattern = "%" + core.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            # 排除说法为空时用一个不会出现的占位，SQL 只写一份
            excl = "|".join(re.escape(strip_quotes(e)) for e in (excludes.get(text) or [])) or "\\uFFFF"
            cur.execute("""INSERT INTO phrase_occurrence (phrase_id, sentence_id)
                           SELECT %s, sentence_id FROM sentence
                           WHERE regexp_replace(regexp_replace(text, %s, '', 'g'), %s, '', 'g') LIKE %s""",
                        (pid, QUOTES, excl, pattern))
            total += cur.rowcount
    return {"phrases": len(items), "removed": removed, "occurrences": total}


RANK = {"forward": 3, "current": 2, "retrospective": 1, "other": 0}
GLYPH = {"forward": "█", "current": "▓", "retrospective": "░", "other": "·"}
LABEL_W = 30                                        # 表述名称栏的显示宽度（中文算 2）


def _fit(label: str, width: int) -> str:
    w = lambda t: sum(2 if ord(c) > 127 else 1 for c in t)
    if w(label) <= width:
        return label + " " * (width - w(label))
    while w(label + "…") > width:
        label = label[:-1]
    return label + "…" + " " * (width - w(label + "…"))


def timeline(conn, series: str, category: str | None, mode: str = "auto") -> None:
    """表述 × 期间矩阵：每行一个表述，每列一期（按年分组）。

    mode：
      orientation  按每处出现的时间指向（analysis.orientation 的标注）：█ 前瞻  ▓ 当期执行  ░ 只在回顾里出现  · 未出现或只涉及他者
      section      立场类只统计内容摘要和展望部分、不含专栏（没有时间指向标注时的近似）
      everywhere   全文，出现即 █
      auto         有时间指向标注就用 orientation，否则 section
    """
    periods = [p[0] for p in conn.execute(
        """SELECT d.period_label FROM document d JOIN doc_series s ON s.series_id = d.series_id
           WHERE s.code = %s AND d.canonical_version_id IS NOT NULL ORDER BY d.period_start""", (series,)).fetchall()]
    lab = {}
    if mode in ("auto", "orientation"):
        from analysis.orientation import labels
        lab = labels(conn)
        if mode == "orientation" and not lab:
            raise SystemExit("还没有时间指向标注：先运行 python -m analysis.orientation")
        mode = "orientation" if lab else "section"
    outlook_only = load_config().get("outlook_only", []) if mode == "section" else []
    stance_re = re.compile(STANCE_PART)
    rows = conn.execute(
        """SELECT p.text, p.polarity, p.category, cs.period_label, po.sentence_id,
                  split_part(b.section_key, '/', 1), coalesce(b.heading_path, '') LIKE '%%专栏%%'
           FROM phrase p JOIN phrase_occurrence po ON po.phrase_id = p.phrase_id
           JOIN current_sentence cs ON cs.sentence_id = po.sentence_id
           JOIN doc_series s ON s.series_id = cs.series_id
           JOIN sentence st ON st.sentence_id = po.sentence_id JOIN block b ON b.block_id = st.block_id
           WHERE s.code = %s AND (%s::text IS NULL OR p.category = %s)""", (series, category, category)).fetchall()
    by_phrase: dict[str, dict] = {}
    unlabeled = 0
    for text, pol, cat, period, sid, part, box in rows:
        if mode == "orientation":
            o = lab.get(sid)
            if o is None:
                unlabeled += 1
                kind = "current"
            else:
                kind = o["phrases"].get(text, o["label"])
        else:
            if cat in outlook_only and (box or not stance_re.match(part)):
                continue
            kind = "forward"
        cells = by_phrase.setdefault(text, {"pol": pol, "p": {}})["p"]
        if RANK[kind] > RANK.get(cells.get(period), -1):
            cells[period] = kind
    years = sorted({p[:4] for p in periods})
    print(f"{series}：{periods[0]} – {periods[-1]}，共 {len(periods)} 期（每列一年，每格一个季度）\n")
    print(" " * LABEL_W + "".join(y[2:].ljust(5) for y in years))

    def first(d):          # 按第一次以本行自己的立场出现（前瞻或当期）排序；只在回顾里出现过的排后面
        own = [periods.index(p) for p, k in d["p"].items() if k in ("forward", "current")]
        return min(own) if own else len(periods) + min(periods.index(p) for p in d["p"])
    for text, d in sorted(by_phrase.items(), key=lambda kv: first(kv[1])):
        mark = {1: "+", 0: " ", -1: "-"}.get(d["pol"], " ")
        cells = []
        for y in years:
            cells.append("".join(GLYPH[d["p"][f"{y}Q{q}"]] if f"{y}Q{q}" in d["p"]
                                 else ("·" if f"{y}Q{q}" in periods else " ") for q in range(1, 5)) + " ")
        print(_fit(f"{mark} {text}", LABEL_W - 1) + " " + "".join(cells))
    print("\n+ 偏松  - 偏紧（极性见 config/phrases.toml）")
    if mode == "orientation":
        print("█ 前瞻  ▓ 当期执行  ░ 只在回顾里出现  · 未出现或只涉及他者（时间指向见 analysis/orientation.py）")
        if unlabeled:
            print(f"注意：{unlabeled} 处出现还没有时间指向标注，暂按当期执行显示（运行 python -m analysis.orientation）")
    elif outlook_only:
        print(f"{'、'.join(outlook_only)} 类只统计内容摘要和展望部分（不含专栏）；加 --everywhere 统计全文")


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="同步重点表述并重建出现记录；或查看表述时间线")
    ap.add_argument("--timeline", action="store_true", help="只查看时间线，不同步")
    ap.add_argument("--series", default="pbc_mpr")
    ap.add_argument("--category", help="只看某一类，如 stance")
    ap.add_argument("--everywhere", action="store_true", help="统计全文，不区分时间指向和章节")
    ap.add_argument("--by-section", action="store_true", help="不用时间指向标注，立场类只统计内容摘要和展望部分")
    args = ap.parse_args(argv)
    with psycopg.connect(dbname=os.environ.get("PGDATABASE", "policydb")) as conn:
        if args.timeline:
            timeline(conn, args.series, args.category,
                     "everywhere" if args.everywhere else "section" if args.by_section else "auto")
            return 0
        s = sync(conn)
    print(f"短语 {s['phrases']} 个（删除 {s['removed']} 个），出现记录 {s['occurrences']} 条")
    return 0


if __name__ == "__main__":
    sys.exit(main())
