"""检索块向量化：给当前版本的检索块补齐语义向量，写入 chunk_embedding。

向量化的输入 = 块头（报告名、发布日期、章节路径）+ 换行 + 正文；块头不计入 chunk.text，存在 chunk.header。
增量：只处理还没有该模型向量的块；中断后重跑会接着做。输入完全相同的块只向量化一次。

用法：
  .venv/bin/python -m embedding.chunks --dry-run     # 只统计和估算费用，不调用接口
  .venv/bin/python -m embedding.chunks --limit 20    # 小批量试跑
  .venv/bin/python -m embedding.chunks               # 全部
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import psycopg

from processing.chunk import CHUNKER
from .client import Embedder, settings, to_pg
from .sentences import COMMIT_EVERY, PRICE_PER_1K


def embed_input(header: str | None, text: str) -> str:
    return f"{header}\n{text}" if header else text


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="检索块语义向量化（阿里云百炼）")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, help="最多处理多少个块（试跑用）")
    ap.add_argument("--chunker", default=CHUNKER)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--rps", type=float, default=15.0)
    args = ap.parse_args(argv)

    cfg = settings()
    # 查询不打开外层事务，每批向量写入各自提交。
    with psycopg.connect(dbname=os.environ.get("PGDATABASE", "policydb"), autocommit=True) as conn:
        rows = conn.execute("""
            SELECT c.chunk_id, c.header, c.text FROM chunk c
            JOIN working_version w ON w.version_id = c.version_id
            WHERE c.chunker = %s AND NOT EXISTS (
                SELECT 1 FROM chunk_embedding e WHERE e.chunk_id = c.chunk_id AND e.model = %s)
            ORDER BY c.chunk_id""", (args.chunker, cfg.key)).fetchall()
        if args.limit is not None:
            rows = rows[:args.limit]
        groups: dict[str, list[int]] = {}
        for cid, header, text in rows:
            groups.setdefault(embed_input(header, text), []).append(cid)
        chars = sum(len(t) for t in groups)
        print(f"模型 {cfg.key}，切块策略 {args.chunker}")
        print(f"待处理块 {len(rows)} 个，不同输入 {len(groups)} 条、约 {chars} 字（含块头）；"
              f"{-(-len(groups) // cfg.batch)} 次请求，费用约 {chars * 0.7 / 1000 * PRICE_PER_1K:.2f}–"
              f"{chars / 1000 * PRICE_PER_1K:.2f} 元")
        if args.dry_run or not groups:
            return 0

        emb = Embedder(cfg, args.rps)
        texts = list(groups)
        done, t0 = 0, time.monotonic()
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            for start in range(0, len(texts), COMMIT_EVERY):
                part = texts[start:start + COMMIT_EVERY]
                batches = [part[i:i + cfg.batch] for i in range(0, len(part), cfg.batch)]
                vectors = list(pool.map(emb.embed_batch, batches))
                out = [(cid, cfg.key, to_pg(v)) for batch, vecs in zip(batches, vectors)
                       for t, v in zip(batch, vecs) for cid in groups[t]]
                with conn.transaction(), conn.cursor() as cur:
                    cur.executemany("""INSERT INTO chunk_embedding (chunk_id, model, embedding)
                                       VALUES (%s, %s, %s::halfvec) ON CONFLICT DO NOTHING""", out)
                done += len(part)
                print(f"  {done}/{len(texts)} 个块，已用 {emb.tokens} token（约 {emb.tokens / 1000 * PRICE_PER_1K:.2f} 元）",
                      flush=True)
        print(f"完成：{len(texts)} 条输入、{emb.tokens} token，约 {emb.tokens / 1000 * PRICE_PER_1K:.2f} 元，"
              f"用时 {time.monotonic() - t0:.0f} 秒")
    return 0


if __name__ == "__main__":
    sys.exit(main())
