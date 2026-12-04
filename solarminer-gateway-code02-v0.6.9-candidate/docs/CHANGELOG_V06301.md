# Gateway 0.6.301

- Parse scheduled Intelligence reports from the final assistant answer, validate evidence and required fields, and retain bounded original/correction responses for diagnosis.
- Permit one isolated formatting retry without tools; invalid or oversized output remains a failed report with its reason.
- Correct repository-relative proposal paths, enforce protected-file restrictions, and ensure the isolated proposal workspace cleanup covers early failures.
- Add regression tests for report parsing, bounded diagnostics, proposal path handling, and write restrictions.
