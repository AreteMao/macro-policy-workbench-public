"""Tests for the read-only rewrite handoff and its batch files."""

import dataclasses
import json
import unittest
from collections import Counter
from contextlib import nullcontext, redirect_stdout
from datetime import date
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from psycopg import OperationalError

from analysis import rewrite_hints
from analysis import rewrite_todo as todo


COMPARISON = todo.Comparison(1387, "2026Q3", "2026Q2", 1, 2)
RUN = "gpt6_20261122"
STEM = f"{COMPARISON.stem}__1_1"


class Export(unittest.TestCase):
    def test_requested_scope_includes_2011q1_with_2010q4_base(self):
        conn = Mock()
        conn.execute.return_value.fetchall.return_value = [(18, "2011Q1", "2010Q4", 12, 11)]
        self.assertEqual(todo.comparisons(conn), [todo.Comparison(18, "2011Q1", "2010Q4", 12, 11)])
        self.assertEqual(conn.execute.call_args.args[1], ("pbc_mpr", "align_v6", "prev",
                                                         date(2011, 1, 1), date(2026, 7, 1)))

    def test_components_include_data_and_identical_rows(self):
        old_text = "坚持做好债券管理工作。"
        new_text = "继续做好债券管理工作。"
        sentences = {
            90: todo.Sentence(1, 9, "旧节", old_text),
            89: todo.Sentence(2, 9, "旧节", "一是规范信息披露。"),
            91: todo.Sentence(3, 9, "旧节", "旧段删除句。"),
            20: todo.Sentence(1, 2, "内容摘要 > 小节", new_text),
            21: todo.Sentence(2, 2, "内容摘要 > 小节", "一是规范信息披露。"),
            22: todo.Sentence(3, 2, "内容摘要 > 小节", "新段新增甲。"),
            23: todo.Sentence(4, 2, "内容摘要 > 小节", "新段新增乙。"),
            24: todo.Sentence(5, 2, "内容摘要 > 小节", "新段新增丙。"),
            25: todo.Sentence(6, 2, "内容摘要 > 小节", "新段新增丁。"),
            92: todo.Sentence(4, 8, "旧节", "甲乙丙丁戊。"),
            26: todo.Sentence(7, 3, "第一部分", "庚辛壬癸子。"),
            93: todo.Sentence(5, 8, "旧节", "保持稳定。"),
            27: todo.Sentence(8, 3, "第一部分", "保持稳定。"),
        }
        changes = [
            ("paired", 93, 27, "identical", None, None),
            ("paired", 92, 26, None, None, 0.70),
            ("paired", 90, 20, None, "merge", 0.84),
            ("paired", 89, 20, "data_update", "merge", 0.69),
            ("paired", 89, 21, "identical", "split", 0.88),
            ("added", None, 25, None, None, None),
            ("added", None, 24, None, None, None),
            ("added", None, 23, None, None, None),
            ("added", None, 22, None, None, None),
            ("deleted", 91, None, None, None, None),
        ]
        hint = {"rule": "force", "hint": "测试提示"}
        hints = {(90, 20): {"hints": [hint]}, (92, 26): {"hints": []}}
        records = todo.build_records(1387, changes, sentences, hints)
        self.assertEqual([item["group"] for item in records], ["89+90>20+21", "92>26"])
        first, second = records
        self.assertEqual(first["part"], "内容摘要")
        self.assertEqual(first["section"], "内容摘要 > 小节")
        self.assertEqual(first["old_text"], f"〔90〕{old_text}〔89〕一是规范信息披露。")
        self.assertEqual(first["new_text"], f"〔20〕{new_text}〔21〕一是规范信息披露。")
        self.assertIn("[-坚持-]{+继续+}", first["diff"])
        self.assertEqual(first["hints"], [hint])
        self.assertTrue(first["doubt"])
        self.assertFalse(second["doubt"])
        self.assertIsNone(second["diff"])
        self.assertEqual(first["context"], {"added": ["〔22〕新段新增甲。", "〔23〕新段新增乙。", "〔24〕新段新增丙。"],
                                            "deleted": ["〔91〕旧段删除句。"]})

    def test_export_is_byte_identical(self):
        conn = Mock()
        conn.transaction.return_value = nullcontext()
        items = [{"group": "90>20", "comparison_id": 1387, "part": "内容摘要", "rows": [{"content": None}]}]
        with TemporaryDirectory() as scratch, patch.object(todo, "connect", return_value=nullcontext(conn)), \
                patch.object(todo, "comparisons", return_value=[COMPARISON]), \
                patch.object(todo, "comparison_records", return_value=items):
            parent = Path(scratch)
            a, b = todo.export(parent / "a"), todo.export(parent / "b")
            self.assertEqual(a, b)
            self.assertEqual(a[0]["parts"], {"内容摘要": 1})
            self.assertEqual(a[0]["groups"], 1)
            self.assertEqual(a[0]["rows"], 1)
            for name in (f"{COMPARISON.stem}.jsonl", "manifest.json"):
                self.assertEqual((parent / "a" / name).read_bytes(), (parent / "b" / name).read_bytes())
            self.assertTrue(all(call.args[0].endswith("READ ONLY") for call in conn.execute.call_args_list))

    def test_pilot_group_count_and_ids_against_live_hints(self):
        try:
            conn = todo.connect()
        except OperationalError as exc:
            self.skipTest(f"无法连接本机只读库：{str(exc).splitlines()[0]}")
        with conn:
            comparisons = todo.comparisons(conn)
            self.assertEqual(len(comparisons), 63)
            live = comparisons[0]                    # 对比重算后编号会变（规则指纹变了），只核对期次和版本
            self.assertEqual(dataclasses.replace(live, comparison_id=COMPARISON.comparison_id), COMPARISON)
            self.assertEqual((comparisons[-1].period, comparisons[-1].base_period), ("2011Q1", "2010Q4"))
            records = todo.comparison_records(conn, live)
            hints = rewrite_hints.comparison_hints(conn, live.comparison_id)
        expected_ids = {item["group"] or f"{old}>{new}" for (old, new), item in hints.items()}
        self.assertEqual(len(expected_ids), 192)
        self.assertEqual(len(hints), 212)
        self.assertEqual({row["group"] for row in records}, expected_ids)
        counts = Counter(row["content"] for group in records for row in group["rows"])
        self.assertEqual(counts[None], 212)
        self.assertEqual(counts.total(), 215)


class Batches(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.directory = self.root / "todo"
        self.path = self.root / RUN / "labels" / f"{STEM}.jsonl"
        self.records = [{"group": group, "comparison_id": 1387, "part": part, "section": part,
                         "old_text": "上期。", "new_text": "本期。"}
                        for group, part in [("91>20", "摘要"), ("92>21", "摘要"), ("93>22", "第一部分")]]
        todo.write_text(self.directory / f"{COMPARISON.stem}.jsonl", "".join(map(todo.json_line, self.records)))
        self.head = {"annotator": "gpt-6", "series": "pbc_mpr", "period": "2026Q3", "base_period": "2026Q2",
                     "against": "prev", "comparison_id": 1387, "aligner": "align_v6", "run": RUN,
                     "guide": todo.guide_fingerprint(), "batch": "2026Q3__1_1", "created": "2026-11-22T23:10:00+00:00"}
        self.first = {"group": "91>20", "sentence_type": "政策表述", "label": "substantive", "where": ["工具措施"],
                      "direction": "看不出", "flip": None, "basis": "调整政策工具", "confidence": "high"}
        self.second = dict(self.first, group="92>21", label="rewording", where=[], direction=None)

    def write(self, header, *labels):
        todo.write_text(self.path, "".join(todo.json_line(row) if isinstance(row, dict) else row + "\n"
                                           for row in (header, *labels)))
        return todo.validate(self.path, self.directory)

    def test_batches_preserve_part_and_input_order(self):
        items = [dict(group=str(i), part="摘要") for i in range(51)] + self.records[2:]
        batches = todo.batch_records(items)
        self.assertEqual(list(batches), [(1, 1), (1, 2), (2, 1)])
        self.assertEqual(list(map(len, batches.values())), [50, 1, 1])
        self.assertEqual(batches[1, 2][0]["group"], "50")

    def test_resume_skips_only_completed_valid_batches(self):
        self.assertEqual([x["status"] for x in todo.list_batches(self.root, RUN)], ["pending", "pending"])
        self.assertFalse(self.write(self.head, self.first, self.second).errors)
        self.assertEqual([x["status"] for x in todo.list_batches(self.root, RUN)], ["done", "pending"])
        todo.write_text(self.path, "{}\n")
        self.assertEqual([x["status"] for x in todo.list_batches(self.root, RUN)], ["invalid", "pending"])

    def test_run_scope_includes_boundary_for_queue_and_reports(self):
        older = [("2021Q4", "2021Q3"), ("2021Q3", "2021Q2")]
        for newest, oldest in older:
            todo.write_text(self.directory / f"pbc_mpr_{newest}_vs_{oldest}.jsonl",
                            todo.json_line(dict(self.records[0], group=f"1>{newest[-1]}")))
        periods = [("2026Q3", "2026Q2"), *older]
        entries = [dict(period=new, base_period=old, groups=3 if new == "2026Q3" else 1, rows=3)
                   for new, old in periods]
        todo.write_text(self.directory / "manifest.json", json.dumps(entries))
        todo.write_text(self.root / RUN / "scope.json", '{"through":"2021Q4"}\n')
        self.assertEqual([item["period"] for item in todo.run_manifest(self.root, RUN)], ["2026Q3", "2021Q4"])
        self.assertEqual(len(todo.list_batches(self.root, RUN, "2021Q4")), 1)
        self.assertEqual(todo.list_batches(self.root, RUN, "2021Q3"), [])
        report = todo.report_history(self.root, RUN).read_text(encoding="utf-8")
        self.assertIn("| 2021Q4 | 2021Q3 |", report)
        self.assertNotIn("| 2021Q3 | 2021Q2 |", report)

    def test_runner_retries_validates_and_resumes(self):
        third = dict(self.second, group="93>22")
        judge = Mock(side_effect=[[], [self.first, self.second], [third]])
        with redirect_stdout(StringIO()):
            self.assertEqual(todo.run_pending(self.root, RUN, "gpt-6", "2026Q3", 2, judge), 0)
            self.assertEqual(todo.run_pending(self.root, RUN, "gpt-6", "2026Q3", 2, judge), 0)
        self.assertEqual(judge.call_count, 3)
        self.assertEqual([x["status"] for x in todo.list_batches(self.root, RUN)], ["done", "done"])
        self.assertFalse((self.root / RUN / "failed.txt").exists())

    def test_runner_records_a_twice_failed_batch_and_continues(self):
        judge = Mock(side_effect=[[], [], [dict(self.second, group="93>22")]])
        with redirect_stdout(StringIO()):
            self.assertEqual(todo.run_pending(self.root, RUN, "gpt-6", "2026Q3", 2, judge), 1)
        failed = (self.root / RUN / "failed.txt").read_text(encoding="utf-8")
        self.assertTrue(failed.startswith(f"{STEM}\t"))
        self.assertFalse(self.path.exists())
        self.assertEqual([x["status"] for x in todo.list_batches(self.root, RUN)], ["pending", "done"])

    def test_runner_stops_if_it_cannot_start_a_session(self):
        judge = Mock(side_effect=todo.WorkerUnavailable("session unavailable"))
        with redirect_stdout(StringIO()), self.assertRaises(todo.WorkerUnavailable):
            todo.run_pending(self.root, RUN, "gpt-6", "2026Q3", 2, judge)
        self.assertEqual(judge.call_count, 1)
        self.assertFalse((self.root / RUN / "failed.txt").exists())

    def test_model_session_receives_the_handbook_and_one_batch(self):
        def model(command, **kwargs):
            path = Path(command[command.index("--output-last-message") + 1])
            self.assertEqual(kwargs["input"].count("手册测试"), 1)
            self.assertIn(todo.json_line(self.records[0]), kwargs["input"])
            self.assertNotIn(todo.json_line(self.records[2]), kwargs["input"])
            todo.write_text(path, todo.json_line({"labels": [self.second, self.first]}))
            return Mock(returncode=0)

        with patch.object(todo.subprocess, "run", side_effect=model):
            self.assertEqual(todo.judge_records(["codex", "exec"], self.root / "schema.json", "手册测试",
                                                self.records[:2]), [self.first, self.second])

    def test_recheck_hides_prior_labels_and_persists_results(self):
        previous = {f"{num}>999": dict(self.first, group=f"{num}>999") for num in range(100)}
        pairs = [(label, {"group": group, "comparison_id": 1387}) for group, label in previous.items()]
        todo.write_text(self.directory / "manifest.json", '[{"period":"2026Q3","groups":100}]\n')

        def reprobe(records):
            self.assertEqual(len(records), 25)
            self.assertTrue(all(set(record) == {"group", "comparison_id"} for record in records))
            return [previous[record["group"]] for record in reversed(records)]

        with patch.object(todo, "run_labels", return_value=([{"status": "done"}], {"2026Q3": pairs})):
            judge = Mock(side_effect=reprobe)
            result = todo.recheck(self.root, RUN, 55, judge)
            self.assertEqual(todo.recheck(self.root, RUN, 55, judge), result)
        self.assertEqual(judge.call_count, 4)
        self.assertEqual(result, {"label": [100, 100], "where": [100, 100], "seed": 55})

    def test_bad_header_values_and_missing_fields(self):
        for field in todo.HEADER_KEYS:
            with self.subTest(missing=field):
                bad = dict(self.head)
                del bad[field]
                result = self.write(bad, self.first, self.second)
                self.assertIn((1, f"缺少 {field}"), result.errors)
            with self.subTest(invalid=field):
                result = self.write(dict(self.head, **{field: ""}), self.first, self.second)
                self.assertEqual(result.errors[0][0], 1)
                self.assertIn(field, result.errors[0][1])

    def test_bad_label_values_and_missing_fields(self):
        for field in todo.LABEL_KEYS:
            with self.subTest(missing=field):
                bad = dict(self.first)
                del bad[field]
                result = self.write(self.head, bad, self.second)
                self.assertIn(f"缺少 {field}", result.errors[0][1])

        for field, value in (("group", "92>99"), ("group", []), ("sentence_type", "其他"), ("label", {}),
                             ("where", []), ("where", ["其他"]), ("where", ["立场", "立场"]), ("where", "立场"),
                             ("direction", None), ("direction", "未知"), ("confidence", "medium"),
                             ("basis", " "), ("basis", "字" * 31), ("flip", "反转"), ("flip", "利率，高 → 高"),
                             ("flip", "利率，高 → 低")):
            with self.subTest(invalid=(field, value)):
                result = self.write(self.head, dict(self.first, **{field: value}), self.second)
                self.assertEqual(result.errors[0][0], 2)
                self.assertIn(field if value != "利率，高 → 低" else "方向反转", result.errors[0][1])

        result = self.write(self.head, self.first, dict(self.second, where=["目标"], direction="中性"))
        self.assertIn("where", result.errors[0][1])
        self.assertIn("direction", result.errors[0][1])
        flip = dict(self.first, where=["数据口径"], flip="存单利率，低 → 高")
        self.assertFalse(self.write(self.head, flip, self.second).errors)

    def test_only_erroneous_lines_and_missing_group_are_reported(self):
        result = self.write(self.head, self.first, self.first, "[invalid]", "[]")
        self.assertEqual((result.labeled, result.total), (1, 2))
        self.assertEqual([line for line, _ in result.errors], [3, 4, 5, 6])
        self.assertIn("92>21", result.errors[-1][1])

    def test_sample_reads_valid_batches_and_reports_quota_shortfalls(self):
        self.write(self.head, self.first, self.second)
        path, counts = todo.render_sample(self.root, RUN, "2026Q3", seed=1)
        self.assertEqual(sum(counts.values()), 2)
        sample = path.read_text(encoding="utf-8")
        self.assertIn("通过校验：1 / 2 批", sample)
        self.assertIn("抽取 1 / 计划 12 组", sample)
        self.assertIn("上期。", sample)
        self.assertIn("本期。", sample)


if __name__ == "__main__":
    unittest.main()
