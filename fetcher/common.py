"""路径约定、来源配置、通用小工具。

三个区域，权限各不相同：
  仓库（本项目）           代码 + 已生效的来源配置 config/sources/*.toml
  POLICY_DATA_DIR          程序专用：收件箱、原文档案、爬虫状态。Agent 不应有任何权限
  DATA_FETCH_DIR           Agent 工作区：爬虫写运行报告给它看，它把修改建议写进 proposals/
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import re
import sys
import tomllib
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
SOURCES_DIR = REPO_ROOT / "config" / "sources"

POLICY_DATA_DIR = Path(os.environ.get("POLICY_DATA_DIR", Path.home() / "PolicyData"))
INBOX_FILES = POLICY_DATA_DIR / "inbox" / "files"          # 爬虫刚下载的原文，等待入库
INBOX_MANIFEST = POLICY_DATA_DIR / "inbox" / "manifest"    # 每次运行一个 .jsonl 清单
INBOX_DONE = INBOX_MANIFEST / "done"                       # 已入库的清单
INBOX_HELD = INBOX_MANIFEST / "held"                       # 连续入不了库、停下等人处理的清单
RAW_DIR = POLICY_DATA_DIR / "raw"                          # 按内容寻址的原文档案，只增不改
STATE_DIR = POLICY_DATA_DIR / "state"                      # 每个来源已抓过的链接、待重试的条目、最近一次扫描
REMOTE_DIR = POLICY_DATA_DIR / "remote"                    # 数据分支的本机克隆（fetcher.sync）
LOCK_DIR = POLICY_DATA_DIR / "locks"

DATA_FETCH_DIR = Path(os.environ.get("DATA_FETCH_DIR", Path.home() / "Data Fetch"))
REPORTS_DIR = DATA_FETCH_DIR / "reports"                   # 爬虫运行报告（Agent 只读这里来诊断）
PROPOSALS_DIR = DATA_FETCH_DIR / "proposals"               # Agent 提交的配置修改草案，人工审核后才生效

USER_AGENT = "Mozilla/5.0 (compatible; PolicyWorkbench/0.1; research crawler)"

# 退出码：流水线据此决定往不往下跑
EXIT_PARTIAL = 3          # 个别条目失败（已记录，下次重试），其余照常完成：后面的步骤继续
EXIT_BUSY = 75            # 另一个写入流程正在跑

EXT_BY_MIME = {
    "text/html": ".html",
    "application/pdf": ".pdf",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/zip": ".zip",
}
KNOWN_EXTS = set(EXT_BY_MIME.values())


@dataclass
class SourceConfig:
    code: str
    name: str
    channel: str
    base_url: str
    allowed_hosts: list[str]
    list_urls: list[str]
    item_selector: str
    link_selector: str
    date_selector: str | None = None
    title_pattern: str | None = None
    attachment_selector: str | None = None
    expect_attachments: bool = False          # 必须有附件：没找齐就不交付，留着下次重试
    main_attachment: str | None = None        # 一页有几个附件时，正文附件的链接文字或地址要匹配这个正则
    recheck_days: float = 45                  # 发布多少天内的条目定期复查（0 = 不复查）
    recheck_hours: float = 24                 # 同一条目两次复查至少间隔多少小时
    min_interval_seconds: float = 3.0
    max_bytes: int = 100 * 1024 * 1024
    series_code: str | None = None
    next_selector: str | None = None          # 列表翻页：“下一页”链接的选择器
    next_text: str | None = None              # 链接文字必须等于它（同一选择器还会选中“尾页”）
    next_attr: str = "href"                   # 下一页地址所在的属性
    max_pages: int = 50                       # 每个入口最多翻多少页
    raw: dict = field(default_factory=dict)   # 原始 TOML，入库时存进 source.crawl_config

    def host_allowed(self, url: str) -> bool:
        p = urlparse(url)
        return p.scheme in ("http", "https") and p.hostname in self.allowed_hosts

    def title_ok(self, title: str) -> bool:
        return self.title_pattern is None or re.search(self.title_pattern, title) is not None

    @property
    def text_from(self) -> str:
        """正文在哪：attachment（默认）或 html（详情页本身）；来源不解析（没有 [document]）时为空串。"""
        doc = self.raw.get("document")
        return "" if doc is None else doc.get("text_from", "attachment")


def load_source(path: Path) -> SourceConfig:
    with open(path, "rb") as f:
        d = tomllib.load(f)
    lst, det = d.get("list", {}), d.get("detail", {})
    missing = [k for k in ("code", "name", "channel", "base_url", "allowed_hosts") if k not in d]
    missing += [f"list.{k}" for k in ("urls", "item_selector", "link_selector") if k not in lst]
    if missing:
        raise ValueError(f"{path.name} 缺少字段：{', '.join(missing)}")
    if d["code"] != path.stem:
        raise ValueError(f"{path.name} 的 code 必须与文件名一致（{path.stem}）")
    return SourceConfig(
        code=d["code"], name=d["name"], channel=d["channel"], base_url=d["base_url"],
        allowed_hosts=list(d["allowed_hosts"]),
        list_urls=list(lst["urls"]), item_selector=lst["item_selector"],
        link_selector=lst["link_selector"], date_selector=lst.get("date_selector"),
        title_pattern=lst.get("title_pattern"),
        attachment_selector=det.get("attachment_selector"),
        expect_attachments=bool(det.get("expect_attachments", False)),
        main_attachment=det.get("main_attachment"),
        recheck_days=float(d.get("recheck", {}).get("days", 45)),
        recheck_hours=float(d.get("recheck", {}).get("every_hours", 24)),
        min_interval_seconds=float(d.get("min_interval_seconds", 3)),
        max_bytes=int(d.get("max_bytes", 100 * 1024 * 1024)),
        series_code=d.get("series_code"),
        next_selector=lst.get("next_selector"), next_text=lst.get("next_text"),
        next_attr=lst.get("next_attr", "href"), max_pages=int(lst.get("max_pages", 50)),
        raw=d,
    )


SERIES_DIR = REPO_ROOT / "config" / "series"


def load_series(code: str) -> dict:
    """系列定义 config/series/<code>.toml：name、frequency、org。来源配置只用 series_code 指向它。"""
    path = SERIES_DIR / f"{code}.toml"
    if not path.exists():
        raise ValueError(f"找不到系列配置：{path.name}")
    with open(path, "rb") as f:
        d = tomllib.load(f)
    if d.get("code") != code or not d.get("name"):
        raise ValueError(f"{path.name} 需要 code（与文件名一致）和 name")
    return d


def series_with(step: str) -> list[str]:
    """配置了某个分析步骤（config/series/*.toml 的 analysis 列表）的系列代码。
    对齐模型和时间指向规则是按执行报告调的，新系列要验证过才加进去。"""
    out = []
    for path in sorted(SERIES_DIR.glob("*.toml")):
        if step in load_series(path.stem).get("analysis", []):
            out.append(path.stem)
    return out


def series_without(step: str) -> list[str]:
    """在 config/series/*.toml 里把某一步关掉（<step> = false）的系列代码。例：chunk = false。"""
    return [p.stem for p in sorted(SERIES_DIR.glob("*.toml")) if load_series(p.stem).get(step) is False]


def load_sources(codes: list[str] | None = None) -> dict[str, SourceConfig]:
    paths = sorted(SOURCES_DIR.glob("*.toml"))
    if codes:
        wanted = set(codes)
        unknown = wanted - {p.stem for p in paths}
        if unknown:
            raise SystemExit(f"找不到来源配置：{', '.join(sorted(unknown))}")
        paths = [p for p in paths if p.stem in wanted]
    return {p.stem: load_source(p) for p in paths}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def guess_ext(content_type: str | None, url: str) -> str:
    mime = (content_type or "").split(";")[0].strip().lower()
    if mime in EXT_BY_MIME:
        return EXT_BY_MIME[mime]
    suffix = Path(urlparse(url).path).suffix.lower()
    return suffix if suffix in KNOWN_EXTS | {".htm"} else ".bin"


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_bytes(data)
    tmp.replace(path)


# ---------------------------------------------------------------------------
# 同一时间只有一个写入流程
# ---------------------------------------------------------------------------

_LOCK_ENV = "POLICY_WRITER_LOCK"


@contextmanager
def single_writer(what: str):
    """POLICY_DATA_DIR 下的排它锁：流水线、抓取、同步、入库共用一把，手动运行和定时任务不会同时写。
    流水线持锁后启动的子进程靠环境变量认出来，不再抢锁。进程退出（包括被杀）时锁自动释放。"""
    if os.environ.get(_LOCK_ENV) == str(POLICY_DATA_DIR):
        yield
        return
    LOCK_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOCK_DIR / "writer.lock", "a+", encoding="utf-8") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            f.seek(0)
            print(f"另一个写入流程正在跑（{f.read().strip() or '未知'}），{what} 这次不跑", file=sys.stderr)
            raise SystemExit(EXIT_BUSY) from None
        f.seek(0)
        f.truncate()
        f.write(f"{what} 进程 {os.getpid()}，{utcnow():%Y-%m-%d %H:%M:%S} UTC")
        f.flush()
        os.environ[_LOCK_ENV] = str(POLICY_DATA_DIR)
        try:
            yield
        finally:
            os.environ.pop(_LOCK_ENV, None)
            f.seek(0)
            f.truncate()
            f.flush()
