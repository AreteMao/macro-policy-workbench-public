"""原文文件（rag/docfiles.py）：全文、摘录、对照稿。写到临时目录，不碰 rag/output/。"""

import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path

from rag import docfiles as df


def strip_gen(text: str) -> str:
    """去掉生成时间（第一次生成的时间不同，其余应当逐字相同）。"""
    return re.sub(r"生成：\d{4}-\d\d-\d\d \d\d:\d\d", "生成：…", text)


class Pure(unittest.TestCase):
    def test_merge_adjacent(self):
        items = [("A", 1, 10), ("A", 2, 11), ("A", 4, 13), ("B", 5, 20), ("B", 5, 20), ("B", 6, 21), ("C", 7, 30)]
        spans = df.merge_adjacent(items)
        self.assertEqual([[x[1] for x in s] for s in spans], [[1, 2], [4], [5, 6], [7]])
        self.assertEqual(df.merge_adjacent([("A", 3, 1), ("B", 4, 2)]), [[("A", 3, 1)], [("B", 4, 2)]])

    def test_md_table(self):
        out = df.md_table(" | 9月末 | 前三季度\n存量 | 同比 | 增量\n社融 | 468.17 | 7.1 | 274588")
        self.assertEqual(out[1], "|---|---|---|---|")
        self.assertEqual(out[0], "|  | 9月末 | 前三季度 |  |")
        self.assertTrue(all(line.count("|") == 5 for line in out))

    def test_est_tokens(self):
        self.assertEqual(df.est_tokens("货币政策，abc def"), 5 + 2)

    def test_write_reuses_same_content(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            path = tmp / "x" / "a.md"
            a = df._write(path, "doc", "t", ["# 标题", f"- 生成：{df.GEN}", "正文"])
            first = path.read_text(encoding="utf-8")
            b = df._write(path, "doc", "t", ["# 标题", f"- 生成：{df.GEN}", "正文"])
            self.assertEqual((a["reused"], b["reused"]), (False, True))
            self.assertEqual(path.read_text(encoding="utf-8"), first)
            self.assertNotIn(df.GEN, first)
            c = df._write(path, "doc", "t", ["# 标题", f"- 生成：{df.GEN}", "改过的正文"])
            self.assertFalse(c["reused"])
            self.assertEqual(c["lines"], 4)
        finally:
            shutil.rmtree(tmp)


@unittest.skipUnless(os.environ.get("RAG_DB", "1") == "1", "需要本机数据库")
class WithDatabase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from rag import tools
        cls.tools = tools
        try:
            cls.conn = tools.connect()
        except Exception:
            raise unittest.SkipTest("连不上 policydb（policy_reader）")
        cls.tmp = Path(tempfile.mkdtemp())
        cls.pc = df.prepare_comparison(cls.conn, "2026Q3", out_dir=cls.tmp)
        cls.red = Path(cls.pc["files"]["redline"]["path"]).read_text(encoding="utf-8").split("\n")
        cls.body = cls.red.index("---")                                    # 文件头、图例、目录之后是正文
        cls.new = Path(cls.pc["files"]["new"]["path"]).read_text(encoding="utf-8").split("\n")
        cls.old = Path(cls.pc["files"]["old"]["path"]).read_text(encoding="utf-8").split("\n")

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        shutil.rmtree(cls.tmp)

    def idx(self, pattern: str, lines=None) -> int:
        """pattern 在正文里只出现一次，返回行下标。默认查对照稿正文（跳过图例和目录）。"""
        start = self.body if lines is None else 0
        lines = self.red if lines is None else lines
        hits = [i for i, line in enumerate(lines) if pattern in line and i >= start]
        self.assertEqual(len(hits), 1, f"{pattern!r} 出现 {len(hits)} 次")
        return hits[0]

    # ---- 确定性、复用 ----
    def test_render_deterministic(self):
        other = Path(tempfile.mkdtemp())
        try:
            pc = df.prepare_comparison(self.conn, "2026Q3", out_dir=other)
            for k in ("redline", "new", "old"):
                a = Path(self.pc["files"][k]["path"]).read_text(encoding="utf-8")
                b = Path(pc["files"][k]["path"]).read_text(encoding="utf-8")
                self.assertEqual(strip_gen(a), strip_gen(b), k)
                self.assertEqual(a.split("\n")[0], b.split("\n")[0], k)     # 键（含正文哈希）相同
            self.assertEqual(pc["line_map"], self.pc["line_map"])
            again = df.prepare_comparison(self.conn, "2026Q3", out_dir=other)
            self.assertTrue(all(f["reused"] for f in again["files"].values()))
        finally:
            shutil.rmtree(other)

    # ---- 文件头 ----
    def test_header_links(self):
        pdf, page = self.conn.execute(
            """SELECT r.url, d.canonical_url FROM document d JOIN doc_series ds ON ds.series_id = d.series_id
               JOIN text_version v ON v.version_id = d.canonical_version_id
               JOIN raw_snapshot r ON r.snapshot_id = v.snapshot_id
               WHERE ds.code = 'pbc_mpr' AND d.period_label = '2026Q3'""").fetchone()
        head = "\n".join(self.new[:15])
        self.assertIn(f"- 官方页面：{page}", head)
        self.assertIn(f"- 原文件（PDF）：{pdf}", head)
        self.assertIn("version_id 1", head)
        self.assertRegex(head, r"生成：\d{4}-\d\d-\d\d \d\d:\d\d")
        self.assertIn(pdf, "\n".join(self.red[:12]))
        mpc = df.document(self.conn, "2026Q3", series="pbc_mpc", out_dir=self.tmp)
        text = Path(mpc["file"]["path"]).read_text(encoding="utf-8")
        self.assertIn("原文件（网页）：https://www.pbc.gov.cn/", text)
        self.assertEqual([t["section"] for t in mpc["toc"]], ["全文"])
        ex = df.excerpt(self.conn, phrases="价格总水平预期目标", period_from="2026Q2", period_to="2026Q3", out_dir=self.tmp)
        text = Path(ex["file"]["path"]).read_text(encoding="utf-8")
        self.assertIn(pdf, text)
        self.assertEqual(text.count("- 原文件（PDF）："), 2)

    # ---- 全文格式 ----
    def test_document_format(self):
        loc = self.tools.locate(self.conn, [28])[28]
        line = next(x for x in self.new if "〔28〕" in x)
        self.assertTrue(line.startswith(f"¶{loc['para']} "), line[:20])
        self.assertIn("〔146〕加大中长期资金投放力度。〔147〕中国人民银行", "\n".join(self.new))
        k = self.idx("〔表格 · 块 344〕", self.new)
        self.assertTrue(self.new[k + 2].startswith("| ") and self.new[k + 3].startswith("|---|"))
        self.assertTrue(any(x.startswith("〔图表标题〕") for x in self.new))
        self.assertTrue(any(x.startswith("〔注释〕") for x in self.new))

    def test_document_toc_lines(self):
        out = df.document(self.conn, "2026Q3", out_dir=self.tmp)
        self.assertTrue(out["file"]["reused"])                      # prepare_comparison 已经生成过
        lines = Path(out["file"]["path"]).read_text(encoding="utf-8").split("\n")
        starts = []
        for t in out["toc"]:
            a, b = (int(x) for x in t["lines"].split("–"))
            heading = lines[a - 1]
            self.assertTrue(heading.startswith("#") and heading.endswith(" " + t["section"].split(" > ")[-1]), heading)
            self.assertLessEqual(a, b)
            starts.append(a)
        self.assertEqual(starts, sorted(starts))
        self.assertEqual(out["counts"]["sentences"], len(re.findall(r"〔\d+〕", "\n".join(lines))))

    # ---- 对照稿 ----
    def test_deleted_placement(self):
        sec = self.idx("### 一、灵活高效开展公开市场操作")
        nxt = self.idx("#### 专栏3设立债市非银大额赎回互换便利")
        s146 = self.idx("〔新〕〔句 146〕")
        d = [self.idx(f"〔删〕〔上期 {i}〕") for i in (730, 731, 732, 736, 737, 739, 740)]
        s147 = self.idx("〔句 147 ← 上期 733〕")
        g150 = self.idx("〔句 150 ← 上期 734、735〕")
        g151 = self.idx("〔句 151 ← 上期 741、742〕")
        self.assertTrue(sec < s146 < d[0] < d[1] < d[2] < s147, "730–732 插在 146 和 147 之间")
        self.assertTrue(g150 < d[3] < d[4] < d[5] < d[6] < g151, "736–740 插在 150 组之后、151 组之前")
        self.assertLess(g151, nxt)
        self.idx("〔移〕〔句 6 ← 上期 738〕")                        # 738 没有删，搬到了内容摘要

    def test_every_sentence_once(self):
        """本期每句、上期每个删除句在对照稿里都恰好出现一次；拆分合并组只出现一次。"""
        text = "\n".join(self.red[self.body:])
        news = [int(x) for tag in re.findall(r"〔句 ([\d、]+) [=←] 上期", text) for x in tag.split("、")]
        news += [int(x) for x in re.findall(r"〔新〕〔句 (\d+)〕", text)]
        n_new = self.conn.execute("SELECT count(*) FROM sentence WHERE version_id = 1").fetchone()[0]
        self.assertEqual(len(news), n_new)
        self.assertEqual(len(set(news)), n_new)
        dels = [int(x) for x in re.findall(r"〔删〕〔上期 (\d+)", text)]
        self.assertEqual(len(dels), self.pc["summary"]["deleted"])
        self.assertEqual(len(set(dels)), len(dels))
        self.assertEqual(text.count("上期 734、735"), 1)
        self.assertEqual(text.count("〔句 150"), 1)

    def test_line_map(self):
        def check(lines, rng, title):
            if rng in ("—",) or not rng[0].isdigit():
                return
            a = int(rng.split("–")[0])
            self.assertTrue(lines[a - 1].startswith("#"), (title, lines[a - 1]))
            self.assertIn(title.split(" > ")[-1], lines[a - 1])

        rows = self.pc["line_map"]
        self.assertEqual(rows[0]["section"], "内容摘要")
        self.assertEqual(rows[-1]["section"], "上期独有章节")
        for r in rows[:-1]:
            check(self.red, r["redline"], r["section"])
            check(self.new, r["new"], r["section"])
            check(self.old, r["old"], r.get("old_section", r["section"]))
        a = int(rows[-1]["redline"].split("–")[0])
        self.assertIn("上期独有章节", self.red[a])
        ren = next(r for r in rows if r["section"].endswith("二、开展常备借贷便利和中期借贷便利操作"))
        self.assertTrue(ren["old_section"].endswith("二、开展中期借贷便利和常备借贷便利操作"))

    def test_new_and_dropped_sections(self):
        self.idx("#### 专栏3设立债市非银大额赎回互换便利 〔新〕")
        k = self.idx("### 上期 · 第二部分货币政策操作 > 一、灵活高效开展公开市场操作 > 专栏2")
        self.assertGreater(k, self.idx("## 上期独有章节"))

    def test_mpc_comparison(self):
        pc = df.prepare_comparison(self.conn, "2026Q3", series="pbc_mpc", out_dir=self.tmp)
        self.assertEqual([r["section"] for r in pc["line_map"]], ["全文"])
        text = Path(pc["files"]["redline"]["path"]).read_text(encoding="utf-8")
        self.assertIn("〔数〕〔句 3039 ← 上期 3064〕", text)

    # ---- 摘录 ----
    def test_excerpt_example(self):
        ex = df.excerpt(self.conn, phrases="物价合理回升|价格总水平预期目标", period_from="2026Q1", period_to="2026Q3",
                        out_dir=self.tmp)
        self.assertEqual([p["period"] for p in ex["stats"]["by_period"]], ["2026Q1", "2026Q2", "2026Q3"])
        self.assertTrue(ex["stats"]["exhaustive"])
        lines = Path(ex["file"]["path"]).read_text(encoding="utf-8").split("\n")
        self.assertTrue(any("**〔28〕" in x for x in lines))
        self.assertTrue(any(x.startswith("命中：〔28〕价格总水平预期目标") for x in lines))
        for p in ex["periods"]:
            a = int(p["lines"].split("–")[0])
            self.assertTrue(lines[a - 1].startswith(f"## {p['period']} · "), lines[a - 1])

    def test_excerpt_merges_adjacent_paragraphs(self):
        para = df.excerpt(self.conn, phrases="适度宽松", period="2026Q3", out_dir=self.tmp)
        sec = df.excerpt(self.conn, phrases="适度宽松", period="2026Q3", unit="section", out_dir=self.tmp)
        self.assertNotEqual(para["file"]["path"], sec["file"]["path"])
        self.assertGreater(sec["stats"]["paragraphs"], sec["stats"]["excerpts"])
        text = Path(sec["file"]["path"]).read_text(encoding="utf-8")
        self.assertRegex(text, r"### .+ · ¶1–¶\d+")

    def test_excerpt_lists_periods_without_hits(self):
        ex = df.excerpt(self.conn, phrases="价格总水平预期目标", period_from="2023Q1", period_to="2026Q3", out_dir=self.tmp)
        miss = ex["stats"]["no_hit_periods"]
        self.assertTrue(miss)
        self.assertEqual(len(ex["periods"]), ex["stats"]["periods"])
        lines = Path(ex["file"]["path"]).read_text(encoding="utf-8").split("\n")
        for p in ex["periods"]:
            a = int(p["lines"].split("–")[0])
            if p["period"] in miss:
                self.assertEqual(lines[a + 4], "该期无命中。", p["period"])
        self.assertIn("- 该期无命中：" + "、".join(miss), lines)

    def test_excerpt_semantic_counted_apart(self):
        qvec = self.conn.execute(
            "SELECT embedding::text FROM sentence_embedding WHERE sentence_id = 28 AND model = %s", (df.MODEL,)).fetchone()[0]
        ex = df.excerpt(self.conn, phrases="价格总水平预期目标", period="2026Q3", semantic=True, query="物价目标",
                        qvec=qvec, out_dir=self.tmp)
        st = ex["stats"]
        self.assertGreater(st["semantic_hits"], 0)
        self.assertEqual(st["sentences"], st["phrase_hits"] + st["semantic_hits"])
        self.assertLessEqual(st["semantic_hits"], df.SEM_PER_PERIOD)
        self.assertIn("语义命中（余弦", Path(ex["file"]["path"]).read_text(encoding="utf-8"))

    def test_excerpt_limits(self):
        with self.assertRaises(self.tools.QueryError):
            df.excerpt(self.conn, phrases="货币", period_from="2001Q1", out_dir=self.tmp)       # 期数超限
        with self.assertRaises(self.tools.QueryError):
            df.excerpt(self.conn, phrases="货币政策", period_from="2020Q1", out_dir=self.tmp)   # 段数超限
        with self.assertRaises(self.tools.QueryError):
            df.excerpt(self.conn, query="物价", period="2026Q3", out_dir=self.tmp)              # query 要 semantic

    def test_quotes_from_files_pass_verify(self):
        from rag.verify import verify
        line = next(x for x in self.new if "〔28〕" in x)
        sent = re.search(r"〔28〕([^〔]+)", line).group(1)
        out = verify(self.conn, [{"quote": sent, "sentence_ids": [28]}, {"quote": "社会融资规模", "chunk_id": 344}])
        self.assertTrue(out["passed"], out)


if __name__ == "__main__":
    unittest.main()
