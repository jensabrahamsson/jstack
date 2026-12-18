# Architecture decisions (fictional example)

- D1: One table parser. All table parsing goes through
  `src/table_parser.py`; no module may define its own `parse_table` or
  `split_cells`. A second parser is a defect against AC3.
- D2: Fenced code blocks are passed through untouched.
