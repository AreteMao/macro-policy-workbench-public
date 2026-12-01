"""将执行报告的金标准句对定位到当前数据库的解析版本。"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path

GOLD = Path(__file__).with_name("align_gold.jsonl")


def resolve_gold(cur) -> tuple[list[dict], dict[int, int]]:
    gold = [json.loads(line) for line in GOLD.read_text(encoding="utf-8").splitlines() if line.strip()]
    sides = (("new", "new_period"), ("old", "base_period"))
    periods = sorted({row[period_key] for row in gold for _, period_key in sides})
    cur.execute("""SELECT d.period_label, s.text, coalesce(b.heading_path, ''), s.sentence_id, s.version_id
                   FROM document d JOIN doc_series ds USING (series_id)
                   JOIN sentence s ON s.version_id = d.canonical_version_id JOIN block b USING (block_id)
                   WHERE ds.code = 'pbc_mpr' AND d.period_label = ANY(%s)""", (periods,))
    candidates = defaultdict(list)
    for period, text, section, sid, version in cur.fetchall():
        candidates[period, text].append((section, sid, version))

    versions = {}
    failures = []
    for row in gold:
        for side, period_key in sides:
            period, text = row[period_key], row[f"{side}_text"]
            matches = candidates[period, text]
            if len(matches) > 1:
                matches = [match for match in matches if match[0] == row[f"{side}_section"]]
            if len(matches) != 1:
                failures.append(f"{row['id']} {side} {period}（{len(matches)} 个匹配）：{text}")
                continue
            _, sid, version = matches[0]
            row[f"{side}_sentence_id"] = sid
            versions[sid] = version
    if failures:
        missing = sorted(set(periods) - {period for (period, _), matches in candidates.items() if matches})
        detail = "\n".join(failures[:20])
        raise SystemExit(f"金标准有 {len(failures)} 个句子引用无法唯一定位。缺失期次：{', '.join(missing) or '无'}\n{detail}")
    return gold, versions


def require_embeddings(cur, versions: set[int], model: str) -> None:
    cur.execute("""SELECT d.period_label, count(*) FROM sentence s
                   JOIN document d ON d.canonical_version_id = s.version_id
                   WHERE s.version_id = ANY(%s) AND NOT EXISTS (
                       SELECT 1 FROM sentence_embedding e WHERE e.sentence_id = s.sentence_id AND e.model = %s)
                   GROUP BY d.period_label ORDER BY d.period_label""", (sorted(versions), model))
    missing = cur.fetchall()
    if missing:
        detail = ", ".join(f"{period}（{count} 句）" for period, count in missing)
        raise SystemExit(f"{model} 缺少句子向量：{detail}。请先运行 python -m embedding.sentences。")
