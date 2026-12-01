"""处理进度：哪些版本做到哪一步、差什么、为什么失败；哪些任务没做完；各系列在查询服务里最新可用到哪一期。

做没做完一律看实际数据（有没有块、句向量缺几条、对比在不在），不靠“上次跑完”的记号，所以中断在哪一步都能接着做。
version_stage 表记每个版本各步骤的状态和失败原因，流水线每次跑完按实际数据刷新。

  可读    正文解析好了，系列、期次、发布日期、来源齐全
  可检索  这个系列要的切块、句向量、块向量都齐了（config/series 里 chunk = false 的系列不要求）
  可对比  对上一期、对去年同期的对比都有；要信号的（执行报告 2016Q1 起）信号也算好了
数字表系列（pbc_ops）没有句子，以数值表入库为准。

用法：
  .venv/bin/python pipeline.py --status        # 三项运行状态、没做完的任务、停下等人处理的条目
本模块只读库，写库的只有 refresh / done / fail。只依赖 psycopg 和系列配置，查询服务也用它。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from fetcher.common import (
    INBOX_MANIFEST, REMOTE_DIR, SERIES_DIR, SOURCES_DIR, STATE_DIR, load_series, series_with, series_without,
)

# 和各步骤里的常量相同（tests/test_pipeline_state.py 核对）；写在这里，查询服务不用加载解析环境
CHUNKER = "section_v1"
EXTRACTOR = "slots_v3"
MODEL = "qwen3.7-text-embedding@1024"
ALIGNER = "align_v6"
SIGNAL_SERIES, SIGNAL_FROM, SIGNAL_PROGRAM = "pbc_mpr", "2016Q1", "signals_v1"
SIGNAL_INPUTS = ("pbc_mpr", "pbc_mpc")          # 信号要用到这些系列的往期正文
MIGRATION = "先执行 psql -d policydb -f migrations/014_pipeline_state.sql"

ZH = {"slots": "句子画像", "chunk": "切块", "embed_sentences": "句向量", "embed_chunks": "块向量", "publish": "切换",
      "align": "对比", "signals": "信号"}


def migrated(conn) -> bool:
    return conn.execute("SELECT to_regclass('version_stage')").fetchone()[0] is not None


def has_table(conn, name: str) -> bool:
    return conn.execute("SELECT to_regclass(%s)", (name,)).fetchone()[0] is not None


# ---------------------------------------------------------------------------
# 版本：做到哪一步
# ---------------------------------------------------------------------------

@dataclass
class Version:
    version_id: int
    document_id: int
    series: str
    period: str
    canonical: bool                  # 在用的；False 是替代版本
    created_at: datetime
    readable: bool                   # 系列、期次、发布日期、来源齐全
    missing: dict[str, str] = field(default_factory=dict)      # 步骤 → 差什么

    @property
    def searchable(self) -> bool:
        return self.readable and not ({"chunk", "embed_sentences", "embed_chunks"} & set(self.missing))

    @property
    def comparable(self) -> bool:
        return self.readable and not ({"slots", "align", "signals"} & set(self.missing))

    @property
    def inputs_ready(self) -> bool:
        """切换之前要做完的：画像、切块、向量。"""
        return not ({"slots", "chunk", "embed_sentences", "embed_chunks"} & set(self.missing))


def _working(conn) -> str:
    return "working_version" if migrated(conn) else \
        "(SELECT document_id, canonical_version_id AS version_id, true AS canonical FROM document WHERE canonical_version_id IS NOT NULL)"


def versions(conn, series: str | None = None, period: str | None = None) -> list[Version]:
    """在用的和替代的版本，各差哪些步骤。"""
    no_chunk = series_without("chunk")
    rows = conn.execute(
        f"""WITH w AS (
                SELECT w.version_id, w.document_id, w.canonical, ds.code, d.period_label, d.period_start, v.created_at,
                       d.period_label IS NOT NULL AND coalesce(d.published_at IS NOT NULL, false) AND d.canonical_url IS NOT NULL AS readable
                FROM {_working(conn)} w JOIN document d ON d.document_id = w.document_id
                JOIN doc_series ds ON ds.series_id = d.series_id JOIN text_version v ON v.version_id = w.version_id
                WHERE (%(series)s::text IS NULL OR ds.code = %(series)s) AND (%(period)s::text IS NULL OR d.period_label = %(period)s)),
            s AS (
                SELECT s.version_id, count(*) AS n, count(*) FILTER (WHERE p.sentence_id IS NULL) AS no_slot,
                       count(*) FILTER (WHERE e.sentence_id IS NULL) AS no_vec
                FROM sentence s JOIN w ON w.version_id = s.version_id
                LEFT JOIN sentence_profile p ON p.sentence_id = s.sentence_id AND p.extractor = %(extractor)s
                LEFT JOIN sentence_embedding e ON e.sentence_id = s.sentence_id AND e.model = %(model)s GROUP BY 1),
            c AS (
                SELECT c.version_id, count(*) AS n, count(*) FILTER (WHERE e.chunk_id IS NULL) AS no_vec
                FROM chunk c JOIN w ON w.version_id = c.version_id
                LEFT JOIN chunk_embedding e ON e.chunk_id = c.chunk_id AND e.model = %(model)s
                WHERE c.chunker = %(chunker)s GROUP BY 1),
            t AS (SELECT o.version_id, count(*) AS n FROM operation_stat o JOIN w ON w.version_id = o.version_id GROUP BY 1)
            SELECT w.version_id, w.document_id, w.code, w.period_label, w.canonical, w.created_at, w.readable,
                   coalesce(s.n, 0), coalesce(s.no_slot, 0), coalesce(s.no_vec, 0), coalesce(c.n, 0), coalesce(c.no_vec, 0), coalesce(t.n, 0)
            FROM w LEFT JOIN s ON s.version_id = w.version_id LEFT JOIN c ON c.version_id = w.version_id
            LEFT JOIN t ON t.version_id = w.version_id
            ORDER BY w.code, w.period_start, w.canonical DESC""",
        {"series": series, "period": period, "extractor": EXTRACTOR, "model": MODEL, "chunker": CHUNKER}).fetchall()
    out = []
    for vid, did, code, label, canonical, created, readable, n, no_slot, no_vec, nc, c_no_vec, n_stat in rows:
        v = Version(vid, did, code, label, canonical, created, readable and (n > 0 or n_stat > 0))
        if no_slot:
            v.missing["slots"] = f"{no_slot} / {n} 句没有画像"
        if code not in no_chunk:
            if not nc:
                v.missing["chunk"] = "没有切块"
            if no_vec:
                v.missing["embed_sentences"] = f"{no_vec} / {n} 句没有向量"
            if not nc or c_no_vec:
                v.missing["embed_chunks"] = f"{c_no_vec} / {nc} 块没有向量" if nc else "没有切块"
        out.append(v)
    _pairs_missing(conn, out, series, period)
    return out


def pairs(conn) -> list[tuple]:
    """在用版本之间该有的对比：(本期版本, 上期版本, 类型, 系列, 本期期次, 上期期次, 本期起始日, 对比编号或 None)。"""
    return conn.execute(
        """WITH e AS (
               SELECT e.document_id, e.canonical_version_id AS v, e.period_label, e.period_start, ds.code,
                      p.canonical_version_id AS pv, p.period_label AS pl, y.canonical_version_id AS yv, y.period_label AS yl
               FROM series_edition e JOIN doc_series ds ON ds.series_id = e.series_id
               LEFT JOIN document p ON p.document_id = e.prev_document_id
               LEFT JOIN document y ON y.document_id = e.yoy_document_id
               WHERE e.canonical_version_id IS NOT NULL AND ds.code = ANY(%s)),
           x AS (SELECT v, pv AS base, 'prev' AS ctype, code, period_label, pl AS base_label, period_start FROM e WHERE pv IS NOT NULL
                 UNION ALL SELECT v, yv, 'yoy', code, period_label, yl, period_start FROM e WHERE yv IS NOT NULL)
           SELECT x.v, x.base, x.ctype, x.code, x.period_label, x.base_label, x.period_start, c.comparison_id
           FROM x LEFT JOIN comparison c ON c.new_version_id = x.v AND c.base_version_id = x.base AND c.aligner = %s
           ORDER BY x.code, x.period_start, x.ctype""", (series_with("align"), ALIGNER)).fetchall()


def signal_gaps(conn) -> dict[int, str]:
    """没算信号、或者往期正文换过版本要重算的对比：对比编号 → 原因。"""
    if not has_table(conn, "signal_status"):
        return {}
    return dict(conn.execute(
        """SELECT c.comparison_id, CASE WHEN st.comparison_id IS NULL THEN '没算信号'
                                        WHEN st.program <> %s THEN '信号规则变了' ELSE '信号要重算：' || (st.params ->> 'stale') END
           FROM comparison c JOIN document n ON n.canonical_version_id = c.new_version_id
           JOIN document o ON o.canonical_version_id = c.base_version_id
           JOIN doc_series ds ON ds.series_id = n.series_id
           LEFT JOIN signal_status st ON st.comparison_id = c.comparison_id
           WHERE ds.code = %s AND c.aligner = %s AND c.compare_type IN ('prev', 'yoy') AND n.period_label >= %s
             AND (st.comparison_id IS NULL OR st.program <> %s OR st.params ? 'stale')""",
        (SIGNAL_PROGRAM, SIGNAL_SERIES, ALIGNER, SIGNAL_FROM, SIGNAL_PROGRAM)).fetchall())


def _pairs_missing(conn, vs: list[Version], series: str | None, period: str | None) -> None:
    """给在用版本补上：还差哪些对比、信号。替代版本的对比在切换时一起算，不单列。"""
    of = {v.version_id: v for v in vs if v.canonical}
    gaps, with_signals = signal_gaps(conn), has_table(conn, "signal_status")
    for new_v, _base, _ctype, code, _label, base_label, _start, cid in pairs(conn):
        v = of.get(new_v)
        if v is None:
            continue
        if cid is None:
            v.missing["align"] = "、".join(filter(None, [v.missing.get("align"), f"没有对 {base_label} 的对比"]))
            if code == SIGNAL_SERIES and v.period >= SIGNAL_FROM and with_signals:
                v.missing["signals"] = "等对比"
        elif cid in gaps:
            v.missing["signals"] = "、".join(filter(None, [v.missing.get("signals"), f"对 {base_label}：{gaps[cid]}"]))


# ---------------------------------------------------------------------------
# 记录：各步骤成功、失败
# ---------------------------------------------------------------------------

def done(conn, version_id: int, stage: str) -> None:
    conn.execute(
        """INSERT INTO version_stage (version_id, stage, status, done_at) VALUES (%s, %s, 'done', now())
           ON CONFLICT (version_id, stage) DO UPDATE SET status = 'done', detail = NULL, last_error = NULL, done_at = now(), updated_at = now()""",
        (version_id, stage))


def fail(conn, version_id: int, stage: str, error: str) -> int:
    """记一次失败，返回第几次。调用前先把失败的事务回滚掉。"""
    return conn.execute(
        """INSERT INTO version_stage (version_id, stage, status, last_error, attempts) VALUES (%s, %s, 'failed', %s, 1)
           ON CONFLICT (version_id, stage) DO UPDATE SET status = 'failed', last_error = EXCLUDED.last_error,
               attempts = version_stage.attempts + 1, updated_at = now() RETURNING attempts""",
        (version_id, stage, error[:2000])).fetchone()[0]


def refresh(conn) -> None:
    """按实际数据刷新 version_stage：做完的记 done，没做完的记差什么（失败过的保留原因）。"""
    rows = []
    for v in versions(conn):
        stages = ["slots"] + ([] if v.series in series_without("chunk") else ["chunk", "embed_sentences", "embed_chunks"])
        if v.canonical and v.series in series_with("align"):
            stages.append("align")
            if v.series == SIGNAL_SERIES and v.period >= SIGNAL_FROM and has_table(conn, "signal_status"):
                stages.append("signals")
        if not v.canonical:
            stages.append("publish")
            v.missing["publish"] = "等 " + "、".join(ZH[s] for s in v.missing) if v.missing else "等切换"
        rows += [(v.version_id, s, v.missing.get(s)) for s in stages]
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO version_stage (version_id, stage, status, detail, done_at)
               VALUES (%(v)s, %(s)s, CASE WHEN %(d)s::text IS NULL THEN 'done' ELSE 'pending' END, %(d)s,
                       CASE WHEN %(d)s::text IS NULL THEN now() END)
               ON CONFLICT (version_id, stage) DO UPDATE SET
                   status = CASE WHEN %(d)s::text IS NULL THEN 'done'
                                 WHEN version_stage.status = 'failed' THEN 'failed' ELSE 'pending' END,
                   detail = %(d)s,
                   last_error = CASE WHEN %(d)s::text IS NULL THEN NULL ELSE version_stage.last_error END,
                   done_at = CASE WHEN %(d)s::text IS NULL THEN coalesce(version_stage.done_at, now()) END,
                   updated_at = now()
               WHERE (version_stage.detail, version_stage.status) IS DISTINCT FROM
                     (%(d)s::text, CASE WHEN %(d)s::text IS NULL THEN 'done'
                                        WHEN version_stage.status = 'failed' THEN 'failed' ELSE 'pending' END)""",
            [{"v": v, "s": s, "d": d} for v, s, d in rows])


def mark_signals_stale(conn, series: str, period_start, reason: str, keep: list[int] | None = None) -> int:
    """某一期正文换了版本（或补进了一期）：这一期起的信号都可能用到它（连续出现期数往回数），标成要重算。
    已有的信号照常可查，直到重算写入新的。keep：已经按新版本算过的对比。"""
    if series not in SIGNAL_INPUTS or not has_table(conn, "signal_status"):
        return 0
    return conn.execute(
        """UPDATE signal_status st SET params = st.params || jsonb_build_object('stale', %s::text)
           FROM comparison c JOIN document n ON n.canonical_version_id = c.new_version_id
           JOIN document o ON o.canonical_version_id = c.base_version_id
           JOIN doc_series ds ON ds.series_id = n.series_id
           WHERE st.comparison_id = c.comparison_id AND ds.code = %s AND n.period_start >= %s AND NOT c.comparison_id = ANY(%s)""",
        (reason, SIGNAL_SERIES, period_start, keep or [])).rowcount


# ---------------------------------------------------------------------------
# 没做完的任务
# ---------------------------------------------------------------------------

@dataclass
class Task:
    stage: str
    series: str
    period: str | None
    reason: str
    since: datetime | None
    attempts: int = 0
    error: str | None = None
    held: bool = False               # 停下等人处理，流水线不再自动试
    due: bool = True                 # 到了重试时间

    def line(self) -> str:
        when = f"，{age(self.since)}" if self.since else ""
        tail = (f"；失败 {self.attempts} 次：{self.error}" if self.error else "") + ("；停下等人处理" if self.held else "" if self.due else "；等下次重试")
        return f"[{self.series} {self.period or '?'}] {self.stage}：{self.reason}{when}{tail}"


def age(t: datetime | None) -> str:
    if t is None:
        return "时间不详"
    s = (datetime.now(timezone.utc) - t).total_seconds()
    return f"已等 {s / 86400:.1f} 天" if s >= 86400 else f"已等 {s / 3600:.1f} 小时" if s >= 3600 else f"已等 {max(s, 0) / 60:.0f} 分钟"


def unfinished(conn) -> list[Task]:
    """库里没做完的：没入库的清单、待解析和解析失败的、各版本没做完的步骤、待切换的替代版本、缺的对比和信号、没标的时间指向。"""
    out: list[Task] = []
    for m, code, label, title, err, n, held, since in conn.execute(
            """SELECT manifest, coalesce(source_code, '?'), period_label, list_title, error, attempts, held, first_failed_at
               FROM ingest_failure WHERE resolved_at IS NULL ORDER BY first_failed_at""").fetchall():
        out.append(Task("入库", code, label, f"{title or ''}（{m}）", since, n, err, held=held))
    for code, label, title, status, n, err, retry, since in conn.execute(
            """SELECT s.crawl_config ->> 'code', d.period_label, d.list_title, d.status, d.attempts, d.last_error,
                      d.next_retry_at IS NULL OR d.next_retry_at <= now(), d.created_at
               FROM delivery d JOIN source s ON s.source_id = d.source_id
               WHERE d.status IN ('pending', 'failed', 'held', 'incomplete') ORDER BY d.created_at""").fetchall():
        held = status in ("held", "incomplete")
        out.append(Task("解析", code or "?", label, {"incomplete": "缺必需附件，等抓取补齐"}.get(status, title or ""), since, n, err,
                        held=held, due=retry))
    fails = {(v, s): (n, e) for v, s, n, e in conn.execute(
        "SELECT version_id, stage, attempts, last_error FROM version_stage WHERE status = 'failed'").fetchall()}
    for v in versions(conn):
        tag = "" if v.canonical else "（替代版本）"
        for s, why in v.missing.items():
            n, e = fails.get((v.version_id, s), (0, None))
            out.append(Task(ZH[s], v.series, v.period, why + tag, v.created_at, n, e))
        if not v.canonical:
            n, e = fails.get((v.version_id, "publish"), (0, None))
            out.append(Task("切换", v.series, v.period, "替代版本还没切换，查询用的仍是上一版", v.created_at, n, e))
    n = orientation_todo(conn)
    if n:
        out.append(Task("时间指向", "、".join(series_with("orientation")), None, f"{n} 句没有标注", None))
    return out + rule_changes(conn, {(t.series, t.period, t.stage) for t in out})


def rule_changes(conn, known: set[tuple]) -> list[Task]:
    """规则变了、已有结果要重算的：重点表述清单、对比依赖的规则、信号的阈值、核心表和标签。
    旧结果照常可查，重算写入之后换成新的。规则文件写坏了也在这里报出来，不拦别的。"""
    out: list[Task] = []

    def check(stage: str, series: str, fn) -> None:
        try:
            for period, why in fn():
                if (series, period, stage) not in known:
                    out.append(Task(stage, series, period, why, None))
        except (Exception, SystemExit) as e:
            out.append(Task(stage, series, None, "规则读不出来", None, 1, f"{type(e).__name__}: {e}"))

    def phrases():
        from analysis.phrases import load_phrases
        want = {(p["text"], p.get("category"), p.get("polarity"), p.get("note")) for p in load_phrases()}
        have = set(conn.execute("SELECT text, category, polarity, note FROM phrase").fetchall())
        n = len(want ^ have)
        return [(None, f"清单改了 {n} 处，要重建出现记录")] if n else []

    def aligned():
        from analysis.align_v6 import LEGACY_DEPS, deps
        old = {r[0] for r in conn.execute("SELECT comparison_id FROM comparison WHERE aligner = %s AND coalesce(deps, %s) <> %s",
                                          (ALIGNER, LEGACY_DEPS, deps())).fetchall()}
        n = sum(1 for p in pairs(conn) if p[7] in old)
        return [(None, f"对比的规则变了，{n} 组要重算")] if n else []

    def signalled():
        from analysis import signals as sig
        if not has_table(conn, "signal_status"):
            return []
        done = {r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT comparison_id, program, params FROM signal_status WHERE NOT params ? 'stale'").fetchall()}
        n = sum(1 for cid, *_ in sig.targets(conn)
                if cid in done and not sig.fresh(done[cid], sig.labels_stamp(sig.comparison_labels(conn, cid))))
        return [(None, f"信号的规则、核心表或标签变了，{n} 组要重算")] if n else []

    check("重点表述", "全部", phrases)
    check(ZH["align"], "全部", aligned)
    check(ZH["signals"], SIGNAL_SERIES, signalled)
    return out


def orientation_todo(conn) -> int:
    """含重点表述、还没有时间指向标注的句子数（分析项，不影响可读、可检索、可对比）。"""
    codes = series_with("orientation")
    if not codes:
        return 0
    runs = [r[0] for r in conn.execute(
        "SELECT max(run_id) FROM annotation_run WHERE task = 'phrase_orientation' GROUP BY annotator = 'rules_v1'").fetchall()]
    return conn.execute(
        f"""SELECT count(DISTINCT po.sentence_id) FROM phrase_occurrence po JOIN sentence s ON s.sentence_id = po.sentence_id
            JOIN {_working(conn)} w ON w.version_id = s.version_id JOIN document d ON d.document_id = w.document_id
            JOIN doc_series ds ON ds.series_id = d.series_id
            WHERE ds.code = ANY(%s) AND NOT EXISTS (
                SELECT 1 FROM annotation a WHERE a.sentence_id = po.sentence_id AND a.run_id = ANY(%s))""", (codes, runs)).fetchone()[0]


# ---------------------------------------------------------------------------
# 三项运行状态
# ---------------------------------------------------------------------------

def scans() -> dict[str, dict]:
    """各来源最近一次完整扫描列表页：云端（数据分支的克隆）和本机取新的。"""
    out: dict[str, dict] = {p.stem: {} for p in sorted(SOURCES_DIR.glob("*.toml"))}
    for where, base in (("云端", REMOTE_DIR / "state"), ("本机", STATE_DIR)):
        for f in sorted(Path(base).glob("*.scan.json")):
            r = json.loads(f.read_text(encoding="utf-8"))
            code = f.name[:-len(".scan.json")]
            if (r.get("last_ok_at") or "") >= (out.get(code, {}).get("last_ok_at") or ""):
                out[code] = {**r, "where": where}
    return out


def crawl_pending() -> list[tuple[str, dict]]:
    """抓取端没交付成的条目（云端和本机）：[(来源, 记录)]。"""
    out: dict[tuple[str, str], dict] = {}
    for base in (REMOTE_DIR / "state", STATE_DIR):
        for f in sorted(Path(base).glob("*.pending.json")):
            code = f.name[:-len(".pending.json")]
            seen_file = STATE_DIR / f"{code}.seen.json"
            seen = json.loads(seen_file.read_text(encoding="utf-8")) if seen_file.exists() else {}
            for url, r in json.loads(f.read_text(encoding="utf-8")).items():
                if url not in seen:
                    out[(code, url)] = r
    return [(code, {**r, "url": url}) for (code, url), r in sorted(out.items())]


def latest(conn) -> dict[str, dict]:
    """各系列在查询服务里最新可用到哪一期：可读、可检索、可对比。"""
    out: dict[str, dict] = {}
    for code in [p.stem for p in sorted(SERIES_DIR.glob("*.toml"))]:
        s = load_series(code)
        out[code] = {"可读": None, "可检索": None if s.get("chunk", True) else "不适用（数字表）",
                     "可对比": None if "align" in s.get("analysis", []) else "不适用"}
    for v in versions(conn):
        if not v.canonical or v.series not in out:
            continue
        o = out[v.series]
        if v.readable:
            o["可读"] = v.period
        if v.searchable and not str(o["可检索"]).startswith("不适用"):
            o["可检索"] = v.period
        if v.comparable and not str(o["可对比"]).startswith("不适用"):
            o["可对比"] = v.period
    return out


def status_lines(conn) -> list[str]:
    out = ["一、各来源最近一次完整扫描官网"]
    for code, r in scans().items():
        if not r:
            out.append(f"  {code}：没有记录")
        else:
            ok = datetime.fromisoformat(r["last_ok_at"]) if r.get("last_ok_at") else None
            out.append(f"  {code}：{ok.astimezone():%Y-%m-%d %H:%M}（{r['where']}）" if ok else f"  {code}：还没有成功过（{r['where']}）")
            if not r.get("ok", True):
                out[-1] += f"；最近一次失败：{r.get('last_error')}"
    for code, r in crawl_pending():
        out.append(f"  待重试 {code}：{r.get('title')}（第 {r.get('attempts')} 次，{r.get('reason')}）")
    tasks = unfinished(conn)
    live = [t for t in tasks if not t.held]
    out.append("二、没做完的任务")
    n_inbox = len(list(INBOX_MANIFEST.glob("*.jsonl"))) if INBOX_MANIFEST.exists() else 0
    if n_inbox:
        out.append(f"  收件箱里还有 {n_inbox} 份清单没入库")
    dated = [t for t in live if t.since]
    if dated:
        t = min(dated, key=lambda x: x.since)
        out.append(f"  最老的：{t.series} {t.period or '?'} {t.stage}，{age(t.since)}")
    out += [f"  {t.line()}" for t in live] or ["  没有"]
    held = [t for t in tasks if t.held]
    if held:
        out.append("  停下等人处理的：")
        out += [f"    {t.line()}" for t in held]
    out.append("三、各系列在查询服务里最新可用的期次")
    for code, o in latest(conn).items():
        out.append(f"  {code}：" + "，".join(f"{k} {v or '无'}" for k, v in o.items()))
    return out
