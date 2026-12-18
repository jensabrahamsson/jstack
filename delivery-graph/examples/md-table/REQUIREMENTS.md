# Requirements: Markdown table formatter (fictional example)

- R1: `mdtable` formats the column separators of Markdown tables.
  - AC1: Contents of fenced code blocks are preserved exactly.
  - AC2: Formatting a formatted document again gives identical output.
  - AC3: The formatter reuses the existing parser in `src/table_parser.py`
    (see `docs/architecture.md`).
- R2: The command is documented.
  - AC4: `docs/usage.md` explains how to run the formatter.
