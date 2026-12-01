"""引文清单核对：回答里每个引号的文字，逐字核对它所引的句子（或检索块）。只读，纯 Python 比对，不调用模型。

输入是引文清单，不是回答全文：
  [{"quote": "价格总水平预期目标相匹配", "sentence_ids": [28], "tag": "证据 #3"}, ...]
  · quote：引号里的文字，2–800 字；
  · sentence_ids：所引的句编号，一个或几个；引表格时改给 chunk_id（检索块编号），两者至少给一个；
  · tag：调用方自己的标记，原样返回，方便对回去。
  每次最多 200 条，超出请分批交；第二次起只交上次没通过的条目。

通过的条件：引文出现在所引的某一句里、同一文本版本中连续几句连起来的文字里，或所引的块里。
比对时忽略空白、引号和全角半角差别；中间写“……”表示省略，省略号分开的各段按顺序出现即可。
没通过的原因只有三种：编号不存在、不在所引句子里、没给编号。没通过的条目附 suggest：
在全库找这段文字实际在哪几句（优先清单里引过的期次，最多 3 处），给短定位“句 N · 期次 · 章节 · 第几段第几句”。

只核对引号。数字要核对的话，连同数字所在的原文片段一起放进引号，例如“同比增长8.0%”。

  .venv/bin/python -m rag.tools verify quotes=@quotes.json
"""

from __future__ import annotations

import re
import unicodedata

from rag.tools import QueryError, _QUOTES_SQL, clip, sentence_cites

MAX_QUOTES = 200
MAX_PROBLEMS = 60
_ELLIPSIS = re.compile(r"\.{3,}")


def _norm(s: str) -> str:
    return re.sub(r"[\s“”‘’「」『』\"']", "", unicodedata.normalize("NFKC", s))


def _quote_in(quote: str, text: str) -> bool:
    """引文是否在 text 里：忽略空白、引号、全角半角；省略号隔开的各段按顺序出现即可。"""
    pos = 0
    hay = _norm(text)
    parts = [p for p in _ELLIPSIS.split(_norm(quote)) if p]
    if not parts:
        return False
    for part in parts:
        k = hay.find(part, pos)
        if k < 0:
            return False
        pos = k + len(part)
    return True


def short_loc(meta: dict, sid: int) -> str:
    """句 N · 期次 · 章节 · 第几段第几句（例会新闻稿没有章节，写“例会”）。"""
    parts = [f"句 {sid}", meta["period"]]
    if meta.get("series") == "pbc_mpc":
        parts.append("例会")
    elif meta.get("section"):
        parts.append(meta["section"].split(" > ")[-1])
    if meta.get("loc"):
        parts.append(meta["loc"])
    return " · ".join(parts)


def _suggest(conn, quote: str, prefer: set[str]) -> list[str]:
    """引文最长的一段（省略号隔开）在全库哪几句里出现：优先清单里引过的期次，再按期次从新到旧，最多 3 句。"""
    parts = sorted(re.split(r"…+|\.{3,}", re.sub(r"[\s“”‘’「」『』\"']", "", quote)), key=len, reverse=True)
    if not parts or len(parts[0]) < 4:
        return []
    rows = conn.execute(
        f"""SELECT cs.sentence_id FROM current_sentence cs
            WHERE strpos(regexp_replace(cs.text, '{_QUOTES_SQL}', '', 'g'), %s) > 0
            ORDER BY (cs.period_label = ANY(%s)) DESC, cs.period_start DESC LIMIT 3""",
        (parts[0], sorted(prefer))).fetchall()
    info = sentence_cites(conn, [r[0] for r in rows])
    return [short_loc(info[r[0]], r[0]) for r in rows if r[0] in info]


def _int_list(v, what: str, index: int) -> list[int]:
    if v is None or v == "" or v == []:
        return []
    items = v if isinstance(v, (list, tuple)) else [v]
    out = []
    for x in items:
        try:
            out.append(int(str(x).strip().removeprefix("句").removeprefix("块").strip()))
        except ValueError:
            raise QueryError(f"第 {index} 条的 {what} 要是编号（整数），现为 {x!r}") from None
    return out


def _parse(quotes) -> list[dict]:
    if not isinstance(quotes, list):
        raise QueryError("quotes 要是列表：[{\"quote\": \"…\", \"sentence_ids\": [28]}, …]")
    if not quotes:
        raise QueryError("quotes 是空的：把回答里每个引号的文字和它的句编号整理成清单再交")
    if len(quotes) > MAX_QUOTES:
        raise QueryError(f"一次最多核对 {MAX_QUOTES} 条，这次 {len(quotes)} 条：请分批交")
    out = []
    for i, q in enumerate(quotes):
        if not isinstance(q, dict) or not isinstance(q.get("quote"), str):
            raise QueryError(f"第 {i} 条要是对象，且有字符串字段 quote")
        text = q["quote"].strip().strip("“”「」\"")
        if not 2 <= len(text) <= 800:
            raise QueryError(f"第 {i} 条的 quote 要 2–800 字，现为 {len(text)} 字")
        out.append({"index": i, "quote": text, "tag": q.get("tag"),
                    "sids": _int_list(q.get("sentence_ids"), "sentence_ids", i),
                    "chunks": _int_list(q.get("chunk_id"), "chunk_id", i)})
    return out


def _sentence_sources(ids: list[int], sentences: dict[int, tuple[int, int, str]]) -> list[str]:
    """同一文本版本里连续的句子可以合并核对，其他句子各自核对。"""
    groups: list[list[str]] = []
    previous = None
    for version, ordinal, text in sorted(sentences[i] for i in set(ids)):
        if previous != (version, ordinal - 1):
            groups.append([])
        groups[-1].append(text)
        previous = (version, ordinal)
    return ["".join(group) for group in groups]


def verify(conn, quotes: list[dict]) -> dict:
    """核对引文清单：每条引文是否逐字在所引的句子或块里。passed=false 时按 problems 的 suggest 改正，只把改过的再交一次。"""
    items = _parse(quotes)
    sids = sorted({i for it in items for i in it["sids"]})
    chunks = sorted({i for it in items for i in it["chunks"]})
    sentences = {sid: (vid, ordinal, text) for sid, vid, ordinal, text in conn.execute(
        "SELECT sentence_id, version_id, ordinal, text FROM sentence WHERE sentence_id = ANY(%s)", (sids,))} if sids else {}
    ctext = dict(conn.execute("SELECT chunk_id, text FROM chunk WHERE chunk_id = ANY(%s)", (chunks,)).fetchall()) \
        if chunks else {}
    periods = {v["period"] for v in sentence_cites(conn, list(sentences)).values()} if sentences else set()
    problems = []
    for it in items:
        cited = it["sids"] + [f"块 {i}" for i in it["chunks"]]
        missing = [i for i in it["sids"] if i not in sentences] + [f"块 {i}" for i in it["chunks"] if i not in ctext]
        if not cited:
            reason = "没给编号"
        elif missing:
            reason = "编号不存在"
        else:
            sources = _sentence_sources(it["sids"], sentences) + [ctext[i] for i in it["chunks"]]
            if any(_quote_in(it["quote"], s) for s in sources):
                continue
            reason = "不在所引句子里"
        p = {"index": it["index"]}
        if it["tag"] is not None:
            p["tag"] = it["tag"]
        p.update({"quote": clip(it["quote"], 200), "cited": cited, "reason": reason})
        if missing:
            p["missing"] = missing
        p["suggest"] = _suggest(conn, it["quote"], periods)
        problems.append(p)
    out = {"passed": not problems, "checked": len(items), "ok": len(items) - len(problems),
           "problems": problems[:MAX_PROBLEMS]}
    if len(problems) > MAX_PROBLEMS:
        out["more_problems"] = len(problems) - MAX_PROBLEMS
    return out
