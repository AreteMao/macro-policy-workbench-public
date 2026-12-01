-- 迁移 011：删掉改写分类标签（撤回 migrations/010）
--   2026-11-22 决定：改写分类不入库。读到“改写（待分类）”时，回答问题的 Agent 按 policy-rag 的手册
--   （.agents/skills/policy-rag/rewrite_guideline.md）现场判断；规则只做提示（analysis/rewrite_hints.py），不存储。
--   试点数据已导出到 eval/archive/rewrite_pilot_2026Q3/（rewrite_label.jsonl、annotation_run.jsonl）。
--   时间指向（task = phrase_orientation）的标注不受影响。
-- 已有的库执行本文件：psql -d policydb -f migrations/011_drop_rewrite_label.sql

BEGIN;
DROP TABLE IF EXISTS rewrite_label;
DELETE FROM annotation_run WHERE task = 'rewrite_class';
COMMIT;
