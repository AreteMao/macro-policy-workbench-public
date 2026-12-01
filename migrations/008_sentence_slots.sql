-- 迁移 008：句子的时间变量与数据变量（processing/slots.py，抽取器 slots_v1）
-- 三张派生表，可以重建，按抽取器版本存放（与 sentence_embedding 一样）；重跑抽取不需要重新解析 PDF。
-- 已有的库执行本文件：psql -d policydb -f migrations/008_sentence_slots.sql
-- 然后：python -m processing.slots --rehash（norm_hash 换 v2 口径）、python -m processing.slots（抽取）

-- 每句一行：每一句都有时间变量；数据变量可以为空（n_values = 0 的定性句）
CREATE TABLE IF NOT EXISTS sentence_profile (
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
CREATE TABLE IF NOT EXISTS sentence_time (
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
CREATE TABLE IF NOT EXISTS sentence_value (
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
CREATE INDEX IF NOT EXISTS sentence_value_metric_idx ON sentence_value USING gin (metric gin_trgm_ops);

-- 跨期对比：数值和时间的逐项变化、模板上的文字改动（align_v6 起）
ALTER TABLE sentence_change
    ADD COLUMN IF NOT EXISTS slot_diff jsonb,    -- [{"slot":"value","metric":"M2余额","unit":"%","old":"8.3","new":"8.8","dir_old":1,"dir_new":1}, …]
    ADD COLUMN IF NOT EXISTS text_diff jsonb;    -- 时间、数值换成 ⟨T⟩ ⟨N⟩ 之后的字级增删：只显示文字改动
