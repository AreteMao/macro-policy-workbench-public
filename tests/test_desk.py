"""使用目录（desk/make_desk.py）和功能卡的测试。不连库，只在临时目录里写。

  .venv/bin/python -m unittest tests.test_desk
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import shutil
import tempfile
import tomllib
import unittest
from pathlib import Path

from desk import make_desk

ROOT = Path(__file__).resolve().parent.parent
CARD_MD = ROOT / ".agents/skills/policy-rag/card.md"
GUIDE = ROOT / "desk/使用说明.md"


def run(*args: str) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = make_desk.main(list(args))
    return code, out.getvalue()


def snapshot(d: Path) -> dict[str, str]:
    """目录里每个文件的内容、每个链接的指向（不进链接）。"""
    snap = {}
    for p in sorted(d.rglob("*")):
        rel = str(p.relative_to(d))
        if p.is_symlink():
            snap[rel] = "-> " + str(p.readlink())
        elif p.is_file():
            snap[rel] = p.read_text(encoding="utf-8")
    return snap


class Card(unittest.TestCase):
    def test_card_same_in_three_places(self):
        card = make_desk.card_block(CARD_MD.read_text(encoding="utf-8"))
        first, rest = card.split("\n", 2)[1], card.split("\n", 2)[2]
        self.assertIn("{起止}", first)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp).resolve() / "desk"
            self.assertEqual(run(str(target))[0], 0)
            self.assertEqual(make_desk.card_block((target / "AGENTS.md").read_text(encoding="utf-8")), card)
        guide = make_desk.card_block(GUIDE.read_text(encoding="utf-8"))
        g_first, g_rest = guide.split("\n", 2)[1], guide.split("\n", 2)[2]
        self.assertEqual(g_rest, rest, "使用说明.md 开头的功能卡要和 card.md 一致（第一行除外）")
        pattern = re.escape(first).replace(re.escape("{起止}"), r"\d{4}Q\d–\d{4}Q\d")
        pattern = pattern.replace(re.escape("{N}"), r"\d+").replace(re.escape("{M}"), r"\d+")
        self.assertRegex(g_first, f"^{pattern}$", "使用说明.md 功能卡第一行只填期次和期数")

    def test_guide_length(self):
        self.assertLessEqual(len(GUIDE.read_text(encoding="utf-8").splitlines()), 150)

    def test_no_local_paths_in_desk(self):
        for p in (ROOT / "desk").iterdir():
            if p.is_file() and p.suffix in (".md", ".tmpl", ".py"):
                text = p.read_text(encoding="utf-8")
                self.assertNotIn("/Users/", text, p.name)
                self.assertNotIn(str(ROOT), text, p.name)


class MakeDesk(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.target = self.tmp / "政策问答"

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_files_complete(self):
        code, out = run(str(self.target))
        self.assertEqual(code, 0, out)
        t = self.target
        for name in ("AGENTS.md", "使用说明.md", ".mcp.json", ".codex/config.toml"):
            self.assertTrue((t / name).is_file(), name)
        self.assertFalse((t / "CLAUDE.md").exists())          # Claude Code 读 AGENTS.md，不另生成 CLAUDE.md
        for rel in make_desk.SKILL_DIRS:
            self.assertTrue((t / rel).is_symlink(), rel)
            self.assertEqual((t / rel).readlink(), ROOT / ".agents/skills/policy-rag")    # 直接指向正本
            self.assertTrue((t / rel / "SKILL.md").is_file())
        self.assertTrue((t / "output/reports").is_dir())
        agents = (t / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn(make_desk.MARK, agents.splitlines()[0])
        self.assertIn(str(t / "output"), agents)
        self.assertNotIn("{{", agents)
        self.assertEqual((t / "使用说明.md").read_text(encoding="utf-8").split("\n", 1)[1],
                         GUIDE.read_text(encoding="utf-8"))

    def test_paths_from_repo_location(self):
        run(str(self.target))
        mcp = json.loads((self.target / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["policy"]
        codex = tomllib.loads((self.target / ".codex/config.toml").read_text(encoding="utf-8"))["mcp_servers"]["policy"]
        for srv in (mcp, codex):
            self.assertEqual(srv["command"], str(ROOT / ".venv/bin/python"))
            self.assertEqual(srv["args"], ["-m", "rag.mcp_server"])
            self.assertEqual(srv["env"]["PYTHONPATH"], str(ROOT))
            self.assertEqual(srv["env"]["POLICY_DB"], "policydb")
            self.assertEqual(srv["env"]["POLICY_OUTPUT"], str(self.target / "output"))

    def test_idempotent_and_keeps_reports(self):
        run(str(self.target))
        mine = self.target / "output/reports/我的报告.md"
        mine.write_text("自己写的", encoding="utf-8")
        (self.target / "output/docs").mkdir()
        (self.target / "output/docs/pbc_mpr_2026Q3.md").write_text("工具生成", encoding="utf-8")
        before = snapshot(self.target)
        code, out = run(str(self.target))
        self.assertEqual(code, 0, out)
        self.assertEqual(snapshot(self.target), before)
        self.assertNotIn("写入", out)
        self.assertNotIn("更新", out)

    def test_check(self):
        run(str(self.target))
        code, out = run(str(self.target), "--check")
        self.assertEqual(code, 0, out)
        self.assertIn("全部一致", out)
        before = snapshot(self.target)
        (self.target / ".claude/skills/policy-rag").unlink()
        cfg = self.target / ".codex/config.toml"
        cfg.write_text(cfg.read_text(encoding="utf-8").replace('"policydb"', '"policydb_test5"'), encoding="utf-8")
        code, out = run(str(self.target), "--check")
        self.assertEqual(code, 1, out)
        self.assertIn(".claude/skills/policy-rag：缺少链接", out)
        self.assertIn(".codex/config.toml：服务配置", out)
        self.assertNotIn("全部一致", out)
        after = snapshot(self.target)                         # --check 不写文件
        self.assertNotIn(".claude/skills/policy-rag", after)
        self.assertNotEqual(after, before)
        self.assertEqual(run(str(self.target))[0], 0)          # 重新生成后恢复一致
        self.assertEqual(run(str(self.target), "--check")[0], 0)

    def test_old_links_updated(self):
        """早先生成的使用目录，.claude 链接指向仓库的 .claude/skills/policy-rag；重新运行时改成直接指向正本。"""
        run(str(self.target))
        link = self.target / ".claude/skills/policy-rag"
        link.unlink()
        link.symlink_to(ROOT / ".claude/skills/policy-rag", target_is_directory=True)
        code, out = run(str(self.target), "--check")
        self.assertEqual(code, 1, out)
        code, out = run(str(self.target))
        self.assertEqual(code, 0, out)
        self.assertIn("更新  .claude/skills/policy-rag", out)
        self.assertEqual(link.readlink(), ROOT / ".agents/skills/policy-rag")
        self.assertEqual(run(str(self.target), "--check")[0], 0)

    def test_check_card_drift(self):
        run(str(self.target))
        agents = self.target / "AGENTS.md"
        agents.write_text(agents.read_text(encoding="utf-8").replace("可以这样问", "可以问"), encoding="utf-8")
        code, out = run(str(self.target), "--check")
        self.assertEqual(code, 1)
        self.assertIn("AGENTS.md：和仓库的模板或功能卡不一致", out)

    def test_does_not_overwrite_foreign_files(self):
        self.target.mkdir()
        (self.target / "AGENTS.md").write_text("用户自己的说明", encoding="utf-8")
        (self.target / ".claude/skills/policy-rag").mkdir(parents=True)
        code, out = run(str(self.target))
        self.assertEqual(code, 1)
        self.assertEqual((self.target / "AGENTS.md").read_text(encoding="utf-8"), "用户自己的说明")
        self.assertFalse((self.target / ".claude/skills/policy-rag").is_symlink())
        self.assertTrue((self.target / ".mcp.json").is_file())  # 其余照常生成

    def test_refuses_repo_and_git_dirs(self):
        for bad in (ROOT, ROOT / "desk/out", ROOT.parent):
            with self.assertRaises(SystemExit):
                run(str(bad))
        (self.tmp / ".git").mkdir()
        with self.assertRaises(SystemExit):
            run(str(self.target))
        self.assertFalse(self.target.exists())


if __name__ == "__main__":
    unittest.main()
