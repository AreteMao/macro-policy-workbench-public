"""align_v6 分类层：match / placement / content 三列、兼容列 change_type、句数守恒。

用合成的两期文本跑完整的 align_v6（锚点 → 配对 → 分类）；配对模型换成按字面相似度打分的桩，不读 eval/ 下的模型文件，
句向量用随机向量（语义余弦对这几句不起作用）。

  .venv/bin/python -m unittest discover -s tests -t .
"""

from __future__ import annotations

import unittest
from collections import Counter

import numpy as np

from analysis.align import Sent
from analysis.align_features import PairContext
from analysis.align_v6 import align_v6, derive_change_type, is_data_update, pair_values, slot_diff
from processing.slots import Period, extract

SEC_A = "第一部分 货币信贷概况 > 一、货币供应量"
SEC_B = "第二部分 金融市场运行 > 一、债券市场"


class StubScorer:
    """字面相似度（lex）≥ 0.8 记 0.95，否则 0.05；阈值 0.5。"""
    threshold = 0.5

    def prob(self, feats):
        return np.array([0.95 if f["lex"] >= 0.8 else 0.05 for f in feats])


def sents(items, period):
    """items: [(章节路径, 句子)] → Sent 列表（画像现抽）。"""
    p = Period.parse(period)
    n = max(len(items) - 1, 1)
    return [Sent.build(100 * (period == "2024Q2") + k, text, k / n, sec.split(" > ")[-1], sec, extract(text, p))
            for k, (sec, text) in enumerate(items)]


def run(old_items, new_items):
    old, new = sents(old_items, "2024Q1"), sents(new_items, "2024Q2")
    rng = np.random.default_rng(0)
    vec = lambda k: (lambda v: v / np.linalg.norm(v, axis=1, keepdims=True))(rng.normal(size=(k, 16)))  # noqa: E731
    ctx = PairContext(new, old, vec(len(new)), vec(len(old)), gap=3)
    changes, _ = align_v6(ctx, [], StubScorer())
    return new, old, changes


OLD = [
    (SEC_A, "人民银行坚持实施稳健的货币政策，保持流动性合理充裕。"),
    (SEC_A, "3月末，广义货币供应量M2余额同比增长8.3%。"),
    (SEC_A, "金融机构贷款利率保持在历史较低水平。"),
    (SEC_A, "人民币贷款增速与名义经济增速基本匹配。"),
    (SEC_B, "债券市场发行规模稳步增长。"),
    (SEC_B, "国债收益率曲线总体平稳。"),
    (SEC_B, "银行间市场交易活跃，成交量有所上升。"),
    (SEC_B, "公司信用类债券发行利率下行。"),
    (SEC_B, "跨境资金流动总体平衡，外汇市场供求基本平稳。"),
]
NEW = [
    (SEC_A, "人民银行坚持实施稳健的货币政策，保持流动性合理充裕。"),
    (SEC_A, "金融机构贷款利率保持在历史较低水平。"),
    (SEC_A, "人民币贷款增速与名义经济增速基本匹配。"),
    (SEC_B, "债券市场发行规模稳步增长。"),
    (SEC_B, "国债收益率曲线总体平稳。"),
    (SEC_B, "银行间市场交易活跃，成交量有所上升。"),
    (SEC_B, "公司信用类债券发行利率下行。"),
    (SEC_B, "6月末，广义货币供应量M2余额同比增长8.8%。"),            # 搬到不对应的章节，同时改了数字
    (SEC_B, "绿色金融改革创新试验区建设取得积极进展，碳减排支持工具持续发挥作用。"),   # 新增
]


class ChangeDims(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.new, cls.old, cls.changes = run(OLD, NEW)
        cls.by_new = {c["new"].text: c for c in cls.changes if c["new"] is not None and c.get("link") is None}
        cls.by_old = {c["old"].text: c for c in cls.changes if c["old"] is not None and c.get("link") is None}

    def test_moved_and_data_update(self):
        c = self.by_new["6月末，广义货币供应量M2余额同比增长8.8%。"]
        self.assertEqual((c["match"], c["placement"], c["content"]), ("paired", "moved", "data_update"))
        self.assertEqual(c["old"].text, "3月末，广义货币供应量M2余额同比增长8.3%。")
        self.assertEqual((c["change_type"], c["subtype"]), ("modified", "data_update"))   # 旧逻辑只会记 modified
        self.assertGreater(c["importance"], 0)                                               # 搬家的重要性不被数据更新清零
        vals = [d for d in c["slot_diff"] if d["slot"] == "value"]
        self.assertEqual([(d["old"], d["new"], d["metric"]) for d in vals], [("8.3", "8.8", "广义货币供应量M2余额")])
        self.assertTrue(any(op["op"] != "eq" for op in c["char_diff"]))
        self.assertFalse(any(op["op"] != "eq" for op in c["text_diff"]))                     # 文字没改

    def test_unchanged_recorded(self):
        c = self.by_new["国债收益率曲线总体平稳。"]
        self.assertEqual((c["match"], c["placement"], c["content"]), ("paired", "same", "identical"))
        self.assertEqual((c["change_type"], c["subtype"], c["importance"]), ("unchanged", None, 0.0))

    def test_added_deleted(self):
        a = self.by_new["绿色金融改革创新试验区建设取得积极进展，碳减排支持工具持续发挥作用。"]
        self.assertEqual((a["match"], a.get("placement"), a.get("content"), a["old"]), ("added", None, None, None))
        d = self.by_old["跨境资金流动总体平衡，外汇市场供求基本平稳。"]
        self.assertEqual((d["match"], d.get("placement"), d.get("content"), d["new"]), ("deleted", None, None, None))
        self.assertEqual((a["change_type"], d["change_type"]), ("added", "deleted"))

    def test_each_sentence_once(self):
        """每个本期句、上期句至多出现在一条 link 为空的 paired 记录里；句数 = paired 涉及的句子 + added / deleted。"""
        plain = [c for c in self.changes if c["match"] == "paired" and c.get("link") is None]
        self.assertTrue(all(v == 1 for v in Counter(c["new"].id for c in plain).values()))
        self.assertTrue(all(v == 1 for v in Counter(c["old"].id for c in plain).values()))
        paired_new = {c["new"].id for c in self.changes if c["match"] == "paired"}
        paired_old = {c["old"].id for c in self.changes if c["match"] == "paired"}
        added = {c["new"].id for c in self.changes if c["match"] == "added"}
        deleted = {c["old"].id for c in self.changes if c["match"] == "deleted"}
        self.assertEqual(len(self.new), len(paired_new) + len(added))
        self.assertEqual(len(self.old), len(paired_old) + len(deleted))
        self.assertFalse(paired_new & added)
        self.assertFalse(paired_old & deleted)

    def test_dims_consistent(self):
        """三列组合满足 sentence_change_dims_ck；change_type 由三列推出。"""
        for c in self.changes:
            if c["match"] == "paired":
                self.assertIsNotNone(c["placement"])
                self.assertTrue(c["new"] is not None and c["old"] is not None)
            else:
                self.assertIsNone(c.get("placement"))
                self.assertIsNone(c.get("content"))
            self.assertEqual(c["change_type"], derive_change_type(c["match"], c.get("placement"), c.get("content")))


class Classify(unittest.TestCase):
    def test_derive_change_type(self):
        self.assertEqual(derive_change_type("added", None, None), "added")
        self.assertEqual(derive_change_type("deleted", None, None), "deleted")
        self.assertEqual(derive_change_type("paired", "same", "data_update"), "modified")
        self.assertEqual(derive_change_type("paired", "moved", None), "modified")
        self.assertEqual(derive_change_type("paired", "moved", "identical"), "moved")
        self.assertEqual(derive_change_type("paired", "same", "identical"), "unchanged")

    def pair(self, a, b, pa="2024Q1", pb="2024Q2"):
        o, n = sents([(SEC_A, a)], pa), sents([(SEC_A, b)], pb)
        return n[0], o[0]

    def test_data_update_rule(self):
        n, o = self.pair("3月末，M2余额同比增长8.3%。", "6月末，M2余额同比增长8.8%。")
        self.assertTrue(is_data_update(n, o))
        n, o = self.pair("上半年社会融资规模增量比上年同期多增1.2万亿元。", "前三季度社会融资规模增量比上年同期少增649亿元。")
        self.assertTrue(is_data_update(n, o))                                   # 方向反转照样算数据更新
        flips = [d for d in slot_diff(n, o) if d.get("flip")]
        self.assertEqual(len(flips), 1)
        n, o = self.pair(                                                       # 金标准 p0113：维持 → 降息，实质改动
            "美联储维持联邦基金利率目标区间在5.25%-5.5%，已连续7次维持不变，并自2024年6月起放缓缩表速度，"
            "将国债每月赎回上限由600亿美元降至250亿美元，机构债和抵押贷款支持证券（MBS）每月赎回上限保持在350亿美元不变。",
            "美联储开启降息周期，9月下调联邦基金利率目标区间50个基点至4.75%-5%，点阵图显示多数与会委员预计年内可能还将降息"
            "50个基点，同时继续按计划进行缩表，国债每月赎回上限250亿美元，机构债和抵押贷款支持证券（MBS）每月赎回上限350亿美元。",
            "2024Q2", "2024Q3")
        self.assertFalse(is_data_update(n, o))
        n, o = self.pair("2023年前三季度，我国经常账户顺差2090亿美元，与同期国内生产总值之比为1.6%。",
                         "2023年，我国经常账户顺差2530亿美元，与同期国内生产总值之比为1.4%，继续处于合理均衡区间。")
        self.assertFalse(is_data_update(n, o))                                  # 新增了一句判断：不藏改动
        n, o = self.pair("保持流动性合理充裕。", "保持流动性合理充裕，引导市场利率下行。")
        self.assertFalse(is_data_update(n, o))                                  # 没有槽位的句子不算数据更新

    def test_values_paired_by_metric(self):
        n, o = self.pair("其中，国内增值税增长4.9%，国内消费税下降4.5%。", "其中，国内消费税增长2.0%，国内增值税增长3.1%。")
        pairs = {(x.metric, x.literal, y.literal) for x, y in pair_values(o.slots.data_values, n.slots.data_values)}
        self.assertEqual(pairs, {("国内增值税", "4.9", "3.1"), ("国内消费税", "4.5", "2.0")})   # 顺序变了也不张冠李戴
        flips = [d["metric"] for d in slot_diff(n, o) if d.get("flip")]
        self.assertEqual(flips, ["国内消费税"])

    def test_text_edit_with_same_value_is_visible(self):
        old = "落实落细金融支持民营经济25条举措，深入开展中小微企业金融服务能力提升工程。"
        new = "一是" + old
        _, _, changes = run([(SEC_A, old)], [(SEC_A, new)])
        self.assertEqual(len(changes), 1)
        change = changes[0]
        self.assertEqual((change["change_type"], change["content"]), ("modified", None))
        self.assertIsNone(change["slot_diff"])
        self.assertGreater(change["importance"], 0)

    def test_equal_calendar_and_decimal_values_are_not_updates(self):
        n, o = self.pair("7月，贷款加权平均利率为3.20%。", "2025年7月，贷款加权平均利率为3.2%。",
                         "2025Q3", "2025Q4")
        self.assertEqual(slot_diff(n, o), [])
        self.assertFalse(is_data_update(n, o))

    def test_no_flip_across_metrics(self):
        n, o = self.pair("上半年，全国固定资产投资（不含农户）22.6万亿元，同比下降5.7%。",
                         "前三季度，全国固定资产投资（不含农户）33.4万亿元，其中知识产权产品投资同比增长9.3%。",
                         "2026Q2", "2026Q3")
        sd = slot_diff(n, o)
        self.assertFalse(any(d.get("flip") for d in sd))
        vals = {(d["metric"], d["old"], d["new"]) for d in sd if d["slot"] == "value"}
        self.assertIn(("知识产权产品投资", None, "9.3"), vals)                 # 指标对不上：记成新出现的数，不配给 5.7%
        n, o = self.pair("3个月以内、3（含）-6个月美元贷款加权平均利率分别为3.9%和4%。",
                         "3个月以内、3（含）～6个月美元贷款加权平均利率分别为4.2%和4.3%。")
        self.assertFalse(any(d.get("flip") for d in slot_diff(n, o)))           # 期限区间不是负号

    def test_real_flip_kept(self):
        n, o = self.pair("上半年生猪出栏同比增长1.7%，6月末生猪存栏增长0.1%。", "生猪出栏增长1.4%，三季度末生猪存栏同比下降2.6%。",
                         "2026Q2", "2026Q3")
        self.assertEqual([d["metric"] for d in slot_diff(n, o) if d.get("flip")], ["生猪存栏"])

    def test_increase_decrease_amount_flip(self):
        """slots_v1 只把“增加”算流量、“减少”算水平值，同一个量换了方向就成了两种种类，这三处反转都漏了（2026Q3 对 2026Q2）。"""
        n, o = self.pair("上半年委托贷款减少788亿元，同比多减275亿元；信托贷款减少446亿元，同比多减1889亿元；"
                         "未贴现的银行承兑汇票减少1256亿元，同比多减698亿元。",
                         "前三季度委托贷款增加222亿元，同比多增794亿元；信托贷款减少1383亿元，同比多减3387亿元；"
                         "未贴现的银行承兑汇票增加748亿元，同比少增2263亿元。", "2026Q2", "2026Q3")
        flips = [(d["metric"], d["old"], d["new"]) for d in slot_diff(n, o) if d.get("flip")]
        self.assertEqual(flips, [("委托贷款", "788", "222"), ("委托贷款", "275", "794"), ("未贴现的银行承兑汇票", "1256", "748")])
        # 多减 698 → 少增 2263：两边都是比上年同期少，不是反转
        n, o = self.pair("上半年，金融机构发行大额存单5.5万期，发行总量为19.4万亿元，同比增加3.1万亿元。",
                         "金融机构发行大额存单3.7万期，发行总量为6.5万亿元，同比减少0.2万亿元。", "2026Q2", "2026Q3")
        self.assertEqual([(d["metric"], d["old"], d["new"]) for d in slot_diff(n, o) if d.get("flip")], [("发行总量", "3.1", "0.2")])

    def test_flips_found_by_v3(self):
        """slots_v2 还漏的几类真反转（正式库里的原句）。"""
        cases = [("年末，外汇储备余额为32502亿美元，较2020年末增加336亿美元。",
                  "一季度末，外汇储备余额为31880亿美元，较2021年末下降622亿美元，主要受汇率折算和资产价格变化等因素影响。",
                  ("外汇储备余额", "336", "622")),
                 ("2021年社会融资规模增量累计为31.35万亿元，比上年少3.44万亿元。",
                  "一季度社会融资规模增量累计为12.06万亿元，同比多增1.77万亿元。", ("社会融资规模增量累计", "3.44", "1.77")),
                 ("以人民币计价，上半年出口7.7万亿元，同比下降3.0%；进口6.5万亿元，同比下降3.3%；贸易顺差1.2万亿元。",
                  "前三季度，进出口总额同比增长0.7%，增速较上半年提高3.9个百分点；前三季度出口增长1.8%，较上半年高4.8个百分点；"
                  "进口下降0.6%，降幅较上半年收窄2.7个百分点；贸易顺差2.3万亿元。", ("出口", "3.0", "1.8")),
                 ("食品价格方面，猪周期进入下行阶段，全年食品价格同比下降1.5%。",
                  "其中，猪肉、蛋类价格降幅收窄，食品价格由跌转涨，同比上涨0.4%，涨幅比上季度回升0.9个百分点。", ("食品价格", "1.5", "0.4")),
                 ("票据承兑余额保持稳定，较年初减少25亿元。", "票据承兑余额稳定增长，6月末余额较年初增加2504亿元。", None)]
        for a, b, want in cases:
            n, o = self.pair(a, b)
            flips = [(d["metric"], d["old"], d["new"]) for d in slot_diff(n, o) if d.get("flip")]
            if want:
                self.assertIn(want, flips, a)
            else:
                self.assertEqual([x[1:] for x in flips], [("25", "2504")], a)
        # 不是反转：增速对“放缓至”的水平值；增长对增长
        n, o = self.pair("第二季度GDP同比增长8.2%。", "第三季度GDP略有放缓至7.1%。")
        self.assertFalse(any(d.get("flip") for d in slot_diff(n, o)))

    def test_more_less_decrease(self):
        """多减向下、少减向上，和多增、少增是一类数。"""
        cases = [("外币存款同比少减57亿美元。", "外币存款同比多减100亿美元。", True),
                 ("外币存款同比少减57亿美元。", "外币存款同比少增100亿美元。", True),
                 ("外币存款同比多减57亿美元。", "外币存款同比少增100亿美元。", False),
                 ("外币存款同比多减57亿美元。", "外币存款同比多减100亿美元。", False)]
        for a, b, flip in cases:
            n, o = self.pair(a, b)
            self.assertEqual(any(d.get("flip") for d in slot_diff(n, o)), flip, f"{a} → {b}")

    def test_tenor_is_identity(self):
        n, o = self.pair("1年期LPR为3.45%。", "5年期LPR为3.95%。")
        self.assertNotEqual(n.tmpl, o.tmpl)


if __name__ == "__main__":
    unittest.main()
