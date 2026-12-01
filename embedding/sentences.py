"""句子向量化（阿里云百炼，默认 qwen3.7-text-embedding）：给在用版本和替代版本的句子补齐语义向量，写入 sentence_embedding。

增量：只处理还没有该模型向量的句子；中断后重跑会接着做。
去重：相同文本只向量化一次；库里已有相同文本的向量（例如重新解析后句子 ID 变了）直接复用，不再调用接口。

用法：
  .venv/bin/python -m embedding.sentences --dry-run        # 只统计要向量化多少、估算费用，不调用接口
  .venv/bin/python -m embedding.sentences --limit 50       # 小批量试跑
  .venv/bin/python -m embedding.sentences                  # 全部
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import psycopg

from .client import Embedder, settings, to_pg

PRICE_PER_1K = 0.0005            # 元 / 千 token，约数（北京 0.0005、新加坡约 0.000525；2026-11 官方价格），只用于估算
COMMIT_EVERY = 400               # 每向量化这么多条不同文本提交一次（中断不丢进度）


def pending(conn, model_key: str, all_versions: bool, limit: int | None) -> dict[str, list[int]]:
    """待处理的句子，按文本分组：文本 → 句子 ID 列表。"""
    scope = "" if all_versions else "JOIN working_version w ON w.version_id = s.version_id"
    rows = conn.execute(f"""
        SELECT s.sentence_id, s.text FROM sentence s {scope}
        WHERE NOT EXISTS (SELECT 1 FROM sentence_embedding e WHERE e.sentence_id = s.sentence_id AND e.model = %s)
        ORDER BY s.sentence_id""", (model_key,)).fetchall()
    groups: dict[str, list[int]] = {}
    for sid, text in rows:
        groups.setdefault(text, []).append(sid)
    if limit is not None:
        groups = dict(list(groups.items())[:limit])
    return groups


def reuse_existing(conn, model_key: str, groups: dict[str, list[int]]) -> int:
    """库里已有相同文本的向量：直接复制给新句子。返回复用的文本数。"""
    texts = list(groups)
    rows = conn.execute("""
        SELECT DISTINCT ON (s.text) s.text, e.embedding::text
        FROM sentence_embedding e JOIN sentence s ON s.sentence_id = e.sentence_id
        WHERE e.model = %s AND s.text = ANY(%s)""", (model_key, texts)).fetchall()
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany("""INSERT INTO sentence_embedding (sentence_id, model, embedding)
                           VALUES (%s, %s, %s::halfvec) ON CONFLICT DO NOTHING""",
                        [(sid, model_key, vec) for text, vec in rows for sid in groups[text]])
    for text, _ in rows:
        del groups[text]
    return len(rows)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="句子语义向量化（阿里云百炼）")
    ap.add_argument("--dry-run", action="store_true", help="只统计和估算，不调用接口")
    ap.add_argument("--limit", type=int, help="最多处理多少条不同文本（试跑用）")
    ap.add_argument("--all-versions", action="store_true", help="包括非当前版本的句子（默认只做当前版本）")
    ap.add_argument("--workers", type=int, default=8, help="并发请求数")
    ap.add_argument("--rps", type=float, default=20.0, help="每秒最多请求数（接口限流约 30 次/秒）")
    args = ap.parse_args(argv)

    cfg = settings()
    # 查询不打开外层事务，复用和每批写入各自提交。
    with psycopg.connect(dbname=os.environ.get("PGDATABASE", "policydb"), autocommit=True) as conn:
        groups = pending(conn, cfg.key, args.all_versions, args.limit)
        n_sent = sum(len(v) for v in groups.values())
        reused = 0 if args.dry_run else reuse_existing(conn, cfg.key, groups)
        chars = sum(len(t) for t in groups)
        print(f"模型 {cfg.key}，接口 {cfg.base_url}")
        print(f"待处理句子 {n_sent} 条，不同文本 {len(groups) + reused} 条（复用库里已有向量 {reused} 条），"
              f"需调用接口 {len(groups)} 条、约 {chars} 字")
        print(f"估算：{-(-len(groups) // cfg.batch)} 次请求（每次 {cfg.batch} 条）；token 约为字数的 0.7–1.0 倍，"
              f"费用约 {chars * 0.7 / 1000 * PRICE_PER_1K:.2f}–{chars / 1000 * PRICE_PER_1K:.2f} 元（未计免费额度）")
        if args.dry_run or not groups:
            return 0

        emb = Embedder(cfg, args.rps)
        texts = list(groups)
        done, t0 = 0, time.monotonic()
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            for start in range(0, len(texts), COMMIT_EVERY):
                part = texts[start:start + COMMIT_EVERY]
                batches = [part[i:i + cfg.batch] for i in range(0, len(part), cfg.batch)]
                vectors = list(pool.map(emb.embed_batch, batches))      # 任何一批失败会在这里抛出
                rows = [(sid, cfg.key, to_pg(v))
                        for batch, vecs in zip(batches, vectors) for text, v in zip(batch, vecs)
                        for sid in groups[text]]
                with conn.transaction(), conn.cursor() as cur:
                    cur.executemany("""INSERT INTO sentence_embedding (sentence_id, model, embedding)
                                       VALUES (%s, %s, %s::halfvec) ON CONFLICT DO NOTHING""", rows)
                done += len(part)
                rate = done / max(time.monotonic() - t0, 1e-6)
                print(f"  {done}/{len(texts)} 条文本，已用 {emb.tokens} token（约 {emb.tokens / 1000 * PRICE_PER_1K:.2f} 元），"
                      f"{rate:.0f} 条/秒", flush=True)
        ratio = emb.tokens / max(chars, 1)
        print(f"完成：{len(texts)} 条文本、{emb.tokens} token（每字约 {ratio:.2f} token），"
              f"约 {emb.tokens / 1000 * PRICE_PER_1K:.2f} 元，用时 {time.monotonic() - t0:.0f} 秒")
    return 0


if __name__ == "__main__":
    sys.exit(main())
