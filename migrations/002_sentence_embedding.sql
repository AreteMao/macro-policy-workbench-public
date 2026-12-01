-- 迁移 002：新增句子语义向量表（阿里云百炼 text-embedding-v4）
-- 新建库直接用 schema.sql；已有的库执行本文件：psql -d policydb -f migrations/002_sentence_embedding.sql

CREATE TABLE IF NOT EXISTS sentence_embedding (               -- 句子语义向量：跨期对齐、语义溯源用（派生数据，可重建）
    sentence_id  bigint NOT NULL REFERENCES sentence ON DELETE CASCADE,
    model        text NOT NULL,                  -- 模型@维度，例：text-embedding-v4@1024（维度不同的向量不能混用）
    embedding    halfvec NOT NULL,               -- 半精度、已 L2 归一化（内积 = 余弦相似度）
    created_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (sentence_id, model)
);
-- 每个模型一个“部分 + 表达式”HNSW 索引，供“找语义相近的句子”用；对齐本身在程序里两两计算，不依赖索引
CREATE INDEX IF NOT EXISTS sentence_embedding_v4_1024_hnsw ON sentence_embedding
    USING hnsw ((embedding::halfvec(1024)) halfvec_cosine_ops)
    WHERE model = 'text-embedding-v4@1024';
