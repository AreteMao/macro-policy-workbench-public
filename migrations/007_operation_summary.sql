-- 工具操作情况总表：18 张月度表合成一张，按跨期可比的口径（逆回购的两行按 tool_group 相加）
-- 每月每个项目一行。rows_merged > 1 表示这一行是几行原始数据相加得到的。
-- “-”（空值）不参与相加；一个项目当月全是“-”时，三个数都是空。
CREATE OR REPLACE VIEW operation_summary AS
SELECT period_label, period_start, min(ordinal) AS ordinal, category,
       coalesce(tool_group, tool) AS item,
       count(*)::int AS rows_merged,
       sum(injection) AS injection, sum(withdrawal) AS withdrawal, sum(net) AS net,
       min(unit) AS unit
FROM current_operation_stat
GROUP BY period_label, period_start, category, coalesce(tool_group, tool);
