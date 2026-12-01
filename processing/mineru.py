"""MinerU 适配器：附件 → MinerU middle JSON（按内容哈希缓存）→ RawBlock 列表。

调用 mineru-kit（独立虚拟环境 .venv-mineru，进程内加载模型，不依赖 MinerU 后台服务，
不走远程解析）。一次调用可传多个文件，模型只加载一次。

缓存：POLICY_DATA_DIR/derived/mineru/<engine>/<sha 前两位>/<sha>.json
engine = mineru-<版本>-<档位>，升级 MinerU 或换档位会生成新的缓存和新的 text_version。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from functools import lru_cache
from html.parser import HTMLParser
from pathlib import Path

from fetcher.common import POLICY_DATA_DIR, REPO_ROOT

DEFAULT_TIER = "standard"
MINERU_KIT = Path(os.environ.get("MINERU_KIT", REPO_ROOT / ".venv-mineru" / "bin" / "mineru-kit"))
CACHE_DIR = POLICY_DATA_DIR / "derived" / "mineru"
SUPPORTED_EXTS = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".rtf", ".odt", ".ofd"}
BATCH_SIZE = 10

DROP_TYPES = {"page_number", "page_header", "page_footer", "header", "footer", "index", "discarded"}
_TERMINAL = re.compile(r"[。！？!?；：;:…][”’」』）)]*\s*$")
_END_MARK = re.compile(r"^\s*[（(]\s*完\s*[）)]\s*$")
_END_MARK_TAIL = re.compile(r"\s*[（(]\s*完\s*[）)]\s*$")
_NOTE_PREFIX = re.compile(r"^\s*(注\s*[:：]|数据来源|资料来源|来源\s*[:：]|单位\s*[:：])")
# MinerU 有时把图表标题当正文或标题：“图1 货币市场利率走势”“表 3 …”“图 住户和…情况”
# 不带编号的（“图住户和…增速情况”）要求以典型的图表标题词结尾，避免把“表明……”当成表格标题
_CAPTION = re.compile(r"^\s*(图|表)\s*(\d+|[一二三四五六七八九十]+)\s*[:：]?\s*\S|"
                      r"^\s*(图|表)\s*\S.*(情况|走势|趋势|结构|变化|对比|比较|增速|增长|分布|指标|指数|余额|占比|规模|利率|收益率|价格|曲线|构成|关系|贡献|差额|水平)\s*$")
# MinerU 有时把带编号的小节标题当正文：短、带编号、无句末标点
_NUMBERED_HEAD = re.compile(r"^\s*(第[一二三四五六七八九十]+部分|[一二三四五六七八九十]+、|"
                            r"[（(][一二三四五六七八九十]+[）)]|专栏\s*\d+|\d{1,2}\s*[.．、](?!\d))")


@dataclass
class RawBlock:
    type: str                    # heading / paragraph / list_item / table / caption / footnote / box_end
    text: str
    level: int | None = None
    page: int | None = None      # 1 起
    size: float | None = None    # PDF 字号（仅 PDF，供专栏边界判断）
    first_on_page: bool = False  # 是否本页第一个内容块（跨页拼接判断用）
    x0: float | None = None      # MinerU 块左边界（占页宽比例），与段首字横坐标比较得出首行缩进
    indented: bool | None = None # 首行是否缩进（仅 PDF 且定位成功时有值）


def looks_like_caption(text: str) -> bool:
    t = text.strip()
    return bool(_CAPTION.match(t)) and len(t) <= 60 and not _TERMINAL.search(t)


def looks_like_heading(text: str) -> bool:
    t = text.strip()
    return bool(_NUMBERED_HEAD.match(t)) and len(t) <= 60 and not _TERMINAL.search(t)


def supported(path: str) -> bool:
    return Path(path).suffix.lower() in SUPPORTED_EXTS


@lru_cache(maxsize=1)
def mineru_version() -> str:
    py = MINERU_KIT.parent / "python"
    out = subprocess.run([str(py), "-c", "import mineru.version as v; print(v.__version__)"],
                         capture_output=True, text=True, check=True)
    return out.stdout.strip()


def engine_name(tier: str) -> str:
    return f"mineru-{mineru_version()}-{tier}"


def cache_path(sha: str, tier: str) -> Path:
    return CACHE_DIR / engine_name(tier) / sha[:2] / f"{sha}.json"


def ensure_extracted(paths: list[Path], tier: str) -> None:
    """对还没有缓存的文件批量运行 mineru-kit。文件名必须是 <sha256>.<ext>（原文档案即如此）。"""
    todo = [p for p in paths if not cache_path(p.stem, tier).exists()]
    for i in range(0, len(todo), BATCH_SIZE):
        batch = todo[i:i + BATCH_SIZE]
        with tempfile.TemporaryDirectory(dir=POLICY_DATA_DIR) as tmp:
            cmd = [str(MINERU_KIT), "parse", *map(str, batch), "-o", tmp, "-f", "middle_json", "--tier", tier]
            r = subprocess.run(cmd, capture_output=True, text=True)
            for p in batch:
                out = Path(tmp) / f"{p.stem}.json"
                if out.exists():
                    dest = cache_path(p.stem, tier)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(out, dest)
            missing = [p.name for p in batch if not cache_path(p.stem, tier).exists()]
            if missing:
                tail = "\n".join((r.stderr or r.stdout).strip().splitlines()[-5:])
                raise RuntimeError(f"MinerU 没有产出 {missing}（退出码 {r.returncode}）：{tail}")


# ---------------------------------------------------------------------------
# middle JSON → RawBlock
# ---------------------------------------------------------------------------

def _spans_text(content) -> str:
    """拼接一个块里所有文字片段（text / inline_equation）。"""
    if isinstance(content, str):
        return content
    out = []
    for c in content or []:
        if isinstance(c, dict):
            if c.get("type") in ("text", "inline_equation") and isinstance(c.get("content"), str):
                out.append(c["content"])
            elif isinstance(c.get("content"), list):
                out.append(_spans_text(c["content"]))
    return "".join(out)


class _TableText(HTMLParser):
    """HTML 表格 → 每行一行文字，单元格用制表符分隔（解析阶段再逐格规范化）。"""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[str]] = []
        self._cell: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.rows.append([])
        elif tag in ("td", "th"):
            self._cell = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None:
            if not self.rows:
                self.rows.append([])
            self.rows[-1].append("".join(self._cell).strip())
            self._cell = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def table_text(html: str) -> str:
    p = _TableText()
    p.feed(html or "")
    return "\n".join("\t".join(r) for r in p.rows if any(r))


def _is_cover(page: dict) -> bool:
    """封面、署名页：没有成段的文字（最长的文字块不到 50 字）。"""
    texts = [_spans_text(b.get("content")) for b in page.get("blocks", [])
             if b.get("type") in ("text", "paragraph_title", "doc_title", "title", "list")]
    return max((len(t.strip()) for t in texts), default=0) < 50


def middle_to_blocks(doc: dict, skip_pages: int = 0) -> list[RawBlock]:
    """MinerU 块 → RawBlock：丢页码和目录、分类（标题 / 正文 / 图表标题 / 注释 / 表格）。
    不在这里拼接段落：拼接要用到 PDF 首行缩进，统一由 parse.join_blocks 处理。"""
    blocks: list[RawBlock] = []
    skipping = True
    for page in doc.get("pages", []):
        pno = page["page_idx"] + 1
        # 前 skip_pages 页里，看起来像封面 / 署名页的才跳过（有的早年报告第 1 页就是正文）
        if skipping and pno <= skip_pages and _is_cover(page):
            continue
        skipping = False
        first_on_page = True
        for b in page.get("blocks", []):
            t = b.get("type")
            if t in DROP_TYPES:
                continue
            if t in ("doc_title", "paragraph_title", "title"):
                text = _spans_text(b.get("content"))
                kind = "footnote" if _NOTE_PREFIX.match(text) else ("caption" if looks_like_caption(text) else "heading")
                blocks.append(RawBlock(kind, text, page=pno, first_on_page=first_on_page))
            elif t in ("text", "list", "equation", "interline_equation", "aside_text", "ref_text"):
                text = _spans_text(b.get("content"))
                if _END_MARK.match(text):          # 文末的“（完）”
                    continue
                text = _END_MARK_TAIL.sub("", text)
                if _NOTE_PREFIX.match(text):
                    kind = "footnote"
                elif looks_like_caption(text):
                    kind = "caption"
                elif looks_like_heading(text):
                    kind = "heading"
                else:
                    kind = "list_item" if t == "list" else "paragraph"
                bbox = b.get("bbox") or [None]
                blocks.append(RawBlock(kind, text, page=pno, first_on_page=first_on_page, x0=bbox[0]))
            elif t in ("table", "chart", "image", "figure"):
                for c in b.get("content") or []:
                    ct = c.get("type", "")
                    if ct.endswith("_caption"):
                        blocks.append(RawBlock("caption", _spans_text(c.get("content")), page=pno))
                    elif ct.endswith("_footnote"):
                        blocks.append(RawBlock("footnote", _spans_text(c.get("content")), page=pno))
                    elif ct == "table_body" and isinstance(c.get("content"), str):
                        blocks.append(RawBlock("table", table_text(c["content"]), page=pno))
            elif t == "page_footnote":
                blocks.append(RawBlock("footnote", _spans_text(b.get("content")), page=pno))
            else:
                text = _spans_text(b.get("content"))
                if text.strip():
                    blocks.append(RawBlock("paragraph", text, page=pno))
            first_on_page = False
    return blocks


def extract(path: Path, tier: str = DEFAULT_TIER, skip_pages: int = 0) -> list[RawBlock]:
    ensure_extracted([path], tier)
    doc = json.loads(cache_path(path.stem, tier).read_text(encoding="utf-8"))
    if doc.get("schema") != "docvortex.middle" or not str(doc.get("schema_version", "")).startswith("2."):
        raise RuntimeError(f"不认识的 MinerU 输出格式：{doc.get('schema')} {doc.get('schema_version')}")
    return middle_to_blocks(doc, skip_pages)
