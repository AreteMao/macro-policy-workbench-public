"""抽样候选句对，用于标注对齐金标准。

只取相邻期对比（align_v4，当前版本），去掉原样相同的句子（norm_hash 相同，太容易）。四类来源：
（2026-11 起 norm_hash 是 v2 口径：1.2 与 12 不再相同；字面相似度里的屏蔽改用句子画像的占位，见 processing/slots.py）
  A v4_modified   v4 判为改写的句对，按字面相似度分档抽：检验 v4 的配对对不对
  B v4_miss       v4 判为一删一增、但语义最近邻余弦 ≥ 0.6 的句对：可能被漏掉的改写
  C semantic_alt  v4 已配对，但本期句的语义最近邻是另一句（余弦 ≥ 0.7）：v4 可能配错了对象
  D boundary_neg  语义相似度 0.55–0.75、既不是 v4 配对也不是最近邻：边界上的反例
每类按年代配额（2001–2004 / 2005–2015 / 2016–2026 ≈ 15% / 40% / 45%）。
按对比组（期次）划分训练集 / 测试集，约 30% 的期次留作测试，同一期的句子不会两边都有。

输出：
  eval/align_candidates.jsonl   全部信息（来源、分数、句子 ID），分析用
  eval/to_label.jsonl           只有两句话和章节，打乱顺序，给标注者看

用法：.venv/bin/python eval/sample_candidates.py
"""

from __future__ import annotations

import hashlib
import json
import random
from pathlib import Path

import numpy as np
import psycopg
from rapidfuzz import fuzz

from analysis.align import CONTENT_SQL, MATCH_SQL
from processing.slots import mask_text

MODEL = "qwen3.7-text-embedding@1024"
OUT = Path(__file__).resolve().parent
QUOTA = {"A": 150, "B": 150, "C": 75, "D": 75}
ERA_W = {"2001–2004": 0.15, "2005–2015": 0.40, "2016–2026": 0.45}
SEED = 20261110


def era(period: str) -> str:
    y = int(period[:4])
    return "2001–2004" if y < 2005 else "2005–2015" if y < 2016 else "2016–2026"


def is_test(period: str) -> bool:
    return int(hashlib.md5(period.encode()).hexdigest(), 16) % 10 < 3


def load_version(conn, vid: int):
    rows = conn.execute("""
        SELECT s.sentence_id, s.text, s.norm_hash, coalesce(b.heading_path, ''), e.embedding::text
        FROM sentence s JOIN block b ON b.block_id = s.block_id
        JOIN sentence_embedding e ON e.sentence_id = s.sentence_id AND e.model = %s
        WHERE s.version_id = %s ORDER BY s.ordinal""", (MODEL, vid)).fetchall()
    ids = [r[0] for r in rows]
    texts = [r[1] for r in rows]
    hashes = [r[2] for r in rows]
    paths = [r[3] for r in rows]
    vecs = np.vstack([np.fromstring(r[4].strip("[]"), sep=",") for r in rows])
    return ids, texts, hashes, paths, vecs


def lex(a: str, b: str) -> float:
    return (fuzz.ratio(a, b) + fuzz.ratio(mask_text(a), mask_text(b))) / 2


def main() -> None:
    rng = random.Random(SEED)
    conn = psycopg.connect(dbname="policydb")
    comps = conn.execute("""
        SELECT c.comparison_id, d.period_label, bd.period_label, c.new_version_id, c.base_version_id
        FROM comparison c
        JOIN text_version v ON v.version_id = c.new_version_id JOIN document d ON d.document_id = v.document_id
        JOIN text_version bv ON bv.version_id = c.base_version_id JOIN document bd ON bd.document_id = bv.document_id
        WHERE c.aligner = 'align_v4' AND c.compare_type = 'prev'
          AND d.canonical_version_id = c.new_version_id AND bd.canonical_version_id = c.base_version_id
        ORDER BY d.period_start""").fetchall()

    pools = {k: {e: [] for e in ERA_W} for k in QUOTA}
    for cid, period, base, nv, ov in comps:
        nid, ntx, nh, npth, nvec = load_version(conn, nv)
        oid, otx, oh, opth, ovec = load_version(conn, ov)
        sim = nvec @ ovec.T                                         # 余弦（已归一化）
        nidx = {s: i for i, s in enumerate(nid)}
        oidx = {s: j for j, s in enumerate(oid)}
        ch = conn.execute(f"""SELECT {MATCH_SQL}, {CONTENT_SQL}, new_sentence_id, old_sentence_id
                              FROM sentence_change sc WHERE comparison_id = %s""", (cid,)).fetchall()
        v4_pair = {nidx[n]: oidx[o] for m, c, n, o in ch if m == "paired" and c != "identical"}
        added = {nidx[n] for m, c, n, o in ch if m == "added"}
        deleted = [oidx[o] for m, c, n, o in ch if m == "deleted"]
        e = era(period)

        def item(cat, i, j, extra=None):
            return {"category": cat, "era": e, "new_period": period, "base_period": base,
                    "split": "test" if is_test(period) else "train",
                    "new_sentence_id": nid[i], "old_sentence_id": oid[j],
                    "new_text": ntx[i], "old_text": otx[j], "new_section": npth[i], "old_section": opth[j],
                    "cos": round(float(sim[i, j]), 4), "lex": round(lex(ntx[i], otx[j]), 1), **(extra or {})}

        for i, j in v4_pair.items():                                # A
            if nh[i] != oh[j]:
                pools["A"][e].append(item("A", i, j))
        if deleted:                                                 # B
            for i in added:
                j = max(deleted, key=lambda j: sim[i, j])
                if sim[i, j] >= 0.6:
                    pools["B"][e].append(item("B", i, j))
        for i, j in v4_pair.items():                                # C
            k = int(sim[i].argmax())
            if k != j and sim[i, k] >= 0.7 and nh[i] != oh[k]:
                pools["C"][e].append(item("C", i, k, {"v4_partner_old_id": oid[j]}))
        top1 = sim.argmax(axis=1)                                   # D
        cand = np.argwhere((sim >= 0.55) & (sim < 0.75))
        for i, j in cand[rng.sample(range(len(cand)), min(len(cand), 40))] if len(cand) else []:
            if v4_pair.get(i) != j and top1[i] != j and nh[i] != oh[j]:
                pools["D"][e].append(item("D", int(i), int(j)))

    chosen, seen = [], set()
    for cat, n in QUOTA.items():
        for e, w in ERA_W.items():
            pool = pools[cat][e]
            if cat == "A":       # 按字面相似度分档，边界附近多抽
                pool.sort(key=lambda x: x["lex"])
                bins = [[x for x in pool if lo <= x["lex"] < hi] for lo, hi in ((0, 65), (65, 75), (75, 85), (85, 101))]
                k = round(n * w)
                take = []
                for b, share in zip(bins, (0.35, 0.3, 0.2, 0.15)):
                    take += rng.sample(b, min(len(b), round(k * share)))
            else:
                take = rng.sample(pool, min(len(pool), round(n * w)))
            for x in take:
                key = (x["new_sentence_id"], x["old_sentence_id"])
                if key not in seen:
                    seen.add(key)
                    chosen.append(x)
    rng.shuffle(chosen)
    for k, x in enumerate(chosen, 1):
        x["id"] = f"p{k:04d}"

    with open(OUT / "align_candidates.jsonl", "w", encoding="utf-8") as f:
        for x in chosen:
            f.write(json.dumps(x, ensure_ascii=False) + "\n")
    with open(OUT / "to_label.jsonl", "w", encoding="utf-8") as f:
        for x in chosen:
            f.write(json.dumps({"id": x["id"], "old_section": x["old_section"], "old_text": x["old_text"],
                                "new_section": x["new_section"], "new_text": x["new_text"]}, ensure_ascii=False) + "\n")

    from collections import Counter
    print("抽样", len(chosen), "对")
    print("来源：", dict(Counter(x["category"] for x in chosen)))
    print("年代：", dict(Counter(x["era"] for x in chosen)))
    print("训练/测试：", dict(Counter(x["split"] for x in chosen)))
    print("各类池子大小：", {c: {e: len(v) for e, v in d.items()} for c, d in pools.items()})


if __name__ == "__main__":
    main()
