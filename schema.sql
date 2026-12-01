-- =====================================================================
-- 中国政策文件库 · 本地数据库结构
-- 环境：PostgreSQL 16+，扩展 pgvector >= 0.8、pg_trgm
-- 建库：createdb -T template0 -E UTF8 --locale=C.UTF-8 policydb
--
-- 设计原则
--   1. 关系库是唯一事实来源；全文索引、向量索引都是派生物，可随时重建
--   2. 只增不改：原始文件按内容哈希保存；页面变了就新增快照，解析器升级就新增文本版本
--   3. 句子是全库的“坐标系”：跨期对比、模型标注、RAG 引用、快评引用都指向 sentence_id
-- =====================================================================

CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- 时区固定为北京时间：
--   timestamptz 的显示，以及 '2024-12-31' 这类不带时区的字面量（如时点查询的 as_of）都按会话时区解释；
--   不固定的话会跟着服务器所在地走（例如伦敦），截止时刻会差 7–8 小时
DO $$
BEGIN
    EXECUTE format('ALTER DATABASE %I SET timezone = %L', current_database(), 'Asia/Shanghai');
END $$;
SET timezone = 'Asia/Shanghai';   -- ALTER DATABASE 只对新连接生效，本次会话单独设置

-- ---------------------------------------------------------------------
-- 一、原始层：抓到什么存什么
-- ---------------------------------------------------------------------

CREATE TABLE source (
    source_id     serial PRIMARY KEY,
    name          text NOT NULL UNIQUE,          -- 例：人民银行-货币政策委员会例会
    base_url      text,
    channel       text NOT NULL,                 -- 官网栏目 / 新华社通稿 / 政策文件库 / 手工导入
    crawl_config  jsonb NOT NULL DEFAULT '{}',   -- 抓取频率、列表页规则等
    is_active     boolean NOT NULL DEFAULT true
);

CREATE TABLE raw_snapshot (
    snapshot_id    bigserial PRIMARY KEY,
    source_id      int REFERENCES source,
    url            text NOT NULL,
    content_sha256 char(64) NOT NULL,
    storage_path   text NOT NULL,                -- 例：raw/3f/3fa9...c1.pdf（按内容寻址，只增不改）
    mime_type      text,
    byte_size      bigint,
    first_seen_at  timestamptz NOT NULL DEFAULT now(),  -- 系统第一次见到这份内容：时点数据的根
    last_seen_at   timestamptz NOT NULL DEFAULT now(),  -- 之后再抓到相同内容，只更新这里
    http_meta      jsonb NOT NULL DEFAULT '{}',
    UNIQUE (url, content_sha256)                 -- 同一 URL 内容变了 = 新增一行，旧行保留
);

-- ---------------------------------------------------------------------
-- 二、文档层：逻辑文档、元数据、系列、版本
-- ---------------------------------------------------------------------

CREATE TABLE org (                               -- 机构名称归一，后续做发文网络、地区追踪都要用
    org_id         serial PRIMARY KEY,
    name           text NOT NULL UNIQUE,         -- 规范名：中国人民银行
    aliases        text[] NOT NULL DEFAULT '{}', -- 别名：人民银行、央行
    level          text,                         -- 中央 / 省 / 市 / 县
    region_code    char(6),                      -- 行政区划代码
    parent_org_id  int REFERENCES org
);

CREATE TABLE doc_series (                        -- 定期发布的文件系列：方向一的骨架
    series_id         serial PRIMARY KEY,
    code              text NOT NULL UNIQUE,      -- 例：pbc_mpr / pbc_mpc / politburo_econ / gov_work_report
    name              text NOT NULL,             -- 例：中国货币政策执行报告
    org_id            int REFERENCES org,
    frequency         text,                      -- quarterly / semiannual / annual / irregular
    section_template  jsonb,                     -- 各期标题 → section_key 的映射，跨期对齐用
    notes             text
);

CREATE TABLE document (
    document_id          bigserial PRIMARY KEY,
    title                text NOT NULL,
    doc_number           text,                   -- 文号
    doc_type             text,                   -- 文种：通知 / 意见 / 报告 / 新闻稿 / 答记者问 ...
    level                text,                   -- 中央 / 省 / 市 / 县
    region_code          char(6),
    -- 时间字段各司其职，不要混用
    issued_date          date,                   -- 成文日期
    published_at         timestamptz,            -- 官方发布时间（事件研究用）
    first_seen_at        timestamptz,            -- 系统首次抓到的时间，取相关快照中最早的（回测、复盘用）
    period_label         text,                   -- 所属期间：2024Q3 / 2024H1 / 2024；不定期系列用会议日期
    period_start         date,
    period_end           date,
    effective_from       date,                   -- 生效日期
    effective_to         date,                   -- 失效日期
    validity_status      text NOT NULL DEFAULT 'unknown'   -- 现行有效 / 已修改 / 已废止 / 已失效 / 未知
                         CHECK (validity_status IN ('effective', 'amended', 'repealed', 'expired', 'unknown')),
    series_id            int REFERENCES doc_series,
    canonical_url        text,
    canonical_version_id bigint,                 -- 当前用于检索和分析的文本版本（外键见下）
    canonical_since      timestamptz,            -- 在用版本是什么时候切换的
    pending_version_id   bigint,                 -- 替代版本：解析好了、后续步骤没做完（migrations/014；外键见下）
    pending_meta         jsonb,                  -- 替代版本的标题、发布日期等，切换时才写进来（processing/publish.py）
    pending_since        timestamptz,
    attrs                jsonb NOT NULL DEFAULT '{}',
    created_at           timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX document_series_period_uq ON document (series_id, period_label) WHERE series_id IS NOT NULL;
CREATE INDEX document_series_start_idx ON document (series_id, period_start);
CREATE INDEX document_published_idx    ON document (published_at);
CREATE INDEX document_first_seen_idx   ON document (first_seen_at);

CREATE TABLE document_issuer (                   -- 联合发文：一份文件可以有多个发文机关
    document_id  bigint REFERENCES document ON DELETE CASCADE,
    org_id       int REFERENCES org,
    role         text NOT NULL DEFAULT 'lead',   -- lead 主办 / joint 联合
    PRIMARY KEY (document_id, org_id)
);

CREATE TABLE document_tag (
    document_id  bigint REFERENCES document ON DELETE CASCADE,
    tag_type     text NOT NULL,                  -- domain（货币/财政/产业）/ industry / instrument / topic
    tag_value    text NOT NULL,
    method       text NOT NULL DEFAULT 'rule',   -- rule / llm / human
    confidence   real,
    PRIMARY KEY (document_id, tag_type, tag_value)
);
CREATE INDEX document_tag_value_idx ON document_tag (tag_type, tag_value);

CREATE TABLE document_relation (
    from_document_id  bigint REFERENCES document ON DELETE CASCADE,
    to_document_id    bigint REFERENCES document ON DELETE CASCADE,
    relation_type     text NOT NULL,             -- forwards 转发 / implements 配套落实 / amends 修订 / repeals 废止 / interprets 解读
    method            text NOT NULL DEFAULT 'rule',
    evidence          text,                      -- 判断依据的原文片段
    PRIMARY KEY (from_document_id, to_document_id, relation_type)
);

CREATE TABLE text_version (                      -- 一个快照经某个解析器得到的一份文本
    version_id   bigserial PRIMARY KEY,
    document_id  bigint NOT NULL REFERENCES document ON DELETE CASCADE,
    snapshot_id  bigint NOT NULL REFERENCES raw_snapshot,
    parser       text NOT NULL,                  -- 解析器+版本，例：pdf_v3；升级解析器就新增一行
    lang         text NOT NULL DEFAULT 'zh',
    full_text    text NOT NULL,                  -- 规范化后的全文（全半角、断行、页眉页脚已处理），所有偏移量基于它
    text_sha256  char(64) NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (snapshot_id, parser, lang)
);
ALTER TABLE document
    ADD CONSTRAINT document_canonical_version_fk
    FOREIGN KEY (canonical_version_id) REFERENCES text_version (version_id),
    ADD CONSTRAINT document_pending_version_fk
    FOREIGN KEY (pending_version_id) REFERENCES text_version (version_id);

-- 抓取交付和处理进度（migrations/014；断点恢复和分阶段可用，见 fetcher/STABILITY.md）
-- 一次抓取交付 = 一个官网页面 + 同次抓到的附件。入库时和 raw_snapshot 在同一个事务里写入，就是解析的待办。
CREATE TABLE delivery (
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
CREATE INDEX delivery_detail_idx ON delivery (source_id, detail_url, fetched_at DESC);
CREATE INDEX delivery_open_idx ON delivery (status) WHERE status IN ('pending', 'failed', 'held', 'incomplete');

CREATE TABLE delivery_file (                          -- 同次抓取的详情页和附件：历史附件可追溯
    delivery_id  bigint NOT NULL REFERENCES delivery ON DELETE CASCADE,
    snapshot_id  bigint NOT NULL REFERENCES raw_snapshot,
    role         text NOT NULL,                       -- detail / attachment
    is_main      boolean NOT NULL DEFAULT false,
    PRIMARY KEY (delivery_id, snapshot_id)
);

CREATE TABLE ingest_failure (                         -- 入不了库的清单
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

CREATE TABLE version_stage (                          -- 每个文本版本各步骤的进度和失败原因（processing/progress.py）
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

-- ---------------------------------------------------------------------
-- 三、结构层：章节、段落、句子
-- ---------------------------------------------------------------------

CREATE TABLE block (
    block_id       bigserial PRIMARY KEY,
    version_id     bigint NOT NULL REFERENCES text_version ON DELETE CASCADE,
    parent_id      bigint REFERENCES block,
    ordinal        int NOT NULL,                 -- 文内顺序
    block_type     text NOT NULL,                -- heading / paragraph / table / list_item / footnote
    heading_level  smallint,
    heading_path   text,                         -- 例：第五部分 货币政策趋势 > 二、下一阶段主要政策思路
    section_key    text,                         -- 规范化章节键，跨期对齐用，例：outlook.next_steps
    text           text NOT NULL,
    char_start     int NOT NULL,
    char_end       int NOT NULL,
    page_no        int,
    UNIQUE (version_id, ordinal)
);

CREATE TABLE sentence (
    sentence_id  bigserial PRIMARY KEY,
    version_id   bigint NOT NULL REFERENCES text_version ON DELETE CASCADE,
    block_id     bigint NOT NULL REFERENCES block ON DELETE CASCADE,
    ordinal      int NOT NULL,                   -- 全文内顺序
    text         text NOT NULL,
    char_start   int NOT NULL,
    char_end     int NOT NULL,
    norm_hash    char(32) NOT NULL,              -- 跨期精确比对用的 md5（v2：数字修复后按规范写法保留，其余标点空白去掉；processing/numbers.py）
    tokens       text,                           -- jieba 分词结果，空格分隔（加载政策术语自定义词典）
    tsv          tsvector GENERATED ALWAYS AS (to_tsvector('simple', coalesce(tokens, ''))) STORED,
    UNIQUE (version_id, ordinal)
);
CREATE INDEX sentence_tsv_idx   ON sentence USING gin (tsv);
CREATE INDEX sentence_trgm_idx  ON sentence USING gin (text gin_trgm_ops);  -- 任意片段溯源：LIKE '%保持流动性合理充裕%'（3 个字以上才走索引）
CREATE INDEX sentence_hash_idx  ON sentence (norm_hash);
CREATE INDEX sentence_block_idx ON sentence (block_id);

-- 句子画像：时间变量与数据变量（processing/slots.py，派生数据，可重建；按抽取器版本存放）
-- 对齐器的模板、数据更新判断、快评的“旧值 → 新值”都读这三张表
-- 每句一行：每一句都有时间变量；数据变量可以为空（n_values = 0 的定性句）
CREATE TABLE sentence_profile (
    sentence_id  bigint   NOT NULL REFERENCES sentence ON DELETE CASCADE,
    extractor    text     NOT NULL,              -- slots_v1
    ref_start    date     NOT NULL,              -- 时间变量：这句话说的是哪段时间（闭区间）
    ref_end      date     NOT NULL,
    ref_gran     text     NOT NULL,              -- day / month / quarter / half / ytd / year / range / since
    ref_basis    text     NOT NULL CHECK (ref_basis IN ('explicit', 'relative', 'carried', 'document')),
                                                 -- explicit：句内写了年份（2016年9月末）
                                                 -- relative：相对说法，按报告期换算（上半年、上季末、今年以来、没写年份的月份）
                                                 -- carried：本句没写年份，沿用本句前面或同段前文的年份
                                                 -- document：句内没有时间，继承报告期
    n_values     smallint NOT NULL,              -- 数据变量个数；0 = 定性句（期限、代码、序号不算）
    template     text     NOT NULL,              -- 时间换成 ⟨T⟩，数值换成 ⟨N⟩；单位、方向词、期限、代码原样保留，去掉标点空白
    tmpl_hash    char(32) NOT NULL,
    unparsed     text[]   NOT NULL DEFAULT '{}', -- 没被认领的数字（审计用，正常为空）
    PRIMARY KEY (sentence_id, extractor)
);

-- 句中每个时间表述一行
CREATE TABLE sentence_time (
    sentence_id  bigint   NOT NULL REFERENCES sentence ON DELETE CASCADE,
    extractor    text     NOT NULL,
    idx          smallint NOT NULL,
    char_start   int      NOT NULL,              -- 句内偏移（基于 sentence.text）
    char_end     int      NOT NULL,
    raw          text     NOT NULL,              -- 原文：上年同期 / 2021年末至2022年6月末
    t_start      date,                           -- 模糊时间（下一阶段、近期）为 NULL
    t_end        date,
    gran         text     NOT NULL,              -- day / month / quarter / half / ytd / year / range / since / vague
    role         text     NOT NULL CHECK (role IN ('ref', 'base', 'since', 'point')),
                                                 -- ref：所述时间；base：比较基期（比上年末、较上季末、上年同期）
                                                 -- since：起点（X以来、X以后）；point：时点（末、截至）
    basis        text     NOT NULL,              -- 同 ref_basis
    vague        text CHECK (vague IN ('past', 'present', 'future')),
    PRIMARY KEY (sentence_id, extractor, idx)
);

-- 句中每个数值一行（期限也记一行，unit_kind = tenor，不算数据变量）
CREATE TABLE sentence_value (
    sentence_id  bigint   NOT NULL REFERENCES sentence ON DELETE CASCADE,
    extractor    text     NOT NULL,
    idx          smallint NOT NULL,
    char_start   int      NOT NULL,              -- 数字本身在 sentence.text 里的位置（不含单位）
    char_end     int      NOT NULL,
    literal      text     NOT NULL,              -- 修复后的原样写法：-1.7、12.1、2~3（不丢小数点、负号）
    value        numeric,                        -- 带符号数值，从 literal 精确转换（不经过 float）；区间取下界
    value_hi     numeric,                        -- 区间上界；单值时等于 value
    scale        text     NOT NULL DEFAULT '',   -- 万亿 / 亿 / 万
    unit         text     NOT NULL DEFAULT '',   -- 原文单位（含量级）：万亿元、个百分点、%
    unit_kind    text     NOT NULL,              -- pct / pp / bp / amount_cny / amount_usd / amount_fx / multiple / count / index_pt
                                                 -- / area / weight / energy / volume / tenor / duration / none
    value_std    numeric,                        -- 换成基本单位：金额换成元，基点换成个百分点，‰ 换成 %
    direction    smallint NOT NULL DEFAULT 0,    -- 方向词：+1（增长、上升、多增、高）/ -1（下降、少增、低）/ 0
    kind         text     NOT NULL,              -- stock 存量 / flow 流量 / flow_diff 多增少增 / growth 增速变动 / delta 百分点变动
                                                 -- / level 水平 / share 占比 / tenor / duration
    basis        text,                           -- 比较方式：同比 / 环比 / 比年初 / 比上年末 …
    base_time    smallint,                       -- 对应的 sentence_time.idx（role = base）
    bound        text     NOT NULL DEFAULT 'eq', -- eq / approx（约、左右）/ ge（超过、以上、余）/ le（不到、以下）/ near（近）
    modality     text     NOT NULL DEFAULT 'actual',  -- actual / forecast（预计、目标）
    metric       text     NOT NULL DEFAULT '',   -- 指标上下文：数值左侧同一子句里的文字，去掉时间和方向词（如“广义货币供应量M2余额”）
    tenor        text,                           -- 所属期限（1年期、7天期），属于指标身份的一部分
    repaired     boolean  NOT NULL DEFAULT false,-- 数字是从“1 2. 1”这类拆开的写法修复出来的
    PRIMARY KEY (sentence_id, extractor, idx)
);
CREATE INDEX sentence_value_metric_idx ON sentence_value USING gin (metric gin_trgm_ops);

-- ---------------------------------------------------------------------
-- 四、检索层：RAG 用，可整体重建
-- ---------------------------------------------------------------------

CREATE TABLE chunk (
    chunk_id           bigserial PRIMARY KEY,
    version_id         bigint NOT NULL REFERENCES text_version ON DELETE CASCADE,
    document_id        bigint NOT NULL REFERENCES document ON DELETE CASCADE,  -- 冗余，方便按元数据过滤
    chunker            text NOT NULL,            -- 切块策略+版本，例：section_v1
    ordinal            int NOT NULL,
    chunk_type         text NOT NULL DEFAULT 'text' CHECK (chunk_type IN ('text', 'table')),
    heading_path       text,
    header             text,                     -- 嵌入时拼在正文前的块头：报告名、期次、发布日期、章节路径（不计入 text）
    text               text NOT NULL,            -- 正文块：本单位内的段落文字；表格块：图表标题 + 表格 + 注释
    char_start         int,                      -- 在 text_version.full_text 中覆盖的范围（正文块中间若夹着表格，表格不计入 text）
    char_end           int,
    first_sentence_id  bigint REFERENCES sentence,   -- 正文块的首句、末句；表格块为空
    last_sentence_id   bigint REFERENCES sentence,
    tokens             text,                     -- jieba 分词（章节标题 + 正文）
    tsv                tsvector GENERATED ALWAYS AS (to_tsvector('simple', coalesce(tokens, ''))) STORED,
    UNIQUE (version_id, chunker, ordinal),
    CHECK (chunk_type = 'table' OR (first_sentence_id IS NOT NULL AND last_sentence_id IS NOT NULL))
);
CREATE INDEX chunk_tsv_idx      ON chunk USING gin (tsv);
CREATE INDEX chunk_document_idx ON chunk (document_id);

CREATE TABLE chunk_embedding (
    chunk_id    bigint REFERENCES chunk ON DELETE CASCADE,
    model       text NOT NULL,                   -- 模型@维度，例：qwen3.7-text-embedding@1024
    embedding   halfvec NOT NULL,                -- 半精度、已 L2 归一化；不写死维度：换模型时新旧向量可以并存
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (chunk_id, model)
);
-- 每个模型建一个“部分 + 表达式”HNSW 索引（halfvec 索引上限 4000 维）
CREATE INDEX chunk_embedding_qwen37_1024_hnsw ON chunk_embedding
    USING hnsw ((embedding::halfvec(1024)) halfvec_cosine_ops)
    WHERE model = 'qwen3.7-text-embedding@1024';

CREATE TABLE sentence_embedding (               -- 句子语义向量：跨期对齐、语义溯源用（派生数据，可重建）
    sentence_id  bigint NOT NULL REFERENCES sentence ON DELETE CASCADE,
    model        text NOT NULL,                  -- 模型@维度，例：qwen3.7-text-embedding@1024（维度不同的向量不能混用）
    embedding    halfvec NOT NULL,               -- 半精度、已 L2 归一化（内积 = 余弦相似度）
    created_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (sentence_id, model)
);
-- 每个模型一个“部分 + 表达式”HNSW 索引，供“找语义相近的句子”用；对齐本身在程序里两两计算，不依赖索引
CREATE INDEX sentence_embedding_qwen37_1024_hnsw ON sentence_embedding
    USING hnsw ((embedding::halfvec(1024)) halfvec_cosine_ops)
    WHERE model = 'qwen3.7-text-embedding@1024';

-- ---------------------------------------------------------------------
-- 五、分析层：跨期对比、表述溯源、模型标注、快评
-- ---------------------------------------------------------------------

CREATE TABLE comparison (
    comparison_id    bigserial PRIMARY KEY,
    new_version_id   bigint NOT NULL REFERENCES text_version,
    base_version_id  bigint NOT NULL REFERENCES text_version,
    compare_type     text NOT NULL CHECK (compare_type IN ('prev', 'yoy', 'custom')),  -- 上一期 / 去年同期 / 自选
    aligner          text NOT NULL,              -- 对齐算法+版本
    created_at       timestamptz NOT NULL DEFAULT now(),
    deps             text,                       -- 算这组对比用的规则（画像抽取器、向量模型、配对模型）的指纹；为空的是迁移 014 以前算的，按 align_v6.LEGACY_DEPS（slots_v1）比
    UNIQUE (new_version_id, base_version_id, aligner)
);

CREATE TABLE sentence_change (
    change_id        bigserial PRIMARY KEY,
    comparison_id    bigint NOT NULL REFERENCES comparison ON DELETE CASCADE,
    change_type      text NOT NULL CHECK (change_type IN ('added', 'deleted', 'modified', 'moved', 'unchanged')),
                                                 -- 兼容列：align_v6 起由下面三列推出（migrations/009）
    new_sentence_id  bigint REFERENCES sentence,
    old_sentence_id  bigint REFERENCES sentence,
    section_key      text,
    similarity       real,                       -- 改写句与原句的相似度
    char_diff        jsonb,                      -- 字级增删，例：[{"op":"del","text":"稳健"},{"op":"ins","text":"适度宽松"}]
    importance       real,                       -- 重要性（规则或模型打分），快评按它排序
    subtype          text CHECK (subtype IN ('data_update', 'rewording', 'substantive')),  -- 改写子类型（migrations/005）；
                                                 -- align_v6 起是只读兼容列，等于 content（identical 时为空）
    score            real,                       -- 配对模型的“同一表述”概率（align_v5）
    link             text CHECK (link IN ('split', 'merge')),  -- 一拆多 / 多并一（多条记录共用一侧句子）
    slot_diff        jsonb,                      -- 数值和时间的逐项变化（migrations/008）：[{"slot":"value","metric":"M2余额","unit":"%","old":"8.3","new":"8.8",…}]
    text_diff        jsonb,                      -- 时间、数值换成 ⟨T⟩ ⟨N⟩ 之后的字级增删：只显示文字改动
    -- 三个维度（migrations/009，align_v6 起；旧对齐器的行为 NULL）
    match            text CHECK (match IN ('paired', 'added', 'deleted')),       -- 对应：配上了 / 本期新增 / 上期删除
    placement        text CHECK (placement IN ('same', 'moved')),                -- 位置：只对 paired 判断
    content          text CHECK (content IN ('identical', 'data_update', 'rewording', 'substantive')),
                                                 -- 内容：只对 paired 判断；对齐器分不出改写类型时为 NULL（待分类）。
                                                 -- 只放对齐器的结果，不回写标签。改写的标签在 rewrite_label，按句对并到视图
                                                 -- sentence_change_labeled（migrations/012）；规则提示见 analysis/rewrite_hints.py
    CHECK (new_sentence_id IS NOT NULL OR old_sentence_id IS NOT NULL),
    CONSTRAINT sentence_change_dims_ck CHECK (
        (match = 'paired'  AND placement IS NOT NULL AND new_sentence_id IS NOT NULL AND old_sentence_id IS NOT NULL) OR
        (match = 'added'   AND placement IS NULL AND content IS NULL AND old_sentence_id IS NULL) OR
        (match = 'deleted' AND placement IS NULL AND content IS NULL AND new_sentence_id IS NULL) OR
        match IS NULL
    )
);
CREATE INDEX sentence_change_cmp_idx ON sentence_change (comparison_id);

CREATE TABLE section_correspondence (            -- 由锚点句投票推出的章节对应（派生结果，可重建）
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
CREATE INDEX section_correspondence_cmp_idx ON section_correspondence (comparison_id);

CREATE TABLE phrase (                            -- 重点盯防的表述；存完整固定说法，避免被否定句误匹配
    phrase_id  serial PRIMARY KEY,
    text       text NOT NULL UNIQUE,             -- 例：适度宽松、保持流动性合理充裕、不搞大水漫灌
    category   text,                             -- stance / instrument / target / risk ...
    polarity   smallint CHECK (polarity IN (-1, 0, 1)),  -- -1 偏紧 / 0 中性 / 1 偏松
    note       text
);

CREATE TABLE phrase_occurrence (                 -- 由 sentence 表批量匹配生成，可重建
    phrase_id    int REFERENCES phrase ON DELETE CASCADE,
    sentence_id  bigint REFERENCES sentence ON DELETE CASCADE,
    PRIMARY KEY (phrase_id, sentence_id)
);
CREATE INDEX phrase_occurrence_sentence_idx ON phrase_occurrence (sentence_id);

CREATE TABLE annotation_run (                    -- 一次标注任务：模型、提示词、参数都记下来
    run_id         bigserial PRIMARY KEY,
    task           text NOT NULL,                -- 例：monetary_stance / forward_looking / instrument_extract
    annotator      text NOT NULL,                -- 模型名+版本，或 human:reviewer_a（人工标注也放这里，便于对照）
    prompt_sha256  char(64),                     -- 提示词指纹；提示词全文另行存档
    params         jsonb NOT NULL DEFAULT '{}',  -- 温度等
    created_at     timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE annotation (
    run_id       bigint REFERENCES annotation_run ON DELETE CASCADE,
    sentence_id  bigint REFERENCES sentence ON DELETE CASCADE,
    label        text,
    score        real,
    output       jsonb,                          -- 原始输出或结构化抽取结果，例：{"指标":"赤字率","数值":4.0,"单位":"%"}
    PRIMARY KEY (run_id, sentence_id)
);
CREATE INDEX annotation_sentence_idx ON annotation (sentence_id);

-- 改写标签（migrations/012）：Agent 按手册批量判断，写成文件，由用户运行 analysis/rewrite_labels.py 入库
CREATE TABLE rewrite_label (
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
CREATE INDEX rewrite_label_pair_idx ON rewrite_label (old_sentence_id, new_sentence_id);

-- sentence_change 左连接每个句对最新一次的标签。读标签一律读这个视图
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

-- 信号（migrations/013）：analysis/signals.py 计算，analysis/signal_review.py 写判断，查询服务只读；三个口径是三个视图
-- 核心层：每个核心指标、关键提法在每个文本版本里有没有（例会 series = pbc_mpc，只查提法）
CREATE TABLE signal_presence (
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
CREATE INDEX signal_presence_version_idx ON signal_presence (version_id);

CREATE TABLE change_signal (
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
CREATE INDEX change_signal_key_idx ON change_signal (signal_key);
CREATE INDEX change_signal_kind_idx ON change_signal (kind);

-- 哪些对比算过；零条也有一行
CREATE TABLE signal_status (
    comparison_id  bigint PRIMARY KEY REFERENCES comparison ON DELETE CASCADE,
    program        text NOT NULL,
    params         jsonb NOT NULL,                      -- 阈值、核心表指纹、标签指纹
    counts         jsonb NOT NULL,                      -- 各方法条数
    deleted        jsonb NOT NULL DEFAULT '{}',         -- 删除句 → 可能并入、季节性、句子链条期数（摘要的删除列表用）
    computed_at    timestamptz NOT NULL DEFAULT now()
);

-- Agent 的判断：run 是 annotation_run（task = 'signal_review'）
CREATE TABLE signal_verdict (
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
CREATE INDEX signal_verdict_key_idx ON signal_verdict (signal_key);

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

CREATE TABLE brief (
    brief_id            bigserial PRIMARY KEY,
    comparison_id       bigint REFERENCES comparison,
    content_md          text NOT NULL,
    cited_sentence_ids  bigint[] NOT NULL DEFAULT '{}',  -- 快评中每个判断引用的句子
    generator           text NOT NULL,                   -- 模型+提示词版本
    status              text NOT NULL DEFAULT 'draft'
                        CHECK (status IN ('draft', 'reviewed', 'sent', 'retracted')),
    reviewed_by         text,
    created_at          timestamptz NOT NULL DEFAULT now(),
    sent_at             timestamptz
);

-- 中央银行各项工具操作情况：月度数值表（来源 pbc_ops，详情页里的一张表）。每个文本版本一份
CREATE TABLE operation_stat (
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

-- ---------------------------------------------------------------------
-- 六、常用视图
-- ---------------------------------------------------------------------

-- 系列中的每一期，连同“上一期”“去年同期”：方向一自动对比的输入
CREATE VIEW series_edition AS
SELECT d.document_id,
       d.series_id,
       d.period_label,
       d.period_start,
       d.canonical_version_id,
       lag(d.document_id) OVER (PARTITION BY d.series_id ORDER BY d.period_start) AS prev_document_id,
       yoy.document_id AS yoy_document_id
FROM document d
LEFT JOIN document yoy
       ON yoy.series_id = d.series_id
      AND yoy.period_start = (d.period_start - interval '1 year')::date
WHERE d.series_id IS NOT NULL;

-- 各步骤要处理的版本：在用的 + 替代的（还没切换）。查询只用在用的（document.canonical_version_id）
CREATE VIEW working_version AS
SELECT document_id, canonical_version_id AS version_id, true AS canonical FROM document WHERE canonical_version_id IS NOT NULL
UNION ALL
SELECT document_id, pending_version_id, false FROM document WHERE pending_version_id IS NOT NULL;

-- 各文件“当前版本”的句子，附带章节和元数据：日常查询从这里出发
CREATE VIEW current_sentence AS
SELECT s.sentence_id,
       s.text,
       s.ordinal,
       s.norm_hash,
       b.section_key,
       b.heading_path,
       d.document_id,
       d.title,
       d.series_id,
       d.period_label,
       d.period_start,
       d.published_at,
       d.first_seen_at,
       d.level,
       d.region_code
FROM sentence s
JOIN block b    ON b.block_id = s.block_id
JOIN document d ON d.canonical_version_id = s.version_id;

-- 工具操作情况：各文件当前版本的数值
CREATE VIEW current_operation_stat AS
SELECT d.document_id, d.period_label, d.period_start, d.published_at,
       o.ordinal, o.category, o.tool, o.tool_group, o.injection, o.withdrawal, o.net, o.unit
FROM operation_stat o
JOIN document d ON d.canonical_version_id = o.version_id;

-- 工具操作情况总表：按跨期可比的口径（逆回购两行按 tool_group 相加），每月每个项目一行
CREATE VIEW operation_summary AS
SELECT period_label, period_start, min(ordinal) AS ordinal, category,
       coalesce(tool_group, tool) AS item,
       count(*)::int AS rows_merged,
       sum(injection) AS injection, sum(withdrawal) AS withdrawal, sum(net) AS net,
       min(unit) AS unit
FROM current_operation_stat
GROUP BY period_label, period_start, category, coalesce(tool_group, tool);
