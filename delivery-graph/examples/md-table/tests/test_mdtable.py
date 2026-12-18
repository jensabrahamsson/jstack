import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from mdtable import format_document  # noqa: E402


class TestMdTable(unittest.TestCase):
    def test_preserves_fenced_code_block(self):
        doc = "| a | b |\n|---|---|\n| 1 | 2 |\n\n```\n| x|y |\n```\n"
        out = format_document(doc)
        self.assertIn("```\n| x|y |\n```", out)

    def test_idempotent(self):
        doc = "| a | bb |\n|---|---|\n| 1 | 22    |\n"
        once = format_document(doc)
        self.assertEqual(format_document(once), once)

    def test_preserves_cell_spaces(self):
        doc = "| a b | c |\n|---|---|\n| x  y | z |\n"
        out = format_document(doc)
        self.assertIn("x  y", out)


if __name__ == "__main__":
    unittest.main()
