"""改写的规则提示（analysis/rewrite_hints.py）和 compare(show="hinted")。"""

import re
import unittest

from analysis import rewrite_hints as rh

POLICY = "第五部分货币政策趋势 > 二、下一阶段货币政策主要思路"


def rules(old, new, section=POLICY):
    old, new = ([old], [new]) if isinstance(old, str) else (old, new)
    return {h["rule"]: h["hint"] for h in rh.hints_for(old, new, section)}


class Grouping(unittest.TestCase):
    def test_split_and_merge_form_components(self):
        rows = [{"old": 734, "new": 150}, {"old": 735, "new": 150}, {"old": 1054, "new": 422},
                {"old": 1054, "new": 423}, {"old": 1, "new": 2}]
        keys = sorted(rh.group_key(c) for c in rh.components(rows))
        self.assertEqual(keys, ["1054>422+423", "1>2", "734+735>150"])

    def test_chain_joins_one_group(self):
        rows = [{"old": 1, "new": 10}, {"old": 2, "new": 10}, {"old": 2, "new": 11}]
        self.assertEqual([rh.group_key(c) for c in rh.components(rows)], ["1+2>10+11"])


class Hints(unittest.TestCase):
    def test_wording(self):
        self.assertIn("wording", rules("此外，继续常态化在香港发行人民币央行票据。", "继续常态化在香港发行人民币央行票据。"))
        self.assertIn("wording", rules("开展定向中期借贷便利（TMLF）操作。", "开展定向中期借贷便利操作。"))
        self.assertIn("wording", rules("四是加强绿色债券管理。", "加强绿色债券管理。"))
        self.assertIn("wording", rules("货币和信贷平稳增长。", "货币、信贷平稳增长。"))
        h = rules(["推动改革方案，防范金融风险，引导机构坚守定位。"], ["推动改革方案，防范金融风险。", "引导机构坚守定位。"])
        self.assertIn("拆分或合并", h["wording"])

    def test_wording_keeps_numbers(self):
        self.assertEqual(rules("利率为1.5%。", "利率为15%。"), {})

    def test_force_table(self):
        h = rules("适时开展执法检查。", "继续开展执法检查。")
        self.assertIn("适时 → 继续：约定为实质·条件时机", h["force"])
        self.assertIn("试点 → ∅：约定为实质·对象范围", rules("持续深化综合融资成本试点工作。", "持续深化综合融资成本工作。")["force"])
        self.assertIn("约定为措辞", rules("继续推进改革。", "持续推进改革。")["force"])
        # 两处改动不给约定表提示
        self.assertNotIn("force", rules("继续实施好适度宽松的货币政策。", "坚持实施好适度宽松的货币政策，营造适宜环境。"))
        # “适度宽松”里的“适度”是立场用语
        self.assertNotIn("force", rules("实施适度宽松的货币政策。", "实施合理宽松的货币政策。"))

    def test_force_on_situation_sentence_is_flagged(self):
        h = rules("新兴市场表现进一步分化。", "新兴市场表现分化。", "第四部分宏观经济分析 > 一、世界经济金融形势")
        self.assertIn("这里按形势或数据判断", h["force"])

    def test_flip(self):
        self.assertIn("下降 → 上涨", rules("CGPI同比下降1.1%。", "CGPI同比上涨2.1%。")["flip"])
        self.assertIn("低 → 高", rules("较同期限Shibor低2个基点。", "比同期限Shibor高1个基点。")["flip"])
        self.assertIn("维持 → 上调", rules("美联储维持利率不变。", "美联储上调利率25个基点。")["flip"])
        self.assertNotIn("flip", rules("提高资金效率。", "提升资金效率。"))

    def test_table_read_from_guideline(self):
        table = rh.force_table()
        self.assertGreaterEqual(len(table), 40)
        self.assertTrue(all(e["basis"] and "同上" not in e["basis"] for e in table))
        self.assertIn(("适时", "继续"), {(e["del"], e["ins"]) for e in table})


class GuidelineSamples(unittest.TestCase):
    def test_sample_count_and_format(self):
        text = rh.GUIDE.read_text(encoding="utf-8")
        samples = re.findall(r"^\s*- S(\d+) (.+)$", text, re.M)
        self.assertTrue(15 <= len(samples) <= 20, len(samples))
        for _, line in samples:
            self.assertEqual(line.count("｜"), 3, line)            # 新句号（旧句号）｜改了什么｜判为｜为什么
            self.assertRegex(line, r"^\d+(、\d+)*（\d+(、\d+)*）")


@unittest.skipUnless(__import__("os").environ.get("RAG_DB", "1") == "1", "需要本机数据库")
class WithDatabase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from rag import tools
        cls.tools = tools
        try:
            cls.conn = tools.connect()
        except Exception:
            raise unittest.SkipTest("连不上 policydb（policy_reader）")

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()

    def test_samples_readable(self):
        text = rh.GUIDE.read_text(encoding="utf-8")
        ids = {int(x) for line in re.findall(r"^\s*- S\d+ (\S+?)｜", text, re.M) for x in re.findall(r"\d+", line)}
        got = {r[0] for r in self.conn.execute("SELECT sentence_id FROM sentence WHERE sentence_id = ANY(%s)", (list(ids),))}
        self.assertEqual(ids - got, set())

    def test_hinted_show(self):
        out = self.tools.compare(self.conn, "2026Q3", show="hinted", limit=50)
        self.assertGreater(out["matched_rows"], 0)
        self.assertEqual(out["summary"]["hinted_rewrites"]["rows"], out["matched_rows"])
        imps = [it["importance"] for it in out["items"]]
        self.assertEqual(imps, sorted(imps, reverse=True))
        for it in out["items"]:
            self.assertEqual(it["type"].split("·")[0], "改写（待分类）")
            self.assertTrue(it["hints"][-1].startswith("规则提示，不是结论"))
            if "label" in it:                                # 有标签也不写进提示：标签来自模型判断，另列一项
                self.assertIn("模型 ", it["label"]["source"])
                self.assertFalse(any("已判" in h for h in it["hints"]))
        news = {it["new"]["sentence_id"] for it in out["items"]}
        self.assertTrue({274, 578, 480} <= news)
        self.assertTrue(any(it.get("group") == "917>314+315" for it in out["items"]))

    def test_no_label_shows(self):
        with self.assertRaises(self.tools.QueryError):
            self.tools.compare(self.conn, "2026Q3", show="substantive")
        out = self.tools.compare(self.conn, "2026Q3", show="unclassified", limit=5)
        self.assertNotIn("rewrite_labels", out["summary"])
        imps = [it["importance"] for it in out["items"]]
        self.assertEqual(imps, sorted(imps, reverse=True))

    def test_hints_on_other_series(self):
        out = self.tools.compare(self.conn, "2026Q3", against="yoy", show="hinted", limit=3)
        self.assertGreater(out["summary"]["hinted_rewrites"]["rows"], 0)
        self.tools.compare(self.conn, "2026Q3", series="pbc_mpc", show="hinted", limit=3)

    def test_pilot_not_imported(self):
        """试点标签（migrations/010，已由 011 删除）没有回到库里：rewrite_class 的 run 都来自标签文件，记了 run 名称和来源目录。"""
        for (params,) in self.conn.execute("SELECT params FROM annotation_run WHERE task = 'rewrite_class'").fetchall():
            self.assertTrue(params.get("run") and params.get("source"), params)


if __name__ == "__main__":
    unittest.main()
