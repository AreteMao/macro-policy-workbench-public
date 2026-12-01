"""合并改写分类的双标：自动标注（规则 + DeepSeek）和 Agent 各自按 analysis/rewrite_guideline.md 独立标注，
一致的直接采用，分歧的交审查 Agent 裁决。参照 eval/merge_labels.py。

第一步（两边都标完后）：
  .venv/bin/python eval/merge_rewrite_labels.py
  → 打印“性质”“改在哪”“方向”三栏的一致率和 Cohen's κ；
    生成 eval/rewrite_review.csv（只含分歧组，带 BOM，Excel / Numbers 可直接打开）；
    把 Agent 的标注（eval/rewrite_labels_agent.jsonl）存成一个 annotation_run（role = agent），
    再写合并结果（role = merge）：一致的组来源记“双标一致”；分歧组暂用自动标注，标“待裁决”。
第二步（审查 Agent 在 rewrite_review.csv 的“裁决性质”等几列填好后）：
  .venv/bin/python eval/merge_rewrite_labels.py --final
  → 分歧组按裁决写入合并结果，来源记“裁决”。没填的组会列出来，不写库。

分歧组：三栏任一不同。“改在哪”是多选，一致率按集合完全相同算，κ 按“组 × 8 个改动位置”的是 / 否汇总算。
只处理默认试点范围（执行报告 2026Q3 对上一期）；--period 可换期次。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import sys
from collections import Counter
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from analysis import rewrite_class as rc  # noqa: E402
from analysis.show import render  # noqa: E402

HERE = Path(__file__).resolve().parent
AGENT = HERE / "rewrite_labels_agent.jsonl"
REVIEW = HERE / "rewrite_review.csv"
MERGE_ANNOTATOR = "merge_v1"
COLS = ("性质", "改在哪", "方向")


def kappa(a: list, b: list) -> float:
    """Cohen's κ（多类）。"""
    n = len(a)
    po = sum(x == y for x, y in zip(a, b)) / n
    ca, cb = Counter(a), Counter(b)
    pe = sum(ca[k] * cb[k] for k in set(ca) | set(cb)) / n / n
    return (po - pe) / (1 - pe) if pe < 1 else 1.0


def key(o: dict, col: str):
    return tuple(sorted(o.get(col) or [])) if col == "改在哪" else (o.get(col) or "")


def flips(o: dict) -> str:
    return "；".join(f"{f['指标']}：{f['旧方向']}→{f['新方向']}" for f in o.get("方向反转") or [])


def agreement(pairs: list[tuple[dict, dict]]) -> dict:
    out = {}
    for col in COLS:
        a, b = [key(x, col) for x, _ in pairs], [key(y, col) for _, y in pairs]
        out[col] = {"agree": sum(x == y for x, y in zip(a, b)), "n": len(pairs), "kappa": kappa(a, b)}
    # 改在哪：组 × 改动位置的是 / 否
    a = [asp in (x.get("改在哪") or []) for x, _ in pairs for asp in rc.ASPECTS]
    b = [asp in (y.get("改在哪") or []) for _, y in pairs for asp in rc.ASPECTS]
    out["改在哪"]["kappa"] = kappa(a, b)
    return out


def print_agreement(title: str, pairs: list[tuple[dict, dict]]) -> None:
    if not pairs:
        return
    ag = agreement(pairs)
    print(f"{title}（{len(pairs)} 组）：" + "；".join(
        f"{c} 一致 {v['agree']}（{v['agree'] / v['n']:.1%}），κ = {v['kappa']:.3f}" for c, v in ag.items()))


def _run(conn, role: str, annotator: str, sha: str, params: dict) -> int:
    return rc._run(conn, role, annotator, sha, params)


def main() -> int:
    ap = argparse.ArgumentParser(description="合并改写分类的双标")
    ap.add_argument("--final", action="store_true", help="读入审查 Agent 的裁决，写合并结果")
    ap.add_argument("--period", default="2026Q3")
    args = ap.parse_args()
    agent = {r["group_key"]: r for r in (json.loads(x) for x in AGENT.read_text(encoding="utf-8").splitlines() if x.strip())}
    with psycopg.connect(dbname=os.environ.get("PGDATABASE", "policydb"), autocommit=True) as conn:
        cmp = rc.comparison_of(conn, args.period)
        groups = rc.load_groups(conn, cmp)
        auto = rc.labels(conn, cmp["cid"], use_merge=False)
        first = lambda g: auto.get((g["rows"][0]["old"], g["rows"][0]["new"]))       # noqa: E731
        both = [g for g in groups if g["key"] in agent and first(g)]
        miss = [g["key"] for g in groups if g["key"] not in agent or not first(g)]
        if miss:
            print(f"注意：{len(miss)} 组缺少某一方的标注，暂不处理：{miss[:5]}…")
        pairs = [(first(g), agent[g["key"]]) for g in both]
        print_agreement("全部（自动 vs Agent）", pairs)
        print_agreement("  其中规则判的", [(a, b) for a, b in pairs if a["来源"] == "rules"])
        print_agreement("  其中 DeepSeek 判的", [(a, b) for a, b in pairs if a["来源"] != "rules"])
        print("  性质交叉表（自动 → Agent）：", dict(Counter((a["性质"], b["性质"]) for a, b in pairs if a["性质"] != b["性质"])))
        dis = [g for g in both if any(key(first(g), c) != key(agent[g["key"]], c) for c in COLS)]
        print(f"分歧组 {len(dis)} 组：性质不同 {sum(key(first(g), '性质') != key(agent[g['key']], '性质') for g in dis)}，"
              f"改在哪不同 {sum(key(first(g), '改在哪') != key(agent[g['key']], '改在哪') for g in dis)}，"
              f"方向不同 {sum(key(first(g), '方向') != key(agent[g['key']], '方向') for g in dis)}")

        model_run = max((v["run_id"] for v in auto.values() if v["来源"] != "rules"), default=None)
        rules_run = max((v["run_id"] for v in auto.values() if v["来源"] == "rules"), default=None)
        agent_sha = hashlib.sha256(AGENT.read_bytes()).hexdigest()
        agent_run = _run(conn, "agent", "agent:claude-opus-5-5", agent_sha,
                         {"file": "eval/rewrite_labels_agent.jsonl", "guideline": rc.GUIDE.name,
                          "note": "Agent 按手册独立标注，标注时未看 DeepSeek 结果"})
        with conn.transaction():
            for g in both:
                rc.write_group(conn, agent_run, g, {k: agent[g["key"]].get(k) for k in rc.FIELDS})

        verdict: dict[str, dict] = {}
        if args.final:
            with open(REVIEW, encoding="utf-8-sig") as f:
                for row in csv.DictReader(f):
                    lab = (row.get("裁决性质") or "").strip()
                    if not lab:
                        continue
                    if lab not in rc.LABELS:
                        raise SystemExit(f"{row['group_key']}：裁决性质必须是 {list(rc.LABELS)}，现为「{lab}」")
                    asp = [x.strip() for x in (row.get("裁决改在哪") or "").replace("，", "、").replace(",", "、").split("、") if x.strip()]
                    d = (row.get("裁决方向") or "").strip() or "看不出"
                    if not set(asp) <= set(rc.ASPECTS) or d not in rc.DIRECTIONS:
                        raise SystemExit(f"{row['group_key']}：改在哪或方向取值不合规：{asp} / {d}")
                    fl = []
                    for part in filter(None, (row.get("裁决方向反转") or "").split("；")):
                        ind, _, dirs = part.rpartition("：")
                        a, _, b = dirs.partition("→")
                        fl.append({"指标": ind, "旧方向": a, "新方向": b})
                    verdict[row["group_key"]] = {"性质": lab, "改在哪": asp, "方向": d, "方向反转": fl,
                                                 "裁决理由": (row.get("裁决理由") or "").strip()}
            todo = [g["key"] for g in dis if g["key"] not in verdict]
            if todo:
                raise SystemExit(f"还有 {len(todo)} 组没有裁决：{todo[:10]}…")
        else:
            with open(REVIEW, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.writer(f)
                w.writerow(["group_key", "change_ids", "章节", "旧句", "新句", "字级差异", "分歧栏",
                            "自动来源", "自动性质", "自动改在哪", "自动方向", "自动方向反转", "自动置信度", "自动理由",
                            "Agent性质", "Agent改在哪", "Agent方向", "Agent方向反转", "Agent置信度", "Agent理由",
                            "裁决性质", "裁决改在哪", "裁决方向", "裁决方向反转", "裁决理由"])
                for g in dis:
                    a, b = first(g), agent[g["key"]]
                    w.writerow([g["key"], ",".join(str(r["change_id"]) for r in g["rows"]), g["new"][0]["section"],
                                "\n".join(rc.texts(g, "old")), "\n".join(rc.texts(g, "new")),
                                "\n".join(render(r["char_diff"], False) for r in g["rows"]),
                                "、".join(c for c in COLS if key(a, c) != key(b, c)),
                                a["来源"], a["性质"], "、".join(a["改在哪"]), a["方向"], flips(a), a["置信度"], a["理由"],
                                b["性质"], "、".join(b["改在哪"]), b["方向"], flips(b), b["置信度"], b["理由"],
                                "", "", "", "", ""])
            print(f"\n已生成 {REVIEW.relative_to(HERE.parent)}（{len(dis)} 组）。审查 Agent 在“裁决性质”“裁决改在哪”（顿号隔开）"
                  "“裁决方向”“裁决方向反转”（指标：旧→新，多条用全角分号）“裁决理由”几列填好后运行 --final")

        review_sha = hashlib.sha256(REVIEW.read_bytes()).hexdigest() if args.final else ""
        merge_run = _run(conn, "merge", MERGE_ANNOTATOR,
                         hashlib.sha256(f"{agent_sha}|{model_run}|{rules_run}|{review_sha}".encode()).hexdigest(),
                         {"model_run": model_run, "rules_run": rules_run, "agent_run": agent_run,
                          "final": args.final, "review": REVIEW.name if args.final else None})
        with conn.transaction():
            conn.execute("""DELETE FROM rewrite_label WHERE run_id = %s AND (old_sentence_id, new_sentence_id) IN
                            (SELECT old_sentence_id, new_sentence_id FROM sentence_change WHERE comparison_id = %s)""",
                         (merge_run, cmp["cid"]))
            n = Counter()
            for g in both:
                a, b = first(g), agent[g["key"]]
                base = {k: a.get(k) for k in rc.FIELDS} | {"model_run": model_run}
                if g not in dis:
                    o, src = base, "双标一致"
                elif g["key"] in verdict:
                    v = verdict[g["key"]]
                    o = base | {k: v[k] for k in ("性质", "改在哪", "方向", "方向反转")} | {"裁决理由": v["裁决理由"]}
                    src = "裁决"
                else:
                    o = base | {"待裁决": True, "另一方": {k: b.get(k) for k in rc.FIELDS}}
                    src = a["来源"]
                n[src] += 1
                rc.write_group(conn, merge_run, g, o, {"来源": src})
        print(f"合并结果 run {merge_run}：{dict(n)}（组）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
