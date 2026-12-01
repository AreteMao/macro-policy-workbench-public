"""合并双标结果：一致的直接采用，不一致的生成人工复核表；复核完后生成金标准。

第一步（DeepSeek 标完后）：
  .venv/bin/python eval/merge_labels.py
  → 打印一致率；生成 eval/review.csv（只含意见不一致的句对，用 Excel / Numbers 打开）
    在“人工判断”列填 1 或 0，是 1 的话在“子类型”列填 data_update / rewording / substantive，存回 CSV

第二步（复核完）：
  .venv/bin/python eval/merge_labels.py --final
  → 生成 eval/align_gold.jsonl：每条带 label、subtype、来源（agree / human）、train/test 划分
"""

from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
SUBTYPES = {"data_update", "rewording", "substantive"}


def load(name: str) -> dict[str, dict]:
    return {r["id"]: r for r in (json.loads(l) for l in (HERE / name).read_text(encoding="utf-8").splitlines() if l.strip())}


def kappa(a: list[int], b: list[int]) -> float:
    n = len(a)
    po = sum(x == y for x, y in zip(a, b)) / n
    pa, pb = sum(a) / n, sum(b) / n
    pe = pa * pb + (1 - pa) * (1 - pb)
    return (po - pe) / (1 - pe) if pe < 1 else 1.0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--final", action="store_true", help="读入人工复核结果，生成金标准")
    args = ap.parse_args()
    cand = load("align_candidates.jsonl")
    c, d = load("labels_claude.jsonl"), load("labels_deepseek.jsonl")
    ids = [i for i in cand if i in c and i in d]
    missing = [i for i in cand if i not in c or i not in d]
    if missing:
        print(f"注意：{len(missing)} 对缺少某一方的标注，暂不处理：{missing[:5]}…")

    agree = [i for i in ids if c[i]["label"] == d[i]["label"]]
    dis = [i for i in ids if c[i]["label"] != d[i]["label"]]
    print(f"双方都标了 {len(ids)} 对：label 一致 {len(agree)}（{100 * len(agree) / len(ids):.1f}%），"
          f"Cohen's κ = {kappa([c[i]['label'] for i in ids], [d[i]['label'] for i in ids]):.3f}")
    both1 = [i for i in agree if c[i]["label"] == 1]
    print(f"  两边都判为 1 的 {len(both1)} 对中，子类型也一致 {sum(c[i]['subtype'] == d[i]['subtype'] for i in both1)} 对")
    print("  不一致按来源：", dict(Counter(cand[i]["category"] for i in dis)),
          "按年代：", dict(Counter(cand[i]["era"] for i in dis)))
    low = Counter((c[i]["confidence"], d[i]["confidence"]) for i in dis)
    print("  不一致里两边的置信度（Claude, DeepSeek）：", dict(low))

    review = HERE / "review.csv"
    if not args.final:
        with open(review, "w", encoding="utf-8-sig", newline="") as f:     # 带 BOM，Excel 打开不乱码
            w = csv.writer(f)
            w.writerow(["id", "上期章节", "上期句", "本期章节", "本期句",
                        "Claude", "Claude理由", "DeepSeek", "DeepSeek理由", "人工判断", "子类型", "备注"])
            for i in sorted(dis):
                x = cand[i]
                fmt = lambda r: f"{r['label']}" + (f"/{r['subtype']}" if r["label"] == 1 else "")
                w.writerow([i, x["old_section"], x["old_text"], x["new_section"], x["new_text"],
                            fmt(c[i]), c[i].get("reason", ""), fmt(d[i]), d[i].get("reason", ""), "", "", ""])
        print(f"\n已生成复核表 {review}（{len(dis)} 对）。在“人工判断”列填 1 或 0，填 1 时在“子类型”列填 "
              "data_update / rewording / substantive，保存后运行 --final")
        return 0

    human = {}
    with open(review, encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            v = (row.get("人工判断") or "").strip()
            if v in ("0", "1"):
                st = (row.get("子类型") or "").strip() if v == "1" else "none"
                if v == "1" and st not in SUBTYPES:
                    raise SystemExit(f"{row['id']}：人工判断为 1 时，子类型必须是 {sorted(SUBTYPES)}，现为「{st}」")
                human[row["id"]] = {"label": int(v), "subtype": st, "note": row.get("备注", "")}
    todo = [i for i in dis if i not in human]
    if todo:
        raise SystemExit(f"还有 {len(todo)} 对没有复核：{todo[:10]}…")
    with open(HERE / "align_gold.jsonl", "w", encoding="utf-8") as f:
        for i in ids:
            x = cand[i]
            if i in human:
                lab, st, src = human[i]["label"], human[i]["subtype"], "human"
            else:
                lab = c[i]["label"]
                # 子类型不一致时以 Claude 为准，并标记出来，评估子类型时可以排除
                st, src = c[i]["subtype"], ("agree" if c[i]["subtype"] == d[i]["subtype"] else "agree_label_only")
            f.write(json.dumps({**{k: x[k] for k in ("id", "split", "era", "category", "new_period", "base_period",
                                                     "old_text", "new_text", "old_section", "new_section",
                                                     "old_sentence_id", "new_sentence_id")},
                                "label": lab, "subtype": st, "source": src}, ensure_ascii=False) + "\n")
    g = [json.loads(l) for l in (HERE / "align_gold.jsonl").read_text(encoding="utf-8").splitlines()]
    print(f"金标准 {len(g)} 对：label {dict(Counter(x['label'] for x in g))}，来源 {dict(Counter(x['source'] for x in g))}，"
          f"划分 {dict(Counter(x['split'] for x in g))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
