"""重点表述的时间指向：前瞻（forward）/ 当期执行（current）/ 回顾（retrospective）/ 他者或一般（other）。

对象是当前版本里含重点表述的句子。先用规则判断（rule_label，规则依据见那一段的注释）：信号单一、没有冲突的直接标；
专栏、提到别国或宏观审慎、有回顾信号、信号冲突、没有时间信号的，交给 DeepSeek 按 analysis/orientation_guideline.md 标注，
并给出一句话理由。规则标注和 DeepSeek 标注各存一个 annotation_run（annotator 分别为 rules_v1 和模型名），
下游用 labels() 合并：规则标了的用规则，其余用 DeepSeek。

DeepSeek 部分，每句给模型：报告期及覆盖范围、章节、前一句、本句、后一句、句中的重点表述。每次请求 10 句，temperature 0，JSON 输出；
校验 id、标签取值、每个重点表述都有标签，不合格就重试。
结果写入 annotation_run（task = phrase_orientation，记模型和规则文本的哈希）与 annotation
（label = 句子的时间指向；output = {"phrases": {表述: 标签}, "reason": 理由}）。
同一模型、同一规则文本沿用同一个 run，已标过的句子跳过（中断后重跑接着做）；规则改了会新建 run。

配置（.env，不进 git）：DEEPSEEK_API_KEY；DEEPSEEK_BASE_URL（默认 https://api.deepseek.com）；
DEEPSEEK_MODEL（默认 deepseek-flash）。

用法：
  .venv/bin/python -m analysis.orientation --dry-run          # 规则能标多少、要交给 DeepSeek 多少
  .venv/bin/python -m analysis.orientation --ids 1,2,3        # 只让 DeepSeek 标指定句子（试跑，不经规则）
  .venv/bin/python -m analysis.orientation                    # 规则标注 + DeepSeek 标注其余
  .venv/bin/python -m analysis.orientation --report           # 统计已有标注
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import psycopg
import requests
from psycopg.types.json import Jsonb

from embedding.client import load_dotenv
from fetcher.common import series_with

TASK = "phrase_orientation"
LABELS = ("forward", "current", "retrospective", "other")
GUIDE = Path(__file__).resolve().parent / "orientation_guideline.md"
BATCH = 10
SYSTEM = """你是严谨的中国货币政策文本标注员。请严格按照下面的标注规则，判断每一条句子以及句中每个重点表述的时间指向。
只输出一个 JSON 对象：{"labels": [ {"id": ..., "label": "forward|current|retrospective|other",
"phrases": {"重点表述": "forward|current|retrospective|other", ...}, "reason": "一句话，不超过40字"}, ... ]}，
顺序与输入一致，不要输出其他内容。

=== 标注规则 ===
"""


def coverage(period: str) -> str:
    y, q = int(period[:4]), int(period[-1])
    return {1: f"覆盖{y}年1–3月", 2: f"覆盖{y}年上半年", 3: f"覆盖{y}年前三季度",
            4: f"覆盖{y}年全年，{y + 1}年初发布"}[q]


def load_items(conn, ids: list[int] | None = None) -> list[dict]:
    """在用版本和替代版本里含重点表述的句子，带上下文。只取配置了 orientation 的系列（config/series/）。"""
    rows = conn.execute(
        """SELECT s.sentence_id, d.period_label, coalesce(b.heading_path, ''), s.text,
                  (SELECT x.text FROM sentence x WHERE x.version_id = s.version_id AND x.ordinal = s.ordinal - 1),
                  (SELECT x.text FROM sentence x WHERE x.version_id = s.version_id AND x.ordinal = s.ordinal + 1),
                  array_agg(DISTINCT p.text ORDER BY p.text)
           FROM phrase_occurrence po JOIN phrase p ON p.phrase_id = po.phrase_id
           JOIN sentence s ON s.sentence_id = po.sentence_id JOIN block b ON b.block_id = s.block_id
           JOIN working_version w ON w.version_id = s.version_id JOIN document d ON d.document_id = w.document_id
           JOIN doc_series ds ON ds.series_id = d.series_id
           WHERE (%s::bigint[] IS NULL OR s.sentence_id = ANY(%s)) AND ds.code = ANY(%s)
           GROUP BY 1, 2, 3, 4, 5, 6 ORDER BY 2, 1""", (ids, ids, series_with("orientation"))).fetchall()
    return [{"id": sid, "period": per, "section": hp, "text": t, "prev": pv or "", "next": nx or "", "phrases": list(ph)}
            for sid, per, hp, t, pv, nx, ph in rows]


# ---------------------------------------------------------------------------
# 规则预判：能明确判断的直接标，判断不了的交给 DeepSeek
# ---------------------------------------------------------------------------
# 规则来自时间线里 25 处不协调出现的分析：回顾历史（专栏、早于报告期的年份）、报告期内已被取代的较早阶段、
# 当期真实的反向操作、对下一阶段的预告。规则只在信号单一、没有冲突时下结论：
#   专栏、提到别国或宏观审慎、有否定词 → 交给 DeepSeek（主体或语义要看上下文）
#   有任何回顾信号（早于报告期的年份、上一轮 / 当时 / 此前 / 前期……、报告期内较早阶段的时间词）→ 交给 DeepSeek
#   只有前瞻信号 → forward；只有当期信号 → current；两者都有 → 交给 DeepSeek
#   都没有：展望部分里“下一阶段 / 政策思路 / 取向”小节下的句子 → forward；
#          货币政策操作 / 货币信贷概况 / 金融市场运行部分的句子 → current；其余（内容摘要、宏观经济展望小节等）交给 DeepSeek
RULES_VERSION = "rules_v1"
_QUOTES = re.compile(r"[“”‘’「」『』\"']")
_YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})(?=\s*(?:年|[-－—–~至到]\s*(?:19|20)\d{2}\s*年))")
_OTHER = re.compile(r"美联储|美国|欧央行|欧洲央行|欧洲中央银行|欧元区|日本|英国|英格兰银行|加拿大|澳大利亚|新西兰|印度|巴西|"
                    r"俄罗斯|韩国|瑞士|瑞典|挪威|土耳其|阿根廷|南非|印尼|印度尼西亚|墨西哥|越南|菲律宾|泰国|新兴市场|新兴经济体|"
                    r"发达经济体|主要经济体|各国|全球央行|国际货币基金|IMF|国际清算银行|BIS|二十国集团|G20|"
                    r"宏观审慎|逆周期资本|逆周期因子|动态调整机制|差别准备金")
_NEG = re.compile(r"不是|并非|而非|不意味|不等于|并不|绝不是")
_RETRO = re.compile(r"上一轮|当时|此前|此后|历史上|曾经|曾一度|以往|过去|回顾|一直延用|延续至|前期|先前|早在|之前|去年|前年")
_FWD = re.compile(r"下一阶段|下阶段|下一步|今后|未来|明年|预计|"
                  r"将(?:继续|坚持|实施|执行|进一步|保持|按照|根据|全面|认真|密切|灵活|加强|综合|适时|着力|更加|坚定|落实|做好|"
                  r"稳妥|把握|引导|加大|采取|运用|注重|处理好|促进|推动|完善|深化|强化|发挥|统筹|充分)|"
                  r"要(?:继续|坚持|保持|实施|把握|处理好|加强|注重|进一步|根据|按照|综合运用|灵活|适时|着力|更加|切实|密切)")
_OUTLOOK_PART = re.compile(r"趋势|展望|预测|结论")
_OUTLOOK_SUB = re.compile(r"下一阶段|下阶段|主要思路|政策思路|政策取向|取向|政策措施|政策建议|具体措施")
# 报告本期情况的部分：其中回顾性的句子在 25 处不协调里都带有较早阶段的时间词（第一季度、年初、上半年），已先被交出去
_CURRENT_PART = re.compile(r"货币政策操作|货币信贷概况|金融市场运行|金融市场分析")
_CN_Q = "一二三四"


def _period_words(q: int) -> tuple[re.Pattern, re.Pattern | None, re.Pattern | None]:
    """按报告所在季度：当期时间词、报告期内较早阶段的时间词（算回顾信号，交给 DeepSeek）、指向报告期之后的时间词。"""
    cur = [r"本季度|当季|今年以来|今年"] + [f"第?{_CN_Q[q - 1]}季度"]
    cur.append({1: r"一季度", 2: r"上半年", 3: r"前三季度|前三个季度", 4: r"全年|下半年"}[q])
    early = [f"第?{_CN_Q[k]}季度" for k in range(q - 1)] + ([r"年初"] if q > 1 else [])
    if q >= 3:
        early.append("上半年")
    later = [r"下半年"] if q <= 2 else []
    return (re.compile("|".join(cur)), re.compile("|".join(early)) if early else None,
            re.compile("|".join(later)) if later else None)


def rule_label(x: dict) -> tuple[str | None, str]:
    """返回 (标签, 依据)；标签为 None 表示交给 DeepSeek，依据说明为什么。"""
    t = _QUOTES.sub("", x["text"])
    y, q = int(x["period"][:4]), int(x["period"][-1])
    part = x["section"].split(" > ")[0] if x["section"] else ""
    if "专栏" in x["section"]:
        return None, "专栏"
    if _OTHER.search(t):
        return None, "提到别国或宏观审慎"
    if _NEG.search(t):
        return None, "否定词"
    years = [int(v) for v in _YEAR.findall(t)]
    cur_re, early_re, later_re = _period_words(q)
    retro = [m.group() for m in _RETRO.finditer(t)] + [f"{v}年" for v in years if v < y]
    if early_re:
        retro += [m.group() for m in early_re.finditer(t)]
    if retro:
        return None, "回顾信号：" + "、".join(dict.fromkeys(retro))
    fwd = [m.group() for m in _FWD.finditer(t)] + [f"{v}年" for v in years if v > y]
    if later_re:
        fwd += [m.group() for m in later_re.finditer(t)]
    cur = [m.group() for m in cur_re.finditer(t)] + ([f"{y}年"] if q == 4 and y in years else [])
    if fwd and cur:
        return None, "前瞻与当期信号并存"
    if fwd:
        return "forward", "前瞻信号：" + "、".join(dict.fromkeys(fwd))
    if cur:
        return "current", "当期信号：" + "、".join(dict.fromkeys(cur))
    if _OUTLOOK_PART.search(part) and _OUTLOOK_SUB.search(x["section"]):
        return "forward", "展望部分的政策思路小节"
    if _CURRENT_PART.search(part):
        return "current", "报告本期情况的部分（操作 / 概况 / 市场），无回顾信号"
    return None, "没有明确的时间信号"


def prompt_item(x: dict) -> str:
    return json.dumps({"id": x["id"], "报告期": f"{x['period']}（{coverage(x['period'])}）",
                       "章节": x["section"].replace(" > ", " › ") or "（无）",
                       "前一句": x["prev"][:300], "本句": x["text"], "后一句": x["next"][:300],
                       "重点表述": x["phrases"]}, ensure_ascii=False)


def valid(o: dict, x: dict) -> bool:
    ph = o.get("phrases") or {}
    return (o.get("label") in LABELS and isinstance(ph, dict) and set(x["phrases"]) <= set(ph)
            and all(ph[k] in LABELS for k in x["phrases"]) and isinstance(o.get("reason"), str))


def call(session, cfg, system: str, items: list[dict], attempts: int = 5) -> list[dict]:
    body = {"model": cfg["model"], "temperature": 0, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": "请标注以下句子：\n" + "\n".join(prompt_item(x) for x in items)}]}
    delay, err = 2.0, ""
    for _ in range(attempts):
        try:
            r = session.post(f"{cfg['base']}/chat/completions", json=body, timeout=180)
            if r.status_code == 200:
                out = json.loads(r.json()["choices"][0]["message"]["content"])["labels"]
                got = {int(o["id"]): o for o in out if "id" in o}
                bad = [x["id"] for x in items if x["id"] not in got or not valid(got[x["id"]], x)]
                if not bad:
                    return [{**got[x["id"]], "id": x["id"],
                             "phrases": {k: got[x["id"]]["phrases"][k] for k in x["phrases"]}} for x in items]
                err = f"返回不完整或标签不合规：{bad[:5]}"
            elif r.status_code in (400, 401, 402, 403):
                raise SystemExit(f"DeepSeek 拒绝请求 HTTP {r.status_code}：{r.text[:200]}")
            else:
                err = f"HTTP {r.status_code}：{r.text[:200]}"
        except (requests.RequestException, ValueError, KeyError, TypeError) as e:
            err = f"{type(e).__name__}: {e}"
        time.sleep(delay)
        delay = min(delay * 2, 60)
    raise RuntimeError(f"重试 {attempts} 次仍失败：{err}")


def rules_sha() -> str:
    """规则的指纹：版本号 + 各正则 + 判断函数源码。规则改了就是新的 run。"""
    import inspect
    src = RULES_VERSION + "".join(r.pattern for r in (_QUOTES, _YEAR, _OTHER, _NEG, _RETRO, _FWD, _OUTLOOK_PART,
                                                      _OUTLOOK_SUB, _CURRENT_PART))
    src += inspect.getsource(rule_label) + inspect.getsource(_period_words)
    return hashlib.sha256(src.encode()).hexdigest()


def _run(conn, annotator: str, sha: str, params: dict) -> int:
    row = conn.execute("""SELECT run_id FROM annotation_run WHERE task = %s AND annotator = %s AND prompt_sha256 = %s
                          ORDER BY run_id DESC LIMIT 1""", (TASK, annotator, sha)).fetchone()
    if row:
        return row[0]
    row = conn.execute("""INSERT INTO annotation_run (task, annotator, prompt_sha256, params)
                          VALUES (%s, %s, %s, %s) RETURNING run_id""", (TASK, annotator, sha, Jsonb(params))).fetchone()
    return row[0]


def label_by_rules(conn, items: list[dict]) -> tuple[int, list[dict]]:
    """规则能判断的直接写入规则 run；返回 (run_id, 交给 DeepSeek 的句子)。"""
    run_id = _run(conn, RULES_VERSION, rules_sha(), {"source": "analysis/orientation.py rule_label"})
    decided, rest = [], []
    for x in items:
        lab, why = rule_label(x)
        (decided if lab else rest).append((x, lab, why))
    with conn.transaction():
        conn.execute("DELETE FROM annotation WHERE run_id = %s", (run_id,))
        conn.cursor().executemany(
            "INSERT INTO annotation (run_id, sentence_id, label, output) VALUES (%s, %s, %s, %s)",
            [(run_id, x["id"], lab, Jsonb({"phrases": {p: lab for p in x["phrases"]}, "reason": why}))
             for x, lab, why in decided])
    return run_id, [x for x, _, _ in rest]


def latest_runs(conn) -> tuple[int | None, int | None]:
    """(最新的规则 run, 最新的 DeepSeek run)。"""
    rows = dict(conn.execute("""SELECT annotator = %s, max(run_id) FROM annotation_run WHERE task = %s GROUP BY 1""",
                             (RULES_VERSION, TASK)).fetchall())
    return rows.get(True), rows.get(False)


def labels(conn) -> dict[int, dict]:
    """sentence_id → {label, phrases, reason, source}：规则标了的用规则，其余用 DeepSeek。时间线等下游读它。"""
    rule_run, llm_run = latest_runs(conn)
    out: dict[int, dict] = {}
    for run_id, source in ((llm_run, "deepseek"), (rule_run, "rules")):     # 后写的覆盖先写的
        if run_id is None:
            continue
        for sid, lab, o in conn.execute("SELECT sentence_id, label, output FROM annotation WHERE run_id = %s", (run_id,)):
            out[sid] = {"label": lab, "phrases": o.get("phrases") or {}, "reason": o.get("reason", ""), "source": source}
    return out


def report(conn) -> None:
    lab = labels(conn)
    cur = {r[0] for r in conn.execute("""SELECT DISTINCT po.sentence_id FROM phrase_occurrence po
                                         JOIN current_sentence cs ON cs.sentence_id = po.sentence_id
                                         JOIN doc_series ds ON ds.series_id = cs.series_id
                                         WHERE ds.code = ANY(%s)""", (series_with("orientation"),))}
    got = {k: v for k, v in lab.items() if k in cur}
    print(f"含重点表述的句子 {len(cur)} 句，已标 {len(got)} 句（规则 {sum(v['source'] == 'rules' for v in got.values())}，"
          f"DeepSeek {sum(v['source'] == 'deepseek' for v in got.values())}），未标 {len(cur - set(got))} 句")
    for src in ("rules", "deepseek"):
        print(f"  {src}：", dict(Counter(v["label"] for v in got.values() if v["source"] == src)))
    print("  表述出现：", dict(Counter(p for v in got.values() for p in v["phrases"].values())))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="重点表述的时间指向（DeepSeek 标注）")
    ap.add_argument("--ids", help="只标这些 sentence_id（逗号分隔）")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args(argv)
    load_dotenv()
    cfg = {"base": os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/"),
           "model": os.environ.get("DEEPSEEK_MODEL", "deepseek-flash")}
    guide = GUIDE.read_text(encoding="utf-8")
    sha = hashlib.sha256(guide.encode()).hexdigest()
    # 查询不打开外层事务，规则标注和每批模型标注各自提交。
    with psycopg.connect(dbname=os.environ.get("PGDATABASE", "policydb"), autocommit=True) as conn:
        if args.report:
            report(conn)
            return 0
        ids = [int(i) for i in args.ids.split(",")] if args.ids else None
        items = load_items(conn, ids)
        if args.dry_run:
            res = [(x,) + rule_label(x) for x in items]
            rest = [w for _, lab, w in res if lab is None]
            print(f"含重点表述的句子 {len(items)} 句：规则直接标 {len(items) - len(rest)} 句 "
                  f"{dict(Counter(lab for _, lab, _ in res if lab))}，交给 DeepSeek {len(rest)} 句"
                  f"（约 {len(rest) // BATCH + 1} 次请求）")
            print("  交给 DeepSeek 的原因：", dict(Counter(w.split("：")[0] for w in rest)))
            return 0
        if ids is None:                     # 全量：先过规则，只把判断不了的交给 DeepSeek
            rule_run, items = label_by_rules(conn, items)
            print(f"规则 run {rule_run}：直接标注 {len(load_items(conn)) - len(items)} 句；交给 DeepSeek {len(items)} 句", flush=True)
        key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
        if not key:
            raise SystemExit("没有找到 DEEPSEEK_API_KEY：请在 .env 里填写")
        run_id = _run(conn, cfg["model"], sha, {"base_url": cfg["base"], "temperature": 0, "batch": BATCH,
                                                "guideline": GUIDE.name})
        done = {r[0] for r in conn.execute("SELECT sentence_id FROM annotation WHERE run_id = %s", (run_id,))}
        todo = [x for x in items if x["id"] not in done]
        print(f"run {run_id}（{cfg['model']}）：待标 {len(todo)} 句，已标 {len(done)} 句", flush=True)
        session = requests.Session()
        session.headers.update({"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
        system = SYSTEM + guide
        lock = threading.Lock()
        batches = [todo[i:i + BATCH] for i in range(0, len(todo), BATCH)]
        n = 0
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = [pool.submit(call, session, cfg, system, b) for b in batches]
            for f in as_completed(futs):
                out = f.result()
                with lock:
                    with conn.transaction():
                        conn.cursor().executemany(
                            """INSERT INTO annotation (run_id, sentence_id, label, output) VALUES (%s, %s, %s, %s)
                               ON CONFLICT (run_id, sentence_id) DO UPDATE SET label = EXCLUDED.label, output = EXCLUDED.output""",
                            [(run_id, o["id"], o["label"], Jsonb({"phrases": o["phrases"], "reason": o["reason"]}))
                             for o in out])
                    n += len(out)
                    print(f"  {n}/{len(todo)}", flush=True)
        report(conn)
    return 0


if __name__ == "__main__":
    sys.exit(main())
