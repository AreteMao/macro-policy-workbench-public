"""句子画像（processing/slots.py）和 norm_hash v2（processing/numbers.py）的回归用例。

  .venv/bin/python -m unittest discover -s tests -t .
"""

from __future__ import annotations

import unittest
from datetime import date
from decimal import Decimal

from processing.numbers import norm_hash_v1, norm_hash_v2, repair
from processing.slots import Period, extract, extract_version
from processing.text import norm_hash


def val(text: str, period: str = "2024Q2", **kw):
    return extract(text, Period.parse(period, kw.get("published")))


class NormHashV2(unittest.TestCase):
    def test_different_numbers_differ(self):
        for a, b in [("增长1.2%", "增长12%"), ("为-120亿元", "为120亿元"), ("1-9月", "19月")]:
            self.assertEqual(norm_hash_v1(a), norm_hash_v1(b), f"v1 本来把 {a} 和 {b} 当成一句")
            self.assertNotEqual(norm_hash_v2(a), norm_hash_v2(b), f"{a} vs {b}")

    def test_same_number_same_hash(self):
        self.assertEqual(norm_hash_v2("增长1 2. 1%"), norm_hash_v2("增长12.1%"))
        self.assertEqual(norm_hash_v2("8,000亿元"), norm_hash_v2("8000亿元"))
        self.assertEqual(norm_hash_v2("1—5月"), norm_hash_v2("1-5月"))
        self.assertEqual(norm_hash_v2("保持流动性合理充裕。"), norm_hash_v2("保持流动性合理充裕"))

    def test_text_norm_hash_is_v2(self):
        self.assertEqual(norm_hash("增长1.2%"), norm_hash_v2("增长1.2%"))

    def test_repair(self):
        self.assertEqual(repair("同比上升1 2. 1%").text, "同比上升12.1%")
        self.assertEqual(repair("M2 1 3.0%").text, "M2 13.0%")          # M2 的 2 不并进后面的数
        self.assertEqual(repair("12月份为-1.7%").text, "12月份为-1.7%")  # 负号
        self.assertEqual(repair("2%-3%").text, "2%~3%")                  # 区间
        self.assertEqual(repair("降至3.35%").text, "降至3.35%")
        self.assertEqual(repair("——2016年").text, "——2016年")            # 破折号不是负号
        self.assertEqual(repair("3（含）-6个月").text, "3（含）~6个月")       # 数字后的短括注 + 横线：区间
        self.assertEqual(repair("（同比）-1.2%").text, "（同比）-1.2%")
        self.assertEqual(norm_hash_v2("3（含）-6个月美元贷款"), norm_hash_v2("3（含）～6个月美元贷款"))

    def test_year_pair_lost_dash(self):
        """旧 PDF 丢了横线的“1991 2000年”补成区间，不并成 19912000；拆开的单个年份照常合并。"""
        r = repair("1991 2000年，我国经济年均增长10.1%")
        self.assertEqual(r.text, "1991~2000年，我国经济年均增长10.1%")
        self.assertEqual(r.span_in_source(0, 9), (0, 9))
        self.assertFalse(r.merged)
        self.assertEqual(repair("2 016年").text, "2016年")
        self.assertEqual(norm_hash_v2("2001 2005年，加工贸易顺差"), norm_hash_v2("2001—2005年，加工贸易顺差"))
        p = val("2001 2005年，加工贸易顺差年均增长28%。", "2006Q3")
        self.assertEqual((p.ref_start, p.ref_end), (date(2001, 1, 1), date(2005, 12, 31)))
        self.assertFalse(p.unparsed)


class Values(unittest.TestCase):
    def test_negative_value_no_direction(self):
        q = val("其中2月份以后同比CPI已连续11个月负增长，12月份为-1.7%。", "2009Q4").data_values[-1]
        self.assertEqual((q.literal, q.value, q.direction, q.unit), ("-1.7", Decimal("-1.7"), 0, "%"))

    def test_unicode_minus_at_start(self):
        for sign in "-−－﹣‒–":
            with self.subTest(sign=sign):
                text = f"{sign}120亿元。"
                q = val(text).data_values[0]
                self.assertEqual((q.literal, q.value), ("-120", Decimal("-120")))
                self.assertEqual(norm_hash_v2(text), norm_hash_v2("-120亿元。"))
                self.assertNotEqual(norm_hash_v2(text), norm_hash_v2("120亿元。"))

    def test_decrease_is_direction_not_sign(self):
        p = val("其中，1年期以下品种占比同比下降2.8个百分点。", "2013Q2")
        q = p.data_values[0]
        self.assertEqual((q.value, q.direction, q.kind, q.unit_kind), (Decimal("2.8"), -1, "delta", "pp"))
        self.assertEqual(q.basis, "同比")

    def test_lpr_tenor_bp_level(self):
        p = val("今年以来，人民银行下调存款准备金率0.5个百分点，1年期LPR下降10个基点至3.35%。", "2024Q3")
        tenors = [q for q in p.values if q.unit_kind == "tenor"]
        self.assertEqual([t.literal + t.unit for t in tenors], ["1年"])
        self.assertEqual(p.n_values, 3)                                   # 期限不算数据变量
        bp = next(q for q in p.values if q.unit_kind == "bp")
        self.assertEqual((bp.value, bp.value_std, bp.direction, bp.tenor), (Decimal(10), Decimal("0.1"), -1, "1年期"))
        lvl = p.data_values[-1]
        self.assertEqual((lvl.literal, lvl.kind), ("3.35", "level"))
        self.assertIn("1年期LPR", p.template)                            # 期限原样留在模板里

    def test_tenor_ranges_not_unparsed(self):
        p = val("其中，1-3年、3-5年品种占比同比分别上升9.1个和2.6个百分点。", "2013Q2")
        tenors = [q for q in p.values if q.unit_kind == "tenor"]
        self.assertEqual([(t.value, t.value_hi) for t in tenors], [(1, 3), (3, 5)])
        self.assertEqual(p.unparsed, [])
        a, b = p.data_values
        self.assertEqual((a.unit, a.direction, a.tenor), ("个百分点", 1, "1~3年"))   # 并列共用单位、“分别”对位
        self.assertEqual((b.unit, b.direction, b.tenor), ("个百分点", 1, "3~5年"))

    def test_flow_diff_with_base_period(self):
        p = val("上半年社会融资规模增量为18.1万亿元，比上年同期少增649亿元。", "2024Q2")
        self.assertEqual((p.ref_start, p.ref_end, p.ref_basis), (date(2024, 1, 1), date(2024, 6, 30), "relative"))
        base = next(t for t in p.times if t.role == "base")
        self.assertEqual((base.raw, base.t_start, base.t_end), ("上年同期", date(2023, 1, 1), date(2023, 6, 30)))
        flow, diff = p.data_values
        self.assertEqual((flow.value_std, flow.kind), (Decimal("18.1") * 10 ** 12, "flow"))
        self.assertEqual((diff.kind, diff.direction, diff.basis), ("flow_diff", -1, "比上年同期"))
        self.assertEqual(p.times[diff.base_time].raw, "上年同期")

    def test_paired_direction_words(self):
        """增加和减少都算流量；多增、少增、多减、少减都算多增少增，多减向下、少减向上；指标名不带“多减”。"""
        p = val("一季度委托贷款减少657亿元，同比多减712亿元；信托贷款增加132亿元，同比少增399亿元；外币存款同比少减57亿美元。")
        got = [(q.metric, q.literal, q.kind, q.direction) for q in p.data_values]
        self.assertEqual(got, [("委托贷款", "657", "flow", -1), ("委托贷款", "712", "flow_diff", -1),
                               ("信托贷款", "132", "flow", 1), ("信托贷款", "399", "flow_diff", -1),
                               ("外币存款", "57", "flow_diff", 1)])
        q = val("外汇储备余额较上月末减少50亿美元。").data_values[0]
        self.assertEqual((q.kind, q.direction), ("flow", -1))              # 和“余额增加”一样算流量
        q = val("外汇储备余额为3.2万亿美元。").data_values[0]
        self.assertEqual((q.kind, q.direction), ("stock", 0))

    def test_change_amounts_v3(self):
        """slots_v3：紧跟变化词的金额是流量，同比的是多增少增；“降至”是水平；多降少降；“分别多增A和B”。"""
        kinds = lambda t: [(q.literal, q.kind, q.direction) for q in val(t).data_values]      # noqa: E731
        self.assertEqual(kinds("外汇储备余额为31880亿美元，较2021年末下降622亿美元。"),
                         [("31880", "stock", 0), ("622", "flow", -1)])
        self.assertEqual(kinds("上半年累计成交208亿元，同比下降120亿元。"), [("208", "flow", 0), ("120", "flow_diff", -1)])
        self.assertEqual(kinds("社会融资规模增量累计为31.35万亿元，比上年少3.44万亿元。"),
                         [("31.35", "flow", 0), ("3.44", "flow_diff", -1)])
        self.assertEqual(kinds("二手住宅价格同比上涨的城市有67个，比上年12月增加27个。")[1], ("27", "flow", 1))   # 比上年12月不是同比
        self.assertEqual(kinds("贴现余额明显回落，12月末降至8168亿元。"), [("8168", "level", -1)])
        self.assertEqual(kinds("外汇贷款余额806亿美元，比年初减少43亿美元，同比少降60亿美元。")[2], ("60", "flow_diff", 1))
        self.assertEqual(kinds("基础货币余额7.7万亿元，比年初下降778亿元，同比少下降1014亿元。")[2], ("1014", "flow_diff", 1))
        self.assertEqual(kinds("委托贷款、未贴现的银行承兑汇票分别比上年同期多增2024亿元和814亿元。"),
                         [("2024", "flow_diff", 1), ("814", "flow_diff", 1)])
        units = [(q.literal, q.unit, q.direction) for q in val("比上年12月分别下降0.56个和上升0.12个百分点。").data_values]
        self.assertEqual(units, [("0.56", "个百分点", -1), ("0.12", "个百分点", 1)])     # 隔着方向词也共用单位

    def test_metric_names_v3(self):
        """括号里的顿号不断句；分句没有主语、指标名是泛称时借前面分句的主语；完整的两字名字不借；贸易顺差是名字。"""
        metric = lambda t, i=0: val(t).data_values[i].metric                                   # noqa: E731
        self.assertEqual(metric("基础设施投资（不含电力、热力、燃气及水生产和供应业）增长1.1%。"), "基础设施投资")
        self.assertEqual(metric("其中，A股筹资（包括发行、增发和配股）55亿元，同比下降57.7%。", 1), "A股筹资")
        self.assertEqual(metric("猪肉、蛋类价格降幅收窄，食品价格由跌转涨，同比上涨0.4%。"), "食品价格")
        self.assertEqual(metric("票据承兑余额保持稳定，较年初减少25亿元。"), "票据承兑余额")
        self.assertEqual(metric("票据融资余额逐步企稳，第二季度小幅回升，6月末较年初增加3857亿元。"), "票据融资余额")   # 跳过只有副词的分句
        self.assertEqual(metric("以人民币计价，上半年出口7.7万亿元，同比下降3.0%。", 1), "出口")
        self.assertEqual(metric("贸易顺差1809.9亿美元，比上年同期减少46.6亿美元。", 1), "贸易顺差")

    def test_exact_decimal(self):
        q = val("增长1.2%").data_values[0]
        self.assertIsInstance(q.value, Decimal)
        self.assertEqual(str(q.value), "1.2")

    def test_repaired_flag(self):
        p = val("2016年9月末，广义货币供应量M2余额同比增长1 1 . 5 %。", "2016Q3")
        q = p.data_values[0]
        self.assertEqual((q.literal, q.repaired, q.metric), ("11.5", True, "广义货币供应量M2余额"))
        self.assertEqual(p.n_values, 1)                                   # M2 是代码，不是数

    def test_codes_and_ordinals(self):
        for t in ("一是加大对实体经济的支持力度。", "DR007加权平均利率总体平稳。", "发布第3号公告。",
                  "发布《中国金融稳定报告（2024）》。", "印发《通知》（银发〔2025〕8号）。"):
            p = val(t)
            self.assertEqual((p.n_values, p.unparsed), (0, []), t)

    def test_forecast_and_approx(self):
        a, b = val("预计M2和M1分别增长17%左右，人民币贷款增加2.6万亿元。", "2009Q4").data_values
        self.assertEqual((a.modality, a.bound, a.kind), ("forecast", "approx", "growth"))
        self.assertEqual((b.unit_kind, b.value_std), ("amount_cny", Decimal("2.6") * 10 ** 12))

    def test_metric_inherited_within_segment(self):
        a, b = val("上半年，全国一般公共预算收入11.5万亿元，同比增长2.4%。").data_values
        self.assertEqual((a.metric, b.metric), ("全国一般公共预算收入", "全国一般公共预算收入"))
        p = val("全国房屋竣工面积为5.7亿平方米，同比上升12.1%，增速较上半年低7.9个百分点。", "2016Q3")
        self.assertEqual([q.metric for q in p.data_values], ["全国房屋竣工面积"] * 2 + ["全国房屋竣工面积增速"])
        a, b = val("6月末，M2余额同比增长8.3%；同比增长7.1%。").data_values
        self.assertEqual((a.metric, b.metric), ("M2余额", ""))           # 不跨分号继承

    def test_metric_cleaning(self):
        q = val("上半年，人民币利率互换（含标准利率互换）市场达成交易21.3万笔。").data_values[0]
        self.assertEqual(q.metric, "人民币利率互换市场达成交易")              # 括号不断句、括注去掉，“达成”不被拆
        q = val("前三季度，全国固定资产投资（不含农户）33.4万亿元，其中知识产权产品投资同比增长9.3%。", "2026Q3").data_values[1]
        self.assertEqual(q.metric, "知识产权产品投资")
        q = val("10年期国债收益率下行15个基点。").data_values[0]
        self.assertEqual(q.metric, "10年期国债收益率")
        q = val("9月末，上证综合指数收于3842点，比上年末下降3.2%。", "2026Q3").data_values[1]
        self.assertEqual((q.metric, q.direction), ("上证综合指数", -1))

    def test_index_points(self):
        q = val("上证综指以1582点报收。", "2016Q1").data_values[0]
        self.assertEqual((q.unit_kind, q.unit), ("index_pt", "点"))


class Times(unittest.TestCase):
    def test_december_in_q1_report_is_last_year(self):
        p = val("12月末，外汇储备余额为3.33万亿美元。", "2016Q1")
        self.assertEqual((p.ref_start, p.ref_end, p.ref_basis), (date(2015, 12, 31), date(2015, 12, 31), "relative"))

    def test_month_after_period_before_publication(self):
        p = val("4月，人民银行下调存款准备金率。", "2016Q1", published=date(2016, 5, 6))
        self.assertEqual(p.ref_start, date(2016, 4, 1))

    def test_explicit_and_range(self):
        p = val("根据国际清算银行测算，2021年末至2022年6月末，人民币名义和实际有效汇率分别升值3.1%和2.4%。", "2022Q2")
        self.assertEqual((p.ref_start, p.ref_end, p.ref_gran, p.ref_basis),
                         (date(2021, 12, 31), date(2022, 6, 30), "range", "explicit"))
        self.assertEqual([q.direction for q in p.data_values], [1, 1])

    def test_year_range(self):
        p = val("2002-2011年，年均增长10%。", "2012Q1")
        self.assertEqual((p.ref_start, p.ref_end, p.unparsed), (date(2002, 1, 1), date(2011, 12, 31), []))

    def test_day_range_within_a_month(self):
        for day_range in ("3月9-10日", "3月9日至10日", "2023年3月 9 — 10 日"):
            with self.subTest(day_range=day_range):
                p = val(f"{day_range}，美国银行股下跌2.7%。", "2023Q1")
                self.assertEqual((p.ref_start, p.ref_end, p.ref_gran), (date(2023, 3, 9), date(2023, 3, 10), "range"))
                self.assertEqual([q.value for q in p.data_values], [Decimal("2.7")])
                self.assertEqual(p.unparsed, [])

    def test_since_runs_to_period_end(self):
        p = val("今年以来，稳健的货币政策灵活适度。", "2016Q2")
        self.assertEqual((p.ref_start, p.ref_end, p.ref_gran), (date(2016, 1, 1), date(2016, 6, 30), "ytd"))
        self.assertEqual(p.times[0].role, "since")

    def test_relative_quarter(self):
        p = val("上季末，存款准备金率为16.5%。", "2016Q2")
        self.assertEqual((p.ref_start, p.ref_basis), (date(2016, 3, 31), "relative"))

    def test_base_not_ref(self):
        p = val("比上年末增加1.2万亿元。", "2016Q2")
        self.assertEqual(p.times[0].role, "base")
        self.assertEqual(p.times[0].t_start, date(2015, 12, 31))
        self.assertEqual(p.ref_basis, "document")                         # 比较基期不算句子的时间

    def test_document_and_vague(self):
        p = val("下一阶段，人民银行将继续实施稳健的货币政策。", "2016Q2")
        self.assertEqual((p.ref_start, p.ref_end, p.ref_basis, p.n_values), (date(2016, 4, 1), date(2016, 6, 30), "document", 0))
        self.assertEqual((p.times[0].vague, p.times[0].t_start), ("future", None))

    def test_carry_within_sentence_and_block(self):
        p = val("2015年12月末，M2余额同比增长13.3%，3月末增长13.4%。", "2016Q1")
        self.assertEqual([t.basis for t in p.times], ["explicit", "carried"])
        self.assertEqual(p.times[1].t_start, date(2015, 3, 31))
        profs = extract_version([(1, 10, "2014年，经济平稳增长。"), (2, 10, "6月末，M2余额增长12%。"),
                                 (3, 11, "6月末，M2余额增长13%。")], Period.parse("2016Q2"))
        self.assertEqual((profs[1].ref_start, profs[1].ref_basis), (date(2014, 6, 30), "carried"))
        self.assertEqual((profs[2].ref_start, profs[2].ref_basis), (date(2016, 6, 30), "relative"))   # 换了段落不承接

    def test_base_year_not_carried(self):
        p = val("全年，核心CPI同比上涨0.7%，涨幅比上年回升0.2个百分点，其中9-12月，涨幅逐月回升。", "2025Q4")
        self.assertEqual([(t.raw, t.role) for t in p.times], [("全年", "ref"), ("上年", "base"), ("9~12月", "ref")])
        self.assertEqual(p.times[2].t_start, date(2025, 9, 1))           # 不沿用比较基期“上年”的年份

    def test_template(self):
        a = val("6月末，广义货币供应量M2余额同比增长8.3%。")
        b = val("9月末，广义货币供应量M2余额同比增长8.8%。", "2024Q3")
        self.assertEqual(a.template, b.template)
        self.assertNotEqual(val("1年期LPR为3.45%。").template, val("5年期LPR为3.45%。").template)


if __name__ == "__main__":
    unittest.main()
