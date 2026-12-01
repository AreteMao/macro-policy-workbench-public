-- 已撤回：2026-11-22 由 migrations/011_drop_rewrite_label.sql 删除。新库不要执行本文件；保留只为记录迁移历史。
-- 迁移 010：待分类改写的分类标签（rewrite_label）
--   对象：align_v6 配对上、内容既非原样也非数据更新的句对（sentence_change.match = 'paired' AND content IS NULL）。
--   每次标注是一个 annotation_run（task = 'rewrite_class'）：规则（rules_v1）、模型（DeepSeek）、Agent 双标、合并结果各一个。
--   键用句对 (old_sentence_id, new_sentence_id)，不用 change_id：align_v6 --recompute 会删掉对比并重新编号 change_id，
--   句对不变时标签照样接得上。change_id 只记下标注时的编号，不建外键。
--   sentence_change.content 仍只放对齐器的结果，不回写。代码见 analysis/rewrite_class.py，手册见 analysis/rewrite_guideline.md。
-- 已有的库执行本文件：psql -d policydb -f migrations/010_rewrite_label.sql

CREATE TABLE IF NOT EXISTS rewrite_label (
    run_id           bigint NOT NULL REFERENCES annotation_run ON DELETE CASCADE,
    old_sentence_id  bigint NOT NULL REFERENCES sentence ON DELETE CASCADE,
    new_sentence_id  bigint NOT NULL REFERENCES sentence ON DELETE CASCADE,
    change_id        bigint,                     -- 标注时的 sentence_change.change_id，只记录（重算对齐后会变）
    compare_type     text NOT NULL CHECK (compare_type IN ('prev', 'yoy', 'custom')),
    group_key        text NOT NULL,              -- 改动组：共用句子的配对并成一组，如 734+735>150（旧句>新句）
    label            text NOT NULL CHECK (label IN ('rewording', 'structural', 'replaced', 'substantive', 'uncertain')),
                                                 -- 性质：措辞 / 结构 / 换了一件事 / 实质 / 不确定
    output           jsonb NOT NULL DEFAULT '{}',  -- 其余字段：改在哪、方向、主题、方向反转、证据、理由、置信度、重要性……
    created_at       timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, old_sentence_id, new_sentence_id)
);
CREATE INDEX IF NOT EXISTS rewrite_label_pair_idx ON rewrite_label (old_sentence_id, new_sentence_id);

-- 查询服务的只读账号（rag/reader_role.sql 里的默认权限已覆盖新表，这里显式补一次）
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'policy_reader') THEN
        GRANT SELECT ON rewrite_label TO policy_reader;
    END IF;
END $$;
