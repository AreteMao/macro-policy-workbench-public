"""程序生成的原文文件：全文（document）、摘录（excerpt）、两期对照稿（prepare_comparison）。只读库，只写 rag/output/。

原文不经 AI 转述：文件全部由程序从库里渲染，开头附官方页面和原文件链接（只给链接，不复制原件、不碰 ~/PolicyData）。
返回给 Agent 的只有路径、大小（字数、估算 token）、章节目录和行号、计数；正文让 Agent 用 Read 按行号读。

  rag/output/docs/      全文      pbc_mpr_2026Q3.md
  rag/output/excerpts/  摘录      pbc_mpr_2026Q1-2026Q3_物价合理回升等2词.md（同名而请求不同时加短哈希）
  rag/output/compare/   对照稿    pbc_mpr_2026Q3_vs_2026Q2.md
  rag/output/reports/   Agent 写的分析报告（程序不碰）

全文格式：Markdown 标题层级同 heading_path；每个正文段落一行，行首 ¶N 是本节第几段（与 cite 的“第几段”一致），
每句前标句编号〔N〕；表格照录成 Markdown 表格并标检索块编号（verify 的 chunk_id）；图表标题、注释留在原位置并标明。
文件开头有章节目录，写明每节（含下级）在文件里的起止行号，方便 Read 的 offset / limit 只读一部分。

确定性：同样的库内容渲染出同样的正文。文件第一行记程序版本、库版本和正文哈希；没变时直接复用已有文件
（不重写，生成时间保持第一次生成的时间）。

  .venv/bin/python -m rag.tools document period=2026Q3
  .venv/bin/python -m rag.tools excerpt "phrases=物价合理回升|价格总水平预期目标" period_from=2026Q1 period_to=2026Q3
  .venv/bin/python -m rag.tools prepare_comparison period=2026Q3
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from rag import tools
from rag.tools import ALIGNER, MODEL, QueryError, _QUOTES, _QUOTES_SQL

REPO = Path(__file__).resolve().parent.parent
OUTPUT = Path(os.environ.get("POLICY_OUTPUT") or REPO / "rag" / "output")
PROGRAM = "docfiles_v1"
GEN = "⟨生成时间⟩"                 # 渲染时的占位：正文哈希不含生成时间，写文件时才换成当前时间
APPENDIX = "__appendix__"          # 对照稿末尾“上期独有章节”

MAX_EXCERPT_PERIODS = 40          # excerpt 一次最多几期
MAX_EXCERPT_PARAS = 200           # excerpt 一次最多几段（扩展、合并之后）
SEM_MIN = 0.70                    # 语义命中的余弦下限，标定见 README“查找和摘录”
SEM_PER_PERIOD = 10               # 每期最多几句语义命中
PAIR_DOUBT = 0.70                 # 改写配对分低于此值标“可能配错”，标定见 README“整份报告对比”
HEAVY = 0.4                       # 改写里相同的字不到这个比例时，不给字级差异，改列上期原句

_CJK = re.compile(r"[　-〿㐀-䶿一-鿿豈-﫿＀-￯]")
_SLUG = re.compile(r"[^0-9A-Za-z一-鿿]+")


# ---------------------------------------------------------------------------
# 共用：文件、大小、链接
# ---------------------------------------------------------------------------

def est_tokens(text: str) -> int:
    """估算 token：汉字和中文标点按 1 字 1 token，其余字符（空白除外）按 3 个 1 token。"""
    cjk = len(_CJK.findall(text))
    other = len(re.sub(r"\s", "", text)) - cjk
    return cjk + round(other / 3)


def _rel(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(REPO))
    except ValueError:
        return str(path)


def _file_info(path: Path, reused: bool) -> dict:
    text = path.read_text(encoding="utf-8")
    return {"path": str(path.resolve()), "file": _rel(path), "chars": len(text), "tokens_est": est_tokens(text),
            "lines": text.count("\n"), "reused": reused}


def _first_line(path: Path) -> str | None:
    if not path.exists():
        return None
    with path.open(encoding="utf-8") as f:
        return f.readline().rstrip("\n")


def _key_line(kind: str, ident: str, lines: list[str]) -> str:
    digest = hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()[:16]
    return f"<!-- policy-rag {PROGRAM} {kind} {ident} body={digest} -->"


def _write(path: Path, kind: str, ident: str, lines: list[str]) -> dict:
    """lines 不含第一行（键）；键没变就复用已有文件。返回文件信息。"""
    key = _key_line(kind, ident, lines)
    if _first_line(path) == key:
        return _file_info(path, True)
    path.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(key + "\n" + "\n".join(lines).replace(GEN, now) + "\n", encoding="utf-8")
    tmp.replace(path)
    return _file_info(path, False)


def _span(a: int, b: int) -> str:
    return f"{a}–{b}"


# ---------------------------------------------------------------------------
# 读一份文件
# ---------------------------------------------------------------------------

@dataclass
class Doc:
    version_id: int
    series: str
    series_name: str
    period: str
    title: str
    published: date | None
    page_url: str | None
    source_url: str | None
    mime: str | None
    parser: str
    sha: str
    canonical: bool
    blocks: list[tuple] = field(default_factory=list)          # (block_id, ordinal, type, heading_path, text)
    sents: dict[int, list[tuple[int, str]]] = field(default_factory=dict)   # block_id → [(句编号, 句子)]
    sent_hp: dict[int, str | None] = field(default_factory=dict)          # 句编号 → heading_path
    sent_text: dict[int, str] = field(default_factory=dict)
    order: list[int] = field(default_factory=list)              # 句编号，全文顺序
    para_no: dict[int, int] = field(default_factory=dict)       # 段落 block_id → 本节第几段
    table_chunk: dict[int, tuple[int, str]] = field(default_factory=dict)   # 表格 block_id → (块编号, 表题)

    @property
    def kind(self) -> str:
        return {"application/pdf": "PDF", "text/html": "网页"}.get(self.mime or "", self.mime or "未知格式")

    def head(self) -> dict:
        return {"series": self.series, "period": self.period, "title": self.title,
                "published": self.published.isoformat() if self.published else None,
                "page_url": self.page_url, "source_url": self.source_url}

    def cite(self) -> str:
        return tools.cite(self.title, self.period, self.published, None)

    def link_lines(self) -> list[str]:
        return [f"- 官方页面：{self.page_url or '（库里没有）'}",
                f"- 原文件（{self.kind}）：{self.source_url or '（库里没有）'}"]


_META = """SELECT v.version_id, ds.code, ds.name, d.period_label, d.title,
                  (d.published_at AT TIME ZONE 'Asia/Shanghai')::date, d.canonical_url, r.url, r.mime_type,
                  v.parser, v.text_sha256, d.canonical_version_id = v.version_id
           FROM text_version v JOIN document d ON d.document_id = v.document_id
           JOIN doc_series ds ON ds.series_id = d.series_id JOIN raw_snapshot r ON r.snapshot_id = v.snapshot_id
           WHERE v.version_id = ANY(%s)"""


def _metas(conn, version_ids: list[int]) -> dict[int, Doc]:
    out = {}
    for r in conn.execute(_META, (list(version_ids),)).fetchall():
        out[r[0]] = Doc(version_id=r[0], series=r[1], series_name=r[2], period=r[3],
                        title=r[4] + ("" if r[11] else "（非当前文本版本）"), published=r[5], page_url=r[6],
                        source_url=r[7], mime=r[8], parser=r[9], sha=r[10], canonical=r[11])
    return out


def _fill(conn, doc: Doc) -> Doc:
    """读进块、句子、段号、表格块编号。"""
    doc.blocks = conn.execute(
        """SELECT block_id, ordinal, block_type, heading_path, text FROM block
           WHERE version_id = %s ORDER BY ordinal""", (doc.version_id,)).fetchall()
    hp_of = {b[0]: b[3] for b in doc.blocks}
    for sid, bid, text in conn.execute(
            "SELECT sentence_id, block_id, text FROM sentence WHERE version_id = %s ORDER BY ordinal",
            (doc.version_id,)).fetchall():
        text = text.replace("\n", " ")
        doc.sents.setdefault(bid, []).append((sid, text))
        doc.sent_hp[sid], doc.sent_text[sid] = hp_of.get(bid), text
        doc.order.append(sid)
    count: dict[str | None, int] = {}
    for bid, _o, btype, hp, _t in doc.blocks:
        if btype == "paragraph":
            count[hp] = count.get(hp, 0) + 1
            doc.para_no[bid] = count[hp]
    chunks = dict(((r[0], (r[1], r[2])) for r in conn.execute(
        """SELECT DISTINCT ON (b.block_id) b.block_id, c.chunk_id, split_part(c.text, E'\\n', 1)
           FROM block b JOIN chunk c ON c.version_id = b.version_id AND c.chunk_type = 'table'
                AND c.char_start <= b.char_start AND b.char_start < c.char_end
           WHERE b.version_id = %s AND b.block_type = 'table' ORDER BY b.block_id, c.chunk_id""",
        (doc.version_id,)).fetchall()))
    prev: list[tuple] = []
    for b in doc.blocks:
        if b[2] == "table":
            cid, first = chunks.get(b[0], (None, ""))
            cap = first if first.startswith("表") else next(
                (p[4] for p in reversed(prev[-3:]) if p[2] == "caption" and p[4].startswith("表")), "")
            doc.table_chunk[b[0]] = (cid, cap.strip() or "（无表题）")
        prev.append(b)
    return doc


def _load(conn, version_id: int) -> Doc:
    metas = _metas(conn, [version_id])
    if version_id not in metas:
        raise QueryError(f"没有文本版本 {version_id}")
    return _fill(conn, metas[version_id])


def _resolve(conn, series: str, period: str) -> Doc:
    d = tools._doc(conn, series, period)               # 校验系列、期次，查不到时给最近的期次
    if not d["version_id"]:
        raise QueryError(f"{series} {d['period']} 没有入库的文本")
    return _load(conn, d["version_id"])


# ---------------------------------------------------------------------------
# 全文
# ---------------------------------------------------------------------------

def _depth(hp: str | None) -> int:
    return len(hp.split(" > ")) if hp else 0


def _leaf(hp: str | None) -> str:
    return hp.split(" > ")[-1] if hp else "正文"


def md_table(text: str) -> list[str]:
    """库里的表格（每行一条、单元格用 | 隔开）→ Markdown 表格；列数不齐的行补空格。"""
    rows = [[c.strip() for c in line.split("|")] for line in text.strip("\n").split("\n") if line.strip()]
    if not rows:
        return ["（空表格）"]
    w = max(len(r) for r in rows)
    rows = [r + [""] * (w - len(r)) for r in rows]
    return ["| " + " | ".join(rows[0]) + " |", "|" + "---|" * w] + ["| " + " | ".join(r) + " |" for r in rows[1:]]


def _ranges(heads: list[tuple[str | None, int, int]], total: int, offset: int) -> dict[str | None, tuple[int, int]]:
    """标题 (heading_path, 层级, 在正文里的下标) → 该节（含下级）在文件里的起止行号（从 1 起）。"""
    out = {}
    for i, (hp, depth, start) in enumerate(heads):
        end = next((s for h, d, s in heads[i + 1:] if d <= depth), total)
        out[hp] = (start + offset + 1, end + offset)
    return out


@dataclass
class Rendered:
    lines: list[str]                                  # 不含第一行（键）
    toc: dict[str | None, tuple[int, int]]            # heading_path → 起止行号（文件行号，键算第 1 行）
    counts: dict
    order: list[str | None]                           # 标题顺序


def render_doc(doc: Doc) -> Rendered:
    """全文渲染，确定性（同样的库内容 → 同样的行）。"""
    body: list[str] = []
    heads: list[tuple[str | None, int, int]] = []
    n_tab = 0
    for bid, _o, btype, hp, text in doc.blocks:
        if btype == "heading":
            heads.append((hp, _depth(hp), len(body)))
            body += ["#" * min(_depth(hp) + 1, 6) + " " + _leaf(hp), ""]
        elif btype == "paragraph":
            body += [f"¶{doc.para_no[bid]} " + "".join(f"〔{sid}〕{t}" for sid, t in doc.sents.get(bid, [])), ""]
        elif btype == "table":
            n_tab += 1
            cid, _cap = doc.table_chunk.get(bid, (None, ""))
            body += [f"〔表格 · 块 {cid}〕" if cid else "〔表格（没有检索块，verify 核对不了）〕", ""] + md_table(text) + [""]
        else:
            tag = {"caption": "图表标题", "footnote": "注释"}.get(btype, btype)
            body += [f"〔{tag}〕" + text.replace("\n", " "), ""]
    if not heads:                                     # 例会新闻稿：没有章节，整篇算一节
        heads = [(None, 0, 0)]
    counts = {"sections": sum(1 for h in heads if h[0]), "paragraphs": len(doc.para_no), "sentences": len(doc.order),
              "tables": n_tab}
    head = [f"# 《{doc.title}》{doc.period}", "",
            f"- 系列：{doc.series_name}（{doc.series}）· 期次 {doc.period} · "
            f"发布 {doc.published.isoformat() if doc.published else '日期不详'}",
            *doc.link_lines(),
            f"- 生成：{GEN} · 程序 {PROGRAM} · 库版本 version_id {doc.version_id}（解析器 {doc.parser}）",
            f"- 计数：{counts['sections']} 节 · {counts['paragraphs']} 段 · {counts['sentences']} 句 · {n_tab} 个表格",
            "- 格式：每个正文段落一行，行首 ¶N 是本节第几段（cite 的“第几段”），〔N〕是句编号（引用和 verify 都用它）；"
            "表格标检索块编号（verify 的 chunk_id）；〔图表标题〕〔注释〕留在原位置。",
            "", "## 目录（行号：本节含下级在本文件的起止行，供 Read 的 offset / limit）", "", "| 章节 | 行 |", "|---|---|"]
    offset = 1 + len(head) + len(heads) + 2          # 第一行是键；目录每节一行，后面一个空行、一条分隔线
    toc = _ranges(heads, len(body), offset)
    rows = [f"| {'　' * max(d - 1, 0)}{_leaf(hp)} | {_span(*toc[hp])} |" for hp, d, _ in heads]
    lines = head + rows + ["", "---"] + body
    assert len(head) + len(rows) + 2 + 1 == offset
    return Rendered(lines, toc, counts, [h[0] for h in heads])


def _doc_path(out: Path, doc: Doc) -> Path:
    suffix = "" if doc.canonical else f"_v{doc.version_id}"
    return out / "docs" / f"{doc.series}_{doc.period}{suffix}.md"


def _write_doc(doc: Doc, out: Path) -> tuple[dict, Rendered]:
    r = render_doc(doc)
    info = _write(_doc_path(out, doc), "doc", f"{doc.series} {doc.period} version_id={doc.version_id} "
                                                f"sha={doc.sha[:12]}", r.lines)
    return info, r


def document(conn, period: str, series: str = "pbc_mpr", *, out_dir: Path | None = None) -> dict:
    """生成某期全文文件（rag/output/docs/），返回路径、大小、章节目录和行号、计数。不返回正文。"""
    doc = _resolve(conn, series, period)
    if not doc.blocks:
        raise QueryError(f"{series} {doc.period} 没有正文块（pbc_ops 只有数字表）")
    info, r = _write_doc(doc, Path(out_dir or OUTPUT))
    return {"file": info, "document": doc.head(), "cite": doc.cite(), "counts": r.counts,
            "toc": [{"section": hp or "全文", "lines": _span(*r.toc[hp])} for hp in r.order],
            "note": "用 Read 按 toc 的行号读（offset = 起始行，limit = 行数）；回复里给出文件链接和原件链接，不转述原文"}


# ---------------------------------------------------------------------------
# 摘录
# ---------------------------------------------------------------------------

def merge_adjacent(items: list[tuple]) -> list[list[tuple]]:
    """[(章节, 段号, …)]（已按原文顺序）→ 相邻或重叠的段并成一段摘录：同一章节、段号相连或相同。"""
    spans: list[list[tuple]] = []
    for it in items:
        if spans and spans[-1][-1][0] == it[0] and it[1] <= spans[-1][-1][1] + 1:
            if it[1] > spans[-1][-1][1]:
                spans[-1].append(it)
        else:
            spans.append([it])
    return spans


def _range_versions(conn, series: str, period, period_from, period_to) -> tuple[list[tuple], str, str]:
    tools._series_list(conn, series)
    if period:
        period_from = period_to = period
    p_from = tools.parse_period(period_from)[1] if period_from else date(1900, 1, 1)
    p_to = tools.parse_period(period_to)[1] if period_to else date(2999, 1, 1)
    rows = conn.execute(
        """SELECT d.canonical_version_id, d.period_label,
                  EXISTS (SELECT 1 FROM sentence s WHERE s.version_id = d.canonical_version_id)
           FROM document d JOIN doc_series ds ON ds.series_id = d.series_id
           WHERE ds.code = %s AND d.canonical_version_id IS NOT NULL AND d.period_start BETWEEN %s AND %s
           ORDER BY d.period_start""", (series, p_from, p_to)).fetchall()
    if not rows:
        raise QueryError(f"{series} 在所选期次范围内没有文件；用 list_documents(series) 看有哪些期")
    if len(rows) > MAX_EXCERPT_PERIODS:
        raise QueryError(f"所选范围有 {len(rows)} 期，一次最多 {MAX_EXCERPT_PERIODS} 期：请收窄 period_from / period_to，"
                         "或先用 phrase_timeline 看哪些期出现")
    return rows, rows[0][1], rows[-1][1]


def _phrase_hits(conn, terms: list[str], vids: list[int]) -> tuple[dict[int, list[str]], bool]:
    """句编号 → 命中的词。匹配规则同 phrase_timeline：单个说法在重点表述清单里时用清单的出现记录（含排除规则），
    否则逐句查找原文（忽略引号）。返回 (命中, 是否用了清单)。"""
    p = conn.execute("SELECT phrase_id, text FROM phrase WHERE text = %s", (terms[0],)).fetchone() \
        if len(terms) == 1 else None
    if p:
        rows = conn.execute(
            """SELECT s.sentence_id, s.text FROM phrase_occurrence po JOIN sentence s ON s.sentence_id = po.sentence_id
               WHERE po.phrase_id = %s AND s.version_id = ANY(%s)""", (p[0], vids)).fetchall()
        return {sid: [p[1]] for sid, _t in rows}, True
    rows = conn.execute(
        f"""SELECT s.sentence_id, s.text FROM sentence s
            WHERE s.version_id = ANY(%s) AND EXISTS (SELECT 1 FROM unnest(%s::text[]) t
                  WHERE strpos(regexp_replace(s.text, '{_QUOTES_SQL}', '', 'g'), t) > 0)""", (vids, terms)).fetchall()
    return {sid: [t for t in terms if t in _QUOTES.sub("", text)] for sid, text in rows}, False


def _semantic_hits(conn, qvec: str, vids: list[int]) -> dict[int, float]:
    rows = conn.execute(
        """SELECT s.sentence_id, s.version_id, 1 - (e.embedding <=> %(q)s::halfvec) AS cos
           FROM sentence_embedding e JOIN sentence s ON s.sentence_id = e.sentence_id
           WHERE e.model = %(m)s AND s.version_id = ANY(%(v)s) AND 1 - (e.embedding <=> %(q)s::halfvec) >= %(min)s
           ORDER BY cos DESC, s.sentence_id""", {"q": qvec, "m": MODEL, "v": vids, "min": SEM_MIN}).fetchall()
    per: dict[int, int] = {}
    out = {}
    for sid, vid, cos in rows:
        per[vid] = per.get(vid, 0) + 1
        if per[vid] <= SEM_PER_PERIOD:
            out[sid] = round(float(cos), 3)
    return out


def _slug(s: str, n: int = 16) -> str:
    return _SLUG.sub("", s)[:n] or "摘录"


def excerpt(conn, phrases: str | None = None, series: str = "pbc_mpr", period: str | None = None,
            period_from: str | None = None, period_to: str | None = None, query: str | None = None,
            unit: str = "paragraph", semantic: bool = False, *, qvec: str | None = None,
            out_dir: Path | None = None) -> dict:
    """按词组逐句穷举找句子，扩展到所在段落（unit=section 时扩展到整节），相邻段落合并，生成摘录文件。
    semantic=True 时再用 query 做向量检索补充（余弦 ≥ SEM_MIN，每期最多 SEM_PER_PERIOD 句），单独计数。
    没命中的期次也列出来（否定性结论要用）。返回路径、统计、每期在文件里的行号；不返回正文。"""
    if unit not in ("paragraph", "section"):
        raise QueryError("unit 只能是 paragraph（段落，默认）或 section（整节）")
    terms = [t for t in (_QUOTES.sub("", x).strip() for x in str(phrases or "").split("|")) if t]
    query = (query or "").strip() or None
    if semantic and not query:
        raise QueryError("semantic=True 时要给 query（用自然语言描述主题）")
    if query and not semantic:
        raise QueryError("query 只在 semantic=True 时用；默认按 phrases 逐句穷举，词组用 | 隔开")
    if not terms and not semantic:
        raise QueryError("给 phrases（用 | 隔开几个说法），或 semantic=True 加 query")
    rows, first, last = _range_versions(conn, series, period, period_from, period_to)
    vids = [r[0] for r in rows]
    hits, listed = _phrase_hits(conn, terms, vids) if terms else ({}, False)
    sem = {}
    if semantic:
        sem = {k: v for k, v in _semantic_hits(conn, qvec or tools.embed_query(query), vids).items() if k not in hits}

    metas = _metas(conn, vids)
    hit_vid = {r[0] for r in conn.execute("SELECT DISTINCT version_id FROM sentence WHERE sentence_id = ANY(%s)",
                                          (list(hits) + list(sem),)).fetchall()} if hits or sem else set()
    docs = {vid: (_fill(conn, metas[vid]) if vid in hit_vid else metas[vid]) for vid in vids}

    per_period, by_section, spans_of, total_paras = [], defaultdict(int), {}, 0
    for vid, label, has_text in rows:
        doc = docs[vid]
        if vid not in hit_vid:
            per_period.append({"period": label, "sentences": 0, "paragraphs": 0, "has_text": bool(has_text)})
            continue
        hit_blocks = {}
        for bid, _o, btype, hp, _t in doc.blocks:
            if btype == "paragraph" and any(sid in hits or sid in sem for sid, _ in doc.sents.get(bid, [])):
                hit_blocks[bid] = hp
        if unit == "section":
            secs = set(hit_blocks.values())
            keep = [b for b in doc.blocks if b[2] == "paragraph" and b[3] in secs]
        else:
            keep = [b for b in doc.blocks if b[0] in hit_blocks]
        spans = merge_adjacent([(b[3], doc.para_no[b[0]], b[0]) for b in keep])
        spans_of[vid] = spans
        n_sent = sum(1 for sid in doc.order if sid in hits or sid in sem)
        per_period.append({"period": label, "sentences": n_sent, "paragraphs": len(keep), "has_text": True})
        total_paras += len(keep)
        for sid in doc.order:
            if sid in hits or sid in sem:
                by_section[" > ".join((doc.sent_hp[sid] or "正文").split(" > ")[:2])] += 1
    if total_paras > MAX_EXCERPT_PARAS:
        busy = "、".join(f"{p['period']} {p['paragraphs']} 段" for p in per_period if p["paragraphs"])
        raise QueryError(f"命中 {total_paras} 段，超过一次 {MAX_EXCERPT_PARAS} 段的上限：收窄期次范围、用更具体的说法"
                         + ("，或改用 unit=paragraph" if unit == "section" else "") + f"。各期段数：{busy}")

    no_hit = [p["period"] for p in per_period if p["has_text"] and not p["sentences"]]
    no_text = [p["period"] for p in per_period if not p["has_text"]]
    req = {"series": series, "from": first, "to": last, "phrases": terms, "query": query, "unit": unit,
           "semantic": bool(semantic)}
    req_hash = hashlib.sha256(json.dumps(req, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:8]
    stats = {"sentences": len(hits) + len(sem), "phrase_hits": len(hits), "semantic_hits": len(sem),
             "paragraphs": total_paras, "excerpts": sum(len(s) for s in spans_of.values()),
             "periods": len(rows), "periods_with_hits": len(rows) - len(no_hit) - len(no_text),
             "no_hit_periods": no_hit,
             "by_period": [{k: v for k, v in p.items() if k != "has_text"} for p in per_period]}
    if no_text:
        stats["periods_without_text"] = no_text
    stats["exhaustive"] = bool(terms) and not listed and not no_text

    what = "、".join(terms) if terms else ""
    how = ([f"词组逐句穷举（忽略引号）：{what}" if not listed else f"重点表述清单的出现记录（含排除规则）：{what}"]
           if terms else []) + ([f"语义检索补充：{query}（余弦 ≥ {SEM_MIN}，每期最多 {SEM_PER_PERIOD} 句）"] if semantic else [])
    head = [f"# 摘录：{what or query}", "",
            f"- 系列：{series} · 期次 {first}" + (f"–{last}" if last != first else "") + f"（{len(rows)} 期）",
            "- 查找：" + "；".join(how),
            f"- 单位：{'段落' if unit == 'paragraph' else '整节'}，相邻段落已合并；命中句加粗，段末注明命中的词",
            f"- 生成：{GEN} · 程序 {PROGRAM} · 库版本 version_id " + "、".join(str(v) for v in vids),
            f"- 统计：命中 {stats['sentences']} 句（词组 {len(hits)}，语义 {len(sem)}），{total_paras} 段，"
            f"{stats['excerpts']} 处摘录；{stats['periods_with_hits']} / {len(rows)} 期有命中",
            "- 按期：" + "；".join(f"{p['period']} {p['sentences']} 句 {p['paragraphs']} 段" if p["sentences"] else
                                 f"{p['period']} {'该期无命中' if p['has_text'] else '没有正文'}" for p in per_period),
            "- 按章节：" + ("；".join(f"{k} {v} 句" for k, v in sorted(by_section.items(), key=lambda x: (-x[1], x[0])))
                          or "无"),
            "- 该期无命中：" + ("、".join(no_hit) or "无") + ("（没有正文：" + "、".join(no_text) + "）" if no_text else ""),
            "- 原文只由程序摘录，不经转述；引用用句编号，交付前用 verify 核对。", ""]
    body: list[str] = []
    marks: list[tuple[str, int]] = []
    for vid, label, has_text in rows:
        doc = docs[vid]
        marks.append((label, len(body)))
        body += [f"## {label} · 《{doc.title}》（{doc.published.isoformat() if doc.published else '发布日期不详'} 发布）",
                 "", *doc.link_lines(), ""]
        if vid not in spans_of:
            body += ["该期无命中。" if has_text else "该期没有可检索的正文。", ""]
            continue
        for span in spans_of[vid]:
            hp = span[0][0]
            nums = f"¶{span[0][1]}" + (f"–¶{span[-1][1]}" if len(span) > 1 else "")
            body += [f"### {hp or '正文'} · {nums}", ""]
            for _hp, n, bid in span:
                parts, notes = [], []
                for sid, t in doc.sents.get(bid, []):
                    if sid in hits:
                        parts.append(f"**〔{sid}〕{t}**")
                        notes.append(f"〔{sid}〕" + "、".join(hits[sid]))
                    elif sid in sem:
                        parts.append(f"**〔{sid}〕{t}**")
                        notes.append(f"〔{sid}〕语义命中（余弦 {sem[sid]:.2f}）")
                    else:
                        parts.append(f"〔{sid}〕{t}")
                body += [f"¶{n} " + "".join(parts)] + (["命中：" + "；".join(notes)] if notes else []) + [""]
    offset = 1 + len(head)
    ends = [m[1] for m in marks[1:]] + [len(body)]
    periods = [{"period": label, "lines": _span(s + offset + 1, e + offset)} for (label, s), e in zip(marks, ends)]

    name = f"{series}_{first}" + (f"-{last}" if last != first else "") + "_" + \
           (_slug(terms[0]) + (f"等{len(terms)}词" if len(terms) > 1 else "") if terms else _slug(query)) + \
           ("_整节" if unit == "section" else "") + ("_语义" if semantic else "")
    out = Path(out_dir or OUTPUT) / "excerpts"
    path = out / f"{name}.md"
    ident = f"req={req_hash}"
    existing = _first_line(path)
    if existing and f" {ident} " not in existing:
        path = out / f"{name}_{req_hash[:6]}.md"
    info = _write(path, "excerpt", ident, head + body)
    return {"file": info, "request": req, "stats": stats, "periods": periods,
            "by_section": [{"section": k, "sentences": v} for k, v in
                           sorted(by_section.items(), key=lambda x: (-x[1], x[0]))[:20]],
            "note": "回复里给文件链接、原件链接和统计，不转述摘录内容；否定性结论看 no_hit_periods 和 exhaustive"}


# ---------------------------------------------------------------------------
# 对照稿
# ---------------------------------------------------------------------------

def _pick(conn, new: Doc, against: str) -> tuple[int, str, int]:
    cands = conn.execute(
        """SELECT c.comparison_id, c.compare_type, c.base_version_id, b.period_label
           FROM comparison c JOIN document b ON b.canonical_version_id = c.base_version_id
           WHERE c.new_version_id = %s AND c.aligner = %s ORDER BY c.created_at DESC""",
        (new.version_id, ALIGNER)).fetchall()
    want = str(against).strip().lower()
    pick = [c for c in cands if (c[1] == want if want in ("prev", "yoy") else c[3] == tools.parse_period(against)[0])]
    if not pick:
        have = "、".join(f"{c[1]}（{c[3]}）" for c in cands) or "无"
        raise QueryError(f"{new.series} {new.period} 没有对 {against} 的对比（{ALIGNER}）。现有：{have}"
                         + tools.not_ready(conn, new.series, new.period))
    return pick[0][0], pick[0][1], pick[0][2]


@dataclass
class Row:
    change_id: int
    match: str
    placement: str | None
    content: str | None
    old: int | None
    new: int | None
    link: str | None
    score: float | None
    char_diff: list | None
    slot_diff: list | None
    text_diff: list | None

    @property
    def flip(self) -> bool:
        return any(x.get("flip") for x in self.slot_diff or [])


_TABLE_NORM = re.compile(r"^表\s*\d+|\d+|第?[一二三四]季度|前三季度|上半年|前两个月|[年月～~\-—至末]|\s")


def _match_tables(new: Doc, old: Doc) -> dict[int, int | None]:
    """本期表格 block → 上期表题最像的表格块编号（去掉表号、年月数字后比较，相似度 ≥ 85）。"""
    from rapidfuzz import fuzz
    olds = [(cid, _TABLE_NORM.sub("", cap)) for cid, cap in old.table_chunk.values() if cid]
    out = {}
    n_new = max(len(new.table_chunk), 1)
    for i, (bid, (_cid, cap)) in enumerate(new.table_chunk.items()):
        key = _TABLE_NORM.sub("", cap)
        best = max(((fuzz.ratio(key, k), -abs(i / n_new - j / max(len(olds), 1)), cid)
                    for j, (cid, k) in enumerate(olds)), default=None)
        out[bid] = best[2] if best and best[0] >= 85 else None
    return out


class Correspond:
    """章节对应（section_correspondence）：上期章节 → 本期章节、本期章节 → 上期章节，按锚点数取最强的一条。"""

    def __init__(self, conn, cid: int, new: Doc, old: Doc) -> None:
        from analysis.align import numpath
        self.numpath = numpath
        self.rows = conn.execute(
            """SELECT granularity, relation, new_section, old_section, anchors FROM section_correspondence
               WHERE comparison_id = %s ORDER BY granularity, new_section NULLS FIRST, old_section NULLS FIRST, relation""",
            (cid,)).fetchall()
        self.new_hp = self._paths(new)
        self.old_hp = self._paths(old)
        self._gone: set[str] | None = None

    def _paths(self, doc: Doc) -> dict[str, str]:
        out: dict[str, str] = {}
        for b in doc.blocks:
            if b[3]:
                out.setdefault(self.numpath(b[3]), b[3])
        return out

    @staticmethod
    def strong(r: tuple) -> bool:
        """算不算对应：标题相同（title_only），或至少 2 个锚点，或只有 1 个锚点但两节一一对应（match）。
        专栏只有 1 个锚点不算（常是一句泛泛的定义被配上，两个专栏讲的不是一回事）。"""
        _g, rel, ns, os_, anchors = r
        if rel == "title_only":
            return True
        if ns is None or os_ is None:
            return False
        box = "专栏" in ns or "专栏" in os_
        return anchors >= 2 or (anchors == 1 and rel == "match" and not box)

    def _best(self, gran: str, side: str, key: str) -> str | None:
        i, j = (3, 2) if side == "old" else (2, 3)       # 给上期章节找本期，或反过来
        cands = [r for r in self.rows if r[0] == gran and r[i] == key and self.strong(r)]
        if not cands:
            return None
        return max(cands, key=lambda r: (r[4], r[1] != "title_only"))[j]

    def _known(self, gran: str, side: str, key: str) -> bool:
        i = 3 if side == "old" else 2
        return any(r[0] == gran and r[i] == key for r in self.rows)

    def new_of_old(self, old_hp: str | None) -> str | None | bool:
        """上期章节 → 本期 heading_path；对不上返回 False（上期独有章节）。无章节（例会）对无章节。"""
        if not old_hp:
            return None
        key = self.numpath(old_hp)
        k = self._best("section", "old", key)
        if k is None:
            if self._known("section", "old", key):
                return False
            return old_hp if old_hp in self.new_hp.values() else False
        return self.new_hp.get(k, False)

    def old_of_new(self, new_hp: str | None) -> str | None:
        if not new_hp:
            return None
        key = self.numpath(new_hp)
        gran = "part" if _depth(new_hp) == 1 else "section"
        k = self._best(gran, "new", key)
        if k is not None:
            return self.old_hp.get(k)
        if self._known(gran, "new", key):                # 有记录但都不算对应（本期新出现、只有弱对应）
            return None
        if new_hp in self.old_hp.values():               # 只有标题、没有句子的章节：同名就算
            return new_hp
        return None

    def is_new(self, new_hp: str | None) -> bool:
        if not new_hp:
            return False
        key = self.numpath(new_hp)
        rel = [r for r in self.rows if r[0] == "section" and r[2] == key]
        return bool(rel) and not any(self.strong(r) for r in rel)

    def dropped(self, old_hp: str | None) -> bool:
        if not old_hp:
            return False
        key = self.numpath(old_hp)
        if self._gone is None:
            olds = {r[3] for r in self.rows if r[0] == "section" and r[3] is not None}
            self._gone = olds - {r[3] for r in self.rows if r[0] == "section" and self.strong(r)}
        return key in self._gone or any(key.startswith(g + "/") for g in self._gone)


def _stats_line(c: dict) -> str:
    names = [("same", "原样"), ("moved", "移动"), ("data", "数据更新"), ("rewrite", "改写"), ("added", "新增"),
             ("deleted", "删除"), ("flip", "方向反转")]
    return " · ".join(f"{zh} {c.get(k, 0)}" for k, zh in names if k != "moved" or c.get(k))


def _render_diff(ops) -> str:
    from analysis.show import render
    return render(ops or [], False)


class Redline:
    """对照稿：以本期全文顺序为底，按本期章节组织；删除句插回上期原来的位置；上期独有章节放在末尾。"""

    def __init__(self, conn, cid: int, new: Doc, old: Doc) -> None:
        from analysis.rewrite_hints import NOTE, comparison_hints, components
        from analysis.rewrite_labels import comparison_labels
        self.new, self.old, self.cid = new, old, cid
        self.labels = comparison_labels(conn, cid)      # (旧句, 新句) → 标签；库里没有视图或没判过时为空
        self.rows = [Row(*r) for r in conn.execute(
            """SELECT change_id, match, placement, content, old_sentence_id, new_sentence_id, link, score,
                      char_diff, slot_diff, text_diff
               FROM sentence_change WHERE comparison_id = %s ORDER BY change_id""", (cid,)).fetchall()]
        self.corr = Correspond(conn, cid, new, old)
        self.hints = comparison_hints(conn, cid)
        self.hint_note = NOTE
        paired = [r for r in self.rows if r.match == "paired"]
        self.group: dict[int, list[Row]] = {}           # change_id → 同组的行（拆分、合并）
        for comp in components([{"old": r.old, "new": r.new, "row": r} for r in paired]):
            rs = [x["row"] for x in comp]
            for r in rs:
                self.group[r.change_id] = rs
        self.by_new: dict[int, list[Row]] = defaultdict(list)
        self.by_old: dict[int, list[Row]] = defaultdict(list)
        for r in self.rows:
            if r.new:
                self.by_new[r.new].append(r)
            if r.old:
                self.by_old[r.old].append(r)
        self.tables = _match_tables(new, old)

    # ---- 条目 ----
    def _ids(self, news: list[int], olds: list[int], same: bool = False) -> str:
        n = "、".join(str(x) for x in news)
        o = "、".join(str(x) for x in olds)
        return f"〔句 {n} {'=' if same else '←'} 上期 {o}〕"

    def label_of(self, rows: list[Row]):
        """一组的标签（组内每行待分类改写都判过、判法相同），没有返回 None。"""
        from analysis.rewrite_labels import group_label
        return group_label(rows, self.labels)

    def _hint_lines(self, rows: list[Row]) -> list[str]:
        out = []
        lb = self.label_of(rows)
        if lb:
            out.append("  " + lb.line())
        h = next((self.hints[(r.old, r.new)] for r in rows if (r.old, r.new) in self.hints), None)
        if h and h["hints"]:
            out.append("  提示：" + "；".join(x["hint"] for x in h["hints"]) + "（规则提示，不是结论）")
        scores = [r.score for r in rows if r.score is not None]
        if scores and max(scores) < PAIR_DOUBT and any(r.content is None for r in rows):
            out.append(f"  可能配错：配对分 {max(scores):.2f}（低于 {PAIR_DOUBT}），自己对照新旧两句判断")
        return out

    def _diff_lines(self, ops: list | None, old_text: str, label: str = "差异") -> list[str]:
        """字级差异；相同的字不到四成时差异读不出来，改列上期原句。"""
        ops = ops or []
        same = sum(len(op["text"]) for op in ops if op["op"] == "eq")
        new_len = sum(len(op["text"]) for op in ops if op["op"] != "del")
        if ops and same < HEAVY * max(len(old_text), new_len, 1):
            return [f"  上期：{old_text}（改动较大，不给字级差异）"]
        return [f"  {label}：{_render_diff(ops)}"]

    def pair_item(self, r: Row) -> tuple[str, list[str]]:
        text = self.new.sent_text[r.new]
        moved = r.placement == "moved"
        where = [f"  原在：上期 {self.old.sent_hp.get(r.old) or '正文'}"] if moved else []
        flip = "〔反转〕" if r.flip else ""
        if r.content == "identical":
            return ("moved" if moved else "same"), [f"- {'〔移〕' if moved else ''}{self._ids([r.new], [r.old], True)}{text}"] + where
        if r.content == "data_update":
            from analysis.show import render_slots
            lines = [f"- 〔数〕{flip}{'〔移〕' if moved else ''}{self._ids([r.new], [r.old])}{text}",
                     f"  数据：{render_slots(r.slot_diff)}"]
            if r.text_diff and any(op["op"] != "eq" for op in r.text_diff):
                lines.append(f"  文字：{_render_diff(r.text_diff)}")
            return "data", lines + where
        tag = {"rewording": "〔改·措辞〕", "substantive": "〔改·实质〕"}.get(r.content, "〔改〕")
        lines = [f"- {tag}{flip}{'〔移〕' if moved else ''}{self._ids([r.new], [r.old])}{text}"]
        lines += self._diff_lines(r.char_diff, self.old.sent_text[r.old])
        if r.flip:
            from analysis.show import render_slots
            lines.append(f"  数据：{render_slots(r.slot_diff)}")
        return "rewrite", lines + where + self._hint_lines([r])

    def group_item(self, rows: list[Row]) -> tuple[str, list[str], list[int], str]:
        from analysis.align import char_diff
        from analysis.show import render_slots
        new_pos = {s: i for i, s in enumerate(self.new.order)}
        old_pos = {s: i for i, s in enumerate(self.old.order)}
        news = sorted({r.new for r in rows}, key=new_pos.get)
        olds = sorted({r.old for r in rows}, key=old_pos.get)
        kind = "合并" if len(news) == 1 else "拆分" if len(olds) == 1 else "拆合"
        contents = {r.content for r in rows}
        typ = "same" if contents == {"identical"} else "data" if contents <= {"identical", "data_update"} else "rewrite"
        tag = {"same": "", "data": "〔数", "rewrite": "〔改"}[typ]
        tag = f"{tag}·{kind}〕" if tag else f"〔{kind}〕"
        flip = "〔反转〕" if any(r.flip for r in rows) else ""
        moved = "〔移〕" if any(r.placement == "moved" for r in rows) else ""
        lines = [f"- {tag}{flip}{moved}{self._ids(news, olds)}"]
        lines += [f"  本期 {s}：{self.new.sent_text[s]}" for s in news]
        lines += [f"  上期 {s}：{self.old.sent_text[s]}" for s in olds]
        if typ != "same":
            old_all = "".join(self.old.sent_text[s] for s in olds)
            diff = char_diff(old_all, "".join(self.new.sent_text[s] for s in news))
            dl = self._diff_lines(diff, old_all, "差异（上期各句连起来 → 本期各句连起来）")
            if not dl[0].startswith("  上期："):         # 改动较大时上期原句上面已经列了
                lines += dl
        slots = [x for r in rows for x in (r.slot_diff or [])]
        if slots and (typ == "data" or flip):
            lines.append(f"  数据：{render_slots(slots)}")
        if moved:
            lines.append("  原在：上期 " + "、".join(sorted({self.old.sent_hp.get(r.old) or '正文' for r in rows
                                                       if r.placement == 'moved'})))
        return typ, lines + self._hint_lines(rows), news, kind

    def deleted_item(self, sid: int) -> list[str]:
        return [f"- 〔删〕〔上期 {sid}〕~~{self.old.sent_text[sid]}~~"]

    # ---- 排版 ----
    def build(self) -> dict:
        """返回 {entries, appendix, stray_tables}：entries 是按本期顺序排好的条目（含插回的删除句）。"""
        new = self.new
        entries: list[dict] = []                        # {sec, kind, lines, typ?, para?}
        slot_of: dict[int, int] = {}                    # 本期句编号 → 所在条目下标
        done: set[int] = set()
        sec = None
        for bid, _o, btype, hp, _t in new.blocks:
            if btype == "heading":
                sec = hp
                entries.append({"sec": hp, "kind": "heading"})
                continue
            if btype == "table":
                cid, cap = new.table_chunk[bid]
                oc = self.tables.get(bid)
                entries.append({"sec": hp, "kind": "table", "lines": [
                    f"- 〔表格〕{cap}：见本期全文 块 {cid}" + (f" / 上期全文 块 {oc}" if oc else " / 上期没有对应表格")]})
                continue
            if btype != "paragraph":
                continue
            sec = hp
            entries.append({"sec": hp, "kind": "para", "n": new.para_no[bid]})
            for sid, _text in new.sents.get(bid, []):
                rows = [r for r in self.by_new.get(sid, []) if r.match in ("paired", "added")]
                if not rows:
                    continue
                if rows[0].match == "added":
                    entries.append({"sec": hp, "kind": "item", "typ": "added", "rows": rows,
                                    "lines": [f"- 〔新〕〔句 {sid}〕{new.sent_text[sid]}"]})
                    slot_of[sid] = len(entries) - 1
                    continue
                grp = self.group[rows[0].change_id]
                if len(grp) == 1:
                    typ, lines = self.pair_item(rows[0])
                    entries.append({"sec": hp, "kind": "item", "typ": typ, "lines": lines, "flip": rows[0].flip,
                                    "rows": [rows[0]]})
                    slot_of[sid] = len(entries) - 1
                    continue
                gid = min(r.change_id for r in grp)
                if gid in done:
                    first = slot_of[sid]
                    if first != len(entries) - 1:   # 组里的句子不挨着：留一行指回去
                        entries.append({"sec": hp, "kind": "pointer",
                                        "lines": [f"- （句 {sid} 已列在上文{entries[first]['label']}）"]})
                    continue
                typ, lines, news, kind = self.group_item(grp)
                entries.append({"sec": hp, "kind": "item", "typ": typ, "lines": lines, "flip": any(r.flip for r in grp),
                                "label": f"句 {news[0]} 处的{kind}组", "rows": grp})
                done.add(gid)
                for s in news:
                    slot_of[s] = len(entries) - 1
        del sec

        # 删除句插回上期原来的位置：
        #   1. 上期同一节里、它前面最近一个配上且没搬家的句子 → 插在那句对应的本期句之后；
        #   2. 前面没有：同一节里它后面最近一个这样的句子 → 插在那句对应的本期句之前；
        #   3. 都没有：放在对应的本期章节末尾；本期没有对应章节（上期独有章节）→ 文件末尾整节照录。
        after: dict[int, list[int]] = defaultdict(list)       # 条目下标 → 插在它后面的删除句
        before: dict[int, list[int]] = defaultdict(list)      # 条目下标 → 插在它前面的删除句
        at_end: dict[str | None, list[int]] = defaultdict(list)  # 本期章节 → 放在节末的删除句（"__appendix__"：放末尾）
        last_anchor: dict[str | None, int] = {}
        waiting: dict[str | None, list[int]] = defaultdict(list)  # 同一节里还没遇到前一个锚点的删除句
        for sid in self.old.order:
            hp = self.old.sent_hp[sid]
            rows = self.by_old.get(sid, [])
            same = [r for r in rows if r.match == "paired" and r.placement == "same" and r.new in slot_of]
            if same:
                slot = slot_of[same[0].new]
                before[slot].extend(waiting.pop(hp, []))
                last_anchor[hp] = slot
                continue
            if not rows or rows[0].match != "deleted" or self.corr.dropped(hp):
                continue                                 # 上期独有章节的句子：整节放到末尾
            if hp in last_anchor:
                after[last_anchor[hp]].append(sid)
            else:
                waiting[hp].append(sid)
        for hp, sids in waiting.items():
            target = self.corr.new_of_old(hp)
            at_end[APPENDIX if target is False else target].extend(sids)
        return {"entries": entries, "after": after, "before": before, "at_end": at_end}

    def render(self) -> tuple[list[str], dict[str | None, tuple[int, int]], dict, dict]:
        """渲染正文（不含文件头和目录）。返回 (行, 本期章节 → 行区间（正文下标，0 起）, 各节统计, 上期独有章节行区间)。
        同时记下 self.placed：[(所在本期章节, 条目, 正文下标)]，条目是 item（带 rows）或 del（带 sid）；
        上期独有章节里的删除句章节记为 APPENDIX。变化摘要（rag/summary.py）按它计数、给行号。"""
        b = self.build()
        entries, after, before, at_end = b["entries"], b["after"], b["before"], b["at_end"]
        stats: dict[str | None, dict] = defaultdict(lambda: defaultdict(int))
        seq: list[tuple[str | None, dict]] = []          # 展开后的顺序：(章节, 条目)
        cur = None

        def flush(sec):
            for s in at_end.get(sec, []):
                seq.append((sec, {"kind": "del", "sid": s, "end": True}))

        started = False
        for i, e in enumerate(entries):
            if e["kind"] == "heading":
                if started:
                    flush(cur)
                cur, started = e["sec"], True
                seq.append((cur, e))
                continue
            if not started:
                cur, started = e["sec"], True
            for s in before.get(i, []):
                seq.append((cur, {"kind": "del", "sid": s}))
            seq.append((cur, e))
            for s in after.get(i, []):
                seq.append((cur, {"kind": "del", "sid": s}))
        flush(cur)
        for sec, e in seq:
            if e["kind"] == "item":
                stats[sec][e["typ"]] += 1
                stats[sec]["flip"] += bool(e.get("flip"))
            elif e["kind"] == "del":
                stats[sec]["deleted"] += 1

        def subtree(hp):
            tot: dict[str, int] = defaultdict(int)
            for k, v in stats.items():
                if k == hp or (hp and k and k.startswith(hp + " > ")) or hp is None:
                    for a, n in v.items():
                        tot[a] += n
            return tot

        lines: list[str] = []
        heads: list[tuple[str | None, int, int]] = []
        self.placed = []
        last_para = None
        end_note = False
        for sec, e in seq:
            k = e["kind"]
            if k == "heading":
                lines.append("")
                heads.append((sec, _depth(sec), len(lines)))
                lines += ["#" * min(_depth(sec) + 1, 6) + " " + _leaf(sec) + (" 〔新〕" if self.corr.is_new(sec) else ""),
                          f"本节（含下级）：{_stats_line(subtree(sec))}"]
                last_para, end_note = None, False
            elif k == "para":
                if (sec, e["n"]) != last_para:
                    lines += ["", f"¶{e['n']}"]
                    last_para = (sec, e["n"])
            elif k == "del":
                if e.get("end") and not end_note:
                    lines += ["", "上期对应章节里删去的句子（那一节没有配上的句子可挂靠，放在节末）："]
                    end_note = True
                self.placed.append((sec, e, len(lines)))
                lines += self.deleted_item(e["sid"])
            else:
                if k == "item":
                    self.placed.append((sec, e, len(lines)))
                lines += e["lines"]
        if not heads:
            heads = [(None, 0, 0)]
            lines = ["", f"本篇：{_stats_line(subtree(None))}"] + lines
        toc = _ranges(heads, len(lines), 0)
        # 上期独有章节
        app_start = len(lines)
        app = self._appendix(at_end.get(APPENDIX, []))
        for sid, i in self._app_pos.items():
            self.placed.append((APPENDIX, {"kind": "del", "sid": sid}, app_start + i))
        lines += app
        app_range = (app_start + 1, len(lines)) if app else None
        return lines, toc, {k: dict(v) for k, v in stats.items()}, {"appendix": app_range}

    def _appendix(self, stray: list[int]) -> list[str]:
        old = self.old
        out: list[str] = []
        pos: dict[int, int] = {}                       # 删除句 → 在 out 里的下标（加上开头两行之前）
        stray_set = set(stray)
        cur = None
        for bid, _o, btype, hp, _t in old.blocks:
            if not self.corr.dropped(hp):
                continue
            if hp != cur:
                n_del = sum(1 for s in old.order if old.sent_hp[s] == hp
                            and all(r.match == "deleted" for r in self.by_old.get(s, [])))
                out += ["", f"### 上期 · {hp}", f"本节：删除 {n_del} 句（整节照录，标为删除）"]
                cur = hp
            if btype == "paragraph":
                out += ["", f"¶{old.para_no[bid]}"]
                for sid, text in old.sents.get(bid, []):
                    rows = self.by_old.get(sid, [])
                    moved = [r for r in rows if r.match == "paired"]
                    if moved:
                        out.append(f"- 〔移出〕〔上期 {sid} → 本期 句 {'、'.join(str(r.new) for r in moved)}〕{text}")
                    else:
                        pos[sid] = len(out)
                        out.append(f"- 〔删〕〔上期 {sid}〕~~{text}~~")
            elif btype == "table":
                cid, cap = old.table_chunk[bid]
                out.append(f"- 〔表格〕{cap}：见上期全文 块 {cid}")
        if stray_set:
            out += ["", "### 上期其他删去的句子（所在章节对不上本期章节）"]
            for sid in old.order:
                if sid in stray_set:
                    pos[sid] = len(out)
                    out += [f"- 〔删〕〔上期 {sid} · {old.sent_hp[sid] or '正文'}〕~~{old.sent_text[sid]}~~"]
        if out:
            out = ["", "## 上期独有章节（本期没有对应章节：整节照录，标为删除）"] + out
        self._app_pos = {sid: i + 2 for sid, i in pos.items()}
        return out


def _summary(rl: Redline) -> dict:
    rows = rl.rows
    c = lambda f: sum(1 for r in rows if f(r))       # noqa: E731
    s = {"rows": len(rows), "paired": c(lambda r: r.match == "paired"),
         "unchanged": c(lambda r: r.match == "paired" and r.placement == "same" and r.content == "identical"),
         "moved": c(lambda r: r.match == "paired" and r.placement == "moved"),
         "data_update": c(lambda r: r.content == "data_update"), "flips": c(lambda r: r.flip),
         "unclassified_rewrites": c(lambda r: r.match == "paired" and r.content is None),
         "added": c(lambda r: r.match == "added"), "deleted": c(lambda r: r.match == "deleted"),
         "new_sentences": len(rl.new.order), "old_sentences": len(rl.old.order)}
    hv = list(rl.hints.values())
    s["hinted_rewrites"] = {"rows": sum(bool(v["hints"]) for v in hv),
                            "可能只是措辞": sum(any(h["rule"] == "wording" for h in v["hints"]) for v in hv),
                            "力度词约定表": sum(any(h["rule"] == "force" for h in v["hints"]) for v in hv),
                            "疑似方向反转": sum(any(h["rule"] == "flip" for h in v["hints"]) for v in hv)}
    by_part: dict[str, dict] = {}
    for r in rows:
        if r.match == "paired" and r.placement == "same" and r.content == "identical":
            continue
        hp = rl.new.sent_hp.get(r.new) if r.new else rl.old.sent_hp.get(r.old)
        part = (hp or "（无章节）").split(" > ")[0]
        d = by_part.setdefault(part, {"part": part, "changes": 0, "unclassified": 0, "added": 0, "deleted": 0})
        d["changes"] += 1
        d["unclassified"] += r.match == "paired" and r.content is None
        d["added"] += r.match == "added"
        d["deleted"] += r.match == "deleted"
    s["by_part"] = list(by_part.values())
    return s


def label_stats(rl: Redline) -> dict | None:
    """改写标签的计数（按组）：已判、未判、各类、来源。一组都没判过时返回 None。"""
    from analysis.rewrite_labels import LABELS
    groups: dict[int, list[Row]] = {}
    for r in rl.rows:
        if r.match == "paired" and r.content is None:
            g = rl.group[r.change_id]
            groups[min(x.change_id for x in g)] = g
    got = [rl.label_of(g) for g in groups.values()]
    done = [x for x in got if x]
    if not done:
        return None
    return {"judged": len(done), "unjudged": len(got) - len(done),
            **{zh: sum(x.label == k for x in done) for k, zh in LABELS.items()},
            "source": "；".join(dict.fromkeys(x.source for x in done)), "note": "标签来自模型判断，不是人工结论"}


def prepare_comparison(conn, period: str, series: str = "pbc_mpr", against: str = "prev", *,
                       out_dir: Path | None = None) -> dict:
    """整份报告对比：生成本期全文、上期（或去年同期）全文、对照稿和变化摘要（rag/summary.py）四份文件，
    返回路径、大小和行号对照表。执行报告 2016Q1 以前、例会新闻稿、信号还没算的不生成摘要，返回值写明原因（summary_skipped）。"""
    from rag import summary as change_summary
    new = _resolve(conn, series, period)
    cid, ctype, base_vid = _pick(conn, new, against)
    old = _load(conn, base_vid)
    out = Path(out_dir or OUTPUT)
    new_info, new_r = _write_doc(new, out)
    old_info, old_r = _write_doc(old, out)
    rl = Redline(conn, cid, new, old)
    body, toc, _stats, extra = rl.render()
    summ = _summary(rl)
    from analysis.rewrite_hints import GUIDE
    guide = hashlib.sha256(GUIDE.read_bytes()).hexdigest()[:8]

    kind = {"prev": "相邻期", "yoy": "去年同期"}.get(ctype, ctype)
    skipped = change_summary.skip_reason(new.series, new.period) or change_summary.not_ready(conn, cid)
    name = f"{new.series}_{new.period}_vs_{old.period}.md"
    summary_name = name.replace(".md", "_summary.md")
    summary_line = [] if skipped else [f"- 变化摘要（先读）：[compare/{summary_name}]({summary_name})"]
    order = [hp for hp in new_r.order if hp in toc] or [None]
    rows_toc = []
    for hp in order:
        ohp = rl.corr.old_of_new(hp) if hp else None
        rows_toc.append((hp, toc.get(hp), new_r.toc.get(hp), old_r.toc.get(ohp) if hp else old_r.toc.get(None), ohp))
    parts = "；".join(f"{p['part']} 改动 {p['changes']}（待分类改写 {p['unclassified']}，新增 {p['added']}，删除 {p['deleted']}）"
                     for p in summ["by_part"])
    hr = summ["hinted_rewrites"]
    ls = label_stats(rl)
    if ls:
        summ["labels"] = ls
    label_line = [f"- 改写标签：已判 {ls['judged']} 组（" + "、".join(f"{k} {ls[k]}" for k in ("实质", "换了一件事", "不确定", "措辞", "结构"))
                  + f"），未判 {ls['unjudged']} 组；标签来自模型判断（{ls['source']}）"] if ls else []
    head = [f"# 对照稿：{new.series_name} {new.period} 对 {old.period}（{kind}）", "",
            f"- 本期：《{new.title}》{new.period}（{new.published} 发布）· 全文 "
            f"[docs/{Path(new_info['path']).name}](../docs/{Path(new_info['path']).name})",
            "  " + new.link_lines()[0], "  " + new.link_lines()[1],
            f"- 上期：《{old.title}》{old.period}（{old.published} 发布）· 全文 "
            f"[docs/{Path(old_info['path']).name}](../docs/{Path(old_info['path']).name})",
            "  " + old.link_lines()[0], "  " + old.link_lines()[1],
            f"- 对齐：{ALIGNER}（comparison {cid}）· 生成：{GEN} · 程序 {PROGRAM} · 库版本 version_id "
            f"{new.version_id} / {old.version_id}",
            f"- 全报告：本期 {summ['new_sentences']} 句，上期 {summ['old_sentences']} 句；配对 {summ['paired']} 对"
            f"（原样 {summ['unchanged']}，搬了位置 {summ['moved']}，数据更新 {summ['data_update']}，"
            f"待分类改写 {summ['unclassified_rewrites']}），新增 {summ['added']}，删除 {summ['deleted']}，"
            f"方向反转 {summ['flips']}",
            f"- 带规则提示的改写 {hr['rows']}：可能只是措辞 {hr['可能只是措辞']}，力度词约定表 {hr['力度词约定表']}，"
            f"疑似方向反转 {hr['疑似方向反转']}（规则提示，不是结论；改写按 rewrite_guideline.md 判断）",
            *label_line, f"- 按部分：{parts}", *summary_line, "",
            "## 图例", "",
            "- 无标记：原样，〔句 N = 上期 M〕",
            "- 〔数〕数据更新：新句，下一行“数据：指标 旧值 → 新值”；〔反转〕方向反转",
            "- 〔改〕改写：新句，下一行“差异：”字级差异 [-删-]{+加+}（相同的字不到四成时改列“上期：”原句）；"
            f"{'“已判：”改写标签（模型判断，附模型和 run）；' if ls else ''}“提示：”规则提示（不是结论）；“可能配错”：配对分低于 {PAIR_DOUBT}，自己对照两句判断",
            "- 〔改·合并〕〔改·拆分〕〔数·合并〕…：同一组只出现一次，列出组内全部新旧句，差异按各句连起来比",
            "- 〔新〕本期新增；〔删〕~~上期句~~：本期删去，插回上期原来的位置：上期同一节里它前面最近一个配上且没搬家的句子，"
            "插在那句对应的本期句之后；前面没有就找后面最近的一个，插在对应的本期句之前；都没有就放在对应章节末尾",
            "- 〔移〕搬了位置，“原在”写上期所在章节；标题后〔新〕：本期新出现的章节；上期独有章节在文件末尾",
            "- 〔表格〕不比较表格内容，只给两份全文里的块编号",
            "- 句编号：〔句 150 ← 上期 734、735〕，引用和 verify 都用它；读原文用两份全文（行号见下表）",
            "", "## 目录（行号：对照稿 / 本期全文 / 上期全文，本节含下级）", "",
            "| 章节 | 对照稿 | 本期全文 | 上期全文 |", "|---|---|---|---|"]
    n_rows = len(rows_toc) + (1 if extra["appendix"] else 0)
    offset = 1 + len(head) + n_rows + 2

    def fmt(rng, off=0):
        return _span(rng[0] + off, rng[1] + off) if rng else "—"

    toc_lines = [f"| {'　' * max(_depth(hp) - 1, 0)}{_leaf(hp) if hp else '全文'}"
                 f"{' 〔新〕' if rl.corr.is_new(hp) else ''} | {fmt(r, offset)} | {fmt(n)} | {fmt(o)} |"
                 for hp, r, n, o, _ohp in rows_toc]
    if extra["appendix"]:
        toc_lines.append(f"| 上期独有章节 | {fmt(extra['appendix'], offset)} | — | 见对照稿 |")
    lines = head + toc_lines + ["", "---"] + body
    assert 1 + len(head) + len(toc_lines) + 2 == offset
    info = _write(out / "compare" / name, "redline",
                  f"cmp={cid} version_id={new.version_id}/{old.version_id} guide={guide}", lines)

    line_map = []
    for hp, r, n, o, ohp in rows_toc:
        if hp is None or _depth(hp) <= 2:
            row = {"section": hp or "全文", "redline": fmt(r, offset), "new": fmt(n), "old": fmt(o)}
            if ohp and ohp != hp:
                row["old_section"] = ohp
            line_map.append(row)
    if extra["appendix"]:
        line_map.append({"section": "上期独有章节", "redline": fmt(extra["appendix"], offset), "new": "—",
                         "old": "（对照稿里整节照录）"})
    files = {}
    if not skipped:
        links = {"redline": f"[compare/{name}]({name})",
                 "new": f"[docs/{Path(new_info['path']).name}](../docs/{Path(new_info['path']).name})",
                 "old": f"[docs/{Path(old_info['path']).name}](../docs/{Path(old_info['path']).name})"}
        files["summary"], _cs = change_summary.write(
            conn, rl, out=out, toc=toc, offset=offset, new_r=new_r, old_r=old_r, appendix=extra["appendix"],
            links=links, ctype=ctype, guide=guide)
    files.update(redline=info, new=new_info, old=old_info)
    total = sum(f["tokens_est"] for f in files.values())
    res = {"files": files, "tokens_est_total": total,
           "new": new.head(), "base": old.head(), "compare_type": ctype, "comparison_id": cid,
           "summary": {k: v for k, v in summ.items() if k != "by_part"}, "line_map": line_map}
    if skipped:
        res["summary_skipped"] = skipped
        res["note"] = ("按 line_map 逐部分读：先读对照稿，再用 Read 按行号读两份全文的同一部分；每读完一部分，把要点追加到 "
                       f"{OUTPUT / 'reports'}/<名称>_notes.md。完整报告写到 {OUTPUT / 'reports'}/，聊天里只给先答、要点和链接。"
                       f"line_map 只列到第二级，下级章节的行号见对照稿开头的目录。没有变化摘要：{skipped}")
    else:
        res["note"] = "先读摘要；按条目里的行号读对照稿和全文，不通读"
    return res
