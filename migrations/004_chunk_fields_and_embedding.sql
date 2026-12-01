-- 迁移 004：检索块支持表格块和全文定位；块向量改为 halfvec + qwen3.7-text-embedding 索引
-- 已有的库执行：psql -d policydb -f migrations/004_chunk_fields_and_embedding.sql
-- （chunk / chunk_embedding 此前为空；若已有数据，halfvec 类型转换会保留向量值）

ALTER TABLE chunk ADD COLUMN IF NOT EXISTS chunk_type text NOT NULL DEFAULT 'text';
ALTER TABLE chunk ADD COLUMN IF NOT EXISTS header text;
ALTER TABLE chunk ADD COLUMN IF NOT EXISTS char_start int;
ALTER TABLE chunk ADD COLUMN IF NOT EXISTS char_end int;
ALTER TABLE chunk ALTER COLUMN first_sentence_id DROP NOT NULL;
ALTER TABLE chunk ALTER COLUMN last_sentence_id DROP NOT NULL;
ALTER TABLE chunk DROP CONSTRAINT IF EXISTS chunk_chunk_type_check;
ALTER TABLE chunk ADD CONSTRAINT chunk_chunk_type_check CHECK (chunk_type IN ('text', 'table'));
ALTER TABLE chunk DROP CONSTRAINT IF EXISTS chunk_check;
ALTER TABLE chunk ADD CONSTRAINT chunk_check
    CHECK (chunk_type = 'table' OR (first_sentence_id IS NOT NULL AND last_sentence_id IS NOT NULL));

DROP INDEX IF EXISTS chunk_embedding_bge_m3_hnsw;
ALTER TABLE chunk_embedding ALTER COLUMN embedding TYPE halfvec USING embedding::halfvec;
CREATE INDEX IF NOT EXISTS chunk_embedding_qwen37_1024_hnsw ON chunk_embedding
    USING hnsw ((embedding::halfvec(1024)) halfvec_cosine_ops)
    WHERE model = 'qwen3.7-text-embedding@1024';
