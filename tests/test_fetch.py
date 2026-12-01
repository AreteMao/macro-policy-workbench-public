"""抓取、同步、入库里不需要数据库和网络的部分。整条链路见 tests/test_pipeline_drills.py。"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fetcher import common, crawl, ingest, sync
from fetcher.period import cn_to_int, period_from_title, title_period

ROOT = Path(__file__).resolve().parent.parent
PDF = b"%PDF-1.4\n" + b"x" * 100 + b"\n%%EOF\n"


def cfg(**kw) -> common.SourceConfig:
    raw = kw.pop("raw", {"document": {"text_from": "attachment", "published_meta": "PubDate",
                                      "title_pattern": r"(?P<year>\d{4})年第(?P<quarter>[一二三四])季度中国货币政策执行报告"}})
    base = dict(code="pbc_mpr", name="n", channel="c", base_url="https://www.pbc.gov.cn", allowed_hosts=["www.pbc.gov.cn"],
                list_urls=["https://www.pbc.gov.cn/list"], item_selector="td", link_selector="a", attachment_selector="a[href$='.pdf' i]",
                expect_attachments=True, raw=raw)
    return common.SourceConfig(**{**base, **kw})


def dl(url: str, data: bytes = PDF, text: str = "") -> crawl.Download:
    return crawl.Download(url, url, data, common.sha256_bytes(data), crawl.expected_ext(url, None), None, {}, "2026-11-24T00:00:00+00:00", text)


class FakeFetcher:
    """按地址返回固定内容；记下请求过什么。"""

    def __init__(self, pages: dict) -> None:
        self.pages, self.hits = pages, []

    def get(self, url, min_interval, max_bytes, attempts=3):
        self.hits.append(url)
        status, ctype, data, length = self.pages[url]
        headers = {"Content-Type": ctype} | ({"Content-Length": str(length)} if length is not None else {})
        return SimpleNamespace(status_code=status, url=url, headers=headers, request=SimpleNamespace(url=url)), data


class Download(unittest.TestCase):
    def get(self, data, ctype="application/pdf", length="auto", status=200, url="https://www.pbc.gov.cn/a.pdf"):
        n = len(data) if length == "auto" else length
        return crawl.download(FakeFetcher({url: (status, ctype, data, n)}), cfg(), url)

    def bad(self, msg: str, *a, **kw):
        with self.assertRaises(crawl.BadDownload) as cm:
            self.get(*a, **kw)
        self.assertIn(msg, str(cm.exception))

    def test_ok(self):
        d = self.get(PDF)
        self.assertEqual((d.ext, d.sha256, d.mime), (".pdf", common.sha256_bytes(PDF), "application/pdf"))
        self.assertEqual(self.get(PDF, ctype="application/octet-stream").ext, ".pdf")

    def test_rejects(self):
        self.bad("没下完", PDF, length=len(PDF) + 1)
        self.bad("返回了网页", b"<!DOCTYPE html><html></html>")
        self.bad("返回了网页", b"<!DOCTYPE html><html></html>", ctype="text/html")      # 地址写明 .pdf，响应头是网页
        self.bad("文件头不对", b"abc")
        self.bad("空文件", b"")
        self.bad("HTTP 404", PDF, status=404)
        self.bad("没有结尾标记", PDF[:-7], length=None)                                # 没给长度，又没有结尾：可能没下完
        self.assertTrue(self.get(PDF[:-7]))                                            # 给了长度而且对得上：收下
        self.bad("不像 HTML", PDF, ctype="text/html", url="https://www.pbc.gov.cn/index.html")

    def test_redirect_off_whitelist(self):
        f = FakeFetcher({"https://www.pbc.gov.cn/a.pdf": (200, "application/pdf", PDF, len(PDF))})
        real = f.get
        f.get = lambda *a, **k: (lambda r, d: (SimpleNamespace(**{**r.__dict__, "url": "https://evil.example/a.pdf"}), d))(*real(*a, **k))
        with self.assertRaises(crawl.BadDownload):
            crawl.download(f, cfg(), "https://www.pbc.gov.cn/a.pdf")

    def test_gzip_length_ignored(self):
        url = "https://www.pbc.gov.cn/index.html"
        f = FakeFetcher({url: (200, "text/html", b"<html></html>", 5)})
        real = f.get
        f.get = lambda *a, **k: (lambda r, d: (SimpleNamespace(**{**r.__dict__, "headers": {**r.headers, "Content-Encoding": "gzip"}}), d))(*real(*a, **k))
        self.assertEqual(crawl.download(f, cfg(), url).ext, ".html")


class Choose(unittest.TestCase):
    T = "2026年第三季度中国货币政策执行报告"

    def test_single(self):
        a = dl("https://www.pbc.gov.cn/a.pdf")
        self.assertIs(crawl.choose_main(cfg(), self.T, [a]), a)
        self.assertIsNone(crawl.choose_main(cfg(), self.T, []))

    def test_title_beats_size(self):
        big = dl("https://www.pbc.gov.cn/annex.pdf", PDF + b"x" * 999 + b"%%EOF", "附录")
        rep = dl("https://www.pbc.gov.cn/r.pdf", PDF, "2026年第三季度 中国货币政策执行报告")
        self.assertIs(crawl.choose_main(cfg(), self.T, [big, rep]), rep)
        self.assertIs(crawl.choose_main(cfg(), self.T, [big, dl("https://www.pbc.gov.cn/r.pdf", PDF, "正文")]), big)

    def test_configured(self):
        a, b = dl("https://www.pbc.gov.cn/a.pdf", text="全文"), dl("https://www.pbc.gov.cn/b.pdf", PDF + b" " * 50, "英文版")
        self.assertIs(crawl.choose_main(cfg(main_attachment="全文"), self.T, [b, a]), a)
        self.assertIsNone(crawl.choose_main(cfg(main_attachment="没有"), self.T, [a, b]))


class Fingerprint(unittest.TestCase):
    def test_attachment(self):
        p1, p2 = dl("https://www.pbc.gov.cn/i.html", b"<html>1</html>"), dl("https://www.pbc.gov.cn/i.html", b"<html>2</html>")
        a, b = dl("https://www.pbc.gov.cn/a.pdf"), dl("https://www.pbc.gov.cn/b.pdf")
        c = cfg()
        self.assertEqual(crawl.fingerprint(c, p1, [a], "d"), crawl.fingerprint(c, p2, [a], "d"), "页面上别的变动不算")
        self.assertNotEqual(crawl.fingerprint(c, p1, [a], "d"), crawl.fingerprint(c, p1, [b], "d"), "换了网址")
        self.assertNotEqual(crawl.fingerprint(c, p1, [a], "d"), crawl.fingerprint(c, p1, [dl(a.url, PDF + b"x%%EOF")], "d"), "换了内容")
        self.assertNotEqual(crawl.fingerprint(c, p1, [a], "d"), crawl.fingerprint(c, p1, [a], "e"), "换了发布日期")

    def test_html_body_only(self):
        c = cfg(raw={"document": {"text_from": "html", "body_selector": "#zoom"}}, attachment_selector=None, expect_attachments=False)
        page = lambda n, t: dl("https://www.pbc.gov.cn/i.html", f"<html><i>访问 {n}</i><div id=zoom>{t}</div></html>".encode())  # noqa: E731
        self.assertEqual(crawl.fingerprint(c, page(1, "甲"), [], "d"), crawl.fingerprint(c, page(2, " 甲\n"), [], "d"))
        self.assertNotEqual(crawl.fingerprint(c, page(1, "甲"), [], "d"), crawl.fingerprint(c, page(1, "乙"), [], "d"))


class Runs(unittest.TestCase):
    """一次运行：交付、待重试、复查。目录换成临时的。"""

    LIST, PAGE, FILE = "https://www.pbc.gov.cn/list", "https://www.pbc.gov.cn/p/index.html", "https://www.pbc.gov.cn/p/a.pdf"
    TITLE = "2026年第三季度中国货币政策执行报告"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for mod, name, sub in ((crawl, "INBOX_FILES", "files"), (crawl, "INBOX_MANIFEST", "manifest"), (crawl, "STATE_DIR", "state"),
                               (crawl, "REPORTS_DIR", "reports"), (crawl, "PROPOSALS_DIR", "proposals")):
            p = mock.patch.object(mod, name, self.dir / sub)
            p.start()
            self.addCleanup(p.stop)
        self.today = common.utcnow().date().isoformat()
        self.pages = {self.LIST: (200, "text/html", f'<html><table><tr><td><a href="/p/index.html">{self.TITLE}</a><b>{self.today}</b></td></tr></table></html>'.encode(), None)}
        self.page(self.FILE)
        self.file(PDF)
        self.cfg = cfg(date_selector="b")

    def page(self, link: str | None) -> None:
        a = f'<a href="{link}">{self.TITLE}</a>' if link else ""
        self.pages[self.PAGE] = (200, "text/html", f'<html><meta name="PubDate" content="{self.today}">{a}</html>'.encode(), None)

    def file(self, data: bytes, url: str | None = None, length="auto") -> None:
        self.pages[url or self.FILE] = (200, "application/pdf", data, len(data) if length == "auto" else length)

    def go(self, **kw) -> dict:
        run = crawl.Run(self.cfg, False)
        run.execute(FakeFetcher(self.pages), kw.get("limit"), kw.get("recheck", "auto"))
        return run.report

    def manifests(self) -> list[Path]:
        return sorted((self.dir / "manifest").glob("*.jsonl")) if (self.dir / "manifest").exists() else []

    def test_no_manifest_until_complete(self):
        self.page(None)
        r = self.go()
        self.assertEqual((len(r["pending"]), r["errors"], self.manifests()), (1, [], []))
        self.assertEqual(list((self.dir / "files").glob("*")) if (self.dir / "files").exists() else [], [], "没交付成的不落盘")
        self.assertFalse((self.dir / "state" / "pbc_mpr.seen.json").exists())
        self.page(self.FILE)
        self.file(PDF, length=len(PDF) + 9)
        r = self.go()
        self.assertEqual((r["pending"][0]["attempts"], len(r["errors"]), self.manifests()), (2, 1, []))
        self.file(PDF)
        r = self.go()
        self.assertEqual((len(r["delivered"]), len(self.manifests())), (1, 1))
        self.assertEqual(crawl._load_json(self.dir / "state" / "pbc_mpr.pending.json"), {})

    def test_pending_survives_leaving_the_list(self):
        self.page(None)
        self.go()
        self.pages[self.LIST] = (200, "text/html", f'<html><table><tr><td><a href="/q/index.html">{self.TITLE}</a></td></tr></table></html>'.encode(), None)
        self.pages["https://www.pbc.gov.cn/q/index.html"] = self.pages[self.PAGE]
        self.page(self.FILE)
        self.assertIn(self.PAGE, [d["url"] for d in self.go()["delivered"]])

    def test_overdue_pending_is_error(self):
        self.page(None)
        self.assertEqual(self.go()["errors"], [])
        p = self.dir / "state" / "pbc_mpr.pending.json"
        st = crawl._load_json(p)
        st[self.PAGE]["first_tried_at"] = (common.utcnow() - timedelta(hours=25)).isoformat()
        p.write_bytes(crawl._dump(st))
        self.assertEqual(len(self.go()["errors"]), 1)

    def test_recheck_interval_and_change(self):
        self.assertEqual(len(self.go()["delivered"]), 1)
        r = self.go()
        self.assertEqual((r["rechecked"], r["delivered"]), (0, []), "没到间隔不复查")
        r = self.go(recheck="force")
        self.assertEqual((r["rechecked"], r["unchanged"], r["delivered"]), (1, 1, []))
        p = self.dir / "state" / "pbc_mpr.seen.json"
        st = crawl._load_json(p)
        st[self.PAGE]["checked_at"] = (common.utcnow() - timedelta(hours=25)).isoformat()
        p.write_bytes(crawl._dump(st))
        self.page("https://www.pbc.gov.cn/p/b.pdf")                       # 换网址、更小
        self.file(b"%PDF-1.4\n%%EOF\n", "https://www.pbc.gov.cn/p/b.pdf")
        r = self.go()
        self.assertEqual([d["reason"] for d in r["delivered"]], ["changed"])
        self.assertEqual(len(self.manifests()), 2)
        self.assertEqual(self.go(recheck="off")["rechecked"], 0)

    def test_recheck_failure_keeps_old(self):
        self.go()
        before = (self.dir / "state" / "pbc_mpr.seen.json").read_bytes()
        self.pages[self.PAGE] = (503 - 99, "text/html", b"", None)        # 404
        r = self.go(recheck="force")
        self.assertEqual((r["errors"], len(r["warnings"])), ([], 1))
        self.assertEqual((self.dir / "state" / "pbc_mpr.seen.json").read_bytes(), before)

    def test_legacy_state_not_redelivered(self):
        """以前的状态没有指纹：附件内容一样就不重新交付。"""
        self.go()
        p = self.dir / "state" / "pbc_mpr.seen.json"
        st = crawl._load_json(p)
        st[self.PAGE] = {k: st[self.PAGE][k] for k in ("title", "date", "fetched_at", "sha256", "attachments")}
        p.write_bytes(crawl._dump(st))
        r = self.go(recheck="force")
        self.assertEqual((r["unchanged"], r["delivered"]), (1, []))

    def test_scan_heartbeat(self):
        self.go()
        p = self.dir / "state" / "pbc_mpr.scan.json"
        first = p.read_bytes()
        self.go(recheck="off")
        self.assertEqual(p.read_bytes(), first, "没有变化时不更新，免得数据分支每小时一个提交")
        self.pages[self.LIST] = (200, "text/html", b"<html>changed</html>", None)
        self.go(recheck="off")
        st = crawl._load_json(p)
        self.assertFalse(st["ok"])
        self.assertTrue(st["last_ok_at"], "上次成功的时间还在")

    def test_crash_before_state_redelivers_safely(self):
        with mock.patch.object(crawl, "atomic_write", side_effect=[None, None, None, KeyboardInterrupt]), self.assertRaises(KeyboardInterrupt):
            self.go()
        self.assertFalse((self.dir / "state" / "pbc_mpr.seen.json").exists())
        self.assertEqual(len(self.go()["delivered"]), 1)


class Deliveries(unittest.TestCase):
    """入库：清单里的记录怎么归成交付、正文是哪个。"""

    def rows(self, *recs):
        return [({"sha256": "0", **r}, cfg(), Path("x"), r.get("ext", ".pdf")) for r in recs]

    def test_new_manifest(self):
        rows = self.rows({"delivery_id": "d1", "files_in_delivery": 3, "role": "detail", "url": "u", "ext": ".html"},
                         {"delivery_id": "d1", "files_in_delivery": 3, "role": "attachment", "url": "big", "byte_size": 9, "main": False},
                         {"delivery_id": "d1", "files_in_delivery": 3, "role": "attachment", "url": "small", "byte_size": 1, "main": True})
        g, = ingest.deliveries("m", rows)
        self.assertEqual((g["key"], g["main"]["url"]), ("d1", "small"), "清单标的正文为准，不比大小")
        with self.assertRaises(ingest.ManifestError):
            ingest.deliveries("m", rows[:2])

    def test_legacy_manifest(self):
        rows = self.rows({"role": "detail", "url": "u1", "ext": ".html"}, {"role": "attachment", "parent_url": "u1", "url": "a", "byte_size": 1},
                         {"role": "attachment", "parent_url": "u1", "url": "b", "byte_size": 5}, {"role": "detail", "url": "u2", "ext": ".html"})
        g1, g2 = ingest.deliveries("m.jsonl", rows)
        self.assertEqual((g1["key"], g1["main"]["url"], g2["main"]), ("m.jsonl#u1", "b", None))
        with self.assertRaises(ingest.ManifestError):
            ingest.deliveries("m", self.rows({"role": "attachment", "parent_url": "u1", "url": "a"}))

    def test_html_source_main_is_page(self):
        c = cfg(raw={"document": {"text_from": "html"}})
        g, = ingest.deliveries("m", [({"role": "detail", "url": "u"}, c, Path("x"), ".html")])
        self.assertEqual(g["main"]["url"], "u")


class State(unittest.TestCase):
    def test_merge_takes_newer(self):
        mine = {"a": {"fetched_at": "1"}, "b": {"fetched_at": "5", "checked_at": "9"}}
        theirs = {"a": {"fetched_at": "1", "checked_at": "2"}, "b": {"fetched_at": "8"}, "c": {}}
        both, n = sync.merge_state(mine, theirs)
        self.assertEqual((n, both["a"], both["b"], both["c"]), (2, theirs["a"], mine["b"], {}))

    def test_period(self):
        self.assertEqual([cn_to_int(x) for x in ("三", "十", "十二", "二十三", "7")], [3, 10, 12, 23, 7])
        c = cfg()
        self.assertEqual(title_period("2026年第四季度中国货币政策执行报告", c.raw), "2026Q4")
        self.assertIsNone(title_period("简介", c.raw))
        self.assertIsNone(title_period(None, {}))
        p = period_from_title("2026年10月中央银行各项工具流动性投放情况", r"(?P<year>\d{4})年(?P<month>\d{1,2})月")
        self.assertEqual((p["period_label"], p["period_end"].isoformat()), ("2026M10", "2026-10-31"))


class Lock(unittest.TestCase):
    def test_one_writer(self):
        with tempfile.TemporaryDirectory() as d:
            env = {**os.environ, "POLICY_DATA_DIR": d, "PYTHONPATH": str(ROOT)}
            code = "from fetcher.common import single_writer\nwith single_writer('t'):\n print('in')"
            with mock.patch.object(common, "LOCK_DIR", Path(d) / "locks"), mock.patch.object(common, "POLICY_DATA_DIR", Path(d)):
                with common.single_writer("甲"):
                    env.pop("POLICY_WRITER_LOCK", None)
                    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
                    self.assertEqual(r.returncode, common.EXIT_BUSY)
                    self.assertIn("甲", r.stderr)
                    r = subprocess.run([sys.executable, "-c", code], env={**env, "POLICY_WRITER_LOCK": d}, capture_output=True, text=True)
                    self.assertEqual(r.stdout.strip(), "in", "流水线的子进程不再抢锁")
                r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
                self.assertEqual(r.returncode, 0)


class Constants(unittest.TestCase):
    def test_progress_matches_stages(self):
        """processing/progress.py 抄了一份各步骤的常量（查询服务不用加载解析环境），两边要一致。"""
        from analysis import align_features, align_v6, corpus, signals
        from processing import chunk, progress, slots
        from rag import tools
        self.assertEqual((progress.CHUNKER, progress.EXTRACTOR, progress.MODEL, progress.ALIGNER),
                         (chunk.CHUNKER, slots.EXTRACTOR, align_features.EMBED_MODEL, align_v6.ALIGNER))
        self.assertEqual(corpus.EXTRACTOR, slots.EXTRACTOR)                     # 信号读的数值和画像同一版
        self.assertEqual((progress.SIGNAL_PROGRAM, progress.SIGNAL_FROM, progress.SIGNAL_SERIES),
                         (signals.PROGRAM, signals.FIRST_PERIOD, signals.SERIES))
        self.assertEqual((tools.MODEL, tools.ALIGNER), (progress.MODEL, progress.ALIGNER))

    def test_schema_and_migration_agree(self):
        """迁移 014 新增的表和 schema.sql 里的一致（字段逐个核对过一遍，这里防止以后只改一处）。"""
        import re
        schema, mig = (ROOT / "schema.sql").read_text(encoding="utf-8"), (ROOT / "migrations/014_pipeline_state.sql").read_text(encoding="utf-8")
        for t in ("delivery", "delivery_file", "ingest_failure", "version_stage"):
            body = lambda s, t=t: re.sub(r"--.*|\s+", "", re.search(rf"CREATE TABLE (?:IF NOT EXISTS )?{t} \((.*?)\n\);", s, re.S).group(1))  # noqa: E731
            self.assertEqual(body(schema), body(mig), t)


if __name__ == "__main__":
    unittest.main()
