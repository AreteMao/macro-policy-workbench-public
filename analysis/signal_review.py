"""宽口径信号的筛选：给 Agent 备证据、复核 Agent 的判断、入库。只做工具，不调用模型，筛选由另一个 Agent 做。

  .venv/bin/python -m analysis.signal_review export --period 2026Q3 [--scope broad] [--batch 40]     # 只读，写 annotations/signal_review/todo/
  .venv/bin/python -m analysis.signal_review check annotations/signal_review/<run>                    # 只读，程序复核，列出驳回的
  .venv/bin/python -m analysis.signal_review ingest annotations/signal_review/<run>                   # 用户运行，写 signal_verdict

证据只给那一期发布时能看到的内容：上期、本期、往期、同季度例会，不看未来。
判断文件：annotations/signal_review/<run>/verdicts/*.jsonl，第一行文件头，之后每行一条（格式见 rag/README.md“信号筛选”）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from rapidfuzz import fuzz, process

from analysis import claims as cl
from analysis import presence as core_layer
from analysis.corpus import Corpus, squeeze
from analysis.persist import bare, clause_at, split_clauses
from analysis.rewrite_hints import REPO
from analysis.sections import title
from analysis.signals import GONE, N_RUN, PRESENT, PROGRAM, REWORDED, SERIES, Engine

ROOT = REPO / "annotations" / "signal_review"
TASK = "signal_review"
MODEL = "qwen3.7-text-embedding@1024"
SCOPES = ("broad", "strict")
VERDICTS = {"gone": "没了", "moved": "挪到别处", "renamed": "改名", "rebased": "换比较基准", "merged": "并入", "qualitative": "数字变定性",
            "not_comparable": "不可比"}
NEED_EVIDENCE = ("moved", "renamed", "rebased", "merged", "qualitative")
FIELDS = ("signal_key", "verdict", "aliases", "evidence", "importance", "reason")
HEADER = {"annotator": str, "series": str, "period": str, "base_period": str, "against": str, "program": str, "run": str, "batch": str,
          "created": str}
REASON_MAX = 30
SAME_NAME_MAX = 5
BATCH = 40

ROW_COLS = ("signal_key", "kind", "methods", "period", "base_period", "compare_type", "series", "old_sentence_ids", "new_sentence_ids",
            "section", "layer", "item_key", "clause", "char_start", "char_end", "metric_names", "category", "basis_old", "basis_new",
            "literal_old", "literal_new", "unit", "l", "k", "l_strict", "k_strict", "chain_l", "first_period", "reworded", "seasonal",
            "merged_to", "in_mpc", "moved_to", "excerpt", "detail")


def fetch(conn, where: str, args: tuple, view: str = "change_signal_v") -> list[dict]:
    return [dict(zip(ROW_COLS, r, strict=True)) for r in conn.execute(
        f"SELECT {', '.join(ROW_COLS)} FROM {view} WHERE {where} ORDER BY kind, l DESC, k DESC, signal_key", args).fetchall()]


# ---------------------------------------------------------------------------
# 证据
# ---------------------------------------------------------------------------

class Evidence:
    """一条信号的证据；同一期的材料共用缓存。"""

    def __init__(self, conn, series: str = SERIES, engine: Engine | None = None) -> None:
        self.conn = conn
        self.eng = engine or Engine(conn, series, chain=_NoChain())
        self.corpus, self.mpc = self.eng.corpus, self.eng.mpc
        self._bare: dict[str, tuple[list, list[str]]] = {}

    # ---- 小工具 ----
    def sent(self, period: str, sid: int, corpus: Corpus | None = None) -> dict:
        s = (corpus or self.corpus).by_id(period)[sid]
        return {"sentence_id": sid, "section": s.hp, "text": s.text}

    def _pool(self, period: str) -> tuple[list, list[str]]:
        if period not in self._bare:
            ss = self.corpus.sents(period)
            self._bare[period] = (ss, [bare(s.text) for s in ss])
        return self._bare[period]

    def target(self, r: dict) -> tuple[int | None, str]:
        """(旧句, 要找的那一段文字)：断档是分句，沉默是数值所在的分句，其余是整句。"""
        if not r["old_sentence_ids"]:
            return None, r["clause"] or r["excerpt"]
        sid = r["old_sentence_ids"][0]
        text = self.corpus.by_id(r["base_period"])[sid].text
        if r["kind"] == "gap" and r["clause"]:
            return sid, r["clause"]
        if r["kind"] == "silent" and r["char_start"] is not None:
            return sid, clause_at(text, r["char_start"], r["char_end"])
        return sid, text

    def terms(self, r: dict) -> list[str]:
        """这个指标的名字：归一后的名字，核心层的再加指标表里的 names。"""
        out = list(r["metric_names"])
        it = self.eng.presence.items.get(("indicator", r["item_key"])) if r["item_key"] else None
        return list(dict.fromkeys([*(it.names if it else ()), *out]))

    # ---- 各项 ----
    def near(self, r: dict) -> list[dict]:
        """本期最接近的 3 句：字面相似 2 句、句向量余弦 1 句。"""
        sid, target = self.target(r)
        ss, pool = self._pool(r["period"])
        whole = sid is not None and (r["kind"] != "gap" or not r["clause"])       # 断档按分句找，其余按整句找
        t = bare(self.corpus.by_id(r["base_period"])[sid].text if whole else target)
        out: list[dict] = []
        got = process.extract(t, pool, scorer=fuzz.ratio if whole else fuzz.partial_ratio, limit=8)
        got = sorted(got, key=lambda g: (-round(g[1], 1), -fuzz.ratio(t, g[0]), g[2]))
        for _text, score, i in got:
            if len(pool[i]) < len(t) * 0.5 or len(out) == 2:
                continue
            out.append({**self._brief(ss[i]), "how": "字面", "score": round(score, 1)})
        if sid is not None:
            rows = self.conn.execute(
                """SELECT e2.sentence_id, 1 - (e1.embedding <=> e2.embedding)
                   FROM sentence_embedding e1, sentence_embedding e2 JOIN sentence s ON s.sentence_id = e2.sentence_id
                   WHERE e1.sentence_id = %s AND e1.model = %s AND e2.model = e1.model AND s.version_id = %s
                   ORDER BY e1.embedding <=> e2.embedding LIMIT 3""",
                (sid, MODEL, self.corpus.version[r["period"]])).fetchall()
            row = next((x for x in rows if x[0] not in {o["sentence_id"] for o in out}), None)
            if row:
                out.append({**self._brief(self.corpus.by_id(r["period"])[row[0]]), "how": "句向量", "score": round(float(row[1]), 3)})
        return out

    @staticmethod
    def _brief(s) -> dict:
        return {"sentence_id": s.sid, "section": s.hp, "text": s.text}

    def same_name(self, r: dict) -> list[dict]:
        """本期全文里含这个指标名或归一别名的句子，有数字的在前，最多 5 句。"""
        names = [n for n in self.terms(r) if len(n) >= 2]
        it = self.eng.presence.items.get(("phrase" if r["kind"] == "gap" else "indicator", r["item_key"])) if r["item_key"] else None
        hits = []
        for s in self.corpus.sents(r["period"]):
            c = cl.canon(s.text)
            if any(n in c for n in names) or (it and it.gate.search(squeeze(s.text))):
                hits.append((not re.search(r"\d", c), len(hits), s))
        return [self._brief(s) for _d, _i, s in sorted(hits, key=lambda x: x[:2])[:SAME_NAME_MAX]]

    def history(self, r: dict) -> list[dict]:
        """到上期为止的 8 期：有没有，有的话给原文片段。"""
        out = []
        c0 = None
        if "claim" in r["methods"]:
            c0 = next((c for c in self.eng.claims.of(r["base_period"]) if c.sid in r["old_sentence_ids"] and c.literal == r["literal_old"]
                       and c.names[0] == r["metric_names"][0]), None)
        kind = "phrase" if r["kind"] == "gap" else "indicator"
        for p in self.corpus.back(r["base_period"], N_RUN):
            frag, has = "", None
            if r["item_key"] and (kind, r["item_key"]) in self.eng.presence.items:
                h = self.eng.presence.hit(kind, r["item_key"], p)
                has, frag = h.present, h.excerpt
            elif c0 is not None:
                has = self.eng.claims.has(c0, p)
                w = next((c for c in self.eng.claims.of(p) if c.m == c0.m and set(c.names) & set(c0.names)), None)
                if w:
                    frag = clause_at(self.corpus.by_id(p)[w.sid].text, w.start, w.end)
            elif r["clause"] and r["kind"] == "gap":
                norm = bare(r["clause"])
                has = self.eng.phrases.near(norm, p, PRESENT)
                if has:
                    ss, pool = self._pool(p)
                    frag = ss[process.extractOne(norm, pool, scorer=fuzz.partial_ratio)[2]].text
            elif r["kind"] in ("section", "table"):
                of = self.eng.blocks.sections if r["kind"] == "section" else self.eng.blocks.tables
                best = max(((fuzz.ratio(r["metric_names"][0], n), hp) for hp, n in of(p)), default=(0, ""))
                has, frag = best[0] >= 70, best[1].split(" > ")[-1]
            elif "group" in r["methods"] and r["metric_names"]:
                has = self.eng.metrics.has(r["metric_names"][0], r["category"] or "", p)
            out.append({"period": p, "present": has, "fragment": frag[:80]})
        return out

    def mpc_note(self, r: dict) -> dict | None:
        """同季度例会有没有近似说法（字面 ≥ 75），没有例会返回 None。"""
        if r["period"] not in self.mpc.index:
            return None
        _sid, target = self.target(r)
        ss = self.mpc.sents(r["period"])
        pool = [bare(s.text) for s in ss]
        t = bare(target)
        g = process.extractOne(t, pool, scorer=fuzz.partial_ratio, score_cutoff=PRESENT)
        if not g or len(g[0]) < len(t) * PRESENT / 100:
            return {"similar": False}
        return {"similar": True, "score": round(g[1], 1), **self._brief(ss[g[2]])}

    def of(self, r: dict) -> dict:
        sid, target = self.target(r)
        old = [self.sent(r["base_period"], s) for s in r["old_sentence_ids"][:3]]
        return {"signal_key": r["signal_key"], "kind": r["kind"], "methods": r["methods"], "period": r["period"],
                "base_period": r["base_period"], "l": r["l"], "k": r["k"], "item": r["item_key"], "metric": r["metric_names"][:3],
                "category": r["category"], "basis": r["basis_old"],
                "old": old, "old_more": max(0, len(r["old_sentence_ids"]) - 3),
                "at": {"sentence_id": sid, "start": r["char_start"], "end": r["char_end"], "text": target},
                "paired": [self.sent(r["period"], s) for s in r["new_sentence_ids"] if s in self.corpus.by_id(r["period"])],
                "near": self.near(r), "same_name": self.same_name(r), "history": self.history(r), "mpc": self.mpc_note(r),
                "flags": {k: r[k] for k in ("reworded", "seasonal", "merged_to", "in_mpc", "moved_to") if r[k]}}


class _NoChain:
    """取证据用不到句子链条，省得把全部配对读进来。"""

    def run(self, _sid):
        return 1, None

    def seen(self, _sid, _n):
        return {0}

    def seasonal(self, _sid):
        return False


def export(conn, period: str, scope: str = "broad", against: str = "prev", *, batch: int = BATCH, out: Path | None = None) -> list[Path]:
    """一期的信号连证据写成 JSONL，每 batch 条一份。"""
    if batch < 1:
        raise SystemExit("batch 必须为正整数")
    rows = fetch(conn, "period = %s AND compare_type = %s AND series = %s", (period, against, SERIES), f"signal_{scope}")
    if not rows:
        raise SystemExit(f"{period}（{against}）没有 {scope} 口径的信号：还没算就运行 python -m analysis.signals run")
    ev = Evidence(conn)
    out = Path(out or ROOT / "todo")
    out.mkdir(parents=True, exist_ok=True)
    stem = f"{SERIES}_{period}_vs_{rows[0]['base_period']}__{scope}"
    paths = []
    with TemporaryDirectory(dir=out) as tmp:
        staging = Path(tmp)
        for i in range(0, len(rows), batch):
            p = out / f"{stem}__{i // batch + 1:02d}.jsonl"
            (staging / p.name).write_text(
                "".join(json.dumps(ev.of(r), ensure_ascii=False) + "\n" for r in rows[i:i + batch]), encoding="utf-8")
            paths.append(p)
        for p in paths:
            (staging / p.name).replace(p)
        for p in set(out.glob(f"{stem}__*.jsonl")) - set(paths):
            p.unlink()
    return paths


# ---------------------------------------------------------------------------
# 判断文件：格式
# ---------------------------------------------------------------------------

@dataclass
class VerdictFile:
    path: Path
    header: dict = field(default_factory=dict)
    rows: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    checks: dict[str, tuple[str, str]] = field(default_factory=dict)      # signal_key → (pass / rejected, 说明)


def check_row(x: object) -> list[str]:
    if not isinstance(x, dict):
        return ["不是 JSON 对象"]
    out = [f"缺 {k}" for k in FIELDS if k not in x] + [f"多了 {k}" for k in x if k not in FIELDS]
    if out:
        return out
    if not isinstance(x["signal_key"], str) or not re.fullmatch(r"[0-9a-f]{20}", x["signal_key"]):
        out.append(f"signal_key 写法不对：{x['signal_key']}")
    if not isinstance(x["verdict"], str) or x["verdict"] not in VERDICTS:
        out.append(f"verdict 取值不对：{x['verdict']}")
    if not isinstance(x["aliases"], list) or any(not isinstance(a, str) or len(a.strip()) < 2 for a in x["aliases"]):
        out.append("aliases 应为字符串列表，每个不少于 2 字")
    elif x["verdict"] == "gone" and not x["aliases"]:
        out.append("判 gone 必须列出能想到的别名")
    if not isinstance(x["evidence"], list) or any(not isinstance(e, int) or isinstance(e, bool) for e in x["evidence"]):
        out.append("evidence 应为本期句编号的列表")
    elif x["verdict"] in NEED_EVIDENCE and not x["evidence"]:
        out.append(f"判 {x['verdict']} 必须给本期句编号")
    if x["importance"] not in (0, 1, 2) or isinstance(x["importance"], bool):
        out.append(f"importance 只能是 0、1、2：{x['importance']}")
    if not isinstance(x["reason"], str) or not x["reason"].strip():
        out.append("reason 不能为空")
    elif len(x["reason"]) > REASON_MAX:
        out.append(f"reason 超过 {REASON_MAX} 字")
    return out


def check_header(h: object, run: str) -> list[str]:
    if not isinstance(h, dict):
        return ["文件头不是 JSON 对象"]
    out = [f"文件头缺 {k}" for k in HEADER if k not in h] + [f"文件头多了 {k}" for k in h if k not in HEADER]
    out += [f"文件头 {k} 的类型不对" for k, t in HEADER.items() if k in h and (not isinstance(h[k], t) or h[k] == "")]
    if out:
        return out
    if h["run"] != run:
        out.append(f"文件头 run 是 {h['run']}，目录名是 {run}")
    if h["program"] != PROGRAM:
        out.append(f"信号规则版本不同：文件 {h['program']}，现在 {PROGRAM}")
    try:
        if datetime.fromisoformat(h["created"]).tzinfo is None:
            out.append("created 没有时区")
    except ValueError:
        out.append(f"created 不是 ISO 时间：{h['created']}")
    return out


def parse(path: Path, run: str) -> VerdictFile:
    f = VerdictFile(path)
    lines = path.read_text(encoding="utf-8").splitlines()
    seen: set[str] = set()
    for i, line in enumerate(lines, 1):
        try:
            x = json.loads(line)
        except ValueError:
            f.errors.append(f"第 {i} 行不是 JSON")
            if i == 1:
                return f
            continue
        if i == 1:
            f.errors += check_header(x, run)
            f.header = x if isinstance(x, dict) else {}
            continue
        errs = check_row(x)
        if not errs and x["signal_key"] in seen:
            errs = [f"{x['signal_key']} 重复"]
        if errs:
            f.errors += [f"第 {i} 行：{e}" for e in errs]
            continue
        seen.add(x["signal_key"])
        f.rows.append(x)
    if len(lines) < 2:
        f.errors.append("没有判断")
    return f


# ---------------------------------------------------------------------------
# 程序复核
# ---------------------------------------------------------------------------

def searchable(names: list[str]) -> list[str]:
    """判没了时要搜的指标名。去掉掐了尾巴的短名（“货物贸易顺差”的“货物贸易”是另一件事），有更长的名字时去掉两个字的。
    去掉修饰语的短名（“人民币住户贷款”的“住户贷款”）是同一件事，留着。"""
    full = [n for n in names if len(n) >= 2 and not re.search(r"\d{2}", n)]
    return [n for n in names if len(n) >= 2 and not any(b != n and (b.startswith(n) or (len(n) == 2 and n in b)) for b in full)]


class Checker:
    def __init__(self, conn, evidence: Evidence | None = None) -> None:
        self.ev = evidence or Evidence(conn)
        self.eng, self.corpus = self.ev.eng, self.ev.corpus

    def check(self, r: dict, x: dict) -> tuple[str, str]:
        """(pass / rejected, 说明)"""
        v = x["verdict"]
        if v == "not_comparable":
            return "pass", ""
        if v == "gone":
            why = self._found(r, x["aliases"])
            return ("rejected", why) if why else ("pass", "")
        new = self.corpus.by_id(r["period"])
        bad = [e for e in x["evidence"] if e not in new]
        if bad:
            return "rejected", f"不是本期的句子：{'、'.join(map(str, bad))}"
        test = self._no_number if v == "qualitative" else self._alike
        whys = [test(r, e) for e in x["evidence"]]
        return ("pass", "") if not all(whys) else ("rejected", whys[0])

    # ---- gone：再搜一遍 ----
    def _found(self, r: dict, aliases: list[str]) -> str:
        if r["kind"] == "flip":
            return "方向反转不能判没了"
        if r["kind"] in ("section", "table"):
            return self._found_block(r, aliases)
        if r["kind"] == "gap":
            return self._found_phrase(r, aliases)
        return self._found_metric(r, aliases)

    def _found_metric(self, r: dict, aliases: list[str]) -> str:
        period = r["period"]
        it = self.eng.presence.items.get(("indicator", r["item_key"])) if r["item_key"] else None
        if it:                                         # 核心指标用指标表的写法（带“不算分项”的限制），别名另搜
            h = self.eng.presence.hit("indicator", r["item_key"], period)
            if h.present:
                return f"本期句 {h.sids[0]} 有：{h.excerpt}"
        names = [] if it else searchable(r["metric_names"])
        names += [re.sub(r"\s+", "", a) for a in aliases]
        pats = [(n, re.compile("|".join(self._forms(re.escape(n), r["category"])))) for n in dict.fromkeys(names)]
        where = [(f"句 {s.sid} ", s.text) for s in self.corpus.sents(period)] + [("标题", t) for _hp, t in self.corpus.heads(period)]
        for at, text in where:
            for n, rx in pats:
                t = squeeze(text)
                m = rx.search(t)
                if m:
                    return f"本期{at}有“{n}”：{t[max(0, m.start() - 10):m.end() + 12]}"
                if rx.search(cl.canon(text)):
                    return f"本期{at}有“{n}”（换了写法）：{t[:60]}"
        for table in self.corpus.tables(period):
            for line in table.split("\n"):
                t = cl.canon(line)
                for n in dict.fromkeys(names):
                    if len(n) >= 3 and t.split("|")[0].startswith(n) and re.search(r"\d", t):
                        return f"本期表格里有“{n}”：{line[:60]}"
        return ""

    @staticmethod
    def _forms(name: str, category: str | None) -> list[str]:
        if category == "level":
            return core_layer.level(name)
        if category in ("flow", "flow_diff", "basis"):
            return core_layer.flow(name) + core_layer.growth(name)
        return core_layer.growth(name) + core_layer.price(name)

    def _found_phrase(self, r: dict, aliases: list[str]) -> str:
        period = r["period"]
        if r["item_key"]:
            h = self.eng.presence.hit("phrase", r["item_key"], period)
            if h.present:
                return f"本期有：{h.excerpt}"
        heads = [squeeze(t) for _hp, t in self.corpus.heads(period)]
        for a in [r["clause"] or "", *aliases]:
            n = bare(a)
            if len(n) < 2:
                continue
            for s in self.corpus.sents(period):
                if (len(n) >= 4 and n in bare(s.text)) or (len(n) >= 10 and len(bare(s.text)) >= len(n) * 0.85
                                                          and fuzz.partial_ratio(n, bare(s.text)) >= GONE):
                    return f"本期句 {s.sid} 有“{a}”：{s.text[:50]}"
            head = next((h for h in heads if len(n) >= 4 and n in bare(h)), None)
            if head:
                return f"本期标题有“{a}”：{head}"
        return ""

    def _found_block(self, r: dict, aliases: list[str]) -> str:
        of = self.eng.blocks.sections if r["kind"] == "section" else self.eng.blocks.tables
        for a in [r["metric_names"][0], *aliases]:
            n = title(a)
            for hp, t in of(r["period"]):
                if fuzz.ratio(n, t) >= 75 or (len(n) >= 4 and n in t):
                    return f"本期有“{hp.split(' > ')[-1]}”"
        return ""

    # ---- 挪了、改名、换基准、并入：给的句子对不对 ----
    def _alike(self, r: dict, sid: int) -> str:
        s = self.corpus.by_id(r["period"])[sid]
        if r["kind"] == "silent":
            cats = {c.m for c in self.eng.claims.of(r["period"]) if c.sid == sid} | {v.cat for v in self.eng.metrics.at(r["period"], sid)}
            want = {"growth": {"growth"}, "flow": {"flow", "flow_diff", "basis"}, "flow_diff": {"flow", "flow_diff", "basis"},
                    "basis": {"flow", "flow_diff", "basis", "growth"}, "delta": {"delta"}, "level": {"level"}, "share": {"share"}}
            if cats & want.get(r["category"] or "", {"growth", "flow", "level", "delta", "basis"}):
                return ""
        _sid, target = self.ev.target(r)
        n = bare(target)
        best = max([fuzz.ratio(n, c.norm) for c in split_clauses(s.text, formula=True)] + [fuzz.ratio(n, bare(s.text))]
                   + ([fuzz.partial_ratio(n, bare(s.text))] if len(bare(s.text)) >= len(n) else []), default=0)
        return "" if best >= REWORDED else f"句 {sid} 没有同类数值，也没有近似分句（最高 {best:.0f}）"

    def _no_number(self, r: dict, sid: int) -> str:
        vals = [v for v in self.eng.metrics.at(r["period"], sid) if v.cat]
        return f"句 {sid} 有数值 {vals[0].literal}{vals[0].unit}" if vals else ""


def read_run(conn, run_dir: Path) -> list[VerdictFile]:
    """一个 run 的全部判断文件：格式、信号是否存在、程序复核。"""
    run_dir = Path(run_dir)
    paths = sorted((run_dir / "verdicts").glob("*.jsonl"))
    if not paths:
        raise SystemExit(f"{run_dir}/verdicts 下没有 .jsonl 文件")
    files = [parse(p, run_dir.resolve().name) for p in paths]
    checker = None
    for f in files:
        if f.errors:
            continue
        h = f.header
        rows = {r["signal_key"]: r for r in fetch(
            conn, "period = %s AND base_period = %s AND compare_type = %s AND series = %s",
            (h["period"], h["base_period"], h["against"], h["series"]))}
        f.errors += [f"信号不存在：{x['signal_key']}" for x in f.rows if x["signal_key"] not in rows]
        if f.errors:
            continue
        checker = checker or Checker(conn)
        f.checks = {x["signal_key"]: checker.check(rows[x["signal_key"]], x) for x in f.rows}
    return files


def report(files: list[VerdictFile]) -> list[str]:
    out = []
    for f in files:
        bad = [(k, d) for k, (s, d) in f.checks.items() if s == "rejected"]
        out.append(f"{f.path.name}：{len(f.rows)} 条" + (f"，格式错 {len(f.errors)} 处，整份跳过" if f.errors else f"，驳回 {len(bad)} 条"))
        out += [f"    {e}" for e in f.errors[:5]]
        out += [f"  驳回 {k}（{next(x['verdict'] for x in f.rows if x['signal_key'] == k)}）：{d}" for k, d in bad]
    return out


# ---------------------------------------------------------------------------
# 入库（用户运行）
# ---------------------------------------------------------------------------

def ingest(conn, run_dir: Path) -> dict:
    """写 signal_verdict。格式错的文件整份跳过；被驳回的照记 rejected，不进确认档；已判过的信号跳过，可以重复运行。"""
    from psycopg.types.json import Jsonb
    files = read_run(conn, run_dir)
    run = Path(run_dir).resolve().name
    good = [f for f in files if not f.errors]
    out = {"files": len(files), "skipped": len(files) - len(good), "written": 0, "existing": 0, "rejected": 0, "run_id": None}
    if not good:
        return out
    who = {f.header["annotator"] for f in good}
    if len(who) > 1:
        raise SystemExit(f"同一个 run 里的模型不一致：{'、'.join(sorted(who))}")
    with conn.transaction():
        found = conn.execute("SELECT run_id, annotator FROM annotation_run WHERE task = %s AND params->>'run' = %s", (TASK, run)).fetchone()
        if found and found[1] not in who:
            raise SystemExit(f"run {run} 已经入过库，模型是 {found[1]}：换一个 run 名称")
        out["run_id"] = found[0] if found else conn.execute(
            "INSERT INTO annotation_run (task, annotator, params) VALUES (%s, %s, %s) RETURNING run_id",
            (TASK, next(iter(who)), Jsonb({"run": run, "program": PROGRAM}))).fetchone()[0]
        for f in good:
            at = datetime.fromisoformat(f.header["created"])
            for x in f.rows:
                st, why = f.checks[x["signal_key"]]
                n = conn.execute(
                    """INSERT INTO signal_verdict (run_id, signal_key, verdict, aliases, evidence_ids, importance, reason,
                                                   check_status, check_detail, created_at)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                    (out["run_id"], x["signal_key"], x["verdict"], x["aliases"], x["evidence"], x["importance"], x["reason"], st, why, at)
                ).rowcount
                out["written"] += n
                out["existing"] += 1 - n
                out["rejected"] += n and st == "rejected"
    return out


def main(argv: list[str] | None = None) -> int:
    import psycopg

    from analysis.db import reader
    ap = argparse.ArgumentParser(description="宽口径信号的筛选工具")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("export", help="导出证据（只读）")
    p.add_argument("--period", required=True)
    p.add_argument("--scope", default="broad", choices=SCOPES)
    p.add_argument("--against", default="prev", choices=("prev", "yoy"))
    p.add_argument("--batch", type=int, default=BATCH)
    for name, text in (("check", "程序复核（只读）"), ("ingest", "写库，用户运行")):
        q = sub.add_parser(name, help=text)
        q.add_argument("run_dir", type=Path)
    args = ap.parse_args(argv)
    if args.cmd == "export":
        with reader() as conn:
            paths = export(conn, args.period, args.scope, args.against, batch=args.batch)
        lines = [x for p in paths for x in p.read_text(encoding="utf-8").splitlines()]
        print(f"{args.period}：{len(lines)} 条，{len(paths)} 份，平均每条 {sum(map(len, lines)) // len(lines)} 字，写到 {paths[0].parent}")
        return 0
    if args.cmd == "check":
        with reader() as conn:
            files = read_run(conn, args.run_dir)
        print("\n".join(report(files)))
        return 1 if any(f.errors or any(s == "rejected" for s, _d in f.checks.values()) for f in files) else 0
    with psycopg.connect(dbname=os.environ.get("PGDATABASE", "policydb")) as conn:
        out = ingest(conn, args.run_dir)
    print(f"run_id {out['run_id']}：写入 {out['written']} 条（驳回 {out['rejected']}），已判过跳过 {out['existing']} 条，"
          f"格式错跳过 {out['skipped']} 份文件")
    return 0 if out["run_id"] else 1


if __name__ == "__main__":
    sys.exit(main())
