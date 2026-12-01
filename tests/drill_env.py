"""故障演练的环境：假官网、假向量接口、假 DeepSeek、假 MinerU、本机的数据分支、代码副本、一次性 PostgreSQL。

由 tests/run_drills.sh 启动（它建好一次性数据库集群再跑 tests/test_pipeline_drills.py）。
跑的是真正的 fetcher、processing、embedding、analysis、pipeline.py：代码复制一份，只把来源配置里的官网地址换成本机假官网。
不碰正式库、~/PolicyData、GitHub，不调用付费接口：库只认 127.0.0.1 上的一次性集群和 policydb_ingest_test。
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parent.parent
DB = "policydb_ingest_test"
LIST = {"pbc_mpr": "/zhengcehuobisi/125207/125227/125957/index.html",
        "pbc_mpc": "/zhengcehuobisi/125207/3870933/3870936/index.html",
        "pbc_ops": "/zhengcehuobisi/125207/125213/5727710/index.html"}
CN = "一二三四"


def check_env() -> None:
    """只允许在一次性集群里跑。"""
    ok = (os.environ.get("PIPELINE_DRILL") == "1" and os.environ.get("PGHOST") == "127.0.0.1"
          and os.environ.get("PGPORT") not in (None, "", "5432") and os.environ.get("PGUSER") == "drill")
    if not ok:
        raise RuntimeError("故障演练只在一次性数据库集群里跑：用 bash tests/run_drills.sh")


# ---------------------------------------------------------------------------
# 合成的报告
# ---------------------------------------------------------------------------

def quarter(period: str) -> tuple[int, int]:
    return int(period[:4]), int(period[5])


def mpr_blocks(period: str, mark: str = "初版", extra: str = "", sentences: int = 6) -> list[tuple[str, str]]:
    """一份执行报告：(类型, 文字)。mark 区分同一期的不同版本；extra 加一句；sentences 控制篇幅。"""
    y, q = quarter(period)
    n = (y - 2024) * 4 + q
    upto = {1: "一季度", 2: "上半年", 3: "前三季度", 4: "全年"}[q]
    month = 3 * q
    out = [("h", "内容摘要"),
           ("p", f"{y}年以来，我国经济运行总体平稳。{upto}国内生产总值同比增长{5 - n * 0.05:.1f}%。本报告的文本标记为{period}{mark}。{extra}"),
           ("p", "中国人民银行坚持实施适度宽松的货币政策，保持流动性充裕。促进社会综合融资成本低位运行。"),
           ("h", "第一部分货币信贷概况"),
           ("h", "一、银行体系流动性充裕"),
           ("p", f"{month}月末，广义货币供应量（M2）余额为{300 + n * 5}万亿元，同比增长{8 - n * 0.1:.1f}%。"
                 f"社会融资规模存量为{420 + n * 6}万亿元，同比增长{8.5 - n * 0.1:.1f}%。货币总量合理增长。")]
    for k in range(sentences):
        out.append(("p", f"第{k + 1}项工作稳步推进，{upto}新增人民币贷款{10 + n + k}万亿元，同比多增{100 + n * 10 + k}亿元。"
                         f"中国人民银行综合运用多种货币政策工具，做好第{k + 1}方面的金融服务。"))
    out += [("h", "第二部分货币政策操作"),
            ("h", "一、灵活高效开展公开市场操作"),
            ("p", f"{upto}，中国人民银行开展{n + 2}次买断式逆回购操作，净投放{n + 1}万亿元。公开市场7天期逆回购操作利率保持不变。"),
            ("c", f"表1 {y}年{upto}公开市场操作情况"),
            ("t", [["项目", "投放", "回笼"], ["逆回购", str(1000 + n), str(900 + n)], ["中期借贷便利", str(500 + n), str(400 + n)]]),
            ("h", "第五部分货币政策趋势"),
            ("h", "二、下一阶段货币政策主要思路"),
            ("p", "下一阶段，中国人民银行将继续实施适度宽松的货币政策，保持流动性充裕。把促进物价合理回升作为把握货币政策的重要考量。"),
            ("p", "完善市场化利率形成和传导机制，强化利率政策执行和监督。保持人民币汇率在合理均衡水平上的基本稳定。")]
    return out


def middle_json(blocks: list[tuple]) -> dict:
    """MinerU 的输出格式：第一页封面，第二页正文。"""
    span = lambda t: [{"type": "text", "content": t}]                         # noqa: E731
    body = []
    for kind, text in blocks:
        if kind == "h":
            body.append({"type": "paragraph_title", "content": span(text)})
        elif kind == "p":
            body.append({"type": "text", "content": span(text), "bbox": [0.1, 0.1, 0.9, 0.2]})
        elif kind == "c":
            body.append({"type": "table", "content": [{"type": "table_caption", "content": span(text)}]})
        else:
            rows = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in text)
            body.append({"type": "table", "content": [{"type": "table_body", "content": f"<table>{rows}</table>"}]})
    return {"schema": "docvortex.middle", "schema_version": "2.0",
            "pages": [{"page_idx": 0, "blocks": [{"type": "doc_title", "content": span("中国货币政策执行报告")}]},
                      {"page_idx": 1, "blocks": body}]}


def make_pdf(blocks: list[tuple] | None, pad: int = 0) -> bytes:
    """能被 pdfium 打开的两页空白 PDF，正文放在注释里给假 MinerU 读。blocks=None：假 MinerU 解析不了。"""
    payload = base64.b64encode(json.dumps(middle_json(blocks), ensure_ascii=False).encode()) if blocks is not None else b"BAD"
    out = bytearray(b"%PDF-1.4\n%DRILL " + payload + b"\n" + (b"%" + b"x" * pad + b"\n" if pad else b""))
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>"] + \
        [b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] >>"] * 2
    offsets = []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + o + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode() + b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def page(title: str, pub: str, body: str) -> bytes:
    return (f'<!DOCTYPE html><html><head><title>{title}</title><meta name="PubDate" content="{pub}"></head>'
            f"<body><h2>{title}</h2>{body}</body></html>").encode()


def mpc_body(period: str, mark: str = "初版") -> str:
    y, q = quarter(period)
    ps = [f"中国人民银行货币政策委员会{y}年第{CN[q - 1]}季度（总第{100 + (y - 2024) * 4 + q}次）例会于{3 * q}月{18 + q}日召开。",
          f"会议认为，今年以来宏观政策更加积极有为，货币政策保持适度宽松，文本标记为{period}{mark}。流动性保持充裕，金融市场总体运行平稳。",
          "会议研究了下阶段货币政策主要思路，建议加大货币政策调控强度。把促进物价合理回升作为重要考量，保持流动性充裕。"]
    return '<div id="zoom">' + "".join(f"<p>{p}</p>" for p in ps) + "</div>"


def ops_body(add: int = 0) -> str:
    tools = [("准备金", "调整法定存款准备金率"), ("中央银行贷款", "常备借贷便利（SLF）"), ("中央银行贷款", "中期借贷便利（MLF）"),
             ("公开市场业务", "隔夜逆回购"), ("公开市场业务", "其他期限逆回购")]
    rows = "".join(f"<tr><td>{c}</td><td>{t}</td><td>{100 + add + i}</td><td>{50 + i}</td><td>{50 + add}</td></tr>"
                   for i, (c, t) in enumerate(tools))
    return ('<div id="zoom"><p>单位：亿元</p><table><tr><td>工具类型</td><td>工具名称</td><td>投放</td><td>回笼</td><td>净投放</td></tr>'
            + rows + "</table></div>")


# ---------------------------------------------------------------------------
# 假官网
# ---------------------------------------------------------------------------

@dataclass
class Entry:
    path: str
    title: str
    date: str


@dataclass
class Site:
    """页面内容可以随时改：pages[路径] = (状态码, 类型, 字节, 少发几个字节)。"""
    pages: dict[str, tuple] = field(default_factory=dict)
    lists: dict[str, list[Entry]] = field(default_factory=lambda: {k: [] for k in LIST})
    hits: list[str] = field(default_factory=list)

    def put(self, path: str, data: bytes, ctype: str = "text/html; charset=utf-8", status: int = 200, short: int = 0) -> None:
        self.pages[path] = (status, ctype, data, short)

    def entry(self, code: str, path: str, title: str, date: str) -> None:
        self.lists[code] = sorted([e for e in self.lists[code] if e.path != path] + [Entry(path, title, date)],
                                  key=lambda e: e.date, reverse=True)

    def list_html(self, code: str) -> bytes:
        cell = ('<td class="unline bgdian">{}</td>' if code == "pbc_mpr" else '<td><font class="newslist_style">{}</font></td>')
        rows = "".join("<tr>" + cell.format(f'<a istitle="true" title="{e.title}" href="{e.path}">{e.title}</a>')
                       .replace("</td>", f'<span class="hui12">{e.date}</span></td>') + "</tr>" for e in self.lists[code])
        return f"<!DOCTYPE html><html><body><table>{rows}</table></body></html>".encode()

    # ---- 发布 ----
    def mpr(self, period: str, pub: str, *, pdf: bytes | None = None, pdf_path: str | None = None, link: bool = True,
            listed: bool = True) -> str:
        """发布（或改）一期执行报告，返回详情页路径。link=False：页面上还没有 PDF 链接。"""
        y, q = quarter(period)
        path = f"/mpr/{period}/index.html"
        title = f"{y}年第{CN[q - 1]}季度中国货币政策执行报告"
        pdf_path = pdf_path or f"/mpr/{period}/report.pdf"
        self.put(path, page(title, pub, f'<a href="{pdf_path}">{title}</a>' if link else "<p>报告稍后发布</p>"))
        if pdf is not None:
            self.put(pdf_path, pdf, "application/pdf")
        if listed:
            self.entry("pbc_mpr", path, title, pub)
        return path

    def mpc(self, period: str, pub: str, mark: str = "初版") -> str:
        y, q = quarter(period)
        path = f"/mpc/{period}/index.html"
        title = f"中国人民银行货币政策委员会召开{y}年第{CN[q - 1]}季度例会"
        self.put(path, page(title, pub, mpc_body(period, mark)))
        self.entry("pbc_mpc", path, title, pub)
        return path

    def ops(self, year: int, month: int, pub: str, add: int = 0) -> str:
        path = f"/ops/{year}{month:02d}/index.html"
        title = f"{year}年{month}月中央银行各项工具流动性投放情况"
        self.put(path, page(title, pub, ops_body(add)))
        self.entry("pbc_ops", path, title, pub)
        return path


def serve(handler) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def site_server(box: dict) -> ThreadingHTTPServer:
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            site: Site = box["site"]
            path = self.path.split("?")[0]
            site.hits.append(path)
            code = next((c for c, p in LIST.items() if p == path), None)
            status, ctype, data, short = (200, "text/html; charset=utf-8", site.list_html(code), 0) if code else \
                site.pages.get(path, (404, "text/html; charset=utf-8", b"<html><body>404</body></html>", 0))
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data[:len(data) - short] if short else data)
            if short:
                self.close_connection = True

        def log_message(self, *a):
            pass
    return serve(H)


# ---------------------------------------------------------------------------
# 假向量接口、假 DeepSeek
# ---------------------------------------------------------------------------

def fake_vector(text: str, dim: int = 1024) -> list[float]:
    """字二元组的哈希词袋：文字相近的向量也相近，完全确定。"""
    v = [0.0] * dim
    for a, b in zip(text, text[1:] + "$"):
        h = int.from_bytes(hashlib.blake2b((a + b).encode(), digest_size=8).digest(), "big")
        v[h % dim] += 1.0 if h >> 63 else -1.0
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def api_server(box: dict) -> ThreadingHTTPServer:
    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            kind = "embed" if self.path.endswith("/embeddings") else "chat"
            box.setdefault("calls", []).append(kind)
            if kind == "embed" and box.get("embed_slow"):
                time.sleep(1.0)
            if box.get(f"{kind}_down"):
                return self.reply(401, {"error": "演练：接口停用"})
            if kind == "embed":
                data = [{"index": i, "embedding": fake_vector(t)} for i, t in enumerate(body["input"])]
                return self.reply(200, {"data": data, "usage": {"total_tokens": sum(map(len, body["input"]))}})
            items = [json.loads(x) for x in body["messages"][1]["content"].split("\n") if x.startswith("{")]
            labels = [{"id": x["id"], "label": "current", "phrases": {p: "current" for p in x["重点表述"]}, "reason": "演练"} for x in items]
            return self.reply(200, {"choices": [{"message": {"content": json.dumps({"labels": labels}, ensure_ascii=False)}}]})

        def reply(self, status: int, obj: dict) -> None:
            data = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass
    return serve(H)


FAKE_KIT = '''#!{python}
import base64, json, re, sys
from pathlib import Path
a = sys.argv[1:]
files, out = [Path(x) for x in a[1:a.index("-o")]], Path(a[a.index("-o") + 1])
bad = 0
for f in files:
    m = re.search(rb"^%DRILL (\\S+)$", f.read_bytes(), re.M)
    if not m or m.group(1) == b"BAD":
        bad += 1
        print(f"cannot parse {{f.name}}", file=sys.stderr)
        continue
    (out / f"{{f.stem}}.json").write_bytes(base64.b64decode(m.group(1)))
sys.exit(1 if bad else 0)
'''


# ---------------------------------------------------------------------------
# 一套演练环境
# ---------------------------------------------------------------------------

class Env:
    """代码副本 + 假服务只建一次；库、数据目录、数据分支按演练各一份（从基线复制）。"""

    def __init__(self, work: Path) -> None:
        check_env()
        self.work = work
        self.box: dict = {"site": Site()}
        self.web = site_server(self.box)
        self.api = api_server(self.box)
        self.port = self.web.server_address[1]
        self.code = work / "code"
        self._copy_code()
        self._fake_mineru()

    @property
    def site(self) -> Site:
        return self.box["site"]

    def _copy_code(self) -> None:
        skip = shutil.ignore_patterns("__pycache__", "output", "*.pyc")
        for d in ("fetcher", "processing", "embedding", "analysis", "rag", "config", "deploy"):
            shutil.copytree(ROOT / d, self.code / d, ignore=skip)
        for f in ("pipeline.py", "schema.sql"):
            shutil.copy(ROOT / f, self.code / f)
        (self.code / "eval").mkdir()
        shutil.copy(ROOT / "eval" / "align_v6_model.json", self.code / "eval" / "align_v6_model.json")
        guide = Path(".agents/skills/policy-rag/rewrite_guideline.md")
        (self.code / guide).parent.mkdir(parents=True)
        shutil.copy(ROOT / guide, self.code / guide)
        for f in (self.code / "config" / "sources").glob("*.toml"):
            s = f.read_text(encoding="utf-8")
            s = s.replace("https://www.pbc.gov.cn", f"http://127.0.0.1:{self.port}").replace('["www.pbc.gov.cn"]', '["127.0.0.1"]')
            f.write_text(re.sub(r"min_interval_seconds = 3\b", "min_interval_seconds = 0", s), encoding="utf-8")
        self.git("init", "-q", cwd=self.code)
        self.git("remote", "add", "origin", "unset", cwd=self.code)

    def _fake_mineru(self) -> None:
        d = self.work / "fakemineru"
        d.mkdir()
        (d / "mineru-kit").write_text(FAKE_KIT.format(python=sys.executable))
        (d / "python").write_text("#!/bin/sh\necho 9.9.9\n")
        for f in d.iterdir():
            f.chmod(0o755)

    # ---- 路径 ----
    def use(self, name: str) -> None:
        """切到一套库和目录。"""
        self.name = name
        self.db = DB if name == "base" else f"{DB}_{name}"
        self.root = self.work / name
        self.data, self.cloud, self.bare = self.root / "data", self.root / "cloud", self.root / "data-branch.git"

    def create_base(self) -> None:
        self.use("base")
        self.root.mkdir()
        self.data.mkdir()
        self.git("init", "-q", "--bare", "-b", "crawl-data", str(self.bare), cwd=self.root)
        self.git("clone", "-q", str(self.bare), str(self.cloud), cwd=self.root, check=False)
        self.git("checkout", "-q", "-B", "crawl-data", cwd=self.cloud)
        (self.cloud / "README.md").write_text("演练用数据分支\n", encoding="utf-8")
        self.git("add", "-A", cwd=self.cloud)
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "init", cwd=self.cloud)
        self.git("push", "-q", "origin", "HEAD:crawl-data", cwd=self.cloud)
        self.git("remote", "set-url", "origin", str(self.bare), cwd=self.code)

    def clone_base(self, name: str) -> None:
        """从基线复制一套：库用 TEMPLATE，目录照抄，数据分支换成自己的一份。"""
        import copy
        self.use("base")
        src, site = self.root, copy.deepcopy(self.box["base_site"])
        self.box.update(site=site, embed_down=False, chat_down=False, embed_slow=False, calls=[])
        self.use(name)
        shutil.copytree(src, self.root, symlinks=True)
        shutil.rmtree(self.data / "locks", ignore_errors=True)
        self.git("remote", "set-url", "origin", str(self.bare), cwd=self.cloud)
        self.git("remote", "set-url", "origin", str(self.bare), cwd=self.code)
        with self.admin() as c:
            c.execute(f'DROP DATABASE IF EXISTS "{self.db}"')
            c.execute(f'CREATE DATABASE "{self.db}" TEMPLATE "{DB}"')
            c.execute(f"ALTER DATABASE \"{self.db}\" SET timezone = 'Asia/Shanghai'")

    def drop(self) -> None:
        if self.name != "base":
            with self.admin() as c:
                c.execute(f'DROP DATABASE IF EXISTS "{self.db}" WITH (FORCE)')
            shutil.rmtree(self.root, ignore_errors=True)

    def close(self) -> None:
        self.web.shutdown()
        self.api.shutdown()

    # ---- 连库 ----
    @staticmethod
    def admin() -> psycopg.Connection:
        return psycopg.connect(dbname="postgres", autocommit=True)

    def sql(self, q: str, *args):
        with psycopg.connect(dbname=self.db, autocommit=True) as c:
            cur = c.execute(q, args or None)
            return cur.fetchall() if cur.description else None

    def one(self, q: str, *args):
        rows = self.sql(q, *args)
        return rows[0][0] if rows else None

    def reader(self) -> psycopg.Connection:
        from rag import tools
        return tools.connect(self.db, "policy_reader")

    # ---- 跑程序 ----
    def environ(self, data: Path) -> dict:
        keep = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "TMPDIR", "PGHOST", "PGPORT", "PGUSER")}
        url = f"http://127.0.0.1:{self.api.server_address[1]}"
        return {**keep, "PGDATABASE": self.db, "POLICY_DB": self.db, "POLICY_DATA_DIR": str(data), "DATA_FETCH_DIR": str(self.root / "fetch"),
                "MINERU_KIT": str(self.work / "fakemineru" / "mineru-kit"), "PYTHONPATH": str(self.code), "LC_ALL": "en_US.UTF-8",
                "DASHSCOPE_API_KEY": "drill", "DASHSCOPE_BASE_URL": url, "DEEPSEEK_API_KEY": "drill", "DEEPSEEK_BASE_URL": url}

    def py(self, *args: str, data: Path | None = None, check: int | None = 0, timeout: int = 300) -> subprocess.CompletedProcess:
        r = subprocess.run([sys.executable, *args], cwd=self.code, env=self.environ(data or self.data), capture_output=True,
                           text=True, timeout=timeout)
        self.out, self.rc = r.stdout + r.stderr, r.returncode
        if check is not None and r.returncode != check:
            raise AssertionError(f"{' '.join(args)} 退出码 {r.returncode}（应为 {check}）\n{self.out[-6000:]}")
        return r

    def pipeline(self, *args: str, check: int | None = 0) -> str:
        self.py("pipeline.py", *args, check=check)
        return self.out

    def popen(self, *args: str) -> subprocess.Popen:
        return subprocess.Popen([sys.executable, *args], cwd=self.code, env=self.environ(self.data), stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, start_new_session=True)

    def git(self, *args: str, cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=check)

    def crawl(self, *args: str, check: int | None = 0) -> str:
        """云端的一次定时任务：更新数据分支的工作目录 → 抓取 → 提交（和 .github/workflows/crawl.yml 用同一个脚本）。"""
        self.git("fetch", "-q", "origin", "crawl-data", cwd=self.cloud)
        self.git("reset", "-q", "--hard", "FETCH_HEAD", cwd=self.cloud)
        self.py("-m", "fetcher.crawl", *args, data=self.cloud, check=None)
        code, out = self.rc, self.out
        r = subprocess.run(["bash", str(self.code / "deploy" / "commit_crawl.sh"), str(self.cloud)], capture_output=True, text=True,
                           env=self.environ(self.cloud))
        if r.returncode:
            raise AssertionError("提交数据分支失败：" + r.stdout + r.stderr)
        self.out = out + r.stdout
        if check is not None and code != check:
            raise AssertionError(f"抓取退出码 {code}（应为 {check}）\n{self.out}")
        return self.out

    # ---- 数据分支里的东西 ----
    def branch_files(self, prefix: str) -> list[str]:
        r = self.git("ls-tree", "-r", "--name-only", "crawl-data", "--", prefix, cwd=self.bare)
        return [x for x in r.stdout.splitlines() if x]

    def branch_json(self, path: str) -> dict:
        r = self.git("show", f"crawl-data:{path}", cwd=self.bare, check=False)
        return json.loads(r.stdout) if r.returncode == 0 else {}

    def manifests(self, code: str) -> list[list[dict]]:
        """数据分支里这个来源的清单，逐份解析。"""
        out = []
        for f in sorted(self.branch_files("inbox/manifest")):
            if f"-{code}-" in f:
                text = self.git("show", f"crawl-data:{f}", cwd=self.bare).stdout
                out.append([json.loads(x) for x in text.splitlines() if x.strip()])
        return out

    # ---- 库里的数 ----
    def counts(self) -> dict[str, int]:
        return {t: self.one(f"SELECT count(*) FROM {t}") for t in
                ("raw_snapshot", "document", "text_version", "sentence", "chunk", "sentence_embedding", "chunk_embedding",
                 "comparison", "sentence_change", "change_signal", "operation_stat")}

    def text_of(self, series: str, period: str) -> str:
        """查询用的那一版全文。"""
        return self.one("""SELECT v.full_text FROM document d JOIN doc_series ds USING (series_id)
                           JOIN text_version v ON v.version_id = d.canonical_version_id
                           WHERE ds.code = %s AND d.period_label = %s""", series, period) or ""

