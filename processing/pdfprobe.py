"""回原 PDF 查排版信息：一段文字在某页的字号和首字横坐标。解析（专栏边界）和质量检查共用。"""

from __future__ import annotations

import re
from collections import Counter

import pypdfium2 as pdfium
import pypdfium2.raw as pdfraw

_CJK_RUN = re.compile(r"[一-鿿，、]{6,}")


def probe(text: str) -> str | None:
    """段首附近一段连续中文，用来回 PDF 里定位（PDF 文本在数字和中文之间常有空格）。"""
    m = _CJK_RUN.search(text[:40])
    return m.group(0)[:8] if m else None


def mode(xs):
    return Counter(xs).most_common(1)[0][0] if xs else None


class PdfProbe:
    def __init__(self, path) -> None:
        self.pdf = pdfium.PdfDocument(str(path))
        self._tp: dict[int, object] = {}

    def textpage(self, idx: int):
        if idx not in self._tp:
            self._tp[idx] = self.pdf[idx].get_textpage()
        return self._tp[idx]

    def find(self, text: str, page_no: int | None):
        """在第 page_no 页（1 起）及前后一页找 text，返回 {page, size, x, width}；找不到返回 None。"""
        pages = [page_no - 1, page_no, page_no - 2] if page_no else range(len(self.pdf))
        for idx in pages:
            if not 0 <= idx < len(self.pdf):
                continue
            tp = self.textpage(idx)
            hit = tp.search(text).get_next()
            if hit:
                i, count = hit
                # “字号”取这几个字里最高的字形高度：有的 PDF 把字号写进变换矩阵，
                # FPDFText_GetFontSize 一律返回 1.0；字形实际高度不受影响
                heights = [tp.get_charbox(k)[3] - tp.get_charbox(k)[1] for k in range(i, i + count)]
                return {"page": idx + 1, "size": round(max(heights) * 2) / 2,
                        "font_size": round(pdfraw.FPDFText_GetFontSize(tp.raw, i), 1),
                        "x": tp.get_charbox(i)[0], "width": self.pdf[idx].get_width()}
        return None

    def size_of(self, text: str, page_no: int | None) -> float | None:
        p = probe(text)
        hit = self.find(p, page_no) if p else None
        return hit["size"] if hit else None

    def close(self) -> None:
        for tp in self._tp.values():
            tp.close()
        self.pdf.close()
