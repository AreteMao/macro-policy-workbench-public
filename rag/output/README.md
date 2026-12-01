# rag/output：程序和 Agent 生成的文件

| 子目录 | 放什么 | 谁写 | 能不能删 |
|---|---|---|---|
| `docs/` | 某期全文，如 `pbc_mpr_2026Q3.md` | 程序（`document`、`prepare_comparison`） | 可以删，删了能重建 |
| `excerpts/` | 按说法摘录，如 `pbc_mpr_2026Q1-2026Q3_物价合理回升等2词.md` | 程序（`excerpt`） | 可以删，删了能重建 |
| `compare/` | 两期对照稿，如 `pbc_mpr_2026Q3_vs_2026Q2.md`；变化摘要，如 `pbc_mpr_2026Q3_vs_2026Q2_summary.md`（执行报告 2016Q1 起） | 程序（`prepare_comparison`） | 可以删，删了能重建 |
| `signal_review.csv` | 给用户判的信号抽样表（真没了吗、值不值得看） | 程序（`eval/signal_review_csv.py`）写，用户填 | 填过的不要删 |
| `reports/` | 分析报告和读书笔记（`<名称>_notes.md`） | Agent | 不要随手删 |

- `docs/`、`excerpts/`、`compare/` 里的原文都由 `rag/docfiles.py` 从库里渲染，不经 AI 转述；每个文件开头有官方页面和原文件链接。
- 文件第一行记程序版本、库版本和正文哈希。库没变时工具直接复用已有文件，所以生成时间是第一次生成的时间。
- 整份报告对比先读变化摘要（`_summary.md`），再按条目里的行号读对照稿和全文。
- 格式和规则见 `rag/README.md`“原文文件”一节，摘要的截取规则和各类上限见其中“变化摘要”，信号的方法和门槛见“信号”。
