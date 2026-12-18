"""Fictional Markdown table formatter used as the quality-checks demo.

Formats table column separators outside fenced code blocks. Contents of
fenced code blocks are preserved verbatim, cell contents (including
inner spaces) are not changed, and formatting is idempotent.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from table_parser import is_separator_row, split_cells  # noqa: E402


def _format_block(rows):
    parsed = [split_cells(row) for row in rows]
    widths = [0] * max((len(r) for r in parsed), default=0)
    for row in parsed:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    out = []
    for row in parsed:
        cells = [cell.ljust(widths[i]) for i, cell in enumerate(row)]
        out.append("| " + " | ".join(cells) + " |")
    return out


def format_document(text, preserve_cell_spaces=True):
    """Format Markdown tables; fenced blocks and cell contents unchanged."""
    lines = text.splitlines()
    out = []
    block = []
    in_fence = False

    def flush():
        if block:
            out.extend(_format_block(block))
            block.clear()

    for line in lines:
        stripped = line.lstrip()
        if stripped.startswith("```"):
            flush()
            in_fence = not in_fence
            out.append(line)
            continue
        if in_fence or "|" not in line:
            flush()
            out.append(line)
            continue
        if is_separator_row(line) and block:
            flush()
            out.append(line)
            continue
        block.append(line)
    flush()
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


if __name__ == "__main__":
    sys.stdout.write(format_document(sys.stdin.read()))
