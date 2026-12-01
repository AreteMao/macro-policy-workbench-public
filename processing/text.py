"""文本规范化、断句、分词。所有偏移量都基于 normalize() 之后的文本。"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from pathlib import Path

from .numbers import norm_hash_v2

DICT_PATH = Path(__file__).resolve().parent.parent / "config" / "dict" / "policy_terms.txt"

# 中日韩文字及全角标点：两侧有这类字符时，中间的空白是排版产生的，应当去掉
_CJK = r"　-〿㐀-䶿一-鿿豈-﫿＀-￯“”‘’…—"
_SPACE_NEAR_CJK = re.compile(rf"(?<=[{_CJK}])[ \t]+|[ \t]+(?=[{_CJK}])")
_MULTI_SPACE = re.compile(r"[ \t]{2,}")
# 全角字母数字 → 半角；全角标点（，。（）等）保留
_FULLWIDTH_ALNUM = {c: c - 0xFEE0 for c in range(0xFF10, 0xFF5B) if chr(c - 0xFEE0).isalnum()}

# 句末标点，后面可跟右引号、右括号
_SENT_END = re.compile(r"[^。！？!?]*(?:[。！？!?]+|$)[”’」』）)]*")


def normalize(text: str) -> str:
    """规范化一段文字：NFC、全角字母数字转半角、去掉中文两侧多余空白、行内空白合并。不改中文标点。"""
    text = unicodedata.normalize("NFC", text).translate(_FULLWIDTH_ALNUM)
    text = text.replace("　", " ").replace("\xa0", " ")
    text = _SPACE_NEAR_CJK.sub("", text)
    text = _MULTI_SPACE.sub(" ", text)
    return text.strip()


# 半角标点 → 全角：只在中文语境里换。录入时混进来的半角逗号、冒号、分号、括号在跨期对比里会显示成改动，
# 其实只是排版。数字和英文之间的不动（1,000、9:30、GDP,CPI、f(x)）；句点不动（小数点、缩写）。
_HAN = r"㐀-䶿一-鿿"
_ZH_BEFORE = rf"[{_HAN}，。；：、！？）》」』】”’%％]"      # 中文或中文收尾标点（百分号后面跟半角逗号也很常见）
_ZH_AFTER = rf"[{_HAN}（《「『【“‘]"
_TO_FULL = {",": "，", ";": "；", ":": "：", "?": "？", "!": "！"}
_HALF_PUNCT = re.compile(rf"(?<={_ZH_BEFORE})([,;:?!])|([,;:?!])(?={_ZH_AFTER})")
_HALF_PAREN = re.compile(r"\(([^()（）]*)\)")
_HAS_HAN = re.compile(rf"[{_HAN}]")


def unify_punct(text: str) -> str:
    """把中文语境里的半角 , ; : ? ! ( ) 换成全角，一对一替换，不改变字数。

    逗号等：前一个字是中文（或中文收尾标点、百分号），或后一个字是中文（或中文起头标点）。两侧都是数字字母的不动。
    括号：成对处理，括号里有中文，或紧挨着括号外侧是中文 → 两个都换；纯英文数字语境里的括号不动。
    """
    def paren(m: re.Match) -> str:
        before = m.string[m.start() - 1] if m.start() else ""
        after = m.string[m.end()] if m.end() < len(m.string) else ""
        if _HAS_HAN.search(m.group(1)) or re.match(_ZH_BEFORE, before) or re.match(rf"[{_HAN}，。；：、！？》]", after):
            return f"（{m.group(1)}）"
        return m.group(0)

    text = _HALF_PAREN.sub(paren, text)
    return _HALF_PUNCT.sub(lambda m: _TO_FULL[m.group(1) or m.group(2)], text)


def split_sentences(paragraph: str) -> list[tuple[int, int]]:
    """把一段（已规范化的）文字切成句子，返回每句在段内的 [start, end) 偏移。

    以 。！？ 断句，句末的右引号、右括号归入本句。分号不断开：
    “一是……；二是……”这类长句在跨期对比时作为一个整体更稳定。
    """
    spans = []
    for m in _SENT_END.finditer(paragraph):
        s, e = m.span()
        while s < e and paragraph[s].isspace():
            s += 1
        if e > s and any(ch.isalnum() for ch in paragraph[s:e]):
            spans.append((s, e))
    return spans


def norm_hash(sentence: str) -> str:
    """跨期判断“同一句话”用的 md5（v2，processing/numbers.py）：先修复数字，数字按规范写法保留
    （小数点、负号、区间符、百分号都在，千分位逗号去掉），其余标点和空白去掉。
    1.2 与 12、-120 与 120、1-9月 与 19月 不再相同；1 2. 1% 与 12.1%、8,000 与 8000 仍然相同。
    存量数据用 python -m processing.slots --rehash 回填。"""
    return norm_hash_v2(sentence)


@lru_cache(maxsize=1)
def _jieba():
    import jieba
    jieba.setLogLevel(60)
    if DICT_PATH.exists():
        jieba.load_userdict(str(DICT_PATH))
    return jieba


def tokenize(text: str) -> str:
    """jieba 分词（加载政策术语词典），空格分隔，去掉标点和空白。"""
    toks = []
    for t in _jieba().cut(text):
        t = t.strip()
        if t and not all(unicodedata.category(ch).startswith(("P", "Z", "S")) for ch in t):
            toks.append(t)
    return " ".join(toks)
