# 宏观政策工作台

用户要求“审查”“验收”或“检查执行 agent 的改动”时，使用 `macro-review`。审查流程保存在 [.agents/skills/macro-review/SKILL.md](.agents/skills/macro-review/SKILL.md)。执行任务交接时给出目标版本或改动文件、预期行为、复跑入口和实际结果。讲解任务按用户关心的架构或数据流展开。

回答货币政策执行报告、例会新闻稿的内容问题时，使用 `policy-rag`（[.agents/skills/policy-rag/SKILL.md](.agents/skills/policy-rag/SKILL.md)），用 MCP 服务 `policy` 的工具查询，不用 `psql` 直连数据库。服务说明见 [rag/README.md](rag/README.md)。日常查询在使用目录里进行（用 `desk/make_desk.py` 生成，见 [desk/使用说明.md](desk/使用说明.md)），根目录用于开发和审查。

改动 Python 后，执行层交付前、审查层验收最终版本时，在项目根目录运行 `.venv-lint/bin/ruff check .`。项目环境已经装有同版本 Ruff 时也可运行 `ruff check .`。新环境可用以下命令安装独立的检查工具。

```sh
python3 -m venv .venv-lint
.venv-lint/bin/python -m pip install -r requirements-lint.txt
```
