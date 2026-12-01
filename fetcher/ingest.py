"""入库：把收件箱里的原文校验后归档，写入 source / raw_snapshot，并在同一个事务里登记待解析的交付（delivery）。

每个清单是一个事务：任何一行校验不过，整份清单都不入库，留在收件箱下次再试，失败原因记进 ingest_failure；
连续失败 MAX_ATTEMPTS 次就移进 inbox/manifest/held 等人处理（--retry-held 放回来）。别的清单照常入库。
抓取现在一份报告一个清单，坏文件只影响它自己。
校验内容：来源配置存在；URL 域名在该来源的 allowed_hosts 里（以仓库里的配置为准）；
文件名格式正确；文件的 sha256 和字节数与清单一致；清单写的交付文件数齐全。

同一 URL、同一内容再次抓到时只更新 last_seen_at；first_seen_at 取最早的一次。字节相同的文件复用已有原件。
同一份清单重放（按交付编号），结果不变。
原件入库和登记待办一起提交：之后解析中断，下次运行从 delivery 里接着做，不靠收件箱里还有没有清单。

交付（delivery）= 一个官网页面 + 同次抓到的附件：
  · 正文附件以清单标的为准（main），不和历史附件比大小；旧清单没有标，按“优先 PDF、其次最大”在同次抓取里选；
  · 缺必需附件的记 incomplete，不进解析；
  · 同一页面有更新的交付时，旧的没解析完的记 superseded。快照都留着，delivery_file 记每次的页面和附件。

用法：
  python -m fetcher.ingest                 # 连接 PGDATABASE（默认 policydb）
  python -m fetcher.ingest --retry-held    # 把停下的清单放回收件箱再试
  PGDATABASE=policydb_dev python -m fetcher.ingest
退出码：0 正常；3 个别清单没入库（已记录）；1 连不上库等；75 另一个写入流程正在跑。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from datetime import date
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from .common import (
    EXIT_PARTIAL, INBOX_DONE, INBOX_FILES, INBOX_HELD, INBOX_MANIFEST, POLICY_DATA_DIR, RAW_DIR, KNOWN_EXTS,
    SourceConfig, load_sources, sha256_file, single_writer,
)
from .period import title_period

MAX_ATTEMPTS = 5                 # 同一份清单连续失败几次就停下等人处理
MAIN_EXTS = (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".rtf", ".odt", ".ofd")   # 可以当正文的附件
FILE_RE = re.compile(r"^([0-9a-f]{64})(\.[a-z]{2,5})$")


class ManifestError(Exception):
    pass


def archive(src: Path, sha: str, ext: str) -> str:
    """复制到 raw/<前两位>/<sha><ext>，返回相对 POLICY_DATA_DIR 的路径（写入 storage_path）。"""
    dest = RAW_DIR / sha[:2] / f"{sha}{ext}"
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        shutil.copyfile(src, tmp)
        tmp.replace(dest)
    return str(dest.relative_to(POLICY_DATA_DIR))


def upsert_source(cur, cfg: SourceConfig) -> int:
    cur.execute(
        """INSERT INTO source (name, base_url, channel, crawl_config)
           VALUES (%s, %s, %s, %s)
           ON CONFLICT (name) DO UPDATE
              SET base_url = EXCLUDED.base_url, channel = EXCLUDED.channel,
                  crawl_config = EXCLUDED.crawl_config
           RETURNING source_id""",
        (cfg.name, cfg.base_url, cfg.channel, Jsonb(cfg.raw)),
    )
    return cur.fetchone()[0]


def validate(rec: dict, sources: dict[str, SourceConfig]) -> tuple[SourceConfig, Path, str]:
    if not isinstance(rec, dict):
        raise ManifestError(f"应当是一个对象，实际是 {type(rec).__name__}")
    cfg = sources.get(rec.get("source_code"))
    if cfg is None:
        raise ManifestError(f"未知来源：{rec.get('source_code')}")
    for key in ("url", "requested_url"):
        if not cfg.host_allowed(rec.get(key) or ""):
            raise ManifestError(f"{key} 不在 {cfg.code} 允许的域名内：{rec.get(key)}")
    m = FILE_RE.match(rec.get("file") or "")
    if not m or m.group(2) not in KNOWN_EXTS | {".htm", ".bin"}:
        raise ManifestError(f"文件名不合法：{rec.get('file')}")
    sha, ext = m.groups()
    if sha != rec.get("sha256"):
        raise ManifestError(f"文件名与清单哈希不一致：{rec.get('file')}")
    path = INBOX_FILES / rec["file"]
    if not path.is_file():
        # 同一文件可能在本清单前面几行已归档并移出收件箱
        archived = RAW_DIR / sha[:2] / f"{sha}{ext}"
        if archived.is_file():
            path = archived
        else:
            raise ManifestError(f"收件箱里没有这个文件：{rec['file']}")
    if path.stat().st_size != rec.get("byte_size") or sha256_file(path) != sha:
        raise ManifestError(f"文件内容与清单不符（大小或哈希）：{rec['file']}")
    return cfg, path, ext


def read_manifest(manifest: Path, sources: dict[str, SourceConfig]) -> list[tuple[dict, SourceConfig, Path, str]]:
    """逐行校验，返回 [(记录, 来源, 文件, 扩展名)]。"""
    out = []
    for lineno, line in enumerate(manifest.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
            out.append((rec, *validate(rec, sources)))
        except (json.JSONDecodeError, ManifestError) as e:
            raise ManifestError(f"{manifest.name} 第 {lineno} 行：{e}") from None
    if not out:
        raise ManifestError(f"{manifest.name} 是空的")
    return out


def deliveries(name: str, rows: list[tuple[dict, SourceConfig, Path, str]]) -> list[dict]:
    """清单里的记录按交付分组。新清单按 delivery_id；旧清单（没有编号）按详情页和同一次运行里的附件。"""
    groups: dict[str, dict] = {}
    for rec, cfg, _path, ext in rows:
        page = rec["url"] if rec.get("role") == "detail" else rec.get("parent_url")
        key = rec.get("delivery_id") or f"{name}#{page}"
        g = groups.setdefault(key, {"key": key, "cfg": cfg, "detail": None, "files": [], "want": rec.get("files_in_delivery")})
        if rec.get("role") == "detail":
            g["detail"] = (rec, ext)
        else:
            g["files"].append((rec, ext))
    for g in groups.values():
        n = len(g["files"]) + (g["detail"] is not None)
        if g["detail"] is None:
            raise ManifestError(f"{name}：交付 {g['key']} 没有详情页")
        if g["want"] is not None and n != g["want"]:
            raise ManifestError(f"{name}：交付 {g['key']} 应有 {g['want']} 个文件，清单里只有 {n} 个")
        g["main"] = main_file(g)
    return list(groups.values())


def main_file(g: dict) -> dict | None:
    """正文所在的记录：详情页本身（text_from = html），或同次抓取的正文附件。"""
    if g["cfg"].text_from == "html":
        return g["detail"][0]
    marked = [rec for rec, ext in g["files"] if rec.get("main") and ext in MAIN_EXTS]
    if marked:
        return marked[0]
    if any("main" in rec for rec, _ in g["files"]):        # 新清单，抓取时没认出正文附件
        return None
    docs = [(rec, ext) for rec, ext in g["files"] if ext in MAIN_EXTS]
    best = max(docs, key=lambda x: (x[1] == ".pdf", x[0].get("byte_size") or 0), default=None)
    return best[0] if best else None


def register(cur, g: dict, source_id: int, snap: dict[tuple[str, str], int], manifest: str) -> str:
    """登记一份交付（解析的待办），返回状态。同一交付编号已登记过就不动。"""
    cfg, (detail, _), main = g["cfg"], g["detail"], g["main"]
    sid = lambda rec: snap[(rec["url"], rec["sha256"])]                     # noqa: E731
    status, error = "pending", None
    if not cfg.text_from:
        status = "skipped"
    elif main is None:
        status, error = "incomplete", "没有正文附件"
    pub = (detail.get("published_at") or detail.get("list_date") or "")[:10]
    try:
        published = date.fromisoformat(pub) if pub else None
    except ValueError:
        published = None
    if status == "pending" and cur.execute(
            "SELECT 1 FROM delivery WHERE source_id = %s AND detail_url = %s AND fetched_at > %s AND status <> 'incomplete'",
            (source_id, detail["url"], detail["fetched_at"])).fetchone():
        status = "superseded"                               # 迟到的旧交付：已经有更新的了
    row = cur.execute(
        """INSERT INTO delivery (delivery_key, source_id, detail_url, detail_snapshot_id, main_snapshot_id, list_title, list_date,
                                 published_date, period_label, manifest, fetched_at, status, last_error)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (delivery_key) DO NOTHING RETURNING delivery_id""",
        (g["key"], source_id, detail["url"], sid(detail), sid(main) if main else None, detail.get("list_title"),
         detail.get("list_date"), published, title_period(detail.get("list_title"), cfg.raw), manifest, detail["fetched_at"],
         status, error)).fetchone()
    if row is None:
        return "replayed"
    cur.executemany("INSERT INTO delivery_file (delivery_id, snapshot_id, role, is_main) VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                    [(row[0], sid(rec), rec.get("role") or "attachment", rec is main)
                     for rec in [detail, *(r for r, _ in g["files"])]])
    if status == "pending":                                 # 同一页面更早的、还没解析完的不用再做
        cur.execute("""UPDATE delivery SET status = 'superseded', updated_at = now()
                       WHERE source_id = %s AND detail_url = %s AND delivery_id <> %s AND fetched_at <= %s
                         AND status IN ('pending', 'failed', 'held')""",
                    (source_id, detail["url"], row[0], detail["fetched_at"]))
    return status


def ingest_manifest(conn, manifest: Path, sources: dict[str, SourceConfig]) -> dict:
    stats = {"inserted": 0, "seen_again": 0, "pending": 0, "incomplete": 0, "replayed": 0, "superseded": 0, "skipped": 0}
    to_remove: set[Path] = set()
    source_ids: dict[str, int] = {}
    snap: dict[tuple[str, str], int] = {}
    rows = read_manifest(manifest, sources)
    groups = deliveries(manifest.name, rows)
    with conn.transaction(), conn.cursor() as cur:
        for rec, cfg, path, ext in rows:
            if cfg.code not in source_ids:
                source_ids[cfg.code] = upsert_source(cur, cfg)
            storage_path = archive(path, rec["sha256"], ext)
            if path.parent == INBOX_FILES:
                to_remove.add(path)
            meta = {k: rec.get(k) for k in ("run_id", "delivery_id", "requested_url", "role", "parent_url",
                                            "list_title", "list_date", "published_at", "http")}
            cur.execute(
                """INSERT INTO raw_snapshot (source_id, url, content_sha256, storage_path, mime_type,
                                            byte_size, first_seen_at, last_seen_at, http_meta)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (url, content_sha256) DO UPDATE
                      SET first_seen_at = least(raw_snapshot.first_seen_at, EXCLUDED.first_seen_at),
                          last_seen_at  = greatest(raw_snapshot.last_seen_at, EXCLUDED.last_seen_at)
                   RETURNING snapshot_id, (xmax = 0) AS inserted""",
                (source_ids[cfg.code], rec["url"], rec["sha256"], storage_path, rec.get("mime_type"),
                 rec["byte_size"], rec["fetched_at"], rec["fetched_at"], Jsonb(meta)),
            )
            sid, inserted = cur.fetchone()
            snap[(rec["url"], rec["sha256"])] = sid
            stats["inserted" if inserted else "seen_again"] += 1
        for g in groups:                                    # 和快照同一个事务：要么都在，要么都不在
            stats[register(cur, g, source_ids[g["cfg"].code], snap, manifest.name)] += 1
        cur.execute("UPDATE ingest_failure SET resolved_at = now() WHERE manifest = %s AND resolved_at IS NULL", (manifest.name,))
    # 事务已提交，再清理收件箱
    INBOX_DONE.mkdir(parents=True, exist_ok=True)
    manifest.replace(INBOX_DONE / manifest.name)
    for p in to_remove:
        p.unlink(missing_ok=True)
    return stats


def record_failure(conn, manifest: Path, sources: dict[str, SourceConfig], error: str, *, permanent: bool = True) -> tuple[int, bool]:
    """入不了库的清单：记来源、期次、原因、次数。清单本身有问题的（permanent）连续失败够多次就停下等人处理；
    磁盘写不进去这类本机故障一直自动重试。返回（第几次，停下没有）。"""
    first: dict = {}
    try:
        first = json.loads(manifest.read_text(encoding="utf-8").splitlines()[0])
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, IndexError):
        pass
    first = first if isinstance(first, dict) else {}
    cfg = sources.get(first.get("source_code"))
    with conn.transaction():
        n = conn.execute(
            """INSERT INTO ingest_failure (manifest, source_code, detail_url, list_title, period_label, error)
               VALUES (%s, %s, %s, %s, %s, %s)
               ON CONFLICT (manifest) DO UPDATE SET error = EXCLUDED.error, attempts = ingest_failure.attempts + 1,
                   last_failed_at = now(), resolved_at = NULL
               RETURNING attempts""",
            (manifest.name, first.get("source_code"), first.get("detail_url") or first.get("parent_url") or first.get("url"),
             first.get("list_title"), title_period(first.get("list_title"), cfg.raw) if cfg else None, error)).fetchone()[0]
        held = permanent and n >= MAX_ATTEMPTS
        if held:
            conn.execute("UPDATE ingest_failure SET held = true WHERE manifest = %s", (manifest.name,))
    if held:
        INBOX_HELD.mkdir(parents=True, exist_ok=True)
        manifest.replace(INBOX_HELD / manifest.name)
    return n, held


def retry_held(conn) -> int:
    """停下的清单放回收件箱，失败次数清零。"""
    names = [m.name for m in sorted(INBOX_HELD.glob("*.jsonl"))] if INBOX_HELD.exists() else []
    for name in names:
        with conn.transaction():
            conn.execute("UPDATE ingest_failure SET held = false, attempts = 0 WHERE manifest = %s", (name,))
            (INBOX_HELD / name).replace(INBOX_MANIFEST / name)
    return len(names)


def run(retry: bool = False) -> int:
    sources = load_sources()
    ok = True
    with psycopg.connect(dbname=os.environ.get("PGDATABASE", "policydb"), autocommit=True) as conn:
        if conn.execute("SELECT to_regclass('delivery')").fetchone()[0] is None:
            print("库里没有 delivery：先执行 psql -d policydb -f migrations/014_pipeline_state.sql", file=sys.stderr)
            return 1
        if retry:
            print(f"放回收件箱 {retry_held(conn)} 份停下的清单")
        manifests = sorted(INBOX_MANIFEST.glob("*.jsonl")) if INBOX_MANIFEST.exists() else []
        if not manifests:
            print("收件箱是空的，没有要入库的清单")
            return 0
        for m in manifests:
            try:
                st = ingest_manifest(conn, m, sources)
                extra = "，".join(f"{zh} {st[k]}" for k, zh in (("pending", "待解析"), ("incomplete", "缺正文附件"), ("replayed", "重放"),
                                                              ("superseded", "已有更新的"), ("skipped", "不解析")) if st[k])
                print(f"[{m.name}] 新快照 {st['inserted']} 个，重复见到 {st['seen_again']} 个；交付：{extra or '无'}")
            except (ManifestError, OSError, ValueError, KeyError, psycopg.DataError, psycopg.IntegrityError) as e:
                ok = False
                why = str(e) if isinstance(e, ManifestError) else f"{type(e).__name__}: {e}"
                n, held = record_failure(conn, m, sources, why, permanent=not isinstance(e, OSError))
                e = why
                print(f"[{m.name}] 没有入库（第 {n} 次）：{e}" + ("；连续失败，移到 inbox/manifest/held 等人处理" if held else ""),
                      file=sys.stderr)
    return 0 if ok else EXIT_PARTIAL


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="入库：校验、归档、登记待办")
    ap.add_argument("--retry-held", action="store_true", help="停下的清单放回收件箱再试")
    args = ap.parse_args(argv)
    with single_writer("fetcher.ingest"):
        return run(args.retry_held)


if __name__ == "__main__":
    sys.exit(main())
