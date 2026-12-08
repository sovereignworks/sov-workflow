# sov-workflow

Thin shared SovWorks durable workflow layer built on **DBOS Transact** + **PostgreSQL 17**.

## Isolation Model
All SovWorks services share PostgreSQL 17 database `sov_workflows`, with strictly isolated per-service schemas and least-privilege roles:
- `wf_control` (`sov_wf_control`) — `sov-control` Chungus & Stage 8 sprint-review workflows
- `wf_qa` (`sov_wf_qa`) — `sov_workflow.qa_runner` autonomous per-story sprint workflows (`author → ci → review → ship → oracle → verify`)
- `wf_council` (`sov_wf_council`) — `sov_workflow.council` multi-model fan-out & synthesis workflows
- `sov_wf_reader` (read-only `USAGE` + `SELECT` across all `wf_*` schemas) — powers the read-only HTML5 Gallery inspector (`/workflows`).

## Security Invariant
Never pass raw bearer tokens, passwords, or DSNs as `@DBOS.workflow()` or `@DBOS.step()` arguments. Pass only safe identifiers and file paths; resolve secrets inside process-local runtime helpers. All DBOS serialization uses `DBOSPortableJSONSerializer` (no pickle).
