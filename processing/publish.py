"""切换：替代版本（document.pending_version_id）的切块、向量、画像都齐了，就换成在用版本。

一份文件一个事务：改 canonical_version_id 和元数据 → 算它和上一期、去年同期、后一期、后一年同期的对比 → 算这些对比的信号。
任何一步出错就整个回滚，查询继续用上一版，原因记在 version_stage（stage = 'publish'），下次运行再试。
提交之前，别的连接看到的一直是上一版和它的对比、信号；提交那一刻一起换过来。
之后各期的信号要往回数到这一期，标成要重算（analysis.signals 这一步补算）；重算之前仍可查旧的。

没有在用版本的新文件不经过这里：解析完就可读，切块、对比在后面的步骤补上。
数字表系列（pbc_ops）没有切块和对比，数值表入库校验过就切换。

用法：
  .venv/bin/python -m processing.publish            # 能切换的都切换
  .venv/bin/python -m processing.publish --dry-run  # 只列出还差什么
退出码：0 正常（包括还差条件、没切换的）；3 有切换出错的；其他非 0 是没法继续。
"""

from __future__ import annotations

import argparse
import os
import sys
from functools import lru_cache

import psycopg

from fetcher.common import EXIT_PARTIAL, series_with, single_writer
from . import progress

META_SQL = """title = coalesce(pending_meta ->> 'title', title), doc_type = pending_meta ->> 'doc_type', level = pending_meta ->> 'level',
    issued_date = (pending_meta ->> 'issued_date')::date, published_at = (pending_meta ->> 'published_at')::timestamptz,
    canonical_url = coalesce(pending_meta ->> 'canonical_url', canonical_url),
    attrs = attrs || coalesce(pending_meta -> 'attrs', '{}'::jsonb)"""


class NotReady(Exception):
    """条件没齐：不算出错，等下次。"""


@lru_cache(maxsize=1)
def scorer():
    from analysis.align_v6 import Scorer
    return Scorer()


def involved(conn, version_id: int) -> list[tuple]:
    """在用版本之间该有的对比里，和这个版本有关的（它是本期或上期）。"""
    return [p for p in progress.pairs(conn) if version_id in (p[0], p[1])]


def align(conn, series: str, version_id: int) -> list[int]:
    """补齐和这个版本有关的对比，返回对比编号。缺一组都不切换；对面那一期自己还差向量、画像的除外
    （它本来就没有对比，等它做完再算，不拦这一期）。"""
    from analysis import align as base
    from analysis.align_v6 import ALIGNER, LEGACY_DEPS, deps, make_fn, ready
    base.run(conn, [series], aligner=ALIGNER, fn=make_fn(scorer()), verbose=True, ready=ready, deps=deps(),
             legacy=LEGACY_DEPS)
    now = involved(conn, version_id)
    with conn.cursor() as cur:
        lack = [f"{label} 对 {base_label}" for v, b, _t, _c, label, base_label, _s, cid in now
                if cid is None and ready(cur, v) and ready(cur, b)]
    if lack:
        raise RuntimeError("对比没算出来：" + "、".join(lack))
    return [p[7] for p in now if p[7] is not None]


def signals(conn, cids: list[int]) -> int:
    """算这几组对比的信号。没有信号表（013 没执行）就跳过。"""
    from analysis import signals as sig
    if not progress.has_table(conn, "change_signal"):
        return 0
    eng = sig.Engine(conn)
    sig.write_presence(conn, eng)
    n = 0
    for cid, new, old, _ctype in sig.targets(conn):
        if cid in cids:
            sig.write(conn, eng.compute(cid, new, old))
            n += 1
    return n


def publish(conn, doc_id: int, version_id: int) -> str:
    """切换一份文件，返回一句说明。条件没齐抛 NotReady；出错抛出原来的异常（事务已回滚）。"""
    with conn.transaction():
        row = conn.execute(
            """SELECT d.pending_version_id, d.canonical_version_id, ds.code, d.period_label, d.period_start
               FROM document d JOIN doc_series ds ON ds.series_id = d.series_id WHERE d.document_id = %s FOR UPDATE OF d""",
            (doc_id,)).fetchone()
        if row is None or row[0] != version_id:
            raise NotReady("替代版本刚被更新的交付换掉了")
        _, old, code, period, start = row
        v = next(x for x in progress.versions(conn, code, period) if x.version_id == version_id)
        if not v.inputs_ready:
            raise NotReady("还差 " + "，".join(f"{progress.ZH[k]}（{w}）" for k, w in v.missing.items()))
        conn.execute(f"""UPDATE document SET {META_SQL}, canonical_version_id = %s, canonical_since = now(), pending_version_id = NULL,
                             pending_meta = NULL, pending_since = NULL WHERE document_id = %s""", (version_id, doc_id))
        cids = align(conn, code, version_id) if code in series_with("align") else []
        n = signals(conn, cids) if code == progress.SIGNAL_SERIES else 0
        stale = progress.mark_signals_stale(conn, code, start, f"{code} {period} 换了正文版本", cids)
        progress.done(conn, version_id, "publish")
    return (f"{code} {period}：版本 {old} → {version_id}，对比 {len(cids)} 组，信号 {n} 组" +
            (f"；之后 {stale} 组信号标为要重算" if stale else ""))


def pending(conn) -> list[tuple]:
    return conn.execute(
        """SELECT d.document_id, d.pending_version_id, ds.code, d.period_label FROM document d
           JOIN doc_series ds ON ds.series_id = d.series_id WHERE d.pending_version_id IS NOT NULL
           ORDER BY d.period_start, d.document_id""").fetchall()


def run(conn) -> int:
    failed = 0
    todo = pending(conn)
    for doc_id, vid, code, period in todo:
        try:
            print("✓ " + publish(conn, doc_id, vid), flush=True)
        except NotReady as e:
            print(f"· {code} {period}：没有切换，查询仍用上一版：{e}", flush=True)
        except psycopg.OperationalError:
            raise
        except Exception as e:
            failed += 1
            n = progress.fail(conn, vid, "publish", f"{type(e).__name__}: {e}")
            print(f"✗ {code} {period}：切换出错（第 {n} 次），已回滚，查询仍用上一版：{type(e).__name__}: {e}", file=sys.stderr, flush=True)
    if not todo:
        print("没有等着切换的替代版本")
    return EXIT_PARTIAL if failed else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="替代版本做完了就切换成在用版本")
    ap.add_argument("--dry-run", action="store_true", help="只列出还差什么")
    args = ap.parse_args(argv)
    with psycopg.connect(dbname=os.environ.get("PGDATABASE", "policydb"), autocommit=True) as conn:
        if not progress.migrated(conn):
            raise SystemExit("库里没有处理进度表：" + progress.MIGRATION)
        if args.dry_run:
            for _d, vid, code, period in pending(conn):
                v = next(x for x in progress.versions(conn, code, period) if x.version_id == vid)
                print(f"{code} {period}（版本 {vid}）：" + ("，".join(f"{progress.ZH[k]}：{w}" for k, w in v.missing.items()) or "可以切换"))
            return 0
        with single_writer("processing.publish"):
            return run(conn)


if __name__ == "__main__":
    sys.exit(main())
