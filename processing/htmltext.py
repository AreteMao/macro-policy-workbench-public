"""HTML 正文抽取：详情页的正文容器 → RawBlock 列表（与 MinerU 路径相同的中间块）。

正文只在网页里、没有附件的来源（新闻稿等）走这条路径。只取配置指定的正文容器，
容器之外的导航、页脚、分享栏一概不碰；容器里的文字原样保留，规范化留给 parse.build_version。

  段落：p / div / li 等块级元素，或 <br> 分隔的文字
  标题：h1–h6
  标点：中文语境里的半角 , ; : ? ! ( ) 统一成全角（网页录入时常混进半角逗号，跨期对比会当成改动）
  表格：每行至少有一行多于一格 → 表格块（单元格用制表符分隔）；每行只有一格的是排版用的表格，当容器处理

抽取规则改了就递增 EXTRACTOR，会生成新的 text_version。
"""

from __future__ import annotations

import re

from bs4 import BeautifulSoup, NavigableString, Tag
from bs4.element import PreformattedString

from .mineru import RawBlock
from .text import unify_punct

EXTRACTOR = "html_v3"          # v2：去掉文末的“（完）”；v3：中文语境里的半角标点统一成全角

_SKIP = {"script", "style", "noscript", "template", "iframe", "object", "embed", "svg",
         "form", "button", "select", "input", "textarea", "head", "title"}
_BLOCK = {"p", "div", "section", "article", "blockquote", "center", "pre", "ul", "ol", "dl", "dd", "dt",
          "li", "tr", "td", "th", "tbody", "thead", "tfoot", "table", "h1", "h2", "h3", "h4", "h5", "h6", "hr"}
_HEADING = {f"h{i}": i for i in range(1, 7)}
_WS = re.compile(r"\s+")
_END_MARK = re.compile(r"\s*[（(]\s*完\s*[）)]\s*$")       # 新闻稿文末的“（完）”，不是正文
_NOTE = re.compile(r"^\s*(单位|注|数据来源|资料来源)\s*[:：]")
_HIDDEN = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.I)


class ExtractError(Exception):
    pass


def _hidden(tag: Tag) -> bool:
    return bool(_HIDDEN.search(tag.get("style") or "")) or tag.has_attr("hidden")


def _visible_text(node: Tag) -> str:
    """容器内的全部可见文字（不含脚本、样式、隐藏元素），覆盖率的分母。"""
    out = []
    for el in node.descendants:
        if isinstance(el, NavigableString) and not isinstance(el, PreformattedString):
            if not any(p.name in _SKIP or _hidden(p) for p in el.parents if p is not node.parent and isinstance(p, Tag)):
                out.append(str(el))
    return "".join(out)


def _squash(s: str) -> str:
    return _WS.sub("", s.replace("\xa0", "").replace("　", ""))


def _is_data_table(table: Tag) -> bool:
    rows = [tr for tr in table.find_all("tr") if tr.find_parent("table") is table]
    return any(len([c for c in tr.find_all(["td", "th"]) if c.find_parent("tr") is tr]) > 1 for tr in rows)


def table_grid(table: Tag) -> list[list[str]]:
    """表格 → 行列对齐的二维数组：合并单元格（rowspan / colspan）按跨度把同一文字填进每一格，
    这样“工具类型”那种竖向合并的列在每一行都有值。空行丢掉。"""
    grid: list[list[str]] = []
    carry: dict[int, tuple[int, str]] = {}          # 列号 → (还要往下占几行, 文字)
    for tr in table.find_all("tr"):
        if tr.find_parent("table") is not table:
            continue
        row: list[str] = []
        cells = [c for c in tr.find_all(["td", "th"]) if c.find_parent("tr") is tr]
        col = 0

        def fill_carried() -> None:
            nonlocal col
            while col in carry:
                left, text = carry[col]
                row.append(text)
                if left > 1:
                    carry[col] = (left - 1, text)
                else:
                    del carry[col]
                col += 1

        for c in cells:
            fill_carried()
            text = _WS.sub(" ", c.get_text(" ", strip=True).replace("\xa0", " ")).strip()
            rs, cs = _span(c.get("rowspan")), _span(c.get("colspan"))
            for _ in range(cs):
                row.append(text)
                if rs > 1:
                    carry[col] = (rs - 1, text)
                col += 1
        fill_carried()
        if any(row):
            grid.append(row)
    return grid


def _span(v) -> int:
    try:
        return max(1, int(v))
    except (TypeError, ValueError):
        return 1


def _table_text(table: Tag) -> str:
    return "\n".join("\t".join(row) for row in table_grid(table))


def tables(html: bytes, selector: str) -> list[list[list[str]]]:
    """正文容器里的数据表格，每张是行列对齐的二维数组（数值表解析用）。"""
    root = BeautifulSoup(html, "html.parser").select_one(selector)
    if root is None:
        raise ExtractError(f"页面里没有正文容器 {selector}")
    inner = lambda t: any(p is not root and p.name == "table" for p in t.parents if p in root.descendants)
    return [table_grid(t) for t in root.find_all("table") if _is_data_table(t) and not inner(t)]


def extract(html: bytes, selector: str) -> tuple[list[RawBlock], dict]:
    """返回（块，统计）。统计供质量检查用：
      container_chars  容器内可见文字的字数（去空白）
      extracted_chars  抽出的块的字数（去空白）
      dropped_chars    有意去掉的字数（文末的“（完）”）；抽出 + 去掉 应当等于容器，不等说明有文字被漏掉或重复
      images           容器内的图片数（正文可能是图片，文字抽不出来）
      links            容器内的链接数（可能有没抓的附件）
    """
    soup = BeautifulSoup(html, "html.parser")
    found = soup.select(selector)
    if not found:
        raise ExtractError(f"页面里没有正文容器 {selector}")
    if len(found) > 1:
        raise ExtractError(f"正文容器 {selector} 匹配到 {len(found)} 处")
    root = found[0]

    blocks: list[RawBlock] = []
    buf: list[str] = []
    table_chars = [0]

    def flush(kind: str = "paragraph", level: int | None = None) -> None:
        text = _WS.sub(" ", "".join(buf).replace("\xa0", " ")).strip()
        buf.clear()
        if text.replace("　", "").strip():
            if kind == "paragraph" and _NOTE.match(text):
                kind = "footnote"                    # “单位：亿元”“注：……”是表格的注释，不拆句子
            blocks.append(RawBlock(kind, text, level=level))

    def walk(node: Tag, kind: str, level: int | None) -> None:
        for child in node.children:
            if isinstance(child, NavigableString):
                if not isinstance(child, PreformattedString):   # 注释、CDATA、声明都不是正文
                    buf.append(str(child))
                continue
            name = child.name
            if name in _SKIP or _hidden(child):
                continue
            if name == "br":
                flush(kind, level)
            elif name == "table" and _is_data_table(child):
                flush(kind, level)
                text = _table_text(child)
                if text:
                    blocks.append(RawBlock("table", text))
                    table_chars[0] += len(_squash(_visible_text(child)))
            elif name in _BLOCK:
                flush(kind, level)
                k, lv = ("heading", _HEADING[name]) if name in _HEADING else \
                        ("list_item", None) if name == "li" else ("paragraph", None)
                walk(child, k, lv)
                flush(k, lv)
            else:
                walk(child, kind, level)

    walk(root, "paragraph", None)
    flush()
    dropped = 0
    if blocks and blocks[-1].type == "paragraph":          # 只去最后一段末尾的那一个
        last = blocks[-1]
        cut = _END_MARK.sub("", last.text)
        dropped = len(_squash(last.text)) - len(_squash(cut))
        if cut.strip():
            last.text = cut
        else:
            blocks.pop()
    for b in blocks:                                       # 一对一替换，不改变字数，覆盖率照常核对
        b.text = unify_punct(b.text)
    stats = {
        "container_chars": len(_squash(_visible_text(root))),
        # 表格块按原始单元格计字数：合并单元格展开后同一文字会重复出现
        "extracted_chars": sum(len(_squash(b.text)) for b in blocks if b.type != "table") + table_chars[0],
        "dropped_chars": dropped,
        "images": len(root.find_all("img")),
        "links": len([a for a in root.find_all("a") if a.get("href")]),
    }
    return blocks, stats


def long_text_outside(html: bytes, selector: str, min_len: int = 80) -> list[str]:
    """正文容器之外的长文字（质量检查用）：模板里的导航、页脚都很短，
    容器外出现成段的文字，多半是正文没有全放在容器里。"""
    soup = BeautifulSoup(html, "html.parser")
    root = soup.select_one(selector)
    out = []
    for el in (soup.body or soup).descendants:
        if not isinstance(el, NavigableString) or isinstance(el, PreformattedString):
            continue
        parents = [p for p in el.parents if isinstance(p, Tag)]
        if any(p is root or p.name in _SKIP or _hidden(p) for p in parents):
            continue
        t = _WS.sub(" ", str(el)).strip()
        if len(t) >= min_len:
            out.append(t)
    return out
