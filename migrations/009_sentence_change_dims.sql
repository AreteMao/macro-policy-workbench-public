-- 迁移 009：句子变化拆成三个维度（align_v6 起）
--   match     对应：paired 配上了 / added 本期新增 / deleted 上期删除（一拆多、多并一仍记在 link，match = paired）
--   placement 位置：same / moved，只对 paired 判断
--   content   内容：identical / data_update / rewording / substantive，只对 paired 判断；暂时分不出改写类型时为 NULL（待分类）
-- change_type 暂时保留做兼容（由三列推出，新增取值 unchanged = 原样留在原地）；subtype 等于 content（identical 时为空）。
-- 旧对齐器（align_v4 / align_v5）写的历史行三列都为 NULL，不回填；需要的话用 align_v6 重算。
-- 已有的库执行本文件：psql -d policydb -f migrations/009_sentence_change_dims.sql

ALTER TABLE sentence_change
    ADD COLUMN IF NOT EXISTS match     text CHECK (match IN ('paired', 'added', 'deleted')),
    ADD COLUMN IF NOT EXISTS placement text CHECK (placement IN ('same', 'moved')),
    ADD COLUMN IF NOT EXISTS content   text CHECK (content IN ('identical', 'data_update', 'rewording', 'substantive'));

ALTER TABLE sentence_change DROP CONSTRAINT IF EXISTS sentence_change_dims_ck;
ALTER TABLE sentence_change ADD CONSTRAINT sentence_change_dims_ck CHECK (
    (match = 'paired'  AND placement IS NOT NULL AND new_sentence_id IS NOT NULL AND old_sentence_id IS NOT NULL) OR
    (match = 'added'   AND placement IS NULL AND content IS NULL AND old_sentence_id IS NULL) OR
    (match = 'deleted' AND placement IS NULL AND content IS NULL AND new_sentence_id IS NULL) OR
    match IS NULL                        -- 旧对齐器（align_v4 / align_v5）写的历史行
);

-- change_type 的取值加上 unchanged（建表时列上的 CHECK 自动命名为 sentence_change_change_type_check）
ALTER TABLE sentence_change DROP CONSTRAINT IF EXISTS sentence_change_change_type_check;
ALTER TABLE sentence_change ADD CONSTRAINT sentence_change_change_type_check
    CHECK (change_type IN ('added', 'deleted', 'modified', 'moved', 'unchanged'));
