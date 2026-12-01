-- 迁移 014：抓取交付登记、处理进度、替代版本（断点恢复和分阶段可用，见 fetcher/STABILITY.md）
--   delivery        一次抓取交付 = 一个官网页面 + 同次抓到的附件。入库时和 raw_snapshot 在同一个事务里写入，就是解析的待办。
--                   解析器按它记的正文快照选输入，不再从历史附件里挑最大的。
--   ingest_failure  入不了库的清单：来源、期次、原因、重试次数。
--   version_stage   每个文本版本各步骤的进度和失败原因（processing/progress.py 按实际数据刷新）。
--   document        pending_version_id 是解析好、还没做完后续步骤的替代版本；canonical_version_id 仍是查询用的那一版，
--                   等替代版本的切块、向量、对比、信号都好了，由 processing/publish.py 在一个事务里切换。
--   working_version 各步骤要处理的版本：在用的 + 替代的。
-- 只加表、加列、加视图，不改已有数据（canonical_since 用文本版本的写入时间补上）。
-- 已有的库执行本文件：psql -d policydb -f migrations/014_pipeline_state.sql   （可重复执行；在 013 之后）

BEGIN;

ALTER TABLE document
    ADD COLUMN IF NOT EXISTS canonical_since    timestamptz,                             -- 在用版本是什么时候切换的
    ADD COLUMN IF NOT EXISTS pending_version_id bigint REFERENCES text_version (version_id),  -- 替代版本：没做完的
    ADD COLUMN IF NOT EXISTS pending_meta       jsonb,                                   -- 替代版本的标题、发布日期等，切换时才写进 document
    ADD COLUMN IF NOT EXISTS pending_since      timestamptz;

UPDATE document d SET canonical_since = v.created_at
FROM text_version v WHERE v.version_id = d.canonical_version_id AND d.canonical_since IS NULL;

ALTER TABLE comparison ADD COLUMN IF NOT EXISTS deps text;   -- 算这组对比用的规则的指纹；为空的是迁移以前算的，按 analysis/align_v6.LEGACY_DEPS（slots_v1）比

CREATE TABLE IF NOT EXISTS delivery (
    delivery_id         bigserial PRIMARY KEY,
    delivery_key        text NOT NULL UNIQUE,         -- 清单里的交付编号；旧清单没有编号，用“清单名#详情页”
    source_id           int NOT NULL REFERENCES source,
    detail_url          text NOT NULL,
    detail_snapshot_id  bigint NOT NULL REFERENCES raw_snapshot,
    main_snapshot_id    bigint REFERENCES raw_snapshot,  -- 正文所在的快照：同次抓取的正文附件，或详情页本身；缺必需附件时为空
    list_title          text,
    list_date           text,
    published_date      date,                         -- 官网发布日期
    period_label        text,                         -- 从标题解析，登记和报错用
    manifest            text NOT NULL,
    fetched_at          timestamptz NOT NULL,
    status              text NOT NULL DEFAULT 'pending' CHECK (status IN
                        ('pending', 'parsed', 'failed', 'held', 'incomplete', 'superseded', 'skipped')),
                        -- 待解析 / 已解析 / 失败待重试 / 停下等人处理 / 缺必需附件 / 被同一页面更新的交付取代 / 来源不解析
    parsed_with         text,                         -- 解析器名；和现在的解析器不同就要重解析
    version_id          bigint REFERENCES text_version ON DELETE SET NULL,
    document_id         bigint REFERENCES document ON DELETE SET NULL,
    attempts            int NOT NULL DEFAULT 0,
    last_error          text,
    next_retry_at       timestamptz,
    created_at          timestamptz NOT NULL DEFAULT now(),
    updated_at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS delivery_detail_idx ON delivery (source_id, detail_url, fetched_at DESC);
CREATE INDEX IF NOT EXISTS delivery_open_idx ON delivery (status) WHERE status IN ('pending', 'failed', 'held', 'incomplete');

CREATE TABLE IF NOT EXISTS delivery_file (            -- 同次抓取的详情页和附件：历史附件可追溯
    delivery_id  bigint NOT NULL REFERENCES delivery ON DELETE CASCADE,
    snapshot_id  bigint NOT NULL REFERENCES raw_snapshot,
    role         text NOT NULL,                       -- detail / attachment
    is_main      boolean NOT NULL DEFAULT false,
    PRIMARY KEY (delivery_id, snapshot_id)
);

CREATE TABLE IF NOT EXISTS ingest_failure (
    manifest         text PRIMARY KEY,
    source_code      text,
    detail_url       text,
    list_title       text,
    period_label     text,
    error            text NOT NULL,
    attempts         int NOT NULL DEFAULT 1,
    held             boolean NOT NULL DEFAULT false,  -- 连续失败，移进 inbox/manifest/held 等人处理
    first_failed_at  timestamptz NOT NULL DEFAULT now(),
    last_failed_at   timestamptz NOT NULL DEFAULT now(),
    resolved_at      timestamptz
);

CREATE TABLE IF NOT EXISTS version_stage (
    version_id  bigint NOT NULL REFERENCES text_version ON DELETE CASCADE,
    stage       text NOT NULL CHECK (stage IN
                ('slots', 'chunk', 'embed_sentences', 'embed_chunks', 'publish', 'align', 'signals')),
    status      text NOT NULL CHECK (status IN ('pending', 'done', 'failed')),
    detail      text,                                 -- 没做完时差什么
    last_error  text,
    attempts    int NOT NULL DEFAULT 0,               -- 失败过几次
    done_at     timestamptz,
    updated_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (version_id, stage)
);

CREATE OR REPLACE VIEW working_version AS
SELECT document_id, canonical_version_id AS version_id, true AS canonical FROM document WHERE canonical_version_id IS NOT NULL
UNION ALL
SELECT document_id, pending_version_id, false FROM document WHERE pending_version_id IS NOT NULL;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'policy_reader') THEN
        GRANT SELECT ON delivery, delivery_file, ingest_failure, version_stage, working_version TO policy_reader;
    END IF;
END $$;

COMMIT;
