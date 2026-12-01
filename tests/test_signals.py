"""信号（analysis/signals.py、presence.py、claims.py、blocks.py、signal_review.py、rag/signals.py、migrations/013）。

  纯函数：默认就跑。
  只读：连 policydb（policy_reader），信号在内存里现算，不写库；连不上就跳过。
  写库：设 SIGNAL_TEST_DB 才跑（要是有 pbc_mpr 几期数据的库，如 policydb_test5；不许是 policydb）。整个用例在一个事务里执行迁移、
    计算、查询，结束回滚，不留下任何东西。
"""

import json
import os
import re
import tempfile
import unittest
import unittest.mock
from collections import Counter
from pathlib import Path

from analysis import blocks, claims, presence, sections, signals
from analysis import signal_review as sr

REPO = Path(__file__).resolve().parent.parent
TEST_DB = os.environ.get("SIGNAL_TEST_DB")

# 严口径必须有（期次 → 核心项），不能有
MUST = {"2023Q2": {"房住不炒", "不将房地产作为短期刺激经济的手段"},
        "2023Q4": {"70城房价", "个人住房贷款", "商品房销售额", "商品房销售面积", "房地产贷款"},
        "2024Q2": {"社融增量同比", "人民币贷款新增同比"}, "2024Q3": {"实际使用外资"},
        "2025Q3": {"房地产开发投资", "人民币资本项目可兑换"}, "2026Q2": {"制造业投资", "基建投资"},
        "2026Q3": {"固定资产投资", "双边本币互换", "境外动用人民币余额", "物价回升作为重要考量"}}
NEVER = {"GDP", "M2", "M1", "CPI", "PPI", "进出口总额", "出口", "社消零售"}
NOT_IN = {"2026Q3": {"普惠小微贷款", "绿色贷款", "社融增量同比"}, "2018Q2": {"去杠杆"}, "2020Q4": {"PPI"}, "2024Q1": {"CPI"},
          "2019Q1": {"食品价格", "非食品价格"}}


class Pure(unittest.TestCase):
    def test_tables_load(self):
        items = presence.load_items()
        kinds = Counter(it.kind for it in items)
        self.assertEqual((kinds["indicator"], kinds["phrase"]), (51, 30))
        with self.assertRaises(ValueError):
            presence.indicator_item({"key": "x", "group": "g", "kind": "speed", "patterns": ["x"]})
        with self.assertRaises(ValueError):
            presence.indicator_item({"key": "x", "group": "g", "kind": "growth"})

    def item(self, key):
        return next(it for it in presence.load_items() if it.key == key)

    def test_where_not_counted(self):
        """逗号后先出现“其中”的不算报了总增速；分项不能冒充总量；利率的变化不是余额增速。"""
        for key, text in (("固定资产投资", "前三季度，全国固定资产投资（不含农户）33.4万亿元，其中知识产权产品投资同比增长9.3%。"),
                          ("固定资产投资", "民间固定资产投资同比增长4.6%。"),
                          ("制造业投资", "集成电路制造业投资分别增长55.6%。"),
                          ("制造业投资", "我国企业对制造业投资占对外投资总额的比重从12.1%上升为18.3%。"),
                          ("实际使用外资", "高技术产业实际使用外资2285.3亿元人民币，同比增长33.8%。"),
                          ("出口", "民营企业出口增长2.3%。"), ("进出口总额", "一般贸易进出口占进出口总额的比重为56%，比上年同期提高1.1个百分点。"),
                          ("个人住房贷款", "新发放个人住房贷款利率为3.69%，同比下降0.45个百分点。"),
                          ("个人住房贷款", "住户消费贷款（不含个人住房贷款）余额20.0万亿元，同比增长6.6%。"),
                          ("企业中长期贷款", "企（事）业单位中长期贷款比年初增加9.2万亿元，在全部企业贷款中占比达76.8%。"),
                          ("规上工业企业利润", "规模以上船舶工业企业利润总额同比增长187%。"),
                          ("食品价格", "食品价格同比降幅收窄。"), ("人民币贷款余额增速", "人民币贷款新增9.7万亿元，同比多增6440亿元。")):
            self.assertIsNone(self.item(key).find(text), (key, text))

    def test_where_counted(self):
        for key, text in (("固定资产投资", "全国固定资产投资（不含农户）22.6万亿元，同比下降5.7%。"),
                          ("制造业投资", "上半年，房地产开发投资、制造业投资同比增速分别为1.9%、-11.7%。"),
                          ("商品房销售面积", "全年全国商品房销售面积同比基本持平，销售额同比增长6.5%。"),
                          ("商品房销售额", "全年全国商品房销售面积同比基本持平，销售额同比增长6.5%。"),
                          ("住户贷款", "住户贷款增速高位有所放缓，6月末为23.9%。"), ("企业中长期贷款", "新增中长期贷款4.0万亿元，同比多增2096亿元。"),
                          ("社融增量同比", "全年增量为19.26万亿元，比上年少3.14万亿元。"), ("M1", "狭义货币供应量（M1）余额为66.1万亿元，同比减少5.0%。"),
                          ("CPI", "一季度，居民消费价格指数（CPI）同比持平。"), ("税收收入", "税收收入8.6万亿元，扣除留抵退税因素后增长0.9%。"),
                          ("一般公共预算收入", "全国财政收入94305.95亿元，同口径1同比增长9.8%。"),
                          ("PPI", "PPI主要在负值区间运行，全年呈“U”型走势，同比下降1.8%。")):
            self.assertIsNotNone(self.item(key).find(text), (key, text))

    def test_names(self):
        def names(text, literal, metric=""):
            return claims.names(text, text.index(literal), metric)
        self.assertEqual(names("广义货币供应量（M2）余额为349万亿元，同比增长7.1%。", "7.1")[0], "M2")        # 没有主语：借前一分句
        self.assertEqual(names("科技贷款、绿色贷款、普惠贷款分别同比增长12.0%、13.0%。", "12.0")[:3], ["科技贷款", "绿色贷款", "普惠贷款"])
        self.assertIn("CPI", names("居民消费价格指数（CPI）同比上涨0.9%。", "0.9"))
        self.assertEqual(names("社会消费品商品和服务零售总额36.6万亿元，同比增长3.5%。", "3.5")[0], "社消零售")
        self.assertEqual(names("规模以上工业企业利润同比增长18.8%。", "18.8")[0], "规上工业企业利润")
        self.assertEqual(names("春节因素推动食品价格上涨7.0%。", "7.0")[0], "食品价格")
        self.assertEqual(names("食品价格涨幅由负转正，由二季度下降2.3%转为三季度上涨2.0%。", "2.3")[0], "食品价格")
        self.assertEqual(names("全国财政支出13.6万亿元，同口径同比增长12.5%。", "12.5")[0], "财政支出")
        self.assertNotIn("增速", names("增速比上年同期高0.5个百分点。", "0.5"))

    def test_measure(self):
        for kind, basis, want in (("growth", "同比", "growth"), ("flow_diff", "同比", "flow"), ("level", "比上年同期", "flow"),
                                  ("stock", None, "level"), ("delta", None, "delta"), ("tenor", None, None), ("share", None, None)):
            self.assertEqual(claims.measure(kind, basis), want, (kind, basis))

    def test_table_names(self):
        for a, b in (("表1 0 201 6年第三季度利率衍生产品交易情况", "利率衍生产品交易情况"),
                     ("表12016年3月末社会融资规模存量", "社会融资规模存量"), ("表13主要发达经济体宏观经济金融指标", "主要发达经济体宏观经济金融指标"),
                     ("表11 2026年第三季度利率互换（含标准利率互换）交易情况", "利率互换交易情况"),
                     ("表4 2023年1～9月金融机构人民币贷款利率区间占比", "金融机构人民币贷款利率区间占比")):
            self.assertEqual(blocks.table_name(a), b)

    def test_searchable_names(self):
        for names, want in ((["货物贸易顺差", "货物贸易"], ["货物贸易顺差"]), (["利润", "锂电池相关上市企业营收利润"], ["锂电池相关上市企业营收利润"]),
                            (["人民币住户贷款", "住户贷款"], ["人民币住户贷款", "住户贷款"]), (["出口"], ["出口"]),
                            (["利率期权交易共计成交646笔", "利率期权交"], ["利率期权交易共计成交646笔", "利率期权交"])):
            self.assertEqual(sr.searchable(names), want)

    def test_strict_cut(self):
        self.assertEqual([signals.strict_cut(n) for n in (10, 12, 13, 18, 19, 40)], [96, 96, 90, 90, 82, 82])

    def test_key_stable(self):
        a = signals.Signal("gap", {"clause"}, "2026Q3", "2026Q2", old=[2, 1], disc=("clause", 5))
        b = signals.Signal("gap", {"clause", "core"}, "2026Q3", "2026Q2", old=[1, 2], disc=("clause", 5), l=9, excerpt="x")
        self.assertEqual(a.key, b.key)                                        # 方法、期数、片段变了，键不变
        for kw in ({"old": [1]}, {"disc": ("clause", 6)}, {"kind": "silent"}, {"period": "2026Q2"}):
            c = signals.Signal(**{"kind": "gap", "methods": {"clause"}, "period": "2026Q3", "base_period": "2026Q2", "old": [1, 2],
                                  "disc": ("clause", 5), **kw})
            self.assertNotEqual(a.key, c.key, kw)

    def test_verdict_format(self):
        row = {"signal_key": "0" * 20, "verdict": "gone", "aliases": ["固投"], "evidence": [], "importance": 2, "reason": "总增速不报了"}
        self.assertEqual(sr.check_row(row), [])
        for kw, want in (({"aliases": []}, "必须列出"), ({"verdict": "lost"}, "verdict"), ({"verdict": []}, "verdict"),
                         ({"verdict": "moved"}, "必须给本期句编号"),
                         ({"evidence": ["12"]}, "evidence"), ({"importance": 3}, "importance"), ({"importance": True}, "importance"),
                         ({"reason": "字" * 31}, "超过"), ({"reason": ""}, "不能为空"), ({"signal_key": "x"}, "signal_key"),
                         ({"aliases": ["固"]}, "aliases"), ({"note": 1}, "多了")):
            self.assertIn(want, "\n".join(sr.check_row({**row, **kw})), kw)
        head = {"annotator": "m", "series": "pbc_mpr", "period": "2026Q3", "base_period": "2026Q2", "against": "prev",
                "program": signals.PROGRAM, "run": "r", "batch": "01", "created": "2026-11-24T00:00:00+00:00"}
        self.assertEqual(sr.check_header(head, "r"), [])
        for kw, want in (({"run": "x"}, "目录名"), ({"program": "v0"}, "规则版本"), ({"created": "昨天"}, "ISO")):
            self.assertIn(want, "\n".join(sr.check_header({**head, **kw}, "r")), kw)

    def test_presence_filters(self):
        from datetime import date

        from rag.signals import signals as query
        from rag.tools import QueryError

        conn = unittest.mock.Mock()
        conn.execute.return_value.fetchone.return_value = ("signal_status",)
        conn.execute.return_value.fetchall.side_effect = [
            [("indicator", "制造业投资"), ("indicator", "固定资产投资")],
            [("2026Q3", False, [], "")],
            [("2026Q3", False, [], "")],
        ]
        args = dict(mode="presence", contains="固定资产投资|制造业", period="2026Q3", period_from="2026Q1")
        actual = query(conn, **args, as_of="2026-11-24")
        self.assertEqual([x["item"] for x in actual["items"]], ["固定资产投资", "制造业投资"])
        for call in conn.execute.call_args_list[-2:]:
            self.assertEqual(call.args[1][2:], (date(2026, 7, 1),) * 4 + (date(2026, 11, 24),) * 2)
        with self.assertRaisesRegex(QueryError, "as_of"):
            query(conn, **args, as_of="坏日期")

    def test_query_status_checks_parameters(self):
        from rag.signals import status_of

        conn = unittest.mock.Mock()
        conn.execute.return_value.fetchone.side_effect = [
            ("signal_status",), (signals.PROGRAM, signals.params("旧标签")),
            ("signal_status",), (signals.PROGRAM, signals.params("")),
        ]
        with unittest.mock.patch("rag.signals.comparison_labels", return_value={}):
            self.assertIn("已变更", status_of(conn, 42))
            self.assertIsNone(status_of(conn, 42))

    def test_export_preserves_existing_batches_on_error(self):
        rows = [{"base_period": "2026Q2"}] * 2
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            old = out / "pbc_mpr_2026Q3_vs_2026Q2__broad__01.jsonl"
            old.write_text("上一版", encoding="utf-8")
            with unittest.mock.patch.object(sr, "fetch", return_value=rows), unittest.mock.patch.object(sr, "Evidence") as evidence:
                with self.assertRaisesRegex(SystemExit, "batch"):
                    sr.export(None, "2026Q3", batch=0, out=out)
                evidence.return_value.of.side_effect = [{}, RuntimeError("无法读取证据")]
                with self.assertRaisesRegex(RuntimeError, "无法读取证据"):
                    sr.export(None, "2026Q3", batch=1, out=out)
                self.assertEqual(list(out.iterdir()), [old])
                self.assertEqual(old.read_text(encoding="utf-8"), "上一版")
                evidence.return_value.of.side_effect = None
                evidence.return_value.of.return_value = {"signal_key": "abc"}
                self.assertEqual(sr.export(None, "2026Q3", batch=2, out=out), [old])
                self.assertEqual(len(old.read_text(encoding="utf-8").splitlines()), 2)


@unittest.skipUnless(os.environ.get("RAG_DB", "1") == "1", "需要本机数据库")
class WithReader(unittest.TestCase):
    """只读 policydb，在内存里算。不读库里的改写标签：结果不随标注入库变化；label 方法在 test_rewrite_labels 里用样例标签测。"""

    @classmethod
    def setUpClass(cls):
        from rag import tools
        from tests import memory_signals as mem
        try:
            cls.conn = tools.connect()
        except Exception:
            raise unittest.SkipTest("连不上 policydb（policy_reader）")
        cls.eng = mem.engine(cls.conn)
        with unittest.mock.patch("analysis.signals.comparison_labels", return_value={}):
            cls.res = {p: cls.eng.compute(*cls.eng.comparison(p)) for p in ("2026Q3", "2023Q4", "2026Q2")}

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()

    def core(self, period):
        pr, b = self.eng.presence, self.eng.corpus.prev(period)
        return {key for kind, key in pr.items if not pr.hit(kind, key, period).present and pr.run(kind, key, b) >= signals.N_RUN}

    def test_every_item_hits(self):
        for (kind, key) in self.eng.presence.items:
            self.assertTrue(any(self.eng.presence.hit(kind, key, p).present for p in self.eng.corpus.periods), key)

    def test_core_acceptance(self):
        for p, want in MUST.items():
            self.assertEqual(want - self.core(p), set(), p)
        for p, never in NOT_IN.items():
            self.assertEqual(never & self.core(p), set(), p)
        for p in self.eng.corpus.periods:
            if p >= signals.FIRST_PERIOD:
                self.assertEqual(NEVER & self.core(p), set(), p)
        self.assertEqual(self.eng.presence.run("indicator", "固定资产投资", "2026Q2"), 83)

    def test_abroad_not_counted(self):
        """2018Q2 的“国际经济金融形势”一节里美国核心 CPI 不算。"""
        self.assertFalse(self.eng.presence.hit("indicator", "核心CPI", "2018Q2").present)

    def test_heading_counts_for_phrases(self):
        h = self.eng.presence.hit("phrase", "市场化利率形成和传导机制", "2026Q3")
        self.assertTrue(h.present and h.excerpt.startswith("标题：") and not h.sids)

    def strict(self, period):
        return {s.item_key for s in self.res[period].signals if signals.is_strict(s) and s.item_key}

    def test_merge_methods(self):
        """同一件事合成一条，methods 记下几种方法；核心事件在信号里一条不少。"""
        for p in self.res:
            self.assertEqual(self.strict(p), self.core(p))
        s = next(s for s in self.res["2026Q3"].signals if s.item_key == "固定资产投资")
        self.assertEqual((s.methods, s.old, s.new, s.l, s.first_period), ({"core", "claim", "group"}, [1075], [439], 83, "2005Q4"))
        s = next(s for s in self.res["2026Q3"].signals if s.item_key == "物价回升作为重要考量")
        self.assertEqual((s.methods, s.old, s.clause), ({"core", "clause"}, [1191], "把促进经济稳定增长、物价合理回升作为货币政策的重要考量"))
        self.assertEqual(s.group_key, "1191>563")
        for p in self.res:
            keys = [s.key for s in self.res[p].signals]
            self.assertEqual(len(keys), len(set(keys)), p)

    def test_broad_acceptance(self):
        broad = [s for s in self.res["2026Q3"].signals if signals.broad_by(s)]
        silent = {o for s in broad if s.kind == "silent" for o in s.old}
        self.assertTrue({1125, 1126} <= silent)
        sec = {s.clause: s.l for s in self.res["2023Q4"].signals if s.kind == "section" and signals.broad_by(s)}
        self.assertEqual(sec["1.房地产行业"], 17)
        self.assertLess(len(broad), 160)

    def test_moved_not_broad(self):
        """挪到别处的存着，不因为 group 进宽口径：854 → 229、851 → 21。"""
        for old, to in ((854, 229), (851, 21)):
            got = [s for s in self.res["2026Q3"].signals if old in s.old and s.kind == "silent"]
            self.assertTrue(got)
            self.assertEqual({(s.detail["group"]["fate"], s.moved_to) for s in got if "group" in s.detail}, {("moved", to)})
            self.assertFalse(any("group" in signals.broad_by(s) for s in got))

    def test_lasting_rotation(self):
        c = self.eng.corpus
        self.assertEqual(c.lasting("2023Q3"), frozenset({"房地产行业"}))
        self.assertEqual(c.lasting("2023Q4"), frozenset())

    def test_no_future(self):
        """只给 2023Q4 和往期的数据，信号不变。"""
        e = signals.Engine(self.conn, until="2023Q4")
        self.assertEqual(e.corpus.periods[-1], "2023Q4")
        got = e.compute(*e.comparison("2023Q4"))
        a = {s.key: (s.l, s.k, s.l_strict, sorted(s.methods), s.in_mpc) for s in got.signals}
        b = {s.key: (s.l, s.k, s.l_strict, sorted(s.methods), s.in_mpc) for s in self.res["2023Q4"].signals}
        self.assertEqual(a, b)

    def test_drop_is_in_memory(self):
        e, p = self.eng, "2026Q3"
        sids = set(e.presence.hit("indicator", "CPI", p).sids)
        o = e.overlay(p, sids)
        self.assertFalse(o.presence.hit("indicator", "CPI", p).present)
        self.assertTrue(e.presence.hit("indicator", "CPI", p).present)
        r = o.compute(*o.comparison(p))
        hit = [s for s in r.signals if s.item_key == "CPI"]
        self.assertEqual(len(hit), 1)
        self.assertTrue(signals.broad_by(hit[0]) - {"core"})                   # 不靠核心层也抓得到

    # ---- 证据和复核（信号行由内存里的结果造） ----
    def row(self, s):
        r = {c: getattr(s, c, None) for c in sr.ROW_COLS}
        r.update(signal_key=s.key, methods=sorted(s.methods), old_sentence_ids=s.old, new_sentence_ids=s.new, compare_type="prev",
                 series="pbc_mpr")
        return r

    def pick(self, old, kind="silent", period="2026Q3"):
        return self.row(next(s for s in self.res[period].signals if old in s.old and s.kind == kind and signals.broad_by(s)))

    def test_evidence(self):
        ev = sr.Evidence(self.conn)
        d = ev.of(self.pick(1075))
        self.assertEqual(d["old"][0]["sentence_id"], 1075)
        self.assertEqual([x["sentence_id"] for x in d["paired"]], [439])
        self.assertEqual(Counter(x["how"] for x in d["near"]), {"字面": 2, "句向量": 1})
        self.assertIn(439, [x["sentence_id"] for x in d["near"]])
        self.assertIn(439, [x["sentence_id"] for x in d["same_name"]])
        self.assertEqual([x["period"] for x in d["history"]], self.eng.corpus.back("2026Q2", 8))
        self.assertTrue(all(x["present"] for x in d["history"]))
        self.assertTrue(json.dumps(d, ensure_ascii=False))

    def test_check(self):
        ck = sr.Checker(self.conn)
        v = lambda verdict, aliases=(), evidence=(): {"verdict": verdict, "aliases": list(aliases), "evidence": list(evidence)}     # noqa: E731
        fai, words = self.pick(1075), self.pick(1125)
        self.assertEqual(ck.check(fai, v("gone", ["全国固定资产投资", "固投"]))[0], "pass")
        st, why = ck.check(fai, v("gone", ["高技术产业投资"]))                    # 别名在本期还报着：驳回，附句子
        self.assertEqual(st, "rejected")
        self.assertIn("440", why)
        self.assertEqual(ck.check(words, v("qualitative", evidence=[495]))[0], "pass")
        self.assertEqual(ck.check(words, v("qualitative", evidence=[500]))[0], "rejected")       # 有数值
        self.assertEqual(ck.check(words, v("moved", evidence=[1125]))[0], "rejected")            # 不是本期的句子
        self.assertEqual(ck.check(words, v("not_comparable"))[0], "pass")
        # “货物贸易”“服务贸易”在本期到处都有，要搜的是顺差、逆差
        self.assertEqual(ck.check(words, v("gone", ["货物贸易顺差", "贸易顺差"])), ("pass", ""))
        services = self.row(next(s for s in self.res["2026Q3"].signals if 1126 in s.old and s.metric_names[:1] == ["服务贸易逆差"]))
        self.assertEqual(ck.check(services, v("gone", ["服务贸易逆差", "服务逆差"])), ("pass", ""))
        ppirm = self.row(next(s for s in self.res["2026Q3"].signals if 1112 in s.old and "PPIRM" in s.metric_names))
        st, why = ck.check(ppirm, v("gone", ["工业生产者购进价格"]))
        self.assertEqual(st, "rejected")
        self.assertIn("句 479", why)
        gap = self.pick(1191, "gap")
        self.assertEqual(ck.check(gap, v("gone", ["物价合理回升作为考量"]))[0], "pass")
        self.assertEqual(ck.check(gap, v("gone", ["预期目标相匹配"]))[0], "rejected")
        sec = self.row(next(s for s in self.res["2023Q4"].signals if s.kind == "section" and s.clause == "1.房地产行业"))
        self.assertEqual(ck.check(sec, v("gone", ["房地产业"]))[0], "pass")
        self.assertEqual(ck.check(sec, v("gone", ["机械工业"]))[0], "rejected")


@unittest.skipUnless(TEST_DB, "设 SIGNAL_TEST_DB（如 policydb_test5，不能是 policydb）才跑写库的测试")
class WithWritableDb(unittest.TestCase):
    """一个事务里执行迁移、计算、查询，结束回滚。"""

    @classmethod
    def setUpClass(cls):
        import psycopg
        if TEST_DB == "policydb":
            raise AssertionError("测试不许用正式库 policydb")
        cls.conn = psycopg.connect(dbname=TEST_DB)
        cls.addClassCleanup(cls.conn.close)
        cls.addClassCleanup(cls.conn.rollback)
        for name in ("012_rewrite_label.sql", "013_change_signal.sql"):
            text = (REPO / "migrations" / name).read_text(encoding="utf-8")
            cls.conn.execute("\n".join(x for x in text.split("\n") if x.strip() not in ("BEGIN;", "COMMIT;")))
        for table in ("change_signal", "signal_status", "signal_verdict"):       # 在事务里清空，结束回滚
            cls.conn.execute(f"DELETE FROM {table}")
        cls.period = signals.targets(cls.conn)[-1][1]
        cls.log: list[str] = []
        signals.run(cls.conn, period=cls.period, log=cls.log.append)
        cls.cid = next(c for c, p, _b, t in signals.targets(cls.conn, cls.period) if t == "prev")

    def one(self, q, *args):
        return self.conn.execute(q, args).fetchone()

    def rows(self):
        return self.conn.execute(f"SELECT {', '.join(signals._COLS)} FROM change_signal WHERE comparison_id = %s ORDER BY signal_key",
                                 (self.cid,)).fetchall()

    def setUp(self):
        self.conn.execute("SAVEPOINT t")
        self.addCleanup(self.conn.execute, "ROLLBACK TO SAVEPOINT t")

    def test_run_idempotent(self):
        before = self.rows()
        self.assertGreater(len(before), 100)
        log: list[str] = []
        self.assertEqual(signals.run(self.conn, period=self.period, log=log.append), 0)            # 增量：没有要算的
        self.assertEqual(signals.run(self.conn, recompute=True, period=self.period, log=log.append), 2)     # 相邻期、同比
        self.assertEqual(self.rows(), before)                                                     # 重算：键和内容都不变

    def test_only_this_period(self):
        self.assertEqual(self.conn.execute("SELECT DISTINCT period FROM change_signal_v").fetchall(), [(self.period,)])

    def test_stale_when_table_changes(self):
        self.conn.execute("UPDATE signal_status SET params = params || '{\"fingerprint\": \"old\"}' WHERE comparison_id = %s", (self.cid,))
        self.assertIn("补算", "\n".join(x for x in signals.status(self.conn) if x.startswith(self.period)))
        self.assertEqual(signals.run(self.conn, period=self.period, log=lambda _x: None), 1)

    def test_views_match_python(self):
        """视图的门槛和 signals.is_strict / broad_by 一致。"""
        eng = signals.Engine(self.conn)
        r = eng.compute(*eng.comparison(self.period))
        get = lambda v: {x[0] for x in self.conn.execute(f"SELECT signal_key FROM {v} WHERE comparison_id = %s", (self.cid,))}      # noqa: E731
        self.assertEqual(get("signal_strict"), {s.key for s in r.signals if signals.is_strict(s)})
        self.assertEqual(get("signal_broad"), {s.key for s in r.signals if signals.broad_by(s)})
        self.assertEqual(get("signal_confirmed"), get("signal_strict"))

    def verdict(self, where, verdict="gone", check="pass"):
        run = self.one("INSERT INTO annotation_run (task, annotator, params) VALUES ('signal_review', 'm', '{\"run\": \"r\"}') RETURNING run_id")[0]
        key = self.one(f"SELECT signal_key FROM signal_broad WHERE comparison_id = %s AND {where} ORDER BY signal_key LIMIT 1", self.cid)[0]
        self.conn.execute("""INSERT INTO signal_verdict (run_id, signal_key, verdict, check_status, reason) VALUES (%s, %s, %s, %s, '理由')""",
                          (run, key, verdict, check))
        return key

    def test_confirmed_and_recompute(self):
        """判 gone 而且复核通过的进确认档；重算以后判断还接得上。"""
        key = self.verdict("kind = 'silent' AND NOT ('core' = ANY(methods))")
        bad = self.verdict("kind = 'gap' AND NOT ('core' = ANY(methods))", check="rejected")
        got = {x[0] for x in self.conn.execute("SELECT signal_key FROM signal_confirmed WHERE comparison_id = %s", (self.cid,))}
        self.assertIn(key, got)
        self.assertNotIn(bad, got)
        signals.run(self.conn, recompute=True, period=self.period, log=lambda _x: None)
        self.assertEqual(self.one("SELECT verdict, check_status FROM change_signal_v WHERE signal_key = %s", key), ("gone", "pass"))
        self.assertIn(key, {x[0] for x in self.conn.execute("SELECT signal_key FROM signal_confirmed WHERE comparison_id = %s", (self.cid,))})

    def test_cascade(self):
        self.conn.execute("DELETE FROM comparison WHERE comparison_id = %s", (self.cid,))
        self.assertEqual(self.one("SELECT count(*) FROM change_signal WHERE comparison_id = %s", self.cid), (0,))
        self.assertEqual(self.one("SELECT count(*) FROM signal_status WHERE comparison_id = %s", self.cid), (0,))

    def test_no_half_write(self):
        """写到一半出错：这组对比还是原来那套。"""
        before = self.rows()
        eng = signals.Engine(self.conn)
        r = eng.compute(*eng.comparison(self.period))
        r.signals[-1].kind = "nonsense"
        with self.assertRaises(Exception):
            signals.write(self.conn, r)
        self.assertEqual(self.rows(), before)

    def test_reader_cannot_write(self):
        import psycopg
        self.conn.execute("SET LOCAL ROLE policy_reader")
        self.assertGreater(self.one("SELECT count(*) FROM signal_broad")[0], 0)
        self.assertGreater(self.one("SELECT count(*) FROM signal_presence")[0], 0)
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            self.conn.execute("DELETE FROM change_signal")

    def test_query_function(self):
        from rag.signals import signal_evidence
        from rag.signals import signals as query
        from rag.tools import QueryError
        a = query(self.conn, period=self.period)
        self.assertEqual(a["scope"], "strict")
        self.assertEqual(a["total"], self.one("SELECT count(*) FROM signal_strict WHERE period = %s AND compare_type = 'prev'", self.period)[0])
        b = query(self.conn, period=self.period, scope="broad", limit=2)
        self.assertGreater(b["total"], a["total"])
        self.assertEqual(b["next_offset"], 2)
        c = query(self.conn, period=self.period, scope="broad", limit=2, offset=2)
        self.assertFalse({x["signal_key"] for x in b["items"]} & {x["signal_key"] for x in c["items"]})
        self.assertIn("还没筛过", "".join(query(self.conn, period=self.period, scope="confirmed")["note"]))
        with self.assertRaisesRegex(QueryError, "宽口径不能统计"):
            query(self.conn, scope="broad", mode="count")
        n = query(self.conn, mode="count")["periods"]
        self.assertEqual([x["period"] for x in n], [self.period])
        self.assertEqual(query(self.conn, as_of="2000-01-01")["total"], 0)
        for kw in ({"scope": "all"}, {"kind": "x"}, {"methods": "x"}, {"mode": "x"}, {"against": "x"}, {"as_of": "x"}, {"mode": "presence"},
                   {"mode": "presence", "contains": "没有这个"}, {"series": "pbc_mpc"}):
            with self.assertRaises(QueryError, msg=kw):
                query(self.conn, **kw)
        p = query(self.conn, mode="presence", contains="双边本币互换")["items"][0]
        self.assertEqual(p["periods"][-1]["period"], self.period)
        kinds = query(self.conn, period=self.period, scope="broad", kind="gap|section", limit=50)["items"]
        self.assertTrue({x["kind"] for x in kinds} <= {"断档", "小节没了"})
        only = query(self.conn, period=self.period, scope="broad", methods="topic", limit=50)["items"]
        self.assertTrue(all("topic" in x["methods"] for x in only))
        self.assertEqual(signal_evidence(self.conn, b["items"][0]["signal_key"])["signal_key"], b["items"][0]["signal_key"])
        with self.assertRaises(QueryError):
            signal_evidence(self.conn, "nope")

    def test_not_computed(self):
        from rag.signals import signals as query
        from rag.signals import status_of
        self.conn.execute("DELETE FROM signal_status WHERE comparison_id = %s", (self.cid,))
        self.assertIn("还没算", status_of(self.conn, self.cid))
        self.assertIn("还没算", "".join(query(self.conn, period=self.period)["note"]))
        self.assertIn("不在范围内", "".join(query(self.conn, period="2012Q1")["note"]))
        self.conn.execute("UPDATE signal_status SET program = 'signals_v0'")
        yoy = next(c for c, _p, _b, t in signals.targets(self.conn, self.period) if t == "yoy")
        self.assertIn("旧规则", status_of(self.conn, yoy))

    def test_summary_from_db(self):
        """读库渲染的摘要和内存里的结果渲染的一样。"""
        from rag import docfiles
        from rag import summary as sm
        with tempfile.TemporaryDirectory() as tmp:
            got = docfiles.prepare_comparison(self.conn, self.period, out_dir=Path(tmp))
            a = Path(got["files"]["summary"]["path"]).read_text(encoding="utf-8")
        eng = signals.Engine(self.conn)
        mem = sm.from_result(eng.compute(*eng.comparison(self.period)))
        with unittest.mock.patch.object(sm, "load_signals", lambda c, cid: mem), tempfile.TemporaryDirectory() as tmp:
            got = docfiles.prepare_comparison(self.conn, self.period, out_dir=Path(tmp))
            b = Path(got["files"]["summary"]["path"]).read_text(encoding="utf-8")
        strip = lambda t: re.sub(r"生成：[\d\- :]+", "", t)                                       # noqa: E731
        self.assertEqual(strip(a), strip(b))

    def test_review_ingest(self):
        """判断文件：格式错的整份跳过，驳回的记 rejected，重复运行不重复写。"""
        rows = sr.fetch(self.conn, "comparison_id = %s AND kind = 'silent' AND old_sentence_ids <> '{}'", (self.cid,), "signal_broad")[:3]
        head = {"annotator": "m1", "series": "pbc_mpr", "period": self.period, "base_period": rows[0]["base_period"], "against": "prev",
                "program": signals.PROGRAM, "run": "try1", "batch": "01", "created": "2026-11-24T00:00:00+00:00"}
        line = lambda r, **kw: {"signal_key": r["signal_key"], "verdict": "not_comparable", "aliases": [], "evidence": [],     # noqa: E731
                                "importance": 0, "reason": "抽取错", **kw}
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "try1"
            (d / "verdicts").mkdir(parents=True)
            dump = lambda name, recs: (d / "verdicts" / name).write_text(                                                # noqa: E731
                "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in recs), encoding="utf-8")
            dump("a.jsonl", [head, line(rows[0]), line(rows[1], verdict="moved", evidence=[1], reason="乱写的句号")])
            dump("bad.jsonl", [head, line(rows[2], verdict="gone")])
            out = sr.ingest(self.conn, d)
            self.assertEqual((out["files"], out["skipped"], out["written"], out["rejected"]), (2, 1, 2, 1))
            again = sr.ingest(self.conn, d)
            self.assertEqual((again["written"], again["existing"], again["run_id"]), (0, 2, out["run_id"]))
            dump("gone.jsonl", [head, line({"signal_key": "f" * 20})])
            self.assertIn("信号不存在", "\n".join(sr.report(sr.read_run(self.conn, d))))
        self.assertEqual(self.one("SELECT check_status FROM signal_verdict WHERE signal_key = %s", rows[1]["signal_key"]), ("rejected",))

    def test_migration_repeatable(self):
        n = self.one("SELECT count(*) FROM change_signal")
        text = (REPO / "migrations" / "013_change_signal.sql").read_text(encoding="utf-8")
        self.conn.execute("\n".join(x for x in text.split("\n") if x.strip() not in ("BEGIN;", "COMMIT;")))
        self.assertEqual(self.one("SELECT count(*) FROM change_signal"), n)


if __name__ == "__main__":
    unittest.main()
