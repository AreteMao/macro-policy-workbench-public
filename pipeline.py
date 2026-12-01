"""日常流水线：拉取云端抓到的新文件 → 入库 → 解析 → 切块 → 句子画像 → 向量 → 重点表述 → 时间指向 → 切换替代版本 → 跨期对比 → 信号。

手动运行和定时任务都走这里，同一时间只跑一个（文件锁 + 数据库咨询锁）。
每次都先拉取、入库、解析，再查库里有没有没做完的任务（processing/progress.py，看实际数据），有就接着做后面的步骤；
收件箱里没有新清单也一样，上次在哪一步中断都能续上。都做完了就结束（--force 时照样往下跑，例如改了规则之后）。
拉取失败只报告，本机已收到的照常处理，最后退出码非 0。
每一步都是增量的、做完就提交。某一步的退出码：0 正常；3 个别条目失败（已记录，下次重试），后面的步骤照常跑；
其他非 0 表示这一步没法继续。向量、重点表述、时间指向没跑成不拦后面的：对比只算向量和画像都齐的版本，
别的期次照常推进；其余步骤没跑成，后面不跑，下次从这里接着来。

用法：
  python pipeline.py                 # 定时任务跑这个
  python pipeline.py --force         # 没有没做完的任务也把后面的步骤跑一遍
  python pipeline.py --skip embedding.sentences,embedding.chunks,analysis.orientation   # 不调外部接口
  python pipeline.py --only fetcher.ingest,processing.parse    # 只跑这几步
  python pipeline.py --status        # 三项运行状态、没做完的任务、停下等人处理的条目（只读）
  python pipeline.py --dry-run       # 只列出目录和要跑的步骤（不连库）

退出码：0 正常；1 有步骤没跑完或拉取失败；3 都跑了，个别条目失败；75 另一个流水线正在跑。
注意：embedding.* 调阿里云百炼，analysis.orientation 对规则判断不了的句子调 DeepSeek，都按量计费。
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

from fetcher.common import DATA_FETCH_DIR, EXIT_BUSY, EXIT_PARTIAL, INBOX_MANIFEST, POLICY_DATA_DIR, single_writer

ROOT = Path(__file__).resolve().parent
FETCH = ["fetcher.sync", "fetcher.ingest", "processing.parse"]          # 每次都跑
DERIVE = ["processing.chunk", "processing.slots", "embedding.sentences", "embedding.chunks",
          "analysis.phrases", "analysis.orientation", "processing.publish", "analysis.align_v6", "analysis.signals"]
NON_BLOCKING = {"fetcher.sync", "embedding.sentences", "embedding.chunks", "analysis.phrases", "analysis.orientation"}
STAGE_OF = {"embedding.sentences": "embed_sentences", "embedding.chunks": "embed_chunks"}   # 失败原因记到还差这一步的版本上
LOCK_KEY = 0x706F6C69                                                   # 数据库咨询锁：同一个库只有一个流水线


def run(module: str) -> tuple[int, str]:
    """跑一步，返回（退出码，错误输出里最后一行有内容的话）。错误输出照常显示。"""
    t = time.monotonic()
    print(f"\n▶ {module}", flush=True)
    last = ""
    with subprocess.Popen([sys.executable, "-m", module], cwd=ROOT, stderr=subprocess.PIPE, text=True, errors="replace") as p:
        for line in p.stderr:
            sys.stderr.write(line)
            sys.stderr.flush()
            text = line.strip()
            if text and not text.startswith("File ") and set(text) - set("^~ "):      # 异常回溯里只要最后那句原因
                last = text
    mark = "✓" if p.returncode == 0 else "△" if p.returncode == EXIT_PARTIAL else "✗"
    print(f"{mark} {module}（{time.monotonic() - t:.0f} 秒，退出码 {p.returncode}）", flush=True)
    return p.returncode, last


class Result:
    def __init__(self, conn) -> None:
        self.conn = conn
        self.partial: list[str] = []
        self.failed: list[str] = []

    def step(self, module: str) -> bool:
        """跑一步，返回能不能接着往下。"""
        code, why = run(module)
        if code == EXIT_PARTIAL:
            self.partial.append(module)
            return True
        if code:
            self.failed.append(module)
            self.record(module, code, why)
            if module in NON_BLOCKING:
                print(f"{module} 没跑成，先记下，后面的步骤照常跑", file=sys.stderr, flush=True)
                return True
            print(f"\n{module} 没跑完，后面的步骤没有跑；已提交的结果都保留，下次从这里接着做", file=sys.stderr, flush=True)
            return False
        return True

    def record(self, module: str, code: int, why: str) -> None:
        stage = STAGE_OF.get(module)
        if stage:
            from processing import progress
            for v in progress.versions(self.conn):
                if stage in v.missing:
                    progress.fail(self.conn, v.version_id, stage, f"{module} 退出码 {code}：{why}")

    @property
    def code(self) -> int:
        return 1 if self.failed else EXIT_PARTIAL if self.partial else 0


def connect():
    import psycopg
    return psycopg.connect(dbname=os.environ.get("PGDATABASE", "policydb"), autocommit=True)


def pipeline(conn, skip: set[str], force: bool) -> int:
    from processing import progress
    res = Result(conn)
    for m in FETCH:
        if m in skip:
            print(f"\n跳过 {m}")
        elif not res.step(m):
            return res.code
    tasks = [t for t in progress.unfinished(conn) if not t.held and t.due and t.stage not in ("入库", "解析")]
    if not tasks and not force:
        progress.refresh(conn)
        print("\n没有没做完的任务" + ("（拉取失败，见上）" if "fetcher.sync" in res.failed else ""))
        return res.code
    print(f"\n没做完的任务 {len(tasks)} 项：" if tasks else "\n没有没做完的任务，--force：照样往下跑")
    for t in tasks[:30]:
        print(f"  {t.line()}")
    for m in DERIVE:
        if m in skip:
            print(f"\n跳过 {m}")
        elif not res.step(m):
            break
    progress.refresh(conn)
    left = progress.unfinished(conn)
    print(f"\n这次跑完，还有 {len(left)} 项没做完" + ("：" if left else ""))
    for t in left[:30]:
        print(f"  {t.line()}")
    return res.code


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="日常流水线")
    ap.add_argument("--force", action="store_true", help="没有没做完的任务也跑后面的步骤")
    ap.add_argument("--skip", default="", help="跳过这些步骤（逗号分隔的模块名）")
    ap.add_argument("--only", default="", help="只跑这些步骤（逗号分隔的模块名）")
    ap.add_argument("--status", action="store_true", help="看运行状态，只读")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    skip, only = ({s.strip() for s in x.split(",") if s.strip()} for x in (args.skip, args.only))
    unknown = (skip | only) - set(FETCH + DERIVE)
    if unknown:
        raise SystemExit(f"没有这些步骤：{', '.join(sorted(unknown))}")
    if only:
        skip |= set(FETCH + DERIVE) - only
    if args.dry_run:
        print(f"数据库 {os.environ.get('PGDATABASE', 'policydb')}；数据目录 {POLICY_DATA_DIR}；运行报告 {DATA_FETCH_DIR}")
        print(f"收件箱里的清单 {len(list(INBOX_MANIFEST.glob('*.jsonl'))) if INBOX_MANIFEST.exists() else 0} 份")
        for m in FETCH + DERIVE:
            print(("跳过 " if m in skip else "     ") + m + ("" if m in FETCH else "（有没做完的任务才跑）"))
        return 0

    from processing import progress
    with connect() as conn:
        if not progress.migrated(conn):
            raise SystemExit("库里没有处理进度表：" + progress.MIGRATION)
        if args.status:
            print("\n".join(progress.status_lines(conn)))
            return 0
        with single_writer("pipeline"):
            if not conn.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_KEY,)).fetchone()[0]:
                print("另一个流水线正在写这个库，这次不跑", file=sys.stderr)
                return EXIT_BUSY
            return pipeline(conn, skip, args.force)


if __name__ == "__main__":
    sys.exit(main())
