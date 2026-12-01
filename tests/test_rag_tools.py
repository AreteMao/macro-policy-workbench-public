"""查询服务（rag/tools.py）的回归用例。

  .venv/bin/python -m unittest tests.test_rag_tools

依赖数据库的用例要本机 policydb 和只读账号 policy_reader（rag/reader_role.sql），连不上就跳过。
RAG_LIVE=1 时多跑一条真实调用百炼接口的语义检索。
"""

from __future__ import annotations

import os
import unittest
from datetime import date
from pathlib import Path

import psycopg

from rag import tools

ROOT = Path(__file__).resolve().parent.parent


def _conn():
    try:
        return tools.connect()
    except psycopg.OperationalError:
        return None


class Pure(unittest.TestCase):
    def test_parse_period(self):
        self.assertEqual(tools.parse_period("2026q3"), ("2026Q3", date(2026, 7, 1)))
        self.assertEqual(tools.parse_period("2026M1"), ("2026M01", date(2026, 1, 1)))
        for bad in ("2026Q5", "2026-03", "26Q1"):
            with self.assertRaises(tools.QueryError):
                tools.parse_period(bad)

    def test_compress_periods(self):
        order = ["2018Q2", "2018Q3", "2018Q4", "2019Q1", "2019Q2", "2019Q3", "2020Q1"]
        self.assertEqual(tools.compress_periods(["2018Q2", "2018Q4", "2019Q1", "2019Q2", "2020Q1"], order),
                         "2018Q2、2018Q4–2019Q2、2020Q1")
        self.assertEqual(tools.compress_periods([], order), "")
        # 按系列实有的期次判断连续：系列本身缺 2018Q1（例会），2017Q4 与 2018Q2 算相邻
        self.assertEqual(tools.compress_periods(["2017Q4", "2018Q2"], ["2017Q4", "2018Q2"]), "2017Q4–2018Q2")

    def test_clip_and_cite(self):
        self.assertEqual(tools.clip("短句", 10), "短句")
        self.assertTrue(tools.clip("长" * 20, 10).startswith("长" * 10 + "…（共 20 字"))
        self.assertEqual(tools.cite("2026年第三季度中国货币政策执行报告", "2026Q3", date(2026, 11, 11), "内容摘要", 4),
                         "《2026年第三季度中国货币政策执行报告》2026Q3（2026-11-11 发布） · 内容摘要 · 句 4")

    def test_tsquery_escapes(self):
        q = tools.tsquery_of("“不搞大水漫灌”的'说法'")
        self.assertNotIn("“", q)
        self.assertTrue(all(part.startswith("'") and part.endswith("'") for part in q.split(" | ")))

    def test_parse_locator(self):
        full = "《2026年第三季度中国货币政策执行报告》2026Q3（2026-11-11 发布） · 内容摘要 · 第5段第2句 · PDF 第4页 · 句 28"
        self.assertEqual(tools.parse_locator(full),
                         {"period": "2026Q3", "section": "内容摘要", "para": 5, "k": 2, "series": None})
        self.assertEqual(tools.parse_locator("例会 2026Q3 · 第2段第1句")["series"], "pbc_mpc")
        self.assertIsNone(tools.parse_locator("2026Q3 · 内容摘要 · 句 28"))
        self.assertEqual(tools.loc_text({"para": 3, "k": 2}), "第3段第2句")
        self.assertEqual(tools.cite("T", "2026Q3", date(2026, 11, 11), "内容摘要", 28, loc={"para": 5, "k": 2, "page": 4}),
                         "《T》2026Q3（2026-11-11 发布） · 内容摘要 · 第5段第2句 · PDF 第4页 · 句 28")

    def test_change_label(self):
        self.assertEqual(tools.change_label("paired", "same", None), "改写（待分类）")
        self.assertEqual(tools.change_label("paired", "moved", "data_update"), "数据更新·搬家")
        self.assertEqual(tools.change_label("paired", "moved", "identical"), "移动")
        self.assertEqual(tools.change_label("added", None, None), "新增")

    def test_compare_deduplication_preserves_numeric_differences(self):
        base = {"type": "数据更新", "old": {"text": "本期债券发行量为110亿元，融资条件保持稳定。"}}
        rows = [{**base, "change_id": i, "section": f"章节{i}",
                 "new": {"text": f"本期债券发行量为{value}亿元，融资条件保持稳定。"}}
                for i, value in enumerate(("120", "−120", "120"))]
        grouped = tools._group_duplicates(rows)
        self.assertEqual([r["change_id"] for r in grouped], [0, 1])
        self.assertEqual(grouped[0]["duplicate_change_ids"], [2])

    def test_skill_single_copy(self):
        a, b = ROOT / ".agents/skills/policy-rag", ROOT / ".claude/skills/policy-rag"
        msg = "skill 只有一份（.agents/skills/policy-rag）；.claude/skills/policy-rag 要是指向它的相对软链接，内容相同的普通目录也不行"
        self.assertTrue(b.is_symlink(), msg)
        self.assertEqual(os.readlink(b), "../../.agents/skills/policy-rag", msg)
        self.assertEqual(b.resolve(), a.resolve(), msg)
        files = sorted(str(p.relative_to(a)) for p in a.rglob("*") if p.is_file())
        for name in ("SKILL.md", "card.md", "report_compare.md", "changes.md", "known_issues.md"):
            self.assertIn(name, files)
        self.assertLessEqual(len((a / "SKILL.md").read_text(encoding="utf-8").splitlines()), 120, "核心 SKILL.md 不超过 120 行")

    def test_guide_fingerprint_pinned(self):
        from analysis.rewrite_labels import guide_sha
        self.assertEqual(guide_sha()[:8], "f8f07d82",
                         "改写判断手册 rewrite_guideline.md 整份算指纹、整份写进标注提示：改一个字节，进行中的标签批次"
                         "（gpt6_20261122，已入库 2,591 条）就续不上。要改手册，得开新的一批，由用户决定；决定以后再改这里的常量。"
                         "回答格式的改动放在 SKILL.md 和附件里，不改手册。")


class WithDatabase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.conn = _conn()
        if cls.conn is None:
            raise unittest.SkipTest("连不上 policydb（policy_reader）")

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()

    def test_writes_rejected(self):
        for sql in ("CREATE TABLE rag_probe (x int)", "UPDATE phrase SET note = note WHERE false",
                    "DELETE FROM sentence WHERE false"):
            with self.assertRaises(psycopg.Error, msg=sql):
                self.conn.execute(sql)
        with self.assertRaises(psycopg.Error):            # 关掉会话只读也写不了：账号没有权限
            self.conn.execute("SET default_transaction_read_only = off")
            self.conn.execute("DELETE FROM phrase WHERE false")
        self.conn.execute("SET default_transaction_read_only = on")

    def test_list_documents(self):
        r = tools.list_documents(self.conn)
        by = {s["series"]: s for s in r["series"]}
        self.assertEqual(by["pbc_mpr"]["first"], "2001Q1")
        self.assertGreaterEqual(by["pbc_mpr"]["documents"], 103)
        self.assertIn("2018Q1", by["pbc_mpc"]["missing"])
        outline = tools.list_documents(self.conn, series="pbc_mpr", period="2026Q3")
        self.assertTrue(any("下一阶段货币政策主要思路" in s["section"] for s in outline["sections"]))

    def test_compare_counts_match_table(self):
        r = tools.compare(self.conn, "2026Q3", limit=50)
        cid = self.conn.execute(
            """SELECT c.comparison_id FROM comparison c JOIN document d ON d.canonical_version_id = c.new_version_id
               JOIN doc_series ds ON ds.series_id = d.series_id
               WHERE ds.code = 'pbc_mpr' AND d.period_label = '2026Q3' AND c.compare_type = 'prev'
                 AND c.aligner = %s""", (tools.ALIGNER,)).fetchone()[0]
        total, unchanged, data = self.conn.execute(
            """SELECT count(*), count(*) FILTER (WHERE match = 'paired' AND placement = 'same' AND content = 'identical'),
                      count(*) FILTER (WHERE content = 'data_update') FROM sentence_change WHERE comparison_id = %s""",
            (cid,)).fetchone()
        self.assertEqual(r["summary"]["rows"], total)
        self.assertEqual(r["matched_rows"], total - unchanged)          # 默认：除原样外全部，数据更新也在
        self.assertEqual(r["summary"]["data_update"], data)
        self.assertLessEqual(len(r["items"]), 50)
        imps = [it["importance"] for it in r["items"]]
        self.assertEqual(imps, sorted(imps, reverse=True))
        flips = tools.compare(self.conn, "2026Q3", show="flips", limit=50)
        self.assertEqual(flips["matched_rows"], r["summary"]["flips"])
        self.assertTrue(all(it.get("flip") for it in flips["items"]))
        with self.assertRaises(tools.QueryError):
            tools.compare(self.conn, "2026Q3", against="2020Q1")

    def test_read_sentence_context(self):
        sid = self.conn.execute(
            """SELECT s.sentence_id FROM sentence s JOIN document d ON d.canonical_version_id = s.version_id
               JOIN doc_series ds ON ds.series_id = d.series_id
               WHERE ds.code = 'pbc_mpr' AND d.period_label = '2026Q3' ORDER BY s.ordinal OFFSET 40 LIMIT 1""").fetchone()[0]
        r = tools.read(self.conn, sentence_id=sid, context=2)
        ids = [s["sentence_id"] for s in r["sentences"]]
        self.assertEqual(len(ids), 5)
        self.assertEqual([s for s in r["sentences"] if s.get("target")][0]["sentence_id"], sid)
        self.assertIn(f"句 {sid}", r["cite"])

    def test_read_section_pages(self):
        r = tools.read(self.conn, series="pbc_mpr", period="2026Q3", section="下一阶段", max_chars=1000)
        self.assertIn("next_offset", r)
        r2 = tools.read(self.conn, series="pbc_mpr", period="2026Q3", section="下一阶段", offset=r["next_offset"])
        first = [x.get("sentence_id") for x in r["items"]]
        self.assertFalse(set(first) & {x.get("sentence_id") for x in r2["items"]} - {None})

    def test_search_filters(self):
        r = tools.search(self.conn, "不搞大水漫灌", mode="keyword", series="pbc_mpr", period_from="2018Q1", k=10)
        self.assertTrue(r["results"])
        self.assertTrue(all(x["period"] >= "2018Q1" and x["series"] == "pbc_mpr" for x in r["results"]))
        qvec = self.conn.execute(
            """SELECT e.embedding::text FROM chunk_embedding e JOIN chunk c ON c.chunk_id = e.chunk_id
               JOIN document d ON d.canonical_version_id = c.version_id
               JOIN doc_series ds ON ds.series_id = d.series_id
               WHERE ds.code = 'pbc_mpr' AND d.period_label = '2026Q3' AND e.model = %s
                 AND c.heading_path LIKE '%%下一阶段货币政策主要思路%%' ORDER BY c.ordinal LIMIT 1""",
            (tools.MODEL,)).fetchone()[0]
        r = tools.search(self.conn, "下一阶段货币政策主要思路", mode="vector", qvec=qvec, as_of="2026-08-31", k=5)
        self.assertTrue(r["results"])
        self.assertTrue(all(x["period"] != "2026Q3" for x in r["results"]))      # 2026Q3 报告 11 月才发布
        self.assertTrue(all(x["cite"].startswith("《") for x in r["results"]))

    def test_hybrid_search_paginates_one_ranking(self):
        qvec = self.conn.execute(
            "SELECT embedding::text FROM chunk_embedding WHERE model = %s ORDER BY chunk_id LIMIT 1",
            (tools.MODEL,)).fetchone()[0]
        offset, seen = 0, set()
        while offset is not None:
            r = tools.search(self.conn, "货币政策", mode="hybrid", qvec=qvec, k=20, offset=offset)
            ids = {x["chunk_id"] for x in r["results"]}
            self.assertFalse(seen & ids)
            seen.update(ids)
            self.assertLessEqual(len(seen), 2 * tools.SEARCH_POOL)
            offset = r.get("next_offset")
        self.assertGreater(len(seen), tools.SEARCH_POOL)

    def test_phrase_timeline(self):
        r = tools.phrase_timeline(self.conn, "不搞大水漫灌")
        self.assertTrue(r["in_phrase_list"])
        self.assertEqual((r["first"], r["last"]), ("2018Q2", "2022Q4"))
        self.assertIn("2021Q1", r["gaps_between_first_and_last"])        # 那期写的是“没有搞大水漫灌”
        r = tools.phrase_timeline(self.conn, "没有搞大水漫灌")
        self.assertFalse(r["in_phrase_list"])
        self.assertEqual(r["when"], "2021Q1")
        r = tools.phrase_timeline(self.conn, "稳健的货币政策", limit=10)
        self.assertEqual(len(r["by_period"]), 10)
        self.assertIn("next_offset", r)

    def test_timeline_distinguishes_missing_text_from_absence(self):
        r = tools.phrase_timeline(self.conn, "准备金率", series="pbc_ops", period_from="2026M10", period_to="2026M10")
        self.assertFalse(r["exhaustive"])
        self.assertEqual(r["periods_without_hits"], 0)
        self.assertEqual(r["periods_without_text"], ["2026M10"])
        missing = tools.phrase_timeline(self.conn, "准备金率", series="pbc_mpc", period_from="2018Q1", period_to="2018Q1")
        self.assertFalse(missing["exhaustive"])
        registered = tools.phrase_timeline(self.conn, "稳健的货币政策", limit=1)
        self.assertFalse(registered["exhaustive"])


class LocatorAndCoverage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.conn = _conn()
        if cls.conn is None:
            raise unittest.SkipTest("连不上 policydb（policy_reader）")

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()

    def test_locator_round_trip(self):
        rows = self.conn.execute(
            """SELECT s.sentence_id FROM sentence s JOIN document d ON d.canonical_version_id = s.version_id
               JOIN doc_series ds ON ds.series_id = d.series_id
               WHERE ds.code = 'pbc_mpr' AND d.period_label = '2026Q3' ORDER BY s.ordinal""").fetchall()
        for (sid,) in rows[::97]:                         # 抽几句：cite → 按定位读回同一句
            c = tools.read(self.conn, sentence_id=sid, context=0)["cite"]
            self.assertRegex(c, r"第\d+段第\d+句 · PDF 第\d+页 · 句 \d+$")
            self.assertEqual(tools.read(self.conn, locator=c, context=0)["sentences"][0]["sentence_id"], sid)
        mpc = self.conn.execute(
            """SELECT s.sentence_id FROM sentence s JOIN document d ON d.canonical_version_id = s.version_id
               JOIN doc_series ds ON ds.series_id = d.series_id
               WHERE ds.code = 'pbc_mpc' AND d.period_label = '2026Q3' ORDER BY s.ordinal OFFSET 3 LIMIT 1""").fetchone()[0]
        c = tools.read(self.conn, sentence_id=mpc, context=0)["cite"]
        self.assertNotIn("PDF", c)                        # 网页新闻稿没有页码
        self.assertEqual(tools.read(self.conn, locator=c, context=0)["sentences"][0]["sentence_id"], mpc)
        with self.assertRaises(tools.QueryError):          # 章节写得不够具体：对应多个章节
            tools.read(self.conn, period="2026Q3", section="二、", paragraph=1, sentence=1)

    def test_outline_boxes(self):
        r = tools.list_documents(self.conn, series="pbc_mpr", period="2026Q3")
        self.assertEqual(len(r["boxes"]), 5)
        self.assertTrue(all("paragraphs" in s and "page" in s for s in r["sections"]))

    def test_locator_without_heading_and_chunk_cite(self):
        sid = self.conn.execute("""SELECT cs.sentence_id FROM current_sentence cs
            JOIN doc_series ds ON ds.series_id = cs.series_id WHERE ds.code = 'pbc_mpr' AND cs.heading_path IS NULL
            ORDER BY cs.sentence_id LIMIT 1""").fetchone()[0]
        r = tools.read(self.conn, sentence_id=sid, context=0)
        locator = f"{r['document']['period']} · {r['sentences'][0]['loc']}"
        self.assertEqual(tools.read(self.conn, locator=locator, context=0)["sentences"][0]["sentence_id"], sid)
        cid = self.conn.execute("SELECT chunk_id FROM chunk WHERE chunk_type = 'table' ORDER BY chunk_id LIMIT 1").fetchone()[0]
        chunk = tools.read(self.conn, chunk_id=cid)
        self.assertEqual(tools.read(self.conn, locator=chunk["cite"])["text"], chunk["text"])

    def test_compare_coverage_and_parts(self):
        tools._SEEN.clear()
        r = tools.compare(self.conn, "2026Q3", section="内容摘要", limit=50)
        part = next(p for p in r["summary"]["by_part"] if p["part"] == "内容摘要")
        self.assertGreaterEqual(r["matched_rows"], part["changes"])
        self.assertIn(f"{r['matched_rows']} / {r['summary']['rows'] - r['summary']['unchanged']} 行", r["coverage"]["seen_in_session"])
        self.assertEqual({b["period"] for b in r["summary"]["by_box"]}, {"2026Q3", "2026Q2"})
        it = next(i for i in r["items"] if i["old"] and i["new"])
        self.assertIn("2026Q2", it["old"]["cite"])
        self.assertIn("2026Q3", it["new"]["cite"])

    def test_compare_section_includes_changes_moved_out(self):
        args = {"period": "2026Q3", "section": "第五部分货币政策趋势 > 二、下一阶段货币政策主要思路",
                "show": "moved", "limit": 50, "dedupe": False}
        cases = [item for against in ("prev", "yoy")
                 for item in tools.compare(self.conn, against=against, **args)["items"]]
        self.assertTrue(any(it["old"].get("section") == args["section"] and it["section"] == "内容摘要" for it in cases))

    def test_oversized_compare_does_not_record_coverage(self):
        tools._SEEN.clear()
        with self.assertRaisesRegex(tools.QueryError, "返回上限"):
            tools.compare(self.conn, "2026Q3", limit=50, max_output_chars=300)
        self.assertFalse(tools._SEEN)
        self.assertEqual(len(tools.compare(self.conn, "2026Q3", limit=1)["items"]), 1)

    def test_synonym_exhaustive(self):
        r = tools.phrase_timeline(self.conn, "降准|存款准备金率|准备金率", period_from="2025Q3", period_to="2026Q3")
        self.assertFalse(r["in_phrase_list"])
        self.assertTrue(r["exhaustive"])
        self.assertTrue(all(c["terms"] for c in r["by_period"]))
        none = tools.phrase_timeline(self.conn, "这句话不会在报告里出现|也不会出现", period_from="2026Q3", period_to="2026Q3")
        self.assertEqual((none["periods_with_hits"], none["periods_without_hits"]), (0, 1))


class Verify(unittest.TestCase):
    """引文清单核对（rag/verify.py）。句 28：……引导社会融资规模、货币供应量增长同经济增长、价格总水平预期目标相匹配。"""

    @classmethod
    def setUpClass(cls):
        cls.conn = _conn()
        if cls.conn is None:
            raise unittest.SkipTest("连不上 policydb（policy_reader）")
        from rag.verify import verify
        cls.verify = staticmethod(lambda quotes: verify(cls.conn, quotes))
        cls.s27, cls.s28 = [cls.conn.execute("SELECT text FROM sentence WHERE sentence_id = %s", (i,)).fetchone()[0]
                            for i in (27, 28)]

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()

    def one(self, **q):
        r = self.verify([q])
        return r, (r["problems"][0] if r["problems"] else None)

    def test_sentence_28_is_the_expected_one(self):
        self.assertIn("价格总水平预期目标相匹配", self.s28)

    def test_pass(self):
        r, p = self.one(quote="价格总水平预期目标相匹配", sentence_ids=[28])
        self.assertEqual((r["passed"], r["checked"], r["ok"], r["problems"]), (True, 1, 1, []))

    def test_missing_word(self):
        r, p = self.one(quote="价格总水平目标相匹配", sentence_ids=[28], tag="证据 #1")
        self.assertFalse(r["passed"])
        self.assertEqual((p["index"], p["tag"], p["reason"], p["cited"]), (0, "证据 #1", "不在所引句子里", [28]))

    def test_wrong_sentence_suggests_where_it_is(self):
        r, p = self.one(quote="物价合理回升", sentence_ids=[28])
        self.assertEqual(p["reason"], "不在所引句子里")
        self.assertTrue(any(x.startswith("句 3046 · 2026Q3 · 例会") for x in p["suggest"]), p["suggest"])
        self.assertRegex(p["suggest"][0], r"^句 \d+ · \d{4}Q[1-4] · .+")

    def test_ellipsis_and_quotes_marks(self):
        self.assertTrue(self.one(quote="引导社会融资规模……相匹配", sentence_ids=[28])[0]["passed"])
        self.assertTrue(self.one(quote="“价格总水平预期目标相匹配”", sentence_ids=[28])[0]["passed"])
        self.assertFalse(self.one(quote="相匹配……引导社会融资规模", sentence_ids=[28])[0]["passed"])   # 顺序反了

    def test_across_two_sentences(self):
        q = self.s27[-8:] + self.s28[:8]
        self.assertTrue(self.one(quote=q, sentence_ids=[27, 28])[0]["passed"])
        self.assertTrue(self.one(quote=q, sentence_ids=[28, 27])[0]["passed"])       # 按原文顺序拼
        self.assertFalse(self.one(quote=q, sentence_ids=[28])[0]["passed"])

    def test_nonconsecutive_sentences_are_not_joined(self):
        s29 = self.conn.execute("SELECT text FROM sentence WHERE sentence_id = 29").fetchone()[0]
        q = self.s27[-12:] + s29[:12]
        self.assertFalse(self.one(quote=q, sentence_ids=[27, 29])[0]["passed"])
        sid, text = self.conn.execute(
            "SELECT sentence_id, text FROM sentence WHERE version_id <> (SELECT version_id FROM sentence WHERE sentence_id = 27) "
            "AND sentence_id > 27 AND length(text) > 12 ORDER BY sentence_id LIMIT 1"
        ).fetchone()
        self.assertFalse(self.one(quote=self.s27[-12:] + text[:12], sentence_ids=[27, sid])[0]["passed"])

    def test_bad_ids(self):
        _, p = self.one(quote="价格总水平预期目标相匹配", sentence_ids=[999999999])
        self.assertEqual((p["reason"], p["missing"]), ("编号不存在", [999999999]))
        _, p = self.one(quote="价格总水平预期目标相匹配")
        self.assertEqual(p["reason"], "没给编号")

    def test_table_chunk(self):
        cid, text = self.conn.execute(
            """SELECT c.chunk_id, c.text FROM chunk c JOIN document d ON d.canonical_version_id = c.version_id
               WHERE c.chunk_type = 'table' AND d.period_label = '2026Q3' AND length(c.text) > 40
               ORDER BY c.chunk_id LIMIT 1""").fetchone()
        piece = next(x for x in __import__("re").split(r"[|\n]", text) if len(x.strip()) >= 4).strip()
        self.assertTrue(self.one(quote=piece, chunk_id=cid)[0]["passed"], piece)

    def test_limits(self):
        from rag.tools import QueryError
        with self.assertRaisesRegex(QueryError, "分批"):
            self.verify([{"quote": "价格总水平预期目标相匹配", "sentence_ids": [28]}] * 201)
        with self.assertRaises(QueryError):
            self.verify([{"quote": "价", "sentence_ids": [28]}])
        with self.assertRaises(QueryError):
            self.verify([])
        self.assertTrue(self.verify([{"quote": "价格总水平预期目标相匹配", "sentence_ids": [28]}] * 200)["passed"])

    def test_real_sample_all_pass(self):
        import json
        qs = json.loads((ROOT / "tests" / "verify_quotes_sample.json").read_text(encoding="utf-8"))
        r = self.verify([{k: q[k] for k in ("quote", "sentence_ids")} for q in qs])
        self.assertEqual((r["checked"], r["ok"], r["passed"]), (68, 68, True), r["problems"][:3])


@unittest.skipUnless(os.environ.get("RAG_LIVE") == "1", "设 RAG_LIVE=1 才调用百炼")
class LiveEmbedding(unittest.TestCase):
    def test_hybrid_search(self):
        with tools.connect() as conn:
            r = tools.search(conn, "下一阶段货币政策主要思路", series="pbc_mpr", period_from="2025Q1", k=5)
        self.assertTrue(any("语义" in x["match"] for x in r["results"]))


if __name__ == "__main__":
    unittest.main()
