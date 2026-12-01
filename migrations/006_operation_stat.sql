-- 中央银行各项工具操作情况：月度数值表（来源 pbc_ops，详情页里的一张表）
-- 每个文本版本一份；日常查询用视图 current_operation_stat（只取各文件的当前版本）
CREATE TABLE IF NOT EXISTS operation_stat (
    version_id    bigint NOT NULL REFERENCES text_version ON DELETE CASCADE,
    ordinal       int NOT NULL,                  -- 表内行序（不含表头）
    category      text NOT NULL,                 -- 工具类型，原文：准备金 / 中央银行贷款 / 公开市场业务
    tool          text NOT NULL,                 -- 工具名称，原文照录；口径变过，不要直接跨期拼接
    tool_group    text,                          -- 跨期可比的口径（config 里的 [table.groups]），例：逆回购
    injection     numeric,                       -- 投放；原文是“-”时为空，不是 0
    withdrawal    numeric,                       -- 回笼
    net           numeric,                       -- 净投放（原文数字，不是算出来的）
    unit          text NOT NULL,                 -- 亿元
    PRIMARY KEY (version_id, ordinal)
);

CREATE OR REPLACE VIEW current_operation_stat AS
SELECT d.document_id, d.period_label, d.period_start, d.published_at,
       o.ordinal, o.category, o.tool, o.tool_group, o.injection, o.withdrawal, o.net, o.unit
FROM operation_stat o
JOIN document d ON d.canonical_version_id = o.version_id;
