# 查询服务（RAG）

本目录提供一个本机 MCP 服务 `policy`，给 Claude Code 和 Codex 查询货币政策文本库；Agent 的使用说明是 skill `policy-rag`；日常查询在单独的使用目录里进行。三者分工如下：

| | MCP 服务（本目录） | 使用说明（skill） | 使用目录（`desk/`） |
|---|---|---|---|
| 解决什么 | 怎么查：检索、读原文、对比、时间线；生成全文、摘录、对照稿文件 | 怎么用：四条线（原文、对比、信号、核对）、回答方式、保留的规则、已知问题 | 在哪用：日常查询和开发分开，AI 不读开发规则，功能卡只在这里生效 |
| 位置 | `rag/tools.py`（查询函数）、`rag/docfiles.py`（原文文件）、`rag/verify.py`（引文核对）、`rag/mcp_server.py`（MCP 外壳） | `.agents/skills/policy-rag/`，只有一份；`.claude/skills/policy-rag` 是指向它的相对软链接（`../../.agents/skills/policy-rag`），Claude Code 从这里读：核心 `SKILL.md`（不超过 120 行），按需读的附件 `card.md`（功能卡）、`report_compare.md`（整份报告对比）、`changes.md`（单处改动怎么判）、`signals.md`（文本信号口径）、`known_issues.md`（引用定位和已知问题），以及 `section_task.md`、`rewrite_guideline.md` | 仓库里只有模板和脚本：`desk/AGENTS.md.tmpl`、`desk/使用说明.md`、`desk/make_desk.py`；真实目录由用户运行脚本生成，见下文“使用目录” |
| 保证什么 | 只读账号、语句超时、每条结果带出处、返回篇幅有上限；原文文件由程序渲染、不经转述，只写输出目录 | Agent 按统一的方式回答：先答后展开，出处放文末，长的写成文件 | 本机路径不进仓库；`--check` 报告链接、配置、功能卡和仓库是否一致 |

改写判断手册 `rewrite_guideline.md` 整份算指纹（`analysis/rewrite_labels.py`、`analysis/rewrite_todo.py`），也整份写进标注提示：改一个字节，进行中的标签批次就续不上。回答格式的改动放在 `SKILL.md` 和附件里，不改手册；要改手册得开新的一批，由用户决定（`tests/test_rag_tools.py` 把指纹钉在 `f8f07d82`）。

限制：Windows 默认不建软链接，在 Windows 上克隆后 `.claude` 下的说明会失效。本项目只在 macOS 上运行，暂不处理。

查询函数是普通 Python：第一个参数是数据库连接，返回 dict，可以单独测试，也能在终端里直接调用。MCP 只是外面薄薄一层。

## 工具

| 工具 | 回答什么 | 读哪些表 |
|---|---|---|
| `list_documents` | 有哪些期、哪天发布、某期的章节目录（每节段数、句数、起始页）和专栏列表；每期可读、可检索、可对比到哪一步，还差什么 | `document`、`doc_series`、`block`，状态见下文“可用状态” |
| `search` | 某主题在报告里怎么说。向量和关键词各召回 60 块，用 RRF 融合；可按系列、期次、章节、`as_of`、正文 / 表格过滤 | `chunk`、`chunk_embedding` |
| `read` | 按句（带前后句）、按可读定位（第几段第几句）、按检索块、按期次加章节读原文，逐句带编号和定位 | `sentence`、`block`、`chunk` |
| `compare` | 两期逐句改动（align_v6），默认包含数据更新，标出方向反转。<br>内容摘要与正文重复的改动并成一组；没配上的一删一增，语义余弦 ≥ 0.80 时提示可能是大幅改写。<br>汇总按部分、按专栏给出改动分布，`coverage` 报告本会话累计看过多少行。<br>待分类改写附规则提示 `hints`，拆分合并附 `group`；`show="hinted"` 只看带提示的改写，见下文 | `comparison`、`sentence_change`、`sentence_embedding` |
| `phrase_timeline` | 某说法哪些期出现、起止、断档，每期的时间指向。<br>不在清单里的说法逐句穷举原文；可以用 `\|` 一次查几个同义说法，可以支持“没有出现”的结论 | `phrase`、`phrase_occurrence`、`annotation` |
| `verify` | 交付前核对引文清单（`rag/verify.py`）：只查引号里的文字是否逐字在所引句子或块里。交清单，不交回答全文，见下文 | `sentence`、`chunk`、`block` |
| `document` | 生成某期全文文件，返回路径、大小、章节目录和行号，不返回正文（`rag/docfiles.py`，见下文“原文文件”） | `document`、`raw_snapshot`、`block`、`sentence`、`chunk` |
| `excerpt` | 按说法逐句穷举、扩展到段落或整节、相邻段合并，生成摘录文件；可加语义检索补充。返回统计和每期行号，列出无命中的期次 | 同上，加 `phrase`、`phrase_occurrence`、`sentence_embedding` |
| `signals` | 少了什么、断了什么、反了什么（严、确认、宽三个口径；每期条数；核心指标和提法逐期有没有） |
| `signal_evidence` | 一条信号的证据 |
| `prepare_comparison` | 整份报告对比：变化摘要、对照稿、本期全文、上期全文四份文件（摘要只做执行报告 2016Q1 起），返回行号对照表 `line_map` | 同上，加 `comparison`、`sentence_change`、`section_correspondence` |

### 改写（待分类）：规则提示 + 回答时按手册判

对齐器分不出措辞还是实质的改写（`sentence_change.content IS NULL`），由 Agent 按手册 `.agents/skills/policy-rag/rewrite_guideline.md`（只有这一份，`.claude` 下是指向 `.agents` 的软链接）批量判断，入库后是**改写标签**（见下一节）。有标签的直接用；没有标签的（新的一期还没批量判断、例会、同比），回答问题的 Agent 读到“改写（待分类）”时现场判断，写出性质、改在哪、方向和依据，并写明“现场判断”。

`compare` 另给两样线索，都由 `analysis/rewrite_hints.py` 现场算，不存储，任何系列、期次、相邻期或同比都一样：

- `hints`：规则提示，注明“规则提示，不是结论”。三种：
  - 可能只是措辞：差异只涉及标点、“和 ↔ 、”、编号前缀、“此外，”“同时，”、括号缩写；
  - 力度词约定表：只有一处改动、正好是手册第七节里的一对，给出约定的判法，如“适时 → 继续：约定为实质·条件时机”；
  - 疑似方向反转：删掉一个方向词、加上它的反义词，如“下降 → 上涨”，是不是同一指标要读原句确认。
- `group`：共用一个句子的配对（拆分、合并）同组，组内各行共用提示。
- `show="hinted"`：只返回带提示的改写，按重要性排序。一两个字的实质改动和数据句里藏着的方向反转按重要性排得很后，用它单独捞出来。
- `summary.hinted_rewrites`：带三种提示的行数。

排序仍按 `sentence_change.importance`（align_v6）。2026-11-21 的批量分类试点已撤回（`migrations/011` 删了相关库表），存档在 `eval/archive/rewrite_pilot_2026Q3/`，不再使用，不导入。

### 改写标签

标签由 Agent 批量判断，写成文件；由**用户自己**运行命令入库；查询服务和写报告的 Agent 只读，MCP 没有写库的工具。

- **表** `rewrite_label`（`migrations/012_rewrite_label.sql`，库里先执行一次）：键是 `(run_id, old_sentence_id, new_sentence_id)`，不用 `change_id`，重算对齐以后句对没变就接得上；`label` 取 `rewording`（措辞）、`structural`（结构）、`replaced`（换了一件事）、`substantive`（实质）、`uncertain`（不确定）；`output` 是标签文件里的其余字段。`created_at` 是判断时间（文件头的 `created`）。每个 run 目录一条 `annotation_run`（`task = 'rewrite_class'`，`prompt_sha256` 是手册的完整指纹）。
- **视图** `sentence_change_labeled`：`sentence_change` 左连接每个句对最新一次的标签（判断时间最晚的），加 `label`、`label_output`、`label_run`、`label_annotator`、`label_at`、`label_runs`（判过几次）、`label_disagree`（几次判的不一致）。不回写 `sentence_change`：重算对齐会删掉它的行，视图按句对把标签接回去。读标签一律读视图（`rewrite_labels.comparison_labels`）；库里没有视图时当作没有标签。
- **入库**：先 `--dry-run`（只读账号，只校验、只统计），再正式写入。

```bash
psql -d policydb -f migrations/012_rewrite_label.sql
```

```bash
.venv/bin/python -m analysis.rewrite_labels ingest annotations/rewrite_class/<run> --dry-run
```

```bash
.venv/bin/python -m analysis.rewrite_labels ingest annotations/rewrite_class/<run>
```

  逐个文件校验：文件头和每组标签的格式、手册指纹、`run` 等于目录名、同一 run 的模型一致、组在现在的对比里存在（`rewrite_hints.components` 现算，对齐重算过、对不上的报“组不存在”）。有错的文件整份跳过并列出前几条错误，没错的写入。每组展开到组内每一行待分类改写，组内的数据更新、原样行不写。可以重复运行：同一个 run 名称沿用同一条 `annotation_run`，写过的句对跳过，所以跑了一半就可以先入一次。换了模型或手册要换 run 名称。
- **标签文件**：`labels/*.jsonl`，第一行文件头，之后每行一组。

  | 字段 | 取值 |
  |---|---|
  | 文件头 | `annotator`、`series`、`period`、`base_period`、`against`（prev / yoy）、`comparison_id`、`aligner`（align_v6）、`guide`（手册指纹前 8 位）、`run`、`batch`、`created`（带时区的 ISO 时间） |
  | `group` | 组编号，如 `734+735>150`；同一文件里只出现一次 |
  | `sentence_type` | 政策表述、已做事项、形势判断、数据叙述 |
  | `label` | 上面五个值 |
  | `where` | 立场、目标、力度、工具措施、对象范围、条件时机、形势判断、数据口径；`substantive` 至少一项，其他为 `[]` |
  | `direction` | 偏松、偏紧、中性、看不出、转好、转差、不变；`substantive` 必填，其他为 `null` |
  | `flip` | “指标，旧方向 → 新方向”，没有为 `null` |
  | `basis` | 依据，不超过 30 字 |
  | `confidence` | `high`、`low` |
- **用在哪**：`compare` 每条附 `label`（判法、反转、依据、来源）；对照稿的改写附一行“已判：实质·目标，看不出（模型 X，run N）”，文件头写已判、未判的组数；摘要见下。一组里每行待分类改写都判过、判法相同，才算已判。
- **新的一期怎么来标签**：用 `analysis/rewrite_todo.py`（导出清单、分批、校验）跑这组对比，再 `ingest`。没跑之前摘要照旧按重要性列改写。

### 引文核对 `verify`

输入是引文清单，不是回答全文。回答的 Agent 把每个引号的文字和它所引的编号列出来：

```json
[{"quote": "价格总水平预期目标相匹配", "sentence_ids": [28], "tag": "证据 #3"},
 {"quote": "引导社会融资规模……相匹配", "sentence_ids": [28]},
 {"quote": "表格里的一格", "chunk_id": 1234}]
```

- `quote`：引号里的文字，2–800 字；`sentence_ids`（一个或几个句编号）和 `chunk_id`（引表格时的块编号）至少给一个；`tag` 原样返回。每次最多 200 条，超出报错，请分批。
- **通过**：引文出现在所引的句子、同一文本版本里连续句子拼起来的文字、或所引的块里。忽略空白、引号和全角半角；“……”表示省略，各段按顺序出现即可。
- **没通过**：原因是编号不存在、不在所引句子里、没给编号三种之一；附 `suggest`，在全库找这段文字实际在哪（优先清单里引过的期次，最多 3 处），用短定位“句 N · 期次 · 章节 · 第几段第几句”。
- 只核对引号。数字要核对，就连同原文片段一起放进引号（如“同比增长8.0%”）。第二次起只交上次没通过、改过的条目。

返回：

```json
{"passed": false, "checked": 68, "ok": 67,
 "problems": [{"index": 12, "tag": "证据 #5", "quote": "物价合理回升", "cited": [28],
               "reason": "不在所引句子里", "suggest": ["句 3046 · 2026Q3 · 例会 · 第3段第3句", "…"]}]}
```

`index` 是清单里的下标（从 0 开始）；只列没通过的条目，最多 60 条（多出的记在 `more_problems`）。

### 原文文件：`document`、`excerpt`、`prepare_comparison`

原文不经 AI 转述：查找、摘录、对比用的材料都由 `rag/docfiles.py` 从库里渲染成 Markdown 文件，放在 `rag/output/`（目录说明见 `rag/output/README.md`）。MCP 只返回路径、大小（字数、估算 token）、章节目录和行号、计数，Agent 用 Read 按行号读。

| 子目录 | 文件 | 例 |
|---|---|---|
| `docs/` | 全文 | `pbc_mpr_2026Q3.md` |
| `excerpts/` | 摘录；同名而请求不同时加短哈希 | `pbc_mpr_2026Q1-2026Q3_物价合理回升等2词.md` |
| `compare/` | 对照稿、变化摘要 | `pbc_mpr_2026Q3_vs_2026Q2.md`、`pbc_mpr_2026Q3_vs_2026Q2_summary.md` |
| `reports/` | Agent 写的笔记和报告，程序不碰 | — |

- **文件头**：标题、系列、期次、发布日期；官方页面 `document.canonical_url`；原文件 `raw_snapshot.url`（执行报告是 PDF，例会是网页），只给链接，不复制原件；生成时间、程序版本、库版本 `version_id`。
- **确定性**：同样的库内容渲染出同样的正文。第一行记程序版本、库版本和正文哈希，没变就复用已有文件（不重写，生成时间保持第一次的）。
- **大小估算**：汉字和中文标点按 1 字 1 token，其余字符按 3 个 1 token。

**全文**：Markdown 标题层级同 `heading_path`；每个正文段落一行，行首 `¶N` 是本节第几段（与 cite 的“第几段”一致），每句前标句编号，如 `¶1 〔146〕加大中长期资金投放力度。〔147〕中国人民银行……`；表格照录成 Markdown 表格并标检索块编号（`verify` 的 `chunk_id`）；图表标题、注释留在原位置，标〔图表标题〕〔注释〕；例会新闻稿没有章节，只有段。开头有章节目录，写明每节（含下级）的起止行号。

**摘录** `excerpt(phrases, series, period | period_from / period_to, unit, semantic, query)`：

- 找句：`phrases` 用 `|` 隔开，逐句穷举，匹配规则同 `phrase_timeline`（单个说法在重点表述清单里时用清单的出现记录和排除规则，否则逐句查原文、忽略引号）。`semantic=True` 时再用 `query` 做向量检索补充，命中标“语义命中”，与词组命中分开计数。
- 语义阈值：余弦 ≥ 0.70，每期最多 10 句。标定（2026-11-22，不调接口）：用库里 2025Q1–2026Q3 执行报告的 80 个 6–16 字短句（多是段首主题句）的句向量当提问，看最近的句子里有多少与提问共有一个两字以上的实词：

  | 余弦 ≥ | 0.60 | 0.65 | 0.70 | 0.75 | 0.80 |
  |---|---|---|---|---|---|
  | 共有实词的比例 | 0.67 | 0.82 | 0.90 | 0.96 | 1.00 |
  | 每个提问在 7 期里命中几句 | 54 | 26 | 14 | 7 | 4 |

  0.70 是精度约九成、每期仍有两句左右命中的折中。真实提问由百炼向量化（与 `search` 同一模型、同为 document 模式），短提问的余弦分布可能略低，以后用召回标注集复核。
- 扩展：命中句扩展到所在段落；`unit="section"` 扩展到整节。同一节里段号相连或重叠的段并成一处摘录。先按期次排，期内按原文顺序。
- 输出：每期一节，节头带期次和两个链接；每处摘录前写章节路径和段号；命中句加粗，段末注明命中的词（语义命中写余弦）。没命中的期次也列出，写“该期无命中”。
- 统计：命中句数（词组 / 语义）、段数、按期、按章节分布，`no_hit_periods`；`exhaustive` 为真表示逐句穷举了所选范围内全部正文，可以支持否定性结论。
- 上限：一次最多 40 期、200 段（扩展、合并之后）。超出时报错，给各期段数，请收窄范围。

**对照稿** `prepare_comparison(period, series="pbc_mpr", against="prev")`：一次生成本期全文、上期（或去年同期）全文、对照稿和变化摘要（见下）。对照稿以本期全文的顺序为底，按本期章节组织：

| 类型 | 写法 |
|---|---|
| 原样 | 不标，`〔句 N = 上期 M〕` 加原句 |
| 数据更新 `〔数〕` | 新句，下一行“数据：指标 旧值 → 新值”（`slot_diff`）；方向反转另标 `〔反转〕` |
| 改写 `〔改〕` | 新句，下一行字级差异 `[-删-]{+加+}`（`char_diff`）；相同的字不到四成时差异读不出来，改列“上期：”原句。有规则提示的附“提示：”；配对分低于 0.70 的标“可能配错” |
| 拆分、合并 `〔改·合并〕` 等 | 同一组只出现一次，列出组内全部新旧句，差异按各句连起来比；组里其他句子不挨着时，原位置留一行指回去 |
| 新增 `〔新〕` | 照录 |
| 删除 `〔删〕~~旧句~~` | 插回上期原来的位置（见下） |
| 移动 `〔移〕` | 注明上期所在章节 |
| 表格 | 不比较内容，只写“见本期全文 块 N / 上期全文 块 M”（按表题去掉表号、年月数字后配对） |

- **删除句的位置**：
  1. 上期同一节里、它前面最近一个配上且没搬家的句子，插在那句对应的本期句之后；
  2. 前面没有：找同一节里它后面最近的一个，插在对应的本期句之前（交接文档只写了第 1、3 条；只按第 1、3 条，节首删去的句子会落到节末，离原来的上下文很远）；
  3. 都没有：放在对应本期章节的末尾，章节对应取 `section_correspondence`。
- **章节有无**：上期有、本期没有对应章节的（多是专栏），在文件末尾“上期独有章节”整节照录，删除句标删除，搬到本期的句子标〔移出〕；本期新出现的章节，标题后标〔新〕。章节对应取锚点最多的一条；只有 1 个锚点的专栏对应不算（两个专栏常因一句泛泛的定义被配上，讲的不是一回事）。
- **句编号**：每处改动都写新旧句编号，如 `〔句 150 ← 上期 734、735〕`。
- **统计**：文件开头是全报告统计（同 `compare` 的 `summary`）、图例、章节目录（每节在对照稿、本期全文、上期全文里的起止行号）；每节开头一行是本节（含下级）的原样、数据更新、改写、新增、删除、方向反转各几处。
- **“可能配错”的阈值 0.70**：align_v6 的改写配对分几乎都在 0.5 以上。对齐金标准里能对上的 198 对：配对分 ≥ 0.9 的 180 对准确率 0.99，< 0.9 的 18 对 0.83，< 0.7 的 7 对 0.86。样本少，0.70 只作提醒。拆分、合并组按组内最高的配对分算；2026Q3 对 2026Q2 的 212 行待分类改写里配对分 < 0.70 的有 15 行，按组算后对照稿标出 13 处。
- **返回**：`files` 里四份文件的路径和大小（`summary` 排第一），`line_map`：每一部分（列到第二级）在对照稿、本期全文、上期全文里的起止行号；`note` 是“先读摘要；按条目里的行号读对照稿和全文，不通读”。不生成摘要时 `files` 里没有 `summary`，`summary_skipped` 写明原因。

实测（2026Q3 对 2026Q2）：本期全文 46,331 字（估算 3.6 万 token），上期全文 46,388 字（3.6 万），对照稿 102,007 字（7.8 万），合计约 15 万 token。全文比“约 2.9 万字”多出来的是表格、句编号和段号；对照稿大是因为这一期原样句只有 71 / 602，改写句既列新句又列差异，删除的 246 句全部照录。

**变化摘要** `rag/summary.py`，`prepare_comparison` 一并生成 `compare/<系列>_<本期>_vs_<上期>_summary.md`。对照稿读得多、抓不住重点，摘要由程序先压缩、先找重点，Agent 先读它，再按条目里的行号读原文。

- **范围**：只做执行报告 `pbc_mpr`，2016Q1 起；2016 年以前锚点少，专栏、行业分析识别不全。例会 `pbc_mpc` 这一轮不做。`against="yoy"` 也生成。
- **复用对照稿**：行、改动组、章节对应、规则提示、删除句归属都取自对照稿的 `Redline`（渲染时记下每个条目所在章节和行号 `placed`）。节点计数加上轮换内容的条目，就是对照稿该节开头的统计（测试逐节核对）。
- **确定性**：同其他文件，第一行记对比、库版本、手册指纹和正文哈希（正文里写程序版本 `summary_v3`），没变就复用。
- **第一层（本期目录）**：按本期全文顺序，内容摘要、第一部分……第五部分，粒度到“部分 > 一级小节”；部分开头直接带句子的（如“第一部分货币信贷概况”下的一句）单成一个节点。更下级的（一）（二）不单列，条目里写小节名。每个节点一行：对应上期哪一节和关系（`section_correspondence`，同对照稿的取法）、计数（原样、数据更新、改写、新增、删除、方向反转，只计正文）、对照稿、本期全文、上期全文的行号。只有原样的节点压成一行。上期有、本期找不到对应章节的放在最后的“上期独有章节”。
- **轮换内容**：章节路径里有“专栏”或“行业分析”的，按专栏、行业分析整块单列一行（“行业分析”下的同名小节连续 4 期以上都有的按正文处理，如 2023Q3 以前的“房地产行业”；规则在 `analysis/sections.py`、`Corpus.lasting`）：本期的标题、句数、两份文件的行号；上期的、本期不再出现的（没有强对应到本期的轮换内容）标题和句数，按上期所在小节的对应关系归到本期节点。不计入计数，也不进第二层。一条改动两边的句子全在轮换内容里才算轮换：正文句挪进专栏（如 2026Q3 的 383 ← 854，普惠小微贷款余额挪进专栏5）算正文，条目写“专栏5”，正文句不会因此被藏起来。
- **专栏要点**：本期每个专栏在轮换内容那一行下面另列要点句：每段第一句，以及“一是、二是……”“首先”“下一步”开头的句子；每句 40 字以内（`POINT_SNIP`），每个专栏最多 8 句（`POINT_MAX`，多了先留后一类），附句号和对照稿行号；图表标题不要。上期不再出现的专栏、行业分析只列标题。
- **第二层（固定顺序，空的不写）**：

  | 类型 | 每节最多列 | 排序 | 其余 |
  |---|---|---|---|
  | 整块没了（小节、固定表） | 不限 | 往回期数 | — |
  | 断档 | 5 | 核心在前，再确认；“例会仍有”的在后；往回期数 | 宽口径只写计数 |
  | 沉默 | 5 | 核心在前，再确认；往回期数 | 宽口径只写计数 |
  | 方向反转 | 5 | 数值反转在前，再按重要性 | 写计数 |
  | 改写 | 8 组 | 重要性（`sentence_change.importance`，组取最大） | 写计数，附规则提示的分类计数 |
  | 新增、删除 | 各 5 | 重要性 | 写计数和对照稿行号范围 |
  | 数据更新 | 5 | 原文顺序 | 写计数 |
  | 原样 | — | — | 只写计数 |

  整块没了、断档、沉默、方向反转都是**信号**，由 `analysis/signals.py` 算好存在库里，摘要只读库、排序、限条数、渲染，不判断（见下面“信号”）。文件头一行列出全部核心信号；没列出来的宽口径候选只写计数，每节一行“宽口径另有候选：断档 N、沉默 N”。这组对比的信号还没算（或是旧规则算的）：不现算，`prepare_comparison` 的 `summary_skipped` 写明“请用户运行 python -m analysis.signals run”，照常给对照稿和全文。

  上限按节点（`summary.limits_for`）：内容摘要和第五部分“二、”的改写、新增、删除不限；第四部分“一、”（世界经济）改写 3、新增和删除各 2、数据更新 2；其他见上表。

  断档、沉默、方向反转可以重叠。改写、数据更新已经列在沉默、方向反转里的不再列；删除句已经列在断档、沉默、整块没了里的不再列；计数里注明“已列在上面”。断档里的改写照样列在改写里：断档写没了的说法，改写写新内容。
- **条目写法**：类型、句编号（`〔句 N ← 上期 M〕`、`〔上期 M〕`；断档写“上期句 M（改写为 N）”）、所在下级小节的编号（如“（三）”，全名在节点标题下“下级小节”一行列一次；删除句按对照稿插回的位置）、程序截取的原文片段、`行 N`（对照稿行号）。截取规则（`rag/summary.py` 开头的常量）：
  - 改写、新增：先列**新分句**，即和上期全文各句的 `partial_ratio` 都低于 85 的分句，取最不像的 2 个（`FRESH_MAX`），按原文顺序，每个 60 字以内（`FRESH_SNIP`）；过去 24 期全文里都没有近似（≥ 75）分句的标“（首次）”。含数值的分句可以列，不标“首次”；套话不列。没有新分句的，改写给字级差异 `[-删-]{+加+}`（每处改动前后各留 4 字，最多 50 字；相同的字不到四成时给本期句），新增给整句片段；
  - 删除：整句；超过 35 字（`SNIP`）时截到 35 字以内最后一个分句标点（不早于一半处），加“…”；标“可能并入句 N”“季节性”；
  - 断档：核心项的名字、往回期数、没了的分句；沉默：指标、往回期数、丢掉的那个数所在的分句，改写里丢的另给本期的新分句，数字变定性的给本期最像的分句，换比较基准写“旧基准 → 新基准”；
  - 方向反转：`slot_diff` 里带 `flip` 的项，“指标 旧值 → 新值”；数据更新只列第一项（`DATA_SLOTS`），其余写“等 N 项”。
- **接上标签以后**（节里只要有一组判过就按这样写，一组都没判过的节和原来一样）：
  - 改写按标签汇总：**实质**按“改在哪”的第一项分组，每条写方向，其余项写“兼……”，上限同上；**不确定**逐条列，附依据；**措辞、结构**只写计数；**未判**写计数，按重要性列前 3 组（`UNJUDGED_MAX`；改写不限的节全列）；
  - **换了一件事**按“删一句 + 增一句”算：节点计数里改写减一组，删除、新增按句数加（注明“换了一件事 N 组，按删 a、增 b 计”），旧句走断档（并入、季节性、话题断）和沉默 c 的检查，新旧句列在新增、删除里。对照稿的统计不变；
  - “改在哪”含数据口径的组是信号的一种来源（`label`），进宽口径，摘要里只写计数；
  - 疑似反转有标签的附“标签：……”；文件头写已判、未判的组数和“标签来自模型判断（模型 X，run N）”。

### 信号

少了什么、断了什么、反了什么。`analysis/signals.py` 按对比算一次、存一份（`migrations/013_change_signal.sql`），三个口径是三个视图；摘要、`signals`、`signal_evidence` 都读库，不现算。范围：`pbc_mpr`、`align_v6`、报告期 2016Q1 起，相邻期和同比都算；例会不算。

| 口径 | 视图 | 内容 | 用在哪 |
|---|---|---|---|
| 严 `strict` | `signal_strict` | 核心层往回连续 8 期以上都有、本期没有；数值反转 | 对外展示、统计、回测 |
| 宽 `broad` | `signal_broad` | 几种方法的并集，大部分是误报，这是设计如此 | 只给 Agent 筛，不能用来统计 |
| 确认 `confirmed` | `signal_confirmed` | 严，加上宽里 Agent 判“没了”而且程序复核通过的 | 写报告、研究 |

**运行**（用户或流水线，用默认连接；`pipeline.py` 在 `analysis.align_v6` 后面自动补算）：

```bash
psql -d policydb -f migrations/013_change_signal.sql
```

```bash
.venv/bin/python -m analysis.signals run
```

`run` 是增量的：没算过、规则版本变了、核心表或标签变了的对比才算；`--recompute` 全部重算，`--period 2026Q3` 只算一期；`status` 列每组算没算、过期没有。一组对比一个事务，中途失败不留半套。库里没有表时提示一句、不报错。86 组约 2.5 分钟。

**方法**（`methods` 数组，同一件事被几种方法抓到合成一条）：

| 方法 | 做法 | 进宽口径的门槛 |
|---|---|---|
| `core` | 核心指标（`config/dict/indicators.toml`，51 个）、关键提法（`config/dict/silence_phrases.toml`，30 个）：正则直接在原文里逐期查，上期有、本期没有。L ≥ 8 是严口径，不到 8 的记“时有时无”。指标不含“世界经济”一节；提法连章节标题也查 | 都进 |
| `claim` | 全文对全文：上期全文（含专栏）报过的增速、新增额同比、水平值，本期全文按第一个名字严格相等找不到（`analysis/claims.py`）。二阶（`delta`）只存不进 | 国内、近 8 期 K ≥ 4（K 按同类别的名字数，或不管类别按名字数，取大） |
| `group` | 按改动组、按指标比：同组、全文、列举句都找不到。cls：a 改写和数据更新里没了、b 数字变定性、c 整句删了、d 水平值指标近 8 期至少 5 期有、本期数值和原文里都没有；fate：lost 没了、rebased 换比较基准、moved 挪到别处 | fate 不是 moved，而且是 b、d，或 K ≥ 4 |
| `clause` | 断档分句：上期的分句（不含数值、不是套话，≥ 10 字），本期全文最高 `partial_ratio` < 85。L、K 按 ≥ 75 数；另按严的门槛（≤ 12 字 96，13–18 字 90，更长 82）存 `l_strict`、`k_strict`。本期有分句 `fuzz.ratio` ≥ 72 的标 `reworded`，同季度例会还有近似说法（≥ 85）的标 `in_mpc` | K ≥ 4，不分章节 |
| `topic` | 话题断：正文整句删了，句子链条（align_v6 主配对）连续 8 期以上，按说法不够强也不够中；季节性、可能并入、各分句在本期都还有近似说法的不算 | 都进 |
| `section`、`table` | 小节标题（去编号、标点）和本期所有小节 `ratio` 都 < 60，往回连续都有近似标题（≥ 70）；表题去表号、期次、括号说明，阈值 75 / 75。专栏不算（`analysis/blocks.py`） | 连续 ≥ 4 期 |
| `flip_value`、`flip_word` | 数值反转（`slot_diff` 带 `flip`）、疑似反转（规则提示） | 都进；数值反转也进严 |
| `label` | 改写标签的“改在哪”含数据口径的组 | 都进 |

- **全部存，不按门槛删**，门槛只在视图里（改门槛只改视图，不重算）；各方法自己的期数、分类在 `detail` 列。“之后又出现”是未来信息，不存，`signals` 查询时现查（`later`）。
- **不看未来**：只用本期和往期的文本，测试里有断言。
- **稳定键** `signal_key`：期次、类型、旧句编号、分句位置或（指标、类别、基准）的哈希。重算以后同一条信号键不变，判断接得上。删 `comparison`（`align_v6 --recompute`）时信号和状态级联删除，判断留着。
- **核心表怎么改**：改 `config/dict/` 下两张表，跑 `analysis.signals run`（指纹变了自动重算）。`silence_phrases.toml` 和 `config/phrases.toml` 是两张表，前者不进 `phrase` 表，不触发模型调用。
- **查漏报**：`.venv/bin/python -m eval.signal_recall known`（已知事件）、`… drop --seed N`（造题：内存里删掉核心指标的总量句，看宽口径不靠 `core` 抓到几成）。`eval/signal_review_csv.py` 生成给人判的抽样表 `rag/output/signal_review.csv`。

**已知误差**：`claim` 的名字是程序从原文截的，会截进多余的字；`group` 用 `sentence_value` 的指标名，列举句、“较走阔”这类不准；2016–2019 年数值反转、沉默偏多，报告那几年数据句更密、章节更碎，抽取误差也多。宽口径要读原句再用。

**MCP 工具**（只读）

- `signals(period, scope, kind, methods, section, contains, min_l, min_k, against, as_of, mode, limit, offset)`：`mode="items"` 明细（类型、`methods`、L、K、变化、新旧句 cite、判断、改写标签；核心项另给 `later`），`mode="count"` 每期条数（`broad` 拒绝），`mode="presence"` 核心指标或提法逐期有没有和原文片段。`scope="confirmed"` 时没筛过的期注明“只含严口径”。
- `signal_evidence(signal_key)`：一条信号的证据，只含那一期发布时能看到的内容：旧句全文、配对句、本期最接近的 3 句（字面 2、句向量 1，用库里已有的向量）、含同名指标的句子、过去 8 期、同季度例会。

### 信号筛选

宽口径由另一个 Agent 筛，程序和 Agent 互相验；工具在 `analysis/signal_review.py`，不调用模型。

```bash
.venv/bin/python -m analysis.signal_review export --period 2026Q3
```

```bash
.venv/bin/python -m analysis.signal_review check annotations/signal_review/<run>
```

```bash
.venv/bin/python -m analysis.signal_review ingest annotations/signal_review/<run>
```

1. `export`（只读）：一条信号一行 JSON，每 40 条一份，写到 `annotations/signal_review/todo/`。
2. Agent 判断，写成 `annotations/signal_review/<run>/verdicts/*.jsonl`：第一行文件头（`annotator`、`series`、`period`、`base_period`、`against`、`program`、`run`、`batch`、`created`（带时区的 ISO 时间）），之后每行一条。

   | 字段 | 取值 |
   |---|---|
   | `signal_key` | 照抄 |
   | `verdict` | `gone` 没了、`moved` 挪到别处、`renamed` 改名、`rebased` 换比较基准、`merged` 并入、`qualitative` 数字变定性、`not_comparable` 不可比（抽取错、口径变） |
   | `aliases` | Agent 能想到的别名，判 `gone` 必填 |
   | `evidence` | 本期句编号，判 `moved`、`renamed`、`rebased`、`merged`、`qualitative` 必填 |
   | `importance` | 0 / 1 / 2 |
   | `reason` | 不超过 30 字 |
3. `check`（只读）：程序复核，列出驳回的和原因，退回 Agent 重判一次。`gone`：拿指标名、归一别名、`aliases` 在本期全文、标题、表格里搜“名字 + 比较”，断档搜近似分句（≥ 85），搜到就驳回（指标名掐了尾巴的短名不搜：“货物贸易顺差”没了，不拿“货物贸易”去搜）；`moved` 等：给的句子要在本期、有同类数值或近似分句（≥ 72）；`qualitative`：给的句子在本期、没有数值。
4. `ingest`（用户运行）：写 `signal_verdict`，可以重复运行，同一 run 已判过的信号跳过；还是驳回的记 `rejected`，不进确认档。

### 引用格式

每个工具给的 `cite` 都是同一种格式：

```
《2026年第三季度中国货币政策执行报告》2026Q3（2026-11-11 发布） · 内容摘要 · 第5段第2句 · PDF 第4页 · 句 28
```

- **第几段第几句**：段是该章节标题下的第几个正文段落，不计标题、表格、图表标题和注释；句是段内第几句。这两个数和 PDF 页码给外部读者定位用。例会新闻稿没有章节和页码。
- **句编号**是 `sentence.sentence_id` 主键：同一编号任何时候都读回同一句，只有重新解析文件后才会变。
- **读回**：`read(locator=…)` 能按“期次 · 章节 · 第几段第几句”读回原句，传整条 cite 也可以。

篇幅上限：

- `search` 每页最多 20 块，每块最多 700 字；
- `read` 每页最多 12000 字；
- `compare` 每页最多 50 组，每句最多 400 字；
- `phrase_timeline` 的逐期明细每页最多 110 期；
- MCP 外壳单次返回最多 4 万字。超出上限时缩小每页条数后用同一偏移重试。

## 使用目录

日常查询换到单独的目录，和开发目录（仓库根目录）分开：AI 不读开发规则（审查流程、ruff 等），功能卡只在这里生效，本机路径不进仓库。

```bash
.venv/bin/python desk/make_desk.py ~/Desktop/政策问答
```

```bash
.venv/bin/python desk/make_desk.py ~/Desktop/政策问答 --check
```

- 目标目录由用户给出，没有默认值；不能在仓库里、不能包含仓库，也不能在 git 仓库里。脚本只写目标目录，不连库，不读 `~/PolicyData`。
- 生成：`AGENTS.md`（`desk/AGENTS.md.tmpl` 加 skill 的 `card.md`，写明查询助手、功能卡、输出目录、回答方式）、`使用说明.md`（复制 `desk/使用说明.md`）、`.mcp.json`（Claude Code）、`.codex/config.toml`（Codex）、`output/reports/`；`.claude/skills/policy-rag` 和 `.agents/skills/policy-rag` 是软链接，都直接指向仓库的 `.agents/skills/policy-rag`（正本，不链接到仓库 `.claude` 下的链接）。早先生成的使用目录重新运行脚本时，指向仓库内旧路径的链接会被更新。
- 两份服务配置相同：`command` 是仓库的 `.venv/bin/python`，`args` 是 `-m rag.mcp_server`，`env` 是 `PYTHONPATH`=仓库、`POLICY_DB`=`policydb`、`POLICY_OUTPUT`=`<目标目录>/output`。仓库路径由脚本位置推出；`.env` 不复制，`embedding/client.py` 从仓库根目录读。
- 可以重复运行：只覆盖带生成标记的文件（`.mcp.json` 的标记在 `policy` 服务的环境变量 `POLICY_DESK` 里）和指向仓库的链接；不是本脚本生成的同名文件不覆盖，报出来；`output/` 里的内容不删不改。
- `--check` 不写文件，逐项比对链接、两份配置、`AGENTS.md`（含功能卡）和 `使用说明.md`，有不一致时退出码为 1。仓库里改了 `card.md`、模板或使用说明后，重新运行脚本即可。
- 实测（2026-11-27，Claude Code 2.1.331，Codex CLI 0.171.0-alpha.13）：
  - Claude Code 在非 git 目录里能读到 `AGENTS.md`（内置 `cc-plugin-agents-md`，没有 `CLAUDE.md` 时加载 `AGENTS.md`），所以不另生成 `CLAUDE.md`；Claude Code 自己的临时目录（scratchpad）里的说明文件不加载，测试要放在系统临时目录。
  - Claude Code 和 Codex 都能加载软链接的 skill。
  - Codex 只读受信任目录的项目配置（未信任时提示 “Untrusted project-local configuration is disabled”），改用 `~/.codex/config.toml` 里的 `policy` 服务，文件会写到仓库的 `rag/output/`。第一次先运行 `codex exec --trust --skip-git-repo-check -C <目标目录> "你好"`。
- 测试：`tests/test_desk.py`（临时目录里生成、重复运行、不动 `output/reports/`、路径由仓库位置推出、`--check` 报出删掉的链接和改过的配置；功能卡在 `card.md`、生成的 `AGENTS.md`、`desk/使用说明.md` 三处一致）。

## 安装

```bash
.venv/bin/pip install -r requirements.txt          # 含 mcp==2.3.0
/opt/homebrew/opt/postgresql@18/bin/psql -d policydb -f rag/reader_role.sql   # 只读账号，可重复执行
```

客户端配置：

- **Claude Code**：项目根目录的 `.mcp.json`。第一次在本项目启动会话时，会请你确认是否启用 `policy`。用 `/mcp` 查看状态。
- **Codex**：`~/.codex/config.toml` 的 `[mcp_servers.policy]`，2026-11-21 已加入，原文件备份为 `config.toml.bak-20261121`。修改后重开 Codex 生效。

两边启动的是同一个命令：

```bash
PYTHONPATH="$PWD" POLICY_DB=policydb .venv/bin/python -m rag.mcp_server   # 在仓库根目录运行
```

## 终端调用

```bash
.venv/bin/python -m rag.tools list_documents
```

```bash
.venv/bin/python -m rag.tools search query=适度宽松的货币政策 series=pbc_mpr period_from=2024Q1
```

```bash
.venv/bin/python -m rag.tools read sentence_id=1778 context=3
```

```bash
.venv/bin/python -m rag.tools compare period=2026Q3 against=yoy show=flips
```

```bash
.venv/bin/python -m rag.tools phrase_timeline phrase=不搞大水漫灌
```

```bash
.venv/bin/python -m rag.tools phrase_timeline "phrase=降准|存款准备金率|准备金率" period_from=2026Q3 period_to=2026Q3
```

```bash
.venv/bin/python -m rag.tools read "locator=2026Q3 · 内容摘要 · 第5段第2句" context=0
```

```bash
.venv/bin/python -m rag.tools verify quotes=@quotes.json
```

```bash
.venv/bin/python -m rag.tools document period=2026Q3
```

```bash
.venv/bin/python -m rag.tools excerpt "phrases=物价合理回升|价格总水平预期目标" period_from=2026Q1 period_to=2026Q3
```

```bash
.venv/bin/python -m rag.tools prepare_comparison period=2026Q3
```

## 边界

- **写文件**：`document`、`excerpt`、`prepare_comparison` 只写输出目录下的 `docs/`、`excerpts/`、`compare/`。输出目录默认是 `rag/output/`，可用环境变量 `POLICY_OUTPUT` 改；使用目录里是 `<使用目录>/output/`。
- **只读**：服务只用 `policy_reader` 账号连 `policydb`。这个账号只有 SELECT 权限，会话默认只读，语句超时 15 秒，最多 8 个连接；连接时还会再把会话设成只读。建表、删改都会被拒绝，测试里有覆盖。
- **本机 trust 认证**：`pg_hba.conf` 对本机连接一律 trust，任何本机程序都能以建库的超级用户连库。只读账号约束的是这个服务；Agent 用终端直连时不受约束，所以 skill 要求不用 `psql` 直连。要彻底收紧，需要给这个超级用户改成密码认证，流水线和定时任务也要随之配置密码。这一步没有做。
- **费用**：`search` 和 `excerpt(semantic=True)` 的语义检索每次调用一次百炼接口，把提问转成向量（与入库同一模型 `qwen3.7-text-embedding@1024`），费用可以忽略；同一进程内相同的提问会缓存。`mode=keyword` 不调用接口。
- **只能在本机用**：数据库在本机，Codex 的云端任务和网页版 Claude Code 都连不到。
- **时点过滤**：`as_of` 按文档发布日期筛选，检索的是该文档的当前文本版本。有修订的文件需要单独核对对应时点的原文快照。
- **否定性结论**：看 `phrase_timeline` 的 `exhaustive` 和覆盖范围。正文缺失的期次会单列，已登记的单个说法沿用清单的匹配及排除规则。
- **对比章节**：`compare(section=…)` 会查该章节的迁入和迁出。`summary.by_part` 对配对记录按本期章节计数。

## 测试

```bash
.venv/bin/python -m unittest tests.test_rag_tools tests.test_docfiles tests.test_change_summary tests.test_rewrite_hints tests.test_rewrite_labels tests.test_signals tests.test_desk
```

需要本机数据库和只读账号；连不上时，依赖数据库的用例会跳过。设 `RAG_LIVE=1` 会多跑一条真实调用百炼接口的语义检索用例。

## 可用状态

每期按实际数据现算（`processing/progress.py`，不看“上次跑完”的记号），条件见 [processing/README.md](../processing/README.md)“分阶段可用和切换”。

- `list_documents()`：各系列 `latest_available`（可读、可检索、可对比最新到哪一期）。带 `series` 或 `period`：每期 `status`，没齐的有 `missing`；官网换了正文、新版还没做完的有 `replacement`，这时查到的是上一版。
- `search`：所选范围里还没切块、或块还没有向量的期次列在 `not_searchable_yet`。没搜到不等于没有。新旧两套切块并存时，每个版本用向量齐全的最新一套。
- `compare`、`prepare_comparison`：还没有对比时，报错写明这一期还差哪一步。
- 迁移 014 没执行的库照常能查，只是没有替代版本这一说。

## 已知限制与后续

- **提问向量用的是 document 模式**：走兼容接口，所以提问和入库文本都按 document 模式向量化。原生接口的 query 模式可能召回更好，留到评估阶段比较（规划 C1）。
- **指标名有已知错误**：列举句、括号去掉等，见 `processing/README.md`。`compare` 的 `data` 字段因此可能不准，skill 要求 Agent 以原句为准。修好以后再做 `metric_series`。
- **回答方式和使用目录**（2026-11-27）：
  - 对外统一用四条线：原文、对比、信号、核对；方向反转归对比，可能和交易信号混淆的地方写“文本信号”；“对齐 v6”只在技术文档里出现。
  - 回答改成三档（小、中在聊天里，大写成文件）、四段（先答、展开、不足、出处），出处放文末；不再用来源标签、置信度、证据矩阵和结论卡（取代第一批里的这几项）。
  - `SKILL.md` 拆成不超过 120 行的核心加附件（`card.md`、`report_compare.md`、`changes.md`、`signals.md`、`known_issues.md`）；加功能卡。
  - 新增 `desk/`：使用目录的模板、使用说明和生成脚本，见上文“使用目录”。`prepare_comparison` 没有摘要时的提示改写成实际的输出目录。
  - `rewrite_guideline.md` 不改，指纹仍是 `f8f07d82`（一度改过第八节，已恢复原样）。`gpt6_20261122` 已入库 86 批（run_id 12，2,591 条，2024Q1–2026Q3 相邻期），剩下 66 批（2023Q4 往前到 2021Q4）继续沿用这个 run 名。第八节的旧写法（【推断】标签、证据矩阵、结论卡）由 `SKILL.md` 第 7 节和 `changes.md` 注明已不用。
- **改进计划的第一批已完成**（2026-11-21）：
  - 使用说明加了交付前自查清单、逐句来源标签、证据矩阵、两种解释、删除类必须列两句、否定结论穷举同义说法、报告和例会交叉核对、结论卡；
  - 工具加了 `verify`（2026-11-22 改为只收引文清单、只核对引号）和可读定位；`compare` 加了覆盖率和按部分 / 专栏的分布；`phrase_timeline` 支持同义说法穷举。
- **第二批**：
  - `trace`：沿相邻期的配对链追踪一句话，算显著性，按显著性排序；
  - 待分类改写：不做批量分类，改为规则提示 + 回答时按手册判（2026-11-22）。
- **第三批**：
  - 政策利率、准备金率等调整表：人工整理，还是抓央行公告，待定；
  - 召回标注集。
- **以后**：
  - 国常会、财政部等新来源；
  - 预测效度回测；
  - 指标时间序列 `metric_series`，要先修指标名；
  - 工具月报 `ops`；
  - 只读 SQL 兜底 `sql`，默认关闭。
- **`coverage` 按 MCP 进程计**：一个客户端会话启动一个服务进程，所以“本会话已看过”指这个进程里返回过的改动，服务重启后清零。
