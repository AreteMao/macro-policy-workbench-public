"""同步：把云端定时抓取（.github/workflows/crawl.yml）提交到数据分支的新文件拉进本机收件箱。

数据分支（默认 crawl-data）的目录结构与 POLICY_DATA_DIR 相同：inbox/files、inbox/manifest、state。
本机在 POLICY_DATA_DIR/remote 保留它的一份克隆，每次同步：
  1. 拉取数据分支
  2. 本机没见过的清单（不在收件箱、inbox/manifest/done、inbox/manifest/held）连同它列出的文件复制进收件箱：
     文件先到位、核对哈希，再放清单；某一份清单缺文件或写坏了，只跳过这一份并报告，别的照常
  3. 把云端的已抓状态并入本机的 state/（同一条目取核对时间新的；本机再手动抓时不会重复下载）
之后照常 python -m fetcher.ingest：入库时仍会逐行校验域名、哈希和大小，云端来的文件不享受任何信任。

用法：
  python -m fetcher.sync                # 拉取
  python -m fetcher.sync --push-state   # 把本机的已抓状态推到数据分支（分支不存在时创建）。
                                        # 在本机回填过一个来源之后运行，云端就不会再抓一遍。
                                        # 原文不在本机档案 raw/ 里的条目不推，列出来（先入库再推）
退出码：0 正常；3 个别清单有问题（其余已拉取）；1 拉取或推送失败；75 另一个写入流程正在跑。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from .common import (
    EXIT_PARTIAL, INBOX_DONE, INBOX_FILES, INBOX_HELD, INBOX_MANIFEST, RAW_DIR, REMOTE_DIR, REPO_ROOT, STATE_DIR,
    atomic_write, sha256_file, single_writer,
)

BRANCH = os.environ.get("CRAWL_DATA_BRANCH", "crawl-data")


def git(*args: str, cwd: Path = REMOTE_DIR, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=check)


def origin_url() -> str:
    return git("remote", "get-url", "origin", cwd=REPO_ROOT).stdout.strip()


def branch_exists(url: str) -> bool:
    return bool(git("ls-remote", "--heads", url, BRANCH, cwd=REPO_ROOT).stdout.strip())


def ensure_clone(create: bool) -> bool:
    """准备好 REMOTE_DIR 并更新到数据分支的最新提交。分支不存在：create 时建一个空的孤立分支，否则返回 False。"""
    url = origin_url()
    exists = branch_exists(url)
    if not exists and not create:
        return False
    if not (REMOTE_DIR / ".git").exists():
        REMOTE_DIR.mkdir(parents=True, exist_ok=True)
        git("init", "-q")
        git("remote", "add", "origin", url)
    else:
        git("remote", "set-url", "origin", url)
    if exists:
        git("fetch", "-q", "origin", BRANCH)
        git("checkout", "-q", "-B", BRANCH, "FETCH_HEAD")
        git("reset", "-q", "--hard", "FETCH_HEAD")      # 这个克隆只是缓存，以远端为准
    else:
        git("checkout", "-q", "--orphan", BRANCH)
    return True


def known_manifest(name: str) -> bool:
    return any((d / name).exists() for d in (INBOX_MANIFEST, INBOX_DONE, INBOX_HELD))


def fetch_manifest(m: Path) -> int:
    """把一份云端清单和它列出的文件放进收件箱，返回复制了几个文件。文件都到位、哈希对得上，才放清单。"""
    copied = 0
    for n, line in enumerate(m.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
            name, sha = rec["file"], rec["sha256"]
        except (json.JSONDecodeError, KeyError, TypeError) as e:
            raise ValueError(f"第 {n} 行读不出来（{type(e).__name__}: {e}）") from None
        if not isinstance(name, str) or "/" in name or name.startswith("."):
            raise ValueError(f"第 {n} 行文件名不合法 {name!r}")
        src, dest, archived = REMOTE_DIR / "inbox" / "files" / name, INBOX_FILES / name, RAW_DIR / name[:2] / name
        if archived.exists() or (dest.exists() and sha256_file(dest) == sha):
            continue
        if not src.is_file():
            raise ValueError(f"列出的文件不在数据分支里：{name}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        shutil.copyfile(src, tmp)
        if sha256_file(tmp) != sha:
            tmp.unlink()
            raise ValueError(f"文件内容和清单的哈希不一致：{name}")
        tmp.replace(dest)
        copied += 1
    atomic_write(INBOX_MANIFEST / m.name, m.read_bytes())
    return copied


def newer(a: dict, b: dict) -> bool:
    """a 比 b 新：核对时间（没有就用抓取时间）更晚。"""
    when = lambda v: v.get("checked_at") or v.get("fetched_at") or ""      # noqa: E731
    return when(a) > when(b)


def merge_state(mine: dict, theirs: dict) -> tuple[dict, int]:
    """已抓状态合并：没有的加上，都有的取新的。返回（合并结果，改了几条）。"""
    out, n = dict(mine), 0
    for k, v in theirs.items():
        if k not in out or newer(v, out[k]):
            out[k] = v
            n += 1
    return out, n


def pull() -> int:
    if not ensure_clone(create=False):
        print(f"远端没有 {BRANCH} 分支：先运行 python -m fetcher.sync --push-state 创建")
        return 1
    manifests = sorted((REMOTE_DIR / "inbox" / "manifest").glob("*.jsonl"))
    new = [m for m in manifests if not known_manifest(m.name)]
    copied, bad = 0, []
    for m in new:
        try:
            copied += fetch_manifest(m)
        except (ValueError, OSError) as e:
            bad.append(f"{m.name}：{e}")
    merged = 0
    for f in sorted((REMOTE_DIR / "state").glob("*.seen.json")):
        local = STATE_DIR / f.name
        both, n = merge_state(json.loads(local.read_text(encoding="utf-8")) if local.exists() else {},
                              json.loads(f.read_text(encoding="utf-8")))
        if n:
            atomic_write(local, json.dumps(both, ensure_ascii=False, indent=1).encode())
            merged += n
    print(f"数据分支 {BRANCH}：清单 {len(manifests)} 份，新的 {len(new)} 份，复制文件 {copied} 个，"
          f"并入已抓状态 {merged} 条")
    for b in bad:
        print(f"  ✗ 没有拉取，下次再试：{b}", file=sys.stderr)
    return EXIT_PARTIAL if bad else 0


def archived(entry: dict) -> list[str]:
    """已抓条目的原文有哪些不在本机档案 raw/ 里。"""
    want = [entry.get("sha256"), *(entry.get("attachments") or [])]
    return [x for x in want if not x or not any((RAW_DIR / x[:2]).glob(f"{x}.*"))]


def push_state() -> int:
    ensure_clone(create=True)
    dest = REMOTE_DIR / "state"
    dest.mkdir(parents=True, exist_ok=True)
    added, skipped = 0, []
    for f in sorted(STATE_DIR.glob("*.seen.json")):
        target = dest / f.name
        theirs = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
        mine = {}
        for url, v in json.loads(f.read_text(encoding="utf-8")).items():
            if url not in theirs and archived(v):      # 原文没归档就推上去，云端以后不会再抓，这份报告就丢了
                skipped.append(f"{f.name[:-len('.seen.json')]} {v.get('title') or url}")
            else:
                mine[url] = v
        both, n = merge_state(theirs, mine)
        added += n
        atomic_write(target, json.dumps(both, ensure_ascii=False, indent=1).encode())
    for x in skipped:
        print(f"  没有推：{x}：原文不在本机档案里，先 python pipeline.py 入库", file=sys.stderr)
    readme = REMOTE_DIR / "README.md"
    if not readme.exists():
        readme.write_text("云端定时抓取的数据分支：inbox/（待入库的原始文件和清单）、state/（已抓过的链接）。\n"
                          "由 .github/workflows/crawl.yml 写入，本机用 python -m fetcher.sync 拉取。不要手工改。\n",
                          encoding="utf-8")
    git("add", "-A")
    if git("diff", "--cached", "--quiet", check=False).returncode == 0:
        print("已抓状态没有变化")
        return EXIT_PARTIAL if skipped else 0
    git("-c", "user.name=sync", "-c", "user.email=sync@localhost", "commit", "-q", "-m", f"state: +{added}")
    r = git("push", "-q", "origin", f"HEAD:{BRANCH}", check=False)
    if r.returncode != 0:
        print(f"推送失败（云端可能刚好提交了新内容，重跑一次即可）：{r.stderr.strip()}", file=sys.stderr)
        return 1
    print(f"已把本机的已抓状态推到 {BRANCH}：新增或更新 {added} 条")
    return EXIT_PARTIAL if skipped else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="与云端定时抓取的数据分支同步")
    ap.add_argument("--push-state", action="store_true", help="把本机的已抓状态推到数据分支")
    args = ap.parse_args(argv)
    with single_writer("fetcher.sync"):
        try:
            return push_state() if args.push_state else pull()
        except subprocess.CalledProcessError as e:
            print(f"git {' '.join(e.cmd[1:])} 失败：{e.stderr.strip()}", file=sys.stderr)
            return 1


if __name__ == "__main__":
    sys.exit(main())
