# 改写分类试点存档（2026Q3，2026-11-21）

这是试点存档，不再使用，任何工具都不读这里。

试点做法（已停用）：规则 + DeepSeek 给执行报告 2026Q3 对上一期的 212 行“改写（待分类）”批量打标签，Agent 独立双标，合并后存库表 `rewrite_label`。
2026-11-22 用户决定改写分类不用 DeepSeek、不做双标和金标准、库里不存改写标签；现在的做法是规则提示（`analysis/rewrite_hints.py`）加回答时按手册判（`.agents/skills/policy-rag/rewrite_guideline.md`）。
库表 `rewrite_label` 和 task = `rewrite_class` 的 `annotation_run` 已由 `migrations/011_drop_rewrite_label.sql` 删除。

| 文件 | 内容 |
|---|---|
| `annotation_run.jsonl` | 删库前 task = `rewrite_class` 的 7 个 run（3、5 DeepSeek；4、8 规则；6 Agent；7、9 合并） |
| `rewrite_label.jsonl` | 删库前 `rewrite_label` 全部 859 行（键：run_id、old_sentence_id、new_sentence_id） |
| `rewrite_labels_agent.jsonl` | Agent 独立标注的 192 组 |
| `rewrite_review.csv` | 双标分歧 85 组（未裁决） |
| `rewrite_reference.jsonl` | 参照集（金标准里的措辞 / 实质句对）89 对的分类结果 |
| `merge_rewrite_labels.py` | 合并双标的脚本（依赖已删除的 `analysis/rewrite_class.py`，不能再运行） |
| `rewrite_class.py` | 试点时的分类器全文（改名前的 `analysis/rewrite_class.py`） |
| `rewrite_guideline_v1.md` | 试点时给批量标注用的手册 |
| `logs/` | 试点运行日志（标注、合并、参照集） |
