# Fictional Markdown table formatter — demo plan

Requirements: preserve fenced code blocks (AC1), idempotent output (AC2),
reuse the existing parser in `src/table_parser.py` (AC3), document the
command (AC4). Spaces inside table cells must not change unless Q1 is
answered otherwise.

```jstack-graph
{
  "version": 1,
  "integration_branch": "main",
  "delivery_branch": "main",
  "questions": [
    {"id": "Q1", "answered": false, "required": true, "task": "T2",
     "text": "May the formatter change spaces inside table cells, or only the column separators?",
     "recommendation": "Change only the column separators; preserve cell contents exactly."}
  ],
  "tasks": [
    {"id": "T1", "title": "Plan the formatter", "traces_to": ["R1"],
     "acceptance_criteria": ["AC3"], "blocked_by": [],
     "scope": ["docs/"], "status": "ready", "authorized_scope": "planning"},
    {"id": "T2", "title": "Add table formatting", "traces_to": ["R1"],
     "acceptance_criteria": ["AC1", "AC2", "AC3"], "blocked_by": ["Q1"],
     "scope": ["src/"], "status": "blocked"},
    {"id": "T3", "title": "Document the command", "traces_to": ["R2"],
     "acceptance_criteria": ["AC4"], "blocked_by": [],
     "scope": ["docs/"], "status": "ready"}
  ]
}
```
