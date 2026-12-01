"""整期对齐层面的评估：在金标准涉及的每组对比上实际跑一遍 align_v6，看金标准句对最后有没有被配上，
并与库里已有的 align_v4 / align_v5 结果对比。

和 eval/align_eval.py 的区别：那边只看“单独给这一对打分，分对没有”；这里句子之间要竞争（一句只能配一个，
拆分 / 合并除外），候选生成也可能漏掉，所以更接近真实效果。
默认用只拿训练集拟合的模型（align_v6_model.train.json），测试集上的数字才是没见过的数据上的表现。
“配上了”的判断：match = 'paired'（旧对齐器的行按 change_type 推出，见 analysis.align.MATCH_SQL）。
另外打印分类层的结果：金标准正例里判成 data_update 的有多少、其中金标准子类型也是 data_update 的有多少。

  .venv/bin/python -m eval.align_v6_eval [--mode hungarian|greedy] [--model eval/align_v6_model.json]
"""

from __future__ import annotations

import argparse
import os
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
import psycopg

from analysis.align import MATCH_SQL
from analysis.align_features import EMBED_MODEL
from analysis.align_v6 import PairContext, Scorer, align_v6
from eval.align_gold import require_embeddings, resolve_gold

HERE = Path(__file__).resolve().parent
BASELINES = ("align_v4", "align_v5")


def prf(y, p):
    y, p = np.asarray(y), np.asarray(p)
    tp = int(((y == 1) & (p == 1)).sum())
    pr, rc = tp / max(int(p.sum()), 1), tp / max(int(y.sum()), 1)
    return float((y == p).mean()), pr, rc, (2 * pr * rc / (pr + rc) if pr + rc else 0.0)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", default="hungarian", choices=["hungarian", "greedy"])
    ap.add_argument("--model", default=str(HERE / "align_v6_model.train.json"))
    args = ap.parse_args()
    scorer = Scorer(Path(args.model))
    conn = psycopg.connect(dbname=os.environ.get("PGDATABASE", "policydb"))
    cur = conn.cursor()
    gold, ver = resolve_gold(cur)
    require_embeddings(cur, set(ver.values()), EMBED_MODEL)
    cur.execute("SELECT text FROM phrase")
    phrases = [r[0] for r in cur.fetchall()]
    groups = defaultdict(list)
    for g in gold:
        groups[(ver[g["new_sentence_id"]], ver[g["old_sentence_id"]])].append(g)
    res = []
    for nv, ov in sorted(groups):
        base = []
        for aligner in BASELINES:
            cur.execute(f"""SELECT sc.new_sentence_id, sc.old_sentence_id FROM sentence_change sc
                            JOIN comparison c ON c.comparison_id = sc.comparison_id
                            WHERE c.aligner = %s AND c.new_version_id = %s AND c.base_version_id = %s
                              AND {MATCH_SQL} = 'paired'""", (aligner, nv, ov))
            base.append(set(cur.fetchall()))
        changes, _ = align_v6(PairContext.build(cur, nv, ov), phrases, scorer, args.mode)
        v6 = {(c["new"].id, c["old"].id): c for c in changes if c["match"] == "paired"}
        for g in groups[(nv, ov)]:
            k = (g["new_sentence_id"], g["old_sentence_id"])
            res.append((g, int(k in base[0]), int(k in base[1]), int(k in v6), v6.get(k)))
    print(f"模型 {Path(args.model).name}，分配方式 {args.mode}\n")
    for split in ("test", "train", None):
        rs = [r for r in res if split is None or r[0]["split"] == split]
        y = [r[0]["label"] for r in rs]
        print(f"【{split or '全部'}】{len(rs)} 对")
        for name, k in (("v4", 1), ("v5", 2), ("v6", 3)):
            a, p, r, f = prf(y, [x[k] for x in rs])
            print(f"  {name}  准确率 {a:.3f}  精确率 {p:.3f}  召回率 {r:.3f}  F1 {f:.3f}")
    print("\n【测试集】按来源（v4 → v5 → v6 准确率）")
    for cat in "ABCD":
        rs = [r for r in res if r[0]["split"] == "test" and r[0]["category"] == cat]
        if not rs:
            continue
        y = np.array([r[0]["label"] for r in rs])
        acc = [np.mean(np.array([r[k] for r in rs]) == y) for k in (1, 2, 3)]
        print(f"  {cat}  n={len(rs):<3} v4 {acc[0]:.3f} → v5 {acc[1]:.3f} → v6 {acc[2]:.3f}")

    print("\n【分类层】金标准正例里，v6 配上的句对按 content / placement 分")
    pos = [r for r in res if r[0]["label"] == 1 and r[4] is not None]
    print("  " + "，".join(f"{k} {v}" for k, v in Counter((r[4]["content"] or "待分类") for r in pos).most_common()))
    print("  " + "，".join(f"{k} {v}" for k, v in Counter(r[4]["placement"] for r in pos).most_common()))
    du = [r for r in pos if r[4]["content"] == "data_update"]
    print(f"  判为 data_update {len(du)} 对，其中金标准子类型也是 data_update {sum(r[0]['subtype'] == 'data_update' for r in du)}，"
          f"是 substantive 的 {sum(r[0]['subtype'] == 'substantive' for r in du)}")
    missed = [r for r in pos if r[0]["subtype"] == "data_update" and r[4]["content"] != "data_update"]
    print(f"  金标准 data_update 而 v6 没判的 {len(missed)} 对（会显示成改写，带 slot_diff / text_diff）")

    wrong = [(r[0]["id"], r[0]["label"]) for r in res if r[0]["split"] == "test" and r[3] != r[0]["label"]]
    print(f"\n测试集 v6 错判 {len(wrong)} 对：{wrong}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
