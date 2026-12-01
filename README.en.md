# Macro Policy Workbench

[中文](README.md) · English

> **Public snapshot**: a public backup of the development repository's `main` branch (2026-12-01), without commit history. Following the project's own rules for going public ([fetcher/STABILITY.md](fetcher/STABILITY.md)), the database, crawled originals, API keys and internal research reports are not here; the crawl-data branch stays in the private repository, and GitHub Actions is off in this one. After cloning, crawl and build the database yourself; see [Getting started](#getting-started).

A local text database of the People's Bank of China's *China Monetary Policy Report* and the press releases from its Monetary Policy Committee's quarterly meetings. You can search it sentence by sentence, compare consecutive issues, and check every quotation against the source. Ask questions in Claude Code or Codex; answers cite the exact sentence.

| Series | Issues | Size | What you can query |
|---|---|---|---|
| Monetary Policy Report `pbc_mpr` | 2001Q1–2026Q3, 103 issues, none missing | 57,968 sentences · 8,365 chunks | Text, comparison, text signals |
| MPC meeting press releases `pbc_mpc` | 2009Q1–2026Q3, 70 issues, 2018Q1 missing | 1,199 sentences · 129 chunks | Text, comparison |
| Liquidity by instrument `pbc_ops` | 2025M05–2026M10, 18 months | Numeric tables only | Not readable by the query tools |

<sub>The development machine's database, as returned by the query server's `list_documents()` on 2026-12-01. This public repository has no database; once you build one, `list_documents()` shows its issues and size.</sub>

## What you can ask

| Line | Answers | Example |
|---|---|---|
| **Text** | What it says, where, when a phrase first appeared or stopped appearing | "How have the reports described real estate since 2024?" "When did 'moderately loose' first appear?" |
| **Compare** | What changed between two issues, which directions flipped | "What changed in the latest issue versus the previous one?" A full comparison is written to a report file |
| **Signals** | What dropped out or broke off (text signals) | "Which long-reported figures are missing from the latest issue?" |
| **Verify** | Whether quotations are copied exactly | Before delivery, every quoted passage is checked word for word against the source |

Answers lead with the conclusion and list sources at the end. For the Monetary Policy Report, a source gives the issue, section, paragraph and sentence number, PDF page and sentence ID. Long answers go into a file, with only a link in chat. The corpus and all quotations are in Chinese, and so is the [user guide](desk/使用说明.md).

## Evaluation

| Search | Alignment | Text signals |
|:---:|:---:|:---:|
| **27 / 30** | **0.969 / 0.741** | **0 missed · 5 false alarms** |
| 30 questions with the issue given:<br>labeled evidence found in the top 5 | Precision / recall after full-issue alignment,<br>164-pair gold test set | Strict scope: all 15 positives flagged;<br>5 false alarms among 15 hard negatives |

> **How to read these numbers**: these are internal evaluations with small samples. The 30 search questions, 30 signal cases and 15 spot-checked alignment groups were labeled by one person and chosen to cover specific scenarios, not sampled at random; the signal cases use constructed text. Every search question names the issue; search without a given issue has not been tested. The alignment gold standard was labeled independently by two models, with disagreements settled by a person. Use these numbers to judge orders of magnitude and weak spots, not as published accuracy figures.

### Search: does it find the sentence?

The test corpus is the Monetary Policy Report and the MPC press releases from 2024Q3 to 2026Q3, 9 issues each. Each question looks only at the top 5 retrieved chunks. A hit means a chunk contains the labeled sentence; when an answer appears in several places, any one of them counts. One block in the bars is one question.

| | Keyword | Hybrid (default) |
|---|---|---|
| Evidence complete in top 5 | `█████████████████████████░░░░░` 25/30 | `███████████████████████████░░░` **27/30** |
| Evidence complete at rank 1 | `███████████████░░░░░░░░░░░░░░░` 15/30 | `█████████████████████░░░░░░░░░` **21/30** |

| Question type | Questions | Complete in top 5<br>keyword → hybrid | Complete at rank 1<br>keyword → hybrid |
|---|---:|---:|---:|
| Terms | 10 | 8 → 9 | 6 → 6 |
| Natural-language questions | 10 | 8 → 8 | 5 → 6 |
| Figures and multiple evidence | 10 | 9 → **10** | 4 → **9** |

Hybrid search merges the semantic-vector and keyword rankings. Questions about figures gained the most. Asked for the Standing Lending Facility balance and its rates at three maturities, keyword search put all of its top 5 results in other interest-rate sections, while hybrid search covered both evidence groups with its first result. Hybrid search still missed 3 questions:
- the Pledged Supplementary Lending rate;
- employment in key cities, asked in everyday wording;
- a question that describes short-term liquidity support without naming the instrument.

### Alignment: are sentences paired correctly?

Comparison rests on pairing the sentences of two consecutive issues. The pairing model `align_v6` was trained and tested on 450 human-reviewed sentence pairs, split by issue into 286 training pairs and 164 test pairs. All results below are on the test set. One block in the bars is 0.05.

| `align_v6` | Precision | Recall | F1 |
|---|---|---|---|
| Pair scoring | `███████████████████░` 0.950 | `██████████████████░░` 0.894 | 0.921 |
| After full-issue alignment | `███████████████████░` **0.969** | `███████████████░░░░░` **0.741** | 0.840 |

- **What gets paired is almost always right, but some pairs that should match are missed.** A missed pair shows up in a comparison as one sentence deleted and one added.
- **Part of the recall loss is not an error.** Full-issue alignment assigns pairs one to one. Sentences repeated in the summary and in the body get paired summary-to-summary and body-to-body, so cross pairs in the gold standard count as misses. The gold standard consists of hard pairs, stratified by the previous aligner's output.
- **The trade-off.** The previous version, v5, had a higher full-issue F1 of 0.865. v6 buys a stricter "data update" test. On the gold standard's 248 positive pairs, substantive changes wrongly labeled "only the figures changed" fell from 3 to 0, and false data updates overall fell from 8 to 1. The cost: missed data updates rose from 23 to 72. Those pairs show up as rewrites, with the wording differences marked.

In a rerun of 2026Q2 → 2026Q3, three subsections were spot-checked (MLF/SLF, employment, gold): 33 sentences in 15 hand-labeled groups.

```
Exact match   █████████████░░   13 / 15 groups   group-level F1 0.867
Coarse type   █████████████     13 / 13 groups   every correctly paired group typed correctly
```

Both errors are at group boundaries:
- In the MLF subsection, two sentences of the earlier issue became one in the new issue; the system paired only one of them and marked the other as deleted.
- In the employment subsection, a newly added national unemployment-rate sentence was pulled into a pair, giving "one earlier sentence split into two".

### Text signals: what dropped out, what broke off

Each class has 5 positives and 5 hard negatives. The hard negatives sit close to the line on purpose: a synonymous rewording, a move to another section, an updated figure that is still reported, year-on-year switched to month-on-month. Silence and gap cases use a constructed 8-issue history. Flip cases are given their sentence pairs by the test, so only the direction check is measured.

| Strict scope | Positives (should flag) | Hard negatives (should not) | Precision | Recall |
|---|:---:|:---:|:---:|:---:|
| Silence: a figure stops being reported | ✓✓✓✓✓ | ····· | 5/5 | 5/5 |
| Gap: a phrase drops out | ✓✓✓✓✓ | ✗✗··· | 5/7 | 5/5 |
| Flip: a direction reverses | ✓✓✓✓✓ | ✗✗✗·· | 5/8 | 5/5 |

<sub>✓ flagged and should be　✗ false alarm　· correctly not flagged</sub>

- **Gap, 2 false alarms**: when "exchange-rate overshooting" and "macro leverage ratio" were reworded with synonyms, the phrase was still reported as gone. This helps locate wording changes; to say the policy meaning is gone, read the new sentence and its context.
- **Flip, 3 false alarms**: year-on-year compared with month-on-month, loans of different maturities paired, and exports paired with imports. So every flip comes with the old and new sentences for the reader to check.
- **Broad scope**: same detections as strict on this set, plus 2 more false alarms. Counts and statistics therefore use only the strict and confirmed scopes.

### End to end

- [x] Hybrid search pagination works
- [x] Filtering by release date (only the release-date filter was checked; points in time of historical file revisions were not tested)
- [x] An oversized comparison returns an error instead of being silently truncated
- [x] The whole flow ran in a separate MCP session: found sentence 162 of 2026Q3 → read back the original → quotation check passed → generated the change summary, side-by-side comparison and both full texts → opened a signal's old sentence and its 8-issue history

The full report, per-question results and a local replay package are in [eval/release_v0](eval/release_v0/README.md). The alignment gold standard and the commands to recompute it are in [analysis/README.md](analysis/README.md#模型与金标准). Both are in Chinese.

## Getting started

This public repository has no database, so the first run crawls and builds one on your machine. Development and testing were done on macOS (Apple silicon).

### Building from scratch

1. Python environment:

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

2. PostgreSQL 16 or later, with the pgvector (0.8 or later) and pg_trgm extensions. `schema.sql` already includes every migration; `migrations/` is only for upgrading an older database. Use the same superuser to create the database, the tables and the read-only account:

```bash
createdb -T template0 -E UTF8 --locale=C.UTF-8 policydb
```

```bash
psql -d policydb -f schema.sql
```

```bash
psql -d policydb -f rag/reader_role.sql
```

3. Keys: copy `.env.example` to `.env`. `DASHSCOPE_API_KEY` (Alibaba Cloud Bailian) is for semantic vectors; `DEEPSEEK_API_KEY` is for time-orientation labels. `.env` stays out of git.
4. PDFs are parsed with MinerU, installed separately in `.venv-mineru`; see "MinerU 安装" in [processing/README.md](processing/README.md#mineru-安装).
5. Crawl and load. The public repository has no crawl-data branch, so crawl locally, then run the pipeline without the pull step. The first crawl pages through the whole list and downloads every past report; each one is then parsed, and the paid embedding API is called. Originals and the inbox live in `~/PolicyData` by default; set `POLICY_DATA_DIR` to change it.

```bash
.venv/bin/python -m fetcher.crawl
```

```bash
.venv/bin/python pipeline.py --skip fetcher.sync
```

Details for each step are in [fetcher/README.md](fetcher/README.md), [processing/README.md](processing/README.md) and [embedding/README.md](embedding/README.md).

### Daily updates

```bash
.venv/bin/python -m fetcher.crawl && .venv/bin/python pipeline.py --skip fetcher.sync
```

```bash
.venv/bin/python pipeline.py --status
```

The development repository crawls hourly with GitHub Actions (`.github/workflows/crawl.yml`), commits the results to a `crawl-data` branch of the same repository, and the local `pipeline.py` pulls from it. That setup only suits a private repository and is not enabled here.

### Usage directory

Day-to-day questions go in a separate usage directory, kept apart from the development repository:

```bash
.venv/bin/python desk/make_desk.py ~/Desktop/policy-desk
```

Then open Claude Code or Codex in that directory and start asking. The first time, enable the `policy` server; Codex also needs the directory to be trusted (see [the user guide](desk/使用说明.md#怎么打开)).

## Data flow

```
PBoC website
  │  GitHub Actions crawl (hourly, 08:17–22:17 Beijing time); originals and manifests go to the crawl-data branch
  ▼
fetcher      pull locally, verify each delivery, archive the originals, register versions to parse
  ▼
processing   parse PDF attachments (MinerU) and web text → sections, paragraphs, sentences → search chunks, figures and dates per sentence
  ▼
embedding    semantic vectors for sentences and chunks (Alibaba Cloud Bailian qwen3.7-text-embedding, 1024 dims)
  ▼
analysis     sentence alignment between issues (align_v6), key phrases, time orientation, text signals
  ▼
rag          MCP server `policy`: 11 read-only tools
  ▼
desk         usage directory: ask in Claude Code / Codex
```

`pipeline.py` runs from pulling to comparison. Every step is incremental, and an interrupted run picks up where it stopped. A new report goes live in stages: readable, then searchable, then comparable. If the website replaces a report's text, queries keep using the old version until the new one is fully processed, then switch over.

| Directory | What it does | Docs (Chinese) |
|---|---|---|
| `fetcher/` | Crawl, verify, load | [README](fetcher/README.md) · [go-live guide](fetcher/STABILITY.md) |
| `processing/` | Parsing, chunking, sentence profiles, staged release | [README](processing/README.md) |
| `embedding/` | Semantic vectors | [README](embedding/README.md) |
| `analysis/` | Alignment, rewrite hints and labels, text signals, key phrases | [README](analysis/README.md) |
| `rag/` | Query server and its 11 tools | [README](rag/README.md) |
| `desk/` | Template and generator for the usage directory | [user guide](desk/使用说明.md) |
| `eval/` | Alignment gold standard, evaluations | [pre-release evaluation](eval/release_v0/README.md) |
| `.agents/skills/` | Instructions for the AI: `policy-rag` for queries, `macro-review` for reviews | [policy-rag](.agents/skills/policy-rag/SKILL.md) |
| `config/` | Sources, series, indicator and phrase lists | |
| `migrations/`, `schema.sql` | Database schema | |
| `deploy/` | Local scheduled jobs, backups | |

## Limits

- **Local only**: the database lives on this machine; cloud sessions and the web app cannot reach it. The query server uses a read-only account.
- **Text, not a record of policy actions**: "Was the reserve requirement ratio cut that quarter?" can only be answered with what the report says. Policy-rate and reserve-requirement adjustment tables, market data, and statements from State Council executive meetings or the Ministry of Finance are not in the database.
- **Text signals cover only the Monetary Policy Report from 2016Q1 onward.** Rewrite types are labeled in batches by a model; the database shows which issues are covered.
- **Tools not built yet**: tracing one sentence across many issues (`trace`), indicator time series (`metric_series`), and a monthly instrument report (`ops`).
- **Copyright in the source texts**: the reports and press releases are the People's Bank of China's. The repository holds no original files; the evaluation and gold-standard files contain sentence excerpts, used for evaluation only.

## Development

After changing Python, run the linter from the repository root:

```bash
.venv-lint/bin/ruff check .
```

`.mcp.json` and `.codex/config.toml` at the repository root configure the server for development sessions in the root; replace `/path/to/宏观政策工作台` in them with your repository path. The usage directory's configuration is written by `make_desk.py`.

Test commands for the query server and the usage directory are in [rag/README.md](rag/README.md#测试). Working rules for the AI are in [AGENTS.md](AGENTS.md).

## License

Code and documentation are released under the [MIT License](LICENSE). The People's Bank of China's source texts are not covered.
