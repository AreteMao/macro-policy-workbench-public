"""句子的时间变量与数据变量（slots_v3）：每句话抽一次，写入 sentence_profile / sentence_time / sentence_value。

每一句都有一个时间变量（sentence_profile.ref_*）：
  句子里写了时间就用写的；没写年份的月份、季度先沿用本句前面的年份，再沿用同一段落（block）前文的年份（carried）；
  上季度、上半年、今年以来这类相对说法按报告期换算（relative）；句子里没有时间就继承报告期（document）。
数据变量可以为空（定性句，n_values = 0）；没被认领的数字记在 unparsed 里，用来区分“没有数字”和“有数字但没抽出来”。

数字（processing/numbers.py 先修复写法）：
  literal 原样（修复后）存一份；value / value_hi 由 literal 精确转换（Decimal，不经过 float），区间取下界 / 上界；
  “-”分三种：负号（为-1.7%）、区间（1-9月、2%-3%）、期限区间（1-3年品种）；
  方向词（增长 / 下降 / 多增 / 少增 / 多减 / 少减 / 高 / 低）记在 direction，不并进数值的正负号；
  方向词成对处理，同一个量换了方向种类不变（否则方向反转对不上）：
    金额紧跟在变化词后面（增加、减少、上升、下降、增长、回落……）算流量，比较方式是同比、比上年（同期）的算多增少增；
    多增、少增、多减、少减、多降、少降都算多增少增（多减、多降向下，少减、少降向上）；“分别多增A和B”的 B 跟着 A。
  slots_v1：只有“增加”算流量，“减少”落到水平值（委托贷款“减少788亿元 → 增加222亿元”漏判）；
  slots_v2：增加、减少成对，多减、少减；slots_v3：上升、下降等变化词，同比的金额差，多降、少降，括号里的顿号不再截断指标名。
  期限（1年期 LPR、7天期逆回购）记为 unit_kind = tenor，不算数据变量，原样留在模板里——1 年期和 5 年期是两个指标；
  代码和序号（M2、DR007、G20、第3号、书名号里的年份）不算数值。
时间：每个表述换算成日历区间（t_start / t_end，闭区间），role 区分所述时间 ref、比较基期 base（比上年末、上年同期）、
  起点 since（X以来、X以后）、时点 point（末、截至）；下一阶段、近期、近年来这类模糊时间 t_start 为空，记 vague。
模板：时间换成 ⟨T⟩，数值换成 ⟨N⟩；单位、方向词、期限、代码原样保留，去掉标点和空白。

这是派生数据：只依赖 sentence.text 和 document 的报告期（period_start / period_end / published_at），
按抽取器版本存放，重跑不需要重新解析 PDF。本地运行，不调外部接口。

QA 门禁：每个当前版本的 sentence 行数必须等于 sentence_profile 行数，不等就退出码 1。
另外打印 unparsed 非空的句子数和前 50 例、修复过的数值个数（按年代）。

用法：
  .venv/bin/python -m processing.slots                  # 增量：给还没有画像的当前版本抽取（流水线跑这个）
  .venv/bin/python -m processing.slots --recompute      # 删掉当前抽取器的结果全部重抽（只调试用；改了抽取规则要递增 EXTRACTOR，流水线会重排画像、对比、信号）
  .venv/bin/python -m processing.slots --rehash         # 全部 sentence.norm_hash 用 v2 重算，并报告 v1 相同、v2 不同的句对
  .venv/bin/python -m processing.slots --report         # 只打印统计和门禁结果
  .venv/bin/python -m processing.slots --show "上半年社会融资规模增量为18.1万亿元。" --period 2024Q2   # 调试一句话
"""

from __future__ import annotations

import argparse
import calendar
import hashlib
import os
import re
import sys
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from functools import lru_cache

from .numbers import NUM_CORE, Repaired, canonical, norm_hash_v1, norm_hash_v2, repair

EXTRACTOR = "slots_v3"
TOK_T, TOK_N = "⟨T⟩", "⟨N⟩"
SLOT_T, SLOT_N = "\ue001", "\ue000"         # 算相似度、分词时 ⟨T⟩ ⟨N⟩ 各换成一个私用区字符：一个时间 / 数值只算一个字


def compact(s: str) -> str:
    return s.replace(TOK_T, SLOT_T).replace(TOK_N, SLOT_N)


# ---------------------------------------------------------------------------
# 报告期与日历
# ---------------------------------------------------------------------------

def _mi(d: date) -> int:
    """日期 → 月序号（年 × 12 + 月 − 1）。"""
    return d.year * 12 + d.month - 1


def _first(k: int) -> date:
    return date(k // 12, k % 12 + 1, 1)


def _last(k: int) -> date:
    y, m = k // 12, k % 12 + 1
    return date(y, m, calendar.monthrange(y, m)[1])


month_index = _mi


def _shift_year(d: date, n: int) -> date:
    y = d.year + n
    return date(y, d.month, min(d.day, calendar.monthrange(y, d.month)[1]))


@dataclass(frozen=True)
class Period:
    """报告期：document.period_start / period_end；published 是发布日期（北京时间），可以为空。"""
    start: date
    end: date
    published: date | None = None

    @classmethod
    def parse(cls, label: str, published: date | None = None) -> "Period":
        """2016Q2 / 2016H1 / 2016M03 / 2016 → 日历区间（测试和 --show 用；入库时直接读 document 的期间）。"""
        y = int(label[:4])
        rest = label[4:]
        if rest.startswith("Q"):
            q = int(rest[1])
            a, b = y * 12 + 3 * (q - 1), y * 12 + 3 * q - 1
        elif rest.startswith("H"):
            h = int(rest[1])
            a, b = y * 12 + 6 * (h - 1), y * 12 + 6 * h - 1
        elif rest.startswith("M"):
            a = b = y * 12 + int(rest[1:]) - 1
        else:
            a, b = y * 12, y * 12 + 11
        return cls(_first(a), _last(b), published)

    @property
    def gran(self) -> str:
        n = _mi(self.end) - _mi(self.start) + 1
        return {1: "month", 3: "quarter", 6: "half", 12: "year"}.get(n, "range")

    @property
    def year(self) -> int:
        return self.end.year

    @property
    def this_year(self) -> int:
        """“今年”：四季度报告、年报通常在次年发布，正文里的“今年”指发布当年。"""
        if self.published and self.published.year > self.end.year and self.end.month == 12:
            return self.published.year
        return self.end.year

    def months(self) -> int:
        return _mi(self.start)


# ---------------------------------------------------------------------------
# 时间
# ---------------------------------------------------------------------------

@dataclass
class Time:
    raw: str
    t_start: date | None
    t_end: date | None
    gran: str                      # day / month / quarter / half / ytd / year / range / since / vague
    role: str = "ref"              # ref 所述时间 / base 比较基期 / since 起点 / point 时点
    basis: str = "explicit"        # explicit / relative / carried / document
    vague: str | None = None       # past / present / future（只有模糊时间才有）
    span: tuple[int, int] = (0, 0)  # 修复后文本上的位置
    char_start: int = 0            # sentence.text 上的位置
    char_end: int = 0


_CNQ = {"一": 1, "二": 2, "三": 3, "四": 4}
_CNN = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
        "十一": 11, "十二": 12}


def _sub_pattern(p: str) -> str:
    return (rf"(?<![\d.])(?P<{p}q1>[1-4])~(?P<{p}q2>[1-4])季度|(?:第|(?<![\d.]))(?P<{p}q>[1-4])季度(?:末|初)?"
            rf"|第?[一二三四]季度(?:末|初)?|前[一二三]季度|前三个季度|上半年|下半年|全年|年初|年末|年中|年底"
            rf"|前(?P<{p}nm>\d{{1,2}}|十一|十二|[一二三四五六七八九十])个月"
            rf"|(?<![\d.])(?P<{p}m1>\d{{1,2}})(?:[~、和](?P<{p}m2>\d{{1,2}}))?月(?!期)(?:份)?"
            rf"(?:[ \t]*(?P<{p}mpos>末|底|初|上旬|中旬|下旬|(?P<{p}d>\d{{1,2}})"
            rf"(?:日?[ \t]*[~至到][ \t]*(?P<{p}d2>\d{{1,2}}))?[ \t]*日))?")


_RY = r"上一年|上年|去年|前年|今年|本年|当年|明年|次年"
_TIME = re.compile(
    r"(?P<yrange>(?<!\d)(?P<yr1>(?:19|20)\d{2})~(?P<yr2>(?:19|20)\d{2})年)"
    rf"|(?P<abs>(?:(?<!\d)(?P<y>(?:19|20)\d{{2}})年|(?P<ry>{_RY}))(?P<sub>{_sub_pattern('a')}|初|末|底|同期)?)"
    r"|(?P<rel>上季度末|上一季度末|上季末|上一季度|上季度|本季度末|本季末|本季度|当季|季末|季初|上月末|上月|本月|当月|月末"
    rf"|{_sub_pattern('b')})"
    r"|(?P<bday>(?<![\d.月])(?P<dd>\d{1,2})日)"
    r"|(?P<vague>近期|当前|目前|现阶段|下一阶段|下阶段|下一步|今后|未来一段时间|未来一个时期|未来|近年来|近年|长期以来"
    r"|此前|前期|过去)")
_FUTURE = {"下一阶段", "下阶段", "下一步", "今后", "未来一段时间", "未来一个时期", "未来"}
_PAST = {"近年来", "近年", "长期以来", "此前", "前期", "过去"}
_BASE_LEFT = re.compile(r"(?:比|较|与|同|相比|对比|低于|高于|超过)\s*$")
_SINCE_RIGHT = ("以来", "以后", "起")
_POINT_LEFT = ("截至", "截止", "到")


def _span_dates(y: int, sub: str, g) -> tuple[date, date, str]:
    """把“季度 / 半年 / 月 / 年初年末”落到 y 年。g(name) 取月、日等分组。"""
    if g("m1"):
        a, b = int(g("m1")), int(g("m2") or g("m1"))
        if not (1 <= a <= 12 and 1 <= b <= 12):
            return None, None, "month"
        ka, kb = y * 12 + a - 1, y * 12 + b - 1
        if b != a:
            return _first(ka), _last(kb), "range"
        pos = g("mpos") or ""
        if g("d2"):
            lo, hi = int(g("d")), int(g("d2"))
            if 1 <= lo <= hi <= _last(ka).day:
                return date(y, a, lo), date(y, a, hi), "range"
            return None, None, "range"
        if g("d"):
            dd = min(int(g("d")), _last(ka).day)
            return date(y, a, dd), date(y, a, dd), "day"
        if pos in ("末", "底"):
            return _last(ka), _last(ka), "day"
        if pos == "初":
            return _first(ka), _first(ka), "day"
        if pos in ("上旬", "中旬", "下旬"):
            lo = {"上旬": 1, "中旬": 11, "下旬": 21}[pos]
            hi = {"上旬": 10, "中旬": 20, "下旬": _last(ka).day}[pos]
            return date(y, a, lo), date(y, a, hi), "range"
        return _first(ka), _last(ka), "month"
    if g("q1"):
        a, b = int(g("q1")), int(g("q2"))
        return _first(y * 12 + 3 * (a - 1)), _last(y * 12 + 3 * b - 1), "ytd" if a == 1 else "range"
    if g("q"):
        sub = "一二三四"[int(g("q")) - 1] + sub[sub.index("季度"):]
    if g("nm"):
        n = g("nm")
        n = int(n) if n.isdigit() else _CNN.get(n, 0)
        if not 1 <= n <= 12:
            return None, None, "ytd"
        return date(y, 1, 1), _last(y * 12 + n - 1), "ytd"
    if sub == "全年":
        return date(y, 1, 1), date(y, 12, 31), "year"
    if sub == "上半年":
        return date(y, 1, 1), date(y, 6, 30), "half"
    if sub == "下半年":
        return date(y, 7, 1), date(y, 12, 31), "half"
    if sub in ("年初", "初"):
        return date(y, 1, 1), date(y, 1, 1), "day"
    if sub in ("年末", "年底", "末", "底"):
        return date(y, 12, 31), date(y, 12, 31), "day"
    if sub == "年中":
        return date(y, 6, 30), date(y, 6, 30), "day"
    if sub.startswith("前"):
        q = 3 if "三" in sub else _CNQ[sub[1]]
        return date(y, 1, 1), _last(y * 12 + 3 * q - 1), "ytd"
    mq = re.match(r"第?([一二三四])季度(末|初)?", sub)
    if mq:
        q = _CNQ[mq.group(1)]
        a, b = _first(y * 12 + 3 * (q - 1)), _last(y * 12 + 3 * q - 1)
        if mq.group(2) == "末":
            return b, b, "day"
        if mq.group(2) == "初":
            return a, a, "day"
        return a, b, "quarter"
    return date(y, 1, 1), date(y, 12, 31), "year"


def _rollback(y: int, a: date, period: Period) -> int:
    """没写年份的月份、季度：默认报告年；如果晚于报告期末，而且晚于发布日期（没有发布日期时只看报告期末），
    说的是上一年（一季度报告里的“12月末”）。晚于报告期末、早于发布日期的（一季度报告里的“4月”）留在本年。"""
    if a is None or a <= period.end:
        return y
    if period.published and a <= period.published:
        return y
    return y - 1


def _quarter_of(d: date) -> int:
    return (d.month - 1) // 3


def times(clean: str, period: Period, carry: int | None = None) -> tuple[list[Time], int | None]:
    """修复后的句子 → 时间表述列表，以及句末的“承接年份”（给同一段落的下一句用）。"""
    out: list[Time] = []
    last_month: tuple[int, int] | None = None          # 最近一次出现的 (年, 月)，给只写“X日”的用
    books = [b.span() for b in re.finditer(r"《[^《》]*》", clean)]      # 书名号里的年份、季度是标题，不是时间
    for m in _TIME.finditer(clean):
        raw, sp = m.group(), m.span()
        if _in(sp[0], books):
            continue
        if m.group("vague"):
            v = m.group("vague")
            out.append(Time(raw, None, None, "vague", basis="document", span=sp,
                            vague="future" if v in _FUTURE else "past" if v in _PAST else "present"))
            continue
        is_base = bool(_BASE_LEFT.search(clean[max(0, sp[0] - 3):sp[0]]))   # 比较基期（比上年、较2015年末）不往后承接年份
        if m.group("yrange"):
            y1, y2 = int(m.group("yr1")), int(m.group("yr2"))
            out.append(Time(raw, date(y1, 1, 1), date(y2, 12, 31), "range", span=sp))
            carry = carry if is_base else y2
            continue
        if m.group("bday"):
            dd = int(m.group("dd"))
            if last_month and 1 <= dd <= calendar.monthrange(*last_month)[1]:
                d = date(last_month[0], last_month[1], dd)
                out.append(Time(raw, d, d, "day", basis="carried", span=sp))
            else:
                out.append(Time(raw, None, None, "day", basis="document", span=sp))
            continue
        if m.group("abs"):
            sub = m.group("sub") or ""
            if m.group("y"):
                y, basis = int(m.group("y")), "explicit"
            else:
                ry, basis = m.group("ry"), "relative"
                base_y = carry if carry is not None else period.year
                y = {"上一年": base_y - 1, "上年": base_y - 1, "去年": base_y - 1, "前年": base_y - 2,
                     "今年": period.this_year, "本年": period.this_year, "当年": base_y,
                     "明年": period.this_year + 1, "次年": base_y + 1}[ry]
            if sub == "同期":                       # 上年同期：先按报告期粗算，句子的时间定下来以后再改
                a, b, gran = _shift_year(period.start, y - period.year), _shift_year(period.end, y - period.year), \
                    period.gran
            else:
                a, b, gran = _span_dates(y, sub, lambda k: m.group("a" + k)) if sub else (date(y, 1, 1), date(y, 12, 31), "year")
                if not is_base:
                    carry = y
            out.append(Time(raw, a, b, gran, basis=basis, span=sp))
            if m.group("am1") and a is not None:
                last_month = (a.year, a.month)
            continue
        sub = m.group("rel")
        q0 = _quarter_of(period.end)
        pq = period.end.year * 4 + q0
        if sub in ("上季度", "上一季度", "上季度末", "上一季度末", "上季末"):
            k = pq - 1
            a, b = _first((k // 4) * 12 + (k % 4) * 3), _last((k // 4) * 12 + (k % 4) * 3 + 2)
            a, b, gran = (b, b, "day") if sub.endswith("末") else (a, b, "quarter")
            basis = "relative"
        elif sub in ("本季度", "当季", "本季度末", "本季末", "季末", "季初"):
            a, b = _first(period.end.year * 12 + q0 * 3), _last(period.end.year * 12 + q0 * 3 + 2)
            a, b, gran = (b, b, "day") if sub.endswith("末") else (a, a, "day") if sub.endswith("初") else (a, b, "quarter")
            basis = "relative"
        elif sub in ("上月", "上月末"):
            k = _mi(period.end) - 1
            a, b, gran = (_last(k), _last(k), "day") if sub.endswith("末") else (_first(k), _last(k), "month")
            basis = "relative"
        elif sub in ("本月", "当月", "月末"):
            k = _mi(period.end)
            a, b, gran = (_last(k), _last(k), "day") if sub.endswith("末") else (_first(k), _last(k), "month")
            basis = "relative"
        else:
            g = lambda k: m.group("b" + k)                       # noqa: E731
            if carry is not None:
                y, basis = carry, "carried"
            else:
                y, basis = period.year, "relative"
                probe = _span_dates(y, sub, g)[0]
                monthish = bool(g("m1")) or "季度" in sub
                if monthish:
                    y = _rollback(y, probe, period)
            a, b, gran = _span_dates(y, sub, g)
            if g("m1") and a is not None:
                last_month = (a.year, a.month)
        out.append(Time(raw, a, b, gran, basis=basis, span=sp))
    _roles(clean, out)
    _merge_ranges(clean, out)
    for x in out:
        if x.role == "since" and x.t_start is not None:
            x.t_end = max(period.end, x.t_start)
            x.gran = "ytd" if (x.t_start.month, x.t_start.day) == (1, 1) and x.t_start.year == period.year else "since"
    ref = next((x for x in out if x.role != "base" and x.t_start is not None and not x.raw.endswith("同期")), None)
    for x in out:
        if x.raw.endswith("同期"):            # 上年同期：句子所述时间往前推一年，不是报告期往前推
            src_a, src_b, gran = (ref.t_start, ref.t_end, ref.gran) if ref else (period.start, period.end, period.gran)
            head = x.raw[:-2]
            if re.fullmatch(r"(?:19|20)\d{2}年", head):
                n = int(head[:4]) - src_b.year
            else:
                n = {"前年": -2, "今年": 0, "本年": 0, "当年": 0}.get(head, -1)
            x.t_start, x.t_end, x.gran = _shift_year(src_a, n), _shift_year(src_b, n), gran
            if src_b == _last(_mi(src_b)):
                x.t_end = _last(_mi(x.t_end))
    return out, carry


def _roles(t: str, ts: list[Time]) -> None:
    for x in ts:
        if x.t_start is None and x.gran == "vague":
            continue
        left, right = t[max(0, x.span[0] - 3):x.span[0]], t[x.span[1]:x.span[1] + 3]
        if _BASE_LEFT.search(left) or x.raw.endswith("同期"):
            x.role = "base"
        elif right.startswith(_SINCE_RIGHT):
            x.role = "since"
        elif left.endswith(_POINT_LEFT) or x.raw.endswith(("末", "底", "初")) or x.gran == "day":
            x.role = "point"


def _merge_ranges(t: str, ts: list[Time]) -> None:
    """“2021年末至2022年6月末”“3月~5月”：两个时间用“至 / ~”连起来 → 一个区间。"""
    k = 0
    while k + 1 < len(ts):
        a, b = ts[k], ts[k + 1]
        gap = t[a.span[1]:b.span[0]]
        if (a.t_start is not None and b.t_start is not None and a.role != "base" and b.role != "base"
                and re.fullmatch(r"\s*(?:以来)?\s*[~至到]\s*", gap)):
            basis = "explicit" if "explicit" in (a.basis, b.basis) else a.basis
            ts[k] = Time(t[a.span[0]:b.span[1]], a.t_start, b.t_end, "range", role="ref", basis=basis,
                         span=(a.span[0], b.span[1]))
            del ts[k + 1]
        else:
            k += 1


# ---------------------------------------------------------------------------
# 数值
# ---------------------------------------------------------------------------

@dataclass
class Value:
    literal: str                   # 修复后的原样写法：-1.7、12.1、2~3
    value: Decimal | None          # 带符号数值；区间取下界
    value_hi: Decimal | None       # 区间上界；单值时等于 value
    scale: str = ""                # 万亿 / 亿 / 万
    unit: str = ""                 # 原文单位（含量级）：万亿元、个百分点、%
    unit_kind: str = "none"        # pct / pp / bp / amount_cny / amount_usd / amount_fx / multiple / count / index_pt
                                   # / area / weight / energy / volume / tenor / duration / none
    value_std: Decimal | None = None   # 换成基本单位：金额 → 元；基点 → 个百分点；‰ → %
    direction: int = 0             # 方向词：+1 / -1 / 0
    kind: str = "level"            # stock / flow / flow_diff / growth / delta / level / share / tenor / duration
    basis: str | None = None       # 同比 / 环比 / 比年初 / 比上年末 …
    base_time: int | None = None   # 对应的 sentence_time.idx（role = base）
    bound: str = "eq"              # eq / approx / ge / le / near
    modality: str = "actual"       # actual / forecast
    metric: str = ""               # 指标上下文
    tenor: str | None = None       # 所属期限：1年期、7天期
    repaired: bool = False
    span: tuple[int, int] = (0, 0)          # 修复后文本上数字本身的位置（不含单位）
    unit_end: int = 0                       # 修复后文本上单位的结束位置
    char_start: int = 0
    char_end: int = 0


_SCALE = {"万亿": Decimal(10) ** 12, "千亿": Decimal(10) ** 11, "百亿": Decimal(10) ** 10, "亿": Decimal(10) ** 8,
          "千万": Decimal(10) ** 7, "百万": Decimal(10) ** 6, "万": Decimal(10) ** 4, "千": Decimal(10) ** 3}
_UNIT_KIND = {
    "个百分点": "pp", "百分点": "pp", "个基点": "bp", "基点": "bp", "bps": "bp", "bp": "bp", "BP": "bp",
    "%": "pct", "‰": "pct", "倍": "multiple",
    "元人民币": "amount_cny", "元": "amount_cny", "人民币": "amount_cny", "美元": "amount_usd",
    "欧元": "amount_fx", "日元": "amount_fx", "英镑": "amount_fx", "港元": "amount_fx", "港币": "amount_fx",
    "澳元": "amount_fx", "加元": "amount_fx", "韩元": "amount_fx", "卢布": "amount_fx", "特别提款权": "amount_fx",
    "点": "index_pt", "平方米": "area", "平方公里": "area", "亩": "area", "吨": "weight", "盎司": "weight",
    "公斤": "weight", "千瓦时": "energy", "桶": "volume", "立方米": "volume",
    "个月": "duration", "个季度": "duration", "个交易日": "duration", "个工作日": "duration", "小时": "duration",
    "天": "duration", "周": "duration", "年": "duration", "月": "duration", "日": "duration",
}
_COUNT_UNITS = ("家", "笔", "户", "起", "次", "项", "只", "人", "条", "个", "期", "份", "张", "批", "名", "位", "所", "支",
                "单", "宗", "件", "架", "辆", "台", "套", "座", "场", "轮", "种", "类", "款", "省", "国", "例", "倍")
for _u in _COUNT_UNITS:
    _UNIT_KIND.setdefault(_u, "count")
_UNIT_RX = re.compile(r"[ \t]*(?P<more>余|多)?(?P<scale>万亿|千亿|百亿|千万|百万|亿|万|千)?(?P<more2>余|多)?(?P<unit>"
                      + "|".join(map(re.escape, sorted(_UNIT_KIND, key=len, reverse=True))) + ")?")
_VALUE = re.compile(rf"(?P<sign>-)?(?P<num>{NUM_CORE})(?P<pct>[%‰])?(?:~(?P<sign2>-)?(?P<num2>{NUM_CORE}))?")
_CN_VALUE = re.compile(r"(?<![一二两三四五六七八九十])(?P<cn>[一二两三四五六七八九十半])(?=个百分点|个基点|倍)")
_CN_VAL = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
           "半": Decimal("0.5")}
_DIR_UP = re.compile(r"少减少|少减|少下降|少降|增长|上升|上涨|上行|提高|增加|多增|扩大|加快|回升|反弹|攀升|走高|走强|升值|升至|上调|上浮|高出|高于|"
                     r"净投放|净买入|净流入|顺差|高|多")
_DIR_DN = re.compile(r"多减少|多减|多下降|多降|负增长|下降|下跌|下行|回落|下滑|走低|走弱|减少|少增|降低|放缓|收窄|缩小|贬值|降至|下调|下浮|低于|"
                     r"净回笼|净卖出|净流出|逆差|低|少")
DIRECTION_WORDS = tuple(_DIR_UP.pattern.split("|") + _DIR_DN.pattern.split("|"))
UNIT_WORDS = tuple(_UNIT_KIND) + tuple(_SCALE)
_KIND_STOCK = re.compile(r"余额|存量|规模|总额|累计|总量|外汇储备|持有|托管量")
_KIND_FLOW = re.compile(r"新增|增加|减少|增量|投放|发行|成交|净|融资额|多增|少增|多减|少减|多降|少降|回笼|发放|买入|卖出|顺差|逆差|流入|流出")
_FLOW_DIFF = re.compile(r"多增|少增|多减|少减|多降|少降|多下降|少下降")
# 紧挨在金额前面的变化词：这个数是变化量（流量），不是余额、水平；“降至、增至”是变到多少，不算
_CHANGE_RIGHT = re.compile(r"(?:增加|减少|上升|下降|增长|回落|提高|降低|多|少)(?:了)?(?:约|近|超过|逾)?$")
# 同比的变化量：“同比减少120亿元”“比上年同期增加”“比上年少3.44万亿元”；“比上年12月增加27个”不算
_YOY_RIGHT = re.compile(r"(?:同比|(?:比|较)(?:上年|去年)(?:同期)?)(?:分别)?(?:增加|减少|上升|下降|增长|回落|提高|降低|多|少)(?:了)?(?:约|近|超过|逾)?$")
_KIND_SHARE = re.compile(r"占比|比重|份额|占|比例")
_BASIS = re.compile(r"同比|环比|(?:比|较)(?:年初|上年末|去年末|上季末|上季度末|上月末|上年同期|去年同期|上季度|上月|上年|去年)")
_TENOR_RIGHT = re.compile(r"^[ \t]*(?:以上|以下|以内)?[ \t]*(?:期|品种|国债|逆回购|回购|MLF|LPR|SHIBOR|Shibor|贷款市场报价利率|定期)")
_CLAUSE = re.compile(r"[，,；;。：:、（）()]")
# 指标上下文：数值左边、同一子句里的文字（括号不断句，括号里的内容去掉），
# 再去掉任意位置的“同比 / 环比 / 分别”、开头的“其中 / 此外”、结尾的方向词和虚词（只去首尾，不动词中间的字：达成、多家）
_METRIC_CLAUSE = re.compile(r"[，,；;。：:、]")
_PARENS = re.compile(r"（[^（）]*）|\([^()]*\)")
_METRIC_ANYWHERE = re.compile(r"同比|环比|分别")
_METRIC_HEAD = re.compile(r"^(?:其中|此外|同时|另外|而|但|并)+")
_METRIC_TAIL = re.compile("(?:" + "|".join(sorted(set(
    [w for w in _DIR_UP.pattern.split("|") + _DIR_DN.pattern.split("|") if w not in ("顺差", "逆差")]   # 贸易顺差是名字，不是方向
    + ["(?<!占)比", "较", "相比", "为", "是", "达到", "达", "约", "大约", "近", "贴近", "接近", "超过", "逾", "至", "以",
       "了", "的", "和", "与", "及", "将", "已", "仍", "继续", "左右", "折合", "累计达", "收于", "收报", "报收"]), key=len, reverse=True)) + ")+$")
_BIG_CLAUSE = re.compile(r"[，,；;。：:]")


def _dec(s: str | None, sign: str | None) -> Decimal | None:
    if s is None:
        return None
    v = Decimal(s.replace(",", ""))
    return -v if sign else v


def _in(k: int, spans) -> bool:
    return any(a <= k < b for a, b in spans)


def _code_spans(t: str) -> list[tuple[int, int]]:
    """不算数值的数字所在区间：书名号、方括号、六角括号里的（标题、脚注、文号年份），文号（〔2025〕8号、10号），
    句首的序号（1. / （1） / 1、），指数名称里的数字（日经225指数）。"""
    out = [m.span() for m in re.finditer(r"《[^《》]*》|\[[^\[\]]*\]|【[^【】]*】|〔[^〔〕]*〕|„[^„‟]*‟|(?<![\d.])\d+号|"
                                         r"(?<=[\u4e00-\u9fffA-Za-z])\d+(?=指数)", t)]
    m = re.match(r"^\s*(?:[（(]\d{1,2}[）)]|\d{1,2}(?:[、．]|\.(?!\d)))", t)
    if m:
        out.append(m.span())
    return out


def values(t: str, ts: list[Time], rep: Repaired | None = None) -> tuple[list[Value], list[tuple[int, int]]]:
    """修复后的句子 → 数值列表（含期限），以及“代码、序号”所在的区间（不算数值也不算漏抽）。"""
    time_spans = [x.span for x in ts if x.gran != "vague"]
    codes = _code_spans(t)
    out: list[Value] = []
    cands = [(m, False) for m in _VALUE.finditer(t)] + [(m, True) for m in _CN_VALUE.finditer(t)]
    cands.sort(key=lambda c: c[0].start())
    for m, cn in cands:
        s, e = m.span()
        if _in(s, time_spans) or _in(s, codes):
            continue
        prev = t[s - 1] if s else ""
        if not cn and prev.isascii() and prev.isalpha():
            codes.append((s, e))                                # M2、DR007、G20：代码
            continue
        if not cn and prev == "第":
            codes.append((s, e))                                # 第3号、第2批：序号
            continue
        u = _UNIT_RX.match(t, e)
        scale, unit = u.group("scale") or "", u.group("unit") or ""
        more = u.group("more") or u.group("more2")
        ue = u.end() if (scale or unit) else e
        if not cn and not unit and ue < len(t) and t[ue].isascii() and t[ue].isalpha():
            codes.append((s, e))                                # 3M、10Y：代码
            continue
        if cn:
            lit = m.group("cn")
            v = Decimal(_CN_VAL[lit])
            hi = v
            pct = ""
        else:
            lit = canonical(m.group()).replace("%", "").replace("‰", "")
            v, hi = _dec(m.group("num"), m.group("sign")), _dec(m.group("num2"), m.group("sign2"))
            pct = m.group("pct") or ""
        if pct and not unit:
            unit = pct
        right = t[ue:ue + 10]
        uk = _UNIT_KIND.get(unit, "amount_cny" if scale and not unit else "none")
        if unit in ("年", "月", "日") and v is not None and abs(v) >= 1900:
            continue                                            # 漏网的年份写法：交给 unparsed
        if unit in ("天", "年", "个月", "周", "月", "日"):
            is_tenor = bool(right.startswith(("期", "以上", "以下", "品种", "国债", "逆回购", "和隔夜"))
                            or re.match(r"[ \t]*[、和至~]\s*\d+(?:~\d+)?(?:天|年|个月)", right)
                            or _TENOR_RIGHT.match(right) or "期限" in t[max(0, s - 6):s])
            if unit in ("月", "日") and not is_tenor:
                continue                                        # 日期写法，交给时间（没认出的进 unparsed）
            uk = "tenor" if is_tenor else "duration"
        if more and (scale or unit):
            bound_more = "ge"
        else:
            bound_more = None
        std = None
        if v is not None:
            mult = _SCALE.get(scale, Decimal(1))
            if uk == "bp":
                std = v / 100
            elif unit == "‰":
                std = v / 10
            elif uk in ("pct", "pp", "multiple", "index_pt", "tenor", "duration", "none"):
                std = v
            else:
                std = v * mult
        q = Value(lit, v, hi if hi is not None else v, scale, scale + unit, uk, std, span=(s, e), unit_end=ue)
        if bound_more:
            q.bound = bound_more
        if rep is not None and any(k in rep.merged for k in range(s, e)):
            q.repaired = True
        out.append(q)
    _annotate(t, ts, out)
    _propagate(t, out)
    _inherit_metrics(t, out, [x.span for x in ts])
    return out, codes


def _annotate(t: str, ts: list[Time], qs: list[Value]) -> None:
    """方向、种类、比较方式、近似、预计、指标上下文、所属期限、比较基期。"""
    clause_starts = [k.end() for k in _CLAUSE.finditer(t)]
    time_spans = [x.span for x in ts]
    for n, q in enumerate(qs):
        s, ue = q.span[0], q.unit_end
        cl = max([k for k in clause_starts if k <= s] + [0])
        prev_val = next((x for x in reversed(qs[:n]) if x.unit_kind != "tenor"), None)
        lo = max(cl, prev_val.unit_end) if prev_val and prev_val.unit_end > cl else cl
        left = t[lo:s]
        lt = left.rstrip()
        after = t[ue:ue + 3]
        if q.bound == "eq":
            if re.search(r"(约|大约|左右)$", lt) or after.startswith("左右"):
                q.bound = "approx"
            elif re.search(r"(超过|逾|以上|不低于|突破)$", lt) or after.startswith("以上"):
                q.bound = "ge"
            elif re.search(r"(不到|不足|以下|不超过)$", lt) or after.startswith(("以下", "以内")):
                q.bound = "le"
            elif re.search(r"(?<![贴接最附临邻])近$", lt):
                q.bound = "near"
        if q.unit_kind == "tenor":
            q.kind = "tenor"
            continue
        hits = [(h.end(), -1) for h in _DIR_DN.finditer(left)] + [(h.end(), 1) for h in _DIR_UP.finditer(left)]
        if hits:
            q.direction = max(hits)[1]
        b = list(_BASIS.finditer(t, cl, s))
        q.basis = b[-1].group() if b else None
        bt = [k for k, x in enumerate(ts) if x.role == "base" and cl <= x.span[0] < s]
        q.base_time = bt[-1] if bt else None
        uk = q.unit_kind
        clause_left = t[cl:s]
        if uk in ("pp", "bp"):
            q.kind = "delta"
        elif _FLOW_DIFF.search(left):
            q.kind = "flow_diff"
        elif uk == "pct" and _KIND_SHARE.search(left):
            q.kind = "share"
        elif uk == "pct" and (q.direction != 0 or re.search(r"增速|增幅|涨幅|跌幅", left)) \
                and not re.search(r"(为|收于|报|是|至)$", lt):
            q.kind = "growth"
        elif uk == "index_pt" and q.direction != 0 and not re.search(r"(为|收于|报|是|至)$", lt):
            q.kind = "delta"
        elif uk.startswith("amount") or uk in ("count", "area", "weight", "energy", "volume"):
            if _CHANGE_RIGHT.search(lt):                  # 比上年同期减少120亿元 = 同比少120亿元
                q.kind = "flow_diff" if _YOY_RIGHT.search(lt) else "flow"
            else:
                q.kind = ("flow" if _KIND_FLOW.search(clause_left) else "stock" if _KIND_STOCK.search(clause_left)
                          else "level")
        elif uk == "duration":
            q.kind = "duration"
        if re.search(r"预计|预期|预测|目标|力争|计划", t[:s]):
            q.modality = "forecast"
        tn = [x for x in qs[:n] if x.unit_kind == "tenor" and x.span[0] >= cl]
        if tn:
            x = tn[-1]
            q.tenor = t[x.span[0]:x.unit_end] + ("期" if t[x.unit_end:x.unit_end + 1] == "期" else "")
        parens = [p.span() for p in _PARENS.finditer(t)]
        mcl = max([k.end() for k in _METRIC_CLAUSE.finditer(t, 0, s) if not _in(k.start(), parens)] + [0])   # 括号里的顿号不断句
        mlo = max(mcl, prev_val.unit_end) if prev_val and prev_val.unit_end > mcl else mcl
        drop = time_spans + parens
        mt = "".join(ch for k, ch in enumerate(t[mlo:s], mlo) if not _in(k, drop)
                     and not unicodedata.category(ch).startswith(("P", "Z")))
        mt = _METRIC_HEAD.sub("", _METRIC_ANYWHERE.sub("", mt))
        q.metric = _METRIC_TAIL.sub("", mt).strip()
    _respectively(t, qs)


def _respectively(t: str, qs: list[Value]) -> None:
    """“1~3年、3~5年品种占比分别上升9.1个和2.6个百分点”：“分别”前面列了几个期限、后面正好跟几个数值 → 依次对应。"""
    for m in re.finditer("分别", t):
        lo = max([k.end() for k in _BIG_CLAUSE.finditer(t, 0, m.start())] + [0])
        hi = min([k.start() for k in _BIG_CLAUSE.finditer(t, m.end())] + [len(t)])
        ten = [q for q in qs if q.unit_kind == "tenor" and lo <= q.span[0] < m.start()]
        val = [q for q in qs if q.unit_kind != "tenor" and m.end() <= q.span[0] < hi]
        if len(ten) >= 2 and len(ten) == len(val):
            for a, b in zip(ten, val):
                b.tenor = t[a.span[0]:a.unit_end] + ("期" if t[a.unit_end:a.unit_end + 1] == "期" else "")


_SHARED_UNIT_GAP = re.compile(r"\s*[和、及与]\s*(?:" + "|".join(sorted(DIRECTION_WORDS, key=len, reverse=True)) + r")?\s*")


def _propagate(t: str, qs: list[Value]) -> None:
    """并列共用单位：“9.1个和2.6个百分点”“7.8和5个百分点”“下降0.56个和上升0.12个百分点”单位从后往前补；
    “分别升值3.1%和2.4%”方向、比较方式从前往后补。"""
    for a, b in zip(qs[::-1][1:], qs[::-1][:-1]):
        gap = t[a.unit_end:b.span[0]]
        if _SHARED_UNIT_GAP.fullmatch(gap) and a.unit in ("", "个") and b.unit and a.unit_kind != "tenor":
            a.unit, a.unit_kind, a.kind = b.unit, b.unit_kind, b.kind
            a.scale = b.scale
            if a.value is not None:
                a.value_std = (a.value / 100 if a.unit_kind == "bp"
                               else a.value * _SCALE.get(a.scale, Decimal(1)) if a.unit_kind.startswith("amount")
                               else a.value)
            if a.direction == 0:
                a.direction = b.direction
    for a, b in zip(qs, qs[1:]):
        gap = t[a.unit_end:b.span[0]]
        if re.fullmatch(r"\s*[和、及与]\s*", gap) and a.unit_kind == b.unit_kind and a.unit_kind != "tenor":
            if b.direction == 0:
                b.direction = a.direction
            b.basis = b.basis or a.basis
            b.kind = a.kind if b.kind in ("level", "delta") or (a.kind == "flow_diff" and b.kind in ("flow", "stock")) else b.kind
            b.metric = b.metric or a.metric
            b.tenor = b.tenor or a.tenor


_SEGMENT = re.compile(r"[；;。]")


# 借主语时，前一分句截到第一个谓语、比较词之前（“票据承兑余额保持稳定，较年初减少25亿元”→ 票据承兑余额）
_SUBJECT_STOP = re.compile(
    r"延续|温和|平稳|稳定(?!基金|性)|稳步|总体(?!水平)|增势|明显|快速|较快|维持|有所|进一步|逐步|逐月|大幅|小幅|显著|趋于|略有|运行|"
    r"同比|环比|较|比(?!重|例|价)|与(?:上年|去年|上月|上季)|持平|相抵|继续|持续|保持|增长|增加|减少|下降|上涨|下跌|上升|回升|回落|反弹|"
    r"提高|降低|扩大|收窄|放缓|加快|走高|走低|冲高|升值|贬值|下行|上行|多增|少增|多减|少减|高于|低于|占|为|达|收于|报|由(?!于)|先[升降]|转[为正负跌涨降升]")


# 只有这些泛称（或为空）才算没有主语；“贷款”“出口”是完整的名字，不借
_GENERIC_METRIC = {"", "增速", "增幅", "涨幅", "降幅", "跌幅", "占比", "比重", "余额", "规模", "总额", "金额", "增量"}


def _borrow_subject(t: str, q: Value, parens: list[tuple[int, int]], times: list[tuple[int, int]]) -> str:
    """数值所在分句没有主语时，往前（同一句，；。之间，最多三个分句）借分句开头的主语；
    只有副词、时间的分句（“第二季度小幅回升”）跳过。借不到返回空串。"""
    s = q.span[0]
    cuts = [k.start() for k in _METRIC_CLAUSE.finditer(t, 0, s) if not _in(k.start(), parens)]
    seg = max([m.end() for m in _SEGMENT.finditer(t, 0, s)] + [0])
    cuts = [k for k in cuts if k >= seg]
    for i in range(len(cuts) - 1, max(len(cuts) - 4, -1), -1):
        start, end = (cuts[i - 1] + 1 if i else seg), cuts[i]
        pc = "".join(ch for k, ch in enumerate(t[start:end], start) if not _in(k, parens + times))
        pc = _METRIC_HEAD.sub("", "".join(ch for ch in pc if not unicodedata.category(ch).startswith(("P", "Z"))))
        stop = [x.start() for x in (_SUBJECT_STOP.search(pc), re.search(r"\d", pc)) if x]
        head = _METRIC_TAIL.sub("", _METRIC_ANYWHERE.sub("", pc[:min(stop)] if stop else pc)).strip()
        if 2 <= len(head) <= 24 and head not in _GENERIC_METRIC:
            return head
    return ""


def _inherit_metrics(t: str, qs: list[Value], times: list[tuple[int, int]] = ()) -> None:
    """指标上下文为空或只有一两个字（增速、占比）时，沿用同一分句（；。之间）里前一个数值的指标：
    “全国一般公共预算收入6.2万亿元，同比增长2.4%”的 2.4% 记“全国一般公共预算收入”；
    “……竣工面积为5.7亿平方米，同比上升12.1%，增速较上半年低7.9个百分点”的 7.9 记“……竣工面积增速”。
    前面没有数值可借时，借前一分句开头的主语：“食品价格由跌转涨，同比上涨0.4%”的 0.4% 记“食品价格”。
    期限和持续时间（连续11个月）不作为来源，也不继承。"""
    prev, prev_seg = None, -1
    for q in qs:
        if q.unit_kind in ("tenor", "duration"):
            continue
        seg = len(_SEGMENT.findall(t, 0, q.span[0]))
        if prev is not None and seg == prev_seg and prev.metric and len(q.metric) <= 2:
            q.metric = prev.metric + q.metric
        elif q.metric in _GENERIC_METRIC:          # 同一句前面没有数值可借：借前面分句的主语
            sub = _borrow_subject(t, q, [p.span() for p in _PARENS.finditer(t)], list(times))
            if sub:
                q.metric = sub if sub.endswith(q.metric) else sub + q.metric
        prev, prev_seg = q, seg


# ---------------------------------------------------------------------------
# 句子画像
# ---------------------------------------------------------------------------

@dataclass
class Profile:
    ref_start: date
    ref_end: date
    ref_gran: str
    ref_basis: str
    template: str
    unparsed: list[str] = field(default_factory=list)
    times: list[Time] = field(default_factory=list)
    values: list[Value] = field(default_factory=list)
    year_out: int | None = None            # 给同一段落下一句承接的年份（不入库）
    clean: str = ""                        # 修复后的文本（不入库）

    @property
    def n_values(self) -> int:
        return sum(q.unit_kind != "tenor" for q in self.values)

    @property
    def data_values(self) -> list[Value]:
        return [q for q in self.values if q.unit_kind != "tenor"]

    @property
    def tmpl_hash(self) -> str:
        return hashlib.md5(self.template.encode("utf-8")).hexdigest()

    @property
    def has_slots(self) -> bool:
        """有数据变量，或句内写了能落到日历上的时间。"""
        return self.n_values > 0 or any(x.basis != "document" and x.gran != "vague" for x in self.times)

    @property
    def explicit_ref(self) -> bool:
        return self.ref_basis != "document"

    def masked(self, text: str) -> str:
        """sentence.text 里的时间换成 ⟨T⟩、数值换成 ⟨N⟩，其余照抄（标点保留）：快评的文字改动在它上面算。"""
        spans = sorted([(x.char_start, x.char_end, TOK_T) for x in self.times if x.gran != "vague"]
                       + [(q.char_start, q.char_end, TOK_N) for q in self.values if q.unit_kind != "tenor"])
        out, i = [], 0
        for a, b, tok in spans:
            if a < i:
                continue
            out.append(text[i:a])
            out.append(tok)
            i = b
        out.append(text[i:])
        return "".join(out)


def _strip(s: str) -> str:
    keep = lambda k, ch: ch in "⟨⟩%‰~" or (ch in ".-" and k + 1 < len(s) and s[k + 1].isdigit())   # noqa: E731
    return "".join(ch for k, ch in enumerate(s)
                   if keep(k, ch) or not (unicodedata.category(ch).startswith(("P", "Z", "S")) or ch.isspace()))


def extract(text: str, period: Period, carry: int | None = None) -> Profile:
    """一句话 → 画像。carry：同一段落前文的年份（没写年份的月份、季度沿用它）。"""
    rep = repair(text)
    clean = rep.text
    ts, year_out = times(clean, period, carry)
    qs, codes = values(clean, ts, rep)
    for x in ts:
        x.char_start, x.char_end = rep.span_in_source(*x.span)
    for q in qs:
        q.char_start, q.char_end = rep.span_in_source(*q.span)
    ref = next((x for x in ts if x.role != "base" and x.t_start is not None), None)
    if ref is None:
        ref_start, ref_end, ref_gran, ref_basis = period.start, period.end, period.gran, "document"
    else:
        ref_start, ref_end, ref_gran, ref_basis = ref.t_start, ref.t_end, ref.gran, ref.basis
        if ref.role == "since":
            ref_gran = ref.gran
    spans = sorted([(x.span, TOK_T) for x in ts if x.gran != "vague"]
                   + [(q.span, TOK_N) for q in qs if q.unit_kind != "tenor"])
    tpl, i = [], 0
    for (a, b), tok in spans:
        if a < i:
            continue
        tpl.append(clean[i:a])
        tpl.append(tok)
        i = b
    tpl.append(clean[i:])
    covered = [x.span for x in ts] + [(q.span[0], q.unit_end) for q in qs] + codes
    unparsed = [m.group() for m in re.finditer(r"\d+(?:\.\d+)?", clean) if not _in(m.start(), covered)]
    return Profile(ref_start, ref_end, ref_gran, ref_basis, _strip("".join(tpl)), unparsed, ts, qs, year_out, clean)


_ANY_PERIOD = Period(date(2000, 1, 1), date(2000, 3, 31))


@lru_cache(maxsize=100_000)
def mask_text(text: str) -> str:
    """不连数据库时用：时间、数值换成单字符占位后的句子（占位位置与报告期无关）。质量检查、抽样脚本用。"""
    return compact(extract(text, _ANY_PERIOD).masked(text))


def extract_version(rows, period: Period) -> list[Profile]:
    """一个文本版本的全部句子（按 ordinal 排好的 (sentence_id, block_id, text)）→ 画像。年份在同一段落内向后承接。"""
    out, carry, block = [], None, object()
    for _sid, blk, text in rows:
        if blk != block:
            block, carry = blk, None
        p = extract(text, period, carry)
        carry = p.year_out
        out.append(p)
    return out


# ---------------------------------------------------------------------------
# 入库
# ---------------------------------------------------------------------------

def _period_of(row) -> Period:
    """document 的期间 → Period。没有期间的，用发布日期当作期间（单日）。"""
    start, end, published, issued = row
    if start is None or end is None:
        d = published or issued
        if d is None:
            raise ValueError("文件没有期间，也没有发布日期")
        return Period(d, d, published)
    return Period(start, end, published)


def todo(conn, recompute: bool, version_ids: list[int] | None) -> list[tuple]:
    """要抽取的在用版本和替代版本：(version_id, 期间标签, period_start, period_end, 发布日期, 成文日期)。"""
    rows = conn.execute(
        """SELECT w.version_id, d.period_label, d.period_start, d.period_end,
                  (d.published_at AT TIME ZONE 'Asia/Shanghai')::date, d.issued_date
           FROM working_version w JOIN document d ON d.document_id = w.document_id
           WHERE (%s::bigint[] IS NULL OR w.version_id = ANY(%s))
             AND EXISTS (SELECT 1 FROM sentence s WHERE s.version_id = w.version_id
                           AND (%s OR NOT EXISTS (SELECT 1 FROM sentence_profile p
                                                  WHERE p.sentence_id = s.sentence_id AND p.extractor = %s)))
           ORDER BY d.period_start NULLS LAST, d.document_id""",
        (version_ids, version_ids, recompute, EXTRACTOR)).fetchall()
    return rows


def write_version(conn, vid: int, period: Period) -> tuple[int, int]:
    """抽取一个版本并写入三张表（先删后写，一个事务）。返回 (句数, norm_hash 还是旧口径的句数)。"""
    rows = conn.execute("SELECT sentence_id, block_id, text, norm_hash FROM sentence WHERE version_id = %s ORDER BY ordinal",
                        (vid,)).fetchall()
    profs = extract_version([(r[0], r[1], r[2]) for r in rows], period)
    stale = sum(norm_hash_v2(r[2]) != r[3] for r in rows)
    sids = [r[0] for r in rows]
    with conn.transaction(), conn.cursor() as cur:
        for tbl in ("sentence_value", "sentence_time", "sentence_profile"):
            cur.execute(f"DELETE FROM {tbl} WHERE extractor = %s AND sentence_id = ANY(%s)", (EXTRACTOR, sids))
        cur.executemany(
            """INSERT INTO sentence_profile (sentence_id, extractor, ref_start, ref_end, ref_gran, ref_basis, n_values,
                                             template, tmpl_hash, unparsed)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            [(sid, EXTRACTOR, p.ref_start, p.ref_end, p.ref_gran, p.ref_basis, p.n_values, p.template, p.tmpl_hash,
              p.unparsed) for sid, p in zip(sids, profs)])
        cur.executemany(
            """INSERT INTO sentence_time (sentence_id, extractor, idx, char_start, char_end, raw, t_start, t_end, gran,
                                          role, basis, vague)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            [(sid, EXTRACTOR, k, x.char_start, x.char_end, x.raw, x.t_start, x.t_end, x.gran, x.role, x.basis, x.vague)
             for sid, p in zip(sids, profs) for k, x in enumerate(p.times)])
        cur.executemany(
            """INSERT INTO sentence_value (sentence_id, extractor, idx, char_start, char_end, literal, value, value_hi,
                                           scale, unit, unit_kind, value_std, direction, kind, basis, base_time, bound,
                                           modality, metric, tenor, repaired)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            [(sid, EXTRACTOR, k, q.char_start, q.char_end, q.literal, q.value, q.value_hi, q.scale, q.unit, q.unit_kind,
              q.value_std, q.direction, q.kind, q.basis, q.base_time, q.bound, q.modality, q.metric, q.tenor, q.repaired)
             for sid, p in zip(sids, profs) for k, q in enumerate(p.values)])
    return len(rows), stale


def load_profiles(cur, version_id: int, extractor: str = EXTRACTOR) -> dict[int, Profile]:
    """一个版本全部句子的画像（对齐器读这里）。缺画像的句子不在返回值里。"""
    cur.execute("""SELECT p.sentence_id, p.ref_start, p.ref_end, p.ref_gran, p.ref_basis, p.template, p.unparsed
                   FROM sentence_profile p JOIN sentence s ON s.sentence_id = p.sentence_id
                   WHERE s.version_id = %s AND p.extractor = %s""", (version_id, extractor))
    out = {r[0]: Profile(r[1], r[2], r[3], r[4], r[5], list(r[6] or [])) for r in cur.fetchall()}
    cur.execute("""SELECT t.sentence_id, t.raw, t.t_start, t.t_end, t.gran, t.role, t.basis, t.vague, t.char_start, t.char_end
                   FROM sentence_time t JOIN sentence s ON s.sentence_id = t.sentence_id
                   WHERE s.version_id = %s AND t.extractor = %s ORDER BY t.sentence_id, t.idx""", (version_id, extractor))
    for sid, raw, a, b, gran, role, basis, vague, cs, ce in cur.fetchall():
        if sid in out:
            out[sid].times.append(Time(raw, a, b, gran, role, basis, vague, char_start=cs, char_end=ce))
    cur.execute("""SELECT v.sentence_id, v.literal, v.value, v.value_hi, v.scale, v.unit, v.unit_kind, v.value_std,
                          v.direction, v.kind, v.basis, v.base_time, v.bound, v.modality, v.metric, v.tenor, v.repaired,
                          v.char_start, v.char_end
                   FROM sentence_value v JOIN sentence s ON s.sentence_id = v.sentence_id
                   WHERE s.version_id = %s AND v.extractor = %s ORDER BY v.sentence_id, v.idx""", (version_id, extractor))
    for r in cur.fetchall():
        if r[0] in out:
            out[r[0]].values.append(Value(*r[1:17], char_start=r[17], char_end=r[18]))
    return out


def gate(conn) -> list[tuple]:
    """QA 门禁：在用版本和替代版本里 sentence 行数 ≠ sentence_profile 行数的版本。"""
    return conn.execute(
        """SELECT d.period_label, s.version_id, count(*), count(p.sentence_id)
           FROM sentence s JOIN working_version w ON w.version_id = s.version_id JOIN document d ON d.document_id = w.document_id
           LEFT JOIN sentence_profile p ON p.sentence_id = s.sentence_id AND p.extractor = %s
           GROUP BY 1, 2 HAVING count(*) <> count(p.sentence_id) ORDER BY 1""", (EXTRACTOR,)).fetchall()


_ERA = """CASE WHEN d.period_start < '2005-01-01' THEN '2001–2004'
               WHEN d.period_start < '2016-01-01' THEN '2005–2015' ELSE '2016–2026' END"""


def report(conn, n: int = 50) -> None:
    tot = conn.execute(
        """SELECT count(*), count(*) FILTER (WHERE p.n_values > 0), count(*) FILTER (WHERE cardinality(p.unparsed) > 0),
                  count(*) FILTER (WHERE p.ref_basis = 'document')
           FROM sentence_profile p JOIN sentence s ON s.sentence_id = p.sentence_id
           JOIN document d ON d.canonical_version_id = s.version_id WHERE p.extractor = %s""", (EXTRACTOR,)).fetchone()
    print(f"\n画像 {tot[0]} 句：有数据变量 {tot[1]}，有没认领的数字（unparsed）{tot[2]}，时间继承报告期 {tot[3]}")
    rows = conn.execute(
        f"""SELECT {_ERA}, count(*), count(*) FILTER (WHERE v.repaired), count(DISTINCT v.sentence_id) FILTER (WHERE v.repaired)
            FROM sentence_value v JOIN sentence s ON s.sentence_id = v.sentence_id
            JOIN document d ON d.canonical_version_id = s.version_id
            WHERE v.extractor = %s AND v.unit_kind <> 'tenor' GROUP BY 1 ORDER BY 1""", (EXTRACTOR,)).fetchall()
    print("修复过的数值（旧 PDF 拆开的数字）：")
    for era, k, rp, rs in rows:
        print(f"  {era:<10} 数值 {k:>7}，修复 {rp:>5}（{100 * rp / max(k, 1):.1f}%），涉及 {rs} 句")
    kinds = conn.execute(
        """SELECT v.unit_kind, count(*) FROM sentence_value v JOIN sentence s ON s.sentence_id = v.sentence_id
           JOIN document d ON d.canonical_version_id = s.version_id WHERE v.extractor = %s GROUP BY 1 ORDER BY 2 DESC""",
        (EXTRACTOR,)).fetchall()
    print("单位类型：" + "，".join(f"{k} {c}" for k, c in kinds))
    ex = conn.execute(
        """SELECT d.period_label, p.unparsed, s.text
           FROM sentence_profile p JOIN sentence s ON s.sentence_id = p.sentence_id
           JOIN document d ON d.canonical_version_id = s.version_id
           WHERE p.extractor = %s AND cardinality(p.unparsed) > 0 ORDER BY d.period_start, s.ordinal LIMIT %s""",
        (EXTRACTOR, n)).fetchall()
    if ex:
        print(f"\nunparsed 前 {len(ex)} 例：")
        for per, up, text in ex:
            print(f"  · {per} {up}：{text[:80]}")


def rehash(conn, n: int = 20) -> int:
    """全部 sentence.norm_hash 用 v2 重算；报告“v1 相同、v2 不同”的跨期句对（1.2 被当成 12 的规模）。"""
    rows = conn.execute("SELECT sentence_id, version_id, text, norm_hash FROM sentence").fetchall()
    by_version: dict[int, list[tuple[str, str, str]]] = {}
    upd = []
    for sid, vid, text, h in rows:
        v2 = norm_hash_v2(text)
        by_version.setdefault(vid, []).append((norm_hash_v1(text), v2, text))
        if v2 != h:
            upd.append((v2, sid))
    with conn.transaction(), conn.cursor() as cur:
        for k in range(0, len(upd), 5000):
            cur.executemany("UPDATE sentence SET norm_hash = %s WHERE sentence_id = %s", upd[k:k + 5000])
    print(f"norm_hash 重算：{len(rows)} 句，改动 {len(upd)} 句")

    pairs = conn.execute(
        """SELECT s.code, e.period_label, e.canonical_version_id, p.canonical_version_id, p.period_label, 'prev'
           FROM series_edition e JOIN doc_series s ON s.series_id = e.series_id
           JOIN document p ON p.document_id = e.prev_document_id
           WHERE e.canonical_version_id IS NOT NULL AND p.canonical_version_id IS NOT NULL
           UNION ALL
           SELECT s.code, e.period_label, e.canonical_version_id, y.canonical_version_id, y.period_label, 'yoy'
           FROM series_edition e JOIN doc_series s ON s.series_id = e.series_id
           JOIN document y ON y.document_id = e.yoy_document_id
           WHERE e.canonical_version_id IS NOT NULL AND y.canonical_version_id IS NOT NULL
           ORDER BY 1, 2, 6""").fetchall()
    tot = Counter()
    examples = []
    for code, label, nv, ov, base, ctype in pairs:
        new, old = by_version.get(nv, []), by_version.get(ov, [])
        if not new or not old:
            continue
        old_by_v1: dict[str, list[tuple[str, str]]] = {}
        for h1, h2, text in old:
            old_by_v1.setdefault(h1, []).append((h2, text))
        new_v1 = Counter(h1 for h1, _, _ in new)
        tot[f"对比组（{ctype}）"] += 1
        for h1, h2, text in new:
            for o2, otext in old_by_v1.get(h1, []):
                tot[f"v1 相同的句对（{ctype}）"] += 1
                if o2 != h2:
                    tot[f"v1 相同、v2 不同（{ctype}）"] += 1
                    if new_v1[h1] == 1 and len(old_by_v1[h1]) == 1:
                        tot[f"  其中 v1 下会成为唯一原样锚点的（{ctype}）"] += 1
                    if len(examples) < n:
                        examples.append(f"[{code}] {label} vs {base}（{ctype}）：「{otext[:40]}」→「{text[:40]}」")
    print("v1 hash 相同但 v2 hash 不同的跨期句对（v1 下会被当成原样句锚点、不报改动）：")
    for k in sorted(tot):
        print(f"  {k}：{tot[k]}")
    for e in examples:
        print("  · " + e)
    return len(upd)


def show_one(text: str, period: Period) -> None:
    p = extract(text, period)
    print(f"■ {text}  |  报告期 {period.start} ~ {period.end}")
    if p.clean != text:
        print(f"  修复后：{p.clean}")
    print(f"  时间变量：{p.ref_start} ~ {p.ref_end}  {p.ref_gran}  {p.ref_basis}")
    for k, x in enumerate(p.times):
        print(f"   T{k} {x.raw}  {x.t_start} ~ {x.t_end}  {x.gran}  {x.role}  {x.basis}  {x.vague or ''}")
    for k, q in enumerate(p.values):
        print(f"   N{k} {q.literal}  value={q.value} hi={q.value_hi}  {q.unit or '∅'}({q.unit_kind})  std={q.value_std}  "
              f"dir={q.direction:+d}  {q.kind}  {q.basis or ''}  base_time={q.base_time}  {q.bound}  {q.modality}  "
              f"metric={q.metric!r}  tenor={q.tenor}{'  repaired' if q.repaired else ''}")
    print(f"  模板：{p.template}")
    print(f"  n_values={p.n_values}  unparsed={p.unparsed}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=f"句子的时间变量与数据变量（{EXTRACTOR}）")
    ap.add_argument("--recompute", action="store_true", help=f"删掉 {EXTRACTOR} 的旧结果全部重抽")
    ap.add_argument("--rehash", action="store_true", help="全部 sentence.norm_hash 用 v2 重算并报告新旧差异，然后结束")
    ap.add_argument("--report", action="store_true", help="只打印统计和门禁结果")
    ap.add_argument("--version", type=int, action="append", help="只处理指定的文本版本")
    ap.add_argument("--samples", type=int, default=50)
    ap.add_argument("--show", help="调试：打印一句话的抽取结果（不连数据库）")
    ap.add_argument("--period", default="2024Q2", help="--show 用的报告期，如 2016Q1")
    ap.add_argument("--published", help="--show 用的发布日期，如 2016-05-06")
    args = ap.parse_args(argv)
    if args.show:
        show_one(args.show, Period.parse(args.period, date.fromisoformat(args.published) if args.published else None))
        return 0

    import psycopg
    from fetcher.common import EXIT_PARTIAL
    from processing import progress
    failed: list[int] = []
    # autocommit：查询不打开外层事务，每个版本写完就提交，中断了不用重抽
    with psycopg.connect(dbname=os.environ.get("PGDATABASE", "policydb"), autocommit=True) as conn:
        if not progress.migrated(conn):
            raise SystemExit("库里没有处理进度表：" + progress.MIGRATION)
        if args.rehash:
            with conn.transaction():
                rehash(conn, args.samples)
            return 0
        if not args.report:
            if args.recompute and not args.version:
                with conn.transaction():
                    for tbl in ("sentence_value", "sentence_time", "sentence_profile"):
                        conn.execute(f"DELETE FROM {tbl} WHERE extractor = %s", (EXTRACTOR,))
            jobs = todo(conn, args.recompute, args.version)
            print(f"{EXTRACTOR}：要抽取 {len(jobs)} 个版本", flush=True)
            stale_total = 0
            for vid, label, *prow in jobs:
                try:
                    k, stale = write_version(conn, vid, _period_of(prow))
                    progress.done(conn, vid, "slots")
                except psycopg.OperationalError:
                    raise
                except Exception as e:                       # 一个版本出错不影响别的
                    failed.append(vid)
                    n = progress.fail(conn, vid, "slots", f"{type(e).__name__}: {e}")
                    print(f"  ✗ {label}（版本 {vid}，第 {n} 次）：{type(e).__name__}: {e}", file=sys.stderr, flush=True)
                    continue
                stale_total += stale
                print(f"  {label}（版本 {vid}）：{k} 句" + (f"，norm_hash 还是旧口径 {stale} 句" if stale else ""), flush=True)
            if stale_total:
                print(f"\n提示：{stale_total} 句的 norm_hash 还是 v1 口径，运行 python -m processing.slots --rehash 回填"
                      "（对齐器按文本现算 v2，不受影响；queries.sql 的原样句查询读这一列）")
        report(conn, args.samples)
        bad = gate(conn)
        if bad:
            print(f"\n✗ 门禁：{len(bad)} 个版本的画像行数与句子行数不等", file=sys.stderr)
            for label, vid, ns, np_ in bad[:20]:
                print(f"  {label}（版本 {vid}）：句子 {ns}，画像 {np_}", file=sys.stderr)
            return EXIT_PARTIAL if {vid for _, vid, _, _ in bad} <= set(failed) else 1     # 只是出错的那几个：别的版本照常往下
        print("\n✓ 门禁：每个当前版本的画像行数都等于句子行数")
    return 0


if __name__ == "__main__":
    sys.exit(main())
