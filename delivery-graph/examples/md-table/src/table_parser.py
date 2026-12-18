"""Existing Markdown table parser (reused by the formatter).

The architecture rule for this fictional project is to reuse this parser
instead of introducing a second one.
"""


def split_cells(line):
    """Split one table row into its cell strings (outer pipes removed)."""
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|") and not text.endswith("\\|"):
        text = text[:-1]
    return [cell.strip() for cell in text.split("|")]


def is_separator_row(line):
    cells = split_cells(line)
    return bool(cells) and all(cell and set(cell) <= set("-: ") for cell in cells)
