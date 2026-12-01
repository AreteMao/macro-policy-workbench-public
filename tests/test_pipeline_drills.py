"""故障演练（fetcher/STABILITY.md 第四节的六项，加上单实例、拉取失败、备份恢复）。

  bash tests/run_drills.sh                 # 全部
  bash tests/run_drills.sh -k missing_pdf  # 只跑一项

每项从同一份基线开始：执行报告 2025Q1–2026Q2、例会 2025Q1–2026Q3、工具月报两个月，全部处理完。
平时跑单元测试时不满足环境条件，自动跳过。
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import signal
import time
import unittest
from pathlib import Path

from processing import slots
from tests import drill_env as de

MPR = [("2025Q1", "2025-05-09"), ("2025Q2", "2025-08-15"), ("2025Q3", "2025-11-11"), ("2025Q4", "2026-02-13"),
       ("2026Q1", "2026-05-11"), ("2026Q2", "2026-08-12")]
MPC = [("2025Q1", "2025-03-21"), ("2025Q2", "2025-06-23"), ("2025Q3", "2025-09-26"), ("2025Q4", "2025-12-24"),
       ("2026Q1", "2026-03-20"), ("2026Q2", "2026-06-22"), ("2026Q3", "2026-09-24")]
NEW, NEW_PUB = "2026Q3", "2026-11-16"


@unittest.skipUnless(os.environ.get("PIPELINE_DRILL") == "1", "用 bash tests/run_drills.sh 跑")
class Drills(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.env = e = de.Env(Path(os.environ["DRILL_WORK"]) / "drills")
        e.create_base()
        for p, d in MPR:
            e.site.mpr(p, d, pdf=de.make_pdf(de.mpr_blocks(p), pad=20000))
        for p, d in MPC:
            e.site.mpc(p, d)
        e.site.ops(2026, 9, "2026-10-12")
        e.site.ops(2026, 10, "2026-11-11")
        e.crawl()
        e.pipeline()
        assert e.one("SELECT count(*) FROM document WHERE canonical_version_id IS NOT NULL") == 15, e.out[-3000:]
        e.box["base_site"] = copy.deepcopy(e.site)
        cls.base_out = e.out

    @classmethod
    def tearDownClass(cls):
        cls.env.close()

    def setUp(self):
        self.env.clone_base(self._testMethodName[5:].lower())
        self.addCleanup(self.env.drop)

    # ---- 查询入口（只读账号，和 MCP 服务同一套函数）----
    def q(self, fn: str, **kw):
        from rag import tools
        with self.env.reader() as conn:
            return getattr(tools, fn)(conn, **kw)

    def q_error(self, fn: str, **kw) -> str:
        from rag import tools
        with self.assertRaises(tools.QueryError) as cm:
            self.q(fn, **kw)
        return str(cm.exception)

    def status(self, series: str, period: str) -> dict:
        docs = self.q("list_documents", series=series)["documents"]
        return next((d for d in docs if d["period"] == period), {})

    def found(self, query: str, period: str, series: str = "pbc_mpr") -> bool:
        r = self.q("search", query=query, series=series, period_from=period, period_to=period, qvec=self.vec(query))
        return any(query in x["text"] for x in r["results"])

    @staticmethod
    def vec(text: str) -> str:
        return "[" + ",".join(f"{x:.6f}" for x in de.fake_vector(text)) + "]"

    def mark(self, period: str = NEW, series: str = "pbc_mpr") -> str:
        """查询用的那一版的文本标记。"""
        text = self.env.text_of(series, period)
        for m in ("初版", "新版", "三版"):
            if f"标记为{period}{m}" in text:
                return m
        return ""

    def publish_new(self, mark: str = "初版", **kw) -> None:
        self.env.site.mpr(NEW, NEW_PUB, pdf=de.make_pdf(de.mpr_blocks(NEW, mark), pad=20000), **kw)

    def deliveries(self, period: str = NEW) -> list[tuple]:
        return self.env.sql("""SELECT d.status, d.attempts, d.last_error FROM delivery d JOIN source s USING (source_id)
                               WHERE s.crawl_config ->> 'code' = 'pbc_mpr' AND d.period_label = %s ORDER BY d.delivery_id""", period)

    def assert_complete(self, period: str = NEW, mark: str = "初版") -> None:
        self.assertEqual(self.mark(period), mark)
        st = self.status("pbc_mpr", period)
        self.assertEqual(st.get("status"), "可读、可检索、可对比", st)
        self.assertNotIn("replacement", st)
        self.assertNotIn("missing", st)
        self.assertTrue(self.found(f"标记为{period}{mark}", period))
        r = self.q("compare", period=period, limit=3)
        self.assertGreater(r["summary"]["rows"], 10)
        self.assertEqual(self.env.sql("SELECT count(*) FROM delivery WHERE status IN ('pending', 'failed')"), [(0,)])

    # ------------------------------------------------------------------
    # 0 基线
    # ------------------------------------------------------------------
    def test_baseline(self):
        e = self.env
        for s, p in (("pbc_mpr", "2026Q2"), ("pbc_mpc", "2026Q3")):
            self.assertEqual(self.status(s, p)["status"], "可读、可检索、可对比")
        self.assertEqual(e.one("SELECT count(*) FROM operation_stat"), 10)
        self.assertEqual(e.one("SELECT count(*) FROM signal_status"), e.one(
            "SELECT count(*) FROM comparison c JOIN document d ON d.canonical_version_id = c.new_version_id JOIN doc_series ds USING (series_id) WHERE ds.code = 'pbc_mpr'"))
        self.assertTrue(self.found("标记为2026Q2初版", "2026Q2"))
        # 没有新东西、没有没做完的：只拉取、入库、解析，后面的步骤不跑，也不调接口
        e.box["calls"] = []
        out = e.pipeline()
        self.assertIn("没有没做完的任务", out)
        self.assertNotIn("▶ processing.chunk", out)
        self.assertEqual(e.box["calls"], [])
        # 每个版本的进度都有记录
        self.assertEqual(e.sql("SELECT DISTINCT status FROM version_stage"), [("done",)])
        # 三项运行状态
        out = e.pipeline("--status")
        for want in ("一、各来源最近一次完整扫描官网", "pbc_mpr：20", "二、没做完的任务", "没有", "pbc_mpr：可读 2026Q2，可检索 2026Q2，可对比 2026Q2",
                     "pbc_ops：可读 2026M10，可检索 不适用"):
            self.assertIn(want, out)

    # ------------------------------------------------------------------
    # 1 第一次抓取缺 PDF，下一次补齐
    # ------------------------------------------------------------------
    def test_1_missing_pdf(self):
        e = self.env
        seen0 = e.branch_json("state/pbc_mpr.seen.json")
        path = e.site.mpr(NEW, NEW_PUB, link=False)                      # 页面先发，PDF 还没挂
        e.site.ops(2026, 11, "2026-12-11")                               # 同一次里还有一条正常的
        e.crawl()                                                        # 缺附件先算警告，不算错误
        url = next(u for u in e.branch_json("state/pbc_mpr.pending.json"))
        pend = e.branch_json("state/pbc_mpr.pending.json")[url]
        self.assertTrue(url.endswith(path))
        self.assertEqual((pend["attempts"], pend["kind"]), (1, "incomplete"))
        self.assertIn("没有找到附件", pend["reason"])
        self.assertEqual(e.branch_json("state/pbc_mpr.seen.json"), seen0, "没交付成的不记已抓")
        self.assertEqual(len(e.manifests("pbc_mpr")), len(MPR))
        self.assertEqual(len(e.manifests("pbc_ops")), 3, "同一次里正常的照常交付")
        # 挂上了链接，但下载中断、再是返回网页、再是 404：都不交付，一直留着重试
        self.publish_new()
        pdf = e.site.pages[f"/mpr/{NEW}/report.pdf"][2]
        for n, bad in enumerate((dict(data=pdf, ctype="application/pdf", short=500),
                                 dict(data=b"<!DOCTYPE html><html><body>busy</body></html>", ctype="application/pdf"),
                                 dict(data=b"", ctype="application/pdf"),
                                 dict(data=b"x", status=404)), 2):
            e.site.put(f"/mpr/{NEW}/report.pdf", **bad)
            e.crawl(check=1)
            pend = e.branch_json("state/pbc_mpr.pending.json")[url]
            self.assertEqual((pend["attempts"], pend["kind"]), (n, "error"), pend)
            self.assertNotIn(url, e.branch_json("state/pbc_mpr.seen.json"))
            self.assertEqual(len(e.manifests("pbc_mpr")), len(MPR))
        out = e.pipeline("--status", check=0)
        e.pipeline(check=0)
        self.assertEqual(self.status("pbc_mpr", NEW), {}, "没交付的报告不会出现在查询里")
        # 补齐：完整交付一次
        e.site.put(f"/mpr/{NEW}/report.pdf", pdf, "application/pdf")
        e.crawl()
        self.assertEqual(e.branch_json("state/pbc_mpr.pending.json"), {})
        ms = e.manifests("pbc_mpr")
        self.assertEqual(len(ms), len(MPR) + 1)
        self.assertEqual([(r["role"], r["main"], r["files_in_delivery"], r["published_at"]) for r in ms[-1]],
                         [("detail", False, 2, NEW_PUB), ("attachment", True, 2, NEW_PUB)])
        self.assertTrue(all(r["sha256"] and r["byte_size"] and r["fetched_at"] and r["detail_url"] == url for r in ms[-1]))
        e.crawl()
        self.assertEqual(len(e.manifests("pbc_mpr")), len(MPR) + 1, "再抓一次不会重复交付")
        e.pipeline()
        self.assert_complete()
        self.assertEqual(len(self.deliveries()), 1)
        out = e.pipeline("--status")
        self.assertIn(f"pbc_mpr：可读 {NEW}，可检索 {NEW}，可对比 {NEW}", out)

    # ------------------------------------------------------------------
    # 2 入库成功后在解析或索引前中断
    # ------------------------------------------------------------------
    def test_2_resume_without_manifest(self):
        e = self.env
        self.publish_new()
        e.crawl()
        e.pipeline("--only", "fetcher.sync,fetcher.ingest")              # 入库之后就断了
        self.assertEqual(list((e.data / "inbox" / "manifest").glob("*.jsonl")), [], "清单已经移走")
        self.assertEqual([d[0] for d in self.deliveries()], ["pending"], "待办和原件在同一个事务里登记")
        self.assertIn("解析：", e.pipeline("--status"))
        e.box["embed_down"] = True                                       # 解析、切块做了，向量接口又不通
        out = e.pipeline(check=1)
        self.assertIn("✓ processing.chunk", out)
        self.assertEqual(self.mark(), "初版", "原文可读")
        st = self.status("pbc_mpr", NEW)
        self.assertEqual(st["status"], "可读")
        self.assertTrue(any("句向量" in x for x in st["missing"]), st)
        self.assertEqual(e.one("SELECT count(*) FROM comparison c JOIN document d ON d.canonical_version_id = c.new_version_id WHERE d.period_label = %s AND d.title LIKE '%%执行报告'", NEW), 0,
                         "缺向量不算对比")
        why = e.one("SELECT last_error FROM version_stage WHERE stage = 'embed_sentences' AND status = 'failed'")
        self.assertIn("401", why)
        e.box["embed_down"] = False
        out = e.pipeline()                                               # 没有新清单，也接着做完
        self.assertIn("收件箱是空的", out)
        self.assertIn("没做完的任务", out)
        self.assert_complete()
        self.assertEqual(e.sql("SELECT DISTINCT status FROM version_stage"), [("done",)])
        self.assertIn("没有没做完的任务", e.pipeline())

    def test_2b_killed_mid_stage(self):
        """流水线在切块之后、向量中间被强行杀掉：锁自动释放，已提交的复用，接着做完。"""
        e = self.env
        self.publish_new()
        e.crawl()
        e.box["embed_slow"] = True
        p = e.popen("pipeline.py")
        deadline = time.time() + 120
        while time.time() < deadline and not (e.one("SELECT count(*) FROM text_version v JOIN document d USING (document_id) WHERE d.period_label = %s AND d.title LIKE '%%执行报告'", NEW)
                                              and e.one("SELECT count(*) FROM chunk c JOIN document d USING (document_id) WHERE d.period_label = %s AND d.title LIKE '%%执行报告'", NEW)):
            time.sleep(0.1)
        os.killpg(p.pid, signal.SIGKILL)
        p.wait()
        p.stdout.close()
        n = e.one("SELECT count(*) FROM chunk")
        self.assertGreater(n, 0)
        e.pipeline()
        self.assert_complete()
        self.assertEqual(e.one("SELECT count(*) FROM chunk"), n, "已提交的切块没有重做")
        self.assertEqual(e.one("SELECT count(*) FROM text_version v JOIN document d USING (document_id) WHERE d.period_label = %s AND d.title LIKE '%%执行报告'", NEW), 1)

    # ------------------------------------------------------------------
    # 3 同一份清单重复同步和入库
    # ------------------------------------------------------------------
    def test_3_replay(self):
        e = self.env
        self.publish_new()
        e.crawl()
        e.pipeline()
        before = e.counts()
        ndel = e.one("SELECT count(*) FROM delivery")
        done = e.data / "inbox" / "manifest" / "done"
        for m in done.glob("*.jsonl"):                                   # 全部清单重新放回收件箱，文件只剩档案里的
            shutil.copy(m, e.data / "inbox" / "manifest" / m.name)
        e.pipeline("--force")
        self.assertEqual(e.counts(), before)
        self.assertEqual(e.one("SELECT count(*) FROM delivery"), ndel)
        shutil.rmtree(done)                                              # 本机忘了收过哪些：全部重新拉一遍
        (e.data / "inbox" / "manifest").mkdir(exist_ok=True)
        e.pipeline("--force")
        self.assertEqual(e.counts(), before)
        self.assertEqual(e.one("SELECT count(*) FROM delivery"), ndel)
        # 入库提交之后、清理收件箱之前断电：清单还在收件箱，文件也还在
        last = sorted(done.glob("*pbc_mpr*.jsonl"))[-1]
        shutil.copy(last, e.data / "inbox" / "manifest" / last.name)
        for line in last.read_text(encoding="utf-8").splitlines():
            f = json.loads(line)["file"]
            (e.data / "inbox" / "files").mkdir(parents=True, exist_ok=True)
            shutil.copy(e.data / "raw" / f[:2] / f, e.data / "inbox" / "files" / f)
        e.pipeline()
        self.assertEqual(e.counts(), before)
        # 同样的内容由另一次抓取再交付一遍（云端和本机各抓了一次）：多一条交付记录，原件、版本、结果都还是一份
        (e.data / "state" / "pbc_mpr.seen.json").unlink()
        e.py("-m", "fetcher.crawl", "--source", "pbc_mpr", "--limit", "1")
        e.pipeline()
        self.assertEqual(e.counts(), before)
        self.assertEqual(e.one("SELECT count(*) FROM delivery"), ndel + 1)
        self.assert_complete()

    # ------------------------------------------------------------------
    # 4 坏附件和正常报告一起到达
    # ------------------------------------------------------------------
    def test_4_bad_with_good(self):
        e = self.env
        # 例会有一期新的是正常的；执行报告这一期的 PDF 能下载、但 MinerU 解析不了；月报的文件在数据分支里坏了
        e.site.mpr(NEW, NEW_PUB, pdf=de.make_pdf(None, pad=5000))
        e.site.mpc("2026Q4", "2026-12-24")
        path = e.site.ops(2026, 11, "2026-12-11")
        e.crawl()
        sha = next(r["sha256"] for m in e.manifests("pbc_ops") for r in m if r["url"].endswith(path))
        bad = e.cloud / "inbox" / "files" / f"{sha}.html"
        good = bad.read_bytes()
        bad.write_bytes(good[:-20])
        e.git("add", "-A", cwd=e.cloud)
        e.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "corrupt", cwd=e.cloud)
        e.git("push", "-q", "origin", "HEAD:crawl-data", cwd=e.cloud)
        out = e.pipeline(check=3)                                        # 个别失败，其余做完
        self.assertIn("哈希不一致", out)
        # 正常的按期可用
        self.assertEqual(self.status("pbc_mpc", "2026Q4")["status"], "可读、可检索、可对比")
        # 解析失败的：来源、期次、原因、次数、下次重试都有记录，不出现在查询里
        (status, n, why), = self.deliveries()
        self.assertEqual((status, n), ("failed", 1))
        self.assertIn("MinerU 没有产出", why)
        self.assertEqual(self.status("pbc_mpr", NEW), {})
        st = e.pipeline("--status")
        self.assertIn(f"[pbc_mpr {NEW}] 解析", st)
        self.assertIn("等下次重试", st)
        # 还没到重试时间：不重复试；到了就自动再试
        e.pipeline(check=3)                                              # 坏清单每次拉取都会报，直到修好
        self.assertEqual(self.deliveries()[0][1], 1)
        e.sql("UPDATE delivery SET next_retry_at = now() - interval '1 minute' WHERE status = 'failed'")
        e.pipeline(check=3)
        self.assertEqual(self.deliveries()[0][:2], ("failed", 2))
        # 连续失败够多次：停下等人处理，不再拖住流水线的退出码以外的任何东西
        e.sql("UPDATE delivery SET attempts = 7, next_retry_at = now() - interval '1 minute' WHERE status = 'failed'")
        e.pipeline(check=3)
        self.assertEqual(self.deliveries()[0][:2], ("held", 8))
        self.assertIn("停下等人处理的", e.pipeline("--status"))
        # 数据分支修好，月报补上；官网换了一份好的 PDF，复查时自动交付新的一份
        bad.write_bytes(good)
        e.git("add", "-A", cwd=e.cloud)
        e.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "fix", cwd=e.cloud)
        e.git("push", "-q", "origin", "HEAD:crawl-data", cwd=e.cloud)
        self.publish_new()
        e.crawl("--recheck", "force")
        e.pipeline()
        self.assert_complete()
        self.assertEqual([d[0] for d in self.deliveries()], ["superseded", "parsed"])
        self.assertEqual(self.status("pbc_ops", "2026M11")["status"], self.status("pbc_ops", "2026M10")["status"])

    def test_4b_rejected_manifest(self):
        """清单写坏了（域名不在白名单、文件数不齐）：整份不入库，记下来源、期次、原因；连续失败移到一边，修好能放回来。"""
        e = self.env
        self.publish_new()
        e.site.mpc("2026Q4", "2026-12-24")
        e.crawl()
        e.pipeline("--only", "fetcher.sync")
        inbox = e.data / "inbox" / "manifest"
        m = next(f for f in inbox.glob("*pbc_mpr*.jsonl"))
        good = m.read_text(encoding="utf-8")
        m.write_text(good.splitlines()[0] + "\n", encoding="utf-8")      # 少一行：缺 PDF
        e.pipeline("--skip", "fetcher.sync", check=3)
        self.assertEqual(self.status("pbc_mpc", "2026Q4")["status"], "可读、可检索、可对比", "别的清单照常")
        self.assertEqual(e.one("SELECT count(*) FROM raw_snapshot WHERE http_meta ->> 'list_title' LIKE '2026年第三季度%'"), 0, "整份没有入库")
        row, = e.sql("SELECT source_code, period_label, attempts, held, error FROM ingest_failure")
        self.assertEqual(row[:4], ("pbc_mpr", NEW, 1, False))
        self.assertIn("应有 2 个文件", row[4])
        for _ in range(4):
            e.pipeline("--only", "fetcher.ingest", check=3)
        self.assertTrue((inbox / "held" / m.name).exists())
        self.assertIn("停下等人处理的", e.pipeline("--status"))
        e.pipeline("--only", "fetcher.ingest")                           # 停下的不再拖累退出码
        e.pipeline("--only", "fetcher.sync")                             # 也不会被同步又拉回来
        self.assertEqual(list(inbox.glob("*.jsonl")), [])
        (inbox / "held" / m.name).write_text(good, encoding="utf-8")
        e.py("-m", "fetcher.ingest", "--retry-held")
        e.pipeline()
        self.assert_complete()
        self.assertEqual(e.one("SELECT count(*) FROM ingest_failure WHERE resolved_at IS NULL"), 0)

    # ------------------------------------------------------------------
    # 5 官方换成不同链接且更小的 PDF
    # ------------------------------------------------------------------
    def test_5_smaller_pdf_new_link(self):
        e = self.env
        self.publish_new()
        e.crawl()
        e.pipeline()
        self.assert_complete()
        v1 = e.one("SELECT canonical_version_id FROM document d JOIN doc_series ds USING (series_id) WHERE ds.code = 'pbc_mpr' AND period_label = %s", NEW)
        # 换链接、更小；官网发布日期也改了
        small = de.make_pdf(de.mpr_blocks(NEW, "新版", extra="更正了一处数据。"))
        self.assertLess(len(small), len(e.site.pages[f"/mpr/{NEW}/report.pdf"][2]))
        e.site.mpr(NEW, "2026-11-20", pdf=small, pdf_path=f"/mpr/{NEW}/report_v2.pdf")
        self.assertIn("没变", e.crawl())                                 # 没到复查间隔
        self.assertEqual(len(e.manifests("pbc_mpr")), len(MPR) + 1)
        out = e.crawl("--recheck", "force")
        self.assertIn("内容变了", out)
        self.assertEqual(len(e.manifests("pbc_mpr")), len(MPR) + 2)
        self.assertEqual([r["url"].rsplit("/", 1)[1] for r in e.manifests("pbc_mpr")[-1] if r["main"]], ["report_v2.pdf"])
        e.pipeline("--only", "fetcher.sync,fetcher.ingest,processing.parse")
        st = self.status("pbc_mpr", NEW)                                 # 新版进入待办，查询仍用上一版
        self.assertIn("上一版", st["replacement"])
        self.assertEqual((self.mark(), st["published"], st["status"]), ("初版", NEW_PUB, "可读、可检索、可对比"))
        e.pipeline()
        self.assert_complete(mark="新版")
        st = self.status("pbc_mpr", NEW)
        self.assertEqual(st["published"], "2026-11-20", "元数据和正文一起切换")
        self.assertFalse(self.found(f"标记为{NEW}初版", NEW), "检索只出新版")
        # 历史快照可追溯：两份 PDF 的原件、两次交付各自的页面和附件、两个文本版本都在
        files = e.sql("""SELECT d.delivery_id, r.url, f.is_main FROM delivery d JOIN delivery_file f USING (delivery_id) JOIN raw_snapshot r USING (snapshot_id)
                         WHERE d.period_label = %s AND f.role = 'attachment' ORDER BY 1""", NEW)
        mine = [f for f in files if "/mpr/" in f[1]]
        self.assertEqual([f[1].rsplit("/", 1)[1] for f in mine], ["report.pdf", "report_v2.pdf"])
        self.assertEqual(e.one("SELECT count(*) FROM text_version WHERE document_id = (SELECT document_id FROM text_version WHERE version_id = %s)", v1), 2)
        for (path,) in e.sql("SELECT storage_path FROM raw_snapshot WHERE url LIKE %s", f"%/mpr/{NEW}/report%"):
            self.assertTrue((e.data / path).exists())
        # 后一期（没有）和这一期的对比都在新版本上，旧版本的对比留着但查询不用
        self.assertEqual(self.q("compare", period=NEW, limit=1)["new"]["published"], "2026-11-20")
        # 同一网址换内容
        e.site.put(f"/mpr/{NEW}/report_v2.pdf", de.make_pdf(de.mpr_blocks(NEW, "三版"), pad=9000), "application/pdf")
        e.crawl("--recheck", "force")
        e.pipeline()
        self.assert_complete(mark="三版")
        # 又换回第二版那份文件：不重新解析，直接切回去
        nv = e.one("SELECT count(*) FROM text_version")
        e.site.put(f"/mpr/{NEW}/report_v2.pdf", small, "application/pdf")
        e.crawl("--recheck", "force")
        e.box["calls"] = []
        out = e.pipeline()
        self.assertIn("这份正文解析过", out)
        self.assert_complete(mark="新版")
        self.assertEqual(e.one("SELECT count(*) FROM text_version"), nv)
        self.assertNotIn("embed", e.box["calls"], "块和向量都还在，不重算")

    def test_5b_rename_same_text(self):
        """附件换了网址、内容没变：登记新快照，不新建文本版本，后面的步骤不跑。"""
        e = self.env
        self.publish_new()
        e.crawl()
        e.pipeline()
        before = e.counts()
        pdf = e.site.pages[f"/mpr/{NEW}/report.pdf"][2]
        e.site.mpr(NEW, NEW_PUB, pdf=pdf, pdf_path=f"/mpr/{NEW}/renamed.pdf")
        e.crawl("--recheck", "force")
        out = e.pipeline()
        self.assertIn("正文没变", out)
        self.assertNotIn("▶ processing.chunk", out)
        after = e.counts()
        self.assertEqual({k: v for k, v in after.items() if k != "raw_snapshot"}, {k: v for k, v in before.items() if k != "raw_snapshot"})
        self.assertGreater(after["raw_snapshot"], before["raw_snapshot"])
        self.assert_complete()

    def test_5c_shrunk_needs_review(self):
        """新版比现用版本短一大半：不采用，停下等人核对；核对过可以放行。"""
        e = self.env
        self.publish_new()
        e.crawl()
        e.pipeline()
        e.site.put(f"/mpr/{NEW}/report.pdf", de.make_pdf(de.mpr_blocks(NEW, "新版", sentences=0)[:6]), "application/pdf")
        e.crawl("--recheck", "force")
        e.pipeline(check=3)
        self.assertEqual(self.mark(), "初版")
        status, _n, why = self.deliveries()[-1]
        self.assertEqual(status, "held")
        self.assertIn("差得太多", why)
        did = e.one("SELECT max(delivery_id) FROM delivery")
        e.py("-m", "processing.parse", "--accept", str(did))
        e.pipeline()
        self.assert_complete_short()

    def assert_complete_short(self):
        self.assertEqual(self.mark(), "新版")
        self.assertEqual(self.status("pbc_mpr", NEW)["status"], "可读、可检索、可对比")

    # ------------------------------------------------------------------
    # 6 暂停新版本的索引或信号生成
    # ------------------------------------------------------------------
    def test_6_paused_index(self):
        e = self.env
        self.publish_new()
        e.crawl()
        # 新报告：索引停着，原文先可读，查询状态准确
        e.box["embed_down"] = True
        e.pipeline(check=1)
        st = self.status("pbc_mpr", NEW)
        self.assertEqual(st["status"], "可读")
        r = self.q("search", query="适度宽松", series="pbc_mpr", period_from=NEW, mode="keyword")
        self.assertTrue(any(NEW in x for x in r["not_searchable_yet"]), r.get("not_searchable_yet"))
        self.assertIn("还差", self.q_error("compare", period=NEW))
        latest = next(s for s in self.q("list_documents")["series"] if s["series"] == "pbc_mpr")["latest_available"]
        self.assertEqual(latest, {"可读": NEW, "可检索": "2026Q2", "可对比": "2026Q2"})
        e.box["embed_down"] = False
        e.pipeline()
        self.assert_complete()
        # 已有报告换版本：索引停着，检索、对比都还是上一版
        rows = self.q("compare", period=NEW, limit=1)["summary"]["rows"]
        e.site.put(f"/mpr/{NEW}/report.pdf", de.make_pdf(de.mpr_blocks(NEW, "新版", extra="又加了一句话。")), "application/pdf")
        e.crawl("--recheck", "force")
        e.box["embed_down"] = True
        e.pipeline(check=1)
        st = self.status("pbc_mpr", NEW)
        self.assertEqual((st["status"], self.mark()), ("可读、可检索、可对比", "初版"))
        self.assertIn("句向量", st["replacement"])
        self.assertTrue(self.found(f"标记为{NEW}初版", NEW))
        self.assertFalse(self.found(f"标记为{NEW}新版", NEW))
        self.assertEqual(self.q("compare", period=NEW, limit=1)["summary"]["rows"], rows)
        self.assertIn("没有切换，查询仍用上一版", e.out)
        e.box["embed_down"] = False
        e.pipeline()
        self.assert_complete(mark="新版")

    def test_6b_signals_fail_rolls_back(self):
        """换版本时信号算不出来：整个切换回滚，查询仍是上一版；修好以后切换。往期换版本，后面各期的信号跟着重算。"""
        e = self.env
        e.site.put("/mpr/2025Q4/report.pdf", de.make_pdf(de.mpr_blocks("2025Q4", "新版", extra="补充一句说明。")), "application/pdf")
        e.crawl("--recheck", "force")                                    # 发布早、又不是最近两条：平时不复查
        self.assertEqual(len(e.manifests("pbc_mpr")), len(MPR))
        e.crawl("--refetch", "2025年第四季度")                            # 点名重新核对
        self.assertEqual(len(e.manifests("pbc_mpr")), len(MPR) + 1)
        before = {k: e.one(f"SELECT count(*) FROM {k}") for k in ("comparison", "change_signal")}
        q1 = self.q("compare", period="2026Q1", limit=1)["summary"]
        when = e.one("SELECT max(computed_at) FROM signal_status")
        table = e.code / "config" / "dict" / "indicators.toml"
        text = table.read_text(encoding="utf-8")
        try:
            table.write_text("这不是 toml = [", encoding="utf-8")        # 信号的核心表坏了
            e.pipeline(check=None)
            self.assertNotEqual(e.rc, 0)
        finally:
            table.write_text(text, encoding="utf-8")
        self.assertEqual(self.mark("2025Q4"), "初版")
        self.assertEqual(self.q("compare", period="2026Q1", limit=1)["summary"], q1, "相邻期的对比没动")
        self.assertEqual({k: e.one(f"SELECT count(*) FROM {k}") for k in before}, before, "切换整个回滚，没有留下半套")
        why = e.one("SELECT last_error FROM version_stage WHERE stage = 'publish' AND status = 'failed'")
        self.assertIn("TOML", why)
        self.assertIn("切换", e.pipeline("--status"))
        e.pipeline()
        self.assert_complete("2025Q4", "新版")
        # 上一期、去年同期、后一期的对比都换到新版本上
        self.assertEqual(self.q("compare", period="2026Q1", limit=1)["base"]["period"], "2025Q4")
        self.assertGreater(e.one("""SELECT count(*) FROM comparison c JOIN document d ON d.canonical_version_id = c.base_version_id
                                    WHERE d.period_label = '2025Q4' AND d.title LIKE '%%执行报告'"""), 0)
        # 后面各期的信号都重算过，没有残留的“要重算”
        self.assertEqual(e.one("SELECT count(*) FROM signal_status WHERE params ? 'stale'"), 0)
        self.assertEqual(e.one("""SELECT count(*) FROM signal_status st JOIN comparison c USING (comparison_id)
                                  JOIN document n ON n.canonical_version_id = c.new_version_id JOIN document o ON o.canonical_version_id = c.base_version_id
                                  WHERE n.period_label >= '2025Q4' AND n.title LIKE '%%执行报告' AND st.computed_at <= %s""", when), 0)
        # 摘要也能生成
        from rag import docfiles
        out = e.root / "files"
        with e.reader() as conn:
            pc = docfiles.prepare_comparison(conn, "2025Q4", out_dir=out)
        self.assertTrue(all(Path(f["path"]).exists() for f in pc["files"].values()))

    def test_6c_mpc_and_ops_replacement(self):
        """例会和数字表按各自的系列配置切换：例会要对比，数字表以数值入库为准。"""
        e = self.env
        e.site.mpc("2026Q3", "2026-09-24", mark="新版")
        e.site.ops(2026, 10, "2026-11-11", add=7)
        e.crawl("--recheck", "force")
        e.box["embed_down"] = True
        e.pipeline(check=1)
        self.assertEqual(self.mark("2026Q3", "pbc_mpc"), "初版")
        self.assertEqual(e.one("SELECT max(injection) FROM current_operation_stat WHERE period_label = '2026M10'"), 111, "数字表不等向量，直接切换")
        e.box["embed_down"] = False
        e.pipeline()
        self.assertEqual(self.mark("2026Q3", "pbc_mpc"), "新版")
        self.assertEqual(self.status("pbc_mpc", "2026Q3")["status"], "可读、可检索、可对比")
        # 数字表版式不对：不入库、不切换，有记录
        path = "/ops/202610/index.html"
        e.site.put(path, e.site.pages[path][2].replace("投放</td><td>回笼".encode(), "投放额</td><td>回笼".encode()))
        e.crawl("--recheck", "force")
        e.pipeline(check=3)
        self.assertEqual(e.one("SELECT max(injection) FROM current_operation_stat WHERE period_label = '2026M10'"), 111)
        self.assertIn("表头变了", e.one("SELECT last_error FROM delivery WHERE status = 'failed'"))

    # ------------------------------------------------------------------
    # 其他要求
    # ------------------------------------------------------------------
    def test_7_single_instance(self):
        e = self.env
        e.box["embed_slow"] = True
        self.publish_new()
        e.crawl()
        p = e.popen("pipeline.py")
        lock = e.data / "locks" / "writer.lock"
        deadline = time.time() + 30
        while time.time() < deadline and not (lock.exists() and lock.read_text()):
            time.sleep(0.05)
        for args in (("pipeline.py",), ("-m", "fetcher.ingest"), ("-m", "fetcher.sync"), ("-m", "processing.parse"), ("-m", "fetcher.crawl")):
            e.py(*args, check=75)
        self.assertIn("另一个写入流程正在跑", e.out)
        out, _ = p.communicate(timeout=200)
        self.assertEqual(p.returncode, 0, out[-2000:])
        self.assert_complete()

    def test_7b_sync_failure_still_processes_local(self):
        e = self.env
        self.publish_new()
        e.crawl()
        e.pipeline("--only", "fetcher.sync")                             # 收件箱里已经有了
        e.git("remote", "set-url", "origin", str(e.root / "nowhere.git"), cwd=e.code)
        out = e.pipeline(check=1)
        self.assertIn("fetcher.sync 没跑成", out)
        self.assert_complete()
        self.assertIn("拉取失败", e.pipeline(check=1))

    def test_7c_push_state_only_archived(self):
        """--push-state 只推原文已经归档的条目。"""
        e = self.env
        f = e.data / "state" / "pbc_mpr.seen.json"
        st = json.loads(f.read_text(encoding="utf-8"))
        some = next(iter(st))
        st[some + "?lost"] = {"title": "没归档的一期", "date": "2020-01-01", "sha256": "ab" * 32, "attachments": [], "fetched_at": "2026-11-20T00:00:00+00:00"}
        st[some + "?ok"] = {**st[some], "title": "归档过的一期"}
        f.write_text(json.dumps(st), encoding="utf-8")
        e.py("-m", "fetcher.sync", "--push-state", check=3)
        self.assertIn("没归档的一期", e.out)
        pushed = e.branch_json("state/pbc_mpr.seen.json")
        self.assertIn(some + "?ok", pushed)
        self.assertNotIn(some + "?lost", pushed)

    def test_7d_chunker_change_keeps_old_index(self):
        """换切块策略：新块的向量没补齐之前，检索仍用旧块；补齐以后用新的，不会两套都出来。"""
        e = self.env
        e.sql("""INSERT INTO chunk (version_id, document_id, chunker, ordinal, chunk_type, heading_path, header, text, char_start, char_end,
                                    first_sentence_id, last_sentence_id, tokens)
                 SELECT version_id, document_id, 'section_v2', ordinal, chunk_type, heading_path, header, text, char_start, char_end,
                        first_sentence_id, last_sentence_id, tokens FROM chunk WHERE chunker = 'section_v1'""")
        ids = lambda: {x["chunk_id"] for x in self.q("search", query="适度宽松", mode="keyword", k=20)["results"]}   # noqa: E731
        old = ids()
        kinds = lambda s: {r[0] for r in e.sql("SELECT DISTINCT chunker FROM chunk WHERE chunk_id = ANY(%s)", list(s))}   # noqa: E731
        self.assertEqual(kinds(old), {"section_v1"})
        self.assertIsNone(self.q("search", query="适度宽松", mode="keyword").get("not_searchable_yet"))
        e.sql("""INSERT INTO chunk_embedding (chunk_id, model, embedding)
                 SELECT n.chunk_id, ce.model, ce.embedding FROM chunk n JOIN chunk o ON o.version_id = n.version_id AND o.ordinal = n.ordinal AND o.chunker = 'section_v1'
                 JOIN chunk_embedding ce ON ce.chunk_id = o.chunk_id WHERE n.chunker = 'section_v2'""")
        self.assertEqual(kinds(ids()), {"section_v2"})

    def test_7e_parser_upgrade_keeps_old_until_ready(self):
        """解析器升级：全部重解析成替代版本，逐份切换；中途查询一直可用。"""
        e = self.env
        src = e.code / "processing" / "parse.py"
        text = src.read_text(encoding="utf-8")
        try:
            src.write_text(text.replace('SEGMENTER = "blocks_v3"', 'SEGMENTER = "blocks_v4"'), encoding="utf-8")
            e.box["embed_down"] = True
            e.pipeline(check=None)
            # 句子一样，向量按文字复用；块向量要调接口，接口停着：执行报告、例会都没切换，数字表切换了
            self.assertEqual(e.one("SELECT count(*) FROM document WHERE pending_version_id IS NOT NULL"), 13)
            for p, _ in MPR:
                self.assertEqual(self.status("pbc_mpr", p)["status"], "可读、可检索、可对比")
            e.box["embed_down"] = False
            e.pipeline()
        finally:
            src.write_text(text, encoding="utf-8")
        self.assertEqual(e.one("SELECT count(*) FROM document WHERE pending_version_id IS NOT NULL"), 0)
        self.assertEqual(e.one("SELECT count(*) FROM document d JOIN text_version v ON v.version_id = d.canonical_version_id WHERE v.parser LIKE '%%blocks_v4'"), 15)
        for p, _ in MPR:
            self.assertEqual(self.status("pbc_mpr", p)["status"], "可读、可检索、可对比")

    def test_7g_rule_changes_reschedule(self):
        """规则变了：只重排受影响的工作，没有新清单也会做；重算写入之前仍可查旧的。"""
        e = self.env
        self.assertIn("没有没做完的任务", e.pipeline())
        # 配对模型变了：对比重算，信号跟着重算；切块、向量不动
        old = e.one("SELECT max(comparison_id) FROM comparison")
        n = e.one("SELECT count(*) FROM comparison")
        model = e.code / "eval" / "align_v6_model.json"
        text = model.read_text(encoding="utf-8")
        model.write_text(text + "\n", encoding="utf-8")
        try:
            e.box["calls"] = []
            out = e.pipeline("--status")
            self.assertIn(f"对比的规则变了，{n} 组要重算", out)
            e.pipeline()
            self.assertEqual((e.one("SELECT count(*) FROM comparison"), e.box["calls"]), (n, []))
            self.assertGreater(e.one("SELECT min(comparison_id) FROM comparison"), old)
            self.assertEqual(self.status("pbc_mpr", "2026Q2")["status"], "可读、可检索、可对比")
            self.assertIn("没有没做完的任务", e.pipeline())
        finally:
            model.write_text(text, encoding="utf-8")
        e.pipeline()
        # 信号的核心表变了：只重算信号
        cmp = e.one("SELECT min(comparison_id) FROM comparison")
        table = e.code / "config" / "dict" / "indicators.toml"
        text = table.read_text(encoding="utf-8")
        table.write_text(text + "\n# 演练\n", encoding="utf-8")
        try:
            when = e.one("SELECT max(computed_at) FROM signal_status")
            self.assertIn("信号的规则、核心表或标签变了", e.pipeline())
            self.assertEqual(e.one("SELECT count(*) FROM signal_status WHERE computed_at <= %s", when), 0)
            self.assertEqual(e.one("SELECT min(comparison_id) FROM comparison"), cmp)
        finally:
            table.write_text(text, encoding="utf-8")
        e.pipeline()
        # 重点表述清单变了：重建出现记录
        ph = e.code / "config" / "phrases.toml"
        text = ph.read_text(encoding="utf-8")
        ph.write_text(text + '\n[[phrase]]\ntext = "综合运用多种货币政策工具"\ncategory = "instrument"\n', encoding="utf-8")
        try:
            self.assertIn("清单改了 1 处", e.pipeline("--status"))
            e.pipeline()
            self.assertGreater(e.one("SELECT count(*) FROM phrase_occurrence po JOIN phrase p USING (phrase_id) WHERE p.text = '综合运用多种货币政策工具'"), 0)
            self.assertIn("没有没做完的任务", e.pipeline())
        finally:
            ph.write_text(text, encoding="utf-8")

    def test_7h_extractor_upgrade_from_legacy(self):
        """画像抽取器升版本，库里是正式库那样的旧状态（画像是 slots_v1、对比没有指纹）：
        画像重抽，对比全部重算并记上指纹，信号跟着重算；不调付费接口，跑完没有没做完的任务。"""
        e = self.env
        self.assertIn("没有没做完的任务", e.pipeline())
        n, last = e.one("SELECT count(*) FROM comparison"), e.one("SELECT max(comparison_id) FROM comparison")
        signals = e.one("SELECT count(*) FROM signal_status")
        for t in ("sentence_profile", "sentence_time", "sentence_value"):
            e.sql(f"UPDATE {t} SET extractor = 'slots_v1'")
        e.sql("UPDATE comparison SET deps = NULL")
        out = e.pipeline("--status")
        self.assertIn("句没有画像", out)
        self.assertIn(f"对比的规则变了，{n} 组要重算", out)
        e.box["calls"] = []
        e.pipeline()
        self.assertEqual(e.box["calls"], [])
        self.assertEqual(e.one("SELECT count(*) FROM comparison"), n)
        self.assertGreater(e.one("SELECT min(comparison_id) FROM comparison"), last)
        self.assertEqual(e.one("SELECT count(*) FROM comparison WHERE deps IS NULL"), 0)
        self.assertEqual(e.one("SELECT count(*) FROM sentence s WHERE NOT EXISTS (SELECT 1 FROM sentence_profile p "
                               "WHERE p.sentence_id = s.sentence_id AND p.extractor = %s)", slots.EXTRACTOR), 0)
        self.assertEqual(e.one("SELECT count(*) FROM signal_status st JOIN comparison c USING (comparison_id)"), signals)
        self.assertEqual(self.status("pbc_mpr", "2026Q2")["status"], "可读、可检索、可对比")
        self.assertIn("没有没做完的任务", e.pipeline())

    def test_7f_late_history(self):
        """后来补进一期历史（系列中间缺的那一期）：它自己和后一期的对比补上，后面各期的信号重算。"""
        e = self.env
        e.site.mpr("2024Q4", "2025-02-13", pdf=de.make_pdf(de.mpr_blocks("2024Q4")))
        e.crawl()
        when = e.one("SELECT max(computed_at) FROM signal_status")
        e.pipeline()
        self.assertEqual(self.q("compare", period="2025Q1", limit=1)["base"]["period"], "2024Q4")
        self.assertEqual(e.one("""SELECT count(*) FROM signal_status st JOIN comparison c USING (comparison_id)
                                  JOIN document n ON n.canonical_version_id = c.new_version_id WHERE n.title LIKE '%%执行报告' AND st.computed_at <= %s""", when), 0)

    def test_8_backup_restore(self):
        """备份和恢复演练：恢复到临时库核对行数、原文哈希；备份坏了要能看出来。"""
        e = self.env
        dest = e.root / "backup"
        e.py("deploy/backup.py", "backup", str(dest))
        snap = next(dest.glob("20*"))
        e.py("deploy/backup.py", "check", str(snap))
        self.assertIn("恢复演练通过", e.out)
        self.assertEqual(e.one("SELECT count(*) FROM pg_database WHERE datname = 'policydb_restore_check'"), 0, "临时库已删掉")
        f = next(p for p in (snap / "data" / "raw").rglob("*.pdf"))
        f.write_bytes(f.read_bytes()[:-1])
        e.py("deploy/backup.py", "check", str(snap), check=1)
        self.assertIn("原文内容不对", e.out)


if __name__ == "__main__":
    unittest.main()
