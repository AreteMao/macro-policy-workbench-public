"""改写标签：把 Agent 批量判断的标签文件校验后入库（rewrite_label），以及读标签（视图 sentence_change_labeled）。

标签文件在 annotations/rewrite_class/<run>/labels/*.jsonl：第一行文件头，之后每行一组（格式见 rag/README.md“改写标签”）。
入库由用户自己跑，Agent 和查询服务只读：

  .venv/bin/python -m analysis.rewrite_labels ingest annotations/rewrite_class/<run> --dry-run   # 只校验、只统计，只读连接
  .venv/bin/python -m analysis.rewrite_labels ingest annotations/rewrite_class/<run>             # 校验后写入

先执行一次 migrations/012_rewrite_label.sql。逐个文件校验，有错的文件整份跳过，没错的写入；可以重复运行，同一个 run 名称
沿用同一条 annotation_run，已经写过的句对跳过，所以跑了一半就可以先入库一次。每组的标签展开到组内每一行待分类改写，
组内的数据更新、原样行不写。组按这组对比现在的配对现算（rewrite_hints.components），对齐重算过、对不上的报“组不存在”。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from analysis.rewrite_hints import GUIDE, components, group_key

TASK, ALIGNER = "rewrite_class", "align_v6"
LABELS = {"substantive": "实质", "replaced": "换了一件事", "uncertain": "不确定", "rewording": "措辞", "structural": "结构"}
SENTENCE_TYPES = ("政策表述", "已做事项", "形势判断", "数据叙述")
ASPECTS = ("立场", "目标", "力度", "工具措施", "对象范围", "条件时机", "形势判断", "数据口径")
DIRECTIONS = ("偏松", "偏紧", "中性", "看不出", "转好", "转差", "不变")
CONFIDENCE = ("high", "low")
AGAINST = ("prev", "yoy")
HEADER = {"annotator": str, "series": str, "period": str, "base_period": str, "against": str, "comparison_id": int,
          "aligner": str, "guide": str, "run": str, "batch": str, "created": str}
FIELDS = ("group", "sentence_type", "label", "where", "direction", "flip", "basis", "confidence")
BASIS_MAX = 30
SHOW_ERRORS = 3                 # 每个出错的文件列前几条错误

_PERIOD = re.compile(r"\d{4}(?:Q[1-4]|M\d{2})")
_GROUP = re.compile(r"\d+(?:\+\d+)*>\d+(?:\+\d+)*")
_FLIP = re.compile(r"[^，,→\n]+[，,]\s*[^，,→\n]+\s*→\s*[^，,→\n]+")


# ---------------------------------------------------------------------------
# 校验：一份文件
# ---------------------------------------------------------------------------

@dataclass
class LabelFile:
    path: Path
    header: dict = field(default_factory=dict)
    labels: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    pairs: dict[str, list[tuple]] = field(default_factory=dict)     # 组 → 组内待分类改写的行 [(change_id, 旧句, 新句)]
    others: int = 0                                                 # 各组里的数据更新、原样行（不写）

    @property
    def rows(self) -> int:
        return sum(len(v) for v in self.pairs.values())


def guide_sha() -> str:
    return hashlib.sha256(GUIDE.read_bytes()).hexdigest()


def check_header(h: object, *, run: str, sha: str) -> list[str]:
    if not isinstance(h, dict):
        return ["文件头不是 JSON 对象"]
    out = [f"文件头缺 {k}" for k in HEADER if k not in h]
    out += [f"文件头多了 {k}" for k in h if k not in HEADER]
    out += [f"文件头 {k} 的类型不对" for k, t in HEADER.items()
            if k in h and (not isinstance(h[k], t) or isinstance(h[k], bool) or h[k] == "")]
    if out:
        return out
    if h["run"] != run:
        out.append(f"文件头 run 是 {h['run']}，目录名是 {run}")
    if h["against"] not in AGAINST:
        out.append(f"against 只能是 {'、'.join(AGAINST)}：{h['against']}")
    if h["aligner"] != ALIGNER:
        out.append(f"aligner 不是 {ALIGNER}：{h['aligner']}")
    out += [f"{k} 的写法不对：{h[k]}" for k in ("period", "base_period") if not _PERIOD.fullmatch(h[k])]
    if len(h["guide"]) != 8 or not sha.startswith(h["guide"]):
        out.append(f"手册指纹不一致：文件 {h['guide']}，现在的手册 {sha[:8]}")
    try:
        if datetime.fromisoformat(h["created"]).tzinfo is None:
            out.append(f"created 没有时区：{h['created']}")
    except ValueError:
        out.append(f"created 不是 ISO 时间：{h['created']}")
    return out


def check_label(x: object) -> list[str]:
    """一组标签的错误。"""
    if not isinstance(x, dict):
        return ["不是 JSON 对象"]
    out = [f"缺 {k}" for k in FIELDS if k not in x] + [f"多了 {k}" for k in x if k not in FIELDS]
    if out:
        return out
    if not isinstance(x["group"], str) or not _GROUP.fullmatch(x["group"]):
        out.append(f"group 写法不对：{x['group']}")
    label = x["label"]
    label_name = LABELS.get(label, label) if isinstance(label, str) else label
    for k, allowed in (("sentence_type", SENTENCE_TYPES), ("label", tuple(LABELS)), ("confidence", CONFIDENCE)):
        if x[k] not in allowed:
            out.append(f"{k} 取值不对：{x[k]}")
    where = x["where"]
    if not isinstance(where, list) or any(w not in ASPECTS for w in where) or len(set(map(str, where))) != len(where):
        out.append(f"where 取值不对：{where}")
    elif x["label"] == "substantive":
        if not where:
            out.append("实质改写的 where 至少一项")
    elif where:
        out.append(f"{label_name} 的 where 应为空列表")
    if x["label"] == "substantive":
        if x["direction"] not in DIRECTIONS:
            out.append(f"实质改写的 direction 取值不对：{x['direction']}")
    elif x["direction"] is not None:
        out.append(f"{label_name} 的 direction 应为 null")
    if x["flip"] is not None and not (isinstance(x["flip"], str) and _FLIP.fullmatch(x["flip"])):
        out.append(f"flip 应写成“指标，旧方向 → 新方向”：{x['flip']}")
    if not isinstance(x["basis"], str) or not x["basis"].strip():
        out.append("basis 不能为空")
    elif len(x["basis"]) > BASIS_MAX:
        out.append(f"basis 超过 {BASIS_MAX} 字（{len(x['basis'])} 字）")
    return out


def parse(path: Path, *, run: str, sha: str) -> LabelFile:
    """读一份标签文件，校验格式（不查库）。"""
    f = LabelFile(path)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as e:
        f.errors.append(f"读不了：{e}")
        return f
    if not lines:
        f.errors.append("空文件")
        return f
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
            errs = check_header(x, run=run, sha=sha)
            f.errors += errs
            if isinstance(x, dict):
                f.header = x
            continue
        errs = check_label(x)
        if not errs and x["group"] in seen:
            errs = [f"同一文件里组 {x['group']} 重复"]
        if errs:
            f.errors += [f"第 {i} 行：{e}" for e in errs]
            continue
        seen.add(x["group"])
        f.labels.append(x)
    if len(lines) == 1:
        f.errors.append("只有文件头，没有标签")
    return f


# ---------------------------------------------------------------------------
# 校验：组在现在的对比里存在
# ---------------------------------------------------------------------------

def find_comparison(conn, h: dict) -> int | None:
    row = conn.execute(
        """SELECT c.comparison_id FROM comparison c
           JOIN document n ON n.canonical_version_id = c.new_version_id
           JOIN document o ON o.canonical_version_id = c.base_version_id
           JOIN doc_series ds ON ds.series_id = n.series_id
           WHERE ds.code = %s AND n.period_label = %s AND o.period_label = %s AND c.compare_type = %s AND c.aligner = %s
           ORDER BY c.created_at DESC, c.comparison_id DESC LIMIT 1""",
        (h["series"], h["period"], h["base_period"], h["against"], ALIGNER)).fetchone()
    return row[0] if row else None


def groups_of(conn, cid: int) -> dict[str, tuple[list[tuple], int]]:
    """组编号 → (组内待分类改写的行 [(change_id, 旧句, 新句)], 组内其余行数)。组按全部配对行求连通分量；
    全是数据更新、原样的组不算。"""
    rows = [{"change_id": i, "old": o, "new": n, "content": c} for i, o, n, c in conn.execute(
        """SELECT change_id, old_sentence_id, new_sentence_id, content FROM sentence_change
           WHERE comparison_id = %s AND match = 'paired' ORDER BY change_id""", (cid,)).fetchall()]
    out = {}
    for comp in components(rows):
        todo = [(r["change_id"], r["old"], r["new"]) for r in comp if r["content"] is None]
        if todo:
            out[group_key(comp)] = (todo, len(comp) - len(todo))
    return out


class Checker:
    """查库的校验：对比、组都要存在。同一组对比只查一次。"""

    def __init__(self, conn) -> None:
        self.conn = conn
        self._cid: dict[tuple, int | None] = {}
        self._groups: dict[int, dict[str, tuple[list[tuple], int]]] = {}

    def check(self, f: LabelFile) -> None:
        h = f.header
        key = tuple(h[k] for k in ("series", "period", "base_period", "against"))
        if key not in self._cid:
            self._cid[key] = find_comparison(self.conn, h)
        cid = self._cid[key]
        if cid is None:
            f.errors.append(f"库里没有 {h['series']} {h['period']} 对 {h['base_period']}（{h['against']}）的 {ALIGNER} 对比")
            return
        if cid != h["comparison_id"]:
            f.notes.append(f"对比重算过：文件写 comparison {h['comparison_id']}，现在是 {cid}，按现在的核对")
        if cid not in self._groups:
            self._groups[cid] = groups_of(self.conn, cid)
        for x in f.labels:
            got = self._groups[cid].get(x["group"])
            if got is None:
                f.errors.append(f"组不存在：{x['group']}")
            else:
                f.pairs[x["group"]] = got[0]
                f.others += got[1]


def read_run(conn, run_dir: Path) -> list[LabelFile]:
    """一个 run 目录下的全部标签文件，格式和组都校验过。"""
    run_dir = Path(run_dir)
    paths = sorted((run_dir / "labels").glob("*.jsonl"))
    if not paths:
        raise SystemExit(f"{run_dir}/labels 下没有 .jsonl 文件")
    run, sha, checker = run_dir.resolve().name, guide_sha(), Checker(conn)
    files = [parse(p, run=run, sha=sha) for p in paths]
    for f in files:
        if f.header and not any(e.startswith("文件头") or e.startswith("第 1 行") for e in f.errors):
            if all(k in f.header for k in HEADER):
                checker.check(f)
    owners = Counter(f.header["annotator"] for f in files if not f.errors)
    if len(owners) > 1:
        main = owners.most_common(1)[0][0]
        for f in files:
            if not f.errors and f.header["annotator"] != main:
                f.errors.append(f"同一个 run 里的模型不一致：{f.header['annotator']}，其余是 {main}")
    return files


# ---------------------------------------------------------------------------
# 入库
# ---------------------------------------------------------------------------

@dataclass
class Report:
    run: str
    annotator: str | None = None
    run_id: int | None = None
    files: list[LabelFile] = field(default_factory=list)
    groups: int = 0                # 合法文件里的组
    rows: int = 0                  # 展开后的句对
    written_groups: int = 0
    written: int = 0               # 新写入的句对
    existing: int = 0              # 这个 run 已经写过、跳过的句对
    other_rows: int = 0            # 组内的数据更新、原样行（不写）
    dry_run: bool = False

    @property
    def bad(self) -> list[LabelFile]:
        return [f for f in self.files if f.errors]

    @property
    def good(self) -> list[LabelFile]:
        return [f for f in self.files if not f.errors]

    def lines(self) -> list[str]:
        out = [f"run {self.run}（模型 {self.annotator or '—'}）：标签文件 {len(self.files)} 份，合法 {len(self.good)} 份，"
               f"出错跳过 {len(self.bad)} 份"]
        for f in self.bad:
            out.append(f"  跳过 {f.path.name}：{len(f.errors)} 处错误")
            out += [f"    {e}" for e in f.errors[:SHOW_ERRORS]]
            if len(f.errors) > SHOW_ERRORS:
                out.append(f"    ……其余 {len(f.errors) - SHOW_ERRORS} 处")
        notes = Counter(n for f in self.good for n in f.notes)
        out += [f"  注意：{n}（{k} 份）" for n, k in notes.items()]
        c = Counter(x["label"] for f in self.good for x in f.labels)
        out.append("  " + "，".join(f"{zh} {c[k]} 组" for k, zh in LABELS.items()) + f"；组内不写的数据更新、原样行 {self.other_rows}")
        if self.dry_run:
            have = f"，其中已写过 {self.existing} 行" if self.run_id else ""
            out.append(f"只校验，没有写入：合法文件共 {self.groups} 组 {self.rows} 行{have}")
        else:
            out.append(f"run_id {self.run_id}：写入 {self.written_groups} 组 {self.written} 行，已写过跳过 {self.existing} 行，"
                       f"出错跳过 {len(self.bad)} 份文件")
        return out


def _find_run(conn, run: str) -> tuple | None:
    return conn.execute("SELECT run_id, annotator, prompt_sha256, params FROM annotation_run "
                        "WHERE task = %s AND params->>'run' = %s ORDER BY run_id LIMIT 1", (TASK, run)).fetchone()


def has_table(conn, name: str = "rewrite_label") -> bool:
    return conn.execute("SELECT to_regclass(%s)", (name,)).fetchone()[0] is not None


def ingest(conn, run_dir: Path, *, dry_run: bool = False) -> Report:
    """校验并写入一个 run 目录。每份文件一个事务（外层已有事务时是保存点）；dry_run 只校验、只统计。"""
    from psycopg.types.json import Jsonb
    run_dir = Path(run_dir)
    run = run_dir.resolve().name
    ready = has_table(conn)
    if not ready and not dry_run:
        raise SystemExit("库里没有 rewrite_label：先执行 psql -d policydb -f migrations/012_rewrite_label.sql")
    rep = Report(run, files=read_run(conn, run_dir), dry_run=dry_run)
    if rep.good:
        rep.annotator = rep.good[0].header["annotator"]
    rep.groups = sum(len(f.labels) for f in rep.good)
    rep.rows = sum(f.rows for f in rep.good)
    rep.other_rows = sum(f.others for f in rep.good)
    found = _find_run(conn, run)
    if found:
        rep.run_id = found[0]
        if rep.good and found[1] != rep.annotator:
            raise SystemExit(f"run {run} 已经入过库（run_id {found[0]}），模型是 {found[1]}，这次是 {rep.annotator}：换一个 run 名称")
        if rep.good and (found[2] or "").strip() != guide_sha():
            raise SystemExit(f"run {run} 已经入过库（run_id {found[0]}），手册指纹不同：换一个 run 名称")
    if dry_run:
        if found and ready:
            done = {tuple(r) for r in conn.execute(
                "SELECT old_sentence_id, new_sentence_id FROM rewrite_label WHERE run_id = %s", (found[0],)).fetchall()}
            rep.existing = sum((o, n) in done for f in rep.good for rows in f.pairs.values() for _c, o, n in rows)
        return rep
    if not rep.good:
        return rep
    with conn.transaction():
        if not found:
            rep.run_id = conn.execute(
                "INSERT INTO annotation_run (task, annotator, prompt_sha256, params) VALUES (%s, %s, %s, %s) RETURNING run_id",
                (TASK, rep.annotator, guide_sha(), Jsonb({"run": run, "source": _source(run_dir), "files": 0}))).fetchone()[0]
        names = set((found[3] if found else {}).get("file_names", []))
        for f in rep.good:
            with conn.transaction():
                at = datetime.fromisoformat(f.header["created"])
                for x in f.labels:
                    out = {k: x[k] for k in FIELDS if k not in ("group", "label")}
                    wrote = 0
                    for change_id, old, new in f.pairs[x["group"]]:
                        wrote += conn.execute(
                            """INSERT INTO rewrite_label (run_id, old_sentence_id, new_sentence_id, change_id, compare_type,
                                                          group_key, label, output, created_at)
                               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                            (rep.run_id, old, new, change_id, f.header["against"], x["group"], x["label"], Jsonb(out), at)
                        ).rowcount
                    rep.written += wrote
                    rep.written_groups += wrote > 0
                    rep.existing += len(f.pairs[x["group"]]) - wrote
            names.add(f.path.name)
        conn.execute("UPDATE annotation_run SET params = params || %s WHERE run_id = %s",
                     (Jsonb({"files": len(names), "file_names": sorted(names)}), rep.run_id))
    return rep


def _source(run_dir: Path) -> str:
    from analysis.rewrite_hints import REPO
    try:
        return str(run_dir.resolve().relative_to(REPO))
    except ValueError:
        return str(run_dir.resolve())


# ---------------------------------------------------------------------------
# 读标签
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Label:
    label: str
    output: dict
    run: int
    annotator: str
    runs: int = 1                  # 判过几次
    disagree: bool = False         # 几次判的 label 不一致

    @property
    def zh(self) -> str:
        return LABELS[self.label]

    @property
    def where(self) -> list[str]:
        return list(self.output.get("where") or [])

    @property
    def direction(self) -> str | None:
        return self.output.get("direction")

    @property
    def flip(self) -> str | None:
        return self.output.get("flip")

    @property
    def basis(self) -> str:
        return self.output.get("basis") or ""

    @property
    def source(self) -> str:
        return f"模型 {self.annotator}，run {self.run}"

    @property
    def verdict(self) -> str:
        """实质·目标、力度，偏松 / 换了一件事 / ……"""
        if self.label != "substantive":
            return self.zh
        return f"{self.zh}·{'、'.join(self.where)}" + (f"，{self.direction}" if self.direction else "")

    def line(self) -> str:
        """对照稿里的一行：已判：实质·目标，看不出（模型 X，run N）。"""
        out = f"已判：{self.verdict}（{self.source}）"
        if self.flip:
            out += f"；反转：{self.flip}"
        if self.basis:
            out += f"；依据：{self.basis}"
        if self.disagree:
            out += f"；判过 {self.runs} 次，判法不一致"
        return out


def comparison_labels(conn, cid: int) -> dict[tuple[int, int], Label]:
    """(旧句, 新句) → 标签，只含这组对比里有标签的待分类改写，读视图 sentence_change_labeled。
    还没执行 migrations/012 的库没有视图，返回空。"""
    if not has_table(conn, "sentence_change_labeled"):
        return {}
    return {(o, n): Label(lb, out or {}, run, who, runs, dis) for o, n, lb, out, run, who, runs, dis in conn.execute(
        """SELECT old_sentence_id, new_sentence_id, label, label_output, label_run, label_annotator, label_runs, label_disagree
           FROM sentence_change_labeled
           WHERE comparison_id = %s AND match = 'paired' AND content IS NULL AND label IS NOT NULL""", (cid,)).fetchall()}


def group_label(rows, labels: dict[tuple[int, int], Label]) -> Label | None:
    """一组（Redline 的 Row，或有 old、new、content 的对象）的标签：组内每一行待分类改写都有标签、判法相同才算已判。"""
    todo = [r for r in rows if r.content is None]
    got = [labels.get((r.old, r.new)) for r in todo]
    if not todo or any(x is None for x in got) or len({(x.label, x.run) for x in got}) != 1:
        return None
    return got[0]


def labels_from_files(conn, run_dir: Path, *, run_id: int = 0) -> dict[tuple[int, int], Label]:
    """不入库，直接从标签文件读出 (旧句, 新句) → 标签（预览、测试用）。"""
    out = {}
    for f in read_run(conn, run_dir):
        if f.errors:
            continue
        for x in f.labels:
            for _c, o, n in f.pairs[x["group"]]:
                out[(o, n)] = Label(x["label"], {k: x[k] for k in FIELDS if k not in ("group", "label")}, run_id,
                                    f.header["annotator"])
    return out


# ---------------------------------------------------------------------------
# 命令行
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    import psycopg
    ap = argparse.ArgumentParser(description="改写标签入库（校验标签文件 → rewrite_label）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("ingest", help="校验并写入一个 run 目录")
    p.add_argument("run_dir", type=Path, help="annotations/rewrite_class/<run>")
    p.add_argument("--dry-run", action="store_true", help="只校验、只统计，不写（用只读账号连接）")
    args = ap.parse_args(argv)
    if not (args.run_dir / "labels").is_dir():
        raise SystemExit(f"没有 {args.run_dir}/labels")
    if args.dry_run:
        from analysis.db import reader
        with reader() as conn:
            rep = ingest(conn, args.run_dir, dry_run=True)
    else:
        with psycopg.connect(dbname=os.environ.get("PGDATABASE", "policydb")) as conn:
            rep = ingest(conn, args.run_dir)
    print("\n".join(rep.lines()))
    return 0 if rep.good else 1


if __name__ == "__main__":
    sys.exit(main())
