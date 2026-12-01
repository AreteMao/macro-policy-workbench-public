"""改写标签（analysis/rewrite_labels.py、migrations/012）：校验、入库、视图，以及接上标签以后的摘要和对照稿。

  纯函数、样例文件、摘要预览：默认就跑（摘要那几条要只读连接 policydb，连不上就跳过）。
  入库和视图（要能写）：设环境变量 REWRITE_LABEL_TEST_DB 才跑，如 REWRITE_LABEL_TEST_DB=policydb_test5；不许是 policydb。
    在一个事务里建临时 schema、建表、执行迁移、写样例，跑完回滚，不留下任何东西，也不读那个库里原有的表。
"""

import copy
import json
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from analysis import rewrite_labels as rl

REPO = Path(__file__).resolve().parent.parent
SAMPLE = REPO / "tests" / "fixtures" / "rewrite_class_sample"
GOOD = SAMPLE / "labels" / "pbc_mpr_2026Q3_vs_2026Q2__handbook.jsonl"
BAD = SAMPLE / "labels" / "pbc_mpr_2026Q3_vs_2026Q2__bad.jsonl"
TEST_DB = os.environ.get("REWRITE_LABEL_TEST_DB")


def load(path):
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]


class Validate(unittest.TestCase):
    def setUp(self):
        self.header, *self.labels = load(GOOD)

    def test_sample_files(self):
        sha = rl.guide_sha()
        good = rl.parse(GOOD, run=SAMPLE.name, sha=sha)
        self.assertEqual((good.errors, len(good.labels)), ([], 9))
        bad = rl.parse(BAD, run=SAMPLE.name, sha=sha)
        text = "\n".join(bad.errors)
        for want in ("实质改写的 where 至少一项", "措辞 的 where 应为空列表", "basis 超过 30 字", "重复"):
            self.assertIn(want, text)

    def test_header(self):
        check = lambda **kw: rl.check_header({**self.header, **kw}, run=SAMPLE.name, sha=rl.guide_sha())      # noqa: E731
        self.assertEqual(check(), [])
        for kw, want in (({"run": "other"}, "目录名"), ({"against": "custom"}, "against"), ({"aligner": "align_v5"}, "aligner"),
                         ({"guide": "00000000"}, "手册指纹"), ({"period": "2026"}, "period"), ({"comparison_id": "1387"}, "类型"),
                         ({"comparison_id": True}, "类型"), ({"created": "昨天"}, "ISO"), ({"created": "2026-11-23T12:00:00"}, "时区"),
                         ({"extra": 1}, "多了"), ({"annotator": ""}, "类型")):
            self.assertIn(want, "\n".join(check(**kw)), kw)
        h = {k: v for k, v in self.header.items() if k != "batch"}
        self.assertIn("缺 batch", "\n".join(rl.check_header(h, run=SAMPLE.name, sha=rl.guide_sha())))
        self.assertEqual(rl.check_header([], run="x", sha=""), ["文件头不是 JSON 对象"])

    def test_label(self):
        sub = next(x for x in self.labels if x["label"] == "substantive")
        word = next(x for x in self.labels if x["label"] == "rewording")
        self.assertEqual([rl.check_label(x) for x in self.labels], [[]] * 9)
        for base, kw, want in (
                (sub, {"where": []}, "至少一项"), (sub, {"where": ["口气"]}, "where"), (sub, {"where": ["目标", "目标"]}, "where"),
                (sub, {"where": "目标"}, "where"), (sub, {"direction": None}, "direction"), (sub, {"direction": "松"}, "direction"),
                (word, {"where": ["目标"]}, "空列表"), (word, {"direction": "不变"}, "null"), (word, {"label": "wording"}, "label"),
                (sub, {"label": {}}, "label"),
                (word, {"sentence_type": "其他"}, "sentence_type"), (word, {"confidence": "mid"}, "confidence"),
                (word, {"basis": "字" * 31}, "超过"), (word, {"basis": " "}, "不能为空"), (word, {"group": "748-163"}, "group"),
                (word, {"group": 748}, "group"), (sub, {"flip": "低 → 高"}, "flip"), (word, {"note": ""}, "多了")):
            self.assertIn(want, "\n".join(rl.check_label({**base, **kw})), kw)
        self.assertEqual(rl.check_label({**word, "basis": "字" * 30}), [])
        self.assertEqual(rl.check_label({**sub, "flip": "存单利率，低 → 高"}), [])
        self.assertEqual(rl.check_label("x"), ["不是 JSON 对象"])

    def test_broken_files(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            p = tmp / "a.jsonl"
            for text, want in (("", "空文件"), ("{", "第 1 行不是 JSON"), (json.dumps(self.header), "没有标签"),
                               (json.dumps(self.header) + "\n{坏", "第 2 行不是 JSON")):
                p.write_text(text, encoding="utf-8")
                self.assertIn(want, "\n".join(rl.parse(p, run=SAMPLE.name, sha=rl.guide_sha()).errors), text[:20])
        finally:
            shutil.rmtree(tmp)

    def test_group_label(self):
        row = lambda o, n, c=None: mock.Mock(old=o, new=n, content=c)                # noqa: E731
        a, b = rl.Label("structural", {}, 1, "m"), rl.Label("substantive", {"where": ["目标"], "direction": "看不出"}, 1, "m")
        self.assertIs(rl.group_label([row(1, 2), row(1, 3, "data_update")], {(1, 2): a}), a)       # 只看待分类的行
        self.assertIsNone(rl.group_label([row(1, 2), row(1, 3)], {(1, 2): a}))                      # 有一行没判
        self.assertIsNone(rl.group_label([row(1, 2), row(1, 3)], {(1, 2): a, (1, 3): b}))           # 判法不同
        self.assertIsNone(rl.group_label([row(1, 2, "data_update")], {}))
        self.assertEqual(b.verdict, "实质·目标，看不出")
        self.assertEqual(b.line(), "已判：实质·目标，看不出（模型 m，run 1）")


@unittest.skipUnless(os.environ.get("RAG_DB", "1") == "1", "需要本机数据库")
class WithReader(unittest.TestCase):
    """只读连接 policydb：样例文件在 2026Q3 对 2026Q2 里核对得上；标签接到摘要、对照稿、compare（标签放在内存里，不写库）。"""

    @classmethod
    def setUpClass(cls):
        from rag import docfiles, tools
        try:
            cls.conn = tools.connect()
        except Exception:
            raise unittest.SkipTest("连不上 policydb（policy_reader）")
        cls.labels = rl.labels_from_files(cls.conn, SAMPLE, run_id=7)
        cls.tmp = Path(tempfile.mkdtemp())
        from tests import memory_signals as mem
        for p in mem.patches():
            p.start()
            cls.addClassCleanup(p.stop)
        with mock.patch.object(rl, "comparison_labels", lambda conn, cid: cls.labels), \
                mock.patch("analysis.signals.comparison_labels", lambda conn, cid: cls.labels):
            cls.pc = docfiles.prepare_comparison(cls.conn, "2026Q3", out_dir=cls.tmp)
            cls.cmp = tools.compare(cls.conn, "2026Q3", show="unclassified", limit=50)
            cls.rl, cls.cs = cls._build()
        cls.text = Path(cls.pc["files"]["summary"]["path"]).read_text(encoding="utf-8")
        cls.red = Path(cls.pc["files"]["redline"]["path"]).read_text(encoding="utf-8")

    @classmethod
    def _build(cls):
        from tests import memory_signals as mem
        cs = mem.build(cls.conn, "2026Q3")
        return cs.rl, cs

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        shutil.rmtree(cls.tmp)

    def node(self, prefix):
        return next(nd for hp, nd in self.cs.nodes.items() if hp.startswith(prefix))

    def test_dry_run(self):
        rep = rl.ingest(self.conn, SAMPLE, dry_run=True)
        self.assertEqual((len(rep.good), len(rep.bad), rep.groups, rep.rows, rep.other_rows), (1, 1, 9, 14, 1))
        text = "\n".join(rep.lines())
        self.assertIn("跳过 pbc_mpr_2026Q3_vs_2026Q2__bad.jsonl", text)
        self.assertIn("只校验，没有写入：合法文件共 9 组 14 行", text)
        self.assertIn("组不存在：1>2", "\n".join(rep.bad[0].errors))

    def test_group_expands_to_rewrite_rows(self):
        self.assertEqual({k for k in self.labels if k[0] == 917}, {(917, 314), (917, 315)})
        self.assertEqual({k for k in self.labels if k[1] == 150}, {(734, 150), (735, 150)})
        self.assertIn((1116, 485), self.labels)
        self.assertNotIn((1116, 484), self.labels)                   # 组内的数据更新行不写

    def test_no_view_or_unlabelled(self):
        """没执行迁移、或这组对比没判过：返回空，对照稿里没有标签的痕迹。"""
        from rag.docfiles import Redline, label_stats
        self.assertEqual(rl.comparison_labels(self.conn, -1), {})
        with mock.patch.object(rl, "comparison_labels", lambda conn, cid: {}):
            bare = Redline(self.conn, 1387, self.rl.new, self.rl.old)
        self.assertIsNone(label_stats(bare))
        self.assertFalse([x for x in bare.render()[0] if x.startswith("  已判：")])

    def test_redline(self):
        self.assertIn("  已判：实质·目标，看不出（模型 human:handbook，run 7）；依据：货币政策的重要考量少了一项，别句没有接住", self.red)
        self.assertIn("反转：存单利率相对Shibor，低 → 高", self.red)
        self.assertEqual(len(re.findall(r"^  已判：", self.red, re.M)), 9)
        self.assertIn("改写标签：已判 9 组（实质 3、换了一件事 2、不确定 1、措辞 1、结构 2），未判 183 组", self.red)
        self.assertEqual(self.pc["summary"]["labels"]["judged"], 9)

    def test_compare(self):
        self.assertEqual(self.cmp["summary"]["labels"]["rows"], 14)
        got = {(it["old"]["sentence_id"], it["new"]["sentence_id"]): it["label"] for it in self.cmp["items"] if it.get("label")}
        self.assertTrue(got)
        self.assertEqual({x["source"] for x in got.values()}, {"模型 human:handbook，run 7"})
        self.assertEqual({k: x["verdict"] for k, x in got.items()}, {k: self.labels[k].verdict for k in got})

    def test_summary_part5(self):
        nd = self.node("第五部分货币政策趋势 > 二、")
        self.assertEqual((nd.totals["lb_substantive"], nd.totals["lb_none"]), (1, 18))
        body = self.text.split("## 第五部分货币政策趋势 > 二")[1]
        self.assertIn("- 改写 19 组：实质 1、未判 18", body)
        self.assertRegex(body, r"  - 实质·目标 1：\n    - 〔句 563 ← 上期 1191〕看不出｜")
        self.assertIn("  - 未判 18；规则提示：", body)
        self.assertEqual(len(nd.lists["unjudged"]), 18)                # 改写不限的节
        self.assertIn("标签来自模型判断（模型 human:handbook，run 7）", self.text)

    def test_summary_replaced(self):
        """换了一件事：按删一句、增一句计。"""
        nd = self.node("第二部分货币政策操作 > 一、")
        self.assertEqual([x.olds for x in nd.replaced], [[747]])
        raw, adj = nd.raw_counts, nd.counts
        self.assertEqual((adj["rewrite"], adj["added"], adj["deleted"]),
                         (raw["rewrite"] - 1, raw["added"] + 1, raw["deleted"] + 1))
        self.assertIn("（换了一件事 1 组，按删 1、增 1 计）", self.text)
        old = [e for e in nd.full["deleted"] if e.item.olds == [747]]
        new = [e for e in nd.full["added"] if e.item.news == [156]]
        self.assertEqual((len(old), len(new)), (1, 1))
        self.assertIn("换了一件事（本期 156）", self.cs._ids(old[0].item))
        self.assertFalse(any(156 in e.item.news for e in nd.full["rewrite"] + nd.full["unjudged"]))
        world = self.node("第三部分金融市场运行 > 二、")                  # 954 → 352、353：删 1、增 2
        self.assertEqual((len(world.replaced[0].olds), len(world.replaced[0].news)), (1, 2))

    def test_summary_other_labels(self):
        nd = self.node("第二部分货币政策操作 > 一、")
        self.assertEqual([e.item.news for e in nd.full["unsure"]], [[150]])
        self.assertIn("依据：净买入改为开展操作", nd.full["unsure"][0].text)
        self.assertEqual(nd.totals["lb_rewording"], 1)                 # 措辞只写计数
        self.assertFalse(any(163 in e.item.news for k in ("rewrite", "unsure", "unjudged") for e in nd.full[k]))
        self.assertLessEqual(len(nd.lists["unjudged"]), 3)

    def test_label_method(self):
        """标签判为数据口径的组：已有沉默信号的加上 label，没有的单成一条；进宽口径，摘要里只写计数。"""
        got = [s for s in self.cs.loaded.signals if "label" in s.methods]
        self.assertEqual({o for s in got for o in s.old}, {917})
        self.assertTrue(all(s.broad for s in got))
        self.assertNotIn("标签提示", self.text)

    def test_counts_still_match_redline(self):
        """不看标签的计数（raw_counts）加轮换内容，仍等于对照稿的统计。"""
        from rag.docfiles import _stats_line
        nd = self.node("第二部分货币政策操作 > 一、")
        both = dict(nd.raw_counts)
        for it in nd.rot_items:
            both[it.typ] = both.get(it.typ, 0) + 1
        head = self.red.split("\n### 一、灵活高效开展公开市场操作\n")[1].split("\n")[0]
        self.assertEqual(head, f"本节（含下级）：{_stats_line(both)}")


MINI = """
CREATE TABLE sentence (sentence_id bigint PRIMARY KEY);
CREATE TABLE text_version (version_id bigint PRIMARY KEY);
CREATE TABLE doc_series (series_id int PRIMARY KEY, code text);
CREATE TABLE document (document_id int PRIMARY KEY, series_id int, period_label text, canonical_version_id bigint);
INSERT INTO text_version VALUES (1), (2);
INSERT INTO doc_series VALUES (1, 'pbc_mpr');
INSERT INTO document VALUES (1, 1, '2026Q3', 1), (2, 1, '2026Q2', 2);
"""


def ddl(name):
    text = (REPO / "schema.sql").read_text(encoding="utf-8")
    return re.search(rf"^CREATE TABLE {name} \(.*?^\);", text, re.S | re.M).group(0)


def migration():
    text = (REPO / "migrations" / "012_rewrite_label.sql").read_text(encoding="utf-8")
    return "\n".join(x for x in text.split("\n") if x.strip() not in ("BEGIN;", "COMMIT;"))


@unittest.skipUnless(TEST_DB, "设 REWRITE_LABEL_TEST_DB（如 policydb_test5，不能是 policydb）才跑入库和视图的测试")
class WithWritableDb(unittest.TestCase):
    """每个用例一个事务：临时 schema 里建表、执行迁移、写样例，结束回滚。"""

    def setUp(self):
        import psycopg
        if TEST_DB == "policydb":
            self.fail("测试不许用正式库 policydb")
        self.conn = psycopg.connect(dbname=TEST_DB)
        self.addCleanup(self.conn.close)
        self.addCleanup(self.conn.rollback)
        c = self.conn
        c.execute("CREATE SCHEMA rewrite_label_test")
        c.execute("SET LOCAL search_path = rewrite_label_test")
        c.execute(MINI)
        for name in ("annotation_run", "comparison", "sentence_change"):
            c.execute(ddl(name))
        rows = json.loads((SAMPLE / "rows.json").read_text(encoding="utf-8"))
        with c.cursor() as cur:
            cur.executemany("INSERT INTO sentence VALUES (%s)", [(s,) for s in sorted({x for r in rows for x in (r["old"], r["new"])})])
            cur.execute("""INSERT INTO comparison (comparison_id, new_version_id, base_version_id, compare_type, aligner)
                           VALUES (1387, 1, 2, 'prev', 'align_v6')""")
            cur.executemany(
                """INSERT INTO sentence_change (change_id, comparison_id, change_type, old_sentence_id, new_sentence_id, link,
                                                match, placement, content)
                   VALUES (%s, 1387, 'modified', %s, %s, %s, 'paired', 'same', %s)""",
                [(r["change_id"], r["old"], r["new"], r["link"], r["content"]) for r in rows])
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def migrate(self):
        self.conn.execute(migration())

    def run_dir(self, name="rewrite_class_sample", files=(GOOD, BAD), **header):
        """把样例复制成另一个 run：改目录名和文件头。header 里可以放 labels={组: 改的字段}。"""
        changes = header.pop("labels", {})
        d = self.tmp / name
        (d / "labels").mkdir(parents=True, exist_ok=True)
        for p in files:
            h, *labels = load(p)
            labels = [{**x, **changes.get(x["group"], {})} for x in labels]
            h.update({"run": name, **header})
            (d / "labels" / p.name).write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in [h, *labels]),
                                               encoding="utf-8")
        return d

    def one(self, q, *args):
        return self.conn.execute(q, args).fetchone()

    def test_needs_migration(self):
        with self.assertRaises(SystemExit) as e:
            rl.ingest(self.conn, SAMPLE)
        self.assertIn("012_rewrite_label.sql", str(e.exception))
        self.assertEqual(rl.comparison_labels(self.conn, 1387), {})          # 没有视图：读标签返回空
        self.assertEqual(rl.ingest(self.conn, SAMPLE, dry_run=True).rows, 14)    # 只校验不要求有表

    def test_ingest(self):
        self.migrate()
        rep = rl.ingest(self.conn, SAMPLE)
        self.assertEqual((rep.written_groups, rep.written, rep.existing, len(rep.bad)), (9, 14, 0, 1))
        self.assertEqual(self.one("SELECT count(*) FROM rewrite_label"), (14,))
        run = self.one("SELECT task, annotator, prompt_sha256, params FROM annotation_run WHERE run_id = %s", rep.run_id)
        self.assertEqual(run[:3], ("rewrite_class", "human:handbook", rl.guide_sha()))
        self.assertEqual((run[3]["run"], run[3]["files"], run[3]["source"]),
                         ("rewrite_class_sample", 1, "tests/fixtures/rewrite_class_sample"))
        row = self.one("SELECT change_id, compare_type, group_key, label, output FROM rewrite_label WHERE new_sentence_id = 563")
        self.assertEqual(row[:4], (538800, "prev", "1191>563", "substantive"))
        self.assertEqual(row[4], {"sentence_type": "政策表述", "where": ["目标"], "direction": "看不出", "flip": None,
                                  "basis": "货币政策的重要考量少了一项，别句没有接住", "confidence": "high"})
        # 组展开到行；组内的数据更新行不写；出错文件里的组一条也没写
        self.assertEqual(self.one("SELECT array_agg(new_sentence_id ORDER BY 1) FROM rewrite_label WHERE group_key = '917>314+315'"),
                         ([314, 315],))
        self.assertEqual(self.one("SELECT array_agg(new_sentence_id) FROM rewrite_label WHERE old_sentence_id = 1116"), ([485],))
        self.assertEqual(self.one("SELECT count(*) FROM rewrite_label WHERE old_sentence_id IN (1103, 1124, 750, 1)"), (0,))

    def test_rerun_is_idempotent(self):
        self.migrate()
        a = rl.ingest(self.conn, SAMPLE)
        b = rl.ingest(self.conn, SAMPLE)
        self.assertEqual((b.run_id, b.written, b.existing), (a.run_id, 0, 14))
        self.assertEqual(self.one("SELECT count(*) FROM annotation_run"), (1,))
        dry = rl.ingest(self.conn, SAMPLE, dry_run=True)
        self.assertEqual((dry.existing, dry.written), (14, 0))

    def test_partial_then_rest(self):
        """跑了一半先入库一次：同一个 run 沿用同一条 annotation_run，后来的文件接着写。"""
        self.migrate()
        d = self.run_dir("half", files=(GOOD,))
        p = d / "labels" / GOOD.name
        h, *labels = load(p)
        dump = lambda path, recs: path.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in recs),    # noqa: E731
                                                  encoding="utf-8")
        dump(p, [h, *labels[:4]])
        a = rl.ingest(self.conn, d)
        dump(d / "labels" / "second.jsonl", [{**h, "batch": "b2"}, *labels[4:]])
        b = rl.ingest(self.conn, d)
        self.assertEqual((a.run_id, a.written + b.written), (b.run_id, 14))
        self.assertEqual(self.one("SELECT params->>'files' FROM annotation_run WHERE run_id = %s", a.run_id), ("2",))

    def test_run_name_conflict(self):
        self.migrate()
        rl.ingest(self.conn, self.run_dir("r1", files=(GOOD,)))
        with self.assertRaises(SystemExit) as e:
            rl.ingest(self.conn, self.run_dir("r1", files=(GOOD,), annotator="other-model"))
        self.assertIn("换一个 run 名称", str(e.exception))

    def test_group_gone_after_realign(self):
        """对齐重算过、组对不上：报“组不存在”，整份跳过。"""
        self.migrate()
        self.conn.execute("DELETE FROM sentence_change WHERE old_sentence_id = 735")
        rep = rl.ingest(self.conn, self.run_dir(files=(GOOD,)))
        self.assertEqual((len(rep.good), rep.written), (0, 0))
        self.assertIn("组不存在：734+735>150", rep.bad[0].errors)

    def test_comparison_renumbered(self):
        """change_id、comparison_id 重新编号，句对没变：照样能入库，视图照样接得上。"""
        self.migrate()
        rl.ingest(self.conn, SAMPLE)
        self.conn.execute("""INSERT INTO text_version VALUES (3)""")
        self.conn.execute("""UPDATE comparison SET comparison_id = 1500 WHERE false""")
        rows = json.loads((SAMPLE / "rows.json").read_text(encoding="utf-8"))
        self.conn.execute("DELETE FROM comparison")                       # 级联删掉 sentence_change
        self.conn.execute("""INSERT INTO comparison (comparison_id, new_version_id, base_version_id, compare_type, aligner)
                             VALUES (1500, 1, 2, 'prev', 'align_v6')""")
        with self.conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO sentence_change (change_id, comparison_id, change_type, old_sentence_id, new_sentence_id, link,
                                                match, placement, content)
                   VALUES (%s, 1500, 'modified', %s, %s, %s, 'paired', 'same', %s)""",
                [(r["change_id"] + 100000, r["old"], r["new"], r["link"], r["content"]) for r in rows])
        self.assertEqual(len(rl.comparison_labels(self.conn, 1500)), 14)
        rep = rl.ingest(self.conn, self.run_dir("again", files=(GOOD,)))
        self.assertEqual(rep.written, 14)
        self.assertIn("对比重算过", "\n".join(rep.lines()))

    def test_view_latest_and_disagree(self):
        self.migrate()
        a = rl.ingest(self.conn, self.run_dir("r1", files=(GOOD,), annotator="m1", created="2026-11-20T00:00:00+00:00"))
        b = rl.ingest(self.conn, self.run_dir(
            "r2", files=(GOOD,), annotator="m2", created="2026-11-21T00:00:00+00:00",
            labels={"748>163": {"label": "structural", "basis": "另一种判法"}}))
        q = """SELECT label, label_run, label_annotator, label_runs, label_disagree FROM sentence_change_labeled
               WHERE old_sentence_id = %s AND new_sentence_id = %s"""
        self.assertEqual(self.one(q, 748, 163), ("structural", b.run_id, "m2", 2, True))
        self.assertEqual(self.one(q, 1191, 563), ("substantive", b.run_id, "m2", 2, False))
        self.assertEqual(self.one(q, 1116, 484), (None, None, None, 0, False))        # 没标签的行
        self.assertEqual(self.one("SELECT count(*) FROM sentence_change_labeled"), self.one("SELECT count(*) FROM sentence_change"))
        lb = rl.comparison_labels(self.conn, 1387)[(748, 163)]
        self.assertEqual((lb.label, lb.runs, lb.disagree), ("structural", 2, True))
        self.assertIn("判过 2 次，判法不一致", lb.line())
        # 较早判的 run 后入库，最新的仍按判断时间
        rl.ingest(self.conn, self.run_dir("r0", files=(GOOD,), annotator="m0", created="2026-11-01T00:00:00+00:00"))
        self.assertEqual(self.one(q, 748, 163)[1:4], (b.run_id, "m2", 3))
        self.assertNotEqual(a.run_id, b.run_id)

    def test_mixed_annotators_in_one_run(self):
        self.migrate()
        d = self.run_dir("mix", files=(GOOD,))
        h, *labels = load(d / "labels" / GOOD.name)
        other = copy.deepcopy(h)
        other["annotator"] = "other"
        (d / "labels" / "z.jsonl").write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in [other, labels[0]]),
                                              encoding="utf-8")
        rep = rl.ingest(self.conn, d)
        self.assertEqual(len(rep.bad), 1)
        self.assertIn("模型不一致", rep.bad[0].errors[0])

    def test_migration_repeatable(self):
        self.migrate()
        rl.ingest(self.conn, SAMPLE)
        self.migrate()
        self.assertEqual(self.one("SELECT count(*) FROM rewrite_label"), (14,))


if __name__ == "__main__":
    unittest.main()
