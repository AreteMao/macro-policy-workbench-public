"""生成使用目录：日常查询在这里进行，和开发目录（仓库根目录）分开。

  .venv/bin/python desk/make_desk.py <目标目录>           生成或更新
  .venv/bin/python desk/make_desk.py <目标目录> --check   只检查链接、配置和卡片是否和仓库一致，不写文件

目标目录里生成：
  AGENTS.md                   使用模式的说明，由 desk/AGENTS.md.tmpl 和 skill 的 card.md 生成
  使用说明.md                 复制 desk/使用说明.md
  .mcp.json                   Claude Code 的服务配置
  .codex/config.toml          Codex 的服务配置（Codex 要先信任这个目录才读）
  .claude/skills/policy-rag   软链接，直接指向仓库的 .agents/skills/policy-rag（仓库里 skill 只有这一份）
  .agents/skills/policy-rag   软链接，同上（Codex）
  output/reports/             报告和笔记；工具生成的原文文件也在 output/ 下

只写目标目录，不连库，不读 ~/PolicyData。仓库路径由本脚本的位置推出。
可以重复运行：只覆盖带生成标记的文件和指向仓库的链接；output/ 里的内容不删不改。
目标目录不能在仓库里、不能包含仓库，也不能在 git 仓库里。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

DESK = Path(__file__).resolve().parent
REPO = DESK.parent
SKILL_DIRS = (".claude/skills/policy-rag", ".agents/skills/policy-rag")   # 使用目录里的两个链接
SKILL_SRC = REPO / ".agents/skills/policy-rag"   # 都直接指向正本，不链接到仓库 .claude 下的链接
CARD_SRC = REPO / ".agents/skills/policy-rag/card.md"
CARD_RE = re.compile(r"<!-- 功能卡 开始 -->\n.*?<!-- 功能卡 结束 -->", re.S)
MARK = "由 desk/make_desk.py 生成"
REDO = "重新生成：在仓库里运行 .venv/bin/python desk/make_desk.py <本目录>"
MARK_ENV = "POLICY_DESK"              # .mcp.json 不能写注释，生成标记放在服务的环境变量里


def card_block(text: str) -> str:
    """取出功能卡：从“功能卡 开始”到“功能卡 结束”两行注释，含注释本身。"""
    m = CARD_RE.search(text)
    if not m:
        raise SystemExit("找不到功能卡：要有 <!-- 功能卡 开始 --> 和 <!-- 功能卡 结束 --> 两行")
    return m.group(0)


def python_bin() -> Path:
    return REPO / ".venv" / "bin" / "python"   # 不 resolve：解析软链接会跳出虚拟环境


def server(target: Path) -> dict:
    """policy 服务的启动方式，Claude Code 和 Codex 两份配置共用。"""
    return {"command": str(python_bin()), "args": ["-m", "rag.mcp_server"],
            "env": {"PYTHONPATH": str(REPO), "POLICY_DB": "policydb", "POLICY_OUTPUT": str(target / "output")}}


def render_agents(target: Path) -> str:
    tmpl = (DESK / "AGENTS.md.tmpl").read_text(encoding="utf-8")
    card = card_block(CARD_SRC.read_text(encoding="utf-8"))
    body = (tmpl.replace("{{功能卡}}", card).replace("{{输出目录}}", str(target / "output"))
            .replace("{{仓库}}", str(REPO)))
    return f"<!-- {MARK}，勿手改。{REDO} -->\n{body}"


def render_guide() -> str:
    return f"<!-- {MARK}（复制仓库的 desk/使用说明.md），勿手改。{REDO} -->\n" + \
        (DESK / "使用说明.md").read_text(encoding="utf-8")


def render_mcp(target: Path) -> str:
    srv = server(target)
    srv["env"][MARK_ENV] = f"{MARK}，勿手改。{REDO}"
    return json.dumps({"mcpServers": {"policy": srv}}, ensure_ascii=False, indent=2) + "\n"


def _toml(s: str) -> str:
    return json.dumps(s, ensure_ascii=False)       # 路径里没有控制字符时，JSON 字符串就是合法的 TOML 基本字符串


def render_codex(target: Path) -> str:
    srv = server(target)
    lines = [f"# {MARK}，勿手改。{REDO}", "# Codex 只读受信任目录的项目配置：先运行 codex exec --trust --skip-git-repo-check -C <本目录> \"你好\"",
             "[mcp_servers.policy]", f"command = {_toml(srv['command'])}",
             "args = [" + ", ".join(_toml(a) for a in srv["args"]) + "]", "", "[mcp_servers.policy.env]"]
    lines += [f"{k} = {_toml(v)}" for k, v in srv["env"].items()]
    return "\n".join(lines) + "\n"


def expected_files(target: Path) -> dict[str, str]:
    return {"AGENTS.md": render_agents(target), "使用说明.md": render_guide(),
            ".mcp.json": render_mcp(target), ".codex/config.toml": render_codex(target)}


def is_ours(path: Path) -> bool:
    """已有的文件是不是本脚本生成的：文本文件看第一行的标记，.mcp.json 看 policy 服务的 POLICY_DESK。"""
    if path.is_symlink() or not path.is_file():
        return False
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.name == ".mcp.json":
        try:
            env = json.loads(text)["mcpServers"]["policy"]["env"]
        except (ValueError, KeyError, TypeError):
            return False
        return isinstance(env, dict) and str(env.get(MARK_ENV, "")).startswith(MARK)
    return MARK in text.split("\n", 1)[0]


def link_ok(link: Path, dest: Path) -> bool:
    return link.is_symlink() and os.readlink(link) == str(dest) and (dest / "SKILL.md").is_file()


def check_target(target: Path) -> None:
    """目标目录不能在仓库里、不能包含仓库，也不能在 git 仓库里。"""
    if target == REPO or REPO in target.parents or target in REPO.parents:
        raise SystemExit(f"目标目录不能是仓库、在仓库里或包含仓库：{target}")
    for d in (target, *target.parents):
        if (d / ".git").exists():
            raise SystemExit(f"目标目录在 git 仓库里（{d}），请换一个目录")
    if target.exists() and not target.is_dir():
        raise SystemExit(f"目标不是目录：{target}")


@dataclass
class Report:
    lines: list[str] = field(default_factory=list)
    problems: int = 0

    def ok(self, what: str, name: str) -> None:
        self.lines.append(f"  {what:<4}{name}")

    def bad(self, name: str, why: str) -> None:
        self.problems += 1
        self.lines.append(f"  问题  {name}：{why}")


def make(target: Path) -> Report:
    rep = Report()
    target.mkdir(parents=True, exist_ok=True)
    for name, text in expected_files(target).items():
        path = target / name
        if path.exists() or path.is_symlink():
            if not is_ours(path):
                rep.bad(name, "已存在，不是本脚本生成的，没有覆盖；挪走后重新运行")
                continue
            if path.read_text(encoding="utf-8") == text:
                rep.ok("不变", name)
                continue
            path.write_text(text, encoding="utf-8")
            rep.ok("更新", name)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            rep.ok("写入", name)
    for rel in SKILL_DIRS:
        link, dest = target / rel, SKILL_SRC
        if link_ok(link, dest):
            rep.ok("不变", f"{rel} -> {dest}")
        elif link.is_symlink() and REPO in Path(os.readlink(link)).parents:
            link.unlink()
            link.symlink_to(dest, target_is_directory=True)
            rep.ok("更新", f"{rel} -> {dest}")
        elif link.exists() or link.is_symlink():
            rep.bad(rel, "已存在，不是指向仓库的链接，没有覆盖；挪走后重新运行")
        else:
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(dest, target_is_directory=True)
            rep.ok("链接", f"{rel} -> {dest}")
    reports = target / "output" / "reports"
    rep.ok("不变" if reports.is_dir() else "目录", "output/reports/")
    reports.mkdir(parents=True, exist_ok=True)
    return rep


def check(target: Path) -> Report:
    rep = Report()
    if not target.is_dir():
        rep.bad(str(target), "目录不存在")
        return rep
    for name, text in expected_files(target).items():
        path = target / name
        if not path.exists():
            rep.bad(name, "缺少")
        elif not is_ours(path):
            rep.bad(name, "不是本脚本生成的")
        elif path.read_text(encoding="utf-8") != text:
            what = {"AGENTS.md": "和仓库的模板或功能卡不一致", "使用说明.md": "和仓库的 desk/使用说明.md 不一致",
                    ".mcp.json": "服务配置和仓库位置推出的不一致", ".codex/config.toml": "服务配置和仓库位置推出的不一致"}
            rep.bad(name, what[name])
        else:
            rep.ok("一致", name)
    for rel in SKILL_DIRS:
        link, dest = target / rel, SKILL_SRC
        if link_ok(link, dest):
            rep.ok("一致", f"{rel} -> {dest}")
        elif link.is_symlink():
            rep.bad(rel, f"链接指向 {os.readlink(link)}，应指向 {dest}")
        elif link.exists():
            rep.bad(rel, "是目录或文件，不是指向仓库的链接")
        else:
            rep.bad(rel, "缺少链接")
    if (target / "output" / "reports").is_dir():
        rep.ok("一致", "output/reports/")
    else:
        rep.bad("output/reports/", "缺少")
    return rep


NEXT = """下一步：
  Claude Code：在 {t} 打开 Claude Code，第一次会问是否启用 .mcp.json 里的 policy 服务，选启用。
  Codex：先信任这个目录，运行一次
    codex exec --trust --skip-git-repo-check -C "{t}" "你好"
  之后在这个目录打开 Codex。没有信任时 Codex 用全局配置的服务，文件会写到仓库的 rag/output/。"""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="生成或检查使用目录（日常查询用，和开发目录分开）")
    ap.add_argument("target", help="使用目录，例如 ~/Desktop/政策问答；必须由你给出，没有默认值")
    ap.add_argument("--check", action="store_true", help="只检查，不写文件；有问题时退出码为 1")
    args = ap.parse_args(argv)
    target = Path(args.target).expanduser().resolve()
    check_target(target)
    rep = check(target) if args.check else make(target)
    print(f"使用目录：{target}")
    print(f"仓库：{REPO}")
    print("\n".join(rep.lines))
    if rep.problems:
        print(f"有 {rep.problems} 个问题" + ("" if args.check else "；没有问题的部分已经写好"))
        if args.check:
            print(f"更新：在仓库里运行 .venv/bin/python desk/make_desk.py \"{target}\"")
        return 1
    print("全部一致" if args.check else NEXT.format(t=target))
    return 0


if __name__ == "__main__":
    sys.exit(main())
