"""用 DeepSeek 按标注规则给候选句对打标签（双标中的一方；另一方是 Claude，分歧由人工复核）。

配置（.env，不进 git）：
  DEEPSEEK_API_KEY    必填
  DEEPSEEK_BASE_URL   默认 https://api.deepseek.com
  DEEPSEEK_MODEL      默认 deepseek-flash（DeepSeek-V4.1-Flash）

每次请求标 10 对，temperature 0，要求输出 JSON。结果追加到 eval/labels_deepseek.jsonl，
已标过的 id 跳过（中断后重跑接着做）。模型名和规则文本的哈希记在 eval/labels_deepseek.meta.json。

用法：.venv/bin/python eval/label_deepseek.py [--limit 20]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

import requests

from embedding.client import load_dotenv

HERE = Path(__file__).resolve().parent
GUIDE = HERE / "align_guideline.md"
TODO = HERE / "to_label.jsonl"
OUT = HERE / "labels_deepseek.jsonl"
META = HERE / "labels_deepseek.meta.json"
BATCH = 10

SYSTEM = """你是严谨的中文政策文本标注员。请严格按照下面的标注规则，判断每一对句子。
只输出一个 JSON 对象：{"labels": [ {"id": ..., "label": 0或1, "subtype": "data_update|rewording|substantive|none",
"confidence": "high|low", "reason": "不超过30字"} , ... ]}，顺序与输入一致，不要输出其他内容。

=== 标注规则 ===
"""


def done_ids() -> set[str]:
    if not OUT.exists():
        return set()
    return {json.loads(l)["id"] for l in OUT.read_text(encoding="utf-8").splitlines() if l.strip()}


def call(session, cfg, system: str, items: list[dict], attempts: int = 5) -> list[dict]:
    user = "请标注以下句对：\n" + "\n".join(
        json.dumps({"id": x["id"], "上期章节": x["old_section"], "上期句": x["old_text"],
                    "本期章节": x["new_section"], "本期句": x["new_text"]}, ensure_ascii=False) for x in items)
    body = {"model": cfg["model"], "temperature": 0, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    delay = 2.0
    for i in range(attempts):
        try:
            r = session.post(f"{cfg['base']}/chat/completions", json=body, timeout=120)
            if r.status_code == 200:
                out = json.loads(r.json()["choices"][0]["message"]["content"])["labels"]
                got = {o["id"]: o for o in out}
                if set(got) == {x["id"] for x in items}:
                    return [got[x["id"]] for x in items]
                err = f"返回的 id 不全：{sorted(got)}"
            elif r.status_code in (400, 401, 402, 403):
                raise SystemExit(f"DeepSeek 拒绝请求 HTTP {r.status_code}：{r.text[:200]}")
            else:
                err = f"HTTP {r.status_code}：{r.text[:200]}"
        except (requests.RequestException, ValueError, KeyError) as e:
            err = f"{type(e).__name__}: {e}"
        time.sleep(delay)
        delay = min(delay * 2, 60)
    raise RuntimeError(f"重试 {attempts} 次仍失败：{err}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, help="只标前 N 对（试跑）")
    args = ap.parse_args()
    load_dotenv()
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        raise SystemExit("没有找到 DEEPSEEK_API_KEY：请在 .env 里填写")
    cfg = {"base": os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/"),
           "model": os.environ.get("DEEPSEEK_MODEL", "deepseek-flash")}
    guide = GUIDE.read_text(encoding="utf-8")
    system = SYSTEM + guide
    META.write_text(json.dumps({"model": cfg["model"], "base_url": cfg["base"], "temperature": 0, "batch": BATCH,
                                "guideline_sha256": hashlib.sha256(guide.encode()).hexdigest()},
                               ensure_ascii=False, indent=2), encoding="utf-8")

    items = [json.loads(l) for l in TODO.read_text(encoding="utf-8").splitlines() if l.strip()]
    if args.limit:
        items = items[:args.limit]
    done = done_ids()
    todo = [x for x in items if x["id"] not in done]
    print(f"模型 {cfg['model']}：待标 {len(todo)} 对（已标 {len(done)}）")
    s = requests.Session()
    s.headers.update({"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    with open(OUT, "a", encoding="utf-8") as f:
        for i in range(0, len(todo), BATCH):
            for o in call(s, cfg, system, todo[i:i + BATCH]):
                f.write(json.dumps(o, ensure_ascii=False) + "\n")
            f.flush()
            print(f"  {min(i + BATCH, len(todo))}/{len(todo)}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
