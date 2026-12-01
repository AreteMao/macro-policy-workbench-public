"""给用户判的抽样表：rag/output/signal_review.csv。严口径核心信号全部，加宽口径随机一批（固定种子）。只读库，信号在内存里现算。

  .venv/bin/python -m eval.signal_review_csv --broad 70 --seed 20261123

每条给报告期、类型、methods、旧句、本期最近三句；两列留空给人填：“真没了吗”（是 / 否 / 换了写法）、“值不值得看”（0 / 1 / 2）。
"""

from __future__ import annotations

import argparse
import csv
import random
import sys
from pathlib import Path

from analysis.rewrite_hints import REPO
from analysis.signal_review import ROW_COLS, Evidence
from analysis.signals import FIRST_PERIOD, N_RUN, Engine, Signal, broad_by

OUT = REPO / "rag" / "output" / "signal_review.csv"
KIND = {"silent": "沉默", "gap": "断档", "flip": "反转", "section": "小节没了", "table": "表格没了"}


def row_of(s: Signal) -> dict:
    r = {c: getattr(s, c, None) for c in ROW_COLS}
    r.update(signal_key=s.key, methods=sorted(s.methods), old_sentence_ids=s.old, new_sentence_ids=s.new, compare_type="prev",
             series="pbc_mpr")
    return r


def main(argv: list[str] | None = None) -> int:
    from rag.tools import connect
    ap = argparse.ArgumentParser()
    ap.add_argument("--broad", type=int, default=70)
    ap.add_argument("--seed", type=int, default=20261123)
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args(argv)
    with connect() as conn:
        eng = Engine(conn)
        core: list[Signal] = []
        broad: list[Signal] = []
        for p in eng.corpus.periods:
            if p < FIRST_PERIOD:
                continue
            for s in eng.compute(*eng.comparison(p)).signals:
                if "core" in s.methods and s.l >= N_RUN:
                    core.append(s)
                elif broad_by(s) and s.kind != "flip":            # 数值反转是严口径，另一回事；疑似反转不是“没了”
                    broad.append(s)
        pick = sorted(random.Random(args.seed).sample(sorted(broad, key=lambda s: s.key), args.broad), key=lambda s: (s.period, s.key))
        ev = Evidence(conn, engine=eng)
        rows = []
        for tier, lst in (("严", sorted(core, key=lambda s: (s.period, s.item_key or ""))), ("宽", pick)):
            for s in lst:
                r = row_of(s)
                old = " ".join(eng.corpus.by_id(s.base_period)[o].text for o in s.old[:2])
                near = ev.near(r)
                rows.append([s.key, s.period, tier, KIND[s.kind], "、".join(sorted(broad_by(s) or s.methods)), s.item_key or "、".join(s.metric_names[:1]),
                             s.l, s.k, s.clause if s.kind in ("gap", "section", "table") else s.excerpt, old,
                             *[f"[{n['sentence_id']}] {n['text']}" for n in near] + [""] * (3 - len(near)), "", ""])
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["signal_key", "报告期", "口径", "类型", "methods", "指标或提法", "往回连续期数L", "过去8期K", "没了的内容", "旧句",
                    "本期最近句1", "本期最近句2", "本期最近句3（句向量）", "真没了吗（是/否/换了写法）", "值不值得看（0/1/2）"])
        w.writerows(rows)
    print(f"严 {len(core)} 条，宽随机 {len(pick)} 条（总体 {len(broad)} 条，种子 {args.seed}），写到 {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
