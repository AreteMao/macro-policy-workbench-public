-- =====================================================================
-- 常用查询示例
-- 写法：psql 变量（\set 一行是示例值）；在应用代码里换成参数占位符即可
-- 运行：psql -d policydb -f queries.sql
-- =====================================================================

\set series 'pbc_mpr'
\set phrase '适度宽松'
-- as_of 按库的默认时区（Asia/Shanghai）解释，即北京时间 2024-12-31 00:00
\set as_of '2024-12-31'

-- ---------------------------------------------------------------------
-- 1. 每一期的“上一期”和“去年同期”：方向一自动对比的输入
-- ---------------------------------------------------------------------
SELECT e.period_label  AS 本期,
       p.period_label  AS 上一期,
       y.period_label  AS 去年同期
FROM series_edition e
LEFT JOIN document p ON p.document_id = e.prev_document_id
LEFT JOIN document y ON y.document_id = e.yoy_document_id
WHERE e.series_id = (SELECT series_id FROM doc_series WHERE code = :'series')
ORDER BY e.period_start;

-- ---------------------------------------------------------------------
-- 2. 表述溯源
-- ---------------------------------------------------------------------
-- 2a. 汇总：某个说法在某系列中出现过几期、第一次和最近一次
SELECT count(DISTINCT document_id)                              AS 出现期数,
       (array_agg(period_label ORDER BY period_start))[1]       AS 首次出现,
       (array_agg(period_label ORDER BY period_start DESC))[1]  AS 最近出现
FROM current_sentence
WHERE series_id = (SELECT series_id FROM doc_series WHERE code = :'series')
  AND text LIKE '%' || :'phrase' || '%';   -- 3 个字以上走 trigram 索引；两字词（降准、降息）改用分词全文检索

-- 2b. 逐期时间线：看一个说法何时出现、何时消失
SELECT e.period_label                AS 期间,
       count(cs.sentence_id) > 0     AS 是否出现,
       string_agg(cs.text, ' / ')    AS 原句
FROM series_edition e
LEFT JOIN current_sentence cs
       ON cs.document_id = e.document_id
      AND cs.text LIKE '%' || :'phrase' || '%'
WHERE e.series_id = (SELECT series_id FROM doc_series WHERE code = :'series')
GROUP BY e.period_label, e.period_start
ORDER BY e.period_start;

-- 2c. 某一句话以前原样出现过吗（忽略标点和空白；数字按规范写法比，1.2 ≠ 12）
SELECT sentence_id AS sid FROM current_sentence WHERE text = '保持流动性合理充裕。' ORDER BY period_start DESC LIMIT 1 \gset
SELECT cs.period_label, cs.title, cs.text
FROM current_sentence cs
WHERE cs.norm_hash = (SELECT norm_hash FROM sentence WHERE sentence_id = :sid)
  AND cs.sentence_id <> :sid
ORDER BY cs.period_start;

-- ---------------------------------------------------------------------
-- 3. 快评输入：某次对比的变化清单，按重要性排序
-- ---------------------------------------------------------------------
-- align_v6 起变化分三个维度：match 对应（paired / added / deleted）、placement 位置（same / moved）、
-- content 内容（identical / data_update / 待分类为空）；一字未改、留在原地的句对也记录（change_type = unchanged），这里过滤掉。
-- slot_diff 是数据变化（旧值 → 新值），text_diff 是去掉数字和时间以后的文字改动。
SELECT max(comparison_id) AS cid FROM comparison WHERE aligner = 'align_v6' \gset
SELECT sc.match        AS 对应,
       sc.placement    AS 位置,
       sc.content      AS 内容,
       sc.section_key  AS 章节,
       o.text          AS 上期原句,
       n.text          AS 本期原句,
       sc.slot_diff    AS 数据变化,
       sc.text_diff    AS 文字改动
FROM sentence_change sc
LEFT JOIN sentence o ON o.sentence_id = sc.old_sentence_id
LEFT JOIN sentence n ON n.sentence_id = sc.new_sentence_id
WHERE sc.comparison_id = :cid
  AND sc.change_type <> 'unchanged'
ORDER BY sc.importance DESC NULLS LAST, coalesce(n.ordinal, o.ordinal);

-- 3b. 按指标和时间查数：M2 余额增速（句子画像 sentence_value / sentence_time，processing/slots.py）
SELECT cs.period_label, p.ref_start, p.ref_end, p.ref_basis, v.literal || v.unit AS 数值, v.direction, v.basis, cs.text
FROM sentence_value v
JOIN sentence_profile p ON p.sentence_id = v.sentence_id AND p.extractor = v.extractor
JOIN current_sentence cs ON cs.sentence_id = v.sentence_id
WHERE v.extractor = 'slots_v1' AND v.metric LIKE '%M2%余额%' AND v.kind = 'growth' AND v.modality = 'actual'
ORDER BY p.ref_end, cs.period_start;

-- ---------------------------------------------------------------------
-- 4. RAG 混合检索：元数据过滤 + 向量召回 + 关键词召回，用 RRF 融合
-- ---------------------------------------------------------------------
-- 演示用：拿库里某个块的向量充当“问题向量”；实际由应用把问题嵌入后作为参数传入
SELECT embedding::text AS qvec FROM chunk_embedding WHERE model = 'qwen3.7-text-embedding@1024' ORDER BY chunk_id LIMIT 1 \gset
\set q_tokens '适度宽松 货币政策'
-- q_tokens 是问题的分词结果，必须用入库时同一套 jieba 词典；
-- plainto_tsquery 要求全部词命中，想放宽可改用 to_tsquery('simple', '适度宽松 | 货币政策')

SET hnsw.iterative_scan = relaxed_order;   -- pgvector >= 0.8：带过滤条件时继续扫描，避免返回不足 k 条
-- 数据量小时规划器会直接精确计算，这是正常的；数据量大了自动改走 HNSW 近似索引。
-- 过滤条件很窄（比如只查一个系列）又想要精确结果时，把下面两处 ::halfvec(1024) 换成 ::halfvec，
-- 表达式和索引对不上，就会对过滤后的子集逐条精确计算。

WITH vec AS (              -- 向量召回：语义相近
    SELECT chunk_id, row_number() OVER (ORDER BY dist) AS r
    FROM (
        SELECT e.chunk_id,
               e.embedding::halfvec(1024) <=> :'qvec'::halfvec(1024) AS dist
        FROM chunk_embedding e
        JOIN chunk c    ON c.chunk_id = e.chunk_id
        JOIN document d ON d.document_id = c.document_id
        WHERE e.model = 'qwen3.7-text-embedding@1024'     -- 必须带上，才能命中对应模型的部分索引
          AND d.canonical_version_id = c.version_id       -- 只检索当前版本
          AND d.published_at <= :'as_of'                  -- 时间过滤；做回测时改用 first_seen_at
          AND d.level = '中央'                            -- 其他元数据过滤：机关、系列、效力状态等
        ORDER BY e.embedding::halfvec(1024) <=> :'qvec'::halfvec(1024)
        LIMIT 50
    ) t
),
kw AS (                    -- 关键词召回：精确术语
    SELECT chunk_id, row_number() OVER (ORDER BY rank DESC) AS r
    FROM (
        SELECT c.chunk_id,
               ts_rank(c.tsv, plainto_tsquery('simple', :'q_tokens')) AS rank
        FROM chunk c
        JOIN document d ON d.document_id = c.document_id
        WHERE c.tsv @@ plainto_tsquery('simple', :'q_tokens')
          AND d.canonical_version_id = c.version_id
          AND d.published_at <= :'as_of'
          AND d.level = '中央'
        ORDER BY rank DESC
        LIMIT 50
    ) t
)
SELECT c.chunk_id,
       d.title,
       d.published_at::date              AS 发布日期,
       c.heading_path,
       left(c.text, 40)                  AS 片段,
       round(sum(1.0 / (60 + u.r)), 4)   AS rrf_score      -- 两路排名都靠前的优先
FROM (SELECT * FROM vec UNION ALL SELECT * FROM kw) u
JOIN chunk c    ON c.chunk_id = u.chunk_id
JOIN document d ON d.document_id = c.document_id
GROUP BY c.chunk_id, d.title, d.published_at, c.heading_path, c.text
ORDER BY rrf_score DESC
LIMIT 10;

-- ---------------------------------------------------------------------
-- 5. 时点查询：截至某个时刻，系统已经掌握的某系列文件（回测、复盘用）
-- ---------------------------------------------------------------------
SELECT period_label, title, published_at, first_seen_at
FROM document
WHERE series_id = (SELECT series_id FROM doc_series WHERE code = :'series')
  AND first_seen_at <= :'as_of'
ORDER BY period_start DESC
LIMIT 4;

-- ---------------------------------------------------------------------
-- 6. 刷新重点表述的出现记录（phrase_occurrence），新文件入库后执行
--    数据量大时在应用里按短语逐个执行，模式是常量才能用上 trigram 索引
-- ---------------------------------------------------------------------
INSERT INTO phrase_occurrence (phrase_id, sentence_id)
SELECT p.phrase_id, s.sentence_id
FROM phrase p
JOIN sentence s ON s.text LIKE '%' || p.text || '%'
ON CONFLICT DO NOTHING;
