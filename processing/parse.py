"""解析：一次抓取交付（详情页 + 附件）→ document / text_version / block / sentence。

待办来自 delivery（入库时和 raw_snapshot 同一个事务登记，migrations/014）：每个详情页取最新的一次交付，
没解析过、上次失败到了重试时间、或解析器升级了，就解析它。正文用这次交付记的正文快照，不和历史附件比大小，
所以附件换网址、同网址换内容、新 PDF 更小，都按官网这次实际指向的来。
迁移以前入库的页面没有交付记录，沿用原来的选法（优先 PDF，其次体积最大）。

流程（每条“详情页”一份文件），正文来源由来源配置的 [document] text_from 决定：
  attachment（默认）
    1. 取这次交付的正文附件
    2. 附件经 MinerU 清洗（按内容哈希缓存，见 processing/mineru.py），得到带层级的块
  html
    1–2. 取详情页里 body_selector 指定的正文容器（见 processing/htmltext.py），得到同样的块
         来源配置里有 [table] 的（纯数字表）：表格另外解析成数值行，写入 operation_stat
  3. 规范化 → 拼全文 → 块偏移 → 断句 → 分词
  4. 一个事务写入：org、doc_series、document、document_issuer、text_version、block、sentence，登记交付已解析，并且
       新文件：canonical_version_id 直接指向它（原文马上可读，切块、对比在后面的步骤补上）
       已有文件换了正文：只记成替代版本（pending_version_id），查询仍用上一版，
         等切块、向量、对比、信号都好了，由 processing/publish.py 一次切换
       正文和现有版本一字不差：不新建版本

幂等：同一正文快照（附件或详情页）+ 同一解析器版本只解析一次（text_version 的唯一约束）。
附件内容变了（新快照）或解析器升级（新 parser 名），就会新增一个文本版本。
一份解析失败不影响别的：原因和次数记在 delivery，按 10 分钟、20 分钟……最长一天的间隔自动重试，
失败 MAX_ATTEMPTS 次停下等人处理。新版句子数不到现用版本一半的，不采用，直接停下等人核对。

用法：
  python -m processing.parse                       # 所有配置了 [document] 的来源
  python -m processing.parse --source pbc_mpr --limit 3
  python -m processing.parse --retry-held          # 停下的也再试一次
  python -m processing.parse --accept 123          # 核对过了：交付 123 的新版比现用版本短很多也采用
退出码：0 正常；3 个别文件解析失败（已记录）；其他非 0 是没法继续（连不上库等）。
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import psycopg
from bs4 import BeautifulSoup
from psycopg.types.json import Jsonb

from fetcher.common import EXIT_PARTIAL, POLICY_DATA_DIR, SourceConfig, load_series, load_sources, sha256_bytes, single_writer
from fetcher.period import cn_to_int, period_from_title
from . import htmltext, mineru, progress
from .mineru import RawBlock
from .pdfprobe import PdfProbe, probe
from .text import norm_hash, normalize, split_sentences, tokenize, unify_punct

SEGMENTER = "blocks_v3"          # 本文件的分块/断句/标题层级规则版本；改了规则就递增
CN_TZ = ZoneInfo("Asia/Shanghai")
SENTENCE_BLOCKS = {"paragraph", "list_item"}       # 只有正文段落和列表项拆句子
MAX_ATTEMPTS = 8                 # 解析失败几次就停下等人处理（间隔 10 分钟起翻倍，八次约两天）
SHRINK = 0.5                     # 替代版本的句子数不到现用版本的这个比例，停下等人核对


class Held(Exception):
    """不能自动采用，停下等人处理。"""

# 标题编号 → 层级：第X部分=1，一、=2，（一）=3，1.=4
_NUMBERED = [
    (1, re.compile(r"^第([一二三四五六七八九十]+)部分")),
    (2, re.compile(r"^([一二三四五六七八九十]+)[、．.]")),
    (3, re.compile(r"^[（(]([一二三四五六七八九十]+)[）)]")),
    (4, re.compile(r"^(\d{1,2})[.．、](?!\d)")),
]
_BOX = re.compile(r"^专栏\s*\d+")
_INDEX_TITLES = {"目录", "专栏", "图", "表", "图表", "专栏目录", "图目录", "表目录"}

# 去掉标题编号，得到跨期稳定的章节名：第五部分 / 二、 / （一） / 专栏3 / 1.
_HEADING_NUM = re.compile(
    r"^\s*(第[一二三四五六七八九十百]+部分|[一二三四五六七八九十百]+[、.．]|"
    r"[（(][一二三四五六七八九十百]+[）)]|专栏\s*\d+[:：]?|\d+(?:\.\d+)*[、.．]?)\s*")


def infer_heading_levels(blocks: list[RawBlock]) -> list[RawBlock]:
    """MinerU 不给标题层级，按编号推断；丢掉目录页的标题。

    专栏处理：进入“专栏N”后，同级编号如果往回跳（外层到“四、”，专栏里又从“一、”开始），
    视为专栏内部标题；出现外层编号的下一个（“五、”）或新的“第X部分”，视为专栏结束。
    专栏没有标题收尾时，用字号判断：专栏正文字号比正文小，专栏里出现正文字号的段落，
    就在它前面插一个 box_end 标记（需要 RawBlock.size，仅 PDF 有）。
    专栏里的编号恰好接上外层编号时（外层“一、”后，专栏里也出现“二、”），看紧随其后的段落：
    仍是专栏小字号就算专栏内部标题。
    MinerU 漏掉“专栏N”标题时，连续两段以上的小字号正文（不在专栏里）视为一个标题未识别的专栏，
    插一个 box_start 标记（只进入章节路径，不往全文里加字）。
    文档中间不带编号的标题（MinerU 有时把小标题、图表名识别成标题）挂在当前层级之下，不重置层级。
    """
    out: list[RawBlock] = []
    last_num: dict[int, int] = {}      # 外层各级最近的编号
    depth = 0                          # 最近一个外层标题的层级
    box_level: int | None = None       # 当前专栏的层级；None 表示不在专栏里
    inner_base: int | None = None      # 专栏内第一个编号标题的层级
    box_small = False                  # 本专栏的正文是否确实比正文字号小（是才用字号判断边界）
    sizes = [b.size for b in blocks if b.type == "paragraph" and b.size]
    body = max(set(sizes), key=sizes.count) if sizes else None

    def small(x: RawBlock | None) -> bool:
        return bool(x and x.type == "paragraph" and x.size and body and x.size < body * 0.95)

    def next_para(i: int) -> RawBlock | None:
        return next((x for x in blocks[i + 1:] if x.type in ("paragraph", "heading")), None)

    for i, b in enumerate(blocks):
        if b.type != "heading":
            if b.type == "paragraph" and b.size and body:
                if box_level is not None:
                    if small(b):
                        box_small = True
                    elif box_small:                              # 专栏里出现正文字号：专栏已结束
                        out.append(RawBlock("box_end", "", level=box_level, page=b.page))
                        box_level = None
                elif small(b) and small(next_para(i)):           # 连续小字号正文：标题未识别的专栏
                    box_level, inner_base, box_small = depth + 1, None, True
                    out.append(RawBlock("box_start", "专栏（标题未识别）", level=box_level, page=b.page))
            out.append(b)
            continue
        t = normalize(b.text)
        if t in _INDEX_TITLES or t.endswith("目录"):          # 目录页标题（含“专栏、图表目录”）
            continue
        prev_out = out[-1] if out else None
        if (prev_out is not None and prev_out.type == "heading"
                and (prev_out.page == b.page or (b.first_on_page and b.page == (prev_out.page or 0) + 1))
                and not _BOX.match(t) and not any(rx.match(t) for _, rx in _NUMBERED)
                and len(normalize(prev_out.text)) >= 20 and not re.search(r"[。！？]$", normalize(prev_out.text))):
            prev_out.text += b.text                          # 长标题被 MinerU 拆成两行：接回上一行
            continue
        if _BOX.match(t):
            box_level, inner_base, box_small = depth + 1, None, False
            b.level = box_level
            out.append(b)
            continue
        hit = next(((lvl, cn_to_int(m.group(1))) for lvl, rx in _NUMBERED if (m := rx.match(t))), None)
        if hit and box_level is not None:
            lvl, n = hit
            continues_outer = lvl <= depth and n == last_num.get(lvl, 0) + 1
            if lvl == 1 or (continues_outer and not (box_small and small(next_para(i)))):
                box_level = None                       # 外层编号接上了（且后文不是专栏小字号）：专栏结束
            else:
                inner_base = inner_base or lvl
                b.level = box_level + 1 + max(0, lvl - inner_base)
                out.append(b)
                continue
        if hit:
            lvl, n = hit
            last_num = {k: v for k, v in last_num.items() if k < lvl} | {lvl: n}
            b.level = depth = lvl
        elif box_level is not None:
            b.level = box_level + 1
        else:
            b.level = 1 if depth == 0 else depth + 1     # 文档开头（如“内容摘要”）为一级，中间的挂在当前层级下
        out.append(b)
    return out


@dataclass
class BuiltVersion:
    full_text: str
    blocks: list[dict] = field(default_factory=list)      # 带 char_start/char_end/parent 索引
    sentences: list[dict] = field(default_factory=list)   # 带 block 索引


def section_title(heading: str) -> str:
    return _HEADING_NUM.sub("", heading).strip() or heading.strip()


def build_version(raw_blocks: list[RawBlock]) -> BuiltVersion:
    pieces: list[str] = []
    pos = 0
    out = BuiltVersion(full_text="")
    stack: list[tuple[int, int, str]] = []     # (level, block 索引, 标题文字)

    for rb in raw_blocks:
        if rb.type in ("box_end", "box_start"):   # 专栏结束：退出专栏层；未识别标题的专栏：进入一个无块的专栏层
            while stack and stack[-1][0] >= rb.level:
                stack.pop()
            if rb.type == "box_start":
                stack.append((rb.level, None, rb.text))
            continue
        if rb.type == "table":   # 逐格规范化，单元格之间用 “ | ”
            text = "\n".join(" | ".join(normalize(c) for c in line.split("\t"))
                             for line in rb.text.splitlines() if line.strip())
        else:
            text = normalize(rb.text)
        if not text:
            continue
        idx = len(out.blocks)
        if rb.type == "heading":
            level = rb.level or 1
            while stack and stack[-1][0] >= level:
                stack.pop()
            parent = next((j for _, j, _ in reversed(stack) if j is not None), None)
            stack.append((level, idx, text))
        else:
            level, parent = None, next((j for _, j, _ in reversed(stack) if j is not None), None)
        out.blocks.append({
            "block_type": rb.type, "heading_level": level, "parent": parent,
            "heading_path": " > ".join(t for _, _, t in stack) or None,
            "section_key": "/".join(section_title(t) for _, _, t in stack) or None,
            "text": text, "char_start": pos, "char_end": pos + len(text), "page_no": rb.page,
        })
        if rb.type in SENTENCE_BLOCKS:
            for s, e in split_sentences(text):
                st = text[s:e]
                out.sentences.append({"block": idx, "text": st, "char_start": pos + s, "char_end": pos + e,
                                      "norm_hash": norm_hash(st), "tokens": tokenize(st)})
        pieces.append(text)
        pos += len(text) + 1          # 块与块之间一个换行
    out.full_text = "\n".join(pieces)
    return out


# ---------------------------------------------------------------------------
# 元数据
# ---------------------------------------------------------------------------

def read_raw(storage_path: str) -> bytes:
    return (POLICY_DATA_DIR / storage_path).read_bytes()


def detail_meta(html: bytes, name: str | None) -> str | None:
    if not name:
        return None
    m = BeautifulSoup(html, "html.parser").find("meta", attrs={"name": name})
    return (m.get("content") or "").strip() or None if m else None


def issued_from_text(text: str, pattern: str | list[str] | None, published: date | None, period: dict) -> date | None:
    """成文 / 开会日期：正则（可以给几个，依次尝试）里用 month、day（可选 year）命名组。原文多不写年份，
    取不晚于发布日期的最近一个该月该日；没有发布日期时用所属期间的年份。"""
    first = text.split("\n", 1)[0]                    # 只看首段，避免匹配到正文里提到的其他日期
    patterns = [pattern] if isinstance(pattern, str) else (pattern or [])
    m = next((m for m in (re.search(p, first) for p in patterns) if m), None)
    if not m:
        return None
    g = m.groupdict()
    month, day = int(g["month"]), int(g["day"])
    try:
        if g.get("year"):
            return date(int(g["year"]), month, day)
        if published:
            d = date(published.year, month, day)
            return d if d <= published else date(published.year - 1, month, day)
        return date(period["period_start"].year, month, day) if period else None
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# 选出待解析的文件
# ---------------------------------------------------------------------------

@dataclass
class Item:
    detail: dict
    attachment: dict | None      # text_from = "html" 时没有附件
    delivery_id: int | None = None   # 来自哪次交付；迁移以前入库的页面没有
    fetched_at: datetime | None = None
    attempts: int = 0
    accept_short: bool = False       # 人工核对过，新版短很多也采用

    @property
    def main(self) -> dict:
        """正文所在的快照：附件，或详情页本身。"""
        return self.attachment or self.detail

    @property
    def when(self) -> datetime:
        """这份正文是什么时候抓到的：旧的不能盖掉新的。"""
        return self.fetched_at or self.main["first_seen_at"]

    @property
    def label(self) -> str:
        return (self.detail["list_title"] or self.detail["url"]) + (f"（交付 {self.delivery_id}）" if self.delivery_id else "")


def text_from(cfg: SourceConfig) -> str:
    v = cfg.raw["document"].get("text_from", "attachment")
    if v not in ("attachment", "html"):
        raise ValueError(f"{cfg.code}: [document] text_from 只能是 attachment 或 html，不是 {v!r}")
    return v


_SNAP = """SELECT snapshot_id, url, first_seen_at, storage_path, mime_type, byte_size, http_meta->>'role' AS role,
                  http_meta->>'parent_url' AS parent_url, http_meta->>'list_title' AS list_title, http_meta->>'list_date' AS list_date
           FROM raw_snapshot"""


def _rows(cur) -> list[dict]:
    cols = [d.name for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def pending_items(cur, cfg: SourceConfig, parser: str, *, retry_held: bool = False, accept: int | None = None) -> list[Item]:
    """要解析的：各详情页最新一次交付里还没用这个解析器解析过的，加上迁移以前入库、没解析过的页面。新的在前。"""
    cur.execute("SELECT source_id FROM source WHERE name = %s", (cfg.name,))
    row = cur.fetchone()
    if row is None:
        return []
    items = delivered_items(cur, row[0], parser, retry_held, accept)
    if accept is None:
        cur.execute("SELECT DISTINCT detail_url FROM delivery WHERE source_id = %s AND status <> 'incomplete'", (row[0],))
        known = {r[0] for r in cur.fetchall()}
        items += legacy_items(cur, cfg, row[0], parser, known)
    items.sort(key=lambda it: it.detail["list_date"] or "", reverse=True)
    return items


def delivered_items(cur, source_id: int, parser: str, retry_held: bool, accept: int | None) -> list[Item]:
    cur.execute(
        """SELECT DISTINCT ON (detail_url) delivery_id, status, parsed_with, next_retry_at, attempts, fetched_at,
                  detail_snapshot_id, main_snapshot_id, list_title, list_date
           FROM delivery WHERE source_id = %s AND status NOT IN ('incomplete', 'skipped') AND main_snapshot_id IS NOT NULL
           ORDER BY detail_url, fetched_at DESC, delivery_id DESC""", (source_id,))
    out = []
    now = datetime.now(timezone.utc)
    for d in _rows(cur):
        due = (d["status"] == "pending"
               or d["status"] == "failed" and (d["next_retry_at"] is None or d["next_retry_at"] <= now)
               or d["status"] == "held" and retry_held
               or d["status"] == "parsed" and d["parsed_with"] != parser
               or d["status"] == "superseded")                    # 被取代它的那次交付后来作废（incomplete），它又成了最新的
        if not (due or d["delivery_id"] == accept) or (accept is not None and d["delivery_id"] != accept):
            continue
        cur.execute(_SNAP + " WHERE snapshot_id = ANY(%s)", ([d["detail_snapshot_id"], d["main_snapshot_id"]],))
        snaps = {r["snapshot_id"]: r for r in _rows(cur)}
        detail = {**snaps[d["detail_snapshot_id"]], "list_title": d["list_title"], "list_date": d["list_date"]}
        main = snaps[d["main_snapshot_id"]]
        out.append(Item(detail, None if main["snapshot_id"] == detail["snapshot_id"] else main, d["delivery_id"], d["fetched_at"],
                        d["attempts"], accept_short=d["delivery_id"] == accept))
    return out


def legacy_items(cur, cfg: SourceConfig, source_id: int, parser: str, known: set[str]) -> list[Item]:
    """迁移以前入库的页面（没有交付记录）：沿用原来的选法。"""
    cur.execute(_SNAP.replace("SELECT", "SELECT DISTINCT ON (url)", 1) +
                " WHERE source_id = %s ORDER BY url, last_seen_at DESC, snapshot_id DESC", (source_id,))
    snaps = _rows(cur)
    out = []
    for url, d in {s["url"]: s for s in snaps if s["role"] == "detail" and s["url"] not in known}.items():
        att = None
        if text_from(cfg) != "html":
            atts = [s for s in snaps if s["role"] == "attachment" and s["parent_url"] == url and mineru.supported(s["storage_path"])]
            if not atts:
                continue
            att = max(atts, key=lambda s: (s["storage_path"].endswith(".pdf"), s["byte_size"] or 0))
        it = Item(d, att)
        cur.execute("SELECT 1 FROM text_version WHERE snapshot_id = %s AND parser = %s AND lang = 'zh'",
                    (it.main["snapshot_id"], parser))
        if cur.fetchone() is None:
            out.append(it)
    return out


def existing_version(conn, it: Item, parser: str) -> tuple[int, int] | None:
    """这份正文快照已经用这个解析器解析过：(version_id, document_id)。官网把附件换回旧的那一份时会遇到。"""
    return conn.execute("SELECT version_id, document_id FROM text_version WHERE snapshot_id = %s AND parser = %s AND lang = 'zh'",
                        (it.main["snapshot_id"], parser)).fetchone()


# ---------------------------------------------------------------------------
# 写库
# ---------------------------------------------------------------------------

def upsert_org(cur, name: str, level: str | None) -> int:
    cur.execute("""INSERT INTO org (name, level) VALUES (%s, %s)
                   ON CONFLICT (name) DO UPDATE SET level = coalesce(org.level, EXCLUDED.level)
                   RETURNING org_id""", (name, level))
    return cur.fetchone()[0]


def upsert_series(cur, code: str, name: str, org_id: int, freq: str | None) -> int:
    cur.execute("""INSERT INTO doc_series (code, name, org_id, frequency) VALUES (%s, %s, %s, %s)
                   ON CONFLICT (code) DO UPDATE SET name = EXCLUDED.name
                   RETURNING series_id""", (code, name, org_id, freq))
    return cur.fetchone()[0]


def document_meta(cfg: SourceConfig, it: Item, full_text: str, extra_attrs: dict | None = None) -> dict:
    """写进 document 的元数据。定期系列必须能认出期次、发布日期，否则这一期查不到，算解析失败。"""
    dc = cfg.raw["document"]
    d, a = it.detail, it.attachment
    title = normalize(d["list_title"] or "")
    period = period_from_title(title, dc.get("title_pattern"))
    pub_raw = detail_meta(read_raw(d["storage_path"]), dc.get("published_meta")) or d["list_date"]
    pub_date = date.fromisoformat(pub_raw[:10]) if pub_raw else None
    if cfg.series_code:
        lack = [zh for ok, zh in ((period, "所属期间（标题：" + title + "）"), (pub_date, "发布日期"), (d["url"], "来源地址")) if not ok]
        if lack:
            raise ValueError("没有认出" + "、".join(lack))
    attrs = {"source_code": cfg.code, "list_date": d["list_date"],
             "published_at_precision": "day" if pub_date else None}
    if a:
        attrs["attachment_url"] = a["url"]
    for key, pat in dc.get("attr_patterns", {}).items():   # 从首段里抽的元数据，如例会届次
        m = re.search(pat, full_text.split("\n", 1)[0])
        if m:
            attrs[key] = m.group(1)
    attrs.update(extra_attrs or {})
    return {"title": title, "doc_type": dc.get("doc_type"), "level": dc.get("level"),
            "issued_date": issued_from_text(full_text, dc.get("issued_pattern"), pub_date, period),
            "published_at": datetime.combine(pub_date, datetime.min.time(), CN_TZ) if pub_date else None,
            "period_label": period.get("period_label"), "period_start": period.get("period_start"),
            "period_end": period.get("period_end"), "canonical_url": d["url"], "attrs": attrs}


META_FIELDS = ("title", "doc_type", "level", "issued_date", "published_at", "canonical_url")   # 切换版本时才更新的


def apply_meta(cur, doc_id: int, meta: dict) -> None:
    cur.execute(f"UPDATE document SET {', '.join(f'{k} = %s' for k in META_FIELDS)}, attrs = attrs || %s WHERE document_id = %s",
                [meta[k] for k in META_FIELDS] + [Jsonb(meta["attrs"]), doc_id])


def pack_meta(meta: dict) -> Jsonb:
    return Jsonb({k: v.isoformat() if isinstance(v, (date, datetime)) else v for k, v in meta.items() if k in META_FIELDS or k == "attrs"})


def find_document(cur, cfg: SourceConfig, it: Item, meta: dict) -> tuple[int, int | None, list[int]]:
    """（document_id 或 0，series_id，机关编号）。同一文件：系列内按期间，否则按详情页 URL。"""
    dc = cfg.raw["document"]
    series = load_series(cfg.series_code) if cfg.series_code else None
    issuer_ids = [upsert_org(cur, n, dc.get("level")) for n in dc.get("issuers", [])]
    series_id = upsert_series(cur, series["code"], series["name"], issuer_ids[0] if issuer_ids else None,
                              series.get("frequency")) if series else None
    if series_id and meta["period_label"]:
        cur.execute("SELECT document_id FROM document WHERE series_id = %s AND period_label = %s FOR UPDATE",
                    (series_id, meta["period_label"]))
    else:
        cur.execute("SELECT document_id FROM document WHERE canonical_url = %s FOR UPDATE", (meta["canonical_url"],))
    row = cur.fetchone()
    return (row[0] if row else 0), series_id, issuer_ids


def settle(cur, it: Item, doc_id: int, version_id: int, meta: dict, series_code: str | None) -> str:
    """把 version_id 定为这份文件的目标版本，返回结果：
      new          文件还没有在用版本：直接用它（原文马上可读）
      replacement  已有在用版本：记成替代版本，等后续步骤做完再切换
      current      就是在用版本；如果有没切换的替代版本，取消它（官网又换回来了）
      older        比现有的版本抓得早，不动（重解析历史页面时）"""
    canonical, pending, period_start = cur.execute(
        "SELECT canonical_version_id, pending_version_id, period_start FROM document WHERE document_id = %s", (doc_id,)).fetchone()
    if canonical is None:
        cur.execute("""UPDATE document SET canonical_version_id = %s, canonical_since = now(), pending_version_id = NULL,
                           pending_meta = NULL, pending_since = NULL WHERE document_id = %s""", (version_id, doc_id))
        apply_meta(cur, doc_id, meta)
        if series_code and period_start:                     # 补进一期历史：后面各期的信号要往回数到它
            progress.mark_signals_stale(cur, series_code, period_start, f"补进 {series_code} {meta['period_label']}")
        return "new"
    newest = cur.execute(
        """SELECT max(coalesce(d.fetched_at, r.first_seen_at)) FROM text_version v JOIN raw_snapshot r ON r.snapshot_id = v.snapshot_id
           LEFT JOIN delivery d ON d.version_id = v.version_id AND d.status = 'parsed'
           WHERE v.version_id = ANY(%s)""", ([x for x in (canonical, pending) if x and x != version_id],)).fetchone()[0]
    if newest is not None and it.when < newest:
        return "older"
    if version_id == canonical:
        cur.execute("UPDATE document SET pending_version_id = NULL, pending_meta = NULL, pending_since = NULL WHERE document_id = %s",
                    (doc_id,))
        apply_meta(cur, doc_id, meta)
        return "current"
    cur.execute("""UPDATE document SET pending_meta = %s, pending_since = CASE WHEN pending_version_id = %s THEN pending_since ELSE now() END,
                       pending_version_id = %s WHERE document_id = %s""", (pack_meta(meta), version_id, version_id, doc_id))
    return "replacement"


def close_delivery(cur, it: Item, parser: str, version_id: int, doc_id: int) -> None:
    if it.delivery_id:
        cur.execute("""UPDATE delivery SET status = 'parsed', parsed_with = %s, version_id = %s, document_id = %s, last_error = NULL,
                           next_retry_at = NULL, updated_at = now() WHERE delivery_id = %s""",
                    (parser, version_id, doc_id, it.delivery_id))


def mark_failed(conn, it: Item, error: str, *, held: bool = False) -> None:
    """记一次解析失败：原因、次数、下次什么时候再试。"""
    if not it.delivery_id:
        return
    n = it.attempts + 1
    held = held or n >= MAX_ATTEMPTS
    retry = datetime.now(timezone.utc) + timedelta(minutes=min(10 * 2 ** (n - 1), 1440))
    with conn.transaction():
        conn.execute("""UPDATE delivery SET status = %s, attempts = %s, last_error = %s, next_retry_at = %s, updated_at = now()
                        WHERE delivery_id = %s""",
                     ("held" if held else "failed", n, error[:2000], None if held else retry, it.delivery_id))
    print(f"    记第 {n} 次失败" + ("，停下等人处理（processing.parse --retry-held）" if held
                                  else f"，{retry.astimezone():%m-%d %H:%M} 之后再试"), file=sys.stderr, flush=True)


def adopt(conn, cfg: SourceConfig, it: Item, version_id: int, doc_id: int, parser: str) -> str:
    """这份正文以前解析过：不重解析，只把它重新定为目标版本。"""
    with conn.transaction(), conn.cursor() as cur:
        full_text = cur.execute("SELECT full_text FROM text_version WHERE version_id = %s", (version_id,)).fetchone()[0]
        meta = document_meta(cfg, it, full_text)
        cur.execute("SELECT 1 FROM document WHERE document_id = %s FOR UPDATE", (doc_id,))
        how = settle(cur, it, doc_id, version_id, meta, cfg.series_code)
        close_delivery(cur, it, parser, version_id, doc_id)
    return how


def write_item(conn, cfg: SourceConfig, it: Item, built: BuiltVersion, parser: str,
               extra_attrs: dict | None = None, stat_rows: list[tuple] | None = None) -> tuple[int, str]:
    """写一份解析结果，返回 (document_id, 结果)，结果见 settle；same_text 是正文和现有版本一字不差、没有新建版本。
    stat_rows：数值表的行（见 stat_table），与文本版本在同一个事务里写入 operation_stat。"""
    meta = document_meta(cfg, it, built.full_text, extra_attrs)
    d, a = it.detail, it.attachment
    first_seen = min(d["first_seen_at"], a["first_seen_at"]) if a else d["first_seen_at"]
    text_sha = sha256_bytes(built.full_text.encode("utf-8"))

    with conn.transaction(), conn.cursor() as cur:
        doc_id, series_id, issuer_ids = find_document(cur, cfg, it, meta)
        if doc_id:
            cur.execute("UPDATE document SET first_seen_at = least(first_seen_at, %s) WHERE document_id = %s", (first_seen, doc_id))
            same = cur.execute(
                """SELECT v.version_id FROM document d JOIN text_version v ON v.version_id IN (d.canonical_version_id, d.pending_version_id)
                   WHERE d.document_id = %s AND v.parser = %s AND v.text_sha256 = %s
                   ORDER BY v.version_id = d.canonical_version_id DESC LIMIT 1""", (doc_id, parser, text_sha)).fetchone()
            if same:                                         # 文件换了、正文一字没变：不新建版本
                settle(cur, it, doc_id, same[0], meta, cfg.series_code)
                close_delivery(cur, it, parser, same[0], doc_id)
                return doc_id, "same_text"
            n_old = cur.execute("""SELECT count(*) FROM sentence s JOIN document d ON d.canonical_version_id = s.version_id
                                   WHERE d.document_id = %s""", (doc_id,)).fetchone()[0]
            if len(built.sentences) < SHRINK * n_old and not it.accept_short:
                raise Held(f"新版只有 {len(built.sentences)} 句，现用版本 {n_old} 句，差得太多，没有采用；"
                           f"核对原件没问题再运行 processing.parse --accept {it.delivery_id or '（交付编号）'}")
        else:
            cur.execute("""INSERT INTO document (title, doc_type, level, issued_date, published_at, first_seen_at,
                               period_label, period_start, period_end, series_id, canonical_url, attrs)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING document_id""",
                        (meta["title"], meta["doc_type"], meta["level"], meta["issued_date"], meta["published_at"], first_seen,
                         meta["period_label"], meta["period_start"], meta["period_end"], series_id, meta["canonical_url"],
                         Jsonb(meta["attrs"])))
            doc_id = cur.fetchone()[0]
        for i, oid in enumerate(issuer_ids):
            cur.execute("""INSERT INTO document_issuer (document_id, org_id, role) VALUES (%s, %s, %s)
                           ON CONFLICT DO NOTHING""", (doc_id, oid, "lead" if i == 0 else "joint"))

        cur.execute("""INSERT INTO text_version (document_id, snapshot_id, parser, full_text, text_sha256)
                       VALUES (%s, %s, %s, %s, %s) RETURNING version_id""",
                    (doc_id, it.main["snapshot_id"], parser, built.full_text, text_sha))
        ver = cur.fetchone()[0]

        block_ids: list[int] = []
        for n, b in enumerate(built.blocks, 1):
            cur.execute("""INSERT INTO block (version_id, parent_id, ordinal, block_type, heading_level,
                               heading_path, section_key, text, char_start, char_end, page_no)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING block_id""",
                        (ver, block_ids[b["parent"]] if b["parent"] is not None else None, n,
                         b["block_type"], b["heading_level"], b["heading_path"], b["section_key"],
                         b["text"], b["char_start"], b["char_end"], b["page_no"]))
            block_ids.append(cur.fetchone()[0])
        cur.executemany(
            """INSERT INTO sentence (version_id, block_id, ordinal, text, char_start, char_end, norm_hash, tokens)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            [(ver, block_ids[s["block"]], n, s["text"], s["char_start"], s["char_end"], s["norm_hash"], s["tokens"])
             for n, s in enumerate(built.sentences, 1)])
        if stat_rows:
            cur.executemany(
                """INSERT INTO operation_stat (version_id, ordinal, category, tool, tool_group,
                                               injection, withdrawal, net, unit)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""", [(ver,) + r for r in stat_rows])
        how = settle(cur, it, doc_id, ver, meta, cfg.series_code)
        close_delivery(cur, it, parser, ver, doc_id)
    return doc_id, how


HOW_ZH = {"new": "新文件", "replacement": "替代版本，等后续步骤做完再切换，查询仍用上一版", "current": "就是在用版本",
          "older": "比现有版本旧，只留档", "same_text": "正文没变，没有新建版本"}


# ---------------------------------------------------------------------------
# 数值表（来源配置里有 [table] 的来源）
# ---------------------------------------------------------------------------

_NUM = re.compile(r"^[-−–]?\d+(?:\.\d+)?$")


def _number(cell: str):
    """“-” 或空 → None（没有发生，不是 0）；其余必须是数字，否则报错。"""
    t = cell.replace(",", "").replace("，", "").replace(" ", "")
    if t in ("", "-", "−", "–", "—"):
        return None
    if not _NUM.match(t):
        raise ValueError(f"不是数字：{cell!r}")
    return Decimal(t.replace("−", "-").replace("–", "-"))


def stat_table(cfg: SourceConfig, html: bytes, blocks: list[RawBlock]) -> list[tuple]:
    """详情页里的那张表 → (行序, 工具类型, 工具名称, 可比口径, 投放, 回笼, 净投放, 单位)。
    版式不符合配置（表格不是一张、表头变了、单位变了、出现没见过的工具名称）一律报错不入库：
    数字表宁可停下来让人看，也不要悄悄存错。"""
    tc = cfg.raw["table"]
    grids = htmltext.tables(html, cfg.raw["document"]["body_selector"])
    if len(grids) != 1:
        raise ValueError(f"正文里应当只有一张表，实际 {len(grids)} 张")
    header, *rows = grids[0]
    if header != tc["header"]:
        raise ValueError(f"表头变了：{header}")
    if not rows:
        raise ValueError("表格没有数据行")
    units = [m.group(1) for b in blocks if b.type == "footnote"
             for m in [re.match(r"^单位[:：]\s*(\S+)$", normalize(b.text))] if m]
    if units != [tc["unit"]]:
        raise ValueError(f"单位应为 {tc['unit']}，页面上是 {units}")
    group_of = {name: g for g, names in tc.get("groups", {}).items() for name in names}
    known = set(tc.get("tools", [])) | set(group_of)
    out = []
    for n, row in enumerate(rows, 1):
        if len(row) != len(header):
            raise ValueError(f"第 {n} 行应有 {len(header)} 列，实际 {len(row)} 列")
        category, tool = normalize(unify_punct(row[0])), normalize(unify_punct(row[1]))
        if tool not in known:
            raise ValueError(f"没见过的工具名称：{tool}（口径可能又变了，确认后加进配置的 [table] tools 或 groups）")
        try:
            inj, wd, net = (_number(c) for c in row[2:5])
        except ValueError as e:
            raise ValueError(f"第 {n} 行 {tool}：{e}") from None
        out.append((n, category, tool, group_of.get(tool), inj, wd, net, tc["unit"]))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="把已入库的原始快照解析成 document / block / sentence")
    ap.add_argument("--source", action="append")
    ap.add_argument("--limit", type=int, help="每个来源最多解析几份")
    ap.add_argument("--tier", default=mineru.DEFAULT_TIER, choices=["basic", "standard", "advanced"])
    ap.add_argument("--cached-only", action="store_true",
                    help="只处理 MinerU 已有缓存的文件（调解析规则时用，不触发新的 MinerU 运行）")
    ap.add_argument("--retry-held", action="store_true", help="停下等人处理的也再试一次")
    ap.add_argument("--accept", type=int, metavar="DELIVERY_ID", help="只处理这次交付；核对过原件，新版短很多也采用")
    args = ap.parse_args(argv)

    with single_writer("processing.parse"):
        return run(args)


def run(args) -> int:
    sources = {k: v for k, v in load_sources(args.source).items() if "document" in v.raw}
    ok = True
    with psycopg.connect(dbname=os.environ.get("PGDATABASE", "policydb")) as conn:
        if not progress.migrated(conn):
            raise SystemExit("库里没有处理进度表：" + progress.MIGRATION)
        for code, cfg in sources.items():
            try:
                ok &= run_source(conn, code, cfg, args)
            except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as e:   # 这个来源没法跑，别的来源照常
                conn.rollback()
                ok = False
                print(f"[{code}] 没有解析：{type(e).__name__}: {e}", file=sys.stderr, flush=True)
    return 0 if ok else EXIT_PARTIAL


def run_source(conn, code: str, cfg: SourceConfig, args) -> bool:
    ok = True
    from_html = text_from(cfg) == "html"
    parser = f"{htmltext.EXTRACTOR if from_html else mineru.engine_name(args.tier)}+{SEGMENTER}"
    with conn.cursor() as cur:
        items = pending_items(cur, cfg, parser, retry_held=args.retry_held, accept=args.accept)
    conn.commit()
    if not from_html and args.cached_only:
        items = [it for it in items if mineru.cache_path(
            (POLICY_DATA_DIR / it.attachment["storage_path"]).stem, args.tier).exists()]
    if args.limit is not None:
        items = items[:args.limit]
    print(f"[{code}] 待解析 {len(items)} 份（解析器 {parser}）")
    fresh = []
    for it in items:                                   # 以前解析过的正文（官网换回旧附件）：不用再解析
        known = existing_version(conn, it, parser)
        conn.commit()
        if known is None:
            fresh.append(it)
            continue
        try:
            how = adopt(conn, cfg, it, *known, parser)
            print(f"  ✓ {it.label}: document {known[1]}，这份正文解析过（版本 {known[0]}）：{HOW_ZH[how]}", flush=True)
        except Exception as e:
            conn.rollback()
            print(f"  ✗ {it.label}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            mark_failed(conn, it, f"{type(e).__name__}: {e}")
            ok = False
    if from_html:
        for it in fresh:
            ok &= parse_one_html(conn, cfg, it, parser)
        return ok
    skip_pages = int(cfg.raw["document"].get("skip_pages", 0))
    # 分批：每批先跑 MinerU（模型只加载一次，已缓存的跳过），再逐份写库；长任务中途可见进度
    for i in range(0, len(fresh), mineru.BATCH_SIZE):
        batch = fresh[i:i + mineru.BATCH_SIZE]
        why = ""
        try:
            mineru.ensure_extracted([POLICY_DATA_DIR / it.attachment["storage_path"] for it in batch], args.tier)
        except (RuntimeError, OSError) as e:
            why = str(e)
            print(f"  ! {e}", file=sys.stderr, flush=True)   # 个别失败不影响同批其他文件
        for it in batch:
            ok &= parse_one(conn, cfg, it, parser, args.tier, skip_pages, why)
    return ok


def annotate_pdf(raw_blocks: list[RawBlock], pdf_path) -> None:
    """回原 PDF 给正文段落标上字号（专栏边界判断）和首行缩进（跨页拼接判断）。"""
    pdf = PdfProbe(pdf_path)
    try:
        for b in raw_blocks:
            if b.type != "paragraph":
                continue
            p = probe(b.text)
            hit = pdf.find(p, b.page) if p else None
            if not hit:
                continue
            b.size = hit["size"]
            # 定位用的那几个字正好在段首，才能用它的横坐标判断首行缩进（约两个字宽 ≈ 28pt）
            if b.x0 is not None and b.text.lstrip().startswith(p):
                b.indented = hit["x"] - b.x0 * hit["width"] > 8
    finally:
        pdf.close()


_TERMINAL = re.compile(r"[。！？!?；：;:…][”’」』）)]*\s*$")
_PASS_THROUGH = {"caption", "table", "footnote"}     # 段落被它们截断时，可以跨过去接上


def join_blocks(blocks: list[RawBlock], events: list[dict] | None = None) -> list[RawBlock]:
    """拼接被分页或图表截断的段落。规则：
      上一段没有句末标点 → 接上（可跨过中间的图表标题、表格、注释、页脚注），除非本段首行有缩进（那是新段落）；
      上一段已收尾、上一页的表格注释没有收尾、本段是本页第一段 → 接回注释；
      上一段有句末标点，但本段是新一页的第一段且首行没有缩进 → 同一段跨页续写，也接上。
    正文优先：页底常有脚注，正文被截在页底时，后半截要接回正文而不是脚注。
    events：传入列表时，记录每个“本页第一段”的拼接决策（质量检查用）。
    """
    out: list[RawBlock] = []
    for b in blocks:
        if b.type != "paragraph" or not out:
            out.append(b)
            continue
        last = out[-1]
        j = len(out) - 1                       # 往前跳过图表标题、表格、注释，找最近的正文段
        while j >= 0 and out[j].type in _PASS_THROUGH:
            j -= 1
        prev = out[j] if j >= 0 and out[j].type == "paragraph" else None
        decision, target = "split", None
        if prev is not None and not _TERMINAL.search(prev.text) and b.indented is not True:
            decision, target = "merge", prev               # 上一段没写完（可能隔着图表、页脚注）
        elif (last.type == "footnote" and b.first_on_page and b.indented is not True
                and not _TERMINAL.search(last.text)):
            decision, target = "merge_note", last          # 正文已收尾、上一页的表格注释没写完
        elif prev is not None and b.first_on_page and b.indented is False:
            decision, target = "merge_unindented", prev    # 上一段已收尾，但本页首行没缩进：同段续写
        if events is not None and b.first_on_page and (prev is not None or last.type == "footnote"):
            ref = target or prev or last
            events.append({"page": b.page, "decision": decision, "indented": b.indented,
                           "prev_tail": ref.text[-18:], "head": b.text[:22]})
        if target is None:
            out.append(b)
        else:
            target.text += b.text
    return out


def prepare_blocks(path, tier: str, skip_pages: int, events: list[dict] | None = None) -> list[RawBlock]:
    """MinerU 块 → （PDF：标字号和缩进）→ 拼接 → 推断标题层级。解析和质量检查共用。"""
    raw_blocks = mineru.extract(path, tier, skip_pages)
    if path.suffix.lower() == ".pdf":
        annotate_pdf(raw_blocks, path)
    return infer_heading_levels(join_blocks(raw_blocks, events))


def prepare_html(cfg: SourceConfig, storage_path: str) -> tuple[list[RawBlock], dict]:
    """详情页 → 块 + 抽取统计。解析和质量检查共用。"""
    selector = cfg.raw["document"].get("body_selector")
    if not selector:
        raise ValueError(f"{cfg.code}: text_from = \"html\" 需要配置 [document] body_selector")
    blocks, stats = htmltext.extract(read_raw(storage_path), selector)
    return infer_heading_levels(blocks), stats


def parse_one_html(conn, cfg: SourceConfig, it: Item, parser: str) -> bool:
    try:
        blocks, stats = prepare_html(cfg, it.detail["storage_path"])
        built = build_version(blocks)
        stat_rows = None
        if "table" in cfg.raw:                  # 纯数字表：没有句子是正常的
            stat_rows = stat_table(cfg, read_raw(it.detail["storage_path"]), blocks)
        elif not built.sentences:
            raise RuntimeError("没有解析出任何句子")
        if stats["extracted_chars"] + stats["dropped_chars"] != stats["container_chars"]:
            raise RuntimeError(f"抽出 {stats['extracted_chars']} 字、去掉 {stats['dropped_chars']} 字，"
                               f"正文容器里有 {stats['container_chars']} 字")
        doc_id, how = write_item(conn, cfg, it, built, parser, {"html_extract": stats}, stat_rows)
    except Exception as e:
        return parse_failed(conn, it, e)
    print(f"  ✓ {it.label}: document {doc_id}，块 {len(built.blocks)}，句子 {len(built.sentences)}，"
          f"全文 {len(built.full_text)} 字；{HOW_ZH[how]}", flush=True)
    return True


def parse_failed(conn, it: Item, e: Exception) -> bool:
    conn.rollback()
    why = str(e) if isinstance(e, Held) else f"{type(e).__name__}: {e}"
    print(f"  ✗ {it.label}: {why}", file=sys.stderr, flush=True)
    mark_failed(conn, it, why, held=isinstance(e, Held))
    return False


def parse_one(conn, cfg: SourceConfig, it: Item, parser: str, tier: str, skip_pages: int, mineru_error: str = "") -> bool:
    path = POLICY_DATA_DIR / it.attachment["storage_path"]
    try:
        if not mineru.cache_path(path.stem, tier).exists():
            raise RuntimeError("MinerU 没有产出" + (f"：{mineru_error}" if mineru_error else ""))
        built = build_version(prepare_blocks(path, tier, skip_pages))
        if not built.sentences:
            raise RuntimeError("没有解析出任何句子")
        doc_id, how = write_item(conn, cfg, it, built, parser)
    except Exception as e:
        return parse_failed(conn, it, e)
    print(f"  ✓ {it.label}: document {doc_id}，块 {len(built.blocks)}，句子 {len(built.sentences)}，"
          f"全文 {len(built.full_text)} 字；{HOW_ZH[how]}", flush=True)
    return True


if __name__ == "__main__":
    sys.exit(main())
