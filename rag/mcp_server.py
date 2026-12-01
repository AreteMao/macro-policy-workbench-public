"""MCP 外壳：把 rag/tools.py 的查询函数挂成 MCP 工具（stdio）。只读，只用 policy_reader 账号连库。

  Claude Code：项目根目录 .mcp.json；Codex：~/.codex/config.toml 的 [mcp_servers.policy]。
  手动启动（调试）：PYTHONPATH=. .venv/bin/python -m rag.mcp_server
用法和约定见 rag/README.md，Agent 的使用说明见 .agents/skills/policy-rag/SKILL.md（只有一份，.claude 下是指向它的软链接）。
"""

from __future__ import annotations

import json
import threading
from typing import Annotated, Literal

import psycopg
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from rag import tools

INSTRUCTIONS = """中国人民银行货币政策文本库（本机，只读）：货币政策执行报告 pbc_mpr 2001Q1–2026Q3，货币政策委员会例会新闻稿 pbc_mpc 2009Q1–2026Q3。
原文（怎么说、在哪说）：list_documents 看期次和章节，search 定位 → read 读原句、引用到句，phrase_timeline 看某说法哪些期出现；要文件用 document（全文）、excerpt（按说法逐句穷举），给链接不转述。
对比（两期改了什么、哪些方向反了）：整份对比用 prepare_comparison，先读变化摘要再按行号读对照稿和全文；compare 筛改动，问哪些方向反了用 show="flips"。
信号（少了什么、断了什么，库里算好的文本信号）：signals、signal_evidence。核对（引文抄得对不对）：交付前把引文清单交给 verify，不交全文。
回答先答后展开，出处放文末，长的写成文件，见使用说明 policy-rag（skill）。
期次写 2026Q3（季度）、2026M10（月度）。引用照抄工具给的 cite；数据和指标名以原句为准。"""

server = MCPServer("policy", instructions=INSTRUCTIONS)
RO = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
FILES = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)  # 只写 rag/output/
MAX_OUT = 40000                      # 单次返回的字数上限（各工具自己已有条数和字数上限，这里兜底）
_lock = threading.Lock()
_conn: psycopg.Connection | None = None

Series = Annotated[str | None, Field(description="系列：pbc_mpr 执行报告、pbc_mpc 例会新闻稿，多个用逗号隔开；不填为全部")]
OneSeries = Annotated[str, Field(description="系列：pbc_mpr 执行报告（默认）、pbc_mpc 例会新闻稿")]
Period = Annotated[str | None, Field(description="期次，季度写 2026Q3，月度写 2026M10")]
PeriodFrom = Annotated[str | None, Field(description="起始期次（含），如 2018Q1")]
PeriodTo = Annotated[str | None, Field(description="截止期次（含），如 2022Q4")]
Section = Annotated[str | None, Field(description="章节路径包含的文字，如“下一阶段”“内容摘要”“专栏”")]
Offset = Annotated[int, Field(description="翻页：上次返回的 next_offset", ge=0)]


def _call(fn, **kw) -> str:
    global _conn
    kw = {k: v for k, v in kw.items() if v is not None}
    with _lock:
        for attempt in (0, 1):
            try:
                if _conn is None or _conn.closed:
                    _conn = tools.connect()
                out = json.dumps(fn(_conn, **kw), ensure_ascii=False, default=str)
                break
            except tools.QueryError as e:
                raise ToolError(str(e)) from None
            except psycopg.errors.QueryCanceled:
                raise ToolError("查询超过 15 秒被中止：缩小期次范围或加过滤条件") from None
            except psycopg.OperationalError as e:
                _conn = None
                if attempt:
                    raise ToolError(f"连不上数据库（{type(e).__name__}）：本机 PostgreSQL 是否在运行？") from None
            except psycopg.Error as e:
                raise ToolError(f"查询出错（{type(e).__name__}）：{str(e).splitlines()[0]}") from None
    if len(out) > MAX_OUT:
        raise ToolError("结果超过返回上限，请缩小查询范围、减小 limit / k / max_chars，或拆分待校验文本")
    return out


@server.tool(annotations=RO, structured_output=False)
def list_documents(series: Series = None, period: Period = None,
                   period_from: PeriodFrom = None, period_to: PeriodTo = None) -> str:
    """文件目录。不带参数：各系列概况（期数、起止、缺期、句数、块数）。
    带 series：该系列各期的标题、发布日期、句数、块数（可用 period_from / period_to 截取）。
    带 series + period：这一期的章节目录和每节句数，读原文前先看这个。
    每期 status 写到哪一步（可读、可检索、可对比），没齐的 missing 写差什么；replacement 表示官网换了正文、新版还在处理，
    现在查到的是上一版。"""
    return _call(tools.list_documents, series=series, period=period, period_from=period_from, period_to=period_to)


@server.tool(annotations=RO, structured_output=False)
def search(query: Annotated[str, Field(description="要找的内容，用自然语言或术语，如“房地产信贷政策”“适度宽松”")],
           series: Series = None, period_from: PeriodFrom = None, period_to: PeriodTo = None,
           section: Section = None,
           as_of: Annotated[str | None, Field(description="只用这一天及以前发布的文件，如 2024-12-31（研究某个时点时用）")] = None,
           chunk_type: Annotated[Literal["text", "table"] | None, Field(description="text 只要正文，table 只要表格")] = None,
           mode: Annotated[Literal["hybrid", "vector", "keyword"], Field(
               description="hybrid 语义 + 关键词（默认）；keyword 只按词匹配，适合精确术语，不调用向量接口")] = "hybrid",
           k: Annotated[int, Field(description="返回几条（1–20）", ge=1, le=20)] = 8,
           offset: Offset = 0) -> str:
    """按意思找原文段落（检索块：一个小节或其中一段，表格单独成块）。向量召回 + 关键词召回，RRF 融合排序。
    每条带系列、期次、章节、块编号、所含句子编号范围和 cite。正文最多返回 700 字，要全文和句编号用 read(chunk_id)。
    问“某说法第一次 / 最后一次出现”用 phrase_timeline，不要靠 search 的排序推断。
    not_searchable_yet 列出所选范围里还没建好检索的期次：没搜到不等于没有。"""
    return _call(tools.search, query=query, series=series, period_from=period_from, period_to=period_to,
                 section=section, as_of=as_of, chunk_type=chunk_type, mode=mode, k=k, offset=offset)


@server.tool(annotations=RO, structured_output=False)
def read(sentence_id: Annotated[int | None, Field(description="读这一句和前后句")] = None,
         locator: Annotated[str | None, Field(description="可读定位，如“2026Q3 · 内容摘要 · 第5段第2句”或整条 cite；"
                                                         "例会新闻稿写“例会 2026Q3 · 第2段第1句”")] = None,
         chunk_id: Annotated[int | None, Field(description="读 search 返回的检索块（逐句带编号）")] = None,
         series: OneSeries = "pbc_mpr", period: Period = None, section: Section = None,
         paragraph: Annotated[int | None, Field(description="按定位读：该章节下第几段（配合 period、section、sentence）", ge=1)] = None,
         sentence: Annotated[int | None, Field(description="按定位读：段内第几句", ge=1)] = None,
         context: Annotated[int, Field(description="读单句时前后各带几句（0–10）", ge=0, le=10)] = 2,
         offset: Offset = 0,
         max_chars: Annotated[int, Field(description="按章节读时每页大约多少字（500–12000）", ge=500, le=12000)] = 6000) -> str:
    """读原文，引用到句。用法任选其一：
    sentence_id → 这句和前后各 context 句；
    locator，或 period + section + paragraph + sentence → 按“第几段第几句”读回那一句；
    chunk_id → 检索块的全部句子（表格块给表格原文）；
    series + period + section → 某期某章节的原文（逐句带编号和 loc，表格、图表标题、注释按原位置给出），用 offset 翻页。
    不给 section 且文件较长时只返回章节目录。每句的 loc 是“第几段第几句”，单句读时给完整 cite。"""
    return _call(tools.read, sentence_id=sentence_id, locator=locator, chunk_id=chunk_id, series=series, period=period,
                 section=section, paragraph=paragraph, sentence=sentence, context=context, offset=offset,
                 max_chars=max_chars)


@server.tool(annotations=RO, structured_output=False)
def compare(period: Annotated[str, Field(description="新的一期，如 2026Q3")],
            series: OneSeries = "pbc_mpr",
            against: Annotated[str, Field(description="prev 上一期（默认）、yoy 去年同期，或直接写期次（须是这两者之一）")] = "prev",
            show: Annotated[Literal["changes", "modified", "unclassified", "hinted", "data", "flips", "added", "deleted",
                                    "moved", "all"],
                            Field(description="changes 除原样外全部（默认，含数据更新）；modified 内容有变；unclassified 待分类改写；"
                                              "hinted 只看带规则提示的待分类改写（一两个字的实质改动、数据句里藏着的方向反转）；"
                                              "data 数据更新；flips 方向反转；added 新增；deleted 删除；moved 搬了位置；all 含原样")] = "changes",
            section: Section = None,
            min_importance: Annotated[float, Field(description="只看重要性不低于此值的（0–1）", ge=0, le=1)] = 0.0,
            limit: Annotated[int, Field(description="每页几组（1–50）", ge=1, le=50)] = 15,
            offset: Offset = 0) -> str:
    """两期逐句对比，按重要性排序；问哪些方向反了，用 show="flips"。
    summary：整组计数，by_part 按部分、by_box 按专栏（注明是哪一期的专栏）的改动分布，用来规划要读哪些。
    coverage：本页范围，以及本会话累计看过多少行改动（含待分类改写），用来判断看全了没有。
    每条：类型（新增 / 删除 / 改写（待分类）/ 数据更新 / 移动…）、新旧原句全文和 cite、data（指标 旧值 → 新值，flip 为方向反转）、
    text_diff（去掉数字和时间后的文字改动，[-删-]{+增+}）。内容摘要与正文重复的改动并成一组（also_in 列出其他出处）。
    没配上的新增 / 删除，如果对面有语义很近的句子，给出 possible_counterpart（可能是大幅改写）。
    “改写（待分类）”有标签的附 label（判法、反转、依据、来源；模型按手册批量判的，不是人工结论），没有的按 policy-rag 的
    rewrite_guideline.md 现场判断；每条附 hints（规则提示：可能只是措辞、力度词约定表、疑似方向反转，不是结论），
    拆分、合并的行附 group；summary.hinted_rewrites 给带提示的行数，summary.labels 给有标签的行数。
    两期对比的回答，除了按重要性读，还要跑一次 show="hinted"。data 里的指标名可能不准，以原句为准。"""
    return _call(tools.compare, period=period, series=series, against=against, show=show, section=section,
                 min_importance=min_importance, limit=limit, offset=offset, max_output_chars=MAX_OUT)


@server.tool(annotations=RO, structured_output=False)
def phrase_timeline(phrase: Annotated[str | None, Field(description="说法原文，如“不搞大水漫灌”；几个同义说法用 | 隔开，"
                                                                   "如“降准|存款准备金率|准备金率”；不填则列出重点表述清单")] = None,
                    category: Annotated[str | None, Field(description="不填 phrase 时按类别筛清单：stance 立场、target、risk、rates、"
                                                                     "instrument、fx、liquidity")] = None,
                    series: OneSeries = "pbc_mpr", period_from: PeriodFrom = None, period_to: PeriodTo = None,
                    examples: Annotated[bool, Field(description="每期附一句例句（默认是）")] = True,
                    limit: Annotated[int, Field(description="逐期明细每页几期（1–110）", ge=1, le=110)] = 40,
                    offset: Offset = 0) -> str:
    """某个说法在哪些期出现、第一次和最后一次、中间哪些期断档，每期是前瞻、当期执行还是回顾。
    在重点表述清单里的说法用已有标注（时间指向只标了执行报告）；不在清单里的、或用 | 写了几个同义说法的，
    按原文逐句穷举查找（忽略引号），没有时间指向。穷举结果可以支持“某期没有出现”的结论，search 不行。
    否定或变体写法（“没有搞大水漫灌”）要列为同义说法一起查。"""
    return _call(tools.phrase_timeline, phrase=phrase, category=category, series=series, period_from=period_from,
                 period_to=period_to, examples=examples, limit=limit, offset=offset)


class Quote(BaseModel):
    """一条引文：回答里一个引号的文字和它所引的编号。"""
    quote: str = Field(description="引号里的文字，原样照录，2–800 字；中间省略写“……”", min_length=2, max_length=800)
    sentence_ids: list[int] | None = Field(None, description="所引的句编号（cite 末尾的“句 N”），一个或几个；连着引几句时都写上")
    chunk_id: int | None = Field(None, description="引表格时改给检索块编号（“块 N”），和 sentence_ids 二选一")
    tag: str | None = Field(None, description="自己的标记，如“证据 #3”，原样返回，方便对回去")


@server.tool(annotations=RO, structured_output=False)
def verify(quotes: Annotated[list[Quote], Field(description="引文清单，每次最多 200 条（超出会报错，请分批交）")]) -> str:
    """交付前核对引文。交引文清单，不交回答全文：把回答里每个引号“……”的文字和它所引的句编号（表格用块编号）列成清单。
    只核对引号里的文字是否逐字在所引句子里（忽略空白、引号和全角半角；“……”表示省略；同一文本版本的连续句子按原文顺序拼起来比）。
    数字要核对的话，连同原文片段一起放进引号，如“同比增长8.0%”。
    返回 passed、checked、ok 和没通过的 problems（index 是清单里的下标，从 0 开始；reason：编号不存在 / 不在所引句子里 /
    没给编号；suggest 是这段文字在库里实际所在的句子，短定位）。第二次起只交上次没通过、改过的条目。"""
    from rag.verify import verify as run
    return _call(run, quotes=[q.model_dump(exclude_none=True) for q in quotes])


@server.tool(annotations=FILES, structured_output=False)
def document(period: Annotated[str, Field(description="期次，如 2026Q3")], series: OneSeries = "pbc_mpr") -> str:
    """生成某期全文文件（Markdown，rag/output/docs/），由程序从库里渲染，不经转述。返回文件路径、大小（字数、估算 token）、
    章节目录和每节（含下级）的起止行号、计数，不返回正文。用 Read 按行号读（offset = 起始行，limit = 行数）。
    格式：每个正文段落一行，行首 ¶N 是本节第几段，〔N〕是句编号（引用和 verify 都用它）；表格照录并标块编号。
    文件开头有官方页面和原文件链接。用户要“某份文件”时用它，回复里给文件链接和原件链接。库没变时复用已有文件。"""
    from rag.docfiles import document as run
    return _call(run, period=period, series=series)


@server.tool(annotations=FILES, structured_output=False)
def excerpt(phrases: Annotated[str | None, Field(description="要找的说法，几个同义说法用 | 隔开，如“物价合理回升|价格总水平预期目标”；"
                                                            "逐句穷举，匹配规则同 phrase_timeline")] = None,
            series: OneSeries = "pbc_mpr", period: Period = None, period_from: PeriodFrom = None,
            period_to: PeriodTo = None,
            unit: Annotated[Literal["paragraph", "section"], Field(
                description="paragraph 命中句扩展到所在段落（默认）；section 扩展到整节")] = "paragraph",
            semantic: Annotated[bool, Field(description="再用 query 做向量检索补充（余弦 ≥ 0.70，每期最多 10 句，单独计数）；"
                                                       "默认否")] = False,
            query: Annotated[str | None, Field(description="semantic=True 时的主题描述，如“物价目标”")] = None) -> str:
    """按说法摘录原文，生成摘录文件（rag/output/excerpts/），由程序渲染，不经转述。
    命中句扩展到段落（或整节），相邻段落合并；按期次排、期内按原文顺序；每期一节带两个链接，命中句加粗，段末注明命中的词。
    返回文件路径、大小、统计（命中句数、段数、按期和按章节分布）、每期在文件里的行号；没命中的期次列在 no_hit_periods
    （否定性结论用它，看 exhaustive）。一次最多 40 期、200 段，超出时报错并给各期段数，请收窄范围。不返回正文。"""
    from rag.docfiles import excerpt as run
    return _call(run, phrases=phrases, series=series, period=period, period_from=period_from, period_to=period_to,
                 unit=unit, semantic=semantic, query=query)


@server.tool(annotations=FILES, structured_output=False)
def prepare_comparison(period: Annotated[str, Field(description="新的一期，如 2026Q3")], series: OneSeries = "pbc_mpr",
                       against: Annotated[str, Field(description="prev 上一期（默认）、yoy 去年同期，或直接写期次（须是这两者之一）")] = "prev"
                       ) -> str:
    """整份报告对比：一次生成四份文件——变化摘要、对照稿（rag/output/compare/）、本期全文、上期（或去年同期）全文。
    变化摘要按本期目录分节，节内按变化类型列重点：断档（多期都有的说法本期没了）、沉默（比较值没了、数字变定性、
    指标不见了）、方向反转、改写（有标签的按标签汇总，没有的附规则提示）和新增（先列新分句）、删除、数据更新；每条带句编号、原文片段和对照稿行号；
    专栏、行业分析单列，本期专栏列要点句。
    摘要只做执行报告 2016Q1 起，不生成时返回 summary_skipped 写明原因。
    对照稿以本期全文顺序为底、按本期章节组织：原样不标；〔数〕数据更新附“旧值 → 新值”；〔改〕改写附字级差异和规则提示；
    拆分合并同组只出现一次；〔新〕新增；〔删〕删除句插回上期原来的位置；〔移〕注明原在章节；上期独有章节放在末尾。
    返回四份文件的路径和大小（files.summary 排第一），以及 line_map：每一部分在对照稿、本期全文、上期全文里的起止行号。
    评价某期报告、两期对比默认用它：先读摘要，按条目里的行号读对照稿和全文，不通读。"""
    from rag.docfiles import prepare_comparison as run
    return _call(run, period=period, series=series, against=against)


@server.tool(annotations=RO, structured_output=False)
def signals(period: Annotated[str | None, Field(description="只看一期，如 2026Q3")] = None, period_from: PeriodFrom = None,
            period_to: PeriodTo = None,
            scope: Annotated[Literal["strict", "confirmed", "broad"],
                             Field(description="strict 严（默认）：核心指标、提法往回连续 8 期以上都有、本期没有，或数值反转；confirmed 确认："
                                               "严，加上筛过、程序复核通过的；broad 宽：几种方法的并集，大部分是误报，不能统计")] = "strict",
            kind: Annotated[str | None, Field(description="silent 沉默 / gap 断档 / flip 反转 / section 小节没了 / table 表格没了，几个用 | 隔开")] = None,
            methods: Annotated[str | None, Field(description="哪种方法抓到的：core claim group clause topic section table flip_value flip_word "
                                                             "label，几个用 | 隔开")] = None,
            section: Section = None,
            contains: Annotated[str | None, Field(description="指标名或说法包含的文字，几个用 | 隔开；mode=presence 时必填")] = None,
            min_l: Annotated[int | None, Field(description="往回连续期数不低于", ge=0)] = None,
            min_k: Annotated[int | None, Field(description="过去 8 期里的期数不低于", ge=0)] = None,
            against: Annotated[Literal["prev", "yoy"], Field(description="prev 对上一期（默认）/ yoy 对去年同期")] = "prev",
            as_of: Annotated[str | None, Field(description="只看这一天及以前发布的，如 2024-12-31")] = None,
            mode: Annotated[Literal["items", "count", "presence"],
                            Field(description="items 明细；count 每期条数（只支持 strict、confirmed）；presence 核心指标或提法逐期有没有")] = "items",
            limit: Annotated[int, Field(description="每页几条（1–50）", ge=1, le=50)] = 20, offset: Offset = 0) -> str:
    """少了什么、断了什么（程序算好存在库里的文本信号）；kind=flip 是从对比收进来的方向反转。
    每条：类型、methods（哪几种方法抓到）、l（往回连续几期）、k（过去 8 期里几期）、变化（旧值 → 新值，或断掉的分句）、新旧句 cite、
    判断（筛过的）、改写标签。核心项另给 later：之后哪一期又出现（未来信息，写当期判断时不能用）。
    写报告用 scope="confirmed"；研究时可用 broad 加 signal_evidence，下结论前用 read 读原句；
    统计、比例只能用 strict、confirmed，broad 的 count 会被拒绝。画“一直有、突然没了”用 mode="presence", contains="固定资产投资"。"""
    from rag.signals import signals as run
    return _call(run, period=period, period_from=period_from, period_to=period_to, scope=scope, kind=kind, methods=methods,
                 section=section, contains=contains, min_l=min_l, min_k=min_k, against=against, as_of=as_of, mode=mode,
                 limit=limit, offset=offset)


@server.tool(annotations=RO, structured_output=False)
def signal_evidence(signal_key: Annotated[str, Field(description="signals 结果里的 signal_key，照抄")]) -> str:
    """一条信号的证据，只含那一期发布时能看到的内容：旧句全文、配对的本期句、本期最接近的 3 句（字面 2、句向量 1）、
    含同名指标的句子、过去 8 期有没有和片段、同季度例会有没有近似说法。判断“真没了 / 挪了 / 改名 / 换基准 / 数字变定性”时用。"""
    from rag.signals import signal_evidence as run
    return _call(run, signal_key=signal_key)


def main() -> None:
    server.run("stdio")


if __name__ == "__main__":
    main()
