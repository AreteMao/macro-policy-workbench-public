-- align_v5：句子变化增加子类型、配对得分、拆分/合并标记
-- 子类型：data_update（只换了数字期间）/ rewording / substantive；v5 目前只判 data_update，其余改写留空
-- score：配对模型给出的“同一表述”概率（0–1）；原样句与 v4 规则下的记录为空
-- link：split = 上期一句拆成本期多句（多条记录共用同一 old_sentence_id）；merge = 上期多句并成本期一句
ALTER TABLE sentence_change
    ADD COLUMN IF NOT EXISTS subtype text CHECK (subtype IN ('data_update', 'rewording', 'substantive')),
    ADD COLUMN IF NOT EXISTS score   real,
    ADD COLUMN IF NOT EXISTS link    text CHECK (link IN ('split', 'merge'));
