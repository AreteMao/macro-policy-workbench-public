"""备份和恢复演练：本机原文档案、Postgres、处理状态。由用户运行（要能 pg_dump 正式库）。

  .venv/bin/python deploy/backup.py backup ~/Backups/policy        # 生成 <目录>/<时间>/
  .venv/bin/python deploy/backup.py check ~/Backups/policy/<时间>   # 恢复到临时库核对，跑完删掉临时库

备份内容：db.dump（pg_dump 自定义格式）、data/raw（原文档案，和上一次备份相同的文件用硬链接）、data/state、data/inbox、
manifest.json（各表行数、原文文件数）。持有写入锁，备份期间流水线不会写；先备库、再拷档案，库里提到的原文一定在备份里。
核对内容：备份能恢复；各表行数和备份时一样；每个原始快照的文件都在，大小和 SHA-256 对得上；每份文件的在用版本都读得出全文。
临时库名 policydb_restore_check，已存在就不动它、直接报错。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import psycopg  # noqa: E402

from fetcher.common import POLICY_DATA_DIR, sha256_file, single_writer  # noqa: E402

PGBIN = Path(os.environ.get("PGBIN", "/opt/homebrew/opt/postgresql@18/bin"))
TEMP_DB = "policydb_restore_check"
DIRS = ("raw", "state", "inbox")


def pg(tool: str, *args: str) -> None:
    subprocess.run([str(PGBIN / tool), *args], check=True)


def counts(conn) -> dict[str, int]:
    tables = [r[0] for r in conn.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' AND table_type = 'BASE TABLE' ORDER BY 1")]
    return {t: conn.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0] for t in tables}


def copy_tree(src: Path, dest: Path, prev: Path | None) -> int:
    """照抄一个目录；内容寻址的原文档案只增不改，上一次备份里有的就用硬链接。"""
    n = 0
    for f in sorted(p for p in src.rglob("*") if p.is_file() and not p.name.endswith(".part")):
        rel = f.relative_to(src)
        out = dest / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        old = prev / rel if prev else None
        if old and old.is_file() and old.stat().st_size == f.stat().st_size and sha256_file(old) == sha256_file(f):
            os.link(old, out)
        else:
            shutil.copy2(f, out)
        n += 1
    return n


def backup(dest: Path) -> int:
    db = os.environ.get("PGDATABASE", "policydb")
    snaps = sorted(p for p in dest.glob("20*") if (p / "manifest.json").exists()) if dest.exists() else []
    snap = dest / datetime.now().strftime("%Y%m%d-%H%M%S")
    snap.mkdir(parents=True)
    with single_writer("备份"):
        with psycopg.connect(dbname=db, autocommit=True) as conn:
            n = counts(conn)
        pg("pg_dump", "-Fc", "-d", db, "-f", str(snap / "db.dump"))
        files = {}
        for d in DIRS:
            if (POLICY_DATA_DIR / d).exists():
                files[d] = copy_tree(POLICY_DATA_DIR / d, snap / "data" / d, snaps[-1] / "data" / d if snaps else None)
    (snap / "manifest.json").write_text(json.dumps({"db": db, "tables": n, "files": files}, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"备份好了：{snap}；{sum(n.values())} 行，原文 {files.get('raw', 0)} 个文件。"
          f"恢复演练：.venv/bin/python deploy/backup.py check {snap}")
    return 0


def check(snap: Path) -> int:
    want = json.loads((snap / "manifest.json").read_text(encoding="utf-8"))
    with psycopg.connect(dbname="postgres", autocommit=True) as admin:
        if admin.execute("SELECT 1 FROM pg_database WHERE datname = %s", (TEMP_DB,)).fetchone():
            print(f"{TEMP_DB} 已经存在，没有动它：确认没用以后先删掉", file=sys.stderr)
            return 1
        admin.execute(f"CREATE DATABASE {TEMP_DB} TEMPLATE template0")
        try:
            pg("pg_restore", "--no-owner", "--no-privileges", "--exit-on-error", "-d", TEMP_DB, str(snap / "db.dump"))
            with psycopg.connect(dbname=TEMP_DB, autocommit=True) as conn:
                bad = [f"{t}：备份时 {n} 行，恢复出来 {m} 行" for t, n in want["tables"].items()
                       if (m := counts(conn).get(t)) != n]
                rows = conn.execute("SELECT storage_path, content_sha256, byte_size FROM raw_snapshot").fetchall()
                for path, sha, size in rows:
                    f = snap / "data" / path
                    if not f.is_file():
                        bad.append(f"缺原文：{path}")
                    elif f.stat().st_size != size or sha256_file(f) != sha:
                        bad.append(f"原文内容不对：{path}")
                empty = conn.execute("""SELECT count(*) FROM document d JOIN text_version v ON v.version_id = d.canonical_version_id
                                        WHERE v.full_text = ''""").fetchone()[0]
                docs = conn.execute("SELECT count(*) FROM document WHERE canonical_version_id IS NOT NULL").fetchone()[0]
                if empty:
                    bad.append(f"{empty} 份文件读不出全文")
        finally:
            admin.execute(f"DROP DATABASE IF EXISTS {TEMP_DB} WITH (FORCE)")
    for b in bad[:20]:
        print(f"✗ {b}", file=sys.stderr)
    if bad:
        print(f"恢复演练没有通过：{len(bad)} 处问题", file=sys.stderr)
        return 1
    print(f"恢复演练通过：{len(want['tables'])} 张表行数一致，{len(rows)} 个原始快照的文件都在且哈希一致，{docs} 份文件可读")
    return 0


def main() -> int:
    if len(sys.argv) != 3 or sys.argv[1] not in ("backup", "check"):
        print(__doc__)
        return 2
    return {"backup": backup, "check": check}[sys.argv[1]](Path(sys.argv[2]).expanduser())


if __name__ == "__main__":
    sys.exit(main())
