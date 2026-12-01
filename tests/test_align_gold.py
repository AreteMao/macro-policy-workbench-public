from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from eval.align_gold import resolve_gold


class ResolveGoldTests(unittest.TestCase):
    def resolve(self, sentences):
        entry = {
            "id": "p001", "new_period": "2025Q2", "base_period": "2025Q1",
            "new_sentence_id": 42, "old_sentence_id": 19,
            "new_text": "保持流动性充裕。", "old_text": "保持流动性合理充裕。",
            "new_section": "政策思路", "old_section": "政策思路",
        }
        cur = Mock()
        cur.fetchall.return_value = sentences
        with TemporaryDirectory() as folder:
            gold_file = Path(folder) / "gold.jsonl"
            gold_file.write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")
            with patch("eval.align_gold.GOLD", gold_file):
                gold, versions = resolve_gold(cur)
            self.assertEqual(json.loads(gold_file.read_text(encoding="utf-8")), entry)
        return gold[0], versions

    def test_reassigns_ids_using_period_text_and_section(self):
        row, versions = self.resolve([
            ("2025Q2", "保持流动性充裕。", "内容摘要", 42, 7),
            ("2025Q2", "保持流动性充裕。", "政策思路", 84, 7),
            ("2025Q1", "保持流动性合理充裕。", "政策思路", 28, 3),
        ])
        self.assertEqual((row["new_sentence_id"], row["old_sentence_id"]), (84, 28))
        self.assertEqual(versions, {84: 7, 28: 3})

    def test_does_not_reuse_colliding_legacy_id(self):
        with self.assertRaisesRegex(SystemExit, "p001 new 2025Q2"):
            self.resolve([
                ("2025Q2", "收紧流动性。", "政策思路", 42, 7),
                ("2025Q1", "保持流动性合理充裕。", "政策思路", 19, 3),
            ])
