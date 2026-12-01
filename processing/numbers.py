"""数字切分：修复旧 PDF 拆开的数字，统一负号和区间符号，给出数字的规范写法。纯函数，不依赖数据库。

processing.text.norm_hash（v2）和 processing.slots 都用这里的切分，“同一个数”在 hash、模板、数值表里的口径一致：
  · 旧 PDF 拆开的数字合并回去：1 2. 1% → 12.1%，1 1 . 5 % → 11.5%，2 016年 → 2016年。
    数字、小数点、% 之间的空白去掉；起头的数字前面不能是英文字母或数字（M2 1 3.0% 只合并后面的 1 3.0%）。
    例外：两个完整年份之间只隔空白、后面跟“年”（1991 2000年）是旧 PDF 丢了横线，补成区间 1991~2000年，不合并。
  · 负号：- − － ﹣ ‒ – 后面跟数字、前面不是数字或单位 → '-'（12月份为-1.7%）。
  · 区间：上面这些符号以及 ~ ～ —，前面是数字、%、月、年、天、日 → '~'（1-9月、2%-3%、1—5月、1-3年）；
    前面是紧跟在数字后的短括注也算区间（3（含）-6个月）。
    “至”“到”前面是数字、%、月、年时同样换成 '~'（1至9月）；“降至3.35%”的“至”不动。
    连写的“——”是中文破折号，不当负号也不当区间。
  · 全角数字、全角小数点、全角百分号折成半角。
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass

_FOLD = {ord(c): unicodedata.normalize("NFKC", c) for c in "０１２３４５６７８９．％～"}
_MINUS = "-−－﹣‒–"                       # 可以当负号的横线
_EMDASH = "—"                              # 只在两个数字之间当区间符
_SPACED = re.compile(r"(?<![A-Za-z0-9.])\d(?:[ \t]*[\d.])*(?:[ \t]*[%‰])?")
_RANGE_LEFT = set("%‰月年天日")
_DASH_BEFORE_DIGIT = re.compile(rf"[{_MINUS}{_EMDASH}~至到](?=[ \t]*\d)")
_PAREN_AFTER_DIGIT = re.compile(r"\d[（(][^（）()]{0,6}[）)]$")
_YEAR_PAIR = re.compile(r"((?:19|20)\d\d)[ \t]+((?:19|20)\d\d)")

# 一个数（可带千分位逗号、小数）；千分位逗号后必须正好三位数字
NUM_CORE = r"\d+(?:,\d{3}(?!\d))*(?:\.\d+)?"
# 一个数值写法：可带负号，可以是区间（2~3、2%~3%、-1~2）
NUMBER = re.compile(rf"(?P<sign>-)?(?P<num>{NUM_CORE})(?P<pct>[%‰])?(?:~(?P<sign2>-)?(?P<num2>{NUM_CORE}))?")
_KEEP = set("%‰~")


@dataclass(frozen=True)
class Repaired:
    text: str                        # 修复后的文本
    pos: tuple[int, ...]             # 修复后每个字符在原文里的下标
    merged: frozenset[int]           # 修复后哪些字符属于“拆开后又合并回去”的数字

    def span_in_source(self, start: int, end: int) -> tuple[int, int]:
        """修复后文本上的 [start, end) → 原文上的 [start, end)。"""
        if start >= end:
            p = self.pos[start] if start < len(self.pos) else (self.pos[-1] + 1 if self.pos else 0)
            return p, p
        return self.pos[start], self.pos[end - 1] + 1


def repair(text: str) -> Repaired:
    t = text.translate(_FOLD)
    src = list(range(len(t)))
    out: list[str] = []
    pos: list[int] = []
    merged: set[int] = set()
    i = 0
    for m in _SPACED.finditer(t):
        body = m.group()
        core = body if body.endswith(("%", "‰")) else body.rstrip(". \t")
        if not re.search(r"[ \t]", core):
            continue
        out.append(t[i:m.start()])
        pos.extend(src[i:m.start()])
        y = _YEAR_PAIR.fullmatch(core)
        if y and t[m.start() + len(core):m.start() + len(core) + 1] == "年" and int(y[1]) < int(y[2]):
            a, b = m.start(), m.start() + y.start(2)        # 1991 2000年：补回丢掉的区间符，“~”记在第一个空白上
            out.append(y[1] + "~" + y[2])
            pos.extend(src[a:a + 5] + src[b:b + 4])
            i = m.start() + len(core)
            continue
        for k in range(m.start(), m.start() + len(core)):
            if not t[k].isspace():
                merged.add(len(pos))
                out.append(t[k])
                pos.append(src[k])
        i = m.start() + len(core)
    out.append(t[i:])
    pos.extend(src[i:])
    t = "".join(out)

    chars = list(t)
    for m in _DASH_BEFORE_DIGIT.finditer(t):
        k = m.start()
        c = t[k]
        left = t[:k].rstrip(" \t")
        prev = left[-1] if left else " "                    # 无前文时也要识别句首负号
        if prev in "）)" and _PAREN_AFTER_DIGIT.search(left):
            prev = "0"                                      # 3（含）-6个月：括号前是数字，横线是区间
        if c in "~":
            chars[k] = "~"
        elif c in "至到":
            if prev.isdigit() or prev in "%‰月年":
                chars[k] = "~"
        elif c == _EMDASH:
            if (prev.isdigit() or prev in _RANGE_LEFT) and t[k + 1:k + 2] != _EMDASH and prev != _EMDASH:
                chars[k] = "~"
        else:                                               # 普通横线
            if prev.isdigit() or prev in _RANGE_LEFT:
                chars[k] = "~"
            elif prev not in _MINUS + _EMDASH:
                chars[k] = "-"
    return Repaired("".join(chars), tuple(pos), frozenset(merged))


def canonical(literal: str) -> str:
    """数字的规范写法：去掉千分位逗号，其余照抄（保留小数点、负号、区间符、百分号）。"""
    return literal.replace(",", "")


def _drop_punct(s: str) -> str:
    return "".join(ch for ch in s if ch in _KEEP or not (unicodedata.category(ch).startswith(("P", "Z", "S"))
                                                        or ch.isspace()))


def hash_key(clean: str) -> str:
    """norm_hash v2 的输入：数字按规范写法保留（含 . - ~ %），其余标点和空白去掉。clean 是 repair() 之后的文本。"""
    out, i = [], 0
    for m in NUMBER.finditer(clean):
        out.append(_drop_punct(clean[i:m.start()]))
        out.append(canonical(m.group()))
        i = m.end()
    out.append(_drop_punct(clean[i:]))
    return "".join(out)


def norm_hash_v2(text: str) -> str:
    return hashlib.md5(hash_key(repair(text).text).encode("utf-8")).hexdigest()


def norm_hash_v1(text: str) -> str:
    """旧口径（2026-11 以前）：去掉所有标点、符号和空白后的 md5。1.2 与 12、-120 与 120 不分。只用于新旧对照。"""
    core = "".join(ch for ch in text if not unicodedata.category(ch).startswith(("P", "Z", "S")) and not ch.isspace())
    return hashlib.md5(core.encode("utf-8")).hexdigest()
