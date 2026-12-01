"""解析质量检查：拿原 PDF 的排版信息（字号、首行缩进、封面日期）当参照，逐层核对解析结果。

  1. 跨页拼接：被拼接的下一页首行如果有首行缩进 → 其实是新段落（误拼）；
               没拼接的下一页首行如果没有缩进 → 其实是续段（漏拼）
  2. 专栏归属：专栏正文字号小于正文。归在专栏下、字号却是正文的段落 → 专栏边界错；反之 → 漏判专栏
  3. 跨期章节：同一编号位置的小节，标题完全不像、而另一个编号位置的标题很像 → 编号错位
  4. 断句：括号引号不配对、以标点开头、过长过短、段末无句号
  5. 元数据：期间缺漏、标题与期间不一致、发布日期与封面日期 / 列表日期不一致、发布滞后异常
  6. 网页正文（text_from = "html" 的系列，代替 1–3）：抽取覆盖率、容器外的成段文字、模板词混入、
     首句格式与期间 / 届次、届次连号、开会日期与发布日期、篇幅异常、详情页数与文件数对账

  7. 数值表（来源配置里有 [table] 的系列，只跑这一层）：缺月、每月行数、净投放 = 投放 − 回笼、
     入库数字与存档网页逐格对账、口径（工具名称）在哪个月变过、发布滞后

正文取自网页的系列没有 PDF 排版可参照，跑 5、6、4 三层。

用法：.venv/bin/python -m processing.qa [--series pbc_mpr] [--samples 5]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
from collections import Counter, defaultdict
from datetime import date, timedelta

import psycopg
from rapidfuzz import fuzz

from fetcher.common import POLICY_DATA_DIR, load_sources
from processing import htmltext
from processing import mineru
from processing.pdfprobe import PdfProbe, mode, probe
from processing.parse import prepare_blocks
from processing.parse import section_title
from analysis.align import CONTENT_SQL, CURRENT_ALIGNER as ALIGNER, MATCH_SQL, numpath

_TERMINAL = re.compile(r"[。！？!?；：;:…][”’」』）)]*$")
_PAIRS = [("（", "）"), ("(", ")"), ("“", "”"), ("《", "》"), ("【", "】")]


def load_docs(conn, series: str) -> list[dict]:
    rows = conn.execute(
        """SELECT d.document_id, d.title, d.period_label, d.period_start, d.period_end, d.published_at,
                  d.first_seen_at, d.attrs, d.canonical_version_id, r.storage_path, tv.parser, d.issued_date
           FROM document d JOIN doc_series s ON s.series_id = d.series_id
           JOIN text_version tv ON tv.version_id = d.canonical_version_id
           JOIN raw_snapshot r ON r.snapshot_id = tv.snapshot_id
           WHERE s.code = %s ORDER BY d.period_start""", (series,)).fetchall()
    cols = ["id", "title", "period", "pstart", "pend", "published", "first_seen", "attrs", "version", "path", "parser", "issued"]
    return [dict(zip(cols, r)) for r in rows]


def load_blocks(conn, version: int) -> list[dict]:
    rows = conn.execute("""SELECT block_id, ordinal, block_type, heading_level, heading_path, section_key, text, page_no
                           FROM block WHERE version_id = %s ORDER BY ordinal""", (version,)).fetchall()
    cols = ["id", "ordinal", "type", "level", "path", "section", "text", "page"]
    return [dict(zip(cols, r)) for r in rows]


def section(title: str) -> None:
    print(f"\n{'=' * 70}\n{title}\n{'=' * 70}")


def show(samples: list[str], n: int) -> None:
    for s in samples[:n]:
        print("    · " + s)


# ---------------------------------------------------------------------------
# 1. 跨页拼接
# ---------------------------------------------------------------------------

def check_page_joins(docs, n, skip_pages):
    section("1. 跨页段落拼接（规则用 PDF 首行缩进判断；这里看缩进能定位的比例，以及定位不到时怎么决策的）")
    stats = Counter()
    unknown = defaultdict(list)
    for d in docs:
        tier = d["parser"].split("-")[2].split("+")[0]
        events: list[dict] = []
        prepare_blocks(POLICY_DATA_DIR / d["path"], tier, skip_pages, events)
        for e in events:
            ind = {True: "首行缩进", False: "无缩进", None: "缩进未知"}[e["indented"]]
            stats[(e["decision"], ind)] += 1
            if e["indented"] is None:
                unknown[e["decision"]].append(f"{d['period']} 第{e['page']}页：…{e['prev_tail']} ‖ {e['head']}…")
    label = {"merge": "接上（上段未收尾）", "merge_unindented": "接上（本页首行无缩进）",
             "merge_note": "接回表格注释", "split": "不接（新段落）"}
    total = sum(stats.values())
    known = sum(v for (dec, ind), v in stats.items() if ind != "缩进未知")
    print(f"  页首段落 {total} 处，首行缩进可定位 {known} 处（{100 * known / max(total, 1):.0f}%）")
    for dec in label:
        row = "  ".join(f"{ind} {stats[(dec, ind)]:>4}" for ind in ("无缩进", "首行缩进", "缩进未知"))
        print(f"  {label[dec]:<16} {row}")
    print("  → 有缩进信息时，“接上”都应是无缩进、“不接”都应是首行缩进；缩进未知时按句末标点决定，下面抽样人工核对")
    for dec in ("merge", "split"):
        if unknown[dec]:
            print(f"\n  缩进未知·{label[dec]}（{len(unknown[dec])}）："); show(unknown[dec], n)
    return stats


# ---------------------------------------------------------------------------
# 2. 专栏归属
# ---------------------------------------------------------------------------

def check_boxes(conn, docs, n):
    section("2. 专栏归属（参照：专栏正文字号小于正文）")
    tot = Counter()
    wrong_in, wrong_out = [], []
    per_doc = []
    for d in docs:
        pdf = PdfProbe(POLICY_DATA_DIR / d["path"])
        paras = [b for b in load_blocks(conn, d["version"]) if b["type"] == "paragraph"]
        sized = []
        for b in paras:
            p = probe(b["text"])
            hit = pdf.find(p, b["page"]) if p else None
            if hit:
                sized.append((b, hit["size"], "专栏" in (b["path"] or "")))
        body = mode([s for _, s, box in sized if not box])
        boxsz = mode([s for _, s, box in sized if box])
        if body is None or boxsz is None or abs(body - boxsz) < 1:
            tot["无法判断的期"] += 1
            continue
        bad_in = [(b, s) for b, s, box in sized if box and abs(s - body) < abs(s - boxsz)]
        bad_out = [(b, s) for b, s, box in sized if not box and abs(s - boxsz) < abs(s - body)]
        tot["检查段落"] += len(sized)
        tot["专栏段落"] += sum(box for _, _, box in sized)
        tot["专栏下其实是正文"] += len(bad_in)
        tot["正文里其实是专栏"] += len(bad_out)
        per_doc.append((d["period"], len(bad_in), len(bad_out)))
        wrong_in += [f"{d['period']} 第{b['page']}页 [{b['path'][-24:]}] {b['text'][:30]}" for b, _ in bad_in]
        wrong_out += [f"{d['period']} 第{b['page']}页 [{(b['path'] or '')[-24:]}] {b['text'][:30]}" for b, _ in bad_out]
    for k in ("检查段落", "专栏段落", "专栏下其实是正文", "正文里其实是专栏", "无法判断的期"):
        print(f"  {k:<14} {tot[k]:>6}")
    worst = sorted(per_doc, key=lambda x: -(x[1] + x[2]))[:5]
    print("  问题最多的期：" + "，".join(f"{p}（{a}+{b}）" for p, a, b in worst if a + b))
    if wrong_in:
        print(f"\n  专栏下其实是正文（{len(wrong_in)}）："); show(wrong_in, n)
    if wrong_out:
        print(f"\n  正文里其实是专栏（{len(wrong_out)}）："); show(wrong_out, n)
    return tot


# ---------------------------------------------------------------------------
# 3. 跨期章节对齐
# ---------------------------------------------------------------------------

def check_sections(conn, docs, n):
    section("3. 跨期章节对齐（锚点句投票推出的章节对应；跨部分改写配对是真实搬家还是误配）")
    base = """FROM section_correspondence sc JOIN comparison c ON c.comparison_id = sc.comparison_id
              JOIN text_version v ON v.version_id = c.new_version_id JOIN document d ON d.document_id = v.document_id
              JOIN text_version bv ON bv.version_id = c.base_version_id JOIN document bd ON bd.document_id = bv.document_id
              WHERE c.aligner = %s AND c.compare_type = 'prev'
                AND d.canonical_version_id = c.new_version_id AND bd.canonical_version_id = c.base_version_id"""
    era = """CASE WHEN d.period_start < '2005-01-01' THEN '2001–2004'
                  WHEN d.period_start < '2016-01-01' THEN '2005–2015' ELSE '2016–2026' END"""
    rows = conn.execute(f"""SELECT {era}, count(DISTINCT c.comparison_id),
                                   sum(sc.anchors) FILTER (WHERE sc.granularity = 'part'),
                                   count(*) FILTER (WHERE sc.granularity = 'section' AND sc.new_section IS NOT NULL),
                                   count(DISTINCT (c.comparison_id, sc.new_section)) FILTER (
                                       WHERE sc.granularity = 'section' AND sc.relation NOT IN ('new', 'title_only') AND sc.new_section IS NOT NULL)
                            {base} GROUP BY 1 ORDER BY 1""", (ALIGNER,)).fetchall()
    print("  年代        对比组  锚点/组  有锚点支撑的小节")
    for e, k, an, ns, ok in rows:
        total_secs = conn.execute(f"""SELECT count(DISTINCT (c.comparison_id, sc.new_section)) {base} AND {era} = %s
                                      AND sc.granularity = 'section' AND sc.new_section IS NOT NULL""",
                                  (ALIGNER, e)).fetchone()[0]
        print(f"  {e:<10} {k:>6} {an / k:>8.0f}   {ok}/{total_secs}（{100 * ok / max(total_secs, 1):.0f}%）")
    rel = dict(conn.execute(f"SELECT sc.relation, count(*) {base} AND sc.granularity = 'section' GROUP BY 1",
                            (ALIGNER,)).fetchall())
    print("  小节对应关系：" + "，".join(f"{k} {rel.get(k, 0)}" for k in ("match", "merge", "split", "partial", "title_only", "new", "dropped")))
    renum = conn.execute(f"""SELECT d.period_label, sc.new_section, sc.old_section, sc.new_section_key, sc.old_section_key, sc.anchors
                             {base} AND sc.granularity = 'section' AND sc.relation = 'match' AND sc.anchors >= 2
                               AND sc.new_section <> sc.old_section ORDER BY sc.anchors DESC""", (ALIGNER,)).fetchall()
    print(f"  编号不同、内容对应（≥2 个锚点的 match）：{len(renum)} 处")
    show([f"{p}：{a} ← 上期 {b}（{an} 个锚点）「{(ak or '')[-14:]}」←「{(bk or '')[-14:]}」"
          for p, a, b, ak, bk, an in renum], n)

    if conn.execute("""SELECT EXISTS (SELECT 1 FROM sentence_change sc JOIN comparison c USING (comparison_id)
                                       WHERE c.aligner = %s AND sc.score IS NOT NULL)""", (ALIGNER,)).fetchone()[0]:
        return cross_part_by_score(conn, n)
    # 跨部分改写配对：旧句所在部分里，新一期有没有同样像的句子（有 → 疑似误配；没有 → 真实搬家）
    from processing.slots import mask_text as _mask
    def sim(a, b):
        return (fuzz.ratio(a, b) + fuzz.ratio(_mask(a), _mask(b))) / 2
    pairs = conn.execute(
        f"""SELECT d.period_label, o.text, nw.text, ob.heading_path, nb.heading_path, o.version_id, nw.version_id
           FROM sentence_change sc JOIN comparison c ON c.comparison_id = sc.comparison_id
           JOIN text_version v ON v.version_id = c.new_version_id JOIN document d ON d.document_id = v.document_id
           JOIN text_version bv ON bv.version_id = c.base_version_id JOIN document bd ON bd.document_id = bv.document_id
           JOIN sentence o ON o.sentence_id = sc.old_sentence_id JOIN block ob ON ob.block_id = o.block_id
           JOIN sentence nw ON nw.sentence_id = sc.new_sentence_id JOIN block nb ON nb.block_id = nw.block_id
           WHERE c.compare_type = 'prev' AND {MATCH_SQL} = 'paired' AND {CONTENT_SQL} IS DISTINCT FROM 'identical'
             AND c.aligner = %s
             AND d.canonical_version_id = c.new_version_id AND bd.canonical_version_id = c.base_version_id""",
        (ALIGNER,)).fetchall()
    cache: dict[int, list] = {}
    def part_sents(vid, prt):
        if vid not in cache:
            cache[vid] = [(t, numpath(hp or "").split("/")[0]) for t, hp in conn.execute(
                "SELECT s.text, b.heading_path FROM sentence s JOIN block b USING (block_id) WHERE s.version_id = %s",
                (vid,)).fetchall()]
        return [t for t, pt in cache[vid] if pt == prt]
    tot = Counter()
    bad = []
    for period, o, nw, op, np_, ov, nv in pairs:
        tot["改写配对"] += 1
        po, pn = numpath(op or "").split("/")[0], numpath(np_ or "").split("/")[0]
        if po == pn:
            continue
        tot["跨部分"] += 1
        s0 = sim(o, nw)
        alt = max([sim(t, o) for t in part_sents(nv, po) if t != nw] + [sim(t, nw) for t in part_sents(ov, pn) if t != o],
                  default=0)
        if alt >= s0 - 3:
            tot["疑似误配"] += 1
            bad.append(f"{period}（{s0:.0f} vs 原部分 {alt:.0f}）{po} → {pn}：「{o[:20]}」→「{nw[:20]}」")
        else:
            tot["真实搬家"] += 1
    print(f"  改写配对 {tot['改写配对']}，跨部分 {tot['跨部分']}：真实搬家 {tot['真实搬家']}，疑似误配 {tot['疑似误配']}")
    print("  （疑似误配 = 旧句所在部分里，新一期有同样像的句子；多为内容摘要与正文重复的数据句）")
    if bad:
        print(f"\n  疑似误配（{len(bad)}）："); show(bad, n)
    return tot


def cross_part_by_score(conn, n):
    """有配对得分的对齐器（align_v5 起）：跨部分改写配对是否误配，用配对模型（当前是 align_v6 的模型）判断。

    对每个跨部分配对（上期句 o → 本期句 x，得分 s），在 o 原来所在的部分里找本期句 y（反方向同理：
    x 所在部分里找上期句），取语义最近的 5 句用模型打分。若某个 y 与 o 的得分 ≥ 阈值、高于 s，
    且高于 y 自己现有配对的得分（没配上记 0，原样句锚点记 1），说明 o 留在原部分有更好的对象 → 疑似误配。
    按字面相似度判断（v4 的做法）会把 v5 按语义选出的配对大量误报。
    """
    import numpy as np
    from analysis.align_v6 import PairContext, Scorer, compatible
    scorer = Scorer()
    comps = conn.execute(
        """SELECT c.comparison_id, d.period_label, c.new_version_id, c.base_version_id
           FROM comparison c JOIN text_version v ON v.version_id = c.new_version_id
           JOIN document d ON d.document_id = v.document_id
           JOIN text_version bv ON bv.version_id = c.base_version_id JOIN document bd ON bd.document_id = bv.document_id
           WHERE c.compare_type = 'prev' AND c.aligner = %s
             AND d.canonical_version_id = c.new_version_id AND bd.canonical_version_id = c.base_version_id
           ORDER BY d.period_start""", (ALIGNER,)).fetchall()
    part = lambda s_: s_.numpath.split("/")[0]
    tot = Counter()
    bad = []
    with conn.cursor() as cur:
        for cid, period, nv, ov in comps:
            rows = cur.execute(f"""SELECT {MATCH_SQL}, {CONTENT_SQL}, new_sentence_id, old_sentence_id, coalesce(score, 1)
                                   FROM sentence_change sc WHERE comparison_id = %s""", (cid,)).fetchall()
            mods = [(nid, oid, sc) for m_, c_, nid, oid, sc in rows if m_ == "paired" and c_ != "identical"]
            tot["改写配对"] += len(mods)
            ctx = None
            for nid, oid, sc in mods:
                if ctx is None:
                    ctx = PairContext.build(cur, nv, ov)
                    own_n = {i: 1.0 for i in range(len(ctx.new))}       # 原样句锚点（旧对齐器不记录）记 1
                    own_o = {j: 1.0 for j in range(len(ctx.old))}
                    for m_, _c, a_, b_, s_ in rows:                       # 配上的记得分（原样句没有得分，记 1），没配上的记 0
                        if a_ is not None:
                            own_n[ctx.nidx[a_]] = s_ if m_ == "paired" else 0.0
                        if b_ is not None:
                            own_o[ctx.oidx[b_]] = s_ if m_ == "paired" else 0.0
                i, j = ctx.nidx[nid], ctx.oidx[oid]
                pn, po = part(ctx.new[i]), part(ctx.old[j])
                if pn == po:
                    continue
                tot["跨部分"] += 1
                alts = []
                ys = [k for k in range(len(ctx.new)) if k != i and part(ctx.new[k]) == po         # o 原部分里的本期句
                      and compatible(ctx.new[k], ctx.old[j])]                                         # 与对齐器同样的行业规则
                for k in sorted(ys, key=lambda k: -ctx.cos[k, j])[:5]:
                    alts.append((k, j, own_n[k], "新", ctx.new[k].text))
                zs = [k for k in range(len(ctx.old)) if k != j and part(ctx.old[k]) == pn         # x 新部分里的上期句
                      and compatible(ctx.new[i], ctx.old[k])]
                for k in sorted(zs, key=lambda k: -ctx.cos[i, k])[:5]:
                    alts.append((i, k, own_o[k], "旧", ctx.old[k].text))
                ps = scorer.prob([ctx.features(a_, b_) for a_, b_, *_ in alts]) if alts else np.zeros(0)
                better = [(float(p_), side, txt) for p_, (_, _, own, side, txt) in zip(ps, alts)
                          if p_ >= scorer.threshold and p_ > sc and p_ > own]
                if better:
                    p_, side, txt = max(better)
                    tot["疑似误配"] += 1
                    bad.append((p_ - sc, f"{period}（{sc:.2f} vs 原部分 {p_:.2f}）{po} → {pn}：「{ctx.old[j].text[:20]}」→"
                                         f"「{ctx.new[i].text[:20]}」；原部分的{side}句「{txt[:20]}」"))
                else:
                    tot["真实搬家"] += 1
    print(f"  改写配对 {tot['改写配对']}，跨部分 {tot['跨部分']}：真实搬家 {tot['真实搬家']}，疑似误配 {tot['疑似误配']}")
    print("  （疑似误配 = 句子原来所在的部分里，有一句与它配对得分更高、且没有更好去处的句子；按当前配对模型判断）")
    if bad:
        print(f"\n  疑似误配（{len(bad)}，按得分差从大到小）："); show([b for _, b in sorted(bad, reverse=True)], n)
    return tot


# ---------------------------------------------------------------------------
# 4. 断句
# ---------------------------------------------------------------------------

def check_sentences(conn, docs, n):
    section("4. 断句")
    vids = [d["version"] for d in docs]
    rows = conn.execute("""SELECT s.text, d.period_label, s.char_end = b.char_end AS para_end
                           FROM sentence s JOIN block b ON b.block_id = s.block_id
                           JOIN text_version v ON v.version_id = s.version_id JOIN document d ON d.document_id = v.document_id
                           WHERE s.version_id = ANY(%s)""", (vids,)).fetchall()
    tot = Counter()
    ex = defaultdict(list)
    lens = []
    for text, period, para_end in rows:
        tot["句子"] += 1
        lens.append(len(text))
        tag = f"{period}：{text[:60]}"
        if any(text.count(a) != text.count(b) for a, b in _PAIRS):
            tot["括号/引号不配对"] += 1; ex["括号/引号不配对"].append(tag)
        if re.match(r"^[，、；：。”’）》】,;:)]", text):
            tot["以标点开头"] += 1; ex["以标点开头"].append(tag)
        if len(text) > 250:
            tot["超长(>250字)"] += 1; ex["超长(>250字)"].append(f"{period}：（{len(text)}字）{text[:50]}…")
        if len(text) < 6:
            tot["过短(<6字)"] += 1; ex["过短(<6字)"].append(tag)
        if not _TERMINAL.search(text):
            tot["无句末标点"] += 1; ex["无句末标点"].append(tag)
        if re.search(r"[二三四五六七八九十]是", text[1:]) and re.search(r"。[二三四五六七八九十]是", text):
            tot["编号断在句中"] += 1; ex["编号断在句中"].append(tag)
    q = statistics.quantiles(lens, n=20) if len(lens) > 20 else []
    print(f"  句子 {tot['句子']}，长度中位数 {statistics.median(lens):.0f} 字，95 分位 {q[-1]:.0f} 字" if q else "")
    for k in ("括号/引号不配对", "以标点开头", "无句末标点", "超长(>250字)", "过短(<6字)", "编号断在句中"):
        print(f"  {k:<14} {tot[k]:>6}  ({100 * tot[k] / max(tot['句子'], 1):.2f}%)")
    for k in ("括号/引号不配对", "以标点开头", "无句末标点", "过短(<6字)", "超长(>250字)"):
        if ex[k]:
            print(f"\n  {k}："); show(ex[k], n)
    return tot


# ---------------------------------------------------------------------------
# 5. 元数据
# ---------------------------------------------------------------------------

_COVER_DATE = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")


def cover_date(d) -> date | None:
    tier = d["parser"].split("-")[2].split("+")[0]
    cache = mineru.cache_path(os.path.basename(d["path"]).split(".")[0], tier)
    if not cache.exists():
        return None
    doc = json.loads(cache.read_text())
    texts = " ".join(mineru._spans_text(b.get("content")) for p in doc["pages"][:1] for b in p["blocks"])
    texts = re.sub(r"(?<=[\d〇○零一二三四五六七八九十年月])\s+(?=[\d〇○零一二三四五六七八九十年月日])", "", texts)
    m = _COVER_DATE.search(texts)
    if m:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = _COVER_DATE_CN.search(texts)               # 旧报告：二〇〇五年十一月八日
    if m:
        y = int("".join(str(_CN_D[c]) for c in m.group(1)))
        return date(y, _cn_small(m.group(2)), _cn_small(m.group(3)))
    return None


_CN_D = {"〇": 0, "○": 0, "零": 0, "Ｏ": 0, "O": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
         "六": 6, "七": 7, "八": 8, "九": 9}
_COVER_DATE_CN = re.compile(r"([〇○零ＯO一二三四五六七八九]{4})\s*年\s*([一二三四五六七八九十]{1,3})\s*月\s*([一二三四五六七八九十]{1,3})\s*日")


def _cn_small(s: str) -> int:
    if "十" in s:
        tens, _, ones = s.partition("十")
        return (_CN_D.get(tens, 1) if tens else 1) * 10 + (_CN_D.get(ones, 0) if ones else 0)
    return _CN_D[s]


def check_metadata(docs, n):
    section("5. 元数据")
    from_html = bool(docs) and docs[0]["parser"].startswith("html_")
    tot = Counter()
    issues = []
    periods = [d["period"] for d in docs]
    if periods:
        y0, q0 = int(periods[0][:4]), int(periods[0][-1])
        y1, q1 = int(periods[-1][:4]), int(periods[-1][-1])
        expect = [f"{y}Q{q}" for y in range(y0, y1 + 1) for q in range(1, 5)
                  if (y, q) >= (y0, q0) and (y, q) <= (y1, q1)]
        missing = [p for p in expect if p not in periods]
        print(f"  期间 {periods[0]} – {periods[-1]}，应有 {len(expect)} 期，实有 {len(periods)} 期"
              + (f"，缺 {', '.join(missing)}" if missing else "，无缺漏"))
    dup = [p for p, c in Counter(periods).items() if c > 1]
    if dup:
        issues.append(f"期间重复：{dup}")
    lags = []
    for d in docs:
        tot["文件"] += 1
        m = re.search(r"(\d{4})年第([一二三四])季度", d["title"])
        if not m or f"{m.group(1)}Q{'一二三四'.index(m.group(2)) + 1}" != d["period"]:
            issues.append(f"{d['period']} 标题与期间不一致：{d['title']}")
        if d["pend"] != (date(d["pstart"].year + (d["pstart"].month == 10), (d["pstart"].month + 2) % 12 + 1, 1)
                         - timedelta(days=1)):
            issues.append(f"{d['period']} 期间起止不对：{d['pstart']} – {d['pend']}")
        pub = d["published"].date() if d["published"] else None
        if pub is None:
            issues.append(f"{d['period']} 缺发布日期")
            continue
        lag = (pub - d["pend"]).days
        lags.append(lag)
        # 网页新闻稿（例会）在季末前后发布，滞后可以是负数；它的日期检查在第 6 层
        if not from_html and not 0 < lag <= 120:
            issues.append(f"{d['period']} 发布滞后异常：期末 {d['pend']} → 发布 {pub}（{lag} 天）")
        ld = (d["attrs"] or {}).get("list_date")
        if ld and ld != pub.isoformat():
            tot["列表日期≠发布日期"] += 1
            issues.append(f"{d['period']} 列表日期 {ld} ≠ 页面 PubDate {pub}")
        if from_html:
            continue
        cd = cover_date(d)
        if cd is None:
            tot["封面无日期"] += 1
        elif cd != pub:
            tot["封面日期≠发布日期"] += 1
            issues.append(f"{d['period']} 封面日期 {cd} ≠ 发布日期 {pub}（差 {(pub - cd).days} 天）")
        else:
            tot["封面日期一致"] += 1
    if lags:
        print(f"  发布滞后（期末到发布）：中位数 {statistics.median(lags):.0f} 天，范围 {min(lags)}–{max(lags)} 天")
    for k in ("文件", "列表日期≠发布日期") if from_html else \
            ("文件", "封面日期一致", "封面日期≠发布日期", "封面无日期", "列表日期≠发布日期"):
        print(f"  {k:<14} {tot[k]:>6}")
    if issues:
        print(f"\n  需要看的（{len(issues)}）："); show(issues, max(n, 12))
    return tot


# ---------------------------------------------------------------------------
# 6. 网页正文
# ---------------------------------------------------------------------------

_TEMPLATE_WORDS = ("打印本页", "关闭窗口", "【字体", "字号：", "分享到", "扫一扫", "附件下载", "相关链接", "责任编辑")


def check_html(conn, docs, n):
    """正文取自网页的系列。前三项核对抽取本身（重新抽一遍存档的网页）；
    后面几项用新闻稿自带的固定格式做独立核对，与抽取规则无关。"""
    section("6. 网页正文")
    tot = Counter()
    issues = defaultdict(list)
    if not docs:
        return tot
    code = (docs[0]["attrs"] or {}).get("source_code")
    cfg = load_sources([code])[code]
    dc = cfg.raw["document"]
    selector = dc["body_selector"]
    first_pat = dc.get("first_sentence_pattern")
    paras, chars, undated = [], [], []
    for d in docs:
        tot["文件"] += 1
        html = (POLICY_DATA_DIR / d["path"]).read_bytes()
        blocks, st = htmltext.extract(html, selector)
        if st["extracted_chars"] + st["dropped_chars"] != st["container_chars"]:
            issues["抽取字数≠容器字数"].append(f"{d['period']}：抽出 {st['extracted_chars']}，容器 {st['container_chars']}")
        if st["images"]:
            issues["正文里有图片"].append(f"{d['period']}：{st['images']} 张（图片里的字抽不出来）")
        if st["links"]:
            issues["正文里有链接"].append(f"{d['period']}：{st['links']} 个（可能有没抓的附件）")
        for t in htmltext.long_text_outside(html, selector):
            issues["容器外有成段文字"].append(f"{d['period']}：{t[:60]}")
        full = conn.execute("SELECT full_text FROM text_version WHERE version_id = %s", (d["version"],)).fetchone()[0]
        for w in _TEMPLATE_WORDS:
            if w in full:
                issues["混入模板词"].append(f"{d['period']}：{w}")
        n_para = sum(b.type == "paragraph" for b in blocks)
        paras.append(n_para); chars.append(len(full))
        types = Counter(b.type for b in blocks)
        if set(types) - {"paragraph"}:
            issues["有非段落块"].append(f"{d['period']}：{dict(types)}")

        # 独立核对：首句格式、期间、届次、日期
        first = full.split("\n", 1)[0]
        attrs = d["attrs"] or {}
        if first_pat:
            m = re.search(first_pat, first)
            if not m:
                issues["首句格式不符"].append(f"{d['period']}：{first[:70]}")
            else:
                g = m.groupdict()
                if g.get("year") and g.get("quarter"):
                    p = f"{g['year']}Q{'一二三四'.index(g['quarter']) + 1}"
                    if p != d["period"]:
                        issues["正文期间≠标题期间"].append(f"{d['period']}：正文写的是 {p}")
        # 原文没写的不算漏：届次看首段有没有“总第”，日期看首段有没有“X月X日”
        if "meeting_no" in (dc.get("attr_patterns") or {}) and not attrs.get("meeting_no"):
            if "总第" in first:
                issues["没有抽到届次"].append(f"{d['period']}：{first[:70]}")
            else:
                tot["原文没写届次"] += 1
        pub = d["published"].date() if d["published"] else None
        if d["issued"] is None:
            if dc.get("issued_pattern") and re.search(r"\d{1,2}月\d{1,2}日", first):
                issues["没有抽到开会日期"].append(f"{d['period']}：{first[:70]}")
            elif dc.get("issued_pattern"):
                tot["原文没写开会日期"] += 1
                undated.append(d["period"])
        elif pub:
            gap = (pub - d["issued"]).days
            tot["有开会日期"] += 1
            if not 0 <= gap <= 15:
                issues["开会到发布间隔异常"].append(f"{d['period']}：{d['issued']} 开会 → {pub} 发布（{gap} 天）")
            if not (d["pstart"] - timedelta(days=5) <= d["issued"] <= d["pend"] + timedelta(days=45)):
                issues["开会日期不在所属季度附近"].append(f"{d['period']}：{d['issued']}")

    # 届次连号：相邻两期的届次应当差 1；差得更多说明中间有会没有新闻稿（或漏抓），相等或倒退说明期间归错
    nos = [(d["period"], int(d["attrs"]["meeting_no"])) for d in docs if (d["attrs"] or {}).get("meeting_no")]
    for (p0, a), (p1, b) in zip(nos, nos[1:]):
        if b - a != 1:
            issues["届次不连号"].append(f"{p0} 总第 {a} 次 → {p1} 总第 {b} 次")
    # 篇幅：比中位数短一半以上的单独列出（可能只抽到一部分）
    med = statistics.median(chars)
    for d, c in zip(docs, chars):
        if c < med * 0.4:
            issues["篇幅过短"].append(f"{d['period']}：{c} 字（中位数 {med:.0f}）")
    # 对账：该来源抓到的详情页数 = 文件数（少了说明两页归到了同一期间）
    urls = conn.execute("""SELECT count(DISTINCT r.url) FROM raw_snapshot r JOIN source s ON s.source_id = r.source_id
                           WHERE s.name = %s AND r.http_meta->>'role' = 'detail'""", (cfg.name,)).fetchone()[0]
    print(f"  文件 {tot['文件']}，详情页 {urls}" + ("" if urls == tot["文件"] else "  ← 不一致"))
    print(f"  段落数：中位数 {statistics.median(paras):.0f}，范围 {min(paras)}–{max(paras)}；"
          f"全文字数：中位数 {med:.0f}，范围 {min(chars)}–{max(chars)}")
    if nos:
        print(f"  届次：总第 {nos[0][1]} 次（{nos[0][0]}）– 总第 {nos[-1][1]} 次（{nos[-1][0]}），抽到 {len(nos)} 期")
    print(f"  有开会日期 {tot['有开会日期']} 期；原文没写开会日期 {tot['原文没写开会日期']} 期"
          + (f"（{undated[0]}–{undated[-1]}）" if undated else "") + f"；原文没写届次 {tot['原文没写届次']} 期")
    keys = ["抽取字数≠容器字数", "容器外有成段文字", "混入模板词", "正文里有图片", "正文里有链接", "有非段落块",
            "首句格式不符", "正文期间≠标题期间", "没有抽到届次", "届次不连号", "没有抽到开会日期",
            "开会到发布间隔异常", "开会日期不在所属季度附近", "篇幅过短"]
    for k in keys:
        print(f"  {k:<16} {len(issues[k]):>4}")
    for k in keys:
        if issues[k]:
            print(f"\n  {k}："); show(issues[k], max(n, 12))
    return {k: len(issues[k]) for k in keys}


# ---------------------------------------------------------------------------
# 7. 数值表
# ---------------------------------------------------------------------------

def check_stats(conn, docs, n):
    section("7. 数值表")
    issues = defaultdict(list)
    code = (docs[0]["attrs"] or {}).get("source_code")
    cfg = load_sources([code])[code]
    selector = cfg.raw["document"]["body_selector"]
    rows = conn.execute(
        """SELECT d.period_label, o.ordinal, o.category, o.tool, o.tool_group, o.injection, o.withdrawal, o.net
           FROM operation_stat o JOIN document d ON d.canonical_version_id = o.version_id
           JOIN doc_series s ON s.series_id = d.series_id WHERE s.code = %s
           ORDER BY d.period_start, o.ordinal""", (cfg.series_code,)).fetchall()
    by_period = defaultdict(list)
    for r in rows:
        by_period[r[0]].append(r)

    # 缺月：首尾之间每个月都应当有
    periods = [d["period"] for d in docs]
    y, m = int(periods[0][:4]), int(periods[0][5:])
    expect = []
    while f"{y}M{m:02d}" <= periods[-1]:
        expect.append(f"{y}M{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    missing = [p for p in expect if p not in periods]
    print(f"  期间 {periods[0]} – {periods[-1]}，应有 {len(expect)} 个月，实有 {len(periods)} 个月"
          + (f"，缺 {', '.join(missing)}" if missing else "，无缺漏"))
    for p, c in Counter(periods).items():
        if c > 1:
            issues["期间重复"].append(p)

    checked = cells = 0
    regimes: list[tuple[str, tuple]] = []
    lags = []
    for d in docs:
        got = by_period.get(d["period"], [])
        if not got:
            issues["没有数值行"].append(d["period"])
            continue
        # 算术：净投放 = 投放 − 回笼（“-”按 0 算；三格都是“-”的行跳过）。数字是原文照录，这项核对与解析无关
        for _, _, _, tool, _, inj, wd, net in got:
            if inj is None and wd is None and net is None:
                continue
            checked += 1
            if net is None or (inj or 0) - (wd or 0) != net:
                issues["净投放≠投放−回笼"].append(f"{d['period']} {tool}：{inj} − {wd} ≠ {net}")
        # 对账：重新读存档网页，逐格与库里的数字比较
        grid = htmltext.tables((POLICY_DATA_DIR / d["path"]).read_bytes(), selector)[0][1:]
        if len(grid) != len(got):
            issues["行数与网页不符"].append(f"{d['period']}：库里 {len(got)} 行，网页 {len(grid)} 行")
        for src, (_, _, _, tool, _, *nums) in zip(grid, got):
            for cell, v in zip(src[2:5], nums):
                cells += 1
                t = cell.replace(",", "").replace(" ", "")
                if ("" if v is None else str(v)) != ("" if t in ("-", "") else t):
                    issues["数字与网页不符"].append(f"{d['period']} {tool}：网页 {cell!r}，库里 {v}")
        names = tuple(r[3] for r in got)
        if not regimes or regimes[-1][1] != names:
            regimes.append((d["period"], names))
        if d["published"]:
            lag = (d["published"].date() - d["pend"]).days
            lags.append(lag)
            if not 0 < lag <= 20:
                issues["发布滞后异常"].append(f"{d['period']}：月末 {d['pend']} → 发布 {d['published'].date()}（{lag} 天）")
    sizes = Counter(len(v) for v in by_period.values())
    print(f"  数值行 {len(rows)}；每月行数 {dict(sizes)}")
    print(f"  净投放 = 投放 − 回笼：核对 {checked} 行；与存档网页逐格对账 {cells} 格")
    if lags:
        print(f"  发布滞后（月末到发布）：中位数 {statistics.median(lags):.0f} 天，范围 {min(lags)}–{max(lags)} 天")
    keys = ["期间重复", "没有数值行", "净投放≠投放−回笼", "行数与网页不符", "数字与网页不符", "发布滞后异常"]
    for k in keys:
        print(f"  {k:<14} {len(issues[k]):>4}")
    print(f"\n  工具名称变过 {len(regimes) - 1} 次（同一 tool_group 内按组相加才可比）：")
    prev: tuple = ()
    for p, names in regimes:
        new = [x for x in names if x not in prev]
        print(f"    {p} 起：" + ("、".join(new) if prev else f"{len(names)} 种工具"))
        prev = names
    for k in keys:
        if issues[k]:
            print(f"\n  {k}："); show(issues[k], max(n, 12))
    return {k: len(issues[k]) for k in keys}


def main(argv=None) -> int:
    global ALIGNER
    ap = argparse.ArgumentParser(description="解析质量检查")
    ap.add_argument("--series", default="pbc_mpr")
    ap.add_argument("--samples", type=int, default=5)
    ap.add_argument("--only", choices=["pages", "boxes", "sections", "sentences", "metadata", "html", "stats"])
    ap.add_argument("--aligner", default=ALIGNER, help=f"检查哪个对齐器的结果（默认 {ALIGNER}）")
    args = ap.parse_args(argv)
    ALIGNER = args.aligner
    with psycopg.connect(dbname=os.environ.get("PGDATABASE", "policydb")) as conn:
        docs = load_docs(conn, args.series)
        print(f"{args.series}：已解析 {len(docs)} 期；对齐器 {ALIGNER}")
        if docs and "table" in load_sources([(docs[0]["attrs"] or {}).get("source_code")]).popitem()[1].raw:
            check_stats(conn, docs, args.samples)       # 纯数字表：没有句子，期间是月度
            return 0
        if args.only in (None, "metadata"):
            check_metadata(docs, args.samples)
        if docs and docs[0]["parser"].startswith("html_"):     # 网页正文：没有 PDF 排版可参照
            if args.only in (None, "html"):
                check_html(conn, docs, args.samples)
            if args.only in (None, "sentences"):
                check_sentences(conn, docs, args.samples)
            return 0
        if args.only in (None, "pages"):
            check_page_joins(docs, args.samples, 1)
        if args.only in (None, "boxes"):
            check_boxes(conn, docs, args.samples)
        if args.only in (None, "sections"):
            check_sections(conn, docs, args.samples)
        if args.only in (None, "sentences"):
            check_sentences(conn, docs, args.samples)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
