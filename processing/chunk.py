"""切块：在用的和替代的文本版本（working_version）的块和句子 → chunk（正文块 + 表格块）。
每个版本一个事务，写完就提交；某个版本出错只记下它（version_stage），别的照常。

切块策略 section_v1：
  正文块
    · 单位：一个小节（完整章节路径）的正文段落；专栏整体作为一个单位（专栏内部的小节不再细分）。
      不跨单位合并——相邻小节讲的是不同的事（如“股票市场”“保险业”），块头带章节路径补上下文。
    · 单位正文 ≤ 800 字 → 整个单位一块（约 3/4 的小节如此）。
    · 超过 800 字 → 在段落边界上均衡切成 k 块，k = max(⌈总字数/800⌉, round(总字数/500))，
      使最大的一块尽量小、各块尽量均匀（线性划分）。
    · 单段超过 800 字 → 先在句子边界上均衡切开；块的切口落在段落中间时，下一块开头重复上一块的最后一句。
    · 只含段落文字：标题进块头，图表标题、表格、注释不进正文块。
  表格块
    · 图表标题 + 表格前的“单位”等注释 + 表格 + 表格后的注释 / 资料来源。
    · 超过 1200 字按行切开，续块重复图表标题（加“（续）”）和表头行。
  块头（只用于向量化，不计入 text）：《报告名》（发布日期 发布）+ 换行 + 章节路径。
  分词：章节标题 + 正文（正文直接复用句子的分词结果）。

每块记录在全文中覆盖的范围（char_start / char_end）和首末句子，可精确回溯到句子和原始 PDF。

用法：
  .venv/bin/python -m processing.chunk              # 给还没切过的当前版本切块
  .venv/bin/python -m processing.chunk --rechunk    # 删掉本策略的旧块重切（块向量随之级联删除）
"""

from __future__ import annotations

import argparse
import math
import os
import sys
from dataclasses import dataclass, field

import psycopg

from fetcher.common import EXIT_PARTIAL, series_without
from . import progress
from .parse import section_title
from .text import tokenize

CHUNKER = "section_v1"
TARGET, MAX_TEXT, MAX_TABLE = 500, 800, 1200


@dataclass
class Piece:
    """切块的最小单位：一个段落，或长段落按句子切开后的一段。"""
    block: int                       # 所属段落块的 block_id
    sents: list[tuple]               # (sentence_id, text, char_start, char_end, tokens)

    @property
    def size(self) -> int:
        return sum(len(s[1]) for s in self.sents)


@dataclass
class Chunk:
    chunk_type: str
    heading_path: str
    text: str
    char_start: int
    char_end: int
    tokens: str
    first_sentence_id: int | None = None
    last_sentence_id: int | None = None
    header: str = ""
    extra: dict = field(default_factory=dict)


def unit_key(heading_path: str | None) -> str:
    """正文单位：完整章节路径；在专栏里则截到专栏那一级（专栏整体为一个单位）。"""
    segs = (heading_path or "").split(" > ")
    for i, s in enumerate(segs):
        if s.startswith("专栏"):
            return " > ".join(segs[:i + 1])
    return heading_path or ""


def balanced_split(sizes: list[int], k: int) -> list[int]:
    """把 sizes 切成 k 段连续的组：先让最大一组尽量小，最大组相同时让各组大小尽量接近（平方和最小）。
    返回每组的起点下标。"""
    n = len(sizes)
    k = max(1, min(k, n))
    pre = [0]
    for s in sizes:
        pre.append(pre[-1] + s)
    INF = (float("inf"), float("inf"))
    best = [[INF] * (n + 1) for _ in range(k + 1)]
    cut = [[0] * (n + 1) for _ in range(k + 1)]
    best[0][0] = (0, 0)
    for j in range(1, k + 1):
        for i in range(j, n + 1):
            for m in range(j - 1, i):
                seg = pre[i] - pre[m]
                v = (max(best[j - 1][m][0], seg), best[j - 1][m][1] + seg * seg)
                if v < best[j][i]:
                    best[j][i], cut[j][i] = v, m
    starts, i = [], n
    for j in range(k, 0, -1):
        i = cut[j][i]
        starts.append(i)
    return sorted(starts)


def split_long_paragraph(block_id: int, sents: list[tuple]) -> list[Piece]:
    total = sum(len(s[1]) for s in sents)
    if total <= MAX_TEXT or len(sents) < 2:
        return [Piece(block_id, sents)]
    k = max(math.ceil(total / MAX_TEXT), round(total / TARGET))
    starts = balanced_split([len(s[1]) for s in sents], k) + [len(sents)]
    return [Piece(block_id, sents[a:b]) for a, b in zip(starts, starts[1:]) if b > a]


def section_tokens(path: str) -> str:
    return " ".join(tokenize(section_title(seg)) for seg in path.split(" > ") if seg)


def text_chunks(blocks: list[dict], sents_by_block: dict[int, list[tuple]]) -> list[Chunk]:
    # 1. 按单位分组（连续出现的同一单位为一组；中间夹着的表格、图表标题、注释不打断）
    units: list[tuple[str, list[Piece]]] = []
    for b in blocks:
        if b["type"] not in ("paragraph", "list_item") or not sents_by_block.get(b["id"]):
            continue
        key = unit_key(b["path"])
        pieces = split_long_paragraph(b["id"], sents_by_block[b["id"]])
        if units and units[-1][0] == key:
            units[-1][1].extend(pieces)
        else:
            units.append((key, pieces))

    out: list[Chunk] = []
    for key, pieces in units:
        total = sum(p.size for p in pieces)
        k = 1 if total <= MAX_TEXT else max(math.ceil(total / MAX_TEXT), round(total / TARGET))
        starts = balanced_split([p.size for p in pieces], k) + [len(pieces)]
        stok = section_tokens(key)
        for gi, (a, b) in enumerate(zip(starts, starts[1:])):
            group = pieces[a:b]
            if not group:
                continue
            sents = [s for p in group for s in p.sents]
            # 切口落在段落中间：开头重复上一块的最后一句
            if a > 0 and pieces[a - 1].block == group[0].block:
                sents = [pieces[a - 1].sents[-1]] + sents
            parts, prev_block = [], None
            for p in [Piece(group[0].block, sents[:len(sents) - sum(len(x.sents) for x in group)])] + group:
                if not p.sents:
                    continue
                txt = "".join(s[1] for s in p.sents)
                if prev_block is not None and p.block == prev_block:
                    parts[-1] += txt                     # 同一段落的几部分直接接上
                else:
                    parts.append(txt)
                prev_block = p.block
            out.append(Chunk("text", key, "\n".join(parts), sents[0][2], sents[-1][3],
                             (stok + " " + " ".join(s[4] or "" for s in sents)).strip(),
                             sents[0][0], sents[-1][0]))
    return out


def table_chunks(blocks: list[dict]) -> list[Chunk]:
    out: list[Chunk] = []
    for i, b in enumerate(blocks):
        if b["type"] != "table":
            continue
        pre, j = [], i - 1                    # 往前：表格前的“单位”等注释，再往前一个图表标题
        while j >= 0 and blocks[j]["type"] == "footnote":
            pre.insert(0, blocks[j])
            j -= 1
        caption = blocks[j] if j >= 0 and blocks[j]["type"] == "caption" else None
        post, j = [], i + 1                   # 往后：紧跟的注释 / 资料来源
        while j < len(blocks) and blocks[j]["type"] == "footnote":
            post.append(blocks[j])
            j += 1
        cap = caption["text"] if caption else ""
        lines = b["text"].splitlines()
        head, rows = (lines[:1], lines[1:]) if len(lines) > 1 else ([], lines)
        pre_txt = [x["text"] for x in pre]
        post_txt = [x["text"] for x in post]
        # 按行切开，每块不超过 MAX_TABLE 字
        parts, cur = [], []
        fixed = len(cap) + sum(len(t) for t in pre_txt) + sum(len(t) for t in head) + sum(len(t) for t in post_txt)
        for r in rows:
            if cur and fixed + sum(len(x) + 1 for x in cur) + len(r) > MAX_TABLE:
                parts.append(cur)
                cur = []
            cur.append(r)
        parts.append(cur)
        first = (caption or (pre[0] if pre else b))["char_start"]
        last = (post[-1] if post else b)["char_end"]
        stok = section_tokens(b["path"] or "")
        for pi, rows_part in enumerate(parts):
            title = cap + ("（续）" if pi > 0 and cap else "")
            body = [t for t in [title] if t] + pre_txt + head + rows_part + (post_txt if pi == len(parts) - 1 else [])
            text = "\n".join(body)
            out.append(Chunk("table", b["path"] or "", text, first, last,
                             (stok + " " + tokenize(text.replace(" | ", " "))).strip()))
    return out


def chunk_version(conn, version_id: int) -> list[Chunk]:
    blocks = [dict(zip(("id", "ordinal", "type", "path", "text", "char_start", "char_end"), r)) for r in conn.execute(
        """SELECT block_id, ordinal, block_type, coalesce(heading_path, ''), text, char_start, char_end
           FROM block WHERE version_id = %s ORDER BY ordinal""", (version_id,)).fetchall()]
    sents_by_block: dict[int, list[tuple]] = {}
    for sid, bid, text, cs, ce, tok in conn.execute(
            """SELECT sentence_id, block_id, text, char_start, char_end, tokens
               FROM sentence WHERE version_id = %s ORDER BY ordinal""", (version_id,)).fetchall():
        sents_by_block.setdefault(bid, []).append((sid, text, cs, ce, tok))
    title, pub = conn.execute("""SELECT d.title, d.published_at FROM document d JOIN text_version v
                                 ON v.document_id = d.document_id WHERE v.version_id = %s""", (version_id,)).fetchone()
    doc_line = f"《{title}》" + (f"（{pub:%Y-%m-%d} 发布）" if pub else "")
    chunks = text_chunks(blocks, sents_by_block) + table_chunks(blocks)
    chunks.sort(key=lambda c: (c.char_start, c.chunk_type != "text"))
    for c in chunks:
        c.header = doc_line + ("\n" + c.heading_path if c.heading_path else "")
    return chunks


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="把当前文本版本切成检索块")
    ap.add_argument("--rechunk", action="store_true", help="删掉本策略的旧块重切")
    args = ap.parse_args(argv)
    failed = 0
    # autocommit：查询不打开外层事务，每个版本写完就提交，中断了不用重切
    with psycopg.connect(dbname=os.environ.get("PGDATABASE", "policydb"), autocommit=True) as conn:
        if not progress.migrated(conn):
            raise SystemExit("库里没有处理进度表：" + progress.MIGRATION)
        if args.rechunk:
            with conn.transaction():
                n = conn.execute("DELETE FROM chunk WHERE chunker = %s", (CHUNKER,)).rowcount
            print(f"已删除旧块 {n} 个")
        # config/series/ 里写了 chunk = false 的系列（纯数字表）不切块，也就不会有块向量
        versions = conn.execute("""SELECT w.version_id, d.title FROM working_version w JOIN document d ON d.document_id = w.document_id
                                   LEFT JOIN doc_series ds ON ds.series_id = d.series_id
                                   WHERE NOT EXISTS (SELECT 1 FROM chunk c WHERE c.version_id = w.version_id AND c.chunker = %s)
                                     AND (ds.code IS NULL OR NOT ds.code = ANY(%s))
                                   ORDER BY d.period_start""", (CHUNKER, series_without("chunk"))).fetchall()
        total = {"text": 0, "table": 0}
        for vid, title in versions:
            try:
                chunks = chunk_version(conn, vid)
                with conn.transaction(), conn.cursor() as cur:
                    doc_id = conn.execute("SELECT document_id FROM text_version WHERE version_id = %s", (vid,)).fetchone()[0]
                    cur.executemany(
                        """INSERT INTO chunk (version_id, document_id, chunker, ordinal, chunk_type, heading_path, header, text,
                                              char_start, char_end, first_sentence_id, last_sentence_id, tokens)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                        [(vid, doc_id, CHUNKER, n, c.chunk_type, c.heading_path or None, c.header, c.text, c.char_start,
                          c.char_end, c.first_sentence_id, c.last_sentence_id, c.tokens) for n, c in enumerate(chunks, 1)])
                    progress.done(conn, vid, "chunk")
            except psycopg.OperationalError:
                raise
            except Exception as e:
                failed += 1
                n = progress.fail(conn, vid, "chunk", f"{type(e).__name__}: {e}")
                print(f"  ✗ {title}（版本 {vid}，第 {n} 次）：{type(e).__name__}: {e}", file=sys.stderr, flush=True)
                continue
            for c in chunks:
                total[c.chunk_type] += 1
        print(f"切块 {len(versions) - failed} 个版本：正文块 {total['text']}，表格块 {total['table']}（策略 {CHUNKER}）"
              + (f"；失败 {failed} 个" if failed else ""))
    return EXIT_PARTIAL if failed else 0


if __name__ == "__main__":
    sys.exit(main())
