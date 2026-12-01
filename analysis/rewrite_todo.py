"""Export, batch, validate, and sample pending align_v6 rewrites without writing to the database.

Run with .venv/bin/python -m analysis.rewrite_todo. Use `batches RUN --period 2026Q3`
to find pending work and `batch STEM` to print one isolated batch's input.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from psycopg import Error as DatabaseError

from analysis import rewrite_hints
from analysis.align import char_diff
from analysis.show import render
from rag.docfiles import HEAVY, PAIR_DOUBT
from rag.tools import connect

ROOT = rewrite_hints.REPO / "annotations" / "rewrite_class"
SERIES, AGAINST, ALIGNER = "pbc_mpr", "prev", "align_v6"
FIRST_PERIOD, LAST_PERIOD = date(2011, 1, 1), date(2026, 7, 1)
MAX_BATCH = 50
PERIOD = r"\d{4}Q[1-4]"
COMPARISON_STEM = rf"{SERIES}_(?P<period>{PERIOD})_vs_(?P<base_period>{PERIOD})"
BATCH_STEM = re.compile(rf"(?P<comparison>{COMPARISON_STEM})__(?P<part>\d+)_(?P<block>\d+)")
SAFE_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]*")
SENTENCE_TYPES = ("政策表述", "已做事项", "形势判断", "数据叙述")
LABEL_NAMES = {"substantive": "实质", "replaced": "换了一件事", "uncertain": "不确定",
               "rewording": "措辞", "structural": "结构"}
SAMPLE_COUNTS = {"substantive": 12, "replaced": 6, "uncertain": 6, "rewording": 3, "structural": 3}
ASPECTS = ("立场", "目标", "力度", "工具措施", "对象范围", "条件时机", "形势判断", "数据口径")
DIRECTIONS = ("偏松", "偏紧", "中性", "看不出", "转好", "转差", "不变")
FLIP_FORMAT = re.compile(r"([^，,→\n]+)[，,]\s*([^，,→\n]+)\s*→\s*([^，,→\n]+)")
HEADER_KEYS = ("annotator", "series", "period", "base_period", "against", "comparison_id",
               "aligner", "guide", "run", "batch", "created")
LABEL_KEYS = ("group", "sentence_type", "label", "where", "direction", "flip", "basis", "confidence")
APP_CODEX = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex")
MODEL_RULES = """按完整手册逐组独立判断，按输入顺序各输出一条标签。hints 只作提示。
group 照抄，不漏组，不重复。依据用简短原文片段或具体判断理由，最长 30 字。
实质改写至少填一个 where，并填 direction，其余标签填 where=[]、direction=null。
同一指标的真实反转用 flip='指标，旧方向 → 新方向'，where 含数据口径或形势判断。
多项反转时在 flip 记一项，其余可记在 basis；没有反转填 null。
需要上下文时可用已配置的只读 policy read 查询前后句。只输出符合所给 JSON Schema 的标签对象。
"""


@dataclass(frozen=True)
class Comparison:
    comparison_id: int
    period: str
    base_period: str
    new_version: int
    old_version: int

    @property
    def stem(self) -> str:
        return f"{SERIES}_{self.period}_vs_{self.base_period}"


@dataclass(frozen=True)
class Sentence:
    ordinal: int
    block: int
    section: str
    text: str


def guide_fingerprint() -> str:
    return hashlib.sha256(rewrite_hints.GUIDE.read_bytes()).hexdigest()[:8]


def json_line(record: dict) -> str:
    return json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(text)
            handle.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def read_todo(path: Path) -> list[dict]:
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle]


def comparisons(conn) -> list[Comparison]:
    rows = conn.execute(
        """SELECT DISTINCT ON (n.period_start) c.comparison_id, n.period_label, o.period_label,
                  c.new_version_id, c.base_version_id
           FROM comparison c
           JOIN document n ON n.canonical_version_id = c.new_version_id
           JOIN document o ON o.canonical_version_id = c.base_version_id AND o.series_id = n.series_id
           JOIN doc_series ds ON ds.series_id = n.series_id
           WHERE ds.code = %s AND c.aligner = %s AND c.compare_type = %s
             AND n.period_start BETWEEN %s AND %s
           ORDER BY n.period_start DESC, c.created_at DESC, c.comparison_id DESC""",
        (SERIES, ALIGNER, AGAINST, FIRST_PERIOD, LAST_PERIOD),
    ).fetchall()
    return [Comparison(*row) for row in rows]


def comparison_records(conn, comparison: Comparison) -> list[dict]:
    changes = conn.execute(
        """SELECT match, old_sentence_id, new_sentence_id, content, link, score
           FROM sentence_change WHERE comparison_id = %s ORDER BY change_id""",
        (comparison.comparison_id,),
    ).fetchall()
    sentences = conn.execute(
        """SELECT s.sentence_id, s.ordinal, s.block_id, coalesce(b.heading_path, ''), s.text
           FROM sentence s JOIN block b ON b.block_id = s.block_id
           WHERE s.version_id = ANY(%s)""",
        ([comparison.new_version, comparison.old_version],),
    ).fetchall()
    return build_records(comparison.comparison_id, changes, {row[0]: Sentence(*row[1:]) for row in sentences},
                         rewrite_hints.comparison_hints(conn, comparison.comparison_id))


def build_records(cid: int, changes: list[tuple], sentences: dict[int, Sentence], hints: dict) -> list[dict]:
    paired = []
    added, deleted = defaultdict(list), defaultdict(list)
    for match, old, new, content, link, score in changes:
        if match == "paired":
            paired.append({"old": old, "new": new, "content": content, "link": link, "score": score})
        elif match == "added":
            added[sentences[new].block].append(new)
        elif match == "deleted":
            deleted[sentences[old].block].append(old)

    def ordered(ids):
        return sorted(set(ids), key=lambda sid: (sentences[sid].ordinal, sid))

    def marked(ids):
        return "".join(f"〔{sid}〕{sentences[sid].text}" for sid in ids)

    def context_ids(index, ids):
        return ordered(near for sid in ids for near in index.get(sentences[sid].block, ()))[:3]

    ordered_groups = []
    for members in rewrite_hints.components(paired):
        if not any(row["content"] is None for row in members):
            continue
        olds = ordered(row["old"] for row in members)
        news = ordered(row["new"] for row in members)
        old_text, new_text = ("".join(sentences[sid].text for sid in side) for side in (olds, news))
        ops = char_diff(old_text, new_text)
        shared = sum(len(op["text"]) for op in ops if op["op"] == "eq")
        section = sentences[news[0]].section
        key = rewrite_hints.group_key(members)
        exemplar = next(row for row in members if row["content"] is None)
        entry = {
            "group": key, "comparison_id": cid, "part": section.split(" > ", 1)[0], "section": section,
            "rows": members, "old_text": marked(olds), "new_text": marked(news),
            "diff": render(ops, False) if shared >= HEAVY * max(len(old_text), len(new_text), 1) else None,
            "hints": hints[(exemplar["old"], exemplar["new"])]["hints"],
            "doubt": any(row["score"] is not None and row["score"] < PAIR_DOUBT for row in members),
            "context": {"added": [marked([sid]) for sid in context_ids(added, news)],
                        "deleted": [marked([sid]) for sid in context_ids(deleted, olds)]},
        }
        ordered_groups.append((sentences[news[0]].ordinal, news[0], key, entry))
    return [entry for _, _, _, entry in sorted(ordered_groups)]


def write_todo(directory: Path, comparison: Comparison, records: list[dict]) -> dict:
    path = directory / f"{comparison.stem}.jsonl"
    write_text(path, "".join(map(json_line, records)))
    row_counts = Counter(row["content"] for record in records for row in record["rows"])
    return {"file": path.name, "comparison_id": comparison.comparison_id,
            "period": comparison.period, "base_period": comparison.base_period,
            "groups": len(records), "rows": row_counts[None], "paired_rows": row_counts.total(),
            "parts": dict(Counter(record["part"] for record in records))}


def export(directory: Path) -> list[dict]:
    with connect() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        records = [(comparison, comparison_records(conn, comparison)) for comparison in comparisons(conn)]
    if not records:
        raise ValueError("库里没有指定范围的 align_v6 相邻期对比")
    manifest = [write_todo(directory, comparison, items) for comparison, items in records]
    write_text(directory / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    return manifest


def batch_records(records: list[dict]) -> dict[tuple[int, int], list[dict]]:
    parts = defaultdict(list)
    for record in records:
        parts[record["part"]].append(record)
    return {(part, block): group[start:start + MAX_BATCH]
            for part, group in enumerate(parts.values(), 1)
            for block, start in enumerate(range(0, len(group), MAX_BATCH), 1)}


def get_batch(directory: Path, stem: str) -> tuple[re.Match, list[dict]]:
    match = BATCH_STEM.fullmatch(stem)
    if not match:
        raise ValueError(f"批次文件名格式错误：{stem}")
    path = directory / f"{match['comparison']}.jsonl"
    batches = batch_records(read_todo(path))
    batch = batches.get((int(match["part"]), int(match["block"])))
    if batch is None:
        raise ValueError(f"清单中没有批次 {stem}")
    return match, batch


def nonempty(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def timestamp(value) -> bool:
    if not isinstance(value, str) or not re.match(r"^\d{4}-\d{2}-\d{2}T", value):
        return False
    try:
        return datetime.fromisoformat(value).utcoffset() is not None
    except ValueError:
        return False


def header_errors(head: dict, run: str, match: re.Match, batch: list[dict], guide: str) -> list[str]:
    wanted = {"series": SERIES, "period": match["period"], "base_period": match["base_period"],
              "against": AGAINST, "comparison_id": batch[0]["comparison_id"], "aligner": ALIGNER,
              "guide": guide, "run": run, "batch": f"{match['period']}__{match['part']}_{match['block']}"}
    errors = [f"缺少 {key}" for key in HEADER_KEYS if key not in head]
    errors.extend(f"{key} 应为 {expected}" for key, expected in wanted.items()
                  if key in head and (type(head[key]) is not type(expected) or head[key] != expected))
    if "annotator" in head and not nonempty(head["annotator"]):
        errors.append("annotator 必须为非空模型 ID")
    if "created" in head and not timestamp(head["created"]):
        errors.append("created 必须为带时区的 ISO 8601 时间")
    return errors


def label_errors(record: dict) -> list[str]:
    label, where, direction, flip, basis = (record.get(key) for key in ("label", "where", "direction", "flip", "basis"))
    errors = [f"缺少 {key}" for key in LABEL_KEYS if key not in record]
    enums = {"sentence_type": SENTENCE_TYPES, "label": tuple(LABEL_NAMES), "confidence": ("high", "low")}
    errors.extend(f"{key} 取值无效" for key, values in enums.items() if record.get(key) not in values)
    if not isinstance(where, list) or any(item not in ASPECTS for item in where) or len(set(where)) != len(where):
        errors.append("where 必须为无重复的有效改写维度列表")
    elif label == "substantive" and not where:
        errors.append("实质改写的 where 至少包含一项")
    elif label != "substantive" and where:
        errors.append("其余标签的 where 必须为 []")
    if label == "substantive" and direction not in DIRECTIONS:
        errors.append("实质改写的 direction 取值无效")
    elif label != "substantive" and direction is not None:
        errors.append("其余标签的 direction 必须为 null")
    if flip is not None:
        matched = FLIP_FORMAT.fullmatch(flip.strip()) if isinstance(flip, str) else None
        fields = [field.strip() for field in matched.groups()] if matched else []
        if not fields or not all(fields) or fields[1] == fields[2]:
            errors.append("flip 必须为 null 或‘指标，旧方向 → 新方向’")
        elif label != "substantive" or not isinstance(where, list) or not any(
            field in where for field in ("形势判断", "数据口径")
        ):
            errors.append("方向反转须为实质改写，where 含形势判断或数据口径")
    if not nonempty(basis) or len(basis) > 30:
        errors.append("basis 必须为 1–30 字的非空依据")
    return errors


@dataclass
class Validation:
    labeled: int
    total: int
    errors: list[tuple[int, str]]
    labels: list[dict]


def validate(path: Path, directory: Path) -> Validation:
    try:
        if path.suffix != ".jsonl":
            raise ValueError("批次文件必须以 .jsonl 结尾")
        match, batch = get_batch(directory, path.stem)
    except (OSError, ValueError) as exc:
        return Validation(0, 0, [(1, str(exc))], [])
    expected = {record["group"] for record in batch}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        return Validation(0, len(expected), [(1, str(exc))], [])

    errors, labels, seen = [], [], set()
    run = path.parent.parent.name
    guide = guide_fingerprint()
    for number, line in enumerate(lines, 1):
        try:
            record = json.loads(line)
            if not isinstance(record, dict):
                raise ValueError("每行须为一个 JSON 对象")
        except ValueError as exc:
            errors.append((number, f"无法读取 JSON：{exc}"))
            continue

        if number == 1:
            issues = header_errors(record, run, match, batch, guide)
        else:
            issues = label_errors(record)
            group = record.get("group")
            if not isinstance(group, str) or group not in expected:
                issues.append(f"group 不在本批清单中：{group!r}")
            elif group in seen:
                issues.append(f"group 重复：{group}")
            else:
                seen.add(group)
            if not issues:
                labels.append(record)
        if issues:
            errors.append((number, "；".join(issues)))

    if not lines:
        errors.append((1, "缺少文件头"))
    missing = expected - seen
    if missing:
        errors.append((max(2, len(lines) + 1), "缺少组：" + "、".join(sorted(missing))))
    return Validation(len(labels), len(expected), errors, labels)


def run_floor(root: Path, run: str) -> str:
    """Return the run's inclusive lower bound, or an empty bound for older runs."""
    scope = root / run / "scope.json"
    if not scope.is_file():
        return ""
    config = json.loads(scope.read_text(encoding="utf-8"))
    through = config.get("through") if isinstance(config, dict) else None
    if not isinstance(through, str) or not re.fullmatch(PERIOD, through):
        raise ValueError(f"{scope} 的 through 必须是季度，如 2021Q4")
    return through


def run_manifest(root: Path, run: str) -> list[dict]:
    floor = run_floor(root, run)
    data = json.loads((root / "todo" / "manifest.json").read_text(encoding="utf-8"))
    return [item for item in data if item["period"] >= floor]


def list_batches(root: Path, run: str, period: str | None = None) -> list[dict]:
    directory = root / "todo"
    floor = run_floor(root, run)
    paths = sorted(directory.glob(f"{SERIES}_{period or '*'}_vs_*.jsonl"), reverse=True)
    batches = []
    for path in paths:
        comparison = re.fullmatch(COMPARISON_STEM, path.stem)
        if comparison is None or comparison["period"] < floor:
            continue
        for (part, block), records in batch_records(read_todo(path)).items():
            name = f"{path.stem}__{part}_{block}"
            label_path = root / run / "labels" / f"{name}.jsonl"
            result = validate(label_path, directory) if label_path.is_file() else None
            status = "pending" if result is None else "invalid" if result.errors else "done"
            batches.append({"batch": name, "part": records[0]["part"], "groups": len(records),
                            "status": status, "file": str(label_path)})
    return batches


def render_sample(root: Path, run: str, period: str | None, seed: int) -> tuple[Path, dict]:
    batches = list_batches(root, run, period)
    by_label = defaultdict(list)
    for batch in batches:
        if batch["status"] != "done":
            continue
        path = Path(batch["file"])
        match, records = get_batch(root / "todo", path.stem)
        todo = {record["group"]: record for record in records}
        for label in validate(path, root / "todo").labels:
            by_label[label["label"]].append((match["period"], match["base_period"], label, todo[label["group"]]))
    if not by_label:
        raise ValueError("没有通过校验的批次可供抽样")

    rng = random.Random(seed)
    lines = ["# 改写分类抽样", "", f"- 运行：`{run}`", f"- 范围：{period or '已判对比'}",
             f"- 通过校验：{sum(b['status'] == 'done' for b in batches)} / {len(batches)} 批",
             f"- 抽样种子：`{seed}`", ""]
    counts = {}
    for key, quota in SAMPLE_COUNTS.items():
        pool = sorted(by_label[key], key=lambda entry: (entry[0], entry[2]["group"]))
        counts[key] = min(quota, len(pool))
        lines.extend([f"## {LABEL_NAMES[key]}（抽取 {counts[key]} / 计划 {quota} 组）", ""])
        for newest, oldest, label, record in rng.sample(pool, counts[key]):
            where = "、".join(label["where"]) or "—"
            lines.extend([f"### {newest} 对 {oldest} · `{label['group']}`", "",
                          f"- 章节：{record['section'] or '正文'}", f"- 上期：{record['old_text']}",
                          f"- 本期：{record['new_text']}", f"- 句子类型：{label['sentence_type']}",
                          f"- 标签：{LABEL_NAMES[key]}（`{key}`）", f"- 改在哪：{where}",
                          f"- 方向：{label['direction'] or '—'}", f"- 反转：{label['flip'] or '—'}",
                          f"- 依据：{label['basis']}", f"- 置信度：{label['confidence']}", ""])
    path = root / run / "review_sample.md"
    write_text(path, "\n".join(lines))
    return path, counts


def model_schema() -> dict:
    item = {"group": {"type": "string"},
            "sentence_type": {"type": "string", "enum": list(SENTENCE_TYPES)},
            "label": {"type": "string", "enum": list(LABEL_NAMES)},
            "where": {"type": "array", "items": {"type": "string", "enum": list(ASPECTS)}},
            "direction": {"type": ["string", "null"], "enum": [*DIRECTIONS, None]},
            "flip": {"type": ["string", "null"]}, "basis": {"type": "string"},
            "confidence": {"type": "string", "enum": ["high", "low"]}}
    return {"type": "object", "properties": {"labels": {"type": "array", "items": {
        "type": "object", "properties": item, "required": list(LABEL_KEYS), "additionalProperties": False}}},
        "required": ["labels"], "additionalProperties": False}


class WorkerUnavailable(RuntimeError):
    """The CLI cannot start a model session or has hit a quota."""


def judge_records(base: list[str], schema: Path, guide: str, records: list[dict]) -> list[dict]:
    with TemporaryDirectory(prefix="rewrite-response-") as scratch:
        output = Path(scratch) / "labels.json"
        command = [*base, "--output-schema", str(schema), "--output-last-message", str(output), "-"]
        prompt = f"{MODEL_RULES}\n## 手册全文\n{guide}\n## 本批清单\n" + "".join(map(json_line, records))
        try:
            result = subprocess.run(command, input=prompt, capture_output=True, text=True, encoding="utf-8", timeout=360)
        except OSError as exc:
            raise WorkerUnavailable(str(exc)) from exc
        if result.returncode:
            errors = result.stderr.splitlines()
            reason = errors[-1] if errors else f"Codex 退出码 {result.returncode}"
            combined = (reason + "\n" + result.stdout).lower()
            unavailable = ("usage limit", "rate limit", "quota", "unauthorized", "not logged in",
                           "not supported with a chatgpt account", "failed to initialize", "model not found",
                           "model does not exist", "permission denied", "operation not permitted")
            if any(phrase in combined for phrase in unavailable):
                raise WorkerUnavailable(reason)
            raise ValueError(reason)
        response = json.loads(output.read_text(encoding="utf-8"))

    return checked_judgments(response.get("labels") if isinstance(response, dict) else None, records)


def checked_judgments(labels, records: list[dict]) -> list[dict]:
    if not isinstance(labels, list) or any(not isinstance(record, dict) for record in labels):
        raise ValueError("模型未返回 labels 对象列表")
    expected = {record["group"] for record in records}
    actual = [record.get("group") for record in labels]
    if any(not isinstance(group, str) for group in actual) or len(actual) != len(expected) or set(actual) != expected:
        raise ValueError("模型返回的组编号与本批清单不一致，或组编号重复")
    errors = [(row["group"], label_errors(row)) for row in labels]
    invalid = next(((group, reasons) for group, reasons in errors if reasons), None)
    if invalid:
        group, reasons = invalid
        raise ValueError(f"{group}：{'；'.join(reasons)}")
    by_group = {row["group"]: row for row in labels}
    return [by_group[record["group"]] for record in records]


def write_batch(root: Path, run: str, batch: dict, model_id: str, judge) -> tuple[str, str | None]:
    name, destination = batch["batch"], Path(batch["file"])
    if destination.is_file() and not validate(destination, root / "todo").errors:
        return name, None
    match, records = get_batch(root / "todo", name)
    for _attempt in range(2):
        try:
            labels = judge(records)
            head = {"annotator": model_id, "series": SERIES, "period": match["period"],
                    "base_period": match["base_period"], "against": AGAINST,
                    "comparison_id": records[0]["comparison_id"], "aligner": ALIGNER, "guide": guide_fingerprint(),
                    "run": run, "batch": f"{match['period']}__{match['part']}_{match['block']}",
                    "created": datetime.now().astimezone().isoformat(timespec="seconds")}
            with TemporaryDirectory(prefix="rewrite-label-") as scratch:
                candidate = Path(scratch) / run / "labels" / destination.name
                payload = "".join(map(json_line, [head, *labels]))
                write_text(candidate, payload)
                checked = validate(candidate, root / "todo")
                if checked.errors:
                    line, reason = checked.errors[0]
                    raise ValueError(f"第 {line} 行：{reason}")
            if not destination.is_file() or validate(destination, root / "todo").errors:
                write_text(destination, payload)
            return name, None
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            error = str(exc)
    return name, error


def run_pending(root: Path, run: str, model_id: str, period: str | None, jobs: int, judge,
                before: str | None = None) -> int:
    def pending():
        return [batch for batch in list_batches(root, run, period) if batch["status"] != "done"
                and (before is None or BATCH_STEM.fullmatch(batch["batch"])["period"] < before)]

    batches = pending()
    if not batches:
        print("没有待判批次", flush=True)
        return 0
    print(f"待判 {len(batches)} 批、{sum(batch['groups'] for batch in batches)} 组", flush=True)
    fails_file = root / run / "failed.txt"
    fails = {}
    if fails_file.is_file():
        fails = dict(line.split("\t", 1) for line in fails_file.read_text(encoding="utf-8").splitlines() if "\t" in line)

    def work(batch):
        return write_batch(root, run, batch, model_id, judge)

    def checkpoint(name, error):
        if error:
            fails[name] = error.replace("\n", " ")
        else:
            fails.pop(name, None)
        if fails or fails_file.exists():
            write_text(fails_file, "".join(f"{key}\t{value}\n" for key, value in sorted(fails.items())))
        print(f"{name}　{error or '通过校验'}", flush=True)

    # Start one session before dispatching concurrent calls, so setup or quota failures
    # cannot start a wave of identical requests.
    checkpoint(*work(batches.pop(0)))
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        for start in range(0, len(batches), jobs):
            for name, error in pool.map(work, batches[start:start + jobs]):
                checkpoint(name, error)
    return int(bool(pending()))


def run_labels(root: Path, run: str) -> tuple[list[dict], dict[str, list[tuple[dict, dict]]]]:
    batches = list_batches(root, run)
    by_period = defaultdict(list)
    for batch in batches:
        if batch["status"] != "done":
            continue
        path = Path(batch["file"])
        match, records = get_batch(root / "todo", path.stem)
        lookup = {record["group"]: record for record in records}
        for label in validate(path, root / "todo").labels:
            by_period[match["period"]].append((label, lookup[label["group"]]))
    return batches, by_period


def report_history(root: Path, run: str, agreement: dict | None = None) -> Path:
    batches, by_period = run_labels(root, run)
    manifest = run_manifest(root, run)
    groups = sum(len(items) for items in by_period.values())
    expected = sum(item["groups"] for item in manifest)
    complete = sum(batch["status"] == "done" for batch in batches)
    started = []
    for batch in batches:
        if batch["status"] == "done":
            with Path(batch["file"]).open(encoding="utf-8") as handle:
                started.append(json.loads(handle.readline())["created"])
    timeline = sorted(datetime.fromisoformat(value) for value in started)
    lines = ["# 历年改写分类进度", "", f"运行 `{run}`，手册指纹 `{guide_fingerprint()}`。",
             f"已判 {groups:,} / {expected:,} 组，已通过 {complete} / {len(batches)} 批。"]
    if manifest:
        lines.append(f"范围为 {manifest[0]['period']} 至 {manifest[-1]['period']}（含），共 {len(manifest)} 期。")
    if timeline:
        lines.append(f"首末批落盘时间为 {timeline[0].isoformat()} 至 {timeline[-1].isoformat()}。")
    failed = root / run / "failed.txt"
    failures = failed.read_text(encoding="utf-8").splitlines() if failed.is_file() else []
    in_scope = {batch["batch"] for batch in batches}
    failures = [line for line in failures if line.partition("\t")[0] in in_scope]
    lines.append(f"两次尝试后仍失败的批次有 {len(failures)} 批。")
    if failures:
        lines.append("详见 [failed.txt](failed.txt)。")
    if agreement and agreement.get("through", "") == run_floor(root, run):
        n, total = agreement["label"]
        w, paired = agreement["where"]
        where_rate = f"{w}/{paired}（{w / paired:.1%}）" if paired else "无共同实质组"
        lines.append(f"分层盲重判的标签一致率为 {n}/{total}（{n/total:.1%}），共同实质组的维度一致率为 {where_rate}。")
    lines.extend(["", "## 对比覆盖", "", "| 本期 | 基期 | 已判组数 | 清单组数 | 待分类行 |",
                  "| --- | --- | ---: | ---: | ---: |"])
    for item in manifest:
        period = item["period"]
        lines.append(f"| {period} | {item['base_period']} | {len(by_period.get(period, []))} | "
                     f"{item['groups']} | {item['rows']} |")

    years = defaultdict(Counter)
    for period, judged in by_period.items():
        years[period[:4]].update(label["label"] for label, _ in judged)
    lines.extend(["", "## 已有标签分布", "", "| 年份 | " + " | ".join(LABEL_NAMES.values()) + " | 总数 |",
                  "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"])
    for year, counts in sorted(years.items(), reverse=True):
        lines.append(f"| {year} | " + " | ".join(str(counts[key]) for key in LABEL_NAMES) + f" | {counts.total()} |")
    path = root / run / "history_status.md"
    write_text(path, "\n".join(lines) + "\n")
    return path


def recheck(root: Path, run: str, seed: int, judge) -> dict:
    batches, by_period = run_labels(root, run)
    if not batches or any(batch["status"] != "done" for batch in batches):
        raise ValueError("全量批次通过校验后才能生成正式的盲重判结果")
    manifest = run_manifest(root, run)
    expected = {item["period"]: item["groups"] for item in manifest if item["groups"]}
    if {period: len(items) for period, items in by_period.items()} != expected:
        raise ValueError("已判组数与各期导出清单不一致")
    pools = defaultdict(list)
    for period, items in sorted(by_period.items()):
        for label, record in sorted(items, key=lambda pair: pair[0]["group"]):
            pools[label["label"]].append((label, record))
    rng = random.Random(seed)
    for pool in pools.values():
        rng.shuffle(pool)
    sample = []
    while len(sample) < 100:
        for key in LABEL_NAMES:
            if pools[key]:
                sample.append(pools[key].pop())
            if len(sample) == 100:
                break
        if not any(pools.values()):
            break
    if len(sample) != 100:
        raise ValueError("可供分层复判的组数不足 100")
    rng.shuffle(sample)

    directory = root / run / "recheck"
    matches = where_matches = where_count = 0
    for start in range(0, len(sample), 25):
        batch = sample[start:start + 25]
        first, records = map(list, zip(*batch))
        path = directory / f"batch_{start // 25 + 1:02}.jsonl"
        try:
            existing = read_todo(path) if path.is_file() else None
            second = checked_judgments(existing, records)
        except (OSError, ValueError):
            second = checked_judgments(judge(records), records)
            write_text(path, "".join(map(json_line, second)))
        for a, b in zip(first, second):
            matches += a["label"] == b["label"]
            if a["label"] == b["label"] == "substantive":
                where_count += 1
                where_matches += set(a["where"]) == set(b["where"])
    agreement = {"label": [matches, len(sample)], "where": [where_matches, where_count], "seed": seed}
    if floor := run_floor(root, run):
        agreement["through"] = floor
    write_text(directory / "agreement.json", json_line(agreement))
    return agreement


def report_handbook(root: Path, run: str) -> Path:
    _, by_period = run_labels(root, run)
    rows = {label["group"]: label for judged in by_period.values() for label, _ in judged}
    ids = {group: [set(side.split("+")) for side in group.split(">")]
           for group in rows}
    examples = re.findall(r"\b(S\d+) ([\d、]+)（([\d、]+)）｜[^｜\n]+｜([^｜\n]+)",
                          rewrite_hints.GUIDE.read_text(encoding="utf-8"))
    lines = ["# 手册样例核对", "", "一致列核对主标签。实质类的维度、方向与反转并列供核对。",
             "样例来自分类手册。", "", "| 样例 | 匹配组 | 手册 | 实测 | 主标签一致 |",
             "| --- | --- | --- | --- | --- |"]
    for number, new, old, expected in examples:
        old_ids, new_ids = set(old.split("、")), set(new.split("、"))
        matches = [(group, rows[group]) for group, (oo, nn) in ids.items() if old_ids <= oo and new_ids <= nn]
        if not matches:
            lines.append(f"| {number} | — | {expected} | 清单中无匹配组 | — |")
        for group, label in matches:
            actual = LABEL_NAMES[label["label"]]
            consistent = expected.startswith(actual) or ("也可判措辞" in expected and actual == "措辞")
            details = " · ".join([actual, *label["where"], *filter(None, (label["direction"], label["flip"]))])
            lines.append(f"| {number} | `{group}` | {expected} | {details} | {'是' if consistent else '否'} |")
    path = root / run / "handbook_check.md"
    write_text(path, "\n".join(lines) + "\n")
    return path


def finish(root: Path, run: str, seed: int, judge) -> Path:
    agreement = recheck(root, run, seed, judge)
    sample = root / run / "review_sample.md"
    pilot = sample.with_name("review_sample_2026Q3.md")
    if sample.is_file() and not pilot.exists():
        original = sample.read_text(encoding="utf-8")
        if "- 范围：2026Q3\n" in original:
            write_text(pilot, original)
    render_sample(root, run, None, seed)
    report_handbook(root, run)
    return report_history(root, run, agreement)


def run_name(value: str) -> str:
    if not SAFE_NAME.fullmatch(value) or value == "todo":
        raise argparse.ArgumentTypeError("run 必须是字母、数字、下划线或连字符组成的目录名")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT, help="分类目录，内含 todo/ 与各 run 目录")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("export", help="用只读数据库连接导出 2011Q1–2026Q3 相邻期清单")
    one = sub.add_parser("batch", help="只输出指定批次的清单行")
    one.add_argument("stem")
    checklist = sub.add_parser("batches", help="列出批次和断点状态")
    checklist.add_argument("run", type=run_name)
    checklist.add_argument("--period")
    checklist.add_argument("--pending", action="store_true", help="跳过已有且有效的标签文件")
    check = sub.add_parser("validate", help="检查标签文件并只列出错误行")
    check.add_argument("file", type=Path)
    sample = sub.add_parser("sample", help="按标签分层抽样，生成 review_sample.md")
    sample.add_argument("run", type=run_name)
    sample.add_argument("--period")
    sample.add_argument("--seed", type=int, default=20261122)
    status = sub.add_parser("status", help="生成各期覆盖和各年份标签分布")
    status.add_argument("run", type=run_name)
    runner = sub.add_parser("run", help="每批启动独立的 Codex 会话，按清单续跑并校验")
    runner.add_argument("run", type=run_name)
    scope = runner.add_mutually_exclusive_group()
    scope.add_argument("--period")
    scope.add_argument("--before", metavar="PERIOD", help="仅接续早于指定季度的批次")
    runner.add_argument("--jobs", type=int, choices=range(1, 7), default=4)
    runner.add_argument("--annotator", default="gpt-6")
    audit = sub.add_parser("recheck", help="全量结束后进行 100 组盲重判并生成结项报告")
    audit.add_argument("run", type=run_name)
    audit.add_argument("--seed", type=int, default=20261122)
    for worker in (runner, audit):
        worker.add_argument("--model", default="gpt-6.2-sol")
        worker.add_argument("--codex", default=shutil.which("codex") or str(APP_CODEX))
    args = parser.parse_args(argv)
    todo = args.root / "todo"
    try:
        if args.command == "export":
            manifest = export(todo)
            print(f"{len(manifest)} 组对比，{sum(m['groups'] for m in manifest)} 组改写，"
                  f"{sum(m['rows'] for m in manifest)} 行待分类")
            for entry in manifest[:1]:
                print(f"{entry['period']}：{entry['groups']} 组、{entry['rows']} 行")
        elif args.command == "batch":
            _, records = get_batch(todo, args.stem)
            sys.stdout.writelines(map(json_line, records))
        elif args.command == "batches":
            sys.stdout.writelines(json_line(batch) for batch in list_batches(args.root, args.run, args.period)
                                  if not args.pending or batch["status"] != "done")
        elif args.command == "validate":
            result = validate(args.file, todo)
            print(f"已判 {result.labeled} / {result.total} 组")
            for number, reason in result.errors:
                print(f"第 {number} 行：{reason}")
            return int(bool(result.errors))
        elif args.command == "sample":
            path, counts = render_sample(args.root, args.run, args.period, args.seed)
            print(f"{path}：{sum(counts.values())} 组（" + "、".join(f"{LABEL_NAMES[k]} {n}" for k, n in counts.items()) + "）")
        elif args.command == "status":
            agreed = args.root / args.run / "recheck" / "agreement.json"
            agreement = json.loads(agreed.read_text(encoding="utf-8")) if agreed.is_file() else None
            print(report_history(args.root, args.run, agreement))
        else:
            if args.command == "run" and args.before is not None and not re.fullmatch(PERIOD, args.before):
                raise ValueError("--before 必须为季度，如 2026Q1")
            command = [args.codex, "exec", "--ephemeral", "--sandbox", "read-only", "--json", "-C",
                       str(rewrite_hints.REPO), "-c", 'model_provider="openai"', "-m", args.model]
            guide = rewrite_hints.GUIDE.read_text(encoding="utf-8")
            with TemporaryDirectory(prefix="rewrite-model-schema-") as scratch:
                schema = Path(scratch) / "labels.json"
                write_text(schema, json_line(model_schema()))

                def judge(records):
                    return judge_records(command, schema, guide, records)

                if args.command == "run":
                    try:
                        code = run_pending(args.root, args.run, args.annotator, args.period, args.jobs, judge,
                                           before=args.before)
                    finally:
                        if (todo / "manifest.json").is_file():
                            report_history(args.root, args.run)
                    all_batches = list_batches(args.root, args.run)
                    if code == 0 and all_batches and all(batch["status"] == "done" for batch in all_batches):
                        print("全部批次已校验，开始 100 组盲重判", flush=True)
                        print(finish(args.root, args.run, 20261122, judge), flush=True)
                    return code
                print(finish(args.root, args.run, args.seed, judge))
    except (OSError, ValueError, DatabaseError, WorkerUnavailable) as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
