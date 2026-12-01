-- 迁移 001：新增章节对应表（align_v4 起使用）
-- 新建库直接用 schema.sql；已有的库执行本文件：psql -d policydb -f migrations/001_section_correspondence.sql

CREATE TABLE IF NOT EXISTS section_correspondence (            -- 由锚点句投票推出的章节对应（派生结果，可重建）
    comparison_id    bigint NOT NULL REFERENCES comparison ON DELETE CASCADE,
    granularity      text NOT NULL CHECK (granularity IN ('section', 'part')),  -- 小节 / 部分
    new_section      text,                       -- 本期编号路径，例：第四部分/一/（二）
    new_section_key  text,                       -- 本期章节名路径
    old_section      text,                       -- 上期（或去年同期）编号路径
    old_section_key  text,
    anchors          int NOT NULL,               -- 支撑这一对应的锚点句数（原样句 + 高相似句）
    new_share        real,                       -- 本期这一节的锚点中，落在上期这一节的比例
    old_share        real,                       -- 上期这一节的锚点中，落在本期这一节的比例
    relation         text NOT NULL CHECK (relation IN ('match', 'merge', 'split', 'partial', 'title_only', 'new', 'dropped')),
    -- match 一一对应；merge 本期这一节由上期几节合并而来；split 上期这一节拆到本期几节；
    -- partial 两边都只占一部分；title_only 没有锚点、只是标题相同（整节重写，仅供参考，不参与配对加分）；
    -- new 本期新出现（无锚点）；dropped 上期有、本期找不到
    CHECK (new_section IS NOT NULL OR old_section IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS section_correspondence_cmp_idx ON section_correspondence (comparison_id);
