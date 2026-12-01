# 抓取与入库

```
config/sources/*.toml ──▶ crawl ──▶ ~/PolicyData/inbox ──▶ ingest ──▶ policydb.raw_snapshot
   (已生效的来源配置)        │        (程序专用)              │       ~/PolicyData/raw（原文档案）
                            └──▶ ~/Data Fetch/reports ◀── Agent 只在这里读报告、往 proposals/ 写建议
```

- **crawl**：不用大模型、不连数据库。按配置抓列表页，发现新链接，下载详情页和附件的原始字节；一份报告齐了、核对过了才交付。
- **ingest**：逐份清单校验（来源存在、域名在白名单内、哈希和大小一致、文件数齐全），归档到 `raw/<前两位>/<sha256>.<ext>`，写入 `source` 和 `raw_snapshot`，同一个事务里登记待解析的交付。一份清单是一个事务，有任何一行不对就整份不入库，记下原因。
- 入库之后的解析（附件经 MinerU 清洗 → 全文、块、句子、元数据）见 `processing/README.md`。

## 三个区域

| 位置 | 谁能写 | 内容 |
|---|---|---|
| 本仓库 | 你 | 代码；`config/sources/` 是已生效的来源配置 |
| `~/PolicyData/`（`POLICY_DATA_DIR`） | 只有 crawl / ingest | `inbox/` 待入库文件和清单，`raw/` 原文档案，`state/` 已抓链接、待重试条目、最近一次扫描，`locks/` 写入锁 |
| `~/Data Fetch/`（`DATA_FETCH_DIR`） | Agent | `reports/` 每次运行的报告（解析失败时附网页副本），`proposals/` Agent 提交的配置修改草案 |

收件箱不放在 Data Fetch 里：Agent 能写的地方，入库脚本就不能信。Agent 的修改只能以草案形式进 `proposals/`，你审核后合并到 `config/sources/` 才生效。

## 用法

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

.venv/bin/python -m fetcher.crawl --dry-run                   # 只解析列表页，看会抓哪些
.venv/bin/python -m fetcher.crawl --source pbc_mpr --limit 2  # 抓最近 2 条还没抓过的
.venv/bin/python -m fetcher.crawl                             # 抓所有来源的全部新条目，重试没交付成的，复查最近发布的
.venv/bin/python -m fetcher.crawl --source pbc_mpr --refetch 2025年第四季度   # 点名核对更早的一份
.venv/bin/python -m fetcher.ingest                            # 入库到 policydb（可用 PGDATABASE 改库）
```

本机的库：正式库是 `policydb`（全量数据）；`policydb_test5` 是 5 期测试库（执行报告 2025Q3–2026Q3）；`policydb_raw` 是 2026-11-21 回填的原文入库存档（只有 `source` 和 `raw_snapshot` 两张表）。

日常直接跑 `pipeline.py`（见下）。出错时退出码都不为 0，适合交给定时任务。列表页解析不出任何条目（多半是网站改版）也算出错。

## 一份报告怎么从官网走到可用

```
官网 → crawl（GitHub Actions）→ crawl-data 分支：原文 + 清单 + 已抓状态，同一个提交
                                     │ fetcher.sync（文件先到、核对哈希，再放清单）
                                     ▼
        ~/PolicyData/inbox → ingest：归档 + raw_snapshot + delivery（待办），同一个事务
                                     ▼
        parse → chunk → slots → 向量 → 表述 / 时间指向 → publish（替代版本切换）→ align_v6 → signals
```

要求和演练标准见 [STABILITY.md](STABILITY.md)。规则写在各文件开头，这里列要点。

**抓取（crawl.py）**
- 交付单位是一份官网页面：详情页和它指向的附件全部下载、核对（状态码、大小和响应头一致、文件类型、没跳出白名单）之后，才写这一份的清单 `inbox/manifest/<run_id>-<序号>.jsonl`，再记已抓。预期是 PDF 的，返回网页、空文件、没下完都不收。
- 附件没齐、下载不对：不写清单、不记已抓，记进 `state/<code>.pending.json`（原因、次数、第一次和最近一次），以后每次运行接着试。缺附件 24 小时以内算警告，超过算错误（退出码 1）；下载不对直接算错误。同一次运行里别的条目照常交付。
- 清单每行一个文件，写明来源、详情页、`main`（正文附件）、抓取时间、官网发布日期、大小、SHA-256、这份交付共几个文件。一页有几个附件时，正文附件按来源配置 `[detail] main_attachment`（匹配链接文字或地址的正则）选；没配置就选唯一的 PDF，几个 PDF 选链接文字含标题的，再不行选最大的。只在同一次抓取、同一个页面里选。
- 复查：每个来源发布 45 天以内的条目和最近两条，每 24 小时核对一次（来源配置 `[recheck] days`、`every_hours` 可改）。附件地址、附件内容、网页正文、发布日期有一样变了，就按这次页面实际指向的附件另交付一份；页面上和正文无关的变动不算。`--refetch 正则` 点名核对更早的。

**入库（ingest.py）**
- 一个清单一个事务：归档、`raw_snapshot`、`delivery`（待办）、`delivery_file`（同次的页面和附件）一起提交。之后解析在哪一步断了，都从库里接着做，不靠收件箱里还有没有清单。
- 入不了库的清单记进 `ingest_failure`（来源、期次、原因、次数），留在收件箱下次再试；清单本身有问题、连续 5 次的移到 `inbox/manifest/held/`。别的清单照常。
- 同一份清单重放、同样的内容被抓两次，原件、文本版本、结果都只有一份。

**解析和切换**：见 [processing/README.md](../processing/README.md)“分阶段可用和切换”。

## 每天怎么跑

```bash
.venv/bin/python pipeline.py              # 手动和定时都跑这个；同一时间只有一个在跑，第二个直接退出（退出码 75）
.venv/bin/python pipeline.py --status     # 三项运行状态、没做完的任务、停下等人处理的条目（只读）
```

- 每次都拉取、入库、解析，再查库里有没有没做完的任务，有就接着做；没有新清单也一样。拉取失败只报告，本机已收到的照常处理。
- 退出码：0 正常；1 有步骤没跑完或拉取失败；3 都跑了、个别条目失败（已记录，下次重试）；75 另一个写入流程正在跑。
- `--status` 的三项：各来源最近一次完整扫描官网的时间；没做完的任务和最老一项积压多久；各系列在查询服务里最新可读、可检索、可对比到哪一期。

| 现象 | 在哪看 | 怎么处理 |
|---|---|---|
| 抓取端一直没交付成 | `--status` 里“待重试”；GitHub 的运行报告 | 看原因：官网还没传完就等；选择器失效就改 `config/sources/`，再 `--refetch` |
| 清单入不了库，停下了 | `--status` 里“停下等人处理的” | 修好 `inbox/manifest/held/` 里的清单或配置，`python -m fetcher.ingest --retry-held` |
| 解析失败 | `--status`，原因在 `delivery.last_error` | 自动按 10 分钟起翻倍的间隔重试，8 次停下；修好后 `python -m processing.parse --retry-held` |
| 新版比现用版本短一大半，停下了 | 同上 | 核对原件，没问题就 `python -m processing.parse --accept <交付编号>` |
| 替代版本一直没切换 | `--status` 里“切换”，原因在 `version_stage` | 看还差哪一步；查询期间仍用上一版 |
| 解析规则改了要全部重解析 | — | 递增 `SEGMENTER`，跑 `pipeline.py`：逐份做成替代版本再切换，查询不中断 |

## 定时抓取（GitHub Actions）上线步骤

- **定时已开启**（2026-11-27，按下面五步上线）：要停掉，注释掉 `.github/workflows/crawl.yml` 里 `schedule` 两行并合并到 `main`，手动触发不受影响。换仓库或重建环境时照下面的步骤重来，开启之前六项故障演练要通过：

```bash
bash tests/run_drills.sh                  # 一次性 PostgreSQL + 假官网 + 假接口，约 3 分钟；不碰正式库、~/PolicyData、GitHub，不调付费接口
```

1. **迁移**（只加表、加列，可重复执行；先备份，见下）：

```bash
/opt/homebrew/opt/postgresql@18/bin/psql -d policydb -f migrations/014_pipeline_state.sql
```

2. **核对本机**：下面两条都应显示没有没做完的任务。

```bash
.venv/bin/python pipeline.py --status
```

```bash
.venv/bin/python pipeline.py --skip fetcher.sync
```

3. **合并代码到 `main`**，确认数据分支可读写；推历史已抓状态（原文不在本机档案里的条目不会推，会列出来）：

```bash
.venv/bin/python -m fetcher.sync --push-state
```

4. **手动跑通一次真实抓取**：仓库页面 Actions → crawl → Run workflow，`source` 先填一个来源（如 `pbc_ops`），`recheck` 选 `force`。核对同一份报告在四处的状态：GitHub 数据分支的清单 → `python pipeline.py` 之后本机的 `raw_snapshot` → `delivery`（`--status`）→ 查询（`list_documents`）。
5. **开启定时**：去掉 `.github/workflows/crawl.yml` 里 `schedule` 两行的注释，合并到 `main`（定时只在默认分支上生效，可能晚几十分钟或漏跑，本机按自己的节奏同步）。本机定时用 `deploy/com.policyworkbench.pipeline.plist`，安装方法在文件开头；仓库放在“桌面”下时，macOS 会要求给 python 授予访问桌面的权限。

- **云端只跑 `crawl`**，结果由 `deploy/commit_crawl.sh` 提交：原文、清单、已抓状态在同一个提交里。没有新内容时不提交；扫描时间没有别的变化时 12 小时才更新一次。
- **仓库可见性**：代码仓库如果公开，数据分支要换成独立的私有仓库。Postgres、API 密钥、内部研究输出只留在本机。
- **出错通知**：列表页解析不出条目、下载失败、缺附件超过 24 小时，任务失败，GitHub 给仓库所有者发邮件；运行报告和网页副本作为附件挂在那次运行上（`crawl-reports`）。已经成功的条目仍会提交。

新来源先在本机回填，再把已抓状态推上去，否则云端会把历史条目重抓一遍并全部存进数据分支：

```bash
.venv/bin/python -m fetcher.crawl --source <code> && .venv/bin/python pipeline.py
.venv/bin/python -m fetcher.sync --push-state
```

数据分支只增不减，文件会一直留在 git 历史里。按现在三个来源的发布量（每季一份不到 1 MB 的 PDF，加上几十个网页），一年新增几 MB。

## 备份和恢复

```bash
.venv/bin/python deploy/backup.py backup ~/Backups/policy          # 库（pg_dump）+ 原文档案 + 处理状态；相同的原文用硬链接
```

```bash
.venv/bin/python deploy/backup.py check ~/Backups/policy/<时间>     # 恢复到临时库核对行数、原文哈希，跑完删掉临时库
```

源站改版时，先用 `~/PolicyData/raw` 里留存的网页和附件修来源配置（`crawl --dry-run` 看列表解析对不对），再 `--refetch` 重跑受影响的条目。

## 新增一个来源

在 `config/sources/` 下新建 `<code>.toml`；`code` 必须与文件名一致。先用 `--dry-run --source <code>` 确认列表解析正确，再正式抓取。两个现成的例子：

| 来源 | 正文在哪 | 列表 |
|---|---|---|
| `pbc_mpr.toml` 货币政策执行报告 | PDF 附件 | 一页列完 |
| `pbc_mpc.toml` 货币政策委员会例会 | 详情页网页 | 分页 |
| `pbc_ops.toml` 中央银行各项工具操作情况 | 详情页里的一张数字表 | 一页列完 |

- **系列**：定期发布的来源用 `series_code` 指向 `config/series/<code>.toml`（系列名称、频率）。系列和来源分开配置，一个系列以后可以有多个来源。
- **翻页**：`[list]` 里配 `next_selector`（“下一页”链接）、`next_text`（链接文字，用来和“尾页”区分）、`next_attr`（地址所在的属性，默认 `href`；央行官网写在 `tagname` 里）。首次回填翻到最后一页；日常运行翻到整页都抓过为止，通常只请求第一页。
- **标题过滤**：`title_pattern` 尽量写严。例会栏目里混着一条“例会召开时间（1997年至今）”，靠它排除。
