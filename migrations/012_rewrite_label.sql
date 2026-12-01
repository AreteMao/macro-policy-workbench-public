-- 迁移 012：改写标签（rewrite_label）和自动并到主表的视图（sentence_change_labeled）
--   对象：align_v6 配对上、内容既非原样也非数据更新的句对（sentence_change.match = 'paired' AND content IS NULL）。
--   标签由 Agent 按手册批量判断，写成文件（annotations/rewrite_class/<run>/labels/*.jsonl），由用户自己跑命令入库：
--     .venv/bin/python -m analysis.rewrite_labels ingest annotations/rewrite_class/<run>
--   每个 <run> 目录是一个 annotation_run（task = 'rewrite_class'）：annotator 取文件头的模型 ID，prompt_sha256 是手册指纹，
--   params 记 run 名称、来源目录、已入库的文件。
--   键用句对 (old_sentence_id, new_sentence_id)，不用 change_id：align_v6 --recompute 会删掉对比并重新编号 change_id，
--   句对不变时标签照样接得上。change_id 只记下入库时的编号，不建外键。
--   不回写 sentence_change：重算对齐会删掉它的行，视图按句对把标签接回去。读标签一律读视图。
--   表名、字段和撤回过的 migrations/010 相同（010 已由 011 删除，试点数据不导入）。
-- 已有的库执行本文件：psql -d policydb -f migrations/012_rewrite_label.sql   （可重复执行）

BEGIN;

CREATE TABLE IF NOT EXISTS rewrite_label (
    run_id           bigint NOT NULL REFERENCES annotation_run ON DELETE CASCADE,
    old_sentence_id  bigint NOT NULL REFERENCES sentence ON DELETE CASCADE,
    new_sentence_id  bigint NOT NULL REFERENCES sentence ON DELETE CASCADE,
    change_id        bigint,                     -- 入库时的 sentence_change.change_id，只记录（重算对齐后会变）
    compare_type     text NOT NULL CHECK (compare_type IN ('prev', 'yoy', 'custom')),
    group_key        text NOT NULL,              -- 改动组：共用句子的配对并成一组，如 734+735>150（旧句>新句）
    label            text NOT NULL CHECK (label IN ('rewording', 'structural', 'replaced', 'substantive', 'uncertain')),
                                                 -- 性质：措辞 / 结构 / 换了一件事 / 实质 / 不确定
    output           jsonb NOT NULL DEFAULT '{}',  -- sentence_type、where、direction、flip、basis、confidence
    created_at       timestamptz NOT NULL DEFAULT now(),   -- 判断时间（标签文件头的 created）
    PRIMARY KEY (run_id, old_sentence_id, new_sentence_id)
);
CREATE INDEX IF NOT EXISTS rewrite_label_pair_idx ON rewrite_label (old_sentence_id, new_sentence_id);

-- sentence_change 左连接每个句对最新一次的标签（判断时间最晚；同时的取 run_id 大的）
DROP VIEW IF EXISTS sentence_change_labeled;
CREATE VIEW sentence_change_labeled AS
SELECT sc.*,
       lb.label,
       lb.output                     AS label_output,
       lb.run_id                     AS label_run,        -- annotation_run.run_id
       lb.annotator                  AS label_annotator,
       lb.created_at                 AS label_at,
       coalesce(lb.runs, 0)          AS label_runs,       -- 判过几次
       coalesce(lb.disagree, false)  AS label_disagree    -- 几次判的 label 不一致
FROM sentence_change sc
LEFT JOIN (
    SELECT DISTINCT ON (l.old_sentence_id, l.new_sentence_id)
           l.old_sentence_id, l.new_sentence_id, l.label, l.output, l.run_id, r.annotator, l.created_at,
           count(*) OVER w                         AS runs,
           min(l.label) OVER w <> max(l.label) OVER w AS disagree
    FROM rewrite_label l JOIN annotation_run r ON r.run_id = l.run_id
    WINDOW w AS (PARTITION BY l.old_sentence_id, l.new_sentence_id)
    ORDER BY l.old_sentence_id, l.new_sentence_id, l.created_at DESC, l.run_id DESC
) lb ON lb.old_sentence_id = sc.old_sentence_id AND lb.new_sentence_id = sc.new_sentence_id;

-- 查询服务的只读账号（rag/reader_role.sql 里的默认权限已覆盖新表，这里显式补一次）
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'policy_reader') THEN
        GRANT SELECT ON rewrite_label, sentence_change_labeled TO policy_reader;
    END IF;
END $$;

COMMIT;
