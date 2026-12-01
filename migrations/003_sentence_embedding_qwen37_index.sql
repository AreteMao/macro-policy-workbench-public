-- 迁移 003：句子向量改用 qwen3.7-text-embedding@1024，换对应的 HNSW 部分索引
-- 已执行过 002 的库执行本文件：psql -d policydb -f migrations/003_sentence_embedding_qwen37_index.sql

DROP INDEX IF EXISTS sentence_embedding_v4_1024_hnsw;
CREATE INDEX IF NOT EXISTS sentence_embedding_qwen37_1024_hnsw ON sentence_embedding
    USING hnsw ((embedding::halfvec(1024)) halfvec_cosine_ops)
    WHERE model = 'qwen3.7-text-embedding@1024';
