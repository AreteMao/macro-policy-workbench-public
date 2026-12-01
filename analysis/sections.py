"""章节路径：目录节点、轮换内容（专栏、行业分析）、所在层、海外章节。rag 和 analysis 共用，不依赖 rag。

轮换内容：专栏，以及“行业分析”下每期换题目的小节。同名小节（去编号）连续 ROTATE_RUN 期以上都有的不算轮换
（“行业分析 > 房地产行业”2016Q1–2023Q3 每期都有，是正文；2023Q4 没了要看得到）。哪些小节算，由 Corpus.lasting(期次) 给出，
各函数用参数 keep 传进来。
"""

from __future__ import annotations

import re

ROTATE_RUN = 4
ABROAD = re.compile(r"世界经济|国际经济金融形势|世界及亚洲经济金融形势")
_NO = re.compile(r"^\s*(?:第[一二三四五六七八九十]+部分|[（(][一二三四五六七八九十\d]+[）)]|[一二三四五六七八九十]+、|\d+\s*[.．、]\s*)")
_PUNCT = re.compile(r"[\s，。；：、！？,;:!?“”‘’\"'（）()《》〈〉【】\[\]—…·]")


def segs(hp: str | None) -> list[str]:
    return hp.split(" > ") if hp else []


def title(seg: str) -> str:
    """小节标题归一：去编号、标点、“行业分析”的“分析”。"""
    t = _PUNCT.sub("", _NO.sub("", seg))
    return t[:-2] if t.endswith("行业分析") and t != "行业分析" else t


def rotating_at(hp: str | None, keep: frozenset[str] = frozenset()) -> int | None:
    """轮换内容在章节路径里从第几段开始；不是轮换内容返回 None。keep：算正文的行业分析小节名（归一后）。"""
    s = segs(hp)
    for i, seg in enumerate(s):
        if "专栏" in seg:
            return i
        if "行业分析" in seg:
            last = s[i + 1] if len(s) > i + 1 else seg
            if title(last) in keep:
                continue
            return i
    return None


def rotating_unit(hp: str | None, keep: frozenset[str] = frozenset()) -> str | None:
    i = rotating_at(hp, keep)
    return None if i is None else " > ".join(segs(hp)[:i + 1])


def node_of(hp: str | None, keep: frozenset[str] = frozenset()) -> str:
    """第一层节点：部分 > 一级小节（轮换内容归到它所在的节点）。"""
    s = segs(hp)
    i = rotating_at(hp, keep)
    if i is not None:
        s = s[:i]
    return " > ".join(s[:2]) or "正文"


def layer_of(hp: str | None) -> str:
    """政策表述（内容摘要、“下一阶段”）/ 已做事项（第二部分货币政策操作）/ 形势数据（其余）。"""
    t = hp or ""
    if t.startswith("内容摘要") or "下一阶段" in t or "主要政策思路" in t:
        return "政策表述"
    return "已做事项" if t.startswith("第二部分") else "形势数据"


def abroad(hp: str | None) -> bool:
    return bool(ABROAD.search(hp or ""))
