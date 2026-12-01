"""查询工具：文件目录、检索、读原文、跨期对比、表述时间线；引文核对见 rag/verify.py，
全文 / 摘录 / 对照稿文件见 rag/docfiles.py（只写 rag/output/）。给 Agent 用，只读库。

纯函数：第一个参数是数据库连接（connect() 用只读账号 policy_reader 连接），返回可以直接转成 JSON 的 dict。
不依赖 MCP；rag/mcp_server.py 只是外面一层。终端里也能直接调用：

  .venv/bin/python -m rag.tools list_documents
  .venv/bin/python -m rag.tools search query=适度宽松的货币政策 series=pbc_mpr period_from=2024Q1
  .venv/bin/python -m rag.tools read sentence_id=28
  .venv/bin/python -m rag.tools read period=2026Q3 section=内容摘要 paragraph=6 sentence=4
  .venv/bin/python -m rag.tools compare period=2026Q3 against=prev show=modified
  .venv/bin/python -m rag.tools phrase_timeline "phrase=降准|存款准备金率" period_from=2026Q1
  .venv/bin/python -m rag.tools verify quotes=@quotes.json
  .venv/bin/python -m rag.tools document period=2026Q3
  .venv/bin/python -m rag.tools excerpt "phrases=物价合理回升|价格总水平预期目标" period_from=2026Q1 period_to=2026Q3
  .venv/bin/python -m rag.tools prepare_comparison period=2026Q3
  .venv/bin/python -m rag.tools signals period=2026Q3 scope=confirmed
  .venv/bin/python -m rag.tools signal_evidence signal_key=8da1f0d28816567d694e

约定
  · 每条结果都带出处 cite：《标题》期次（发布日期 发布）· 章节路径 · 第几段第几句 · PDF 第几页 · 句编号。
    “第几段”是该章节标题下的第几个正文段落（不计标题、表格、图表标题、注释），“第几句”是段内第几句；
    句编号是库里每句话固定的主键，任何时候 read(sentence_id) 都读回同一句（重新解析文件后才会变）。
  · 篇幅有上限：条数和单条字数都会截断，截断处写明；用 offset 翻页。
  · 期次：季度写 2026Q3，月度写 2026M10。系列：pbc_mpr 执行报告、pbc_mpc 例会新闻稿、pbc_ops 工具月报（只有数字表）。
  · 连接：环境变量 POLICY_DB（默认 policydb）、POLICY_DB_USER（默认 policy_reader）。
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import date
from functools import lru_cache

import psycopg

from processing.numbers import NUMBER, canonical, repair

DB_NAME = os.environ.get("POLICY_DB", "policydb")
DB_USER = os.environ.get("POLICY_DB_USER", "policy_reader")
MODEL = "qwen3.7-text-embedding@1024"
ALIGNER = "align_v6"
COUNTERPART_MIN = 0.80          # 一删一增的语义余弦达到这个值，提示可能是同一句的大幅改写（措辞重组的改写约 0.79–0.84）
SENT_CLIP = 1200                # 单句最多返回的字数（几乎不会触发：要给全文）
CHUNK_CLIP = 700                # 检索结果单块最多返回的字数
SEARCH_POOL = 60                # 两路的候选范围固定，翻页时保持同一套 RRF 排名
_QUOTES = re.compile(r"[“”‘’「」『』\"']")
_QUOTES_SQL = "[“”‘’「」『』\"'']"
_PERIOD_RE = re.compile(r"^(\d{4})(?:Q([1-4])|M(0?[1-9]|1[0-2]))$")
RANK = {"forward": 3, "current": 2, "retrospective": 1, "other": 0}
KIND_ZH = {"forward": "前瞻", "current": "当期执行", "retrospective": "回顾", "other": "他者或其他"}
_SEEN: dict[int, set[int]] = {}  # comparison_id → 本进程（一个 MCP 会话）已经返回过的改动编号，用来报告覆盖率


class QueryError(ValueError):
    """参数不对或查不到：信息直接给 Agent 看，写明怎么改。"""


def connect(dbname: str | None = None, user: str | None = None) -> psycopg.Connection:
    """只读连接：账号本身只有 SELECT 权限，这里再把会话设成只读、语句超时 15 秒。"""
    return psycopg.connect(dbname=dbname or DB_NAME, user=user or DB_USER, autocommit=True,
                           options="-c default_transaction_read_only=on -c statement_timeout=15s")


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def parse_period(label: str) -> tuple[str, date]:
    """'2026q3' → ('2026Q3', 2026-07-01)；'2026M1' → ('2026M01', 2026-01-01)。"""
    m = _PERIOD_RE.match(str(label).strip().upper())
    if not m:
        raise QueryError(f"期次写法不对：{label!r}。季度写 2026Q3，月度写 2026M10")
    y = int(m[1])
    if m[2]:
        return f"{y}Q{m[2]}", date(y, 3 * int(m[2]) - 2, 1)
    return f"{y}M{int(m[3]):02d}", date(y, int(m[3]), 1)


def clip(text: str | None, n: int) -> str | None:
    if text is None or len(text) <= n:
        return text
    return text[:n] + f"…（共 {len(text)} 字，已截断，用 read 取全文）"


def loc_text(loc: dict | None) -> str | None:
    """{'para': 3, 'k': 2} → '第3段第2句'。"""
    if not loc or not loc.get("para"):
        return None
    return f"第{loc['para']}段第{loc['k']}句"


def cite(title: str, period: str, published: date | None, section: str | None,
         sentence_id: int | None = None, chunk_id: int | None = None, loc: dict | None = None) -> str:
    """《标题》期次（发布日期 发布）· 章节 · 第几段第几句 · PDF 第几页 · 句编号 / 块编号。"""
    s = f"《{title}》{period}（{published.isoformat() + ' 发布' if published else '发布日期不详'}）"
    if section:
        s += f" · {section}"
    if loc_text(loc):
        s += f" · {loc_text(loc)}"
    if loc and loc.get("page"):
        s += f" · PDF 第{loc['page']}页"
    if sentence_id:
        s += f" · 句 {sentence_id}"
    if chunk_id:
        s += f" · 块 {chunk_id}"
    return s


def locate(conn, sentence_ids) -> dict[int, dict]:
    """句编号 → {section, para, k, page}：所在章节、该章节标题下第几个正文段落、段内第几句、PDF 页码（网页文件没有页码）。"""
    ids = sorted({int(x) for x in sentence_ids if x})
    if not ids:
        return {}
    rows = conn.execute(
        """WITH t AS (SELECT DISTINCT s.version_id, s.block_id FROM sentence s WHERE s.sentence_id = ANY(%(ids)s)),
                p AS (SELECT b.block_id, b.heading_path, b.page_no,
                             row_number() OVER (PARTITION BY b.version_id, b.heading_path ORDER BY b.ordinal) AS para
                      FROM block b WHERE b.version_id IN (SELECT version_id FROM t) AND b.block_type = 'paragraph'),
                k AS (SELECT s.sentence_id, s.block_id, row_number() OVER (PARTITION BY s.block_id ORDER BY s.ordinal) AS k
                      FROM sentence s WHERE s.block_id IN (SELECT block_id FROM t))
           SELECT k.sentence_id, p.heading_path, p.para, k.k, p.page_no FROM k JOIN p USING (block_id)
           WHERE k.sentence_id = ANY(%(ids)s)""", {"ids": ids}).fetchall()
    return {r[0]: {"section": r[1], "para": r[2], "k": r[3], "page": r[4]} for r in rows}


def compress_periods(hit: list[str], order: list[str]) -> str:
    """按系列的期次顺序把连续的期次合并：2019Q1–2019Q4、2020Q3。"""
    pos = {p: k for k, p in enumerate(order)}
    ks = sorted(pos[p] for p in hit if p in pos)
    runs, start = [], None
    for a, b in zip([None] + ks, ks + [None]):
        if start is None:
            start = b
        elif b is None or b != a + 1:
            runs.append(order[start] if start == a else f"{order[start]}–{order[a]}")
            start = b
    return "、".join(runs)


def tsquery_of(text: str) -> str:
    """提问 → 关键词检索用的 tsquery（任一词命中即召回，按命中程度排序）。分词与入库时同一套词典。"""
    from processing.text import tokenize
    toks = []
    for t in tokenize(_QUOTES.sub("", text)).split():
        if (len(t) >= 2 or t.isascii()) and t not in toks:
            toks.append(t)
    return " | ".join("'" + t.replace("\\", "").replace("'", "''") + "'" for t in toks)


_EMBEDDER = None


@lru_cache(maxsize=256)
def embed_query(text: str) -> str:
    """提问向量化（百炼，与入库同一模型和维度），返回 pgvector 文本格式。同一提问缓存。"""
    global _EMBEDDER
    from embedding.client import Embedder, EmbeddingError, settings, to_pg
    if _EMBEDDER is None:
        try:
            cfg = settings()
        except SystemExit as e:
            raise QueryError(f"不能做语义检索：{e}。可以改用 mode=keyword") from None
        if cfg.key != MODEL:
            raise QueryError(f"环境里的向量模型是 {cfg.key}，库里的块向量是 {MODEL}，两者不能混用")
        _EMBEDDER = Embedder(cfg, requests_per_second=5)
    try:
        return to_pg(_EMBEDDER.embed_batch([text])[0])
    except EmbeddingError as e:
        raise QueryError(f"提问向量化失败：{e}。可以改用 mode=keyword") from None


def _series_list(conn, series) -> list[str] | None:
    if series in (None, "", []):
        return None
    codes = [s.strip() for s in (series.split(",") if isinstance(series, str) else series) if s.strip()]
    known = {r[0] for r in conn.execute("SELECT code FROM doc_series")}
    bad = [c for c in codes if c not in known]
    if bad:
        raise QueryError(f"没有这个系列：{'、'.join(bad)}。可选：{'、'.join(sorted(known))}")
    return codes


DOC_COLS = "ds.code, d.period_label, d.title, (d.published_at AT TIME ZONE 'Asia/Shanghai')::date"


def _doc(conn, series: str, period: str) -> dict:
    label, _ = parse_period(period)
    _series_list(conn, series)
    r = conn.execute(f"""SELECT d.document_id, d.canonical_version_id, {DOC_COLS},
                                (SELECT count(*) FROM sentence s WHERE s.version_id = d.canonical_version_id)
                         FROM document d JOIN doc_series ds ON ds.series_id = d.series_id
                         WHERE ds.code = %s AND d.period_label = %s""", (series, label)).fetchone()
    if r is None:
        near = [x[0] for x in conn.execute(
            """SELECT d.period_label FROM document d JOIN doc_series ds ON ds.series_id = d.series_id
               WHERE ds.code = %s ORDER BY abs(d.period_start - %s::date) LIMIT 3""", (series, parse_period(period)[1]))]
        raise QueryError(f"{series} 没有 {label} 这一期。最近的期次：{'、'.join(near) or '无'}")
    return {"document_id": r[0], "version_id": r[1], "series": r[2], "period": r[3], "title": r[4],
            "published": r[5], "sentences": r[6]}


def _doc_head(doc: dict) -> dict:
    return {"series": doc["series"], "period": doc["period"], "title": doc["title"],
            "published": doc["published"].isoformat() if doc["published"] else None,
            "cite": cite(doc["title"], doc["period"], doc["published"], None)}


def _doc_of_version(conn, version_id: int) -> dict:
    r = conn.execute(f"""SELECT d.document_id, d.canonical_version_id, {DOC_COLS}
                         FROM text_version v JOIN document d ON d.document_id = v.document_id
                         JOIN doc_series ds ON ds.series_id = d.series_id WHERE v.version_id = %s""",
                     (version_id,)).fetchone()
    doc = {"document_id": r[0], "version_id": version_id, "series": r[2], "period": r[3], "title": r[4], "published": r[5]}
    if r[1] != version_id:
        doc["title"] += "（非当前文本版本）"
    return doc


def sentence_cites(conn, sentence_ids) -> dict[int, dict]:
    """句编号 → {cite, loc, period, series, section}，跨文件也可以。"""
    ids = sorted({int(x) for x in sentence_ids if x})
    if not ids:
        return {}
    loc = locate(conn, ids)
    rows = conn.execute(f"""SELECT s.sentence_id, s.version_id, {DOC_COLS}
                            FROM sentence s JOIN document d ON d.canonical_version_id = s.version_id
                            JOIN doc_series ds ON ds.series_id = d.series_id WHERE s.sentence_id = ANY(%s)""",
                        (ids,)).fetchall()
    out = {}
    for sid, _vid, code, period, title, pub in rows:
        lc = loc.get(sid, {})
        out[sid] = {"cite": cite(title, period, pub, lc.get("section"), sid, loc=lc), "loc": loc_text(lc),
                    "period": period, "series": code, "section": lc.get("section"), "title": title,
                    "published": pub.isoformat() if pub else None, "page": lc.get("page")}
    return out


# ---------------------------------------------------------------------------
# 可用状态：可读、可检索、可对比（processing/progress.py，按实际数据现算）
# ---------------------------------------------------------------------------

def availability(conn, series: str | None = None, period: str | None = None) -> dict[tuple[str, str], dict]:
    """（系列，期次）→ {"status": …, "missing": […], "replacement": …}。都齐了只有 status。"""
    from processing import progress
    out: dict[tuple[str, str], dict] = {}
    for v in progress.versions(conn, series, period):
        key = (v.series, v.period)
        miss = [f"{progress.ZH[k]}：{w}" for k, w in v.missing.items()]
        if v.canonical:
            ok = [zh for zh, yes in (("可读", v.readable), ("可检索", v.searchable), ("可对比", v.comparable)) if yes]
            item = out.setdefault(key, {})
            item["status"] = "、".join(ok) or "不可用"
            if miss:
                item["missing"] = miss
        else:
            out.setdefault(key, {})["replacement"] = "官网换了正文，新版处理中，现在查到的是上一版；新版还差 " + ("；".join(miss) or "切换")
    return out


def not_ready(conn, series: str, period: str) -> str:
    """这一期为什么还查不到：给报错信息用，没有问题返回空串。"""
    a = availability(conn, series, period).get((series, period), {})
    why = a.get("missing", []) + ([a["replacement"]] if a.get("replacement") else [])
    return f"。这一期现在{a.get('status', '没有正文')}，还差 {'；'.join(why)}" if why else ""


# ---------------------------------------------------------------------------
# list_documents
# ---------------------------------------------------------------------------

def _expected(order_starts: list[date], frequency: str) -> list[str]:
    """从第一期到最后一期应有的期次（季度 / 月度）。"""
    if not order_starts:
        return []
    out, d, last = [], order_starts[0], order_starts[-1]
    step = 3 if frequency == "quarterly" else 1
    while d <= last:
        out.append(f"{d.year}Q{(d.month - 1) // 3 + 1}" if step == 3 else f"{d.year}M{d.month:02d}")
        m = d.month - 1 + step
        d = date(d.year + m // 12, m % 12 + 1, 1)
    return out


def list_documents(conn, series=None, period_from: str | None = None, period_to: str | None = None,
                   period: str | None = None) -> dict:
    """不带参数：各系列概况。带 series：该系列各期（标题、发布日期、句数、块数）。
    带 series + period：这一期的章节目录（每节的段数、句数、起始页），并单独列出专栏。"""
    codes = _series_list(conn, series)
    if period:
        doc = _doc(conn, (codes or ["pbc_mpr"])[0], period)
        rows = conn.execute(
            """SELECT b.heading_level, b.heading_path, b.page_no,
                      (SELECT count(*) FROM block x WHERE x.version_id = b.version_id AND x.heading_path = b.heading_path
                         AND x.block_type = 'paragraph'),
                      (SELECT count(*) FROM sentence s JOIN block x ON x.block_id = s.block_id
                       WHERE x.version_id = b.version_id AND x.heading_path = b.heading_path)
               FROM block b WHERE b.version_id = %s AND b.block_type = 'heading' ORDER BY b.ordinal""",
            (doc["version_id"],)).fetchall()
        out = {"document": _doc_head(doc), **availability(conn, doc["series"], doc["period"]).get((doc["series"], doc["period"]), {}),
               "sentences": doc["sentences"],
               "sections": [{"level": lv, "section": hp, "page": pg, "paragraphs": np_, "sentences": n}
                            for lv, hp, pg, np_, n in rows]}
        boxes = [hp for _, hp, *_ in rows if "专栏" in hp.split(" > ")[-1]]
        if boxes:
            out["boxes"] = boxes
        if not rows:
            out["note"] = "这份文件没有章节标题（新闻稿多是这样），用 read(series, period) 直接读全文"
        return out

    if not codes:
        from processing import progress
        latest = progress.latest(conn)
        res = []
        for code, name, freq in conn.execute("SELECT code, name, frequency FROM doc_series ORDER BY series_id").fetchall():
            docs = conn.execute(
                """SELECT d.period_label, d.period_start,
                          (SELECT count(*) FROM sentence s WHERE s.version_id = d.canonical_version_id),
                          (SELECT count(*) FROM chunk c WHERE c.version_id = d.canonical_version_id)
                   FROM document d JOIN doc_series ds ON ds.series_id = d.series_id
                   WHERE ds.code = %s ORDER BY d.period_start""", (code,)).fetchall()
            have = [r[0] for r in docs]
            missing = [p for p in _expected([r[1] for r in docs], freq) if p not in have]
            item = {"series": code, "name": name, "frequency": freq, "documents": len(docs),
                    "first": have[0] if have else None, "last": have[-1] if have else None,
                    "missing": missing, "sentences": sum(r[2] for r in docs), "chunks": sum(r[3] for r in docs)}
            if code in latest:
                item["latest_available"] = latest[code]
            if not item["sentences"]:
                item["note"] = "只有数字表，没有正文句子，search / read / compare 用不上"
            res.append(item)
        return {"series": res, "hint": "带 series 看各期，带 series + period 看某期章节目录"}

    p_from = parse_period(period_from)[1] if period_from else None
    p_to = parse_period(period_to)[1] if period_to else None
    rows = conn.execute(
        f"""SELECT {DOC_COLS},
                   (SELECT count(*) FROM sentence s WHERE s.version_id = d.canonical_version_id),
                   (SELECT count(*) FROM chunk c WHERE c.version_id = d.canonical_version_id)
            FROM document d JOIN doc_series ds ON ds.series_id = d.series_id
            WHERE ds.code = ANY(%s) AND (%s::date IS NULL OR d.period_start >= %s)
              AND (%s::date IS NULL OR d.period_start <= %s)
            ORDER BY ds.code, d.period_start""", (codes, p_from, p_from, p_to, p_to)).fetchall()
    av = {k: v for code in codes for k, v in availability(conn, code).items()}
    return {"documents": [{"series": c, "period": p, "title": t, "published": pub.isoformat() if pub else None,
                           "sentences": ns, "chunks": nc, **av.get((c, p), {"status": "没有正文"})} for c, p, t, pub, ns, nc in rows]}


# ---------------------------------------------------------------------------
# search
# ---------------------------------------------------------------------------

def _chunk_filters(conn, series, period_from, period_to, section, as_of, chunk_type) -> tuple[str, dict]:
    where, prm = ["d.canonical_version_id = c.version_id"], {}
    codes = _series_list(conn, series)
    if codes:
        where.append("ds.code = ANY(%(codes)s)")
        prm["codes"] = codes
    if period_from:
        where.append("d.period_start >= %(p_from)s")
        prm["p_from"] = parse_period(period_from)[1]
    if period_to:
        where.append("d.period_start <= %(p_to)s")
        prm["p_to"] = parse_period(period_to)[1]
    if section:
        where.append("strpos(c.heading_path, %(section)s) > 0")
        prm["section"] = section
    if as_of:
        try:
            prm["as_of"] = date.fromisoformat(str(as_of))
        except ValueError:
            raise QueryError(f"as_of 要写成日期，如 2024-12-31，收到 {as_of!r}") from None
        where.append("(d.published_at AT TIME ZONE 'Asia/Shanghai')::date <= %(as_of)s")
    if chunk_type:
        if chunk_type not in ("text", "table"):
            raise QueryError("chunk_type 只能是 text（正文）或 table（表格）")
        where.append("c.chunk_type = %(ctype)s")
        prm["ctype"] = chunk_type
    return " AND ".join(where), prm


def search(conn, query: str, series=None, period_from: str | None = None, period_to: str | None = None,
           section: str | None = None, as_of: str | None = None, chunk_type: str | None = None,
           mode: str = "hybrid", k: int = 8, offset: int = 0, *, qvec: str | None = None) -> dict:
    """按意思找原文段落：向量召回 + 关键词召回，RRF 融合。返回检索块（一个小节或其中一段），每块带出处。

    mode：hybrid（默认）/ vector / keyword（不调百炼，适合精确术语）。qvec：测试用，直接给提问向量。
    检索只返回最相关的前若干块，不是穷举；要确认“某说法有没有出现”用 phrase_timeline。
    """
    if not str(query).strip():
        raise QueryError("query 不能为空")
    if mode not in ("hybrid", "vector", "keyword"):
        raise QueryError("mode 只能是 hybrid、vector、keyword")
    k, offset = max(1, min(int(k), 20)), max(0, int(offset))
    where, prm = _chunk_filters(conn, series, period_from, period_to, section, as_of, chunk_type)
    prm.update({"model": MODEL, "pool": SEARCH_POOL, "lim": k + 1, "off": offset})
    # 换切块策略时新旧两套块会并存：每个版本用向量齐全的最新一套，新的没补齐之前仍用旧的
    ctes, parts = [f"""served AS MATERIALIZED (
                         SELECT DISTINCT ON (version_id) version_id, chunker FROM (
                           SELECT c.version_id, c.chunker, bool_and(e.chunk_id IS NOT NULL) AS whole, max(c.chunk_id) AS newest
                           FROM chunk c JOIN document d ON d.canonical_version_id = c.version_id
                           LEFT JOIN chunk_embedding e ON e.chunk_id = c.chunk_id AND e.model = %(model)s GROUP BY 1, 2) t
                         ORDER BY version_id, whole DESC, newest DESC),
                       f AS (SELECT c.chunk_id FROM chunk c
                         JOIN served sv ON sv.version_id = c.version_id AND sv.chunker = c.chunker
                         JOIN document d ON d.document_id = c.document_id
                         JOIN doc_series ds ON ds.series_id = d.series_id WHERE {where})"""], []
    if mode in ("hybrid", "vector"):
        prm["q"] = qvec or embed_query(query.strip())
        ctes.append("""vec AS (SELECT chunk_id, cos, row_number() OVER (ORDER BY cos DESC, chunk_id) AS r FROM (
                         SELECT e.chunk_id, 1 - (e.embedding <=> %(q)s::halfvec) AS cos
                         FROM chunk_embedding e JOIN f USING (chunk_id) WHERE e.model = %(model)s
                         ORDER BY e.embedding <=> %(q)s::halfvec, e.chunk_id LIMIT %(pool)s) t)""")
        parts.append("SELECT chunk_id, r, cos, NULL::real AS kw FROM vec")
    tsq = tsquery_of(query) if mode in ("hybrid", "keyword") else ""
    if tsq:
        prm["tsq"] = tsq
        ctes.append("""kw AS (SELECT chunk_id, kw, row_number() OVER (ORDER BY kw DESC, chunk_id) AS r FROM (
                         SELECT c.chunk_id, ts_rank_cd(c.tsv, q.q) AS kw
                         FROM chunk c JOIN f USING (chunk_id), (SELECT to_tsquery('simple', %(tsq)s) AS q) q
                         WHERE c.tsv @@ q.q ORDER BY kw DESC, c.chunk_id LIMIT %(pool)s) t)""")
        parts.append("SELECT chunk_id, r, NULL::float8 AS cos, kw FROM kw")
    if not parts:
        raise QueryError("提问里没有可用于关键词检索的词，换个说法或改用 mode=hybrid")
    rows = conn.execute(
        f"""WITH {', '.join(ctes)}
            SELECT u.chunk_id, sum(1.0 / (60 + u.r)) AS rrf, max(u.cos), max(u.kw),
                   {DOC_COLS}, c.heading_path, c.chunk_type, c.text, c.first_sentence_id, c.last_sentence_id,
                   (SELECT b.page_no FROM block b WHERE b.version_id = c.version_id AND b.char_start <= c.char_start
                    ORDER BY b.char_start DESC LIMIT 1)
            FROM ({' UNION ALL '.join(parts)}) u
            JOIN chunk c ON c.chunk_id = u.chunk_id
            JOIN document d ON d.document_id = c.document_id
            JOIN doc_series ds ON ds.series_id = d.series_id
            GROUP BY u.chunk_id, ds.code, d.period_label, d.title, d.published_at, c.heading_path, c.chunk_type,
                     c.text, c.first_sentence_id, c.last_sentence_id, c.version_id, c.char_start
            ORDER BY rrf DESC, u.chunk_id LIMIT %(lim)s OFFSET %(off)s""", prm).fetchall()
    items = []
    for n, (cid, rrf, cos, kw, code, period, title, pub, hp, ctype, text, s1, s2, page) in enumerate(rows[:k], offset + 1):
        items.append({"rank": n, "chunk_id": cid, "series": code, "period": period, "section": hp,
                      "type": "表格" if ctype == "table" else "正文",
                      "match": "+".join(x for x, v in (("语义", cos), ("关键词", kw)) if v is not None),
                      "cos": round(cos, 3) if cos is not None else None,
                      "sentences": [s1, s2] if s1 else None, "text": clip(text, CHUNK_CLIP),
                      "cite": cite(title, period, pub, hp, chunk_id=cid, loc={"page": page})})
    out = {"query": query, "mode": mode, "results": items,
           "note": "片段只用来定位；引用前用 read(chunk_id) 拿到逐句原文和句级出处"}
    if len(rows) > k:
        out["next_offset"] = offset + k
    if not items:
        out["note"] = "没有结果：放宽期次 / 章节过滤，或换个说法"
    late = not_searchable(conn, codes=_series_list(conn, series), period_from=period_from, period_to=period_to)
    if late:
        out["not_searchable_yet"] = late
    return out


def not_searchable(conn, codes: list[str] | None, period_from: str | None, period_to: str | None) -> list[str]:
    """所选范围里还没建好检索的期次（没切块，或块还没有向量）：没搜到不等于没有。"""
    from fetcher.common import series_without
    rows = conn.execute(
        """SELECT ds.code, d.period_label, count(c.chunk_id), count(c.chunk_id) FILTER (WHERE e.chunk_id IS NULL)
           FROM document d JOIN doc_series ds ON ds.series_id = d.series_id
           LEFT JOIN chunk c ON c.version_id = d.canonical_version_id
           LEFT JOIN chunk_embedding e ON e.chunk_id = c.chunk_id AND e.model = %s
           WHERE d.canonical_version_id IS NOT NULL AND (%s::text[] IS NULL OR ds.code = ANY(%s)) AND NOT ds.code = ANY(%s)
             AND (%s::date IS NULL OR d.period_start >= %s) AND (%s::date IS NULL OR d.period_start <= %s)
           GROUP BY ds.code, d.period_label, d.period_start, c.chunker
           HAVING count(c.chunk_id) = 0 OR count(c.chunk_id) FILTER (WHERE e.chunk_id IS NULL) > 0 ORDER BY ds.code, d.period_start""",
        (MODEL, codes, codes, series_without("chunk"), *(x for p in (period_from, period_to)
                                                        for x in [parse_period(p)[1] if p else None] * 2))).fetchall()
    out: dict[tuple[str, str], str] = {}
    for code, label, n, lack in rows:
        out[(code, label)] = f"{code} {label}：" + ("还没切块" if not n else f"{lack} / {n} 块没有向量，只能按关键词找到")
    whole = {(c, p) for c, p in conn.execute(
        """SELECT ds.code, d.period_label FROM document d JOIN doc_series ds ON ds.series_id = d.series_id
           JOIN chunk c ON c.version_id = d.canonical_version_id
           LEFT JOIN chunk_embedding e ON e.chunk_id = c.chunk_id AND e.model = %s
           GROUP BY 1, 2, c.chunker HAVING bool_and(e.chunk_id IS NOT NULL)""", (MODEL,)).fetchall()} if out else set()
    return [t for k, t in out.items() if k not in whole]      # 旧策略的块是齐的，仍查得到


# ---------------------------------------------------------------------------
# read
# ---------------------------------------------------------------------------

def _sentences_payload(conn, rows, target: int | None = None) -> list[dict]:
    loc = locate(conn, [r[0] for r in rows])
    out, last = [], None
    for sid, text, hp in rows:
        item = {"sentence_id": sid, "loc": loc_text(loc.get(sid)), "text": text}
        if hp != last:
            item["section"] = hp
            if loc.get(sid, {}).get("page"):
                item["page"] = loc[sid]["page"]
            last = hp
        if sid == target:
            item["target"] = True
        out.append(item)
    return out


_PARA_SENT = re.compile(r"第\s*(\d+)\s*段\s*第\s*(\d+)\s*句")
_PERIOD_IN = re.compile(r"\d{4}(?:Q[1-4]|M\d{1,2})(?![\d])")
_CITE_ID = re.compile(r"\s·\s(句|块)\s+(\d+)\s*$")


def parse_locator(text: str) -> dict | None:
    """“《标题》2026Q3（… 发布）· 章节 · 第3段第2句 …” → {period, section, para, k, series}；认不出返回 None。
    期次取“第几段”前面最后一个期次，章节是期次（及其后的括注）与“第几段”之间的文字。"""
    m = _PARA_SENT.search(text)
    if not m:
        return None
    before = text[:m.start()]
    pm = list(_PERIOD_IN.finditer(before))
    seg = before[pm[-1].end():] if pm else before
    seg = re.sub(r"^\s*（[^）]*）", "", seg)
    section = seg.strip(" \t·・|，,") or None
    return {"period": pm[-1].group() if pm else None, "section": section, "para": int(m[1]), "k": int(m[2]),
            "series": "pbc_mpc" if "例会" in before else None}


def resolve_locator(conn, series: str, period: str, section: str | None, paragraph: int, sentence: int) -> int:
    """期次 + 章节 + 第几段第几句 → 句编号。章节可以写全路径，也可以写能唯一确定章节的一部分。"""
    doc = _doc(conn, series, period)
    paths = [r[0] for r in conn.execute(
        """SELECT DISTINCT heading_path FROM block WHERE version_id = %s AND block_type = 'paragraph'""",
        (doc["version_id"],))]
    if section:
        cand = [p for p in paths if p == section] or [p for p in paths if p and section in p]
        if len(cand) != 1:
            raise QueryError(f"{doc['period']} 里章节“{section}”" + ("没有找到" if not cand else
                             "对应多个章节：" + "；".join(cand[:8])) + "。写完整的章节路径（list_documents 的 section）")
        hp = cand[0]
    else:
        if paths and None not in paths:
            raise QueryError("这份文件有章节，定位要带 section")
        hp = None
    r = conn.execute(
        """WITH p AS (SELECT block_id, row_number() OVER (ORDER BY ordinal) AS para FROM block
                      WHERE version_id = %s AND block_type = 'paragraph' AND heading_path IS NOT DISTINCT FROM %s),
                k AS (SELECT s.sentence_id, s.block_id, row_number() OVER (PARTITION BY s.block_id ORDER BY s.ordinal) AS k
                      FROM sentence s WHERE s.block_id IN (SELECT block_id FROM p))
           SELECT k.sentence_id FROM k JOIN p USING (block_id) WHERE p.para = %s AND k.k = %s""",
        (doc["version_id"], hp, int(paragraph), int(sentence))).fetchone()
    if r is None:
        raise QueryError(f"{doc['period']} · {hp or '正文'} 没有第{paragraph}段第{sentence}句")
    return r[0]


def read(conn, sentence_id: int | None = None, chunk_id: int | None = None, series: str = "pbc_mpr",
         period: str | None = None, section: str | None = None, paragraph: int | None = None,
         sentence: int | None = None, locator: str | None = None, context: int = 2, offset: int = 0,
         max_chars: int = 6000) -> dict:
    """读原文，四种用法（任选其一）：
      sentence_id：这句和前后各 context 句；
      locator 或 period + section + paragraph + sentence：按可读定位（第几段第几句）读回那一句和前后句；
      chunk_id：检索块的全部句子（表格块给表格原文）；
      series + period [+ section]：某期某章节的原文，按 offset 翻页；不给 section 时长文件只返回章节目录。
    每句带 sentence_id 和 loc（第几段第几句），引用到句。"""
    max_chars = max(500, min(int(max_chars), 12000))
    if locator:
        loc = str(locator).strip()
        ref = _CITE_ID.search(loc) if loc.startswith("《") else None
        if ref:
            if ref[1] == "句":
                sentence_id = int(ref[2])
            else:
                chunk_id = int(ref[2])
        else:
            m = parse_locator(loc)
            if not m:
                raise QueryError("locator 写成“2026Q3 · 章节 · 第3段第2句”（例会新闻稿没有章节：“例会 2026Q3 · 第2段第1句”）")
            period = m["period"] or period
            section = m["section"] or section
            paragraph, sentence = m["para"], m["k"]
            if not period:
                raise QueryError("locator 里要有期次，或另给 period")
            series = m["series"] or series
    if paragraph is not None or sentence is not None:
        if not (period and paragraph and sentence):
            raise QueryError("按定位读要同时给 period、paragraph（第几段）、sentence（第几句），有章节的文件还要给 section")
        sentence_id = resolve_locator(conn, series, period, section, paragraph, sentence)

    if sentence_id is not None:
        r = conn.execute("SELECT version_id, ordinal FROM sentence WHERE sentence_id = %s", (int(sentence_id),)).fetchone()
        if r is None:
            raise QueryError(f"没有句子 {sentence_id}")
        doc = _doc_of_version(conn, r[0])
        c = max(0, min(int(context), 10))
        rows = conn.execute(
            """SELECT s.sentence_id, s.text, b.heading_path FROM sentence s JOIN block b ON b.block_id = s.block_id
               WHERE s.version_id = %s AND s.ordinal BETWEEN %s AND %s ORDER BY s.ordinal""",
            (r[0], r[1] - c, r[1] + c)).fetchall()
        tgt = next(x for x in rows if x[0] == int(sentence_id))
        lc = locate(conn, [tgt[0]]).get(tgt[0])
        return {"document": _doc_head(doc), "cite": cite(doc["title"], doc["period"], doc["published"], tgt[2], tgt[0], loc=lc),
                "sentences": _sentences_payload(conn, rows, int(sentence_id))}

    if chunk_id is not None:
        r = conn.execute("""SELECT version_id, chunk_type, heading_path, text, first_sentence_id, last_sentence_id
                            FROM chunk WHERE chunk_id = %s""", (int(chunk_id),)).fetchone()
        if r is None:
            raise QueryError(f"没有检索块 {chunk_id}")
        vid, ctype, hp, text, s1, s2 = r
        doc = _doc_of_version(conn, vid)
        out = {"document": _doc_head(doc), "cite": cite(doc["title"], doc["period"], doc["published"], hp, chunk_id=int(chunk_id)),
               "section": hp, "type": "表格" if ctype == "table" else "正文"}
        if ctype == "table" or s1 is None:
            out["text"] = clip(text, max_chars)
            out["note"] = "表格没有切成句子，引用时写到章节和块编号"
            return out
        rows = conn.execute(
            """SELECT s.sentence_id, s.text, b.heading_path FROM sentence s JOIN block b ON b.block_id = s.block_id
               WHERE s.version_id = %s AND s.sentence_id BETWEEN %s AND %s ORDER BY s.ordinal""", (vid, s1, s2)).fetchall()
        out["sentences"] = _sentences_payload(conn, rows)
        return out

    if not period:
        raise QueryError("给 sentence_id、locator、chunk_id，或 series + period（可加 section）之一")
    doc = _doc(conn, series, period)
    if not section and doc["sentences"] > 80:
        outline = list_documents(conn, series=series, period=period)
        return {"document": _doc_head(doc), "note": f"全文 {doc['sentences']} 句，太长：请带上 section（章节名的一部分）再读",
                "sections": outline["sections"]}
    blocks = conn.execute(
        """SELECT b.block_id, b.block_type, b.heading_path, b.text FROM block b
           WHERE b.version_id = %s AND (%s::text IS NULL OR strpos(b.heading_path, %s) > 0) ORDER BY b.ordinal""",
        (doc["version_id"], section, section)).fetchall()
    if not blocks:
        raise QueryError(f"{doc['period']} 没有章节路径包含“{section}”的内容；先用 list_documents(series, period) 看目录")
    sents: dict[int, list[tuple]] = {}
    for sid, bid, text in conn.execute(
            """SELECT s.sentence_id, s.block_id, s.text FROM sentence s WHERE s.block_id = ANY(%s) ORDER BY s.ordinal""",
            ([b[0] for b in blocks],)):
        sents.setdefault(bid, []).append((sid, text))
    loc = locate(conn, [sid for v in sents.values() for sid, _ in v])
    items: list[dict] = []
    for bid, btype, hp, text in blocks:
        if btype == "heading":
            items.append({"heading": hp})
        elif btype == "paragraph":
            items.extend({"sentence_id": sid, "loc": loc_text(loc.get(sid)), "text": t} for sid, t in sents.get(bid, []))
        else:
            items.append({"block_id": bid, "type": {"table": "表格", "caption": "图表标题", "footnote": "注释"}.get(btype, btype),
                          "text": clip(text, 1500)})
    page, used, k = [], 0, max(0, int(offset))
    while k < len(items) and (not page or used + len(json.dumps(items[k], ensure_ascii=False)) <= max_chars):
        used += len(json.dumps(items[k], ensure_ascii=False))
        page.append(items[k])
        k += 1
    out = {"document": _doc_head(doc), "section_filter": section, "items": page,
           "range": f"{offset + 1}–{k} / {len(items)}"}
    if k < len(items):
        out["next_offset"] = k
    return out


# ---------------------------------------------------------------------------
# compare
# ---------------------------------------------------------------------------

UNCHANGED = "(sc.match = 'paired' AND sc.placement = 'same' AND sc.content IS NOT DISTINCT FROM 'identical')"
SHOW = {
    "changes": f"NOT {UNCHANGED}",
    "modified": "sc.match = 'paired' AND sc.content IS DISTINCT FROM 'identical'",
    "unclassified": "sc.match = 'paired' AND sc.content IS NULL",
    "data": "sc.content = 'data_update'",
    "flips": "sc.slot_diff @> '[{\"flip\": true}]'",
    "added": "sc.match = 'added'",
    "deleted": "sc.match = 'deleted'",
    "moved": "sc.placement = 'moved'",
    "all": "TRUE",
}
# hinted：只要带规则提示的待分类改写（analysis/rewrite_hints.py，现场算）。SQL 先取待分类改写，再按提示过滤
SHOW["hinted"] = SHOW["unclassified"]


def change_label(match: str, placement: str | None, content: str | None) -> str:
    if match == "added":
        return "新增"
    if match == "deleted":
        return "删除"
    if content == "identical":
        return "移动" if placement == "moved" else "原样"
    base = {"data_update": "数据更新", "rewording": "措辞调整", "substantive": "实质修改"}.get(content, "改写（待分类）")
    return base + ("·搬家" if placement == "moved" else "")


def _core(t: str | None) -> str:
    return "".join(ch for ch in (t or "") if ch.isalnum())


def _group_duplicates(rows: list[dict]) -> list[dict]:
    """合并摘要与正文的相近改动，保留数值、方向反转或槽位差异不同的记录。"""
    from rapidfuzz import fuzz
    groups: list[dict] = []
    for r in rows:
        old_text, new_text = [(r[key] or {}).get("text") or "" for key in ("old", "new")]
        old, new = _core(old_text), _core(new_text)
        numbers = tuple(tuple(canonical(m.group()) for m in NUMBER.finditer(repair(text).text))
                        for text in (old_text, new_text))
        for g in groups:
            if (g["type"] == r["type"] and g["_numbers"] == numbers and g.get("data") == r.get("data")
                    and g.get("flip") == r.get("flip") and (not old or fuzz.ratio(old, g["_old"]) >= 90)
                    and (not new or fuzz.ratio(new, g["_new"]) >= 90)):
                if r["section"] not in g["also_in"] and r["section"] != g["section"]:
                    g["also_in"].append(r["section"])
                g["duplicate_change_ids"].append(r["change_id"])
                break
        else:
            groups.append({**r, "also_in": [], "duplicate_change_ids": [], "_old": old, "_new": new, "_numbers": numbers})
    for g in groups:
        del g["_old"], g["_new"], g["_numbers"]
        if not g["also_in"]:
            del g["also_in"]
        if not g["duplicate_change_ids"]:
            del g["duplicate_change_ids"]
    return groups


def _counterparts(conn, cid: int, ids: list[int], side: str) -> dict[int, tuple[int, str, float]]:
    """新增句 → 语义最近的删除句（side='added'），或反过来；余弦 ≥ COUNTERPART_MIN 才返回。"""
    if not ids:
        return {}
    other, col = ("deleted", "old_sentence_id") if side == "added" else ("added", "new_sentence_id")
    rows = conn.execute(
        f"""SELECT a.sid, x.sid2, x.text, x.cos FROM unnest(%s::bigint[]) AS a(sid)
            JOIN sentence_embedding ea ON ea.sentence_id = a.sid AND ea.model = %s
            CROSS JOIN LATERAL (
                SELECT sc.{col} AS sid2, s.text, 1 - (ea.embedding <=> eb.embedding) AS cos
                FROM sentence_change sc
                JOIN sentence_embedding eb ON eb.sentence_id = sc.{col} AND eb.model = %s
                JOIN sentence s ON s.sentence_id = sc.{col}
                WHERE sc.comparison_id = %s AND sc.match = %s
                ORDER BY ea.embedding <=> eb.embedding LIMIT 1) x""",
        (ids, MODEL, MODEL, cid, other)).fetchall()
    return {a: (b, t, c) for a, b, t, c in rows if c >= COUNTERPART_MIN}


def _part(hp: str | None) -> str:
    return (hp or "（无章节）").split(" > ")[0]


def compare(conn, period: str, series: str = "pbc_mpr", against: str = "prev", show: str = "changes",
            section: str | None = None, min_importance: float = 0.0, limit: int = 15, offset: int = 0,
            dedupe: bool = True, *, max_output_chars: int | None = None) -> dict:
    """某期 vs 上一期（against=prev）/ 去年同期（yoy）/ 指定期次的逐句改动（align_v6），按重要性排序。

    show：changes（默认：除原样以外全部，数据更新也在）/ modified（内容有变）/ unclassified（待分类改写）/
          data（数据更新）/ flips（方向反转）/ added / deleted / moved / all（含原样）/
          hinted（只要带规则提示的待分类改写）。
    summary 给整组计数和按部分、按专栏的分布；coverage 给本页范围和本会话累计看过的比例（用来定结论强度）。
    待分类改写每条附 hints（规则提示，不是结论；analysis/rewrite_hints.py 现场算），拆分、合并的行附 group。
    """
    if show not in SHOW:
        raise QueryError(f"show 只能是：{'、'.join(SHOW)}")
    limit, offset = max(1, min(int(limit), 50)), max(0, int(offset))
    doc = _doc(conn, series, period)
    cands = conn.execute(
        """SELECT c.comparison_id, c.compare_type, b.period_label, b.title, (b.published_at AT TIME ZONE 'Asia/Shanghai')::date
           FROM comparison c JOIN document b ON b.canonical_version_id = c.base_version_id
           WHERE c.new_version_id = %s AND c.aligner = %s ORDER BY c.created_at DESC""",
        (doc["version_id"], ALIGNER)).fetchall()
    want = against.strip().lower()
    pick = [c for c in cands if (c[1] == want if want in ("prev", "yoy") else c[2] == parse_period(against)[0])]
    if not pick:
        have = "、".join(f"{c[1]}（{c[2]}）" for c in cands) or "无"
        raise QueryError(f"{doc['series']} {doc['period']} 没有对 {against} 的对比（{ALIGNER}）。现有：{have}"
                         + not_ready(conn, doc["series"], doc["period"]))
    cid, ctype, base_period, base_title, base_pub = pick[0]

    stats = conn.execute(
        """SELECT sc.match, sc.placement, sc.content, sc.slot_diff @> '[{"flip": true}]', count(*)
           FROM sentence_change sc WHERE sc.comparison_id = %s GROUP BY 1, 2, 3, 4""", (cid,)).fetchall()
    cnt = lambda f: sum(n for m, p, c, fl, n in stats if f(m, p, c, fl))      # noqa: E731
    summary = {
        "rows": cnt(lambda *a: True),
        "paired": cnt(lambda m, p, c, fl: m == "paired"),
        "unchanged": cnt(lambda m, p, c, fl: m == "paired" and p == "same" and c == "identical"),
        "moved": cnt(lambda m, p, c, fl: m == "paired" and p == "moved"),
        "data_update": cnt(lambda m, p, c, fl: c == "data_update"),
        "flips": cnt(lambda m, p, c, fl: bool(fl)),
        "unclassified_rewrites": cnt(lambda m, p, c, fl: m == "paired" and c is None),
        "added": cnt(lambda m, p, c, fl: m == "added"),
        "deleted": cnt(lambda m, p, c, fl: m == "deleted"),
    }
    every = conn.execute(
        f"""SELECT sc.change_id, sc.match, sc.content, nb.heading_path, ob.heading_path
            FROM sentence_change sc
            LEFT JOIN sentence o ON o.sentence_id = sc.old_sentence_id LEFT JOIN block ob ON ob.block_id = o.block_id
            LEFT JOIN sentence n ON n.sentence_id = sc.new_sentence_id LEFT JOIN block nb ON nb.block_id = n.block_id
            WHERE sc.comparison_id = %s AND NOT {UNCHANGED}""", (cid,)).fetchall()
    by_part: dict[str, dict] = {}
    by_box: dict[tuple[str, str], int] = {}
    for _chid, m, c, nhp, ohp in every:
        hp = nhp or ohp
        d = by_part.setdefault(_part(hp), {"part": _part(hp), "changes": 0, "unclassified": 0, "added": 0, "deleted": 0})
        d["changes"] += 1
        d["unclassified"] += m == "paired" and c is None
        d["added"] += m == "added"
        d["deleted"] += m == "deleted"
        for side, path in ((doc["period"], nhp), (base_period, ohp)):
            box = next((seg for seg in (path or "").split(" > ") if seg.startswith("专栏")), None)
            if box:
                by_box[(side, box)] = by_box.get((side, box), 0) + 1
    summary["by_part"] = list(by_part.values())
    if by_box:
        summary["by_box"] = [{"period": p, "box": b, "changes": n} for (p, b), n in by_box.items()]

    from analysis.rewrite_hints import NOTE as HINT_NOTE
    from analysis.rewrite_hints import comparison_hints
    from analysis.rewrite_labels import comparison_labels
    hint_of = comparison_hints(conn, cid)
    label_of = comparison_labels(conn, cid)                # 改写标签（视图 sentence_change_labeled），没有时为空
    if label_of:
        summary["labels"] = {"rows": len(label_of), "source": "；".join(sorted({x.source for x in label_of.values()})),
                             "note": "标签来自模型判断，不是人工结论；不同意时在报告里写理由，不改库"}
    summary["hinted_rewrites"] = {
        "rows": sum(bool(v["hints"]) for v in hint_of.values()),
        "可能只是措辞": sum(any(h["rule"] == "wording" for h in v["hints"]) for v in hint_of.values()),
        "力度词约定表": sum(any(h["rule"] == "force" for h in v["hints"]) for v in hint_of.values()),
        "疑似方向反转": sum(any(h["rule"] == "flip" for h in v["hints"]) for v in hint_of.values()),
        "note": HINT_NOTE + "；show=\"hinted\" 只看带提示的改写"}
    rows = conn.execute(
        f"""SELECT sc.change_id, sc.match, sc.placement, sc.content, coalesce(sc.importance, 0), sc.score, sc.similarity,
                   sc.link, sc.old_sentence_id, o.text, ob.heading_path, sc.new_sentence_id, n.text, nb.heading_path,
                   sc.slot_diff, sc.text_diff
            FROM sentence_change sc
            LEFT JOIN sentence o ON o.sentence_id = sc.old_sentence_id LEFT JOIN block ob ON ob.block_id = o.block_id
            LEFT JOIN sentence n ON n.sentence_id = sc.new_sentence_id LEFT JOIN block nb ON nb.block_id = n.block_id
            WHERE sc.comparison_id = %s AND ({SHOW[show]}) AND coalesce(sc.importance, 0) >= %s
              AND (%s::text IS NULL OR strpos(nb.heading_path, %s) > 0 OR strpos(ob.heading_path, %s) > 0)
            ORDER BY coalesce(sc.importance, 0) DESC, coalesce(n.ordinal, o.ordinal), sc.change_id""",
        (cid, float(min_importance), section, section, section)).fetchall()
    from analysis.show import render, render_slots
    items = []
    for (chid, m, p, c, imp, score, sim, link, osid, otext, ohp, nsid, ntext, nhp, sd, td) in rows:
        hint = hint_of.get((osid, nsid)) if m == "paired" and c is None else None
        if show == "hinted" and not (hint and hint["hints"]):
            continue
        it = {"change_id": chid, "type": change_label(m, p, c), "importance": round(imp, 2),
              "section": nhp or ohp,
              "old": {"sentence_id": osid, "text": clip(otext, SENT_CLIP)} if osid else None,
              "new": {"sentence_id": nsid, "text": clip(ntext, SENT_CLIP)} if nsid else None}
        if m == "paired":
            if ohp != nhp:
                it["old"]["section"] = ohp
            if score is not None:
                it["pair_score"] = round(score, 2)
        if link:
            it["link"] = {"split": "拆分（一句拆成几句）", "merge": "合并（几句并成一句）"}.get(link, link)
        if sd:
            it["data"] = render_slots(sd)
            if any(x.get("flip") for x in sd):
                it["flip"] = True
        if td and any(op["op"] != "eq" for op in td):
            it["text_diff"] = clip(render(td, False), 600)
        lb = label_of.get((osid, nsid)) if m == "paired" and c is None else None
        if lb:
            it["label"] = {"verdict": lb.verdict, "flip": lb.flip, "basis": lb.basis, "source": lb.source,
                           **({"disagree": f"判过 {lb.runs} 次，判法不一致"} if lb.disagree else {})}
        if hint:
            if hint["group"]:
                it["group"] = hint["group"]
            if hint["hints"]:
                it["hints"] = [h["hint"] for h in hint["hints"]] + [HINT_NOTE]
        items.append(it)
    matched = len(items)
    if dedupe:
        items = _group_duplicates(items)
    page = items[offset:offset + limit]

    for side in ("added", "deleted"):
        key = "new" if side == "added" else "old"
        ids = [it[key]["sentence_id"] for it in page if it["type"] == ("新增" if side == "added" else "删除")]
        cps = _counterparts(conn, cid, ids, side)
        for it in page:
            if it[key] and it[key]["sentence_id"] in cps and it["type"] in ("新增", "删除"):
                sid2, t2, cos = cps[it[key]["sentence_id"]]
                it["possible_counterpart"] = {"sentence_id": sid2, "text": clip(t2, SENT_CLIP), "cos": round(cos, 3),
                                              "note": "可能是同一句的大幅改写，没配上；自己读两句判断"}
    cites = sentence_cites(conn, [x for it in page for x in (
        (it["old"] or {}).get("sentence_id"), (it["new"] or {}).get("sentence_id"),
        (it.get("possible_counterpart") or {}).get("sentence_id"))])
    for it in page:
        for key in ("old", "new", "possible_counterpart"):
            if it.get(key) and it[key]["sentence_id"] in cites:
                it[key]["cite"] = cites[it[key]["sentence_id"]]["cite"]

    seen = _SEEN.get(cid, set()).copy()
    for it in page:
        seen.add(it["change_id"])
        seen.update(it.get("duplicate_change_ids", []))
    total_changes = len(every)
    unclassified_ids = {x[0] for x in every if x[1] == "paired" and x[2] is None}
    coverage = {"this_page": f"{show} 第 {offset + 1}–{offset + len(page)} 组，共 {len(items)} 组（{matched} 行）",
                "seen_in_session": f"本会话已看过 {len(seen & {x[0] for x in every})} / {total_changes} 行改动"
                                   f"（{len(seen & {x[0] for x in every}) / max(total_changes, 1):.0%}），"
                                   f"其中待分类改写 {len(seen & unclassified_ids)} / {len(unclassified_ids)}"}
    out = {"new": _doc_head(doc),
           "base": {"period": base_period, "title": base_title,
                    "cite": cite(base_title, base_period, base_pub, None)},
           "compare_type": ctype, "aligner": ALIGNER, "summary": summary,
           "show": show, "matched_rows": matched, "groups": len(items), "coverage": coverage, "items": page}
    if offset + limit < len(items):
        out["next_offset"] = offset + limit
    if max_output_chars is not None and len(json.dumps(out, ensure_ascii=False, default=str)) > max_output_chars:
        raise QueryError("对比结果超过返回上限，请减小 limit 后从同一 offset 重试")
    _SEEN[cid] = seen
    return out


# ---------------------------------------------------------------------------
# phrase_timeline
# ---------------------------------------------------------------------------

def phrase_timeline(conn, phrase: str | None = None, category: str | None = None, series: str = "pbc_mpr",
                    period_from: str | None = None, period_to: str | None = None, examples: bool = True,
                    limit: int = 40, offset: int = 0) -> dict:
    """某个说法哪些期出现、是前瞻还是回顾。

    phrase 在重点表述清单（config/phrases.toml）里：用已有的出现记录和时间指向标注（执行报告）；
    不在清单里：按原文逐句查找（忽略引号），没有时间指向。这种查找是穷举，可以支持“没有出现”的结论。
    phrase 可以用 | 隔开几个同义说法（如“降准|存款准备金率|准备金率”），任一出现即算，每期列出命中了哪些。
    不给 phrase：列出清单（可按 category 筛）。
    汇总（first / last / when / 空档）覆盖整个期次范围；逐期明细 by_period 按 limit / offset 翻页。
    """
    limit, offset = max(1, min(int(limit), 110)), max(0, int(offset))
    _series_list(conn, series)
    p_from = parse_period(period_from)[1] if period_from else date(1900, 1, 1)
    p_to = parse_period(period_to)[1] if period_to else date(2999, 1, 1)
    periods = conn.execute(
        """SELECT d.period_label, EXISTS (SELECT 1 FROM sentence s WHERE s.version_id = d.canonical_version_id)
           FROM document d JOIN doc_series ds ON ds.series_id = d.series_id
           WHERE ds.code = %s AND d.canonical_version_id IS NOT NULL AND d.period_start BETWEEN %s AND %s
           ORDER BY d.period_start""", (series, p_from, p_to)).fetchall()
    order = [label for label, _ in periods]

    if not phrase:
        rows = conn.execute(
            """SELECT p.text, p.category, p.polarity, p.note, array_agg(DISTINCT cs.period_label)
                      FILTER (WHERE cs.period_label IS NOT NULL)
               FROM phrase p LEFT JOIN phrase_occurrence po ON po.phrase_id = p.phrase_id
               LEFT JOIN current_sentence cs ON cs.sentence_id = po.sentence_id
                    AND cs.series_id = (SELECT series_id FROM doc_series WHERE code = %s)
                    AND cs.period_start BETWEEN %s AND %s
               WHERE %s::text IS NULL OR p.category = %s
               GROUP BY p.phrase_id ORDER BY p.category, p.phrase_id""",
            (series, p_from, p_to, category, category)).fetchall()
        return {"series": series, "phrases": [
            {"phrase": t, "category": cat, "polarity": {1: "偏松", -1: "偏紧"}.get(pol, "中性"), "note": note,
             "periods": len(ps or []), "when": compress_periods(ps or [], order)} for t, cat, pol, note, ps in rows]}

    terms = [t for t in (_QUOTES.sub("", x).strip() for x in str(phrase).split("|")) if t]
    if not terms:
        raise QueryError("phrase 不能为空")
    text = "|".join(terms)
    p = conn.execute("SELECT phrase_id, text, category, polarity FROM phrase WHERE text = %s", (text,)).fetchone() \
        if len(terms) == 1 else None
    if p:
        rows = conn.execute(
            """SELECT cs.period_label, cs.sentence_id, cs.text, cs.heading_path
               FROM phrase_occurrence po JOIN current_sentence cs ON cs.sentence_id = po.sentence_id
               JOIN doc_series ds ON ds.series_id = cs.series_id
               WHERE po.phrase_id = %s AND ds.code = %s AND cs.period_start BETWEEN %s AND %s
               ORDER BY cs.period_start, cs.ordinal""", (p[0], series, p_from, p_to)).fetchall()
        from analysis.orientation import labels
        lab = labels(conn)
    else:
        rows = conn.execute(
            f"""SELECT cs.period_label, cs.sentence_id, cs.text, cs.heading_path
                FROM current_sentence cs JOIN doc_series ds ON ds.series_id = cs.series_id
                WHERE ds.code = %s AND cs.period_start BETWEEN %s AND %s
                  AND EXISTS (SELECT 1 FROM unnest(%s::text[]) t
                              WHERE strpos(regexp_replace(cs.text, '{_QUOTES_SQL}', '', 'g'), t) > 0)
                ORDER BY cs.period_start, cs.ordinal""", (series, p_from, p_to, terms)).fetchall()
        lab = {}
    by: dict[str, dict] = {}
    for period, sid, stext, hp in rows:
        o = lab.get(sid)
        kind = (o["phrases"].get(text, o["label"]) if o else None)
        cell = by.setdefault(period, {"period": period, "hits": 0, "kinds": {}, "terms": {}, "sentence_ids": [], "_ex": None})
        cell["hits"] += 1
        cell["sentence_ids"].append(sid)
        if kind:
            cell["kinds"][KIND_ZH[kind]] = cell["kinds"].get(KIND_ZH[kind], 0) + 1
        if len(terms) > 1:
            plain = _QUOTES.sub("", stext)
            for t in terms:
                if t in plain:
                    cell["terms"][t] = cell["terms"].get(t, 0) + 1
        best = RANK.get(kind, -1)
        if cell["_ex"] is None or best > cell["_ex"][0]:
            cell["_ex"] = (best, sid, stext, hp)
    cells = []
    for period in [x for x in order if x in by]:
        c = by[period]
        _, sid, stext, hp = c.pop("_ex")
        for key in ("kinds", "terms"):
            if not c[key]:
                del c[key]
        if examples:
            c["example"] = {"sentence_id": sid, "text": clip(stext, 80), "section": hp}
        c["sentence_ids"] = c["sentence_ids"][:5]
        cells.append(c)
    hit = [c["period"] for c in cells]
    span = order[order.index(hit[0]):order.index(hit[-1]) + 1] if hit else []
    page = cells[offset:offset + limit]
    if examples:
        cites = sentence_cites(conn, [c["example"]["sentence_id"] for c in page])
        for c in page:
            c["example"]["cite"] = cites.get(c["example"]["sentence_id"], {}).get("cite")
    no_text = [label for label, has_text in periods if not has_text]
    out = {"phrase": text, "series": series, "in_phrase_list": bool(p),
           "exhaustive": not p and bool(order) and not no_text,
           "periods_in_range": len(order), "periods_with_hits": len(hit),
           "first": hit[0] if hit else None, "last": hit[-1] if hit else None,
           "when": compress_periods(hit, order), "gaps_between_first_and_last": [x for x in span if x not in by],
           "periods_without_hits": len(order) - len(no_text) - len(hit), "by_period": page}
    if no_text:
        out["periods_without_text"] = no_text
    if offset + limit < len(cells):
        out["next_offset"] = offset + limit
    if p:
        out["category"], out["polarity"] = p[2], {1: "偏松", -1: "偏紧"}.get(p[3], "中性")
        out["note"] = "使用重点表述清单的匹配和排除规则。要逐句核对字面出现情况，请用 | 列出同义说法。"
        if series != "pbc_mpr":
            out["note"] += "时间指向只给执行报告标过。"
    else:
        out["note"] = "逐句查找所选范围中已入库的正文（忽略引号）。变体写法用 | 一起查。"
    if not order or no_text:
        out["note"] += "所选范围没有可用期次，或部分期次没有可检索正文。"
    return out


# ---------------------------------------------------------------------------
# 终端入口
# ---------------------------------------------------------------------------

def _tools() -> dict:
    from rag.docfiles import document, excerpt, prepare_comparison
    from rag.signals import signal_evidence, signals
    from rag.verify import verify
    return {"list_documents": list_documents, "search": search, "read": read, "compare": compare,
            "phrase_timeline": phrase_timeline, "verify": verify, "document": document, "excerpt": excerpt,
            "prepare_comparison": prepare_comparison, "signals": signals, "signal_evidence": signal_evidence}


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    tools = _tools()
    if not argv or argv[0] not in tools:
        print(f"用法：python -m rag.tools <{'|'.join(tools)}> key=value ...（quotes=@文件 从 JSON 文件读引文清单）",
              file=sys.stderr)
        return 2
    kw = {}
    for a in argv[1:]:
        k, _, v = a.partition("=")
        if k == "quotes":
            kw[k] = json.loads(open(v[1:], encoding="utf-8").read() if v.startswith("@") else v)
        elif v.lower() in ("true", "false"):
            kw[k] = v.lower() == "true"
        elif re.fullmatch(r"-?\d+", v) and k not in ("query", "phrase", "phrases", "section", "locator"):
            kw[k] = int(v)
        else:
            kw[k] = v
    try:
        with connect() as conn:
            print(json.dumps(tools[argv[0]](conn, **kw), ensure_ascii=False, indent=1, default=str))
    except QueryError as e:
        print(f"✗ {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
