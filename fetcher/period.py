"""从标题解析所属期间。抓取、入库登记和解析共用，不依赖数据库和解析环境。"""

from __future__ import annotations

import re
from datetime import date

_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def cn_to_int(s: str) -> int:
    """一 → 1，十二 → 12，二十三 → 23（够用到九十九）。"""
    if s.isdigit():
        return int(s)
    if "十" in s:
        tens, _, ones = s.partition("十")
        return (_CN_DIGITS.get(tens, 1) if tens else 1) * 10 + (_CN_DIGITS.get(ones, 0) if ones else 0)
    return _CN_DIGITS.get(s, 0)


def period_from_title(title: str, pattern: str | None) -> dict:
    if not pattern:
        return {}
    m = re.search(pattern, title)
    if not m:
        return {}
    g = m.groupdict()
    year = int(g["year"])
    if g.get("quarter"):
        q = cn_to_int(g["quarter"])
        start = date(year, 3 * q - 2, 1)
        end = date(year + (q == 4), (3 * q) % 12 + 1, 1)
        return {"period_label": f"{year}Q{q}", "period_start": start,
                "period_end": date.fromordinal(end.toordinal() - 1)}
    if g.get("month"):
        mth = int(g["month"])
        nxt = date(year + (mth == 12), mth % 12 + 1, 1)
        return {"period_label": f"{year}M{mth:02d}", "period_start": date(year, mth, 1),
                "period_end": date.fromordinal(nxt.toordinal() - 1)}
    return {"period_label": str(year), "period_start": date(year, 1, 1), "period_end": date(year, 12, 31)}


def title_period(title: str | None, raw_config: dict) -> str | None:
    """来源配置 [document] title_pattern → 期次标签（2026Q3 / 2026M10），解析不出返回 None。登记和报错用。"""
    try:
        return period_from_title(title or "", raw_config.get("document", {}).get("title_pattern")).get("period_label")
    except (ValueError, KeyError):
        return None
