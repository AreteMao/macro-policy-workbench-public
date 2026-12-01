"""变化摘要（rag/summary.py）和跨期持续性（analysis/persist.py）：纯函数，以及 2026Q3 对 2026Q2（comparison 1387）、
2023Q4 对 2023Q3 的验收用例。信号在内存里现算（tests/memory_signals.py），不读信号表；写到临时目录，不碰 rag/output/。"""

import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from analysis import persist as pe
from analysis import sections as sec
from analysis.corpus import Corpus
from rag import summary as sm
from tests import memory_signals as mem


class Pure(unittest.TestCase):
    def test_skip_reason(self):
        self.assertIsNone(sm.skip_reason("pbc_mpr", "2016Q1"))
        self.assertIn("2016", sm.skip_reason("pbc_mpr", "2015Q4"))
        self.assertIn("pbc_mpc", sm.skip_reason("pbc_mpc", "2026Q3"))

    def test_clip(self):
        self.assertEqual(sm.clip("短句。", 60), "短句。")
        long = "第一个分句写得比较长一些，" + "第二个分句" * 12
        self.assertEqual(sm.clip(long, 20), "第一个分句写得比较长一些…")      # 分句标点在一半之后：在那里截
        out = sm.clip(long, 30)                                               # 在一半之前：硬截
        self.assertEqual(len(out), 31)
        self.assertTrue(out.endswith("…"))

    def test_clause_at(self):
        t = "截至2026年6月末，普惠小微贷款余额38.5万亿元，同比增长8.3%。"
        k = t.index("8.3")
        self.assertEqual(pe.clause_at(t, k, k + 3), "同比增长8.3%")

    def test_split_clauses(self):
        t = "一是深化对外货币金融合作，四是保持汇率基本稳定；全面贯彻落实党的二十届四中全会精神，按照党中央决策部署开展工作，开展7天期逆回购操作招标。"
        self.assertEqual([c.raw for c in pe.split_clauses(t)], ["深化对外货币金融合作", "开展7天期逆回购操作招标"])
        for c in pe.split_clauses(t):                       # 字符位置指回原句
            self.assertEqual(t[c.start:c.end], c.raw)
        self.assertIn("全面贯彻落实党的二十届四中全会精神", [c.raw for c in pe.split_clauses(t, formula=True)])

    def test_basis_class(self):
        for b, want in (("同比", "同比"), ("比上年同期", "同比"), ("较上年", "同比"), ("较上年末", "年内"), ("比年初", "年内"),
                        ("比去年末", "年内"), ("环比", "环比"), ("较上季末", "环比"), (None, None), ("", None)):
            self.assertEqual(pe.basis_class(b), want, b)

    def test_same_metric(self):
        n = pe.norm_metric
        self.assertEqual(n("全国固定资产投资（不含农户）"), "固定资产投资")
        self.assertEqual(n("我国经常账户"), "经常账户")
        self.assertTrue(pe.same_metric(n("居民消费价格指数（CPI）"), n("居民消费价格")))
        for a, b in (("服务贸易", "服务贸易出口"), ("进出口", "对共建“一带一路”国家进出口"),
                     ("人民币名义和实际有效汇率", "国际清算银行测算的人民币名义和实际有效汇率"), ("", "")):
            self.assertFalse(pe.same_metric(n(a), n(b)), (a, b))
        self.assertEqual(pe.core_name("绿色贷款余额"), "绿色贷款")
        self.assertEqual(pe.core_name("指数"), "指数")

    def test_category(self):
        for kind, basis, want in (("growth", "同比", "growth"), ("level", "比上年同期", "basis"), ("stock", None, "level"),
                                  ("flow", None, "level"), ("share", None, "share"), ("tenor", None, None)):
            self.assertEqual(pe.category(kind, basis), want, (kind, basis))
        self.assertTrue(pe.is_compare("flow_diff") and pe.is_compare("basis"))
        self.assertFalse(pe.is_compare("level") or pe.is_compare(None))

    def test_phrases_short_sentence_is_not_a_match(self):
        """比分句短得多的句子不算近似（partial_ratio 会把它当成全部命中）。"""
        class Fake(Corpus):
            def __init__(self):
                self.periods, self.index = ["2026Q2"], {"2026Q2": 0}

            def sents(self, period):
                return [mock.Mock(text="货币政策。"), mock.Mock(text="把促进物价合理回升作为货币政策的重要考量。")]
        ph = pe.Phrases(Fake())
        c = pe.split_clauses("把促进经济稳定增长、物价合理回升作为货币政策的重要考量")[0].norm
        self.assertTrue(ph.near(c, "2026Q2", 75))
        self.assertFalse(ph.near("货币政策前瞻性灵活性针对性", "2026Q2", 75))
        self.assertEqual((ph.run(c, "2026Q2", 75), ph.seen(c, "2026Q2", 8, 75)), (1, 1))

    def test_limits_for(self):
        for hp in ("内容摘要", "第五部分货币政策趋势 > 二、下一阶段货币政策主要思路"):
            lim = sm.limits_for(hp)
            self.assertEqual((lim["rewrite"], lim["added"], lim["deleted"], lim["data"]), (None, None, None, 5), hp)
        lim = sm.limits_for("第四部分宏观经济分析 > 一、世界经济金融形势")
        self.assertEqual((lim["rewrite"], lim["added"], lim["deleted"], lim["data"]), (3, 2, 2, 2))
        lim = sm.limits_for("第四部分宏观经济分析 > 二、中国宏观经济形势")
        self.assertEqual((lim["rewrite"], lim["added"], lim["deleted"], lim["data"], lim["gap"]), (8, 5, 5, 5, 5))
        self.assertEqual(sm.limits_for("内容摘要", {"rewrite": 2})["rewrite"], 2)

    def test_diff_snip(self):
        ops = [{"op": "eq", "text": "人民银行将继续实施好"}, {"op": "del", "text": "稳健"},
               {"op": "ins", "text": "适度宽松"}, {"op": "eq", "text": "的货币政策，保持流动性合理充裕。"}]
        out = sm.diff_snip(ops, "人民银行将继续实施好稳健的货币政策，保持流动性合理充裕。",
                           "人民银行将继续实施好适度宽松的货币政策，保持流动性合理充裕。")
        self.assertEqual(out, "…续实施好[-稳健-]{+适度宽松+}的货币政…")
        heavy = [{"op": "del", "text": "完全不同的旧句子"}, {"op": "ins", "text": "另一件事"}]
        self.assertTrue(sm.diff_snip(heavy, "完全不同的旧句子", "另一件事").startswith("改动较大"))

    def test_nodes_and_rotating(self):
        hp = "第四部分宏观经济分析 > 二、中国宏观经济形势 > （七）行业分析 > 1.房地产行业"
        node = "第四部分宏观经济分析 > 二、中国宏观经济形势"
        self.assertEqual(sec.node_of(hp), node)
        self.assertEqual(sec.rotating_unit(hp), node + " > （七）行业分析")
        keep = frozenset({"房地产行业"})                          # 连续几期都有的小节算正文
        self.assertIsNone(sec.rotating_at(hp, keep))
        self.assertIsNotNone(sec.rotating_at(hp.replace("房地产", "钢铁"), keep))
        self.assertIsNone(sec.rotating_at(node + " > （七）房地产行业分析", keep))
        box = "第一部分货币信贷概况 > 三、金融机构存贷款量增价降 > 专栏1我国银行存款结构的变化特征"
        self.assertEqual(sec.node_of(box), "第一部分货币信贷概况 > 三、金融机构存贷款量增价降")
        self.assertEqual(sec.rotating_unit(box), box)
        self.assertIsNone(sec.rotating_at("第三部分金融市场运行 > 一、金融市场运行概况 > （一）货币市场利率下行"))
        self.assertEqual(sec.node_of("内容摘要"), "内容摘要")
        self.assertEqual(sec.title("（七）行业分析"), "行业分析")
        self.assertEqual(sec.title("1.房地产行业"), "房地产行业")
        for hp, want in (("内容摘要", "政策表述"), ("第五部分货币政策趋势 > 二、下一阶段货币政策主要思路", "政策表述"),
                         ("第二部分货币政策操作 > 一、公开市场", "已做事项"), ("第四部分宏观经济分析 > 二、x", "形势数据")):
            self.assertEqual(sec.layer_of(hp), want)


@unittest.skipUnless(os.environ.get("RAG_DB", "1") == "1", "需要本机数据库")
class WithDatabase(unittest.TestCase):
    """2026Q3 对 2026Q2：comparison 1387。"""

    @classmethod
    def setUpClass(cls):
        from analysis import rewrite_labels
        from rag import docfiles, tools
        try:
            cls.conn = tools.connect()
        except Exception:
            raise unittest.SkipTest("连不上 policydb（policy_reader）")
        # 这里测没有标签时的摘要；库里入了标签也不受影响（接上标签的见 tests/test_rewrite_labels.py）
        patch = mock.patch.object(rewrite_labels, "comparison_labels", lambda conn, cid: {})
        patch.start()
        cls.addClassCleanup(patch.stop)
        for p in mem.patches():
            p.start()
            cls.addClassCleanup(p.stop)
        cls.tmp = Path(tempfile.mkdtemp())
        cls.pc = docfiles.prepare_comparison(cls.conn, "2026Q3", out_dir=cls.tmp)
        cls.text = Path(cls.pc["files"]["summary"]["path"]).read_text(encoding="utf-8")
        cls.red = Path(cls.pc["files"]["redline"]["path"]).read_text(encoding="utf-8").split("\n")
        cls.cs = mem.build(cls.conn, "2026Q3")
        cls.house = mem.build(cls.conn, "2023Q4")

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        shutil.rmtree(cls.tmp)

    def all_entries(self, kind=None):
        return [e for nd in self.cs.nodes.values() for k, lst in nd.full.items() if kind in (None, k) for e in lst]

    def find(self, kind=None, old=None, new=None):
        return [e for e in self.all_entries(kind) if (old is None or old in (e.info.get("sids") or e.item.olds))
                and (new is None or new in e.item.news)]

    def node(self, prefix):
        hits = [nd for hp, nd in self.cs.nodes.items() if hp.startswith(prefix)]
        self.assertEqual(len(hits), 1, prefix)
        return hits[0]

    # ---- 信号没算：不现算 ----
    def test_not_ready(self):
        from rag import docfiles
        tmp = Path(tempfile.mkdtemp())
        try:
            with mock.patch.object(sm, "not_ready", lambda conn, cid: "这组对比的信号还没算，请用户运行 python -m analysis.signals run"):
                got = docfiles.prepare_comparison(self.conn, "2026Q3", out_dir=tmp)
            self.assertEqual(list(got["files"]), ["redline", "new", "old"])
            self.assertIn("analysis.signals run", got["summary_skipped"])
            self.assertIn("没有变化摘要", got["note"])
        finally:
            shutil.rmtree(tmp)

    # ---- 返回值、文件 ----
    def test_return_value(self):
        self.assertEqual(list(self.pc["files"])[0], "summary")
        self.assertEqual(self.pc["note"], "先读摘要；按条目里的行号读对照稿和全文，不通读")
        self.assertTrue(self.pc["files"]["summary"]["file"].endswith("pbc_mpr_2026Q3_vs_2026Q2_summary.md"))
        self.assertTrue(self.pc["line_map"])
        self.assertNotIn("summary_skipped", self.pc)

    def test_deterministic_and_reused(self):
        from rag import docfiles
        again = docfiles.prepare_comparison(self.conn, "2026Q3", out_dir=self.tmp)
        self.assertTrue(again["files"]["summary"]["reused"])
        self.assertEqual(Path(again["files"]["summary"]["path"]).read_text(encoding="utf-8"), self.text)

    def test_2015q4_skipped(self):
        from rag import docfiles
        tmp = Path(tempfile.mkdtemp())
        try:
            got = docfiles.prepare_comparison(self.conn, "2015Q4", out_dir=tmp)
            self.assertNotIn("summary", got["files"])
            self.assertIn("2016", got["summary_skipped"])
            self.assertIn("没有变化摘要", got["note"])
        finally:
            shutil.rmtree(tmp)

    def test_line_numbers_point_into_redline(self):
        """每条的“行 N”指向对照稿里列出这句的那一行。"""
        n = 0
        for line in self.text.split("\n"):
            m = re.match(r"\s+- .*?〔(?:句 (\d+)|上期 (\d+))[^〕]*〕.*｜行 (\d+)$", line)
            if m:
                pairs = [(m.group(1) or m.group(2), int(m.group(3)))]
            else:                                            # 断档：上期句 630（改写为 23）、1180｜…｜行 150、1514
                m = re.match(r"\s+- 断档·(?:核心|确认)｜上期句 (.*?)｜.*｜行 ([\d、]+)$", line)
                if not m:
                    continue
                ids = re.findall(r"(\d+)(?:（[^）]*）)?", m.group(1))
                at = [int(x) for x in m.group(2).split("、")]
                self.assertEqual(len(ids), len(at), line)
                pairs = list(zip(ids, at, strict=True))
            for sid, k in pairs:
                self.assertIn(sid, self.red[k - 1], f"行 {k} 不含 {sid}：{self.red[k - 1][:80]}")
                n += 1
        self.assertGreater(n, 140)

    def test_counts_match_redline(self):
        """节点计数（正文）+ 轮换内容 = 对照稿该节开头的统计。部分开头单成的节点，按整个部分加总比。"""
        from rag.docfiles import _stats_line

        def total(nodes):
            both: dict = {}
            for nd in nodes:
                for it in nd.items + nd.rot_items:
                    both[it.typ] = both.get(it.typ, 0) + 1
                    both["flip"] = both.get("flip", 0) + it.flip
            return both

        checked = 0
        parts = {hp.split(" > ")[0] for hp in self.cs.nodes if hp != sm.NODE_APPENDIX}
        for hp in sorted(parts | {h for h in self.cs.nodes if " > " in h}):
            nodes = [nd for k, nd in self.cs.nodes.items() if k == hp or k.startswith(hp + " > ")]
            leaf = hp.split(" > ")[-1]
            heads = [i for i, line in enumerate(self.red) if re.match(r"^#+ " + re.escape(leaf) + r"( 〔新〕)?$", line)]
            if len(heads) != 1:
                continue
            self.assertEqual(self.red[heads[0] + 1], f"本节（含下级）：{_stats_line(total(nodes))}", hp)
            checked += 1
        self.assertGreaterEqual(checked, 20)

    def test_limits(self):
        small = sm.ChangeSummary(self.conn, self.cs.rl, offset=0, loaded=self.cs.loaded, corpus=self.cs.corpus,
                                 limit={"rewrite": 2, "data": 1, "added": 1})
        over = 0
        for nd in small.nodes.values():
            self.assertLessEqual(len(nd.lists["rewrite"]), 2)
            self.assertLessEqual(len(nd.lists["data"]), 1)
            self.assertLessEqual(len(nd.lists["added"]), 1)
            over += len(nd.full["rewrite"]) > 2
        self.assertGreater(over, 0)
        lines = "\n".join(sm._section(small, small.nodes[next(hp for hp, nd in small.nodes.items()
                                                                if len(nd.full["rewrite"]) > 2)]))
        self.assertIn("列前 2，其余", lines)

    def test_limits_by_node(self):
        for hp in ("内容摘要", "第五部分货币政策趋势 > 二、"):
            nd = self.node(hp)
            for k in ("rewrite", "added", "deleted"):
                self.assertEqual(len(nd.lists[k]), len(nd.full[k]), (hp, k))
        world = self.node("第四部分宏观经济分析 > 一、")
        self.assertEqual([len(world.lists[k]) for k in ("rewrite", "added", "deleted", "data")], [3, 2, 2, 2])
        for sid in (30, 34, 560, 578, 594):
            self.assertIn(f"〔句 {sid} ", self.text)

    def test_size(self):
        self.assertLess(len(re.findall(r"[一-鿿]", self.text)), 15000)

    # ---- 断档、沉默：核心置顶，宽口径只写计数 ----
    def core(self, cs):
        return {e.info["item"]: e for nd in cs.nodes.values() for k in ("gap", "silent") for e in nd.full[k] if e.sig.core}

    def test_core_2026q3(self):
        got = self.core(self.cs)
        self.assertEqual({k: e.info["l"] for k, e in got.items()},
                         {"固定资产投资": 83, "境外动用人民币余额": 46, "食品价格": 16, "非食品价格": 13, "双边本币互换": 53,
                          "物价回升作为重要考量": 8})
        e = got["固定资产投资"]
        self.assertEqual((e.tag, e.item.olds, e.item.news), ("沉默·核心", [1075], [439]))
        self.assertIn("往回 83 期（2005Q4 起）", e.text)
        self.assertIn("上期「同比下降5.7%」 → 本期「其中知识产权产品投资同比增长9.3%」", e.text)
        self.assertIn("本期没有数值「非食品价格同比涨幅边际放缓」", got["非食品价格"].text)
        e = got["物价回升作为重要考量"]
        self.assertEqual((e.tag, e.ids), ("断档·核心", "1191（改写为 563）"))
        self.assertIn("〔句 563 ← 上期 1191〕", self.text)              # 断档里的改写照样列在改写里
        self.assertNotIn("〔上期 901〕", self.text)                    # 已列为断档的删除句不再列在删除里
        head = self.text.split("## 图例")[0]
        self.assertIn("核心信号（往回连续几期都有、本期没有）：沉默 固定资产投资 83 期", head)

    def test_broad_only_counted(self):
        """宽口径不列，只写计数；没有“确认”时只有核心。"""
        nd = self.node("第四部分宏观经济分析 > 二、")
        self.assertEqual([e.info["item"] for e in nd.lists["silent"]], ["固定资产投资", "食品价格", "非食品价格"])
        self.assertGreater(nd.candidates["沉默"], 0)
        self.assertRegex(self.text, r"- 宽口径另有候选：断档 \d+、沉默 \d+")
        self.assertNotIn("沉默a", self.text)
        listed = sum(len(nd.full[k]) for nd in self.cs.nodes.values() for k in ("gap", "silent"))
        broad = [s for s in self.cs.loaded.signals if s.broad and s.kind in ("gap", "silent")]
        self.assertEqual(listed + sum(sum(nd.candidates.values()) for nd in self.cs.nodes.values()), len(broad))

    def test_confirmed_listed(self):
        """筛过、复核通过的列为“确认”，排在核心后面。"""
        import copy
        ld = copy.deepcopy(self.cs.loaded)
        s = next(x for x in ld.signals if 1125 in x.old and x.kind == "silent")
        s.confirmed, s.reason = True, "顺差金额不报了"
        cs = sm.ChangeSummary(self.conn, self.cs.rl, offset=0, loaded=ld, corpus=self.cs.corpus)
        nd = next(nd for hp, nd in cs.nodes.items() if hp.startswith("第四部分宏观经济分析 > 二、"))
        e = nd.lists["silent"][-1]
        self.assertEqual((e.tag, e.item.olds), ("沉默·确认", [1125]))
        self.assertIn("顺差金额不报了", e.text)
        self.assertIn("本期没有数值「货物贸易稳健发展」", e.text)

    def test_merged_seasonal_tags(self):
        self.assertIn("可能并入句 563", self.find("deleted", old=1193)[0].text)
        self.assertEqual(self.cs.loaded.deleted[1182]["merged_to"], 24)
        self.assertNotIn("上期 1035", self.text)

    # ---- 2023Q4：房地产 ----
    def test_house_2023q4(self):
        got = self.core(self.house)
        self.assertEqual({k: e.info["l"] for k, e in got.items()},
                         {"70城房价": 60, "商品房销售额": 61, "个人住房贷款": 51, "商品房销售面积": 63, "房地产贷款": 42})
        nd = next(nd for hp, nd in self.house.nodes.items() if hp.startswith("第四部分宏观经济分析 > 二、"))
        blocks = {e.sig.clause: e.sig.l for e in nd.full["block"]}
        self.assertEqual(blocks["1.房地产行业"], 17)                   # 行业分析里每期都有的小节按正文处理
        self.assertEqual(len([e for e in nd.lists["silent"] if e.sig.core]), 5)
        self.assertNotIn("房地产行业", "".join(nd.old_units))
        text = "\n".join(sm._section(self.house, nd))
        self.assertIn("小节没了｜「1.房地产行业」往回 17 期（2019Q3 起，7 句）", text)
        self.assertIn("表格没了｜「表14 2023年1-9月全国房屋新开工、施工、竣工面积情况」往回 16 期（2019Q4 起）", text)     # 归到表所在的章节

    # ---- 改写、新增从新内容开始 ----
    def test_fresh_clauses(self):
        e = self.find("added", new=601)[0]
        self.assertIn("「依法按程序提供中央资金支持」（首次）", e.text)
        e = self.find("rewrite", new=577)[0]
        self.assertIn("从比较单一地参考贷款市场报价利率（LPR）定价向更加多元定价基准转型", e.text)
        self.assertIn("指导金融机构探索发放挂钩DR001的浮动利率贷款", e.text)
        e = self.find("rewrite", new=560)[0]
        self.assertIn("「努力完成全年经济社会发展目标任务」", e.text)
        self.assertNotIn("「努力完成全年经济社会发展目标任务」（首次）", e.text)     # 以前有过
        self.assertNotIn("全面贯彻落实", e.text)
        self.assertIn("[-适时-]{+继续+}", self.find("rewrite", new=578)[0].text)    # 没有新分句：字级差异

    def test_first_time_excludes_numbers(self):
        for k in ("rewrite", "added"):
            for e in self.cs.entries(k):
                for s, c, _sim in self.cs.fresh(e.item.news):
                    if self.cs.met.data_at(self.cs.new.period, s, c.start, c.end):
                        self.assertFalse(self.cs.first_time(s, c), c.raw)

    # ---- 专栏要点 ----
    def test_box_points(self):
        self.assertIn("〔句 131〕「四是在把国债和信用债、贷款等利率进行比较时需考虑税收因素。」", self.text)
        self.assertEqual(len(self.cs.points), 5)
        for u, sids in self.cs.points.items():
            self.assertIn("专栏", u)
            self.assertTrue(1 <= len(sids) <= sm.POINT_MAX, u)
            self.assertTrue(all(self.cs.new.sent_hp[s].startswith(u) for s in sids))

    # ---- 方向反转 ----
    def test_flips(self):
        for old, new in ((1112, 480), (1090, 456)):
            self.assertEqual([x.tag for x in self.find("flip", old=old, new=new)], ["数值反转"], (old, new))
        e = self.find("flip", old=1126, new=500)
        self.assertEqual(len(e), 1)
        self.assertIn("指标名不同", e[0].text)

    # ---- 节点 ----
    def test_node_part4_sec2(self):
        nd = self.node("第四部分宏观经济分析 > 二、")
        self.assertEqual([u.split(" > ")[-1] for u in nd.new_units], ["（七）行业分析"])
        self.assertEqual(sm._n_sent(self.cs.new, nd.new_units[0], self.cs.keep_new), 31)
        self.assertEqual(sum(sm._n_sent(self.cs.old, u, self.cs.keep_old) for u in nd.old_units), 35)
        self.assertEqual((nd.counts.get("added", 0), nd.counts.get("deleted", 0)), (8, 1))

    def test_node_part1_sec3_boxes(self):
        nd = self.node("第一部分货币信贷概况 > 三、")
        self.assertEqual([u.split(" > ")[-1][:3] for u in nd.new_units], ["专栏1", "专栏2"])
        self.assertTrue(nd.rot_items)
        self.assertFalse(any(e.item.rotating for lst in nd.full.values() for e in lst))
        boxed = {s for it in nd.rot_items for s in it.news}
        self.assertFalse(boxed & {s for it in nd.items for s in it.news})


if __name__ == "__main__":
    unittest.main()
