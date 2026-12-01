"""中央银行各项工具操作情况总表：各月的表合成一张，月份为行、工具为列。

逆回购的两行口径换过三次（见 config/sources/pbc_ops.toml），总表里按组相加成“逆回购”一列，跨期可比；
--raw 按原始工具名称分列（口径不同的月份留空）。“-”表示当月没有发生，不是 0。

用法：
  .venv/bin/python -m analysis.ops                      # 净投放
  .venv/bin/python -m analysis.ops --metric injection   # 投放（或 withdrawal 回笼）
  .venv/bin/python -m analysis.ops --csv exports/pbc_ops_总表.csv   # 导出：每个项目投放 / 回笼 / 净投放三列，可用 Excel 打开
  .venv/bin/python -m analysis.ops --raw                # 不合并逆回购
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
import unicodedata
from pathlib import Path

import psycopg

METRICS = {"net": "净投放", "injection": "投放", "withdrawal": "回笼"}


def load(conn, raw: bool) -> tuple[list[str], list[str], dict]:
    """返回（月份，项目，{(月份, 项目): (投放, 回笼, 净投放)}）。项目按表内顺序，后出现的名称排在同组之后。"""
    if raw:
        sql = """SELECT period_label, period_start, ordinal, tool, injection, withdrawal, net
                 FROM current_operation_stat ORDER BY period_start, ordinal"""
    else:
        sql = """SELECT period_label, period_start, ordinal, item, injection, withdrawal, net
                 FROM operation_summary ORDER BY period_start, ordinal"""
    periods, items, order, data = [], [], {}, {}
    for label, _, ordinal, item, inj, wd, net in conn.execute(sql):
        if label not in periods:
            periods.append(label)
        if item not in order:
            order[item] = (ordinal, len(order))
            items.append(item)
        data[(label, item)] = (inj, wd, net)
    items.sort(key=lambda x: order[x])
    return periods, items, data


def total(data: dict, period: str, items: list[str], k: int):
    vals = [data[(period, it)][k] for it in items if (period, it) in data and data[(period, it)][k] is not None]
    return sum(vals) if vals else None


def fmt(v) -> str:
    return "-" if v is None else f"{v:,.0f}" if v == int(v) else f"{v:,.2f}"


def width(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def pad(s: str, n: int) -> str:
    return " " * max(n - width(s), 0) + s


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="工具操作情况总表")
    ap.add_argument("--metric", choices=list(METRICS), default="net")
    ap.add_argument("--raw", action="store_true", help="按原始工具名称分列，不合并逆回购")
    ap.add_argument("--csv", help="导出到这个文件（每个项目三列）")
    args = ap.parse_args(argv)
    with psycopg.connect(dbname=os.environ.get("PGDATABASE", "policydb")) as conn:
        periods, items, data = load(conn, args.raw)
    if not periods:
        print("operation_stat 里没有数据")
        return 1
    if args.csv:
        path = Path(args.csv)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", newline="", encoding="utf-8-sig") as f:      # 带 BOM，Excel 直接打开不乱码
            w = csv.writer(f)
            w.writerow(["月份"] + [f"{it}_{m}" for it in items + ["合计"] for m in ("投放", "回笼", "净投放")])
            for p in periods:
                row = [f"{p[:4]}-{p[5:]}"]
                for it in items:
                    row += ["" if v is None else str(v) for v in data.get((p, it), (None, None, None))]
                row += ["" if (t := total(data, p, items, k)) is None else str(t) for k in range(3)]
                w.writerow(row)
        print(f"已导出 {len(periods)} 个月 × {len(items)} 个项目（单位：亿元）：{path}")
        return 0
    k = ["injection", "withdrawal", "net"].index(args.metric)
    cols = items + ["合计"]
    widths = [max(width(c), 8) for c in cols]
    print(f"中央银行各项工具{METRICS[args.metric]}（亿元）  {periods[0]} – {periods[-1]}\n")
    print(pad("月份", 8) + "  " + "  ".join(pad(c, w) for c, w in zip(cols, widths)))
    for p in periods:
        vals = [data.get((p, it), (None, None, None))[k] for it in items] + [total(data, p, items, k)]
        print(pad(f"{p[:4]}-{p[5:]}", 8) + "  " + "  ".join(pad(fmt(v), w) for v, w in zip(vals, widths)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
