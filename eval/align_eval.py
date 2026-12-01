"""在对齐金标准上：算特征 → 评估 v4 / v5 基线和单一阈值基线 → 训练逻辑回归 → 在测试集上评估。

  .venv/bin/python -m eval.align_eval              # 特征有缓存（eval/align_v6_features.csv），金标准或特征改了会重算
  .venv/bin/python -m eval.align_eval --refresh    # 强制重算特征
  .venv/bin/python -m eval.align_eval --check-gold # 检查当前解析版本是否覆盖全部金标准句子

输出：
  eval/align_v6_features.csv    每对的特征、基线判断、标签（检查用）
  eval/align_v6_model.json   标准化参数 + 系数 + 阈值（align_v6 运行时只用 numpy 读这个文件，不依赖 sklearn）
  eval/align_v6_model.train.json  同上，只用训练集拟合（eval/align_v6_eval.py 做整期评估用）
特征依赖句子画像（processing.slots）：先跑 python -m processing.slots。
v4 / v5 两列基线读库里已有的 align_v4 / align_v5 结果（“已配对 = 1”），没有就记 0。

注意：金标准是按 v4 的结果分层抽的候选句对，不是全体句对的随机样本。这里的准确率、召回率衡量的是
“在难判的候选对上分得对不对”，不能直接换算成整期对齐的准确率；整期效果要在 align_v6 跑完后另行检验。
另外金标准抽样时排除了 norm_hash 相同的句对，数字写法的问题（1.2 与 12）本来就不在测试集里。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
from collections import defaultdict
from pathlib import Path

import numpy as np
import psycopg
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.model_selection import GroupKFold
from sklearn.preprocessing import StandardScaler

from analysis.align import MATCH_SQL
from analysis.align_features import EMBED_MODEL, FEATURES, PairContext
from eval.align_gold import GOLD, require_embeddings, resolve_gold
from fetcher.common import atomic_write

HERE = Path(__file__).resolve().parent
FEAT = HERE / "align_v6_features.csv"
MODEL = HERE / "align_v6_model.json"
MODEL_TRAIN = HERE / "align_v6_model.train.json"
BASELINES = ("align_v4", "align_v5")
CS = [0.01, 0.03, 0.1, 0.3, 1.0, 3.0, 10.0]
GROUPS = {"语义": ["cos", "cos_gap_new", "cos_gap_old"],
          "字面": ["lex", "lex_partial", "tmpl_equal"],
          "词": ["tok_jacc", "noun_jacc", "noun_excl"],
          "数据长度": ["qty_xor", "len_ratio"],
          "单位时间": ["unit_jacc", "time_roll"],
          "章节": ["affinity", "same_sec", "sec_title"],
          "邻居": ["nb_anchor", "nb_cos"]}


def fingerprint() -> str:
    root = Path(__file__).parent.parent
    src = GOLD.read_bytes() + b"".join((root / f).read_bytes() for f in (
        "analysis/align_features.py", "analysis/align.py", "processing/slots.py", "processing/numbers.py",
        "eval/align_gold.py"))
    return hashlib.sha256(src).hexdigest()[:16]


def build_features(conn) -> list[dict]:
    cur = conn.cursor()
    gold, ver = resolve_gold(cur)
    require_embeddings(cur, set(ver.values()), EMBED_MODEL)
    groups: dict[tuple[int, int], list[dict]] = defaultdict(list)
    for g in gold:
        groups[(ver[g["new_sentence_id"]], ver[g["old_sentence_id"]])].append(g)
    rows = []
    for k, ((nv, ov), gs) in enumerate(sorted(groups.items()), 1):
        base = {}
        for aligner in BASELINES:
            cur.execute(f"""SELECT sc.new_sentence_id, sc.old_sentence_id FROM sentence_change sc
                            JOIN comparison c ON c.comparison_id = sc.comparison_id
                            WHERE c.aligner = %s AND c.new_version_id = %s AND c.base_version_id = %s
                              AND {MATCH_SQL} = 'paired'""", (aligner, nv, ov))
            base[aligner[-2:]] = set(cur.fetchall())
        ctx = PairContext.build(cur, nv, ov)
        for g in gs:
            f = ctx.features_by_id(g["new_sentence_id"], g["old_sentence_id"])
            key = (g["new_sentence_id"], g["old_sentence_id"])
            rows.append({"id": g["id"], "split": g["split"], "era": g["era"], "category": g["category"],
                         "new_period": g["new_period"], "label": g["label"], "subtype": g["subtype"],
                         **{v: int(key in pairs) for v, pairs in base.items()}, **f})
        print(f"\r  特征 {k}/{len(groups)} 组对比", end="", flush=True)
    print()
    rows.sort(key=lambda r: r["id"])
    with io.StringIO(newline="") as f:
        f.write(f"# fingerprint={fingerprint()} model={EMBED_MODEL}\n")
        w = csv.DictWriter(f, list(rows[0]))
        w.writeheader()
        w.writerows(rows)
        atomic_write(FEAT, f.getvalue().encode("utf-8"))
    return rows


def read_features() -> list[dict] | None:
    if not FEAT.exists():
        return None
    with open(FEAT, encoding="utf-8") as f:
        head = f.readline()
        if f"fingerprint={fingerprint()}" not in head:
            return None
        rows = list(csv.DictReader(f))
    for r in rows:
        for k in FEATURES + ["pos_diff"]:
            r[k] = float(r[k])
        r["label"], r["v4"], r["v5"] = int(r["label"]), int(r["v4"]), int(r.get("v5") or 0)
    return rows


def prf(y, p) -> tuple[float, float, float]:
    y, p = np.asarray(y), np.asarray(p)
    tp = int(((y == 1) & (p == 1)).sum())
    pr = tp / max(int(p.sum()), 1)
    rc = tp / max(int(y.sum()), 1)
    return pr, rc, (2 * pr * rc / (pr + rc) if pr + rc else 0.0)


def line(name: str, y, p, score=None) -> str:
    pr, rc, f1 = prf(y, p)
    acc = float((np.asarray(y) == np.asarray(p)).mean())
    auc = f"  AUC {roc_auc_score(y, score):.3f}" if score is not None else ""
    return f"  {name:<22} 准确率 {acc:.3f}  精确率 {pr:.3f}  召回率 {rc:.3f}  F1 {f1:.3f}{auc}"


def best_threshold(y, s) -> float:
    """训练集上 F1 最高的阈值。"""
    cands = np.unique(s)
    return float(max(cands, key=lambda t: (prf(y, (s >= t).astype(int))[2], -t)))


def fit_cv(X, y, groups, feats_idx) -> tuple[float, np.ndarray]:
    """按期次分组 5 折交叉验证选 C，返回 (C, 训练集上的折外预测概率)。"""
    gkf = GroupKFold(n_splits=5)
    best = None
    for C in CS:
        oof = np.zeros(len(y))
        for tr, va in gkf.split(X, y, groups):
            sc = StandardScaler().fit(X[tr][:, feats_idx])
            m = LogisticRegression(C=C, max_iter=2000).fit(sc.transform(X[tr][:, feats_idx]), y[tr])
            oof[va] = m.predict_proba(sc.transform(X[va][:, feats_idx]))[:, 1]
        ll = -np.mean(y * np.log(np.clip(oof, 1e-9, 1)) + (1 - y) * np.log(np.clip(1 - oof, 1e-9, 1)))
        if best is None or ll < best[0]:
            best = (ll, C, oof)
    return best[1], best[2]


def main() -> int:
    ap = argparse.ArgumentParser()
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--refresh", action="store_true")
    mode.add_argument("--check-gold", action="store_true")
    args = ap.parse_args()
    if args.check_gold:
        with psycopg.connect(dbname=os.environ.get("PGDATABASE", "policydb")) as conn:
            gold, versions = resolve_gold(conn.cursor())
        print(f"金标准 {len(gold)} 对已全部定位（{len(set(versions.values()))} 期）")
        return 0
    rows = None if args.refresh else read_features()
    if rows is None:
        with psycopg.connect(dbname=os.environ.get("PGDATABASE", "policydb")) as conn:
            rows = build_features(conn)
    tr = [r for r in rows if r["split"] == "train"]
    te = [r for r in rows if r["split"] == "test"]
    X = lambda rs, fs=FEATURES: np.array([[r[f] for f in fs] for r in rs], dtype=float)
    ytr, yte = np.array([r["label"] for r in tr]), np.array([r["label"] for r in te])
    gtr = [r["new_period"] for r in tr]
    print(f"金标准 {len(rows)} 对：训练 {len(tr)}（正例 {ytr.sum()}），测试 {len(te)}（正例 {yte.sum()}）\n")

    print("【测试集】基线")
    print(line("v4（已配对 = 1）", yte, [r["v4"] for r in te]))
    print(line("v5（已配对 = 1）", yte, [r["v5"] for r in te]))
    for f in ("cos", "lex"):
        t = best_threshold(ytr, X(tr, [f])[:, 0])
        print(line(f"{f} ≥ {t:.3f}（训练集定阈值）", yte, (X(te, [f])[:, 0] >= t).astype(int), X(te, [f])[:, 0]))

    print("\n【测试集】逻辑回归（按期次 5 折交叉验证选 C，训练集上定 F1 最优阈值）")
    Xtr, Xte = X(tr), X(te)
    results = {}
    for name, fs in [("仅语义", GROUPS["语义"]), ("语义+字面", GROUPS["语义"] + GROUPS["字面"]),
                     ("全部特征", FEATURES)] + [(f"去掉 {g}", [f for f in FEATURES if f not in gs])
                                               for g, gs in GROUPS.items()]:
        idx = [FEATURES.index(f) for f in fs]
        C, oof = fit_cv(Xtr, ytr, gtr, idx)
        t = best_threshold(ytr, oof)
        sc = StandardScaler().fit(Xtr[:, idx])
        m = LogisticRegression(C=C, max_iter=2000).fit(sc.transform(Xtr[:, idx]), ytr)
        p = m.predict_proba(sc.transform(Xte[:, idx]))[:, 1]
        results[name] = (fs, C, t, sc, m, p)
        print(line(f"{name}（C={C}, t={t:.2f}）", yte, (p >= t).astype(int), p))

    fs, C, t, sc, m, p = results["全部特征"]
    print("\n【测试集】按来源、年代拆开（v4、v5 已配对 vs v6 全部特征单对打分）")
    for key in ("category", "era"):
        for v in sorted({r[key] for r in te}):
            k = [n for n, r in enumerate(te) if r[key] == v]
            y_ = yte[k]
            a4, a5 = (np.array([te[n][c] for n in k]) for c in ("v4", "v5"))
            b = (p[k] >= t).astype(int)
            print(f"  {key}={v:<10} n={len(k):<3} 正例 {int(y_.sum()):<3} v4 准确率 {float((a4 == y_).mean()):.3f}   "
                  f"v5 准确率 {float((a5 == y_).mean()):.3f}   v6 准确率 {float((b == y_).mean()):.3f}")

    print("\n【系数】全部特征（标准化后；正 = 更像同一表述）")
    for f, c in sorted(zip(fs, m.coef_[0]), key=lambda x: -abs(x[1])):
        print(f"  {f:<14} {c:+.3f}")

    wrong = [(te[n]["id"], te[n]["label"], round(float(p[n]), 2)) for n in range(len(te)) if (p[n] >= t) != yte[n]]
    print(f"\n测试集错判 {len(wrong)} 对：{wrong}")

    # 两份模型：只用训练集拟合的（整期对齐评估用，测试集未参与）；用全部 450 对重新拟合的（align_v6 正式运行用）
    def dump(path, sc_, m_, n):
        atomic_write(path, json.dumps({
            "features": FEATURES, "embed_model": EMBED_MODEL, "C": C, "threshold": round(t, 4),
            "mean": sc_.mean_.round(6).tolist(), "scale": sc_.scale_.round(6).tolist(),
            "coef": m_.coef_[0].round(6).tolist(), "intercept": round(float(m_.intercept_[0]), 6),
            "trained_on": n, "gold_fingerprint": fingerprint(),
        }, ensure_ascii=False, indent=2).encode("utf-8"))
    sc_tr = StandardScaler().fit(Xtr)
    dump(MODEL_TRAIN, sc_tr, LogisticRegression(C=C, max_iter=2000).fit(sc_tr.transform(Xtr), ytr), len(tr))
    Xall, yall = X(rows), np.array([r["label"] for r in rows])
    sc_all = StandardScaler().fit(Xall)
    dump(MODEL, sc_all, LogisticRegression(C=C, max_iter=2000).fit(sc_all.transform(Xall), yall), len(rows))
    print(f"\n已写出 {MODEL_TRAIN.name}（只用训练集 {len(tr)} 对）和 {MODEL.name}（用全部 {len(rows)} 对重新拟合）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
