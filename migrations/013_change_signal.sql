-- 迁移 013：信号（change_signal）、核心层出现矩阵（signal_presence）、Agent 的判断（signal_verdict）和三个口径的视图
--   由 analysis/signals.py 计算写入，analysis/signal_review.py 写判断；查询服务只读。
--   一条信号一行，全部存，不按门槛删；门槛只在下面的视图里用，改门槛只改视图，不重算。
--   signal_key 是稳定键（期次、类型、旧句编号、分句位置或指标的哈希）：重算以后同一条信号键不变，判断接得上。
--   align_v6 --recompute 删 comparison 时，信号和状态级联删除，由 analysis.signals run 补算；判断按 signal_key 存，不跟着删。
--   “之后又出现”是未来信息，不存。
-- 已有的库执行本文件：psql -d policydb -f migrations/013_change_signal.sql   （可重复执行；在 012 之后）

BEGIN;

-- 核心层：每个核心指标、关键提法在每个文本版本里有没有（例会 series = pbc_mpc，只查提法）
CREATE TABLE IF NOT EXISTS signal_presence (
    item_kind     text NOT NULL CHECK (item_kind IN ('indicator', 'phrase')),
    item_key      text NOT NULL,
    version_id    bigint NOT NULL REFERENCES text_version ON DELETE CASCADE,
    series        text NOT NULL,
    present       boolean NOT NULL,
    sentence_ids  bigint[] NOT NULL DEFAULT '{}',
    excerpt       text NOT NULL DEFAULT '',             -- 第一处命中的原文片段
    fingerprint   text NOT NULL,                        -- 两张表和程序的指纹（presence.fingerprint）
    PRIMARY KEY (item_kind, item_key, version_id)
);
CREATE INDEX IF NOT EXISTS signal_presence_version_idx ON signal_presence (version_id);

CREATE TABLE IF NOT EXISTS change_signal (
    signal_id         bigserial PRIMARY KEY,
    signal_key        text NOT NULL,
    comparison_id     bigint NOT NULL REFERENCES comparison ON DELETE CASCADE,
    program           text NOT NULL,
    kind              text NOT NULL CHECK (kind IN ('silent', 'gap', 'flip', 'section', 'table')),
    methods           text[] NOT NULL CHECK (methods <@ ARRAY['core','claim','group','clause','topic','section','table',
                                                             'flip_value','flip_word','label'] AND cardinality(methods) > 0),
    old_sentence_ids  bigint[] NOT NULL DEFAULT '{}',
    new_sentence_ids  bigint[] NOT NULL DEFAULT '{}',
    group_key         text,                             -- 改动组编号，同标签文件的 group；删除句为空
    section           text,                             -- 上期所在章节
    layer             text CHECK (layer IN ('政策表述', '已做事项', '形势数据')),
    domestic          boolean NOT NULL,
    rotating          boolean NOT NULL,
    item_key          text,                             -- 核心层的指标或提法
    clause            text,                             -- 断档的分句、没了的标题或表题
    char_start        int,
    char_end          int,
    metric_names      text[] NOT NULL DEFAULT '{}',
    category          text,                             -- growth / flow / delta / level / basis / share
    basis_old         text,
    basis_new         text,
    literal_old       text,
    literal_new       text,
    unit              text,
    direction_old     smallint,
    direction_new     smallint,
    l                 int NOT NULL,                     -- 往回连续几期（核心层按出现矩阵，其余按各自的口径）
    k                 int NOT NULL,                     -- 过去 8 期里几期
    l_strict          int,                              -- 断档分句按严的历史门槛
    k_strict          int,
    chain_l           int,                              -- 删除句的句子链条期数
    first_period      text,
    reworded          boolean NOT NULL,                 -- 本期有分句 fuzz.ratio ≥ 72，可能换了说法
    seasonal          boolean NOT NULL,
    merged_to         bigint,                           -- 可能并入的本期句
    in_mpc            boolean NOT NULL,                 -- 同季度例会仍有
    moved_to          bigint,                           -- 同一指标在本期另一句
    excerpt           text NOT NULL,
    detail            jsonb NOT NULL,                   -- 各方法自己的期数和分类：{"core": {"l":…,"k":…}, "group": {"cls":…,"fate":…}}
    UNIQUE (comparison_id, signal_key)
);
CREATE INDEX IF NOT EXISTS change_signal_key_idx ON change_signal (signal_key);
CREATE INDEX IF NOT EXISTS change_signal_kind_idx ON change_signal (kind);

-- 哪些对比算过；零条也有一行
CREATE TABLE IF NOT EXISTS signal_status (
    comparison_id  bigint PRIMARY KEY REFERENCES comparison ON DELETE CASCADE,
    program        text NOT NULL,
    params         jsonb NOT NULL,                      -- 阈值、核心表指纹、标签指纹
    counts         jsonb NOT NULL,                      -- 各方法条数
    deleted        jsonb NOT NULL DEFAULT '{}',         -- 删除句 → 可能并入、季节性、句子链条期数（摘要的删除列表用）
    computed_at    timestamptz NOT NULL DEFAULT now()
);

-- Agent 的判断：run 是 annotation_run（task = 'signal_review'）
CREATE TABLE IF NOT EXISTS signal_verdict (
    run_id         bigint NOT NULL REFERENCES annotation_run ON DELETE CASCADE,
    signal_key     text NOT NULL,
    verdict        text NOT NULL CHECK (verdict IN ('gone', 'moved', 'renamed', 'rebased', 'merged', 'qualitative', 'not_comparable')),
    aliases        text[] NOT NULL DEFAULT '{}',
    evidence_ids   bigint[] NOT NULL DEFAULT '{}',
    importance     smallint CHECK (importance BETWEEN 0 AND 2),
    reason         text NOT NULL DEFAULT '',
    check_status   text NOT NULL CHECK (check_status IN ('pass', 'rejected')),
    check_detail   text NOT NULL DEFAULT '',
    created_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, signal_key)
);
CREATE INDEX IF NOT EXISTS signal_verdict_key_idx ON signal_verdict (signal_key);

DROP VIEW IF EXISTS signal_confirmed;
DROP VIEW IF EXISTS signal_broad;
DROP VIEW IF EXISTS signal_strict;
DROP VIEW IF EXISTS change_signal_v;

-- 接上期次、系列、最新一次判断（判断时间最晚；同时的取 run_id 大的）
CREATE VIEW change_signal_v AS
SELECT s.*, ds.code AS series, n.period_label AS period, o.period_label AS base_period, c.compare_type,
       n.published_at, n.period_start,
       v.verdict, v.aliases AS verdict_aliases, v.evidence_ids, v.importance AS verdict_importance, v.reason AS verdict_reason,
       v.check_status, v.check_detail, v.run_id AS verdict_run, v.annotator AS verdict_annotator, v.created_at AS verdict_at
FROM change_signal s
JOIN comparison c ON c.comparison_id = s.comparison_id
JOIN document n ON n.canonical_version_id = c.new_version_id
JOIN document o ON o.canonical_version_id = c.base_version_id
JOIN doc_series ds ON ds.series_id = n.series_id
LEFT JOIN (
    SELECT DISTINCT ON (sv.signal_key) sv.*, r.annotator
    FROM signal_verdict sv JOIN annotation_run r ON r.run_id = sv.run_id
    ORDER BY sv.signal_key, sv.created_at DESC, sv.run_id DESC
) v ON v.signal_key = s.signal_key;

-- 严：核心层往回连续 8 期以上，或数值反转
CREATE VIEW signal_strict AS
SELECT * FROM change_signal_v
WHERE ('core' = ANY(methods) AND l >= 8) OR 'flip_value' = ANY(methods);

-- 宽：几种方法的并集，宁可多报，只给 Agent 筛，不能用来统计
CREATE VIEW signal_broad AS
SELECT * FROM change_signal_v
WHERE methods && ARRAY['core', 'topic', 'flip_value', 'flip_word', 'label']
   OR ('claim' = ANY(methods) AND domestic AND category <> 'delta'
       AND greatest((detail #>> '{claim,k}')::int, (detail #>> '{claim,k_name}')::int) >= 4)
   OR ('group' = ANY(methods) AND detail #>> '{group,fate}' <> 'moved'
       AND (detail #>> '{group,cls}' IN ('b', 'd') OR (detail #>> '{group,k}')::int >= 4))
   OR ('clause' = ANY(methods) AND (detail #>> '{clause,k}')::int >= 4)
   OR (methods && ARRAY['section', 'table'] AND l >= 4);

-- 确认：严，加上宽里最新判断为“没了”而且程序复核通过的
CREATE VIEW signal_confirmed AS
SELECT * FROM signal_strict
UNION ALL
SELECT b.* FROM signal_broad b
WHERE b.verdict = 'gone' AND b.check_status = 'pass'
  AND NOT (('core' = ANY(b.methods) AND b.l >= 8) OR 'flip_value' = ANY(b.methods));

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'policy_reader') THEN
        GRANT SELECT ON signal_presence, change_signal, signal_status, signal_verdict,
                        change_signal_v, signal_strict, signal_broad, signal_confirmed TO policy_reader;
    END IF;
END $$;

COMMIT;
