"""信号查询（只读）：少了什么、断了什么、反了什么，三个口径；核心指标和提法的逐期出现；一条信号的证据。

信号由 analysis/signals.py 算好存在库里（migrations/013），这里只查，不现算。
  strict     核心层往回连续 8 期以上，或数值反转：对外展示、统计
  confirmed  严，加上宽口径里 Agent 判“没了”而且程序复核通过的：写报告、研究
  broad      几种方法的并集，大部分是误报，只给 Agent 筛，不能用来统计
"""

from __future__ import annotations

from datetime import date

from analysis.rewrite_labels import comparison_labels
from analysis.signals import FIRST_PERIOD, METHODS, PROGRAM, fresh, labels_stamp
from rag import tools
from rag.tools import QueryError

SCOPES = ("strict", "confirmed", "broad")
KINDS = ("silent", "gap", "flip", "section", "table")
MODES = ("items", "count", "presence")
KIND_ZH = {"silent": "沉默", "gap": "断档", "flip": "方向反转", "section": "小节没了", "table": "表格没了"}
NOTE = "信号是规则筛出来的，不是结论：下结论前用 read 读新旧原句；断档看 in_mpc（例会仍有）"
NO_TABLE = "信号还没入库：请用户执行 migrations/013_change_signal.sql，再运行 python -m analysis.signals run"
RUN = "请用户运行 python -m analysis.signals run"
PRESENCE_ITEMS = 3
_COLS = """signal_id, signal_key, comparison_id, kind, methods, period, base_period, published_at, old_sentence_ids, new_sentence_ids,
           group_key, section, layer, domestic, rotating, item_key, clause, metric_names, category, basis_old, basis_new,
           literal_old, literal_new, unit, direction_old, direction_new, l, k, l_strict, k_strict, chain_l, first_period,
           reworded, seasonal, merged_to, in_mpc, moved_to, excerpt, detail, verdict, verdict_reason, check_status, check_detail,
           verdict_annotator, verdict_run"""


def ready(conn) -> None:
    if conn.execute("SELECT to_regclass('signal_status')").fetchone()[0] is None:
        raise QueryError(NO_TABLE)


def status_of(conn, cid: int) -> str | None:
    """这组对比算过而且是当前规则版本返回 None，否则返回原因。"""
    if conn.execute("SELECT to_regclass('signal_status')").fetchone()[0] is None:
        return NO_TABLE
    row = conn.execute("SELECT program, params FROM signal_status WHERE comparison_id = %s", (cid,)).fetchone()
    if row is None:
        return f"这组对比的信号还没算，{RUN}"
    if row[0] != PROGRAM:
        return f"信号是旧规则 {row[0]} 算的，{RUN}"
    stamp = labels_stamp(comparison_labels(conn, cid))
    if not fresh(row, stamp):
        return f"这组对比的信号参数、核心表或标签已变更，{RUN}"
    return None


def _list(value, allowed: tuple, name: str) -> list[str]:
    out = [x.strip() for x in (value if isinstance(value, list) else str(value).replace(",", "|").split("|")) if x.strip()]
    bad = [x for x in out if x not in allowed]
    if bad:
        raise QueryError(f"{name} 只能是：{'、'.join(allowed)}；收到 {'、'.join(bad)}")
    return out


def _cutoff(as_of: str | None) -> date | None:
    if not as_of:
        return None
    try:
        return date.fromisoformat(str(as_of))
    except ValueError:
        raise QueryError(f"as_of 要写成日期，如 2024-12-31，收到 {as_of!r}") from None


def _where(series, period, period_from, period_to, against, kind, methods, section, contains, min_l, min_k, as_of) -> tuple[str, dict]:
    if against not in ("prev", "yoy"):
        raise QueryError("against 只能是 prev（相邻期）或 yoy（同比）")
    where, prm = ["series = %(series)s", "compare_type = %(against)s"], {"series": series, "against": against}
    if period:
        period_from = period_to = period
    for name, op, v in (("period_from", ">=", period_from), ("period_to", "<=", period_to)):
        if v:
            prm[name] = tools.parse_period(v)[1]
            where.append(f"period_start {op} %({name})s")
    if kind:
        prm["kind"] = _list(kind, KINDS, "kind")
        where.append("kind = ANY(%(kind)s)")
    if methods:
        prm["methods"] = _list(methods, METHODS, "methods")
        where.append("methods && %(methods)s")
    if section:
        prm["section"] = section
        where.append("strpos(coalesce(section, ''), %(section)s) > 0")
    if contains:
        prm["contains"] = [f"%{x.strip()}%" for x in str(contains).split("|") if x.strip()]
        where.append("""(item_key ILIKE ANY(%(contains)s) OR clause ILIKE ANY(%(contains)s) OR excerpt ILIKE ANY(%(contains)s)
                         OR array_to_string(metric_names, ' ') ILIKE ANY(%(contains)s))""")
    for name, v in (("l", min_l), ("k", min_k)):
        if v is not None:
            prm[f"min_{name}"] = int(v)
            where.append(f"{name} >= %(min_{name})s")
    if as_of:
        prm["as_of"] = _cutoff(as_of)
        where.append("(published_at AT TIME ZONE 'Asia/Shanghai')::date <= %(as_of)s")
    return " AND ".join(where), prm


def signals(conn, period: str | None = None, period_from: str | None = None, period_to: str | None = None, scope: str = "strict",
            kind: str | None = None, methods: str | None = None, section: str | None = None, contains: str | None = None,
            min_l: int | None = None, min_k: int | None = None, against: str = "prev", as_of: str | None = None,
            mode: str = "items", series: str = "pbc_mpr", limit: int = 20, offset: int = 0) -> dict:
    """少了什么、断了什么、反了什么。mode：items 明细 / count 各期条数（只支持 strict、confirmed）/ presence 核心指标或提法逐期有没有。"""
    if scope not in SCOPES:
        raise QueryError(f"scope 只能是：{'、'.join(SCOPES)}")
    if mode not in MODES:
        raise QueryError(f"mode 只能是：{'、'.join(MODES)}")
    if series != "pbc_mpr":
        raise QueryError("信号只做执行报告 pbc_mpr；例会新闻稿不做")
    ready(conn)
    if mode == "presence":
        return presence(conn, contains, period or period_from, period or period_to, as_of)
    if mode == "count" and scope == "broad":
        raise QueryError("宽口径不能统计：大部分是误报，只给 Agent 筛。统计、比例用 scope=\"strict\" 或 \"confirmed\"")
    where, prm = _where(series, period, period_from, period_to, against, kind, methods, section, contains, min_l, min_k, as_of)
    note = [NOTE]
    if period:
        note += _not_ready(conn, period, against)
    if scope == "confirmed":
        note += _unscreened(conn, period, against)
    if mode == "count":
        return _count(conn, scope, where, prm, note)
    limit, offset = max(1, min(int(limit), 50)), max(0, int(offset))
    total = conn.execute(f"SELECT count(*) FROM signal_{scope} WHERE {where}", prm).fetchone()[0]
    cur = conn.execute(
        f"""SELECT {_COLS} FROM signal_{scope} WHERE {where}
            ORDER BY period_start DESC, ('core' = ANY(methods) AND l >= 8) DESC, l DESC, k DESC, signal_key
            LIMIT {limit} OFFSET {offset}""", prm)
    rows = [dict(zip([d.name for d in cur.description], r, strict=True)) for r in cur.fetchall()]
    labels = {cid: comparison_labels(conn, cid) for cid in {r["comparison_id"] for r in rows}}
    items = [_item(conn, r, as_of, labels[r["comparison_id"]]) for r in rows]
    ids = [x for r in rows for x in [*r["old_sentence_ids"][:3], *r["new_sentence_ids"][:3]]]
    cites = tools.sentence_cites(conn, ids)
    for it, r in zip(items, rows, strict=True):
        it["old"] = [{"sentence_id": s, "cite": cites[s]["cite"]} for s in r["old_sentence_ids"][:3] if s in cites]
        it["new"] = [{"sentence_id": s, "cite": cites[s]["cite"]} for s in r["new_sentence_ids"][:3] if s in cites]
    return {"scope": scope, "total": total, "items": items, "next_offset": offset + len(items) if offset + len(items) < total else None,
            "note": note}


def _arrow(d: int | None) -> str:
    return {1: "↑", -1: "↓"}.get(d or 0, "")


def _change(r: dict) -> str:
    """一句话写出变化：旧值 → 新值，或断掉的分句。"""
    name = r["item_key"] or (r["metric_names"][0] if r["metric_names"] else "")
    if r["kind"] == "flip":
        return r["excerpt"]
    if r["kind"] in ("section", "table"):
        return f"{KIND_ZH[r['kind']]}：{r['clause']}"
    if r["kind"] == "gap":
        return f"「{r['clause'] or r['excerpt']}」没了"
    old = f"{r['basis_old'] or ''}{_arrow(r['direction_old'])}{r['literal_old'] or ''}" + \
        (r["unit"] or "" if (r["unit"] or "") not in (r["literal_old"] or "") else "")
    fate = (r["detail"].get("group") or {}).get("fate")
    to = f"换比较基准（{r['basis_old'] or '未写'} → {r['basis_new'] or '未写'}）" if fate == "rebased" else "没了"
    return f"{name} {old} → {to}".strip()


def _item(conn, r: dict, as_of: str | None, labels: dict) -> dict:
    out = {"signal_key": r["signal_key"], "period": r["period"], "base_period": r["base_period"], "kind": KIND_ZH[r["kind"]],
           "methods": r["methods"], "item": r["item_key"], "change": _change(r), "l": r["l"], "k": r["k"],
           "since": r["first_period"], "section": r["section"], "layer": r["layer"], "excerpt": r["excerpt"]}
    if r["l_strict"] is not None:
        out["l_strict"], out["k_strict"] = r["l_strict"], r["k_strict"]
    for k in ("chain_l", "merged_to", "moved_to"):
        if r[k]:
            out[k] = r[k]
    for k in ("reworded", "seasonal", "in_mpc", "rotating"):
        if r[k]:
            out[k] = True
    if not r["domestic"]:
        out["domestic"] = False
    if r["verdict"]:
        out["verdict"] = {"verdict": r["verdict"], "reason": r["verdict_reason"], "check": r["check_status"],
                          "check_detail": r["check_detail"], "source": f"模型 {r['verdict_annotator']}，run {r['verdict_run']}"}
    if r["item_key"] and "core" in r["methods"]:
        out["later"] = _later(conn, r, as_of)
    if r["group_key"] and r["old_sentence_ids"]:
        lb = next((labels[(r["old_sentence_ids"][0], n)] for n in r["new_sentence_ids"] if (r["old_sentence_ids"][0], n) in labels), None)
        if lb:
            out["label"] = {"verdict": lb.verdict, "basis": lb.basis, "source": lb.source}
    return out


def _later(conn, r: dict, as_of: str | None) -> str:
    """之后哪一期又出现：查询时现查，是发布当时不知道的未来信息。"""
    row = conn.execute(
        """SELECT d.period_label FROM signal_presence p JOIN document d ON d.canonical_version_id = p.version_id
           JOIN document n ON n.period_label = %s AND n.series_id = d.series_id
           WHERE p.item_key = %s AND p.item_kind = %s AND p.series = 'pbc_mpr' AND p.present AND d.period_start > n.period_start
             AND (%s::date IS NULL OR (d.published_at AT TIME ZONE 'Asia/Shanghai')::date <= %s::date)
           ORDER BY d.period_start LIMIT 1""",
        (r["period"], r["item_key"], "phrase" if r["kind"] == "gap" else "indicator", as_of, as_of)).fetchone()
    return f"{row[0]} 又有（未来信息）" if row else "之后没有再出现"


def _not_ready(conn, period: str, against: str) -> list[str]:
    p, _ = tools.parse_period(period)
    if p < FIRST_PERIOD:
        return [f"信号只算 {FIRST_PERIOD} 起的执行报告，{p} 不在范围内"]
    row = conn.execute(
        """SELECT c.comparison_id FROM comparison c JOIN document n ON n.canonical_version_id = c.new_version_id
           JOIN doc_series ds ON ds.series_id = n.series_id
           WHERE ds.code = 'pbc_mpr' AND n.period_label = %s AND c.compare_type = %s AND c.aligner = %s
           ORDER BY c.created_at DESC LIMIT 1""", (p, against, tools.ALIGNER)).fetchone()
    if row is None:
        return [f"没有 {p}（{against}）的对比"]
    why = status_of(conn, row[0])
    return [why] if why else []


def _unscreened(conn, period: str | None, against: str) -> list[str]:
    if not period:
        return ["确认口径里，没筛过的期只含严口径"]
    p, _ = tools.parse_period(period)
    n = conn.execute("SELECT count(*) FROM change_signal_v WHERE period = %s AND compare_type = %s AND verdict IS NOT NULL",
                     (p, against)).fetchone()[0]
    return [] if n else [f"{p} 的宽口径信号还没筛过，只含严口径"]


def _count(conn, scope: str, where: str, prm: dict, note: list[str]) -> dict:
    rows = conn.execute(
        f"""SELECT period, min((published_at AT TIME ZONE 'Asia/Shanghai')::date),
                   count(*) FILTER (WHERE kind = 'silent' AND 'core' = ANY(methods) AND l >= 8),
                   count(*) FILTER (WHERE kind = 'gap' AND 'core' = ANY(methods) AND l >= 8),
                   count(*) FILTER (WHERE 'flip_value' = ANY(methods)),
                   count(*) FILTER (WHERE NOT (('core' = ANY(methods) AND l >= 8) OR 'flip_value' = ANY(methods)))
            FROM signal_{scope} WHERE {where} GROUP BY period ORDER BY period""", prm).fetchall()
    name = ("period", "published", "核心沉默", "核心断档", "数值反转", "筛出来的")
    keep = 6 if scope == "confirmed" else 5
    return {"scope": scope, "mode": "count", "periods": [dict(zip(name[:keep], r[:keep], strict=True)) for r in rows],
            "note": [*note, "没有列出的期：这个口径下没有信号，或还没算（看 analysis.signals status）"]}


def presence(conn, contains: str | None, period_from: str | None, period_to: str | None, as_of: str | None) -> dict:
    """核心指标、提法逐期有没有和原文片段。画“一直有、突然没了”的图用它。"""
    if not contains:
        raise QueryError("mode=\"presence\" 要用 contains 写指标名或提法，几个用 | 隔开")
    cutoff = _cutoff(as_of)
    terms = [x.strip() for x in contains.split("|") if x.strip()]
    keys = conn.execute(
        "SELECT DISTINCT item_kind, item_key FROM signal_presence WHERE series = 'pbc_mpr' ORDER BY item_key, item_kind"
    ).fetchall()
    if not keys:
        raise QueryError(f"出现矩阵还没算，{RUN}")
    pick = []
    for term in terms:
        matches = [k for k in keys if k[1] == term] or [k for k in keys if term in k[1]]
        pick.extend(k for k in matches if k not in pick)
    if not pick:
        raise QueryError(f"核心表里没有“{contains}”。可查的：" + "、".join(sorted(k[1] for k in keys)))
    more = [k[1] for k in pick[PRESENCE_ITEMS:]]
    lo = tools.parse_period(period_from)[1] if period_from else None
    hi = tools.parse_period(period_to)[1] if period_to else None
    out = []
    for kind, key in pick[:PRESENCE_ITEMS]:
        rows = conn.execute(
            """SELECT d.period_label, p.present, p.sentence_ids, p.excerpt FROM signal_presence p
               JOIN document d ON d.canonical_version_id = p.version_id
               WHERE p.item_kind = %s AND p.item_key = %s AND p.series = 'pbc_mpr'
                 AND (%s::date IS NULL OR d.period_start >= %s::date) AND (%s::date IS NULL OR d.period_start <= %s::date)
                 AND (%s::date IS NULL OR (d.published_at AT TIME ZONE 'Asia/Shanghai')::date <= %s::date)
               ORDER BY d.period_start""", (kind, key, lo, lo, hi, hi, cutoff, cutoff)).fetchall()
        out.append({"item": key, "kind": "指标" if kind == "indicator" else "提法",
                    "present": f"{sum(r[1] for r in rows)} / {len(rows)} 期",
                    "periods": [{"period": p, "present": ok, **({"sentence_ids": ids[:3], "excerpt": ex} if ok else {})}
                                for p, ok, ids, ex in rows]})
    return {"mode": "presence", "items": out, **({"more": more} if more else {}),
            "note": ["按 config/dict/indicators.toml、silence_phrases.toml 的正则在原文里查；指标不含“世界经济”一节"]}


def signal_evidence(conn, signal_key: str) -> dict:
    """一条信号的证据：旧句、配对句、本期最接近的 3 句、同名句子、过去 8 期、同季度例会。"""
    from analysis.signal_review import Evidence, fetch
    ready(conn)
    rows = fetch(conn, "signal_key = %s", (signal_key,))
    if not rows:
        raise QueryError(f"没有信号 {signal_key}；signal_key 从 signals 的结果里照抄")
    return {**Evidence(conn).of(rows[0]), "note": NOTE}
