"""查漏报：宽口径里除核心层以外的方法，能不能抓到已知会没的指标。只读，在内存里做，不写库、不改文件。

  .venv/bin/python -m eval.signal_recall known             # 已知事件：核心指标往回连续 8 期以上、本期没有的
  .venv/bin/python -m eval.signal_recall drop --periods 10 --items 10 --seed 20261123
      # 造题：随机取几期、每期随机几个核心指标（上期和本期都有的），去掉本期全部命中句，看宽口径抓到几成

抓到：有一条宽口径信号（不靠 core）的数值就是上期核心指标命中的那个数值；或者是同一句上的断档、整块没了。
核心层自己当然抓得到，不算，这样才能代表表外指标的召回。
"""

from __future__ import annotations

import argparse
import random
import sys
from collections import Counter

from analysis.corpus import squeeze
from analysis.signals import FIRST_PERIOD, N_RUN, Engine, Signal, broad_by


def core_values(eng: Engine, key: str, period: str) -> set[tuple[int, int]]:
    """核心指标在这一期命中的数值 (句, 第几个)。"""
    it, text = eng.presence.items[("indicator", key)], eng.corpus.by_id(period)
    out = set()
    for sid in eng.presence.hit("indicator", key, period).sids:
        t = text[sid].text
        keep = [i for i, ch in enumerate(t) if not ch.isspace()]
        m = it.find(squeeze(t))
        at = keep[m.end() - 1]
        out |= {(sid, v.idx) for v in eng.metrics.at(period, sid) if v.start <= at < v.end}
    return out


def caught(signals: list[Signal], vals: set[tuple[int, int]], sids: list[int]) -> set[str]:
    out: set[str] = set()
    for s in signals:
        by = broad_by(s) - {"core"}
        if not by:
            continue
        if s.values & vals or (s.kind in ("gap", "section") and set(s.old) & set(sids)):
            out |= by
    return out


def known(eng: Engine) -> None:
    rows = []
    for (kind, key) in eng.presence.items:
        if kind != "indicator":
            continue
        for p in eng.corpus.periods:
            b = eng.corpus.prev(p)
            if p < FIRST_PERIOD or eng.presence.hit(kind, key, p).present or eng.presence.run(kind, key, b) < N_RUN:
                continue
            rows.append((p, key, b))
    cache: dict[str, list[Signal]] = {}
    hit = 0
    for p, key, b in sorted(rows):
        if p not in cache:
            cache[p] = eng.compute(*eng.comparison(p)).signals
        got = caught(cache[p], core_values(eng, key, b), eng.presence.hit("indicator", key, b).sids)
        hit += bool(got)
        print(p, key, "L", eng.presence.run("indicator", key, b), "、".join(sorted(got)) or "漏")
    print(f"已知事件 {len(rows)} 个，宽口径（不靠 core）抓到 {hit} 个；2019Q4 起 {sum(r[0] >= '2019Q4' for r in rows)} 个")


def drop(eng: Engine, n_period: int, n_item: int, seed: int) -> None:
    rnd = random.Random(seed)
    ps = sorted(rnd.sample([p for p in eng.corpus.periods if p >= FIRST_PERIOD], n_period))
    total, hit, number, by, miss = 0, 0, 0, Counter(), []
    for p in ps:
        b = eng.corpus.prev(p)
        cand = [k for kind, k in eng.presence.items if kind == "indicator" and eng.presence.hit(kind, k, p).present
                and eng.presence.hit(kind, k, b).present]
        for key in sorted(rnd.sample(cand, min(n_item, len(cand)))):
            e = eng.overlay(p, set(eng.presence.hit("indicator", key, p).sids))
            got = caught(e.compute(*e.comparison(p)).signals, core_values(eng, key, b), eng.presence.hit("indicator", key, b).sids)
            total += 1
            hit += bool(got)
            number += bool(got & {"claim", "group"})                 # 整句删掉时话题断常跟着亮，另看只靠数字的方法抓到几道
            by.update(got)
            if not got:
                miss.append((p, key, eng.presence.run("indicator", key, b)))
    print(f"种子 {seed}，期次 {'、'.join(ps)}")
    print(f"造题 {total} 道，宽口径（不靠 core）抓到 {hit} 道（{hit / max(total, 1):.0%}），其中 claim 或 group 抓到 {number} 道；各方法 {dict(by)}")
    for m in miss:
        print("  漏", *m)


def main(argv: list[str] | None = None) -> int:
    from rag.tools import connect
    ap = argparse.ArgumentParser(description="信号查漏报")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("known")
    p = sub.add_parser("drop")
    p.add_argument("--periods", type=int, default=10)
    p.add_argument("--items", type=int, default=10)
    p.add_argument("--seed", type=int, default=20261123)
    args = ap.parse_args(argv)
    with connect() as conn:
        eng = Engine(conn)
        known(eng) if args.cmd == "known" else drop(eng, args.periods, args.items, args.seed)
    return 0


if __name__ == "__main__":
    sys.exit(main())
