"""爬虫：按来源配置抓列表页 → 发现新链接 → 下载详情页和附件的原始字节。

不用大模型，不连数据库。以一份官网页面为交付单位：详情页和它指向的附件全部下载、核对之后，才写这一份的清单和已抓状态；
附件没齐、下载中断、返回的不是 PDF，都不交付，记进待重试，下次抓取接着试。一次运行里别的条目照常交付。

产出：
  POLICY_DATA_DIR/inbox/files/<sha256>.<ext>            原始字节，一字不改
  POLICY_DATA_DIR/inbox/manifest/<run_id>-<序号>.jsonl  一份交付一个清单：来源、详情页、正文附件、抓取时间、官网发布日期、大小、哈希
  POLICY_DATA_DIR/state/<code>.seen.json                已交付的详情页，连同附件地址和哈希
  POLICY_DATA_DIR/state/<code>.pending.json             没交付成的条目：原因、第一次和最近一次尝试、次数
  POLICY_DATA_DIR/state/<code>.scan.json                最近一次完整扫描列表页的时间
  DATA_FETCH_DIR/reports/<run_id>.json                  运行报告，给 Agent 诊断用

每次运行：抓新条目；重试待重试的条目；复查最近发布的条目（来源配置 [recheck]，默认 45 天内、每 24 小时一次），
附件地址或内容变了就按这次详情页实际指向的附件另交付一份，旧快照保留在下游档案里。

用法：
  python -m fetcher.crawl                      # 所有来源，抓全部新条目
  python -m fetcher.crawl --source pbc_mpr --limit 2
  python -m fetcher.crawl --recheck force      # 不管间隔，最近发布的都复查一遍；off = 这次不复查
  python -m fetcher.crawl --source pbc_mpr --refetch 2025年第四季度   # 另外核对标题匹配的已交付条目，不管多早（修好来源配置后重跑用）
  python -m fetcher.crawl --dry-run            # 只解析列表页，不下载
退出码：0 正常；1 有错误（列表页解析不出、下载失败、待重试超过 24 小时）；75 另一个写入流程正在跑。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from .common import (
    INBOX_FILES, INBOX_MANIFEST, KNOWN_EXTS, REPORTS_DIR, PROPOSALS_DIR, STATE_DIR, USER_AGENT,
    SourceConfig, atomic_write, guess_ext, load_sources, sha256_bytes, sha256_file, single_writer, utcnow,
)

RECHECK_LATEST = 2            # 不管多久以前发布的，每个来源最近几条也复查
PENDING_ALERT_HOURS = 24      # 待重试超过这个时间，算错误（退出码非 0，GitHub 会发邮件）
SCAN_HEARTBEAT_HOURS = 12     # 没有别的变化时，扫描时间隔这么久才更新一次，免得数据分支每小时一个提交


@dataclass
class ListItem:
    url: str
    title: str
    date: str | None


class Fetcher:
    """带限速和重试的 HTTP 客户端：同一域名两次请求至少间隔 min_interval 秒。"""

    def __init__(self) -> None:
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "zh-CN,zh;q=0.9"})
        self._last_hit: dict[str, float] = {}

    def get(self, url: str, min_interval: float, max_bytes: int, attempts: int = 3):
        host = urlparse(url).hostname or ""
        last_err: Exception | None = None
        for i in range(attempts):
            wait = self._last_hit.get(host, 0) + min_interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_hit[host] = time.monotonic()
            try:
                with self.session.get(url, timeout=(10, 60), stream=True) as r:
                    if r.status_code >= 500:
                        raise requests.HTTPError(f"HTTP {r.status_code}")
                    buf = bytearray()
                    for chunk in r.iter_content(1 << 16):
                        buf += chunk
                        if len(buf) > max_bytes:
                            raise ValueError(f"文件超过上限 {max_bytes} 字节")
                    return r, bytes(buf)
            except (requests.RequestException, ValueError) as e:
                last_err = e
                if isinstance(e, ValueError) or i == attempts - 1:
                    break
                time.sleep(5 * (i + 1))
        raise RuntimeError(f"{type(last_err).__name__}: {last_err}")


def parse_list(html: bytes, page_url: str, cfg: SourceConfig) -> tuple[list[ListItem], int]:
    """返回（通过过滤的条目，列表页上找到的条目总数）。"""
    soup = BeautifulSoup(html, "html.parser")
    containers = soup.select(cfg.item_selector)
    items, seen = [], set()
    for c in containers:
        a = c.select_one(cfg.link_selector)
        if a is None or not a.get("href"):
            continue
        url = urljoin(page_url, a["href"])
        title = (a.get("title") or a.get_text(strip=True)).strip()
        date_el = c.select_one(cfg.date_selector) if cfg.date_selector else None
        date = date_el.get_text(strip=True) if date_el else None
        if url in seen or not cfg.host_allowed(url) or not cfg.title_ok(title):
            continue
        seen.add(url)
        items.append(ListItem(url, title, date))
    return items, len(containers)


def parse_next(html: bytes, page_url: str, cfg: SourceConfig) -> str | None:
    """列表页的“下一页”地址；没有配置翻页、已是最后一页或地址不在白名单内时返回 None。"""
    if not cfg.next_selector:
        return None
    for a in BeautifulSoup(html, "html.parser").select(cfg.next_selector):
        if cfg.next_text and a.get_text(strip=True) != cfg.next_text:
            continue
        target = (a.get(cfg.next_attr) or "").strip()
        if not target:
            continue
        url = urljoin(page_url, target)
        return url if cfg.host_allowed(url) else None
    return None


def parse_links(html: bytes, page_url: str, cfg: SourceConfig) -> tuple[list[tuple[str, str]], list[str]]:
    """详情页里的附件：([(地址, 链接文字)], [不在白名单域名里的地址])，按页面顺序、去重。"""
    if not cfg.attachment_selector:
        return [], []
    good: dict[str, str] = {}
    foreign: list[str] = []
    for a in BeautifulSoup(html, "html.parser").select(cfg.attachment_selector):
        if not a.get("href"):
            continue
        u = urljoin(page_url, a["href"])
        if cfg.host_allowed(u):
            good.setdefault(u, (a.get("title") or a.get_text(" ", strip=True)).strip())
        elif u not in foreign:
            foreign.append(u)
    return list(good.items()), foreign


# ---------------------------------------------------------------------------
# 下载和核对
# ---------------------------------------------------------------------------

class BadDownload(Exception):
    """下载下来的东西不对：状态码、大小、文件类型、跳转。"""


class Incomplete(Exception):
    """必需附件还没齐：官网可能还没传完，下次再试。"""


@dataclass
class Download:
    url: str                     # 跳转之后的地址
    requested_url: str
    data: bytes
    sha256: str
    ext: str
    content_type: str | None
    http: dict
    fetched_at: str
    link_text: str = ""

    @property
    def mime(self) -> str | None:
        return (self.content_type or "").split(";")[0].strip() or None


def _looks_html(data: bytes) -> bool:
    head = data[:4096].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    return head.startswith((b"<!doctype html", b"<html", b"<?xml")) or b"<html" in head or b"<head" in head


def check_content(data: bytes, ext: str, *, length_known: bool) -> None:
    """文件内容和预期类型对不对。ext 是预期的扩展名（由链接地址和响应头推出）。"""
    if not data:
        raise BadDownload("下载到空文件")
    if ext == ".pdf":
        if b"%PDF-" not in data[:1024]:
            raise BadDownload("应当是 PDF，实际返回了网页" if _looks_html(data) else "应当是 PDF，文件头不对")
        if b"%%EOF" not in data[-4096:] and not length_known:
            raise BadDownload("PDF 没有结尾标记，可能没下完")
    elif ext in (".doc", ".xls"):
        if not data.startswith(b"\xd0\xcf\x11\xe0"):
            raise BadDownload(f"应当是 {ext}，文件头不对" + ("（返回了网页）" if _looks_html(data) else ""))
    elif ext in (".docx", ".xlsx", ".zip"):
        if not data.startswith(b"PK"):
            raise BadDownload(f"应当是 {ext}，文件头不对" + ("（返回了网页）" if _looks_html(data) else ""))
    elif ext in (".html", ".htm"):
        if not _looks_html(data):
            raise BadDownload("应当是网页，内容不像 HTML")


def expected_ext(url: str, content_type: str | None) -> str:
    """链接地址写明了文件类型的以地址为准：地址是 .pdf、响应头却说 text/html，多半是报错页。"""
    suffix = "." + urlparse(url).path.rsplit(".", 1)[-1].lower() if "." in urlparse(url).path.rsplit("/", 1)[-1] else ""
    if suffix in KNOWN_EXTS and suffix != ".html":
        return suffix
    return guess_ext(content_type, url)


def download(fetcher: Fetcher, cfg: SourceConfig, url: str, link_text: str = "") -> Download:
    """下载一个文件并核对：状态码 200、没跳出白名单、大小和响应头一致、内容和类型相符。不对就抛 BadDownload。"""
    resp, data = fetcher.get(url, cfg.min_interval_seconds, cfg.max_bytes)
    if resp.status_code != 200:
        raise BadDownload(f"HTTP {resp.status_code}: {url}")
    if not cfg.host_allowed(resp.url):
        raise BadDownload(f"跳转到了白名单以外的地址：{resp.url}")
    length = resp.headers.get("Content-Length")
    encoded = (resp.headers.get("Content-Encoding") or "identity").lower() != "identity"
    known = bool(length and length.isdigit() and not encoded)
    if known and int(length) != len(data):
        raise BadDownload(f"没下完：响应头说 {length} 字节，实际 {len(data)} 字节：{url}")
    ctype = resp.headers.get("Content-Type")
    ext = expected_ext(url, ctype)
    try:
        check_content(data, ext, length_known=known)
    except BadDownload as e:
        raise BadDownload(f"{e}：{url}") from None
    return Download(resp.url, resp.request.url if resp.request else url, data, sha256_bytes(data), ext, ctype,
                    {k: resp.headers.get(h) for k, h in (
                        ("content_type", "Content-Type"), ("etag", "ETag"),
                        ("last_modified", "Last-Modified"), ("content_length", "Content-Length"))}
                    | {"status": resp.status_code}, utcnow().isoformat(), link_text)


def choose_main(cfg: SourceConfig, title: str, files: list[Download]) -> Download | None:
    """正文附件：配置了 main_attachment 就按它；只有一个 PDF 就是它；几个 PDF 时选链接文字含标题的，再不行选最大的。
    只在同一次抓取、同一个页面的附件里选，不和历史附件比。"""
    if cfg.main_attachment:
        hit = [f for f in files if re.search(cfg.main_attachment, f.link_text) or re.search(cfg.main_attachment, f.url)]
        return hit[0] if hit else None
    docs = [f for f in files if f.ext == ".pdf"] or [f for f in files if f.ext in (".doc", ".docx")]
    if len(docs) > 1:
        bare = re.sub(r"\s", "", title)
        named = [f for f in docs if bare and bare in re.sub(r"\s", "", f.link_text)]
        docs = named if len(named) == 1 else docs
    return max(docs, key=lambda f: len(f.data), default=None)


def published_at(html: bytes, cfg: SourceConfig, list_date: str | None) -> str | None:
    """官网发布日期：详情页 meta（来源配置 [document] published_meta），没有就用列表页的日期。"""
    name = cfg.raw.get("document", {}).get("published_meta")
    if name:
        m = BeautifulSoup(html, "html.parser").find("meta", attrs={"name": name})
        if m and (m.get("content") or "").strip():
            return m["content"].strip()
    return list_date


def body_text(html: bytes, cfg: SourceConfig) -> str | None:
    """正文容器里的文字（去掉空白）。没有配置正文容器返回 None。"""
    selector = cfg.raw.get("document", {}).get("body_selector")
    if not selector:
        return None
    nodes = BeautifulSoup(html, "html.parser").select(selector)
    return "".join(re.sub(r"\s+", "", n.get_text()) for n in nodes)


def fingerprint(cfg: SourceConfig, page: Download, files: list[Download], published: str | None) -> str:
    """这份报告“有没有变”的依据：附件的地址和哈希，或网页正文的文字；加上官网发布日期。
    页面上和正文无关的变动（访问计数、导航）不算。"""
    if cfg.text_from == "html":
        core = [body_text(page.data, cfg) or page.sha256] + sorted(f"{f.url} {f.sha256}" for f in files)
    else:
        core = sorted(f"{f.url} {f.sha256}" for f in files) or [page.sha256]
    return sha256_bytes("\n".join([published or "", *core]).encode("utf-8"))


def _load_json(path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _dump(obj: dict) -> bytes:
    return json.dumps(obj, ensure_ascii=False, indent=1).encode("utf-8")


def _day(text: str | None) -> date | None:
    m = re.match(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})", (text or "").strip())
    try:
        return date(*map(int, m.groups())) if m else None
    except ValueError:
        return None


class Run:
    def __init__(self, cfg: SourceConfig, dry_run: bool) -> None:
        self.cfg = cfg
        self.dry_run = dry_run
        self.started = utcnow()
        # 精确到毫秒：同一来源连着跑两次，清单也不会重名（同一时间只有一个写入流程）
        self.run_id = f"{self.started:%Y%m%dT%H%M%S}{self.started.microsecond // 1000:03d}Z-{cfg.code}"
        self.seq = 0
        self.state_path = STATE_DIR / f"{cfg.code}.seen.json"
        self.pending_path = STATE_DIR / f"{cfg.code}.pending.json"
        self.scan_path = STATE_DIR / f"{cfg.code}.scan.json"
        self.state: dict = _load_json(self.state_path)
        self.pending: dict = _load_json(self.pending_path)
        self.report: dict = {
            "run_id": self.run_id, "source": cfg.code, "dry_run": dry_run,
            "started_at": self.started.isoformat(), "list_pages": [], "new_items": [],
            "delivered": [], "pending": [], "rechecked": 0, "unchanged": 0,
            "files_saved": 0, "bytes_saved": 0, "warnings": [], "errors": [],
        }

    # -- 输出 --------------------------------------------------------------
    def deliver(self, it: ListItem, page: Download, files: list[Download], main: Download | None,
                published: str | None, reason: str) -> dict:
        """文件都落盘之后写清单，清单落盘之后才记已抓。中途中断最多是下次重来一遍，入库按交付编号和内容去重。"""
        self.seq += 1
        delivery_id = f"{self.run_id}-{self.seq:03d}"
        recs = []
        for role, d in [("detail", page)] + [("attachment", f) for f in files]:
            fname = f"{d.sha256}{d.ext}"
            path = INBOX_FILES / fname
            if not path.exists() or sha256_file(path) != d.sha256:
                atomic_write(path, d.data)
            recs.append({
                "run_id": self.run_id, "source_code": self.cfg.code,
                "delivery_id": delivery_id, "files_in_delivery": 1 + len(files),
                "detail_url": page.url, "main": d is main, "published_at": published, "reason": reason,
                "fetched_at": d.fetched_at, "url": d.url, "requested_url": d.requested_url,
                "sha256": d.sha256, "file": fname, "byte_size": len(d.data), "mime_type": d.mime,
                "role": role, "parent_url": None if role == "detail" else page.url,
                "list_title": it.title, "list_date": it.date, "http": d.http})
            self.report["files_saved"] += 1
            self.report["bytes_saved"] += len(d.data)
        atomic_write(INBOX_MANIFEST / f"{delivery_id}.jsonl",
                     "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs).encode("utf-8"))
        now = utcnow().isoformat()
        self.state[it.url] = {
            "title": it.title, "date": it.date, "published_at": published, "fetched_at": page.fetched_at,
            "checked_at": now, "delivery_id": delivery_id, "sha256": page.sha256,
            "attachments": [f.sha256 for f in files], "files": [{"url": f.url, "sha256": f.sha256} for f in files],
            "fingerprint": fingerprint(self.cfg, page, files, published)}
        atomic_write(self.state_path, _dump(self.state))
        if self.pending.pop(it.url, None) is not None:
            atomic_write(self.pending_path, _dump(self.pending))
        self.report["delivered"].append({"title": it.title, "url": it.url, "delivery_id": delivery_id,
                                         "files": len(recs), "reason": reason})
        return recs[0]

    def hold(self, it: ListItem, reason: str, kind: str) -> None:
        """没交付成：记进待重试（不进已抓状态），下次运行接着试。"""
        now = utcnow()
        old = self.pending.get(it.url, {})
        rec = {"title": it.title, "date": it.date, "first_tried_at": old.get("first_tried_at", now.isoformat()),
               "last_tried_at": now.isoformat(), "attempts": old.get("attempts", 0) + 1, "kind": kind, "reason": reason}
        self.pending[it.url] = rec
        atomic_write(self.pending_path, _dump(self.pending))
        self.report["pending"].append({"url": it.url, **rec})
        overdue = now - datetime.fromisoformat(rec["first_tried_at"]) > timedelta(hours=PENDING_ALERT_HOURS)
        item = {"stage": "detail", "url": it.url, "title": it.title, "error": reason, "attempts": rec["attempts"]}
        if kind == "error" or overdue:
            self.report["errors"].append(item)
        else:
            self.report["warnings"].append(f"待重试（第 {rec['attempts']} 次）：{it.title} {it.url}：{reason}")

    def save_scan(self, list_ok: bool) -> None:
        """最近一次完整扫描列表页的时间。状态没变、也没有别的变化时，隔 SCAN_HEARTBEAT_HOURS 才更新。"""
        now = utcnow()
        old = _load_json(self.scan_path)
        rec = {"source": self.cfg.code, "ok": list_ok, "last_run_at": now.isoformat(),
               "last_ok_at": now.isoformat() if list_ok else old.get("last_ok_at"),
               "last_error": None if list_ok else next((e["error"] for e in self.report["errors"] if e["stage"] == "list"), None)}
        fresh = old.get("last_run_at") and now - datetime.fromisoformat(old["last_run_at"]) < timedelta(hours=SCAN_HEARTBEAT_HOURS)
        if fresh and old.get("ok") == list_ok and not self.report["delivered"] and not self.report["pending"]:
            return
        atomic_write(self.scan_path, _dump(rec))

    def save_report(self, extra_pages: dict[str, bytes]) -> None:
        self.report["finished_at"] = utcnow().isoformat()
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        PROPOSALS_DIR.mkdir(parents=True, exist_ok=True)
        for name, html in extra_pages.items():   # 列表页解析异常时留一份网页给 Agent 诊断
            atomic_write(REPORTS_DIR / name, html)
        atomic_write(REPORTS_DIR / f"{self.run_id}.json",
                     json.dumps(self.report, ensure_ascii=False, indent=2).encode())

    # -- 流程 --------------------------------------------------------------
    def execute(self, fetcher: Fetcher, limit: int | None, recheck: str = "auto", refetch: str | None = None) -> bool:
        cfg = self.cfg
        candidates: list[ListItem] = []
        debug_pages: dict[str, bytes] = {}

        # 每个入口往后翻页：首次回填翻到底；日常运行翻到整页都抓过为止
        queue = [(url, 1) for url in cfg.list_urls]
        visited: set[str] = set()
        n = -1
        while queue:
            url, depth = queue.pop(0)
            if url in visited:
                continue
            visited.add(url)
            n += 1
            page = {"url": url}
            try:
                resp, html = fetcher.get(url, cfg.min_interval_seconds, cfg.max_bytes)
                page["status"] = resp.status_code
                if resp.status_code != 200:
                    raise RuntimeError(f"HTTP {resp.status_code}")
                items, found = parse_list(html, resp.url, cfg)
                page.update(containers_found=found, items_matched=len(items))
                # 入口页必须有通过过滤的条目；后面的页可以整页被标题规则滤掉，但不能一个容器都没有
                if found == 0 or (depth == 1 and not items):
                    # 解析不出来几乎一定是网站改版或选择器失效，按错误处理，退出码非 0
                    name = f"{self.run_id}-list{n}.html"
                    debug_pages[name] = html
                    raise RuntimeError(
                        f"列表页没有解析出条目（容器 {found} 个，通过过滤 {len(items)} 个），"
                        f"可能网站改版或选择器失效；网页已存为 reports/{name}")
                candidates += items
                nxt = parse_next(html, resp.url, cfg)
                if nxt and depth < cfg.max_pages and any(it.url not in self.state and it.url not in self.pending for it in items):
                    queue.insert(0, (nxt, depth + 1))
            except Exception as e:
                self.report["errors"].append({"stage": "list", "url": url, "error": str(e)})
            self.report["list_pages"].append(page)
        list_ok = not self.report["errors"]

        new: dict[str, ListItem] = {it.url: it for it in candidates if it.url not in self.state}
        for url, p in self.pending.items():       # 上次没交付成的，就算已经不在列表第一页也接着试
            if url not in self.state:
                new.setdefault(url, ListItem(url, p.get("title") or "", p.get("date")))
        todo = sorted(new.values(), key=lambda it: it.date or "", reverse=True)   # 新的在前；--limit 取最近几条
        if limit is not None:
            todo = todo[:limit]
        self.report["new_items"] = [{"title": it.title, "date": it.date, "url": it.url} for it in todo]

        if not self.dry_run:
            for it in todo:
                self.fetch_item(fetcher, it)
            again = self.recheck_items(candidates, force=recheck == "force") \
                if recheck == "force" or (recheck == "auto" and limit is None) else []
            done = {d["url"] for d in self.report["delivered"]} | {it.url for it in again}
            if refetch:
                again += [ListItem(u, v.get("title") or "", v.get("date")) for u, v in self.state.items()
                          if u not in done and re.search(refetch, v.get("title") or "")]
            for it in again:
                self.fetch_item(fetcher, it, known=self.state[it.url])
            self.save_scan(list_ok)

        self.save_report(debug_pages)
        return not self.report["errors"]

    def recheck_items(self, candidates: list[ListItem], force: bool) -> list[ListItem]:
        """该复查的条目：已交付、最近发布（或本来源最近几条），离上次核对够久。"""
        cfg, now = self.cfg, utcnow()
        if cfg.recheck_days <= 0:
            return []
        dated = sorted(((_day(v.get("date")), u) for u, v in self.state.items() if _day(v.get("date"))), reverse=True)
        recent = {u for d, u in dated if (now.date() - d).days <= cfg.recheck_days} | {u for _, u in dated[:RECHECK_LATEST]}
        delivered = {d["url"] for d in self.report["delivered"]}
        titles = {it.url: it.title for it in candidates}
        out = []
        for _d, u in dated:
            v = self.state[u]
            last = v.get("checked_at") or v.get("fetched_at")
            due = force or not last or now - datetime.fromisoformat(last) >= timedelta(hours=cfg.recheck_hours)
            if u in recent and u not in delivered and due:
                out.append(ListItem(u, titles.get(u) or v.get("title") or "", v.get("date")))
        return out

    def fetch_item(self, fetcher: Fetcher, it: ListItem, known: dict | None = None) -> None:
        """抓一份报告。known：已交付过的记录，这次是复查，内容没变就只更新核对时间。"""
        cfg = self.cfg
        try:
            page = download(fetcher, cfg, it.url)
            if page.ext not in (".html", ".htm"):
                raise BadDownload(f"详情页不是网页（{page.content_type}）：{it.url}")
            text = body_text(page.data, cfg) if cfg.text_from == "html" else None
            if text is not None and not text:
                raise BadDownload(f"详情页里没有正文容器或正文是空的：{it.url}")
            links, foreign = parse_links(page.data, page.url, cfg)
            if cfg.expect_attachments and not links:
                raise Incomplete("详情页没有找到附件" + (f"（附件链接不在白名单域名里：{foreign[0]}）" if foreign else ""))
            files = [download(fetcher, cfg, u, text) for u, text in links]
            main = choose_main(cfg, it.title, files) if cfg.text_from == "attachment" else None
            if cfg.expect_attachments and cfg.text_from == "attachment" and main is None:
                raise Incomplete(f"附件里没有认出正文：{'、'.join(f.url for f in files)}")
        except Incomplete as e:
            return self.failed(it, known, str(e), "incomplete")
        except Exception as e:
            return self.failed(it, known, f"{type(e).__name__}: {e}" if not isinstance(e, BadDownload) else str(e), "error")
        published = published_at(page.data, cfg, it.date)
        if known is not None:
            self.report["rechecked"] += 1
            if self.unchanged(known, page, files, published):
                self.report["unchanged"] += 1
                known["checked_at"] = utcnow().isoformat()
                known.setdefault("published_at", published)
                known["fingerprint"] = fingerprint(cfg, page, files, published)
                known["files"] = [{"url": f.url, "sha256": f.sha256} for f in files]
                atomic_write(self.state_path, _dump(self.state))
                return None
        self.deliver(it, page, files, main, published, "changed" if known is not None else "new")
        return None

    def failed(self, it: ListItem, known: dict | None, reason: str, kind: str) -> None:
        if known is None:
            self.hold(it, reason, kind)
        else:                                  # 复查没成：已交付的那一份不动，下次再查
            self.report["warnings"].append(f"复查没成：{it.title} {it.url}：{reason}")

    def unchanged(self, known: dict, page: Download, files: list[Download], published: str | None) -> bool:
        if known.get("fingerprint"):
            return known["fingerprint"] == fingerprint(self.cfg, page, files, published)
        if files:                              # 旧状态没有指纹：比附件内容
            return sorted(known.get("attachments") or []) == sorted(f.sha256 for f in files)
        return known.get("sha256") == page.sha256


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="按 config/sources/*.toml 抓取原始文件")
    ap.add_argument("--source", action="append", help="只跑指定来源（可重复）")
    ap.add_argument("--limit", type=int, help="每个来源最多抓几条新条目（这时默认不复查）")
    ap.add_argument("--recheck", choices=["auto", "force", "off"], default="auto", help="复查最近发布的条目")
    ap.add_argument("--refetch", metavar="正则", help="另外核对标题匹配的已交付条目，内容变了就另交付一份")
    ap.add_argument("--dry-run", action="store_true", help="只解析列表页，不下载")
    args = ap.parse_args(argv)

    if args.dry_run:
        return crawl(args)
    with single_writer("fetcher.crawl"):
        return crawl(args)


def crawl(args) -> int:
    fetcher = Fetcher()
    ok = True
    for code, cfg in load_sources(args.source).items():
        run = Run(cfg, args.dry_run)
        ok &= run.execute(fetcher, args.limit, args.recheck, args.refetch)
        r = run.report
        print(f"[{code}] 列表页 {len(r['list_pages'])} 个，新条目 {len(r['new_items'])} 条，"
              f"交付 {len(r['delivered'])} 份（{r['files_saved']} 个文件，{r['bytes_saved'] / 1e6:.1f} MB），"
              f"待重试 {len(r['pending'])}，复查 {r['rechecked']}（没变 {r['unchanged']}），"
              f"警告 {len(r['warnings'])}，错误 {len(r['errors'])}")
        for d in r["delivered"]:
            print(f"  交付: {d['title']}（{d['files']} 个文件，{'内容变了' if d['reason'] == 'changed' else '新条目'}）{d['delivery_id']}")
        for w in r["warnings"]:
            print("  警告:", w)
        for e in r["errors"]:
            print("  错误:", e)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
