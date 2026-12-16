# HQ-Aule Opt-In Callable Role (`ops_triage.v1`) — Fixture Schema & Callable Example

## Compatible JSON Export Schema
Host-pinned approved pack + persistent memory snapshot loaded fresh per job (`--hq-aule-pack-file`):

```json
{
  "role_id": "hq_aule",
  "skill_version": "ops_triage.v1",
  "instructions": "Triage a synthetic worker job snapshot read-only...",
  "memory_id": "hq_aule_scheduler_routing",
  "memory_revision": "m1",
  "scheduler_owner": "HQ",
  "evidence_refs": [
    {
      "ref_id": "mem-hq-aule-m1",
      "path": "memory/hq_aule_scheduler_routing_m1.json",
      "revision": "m1",
      "content": "..."
    }
  ]
}
```

- `hq_aule_ops_triage_m1.json` assigns scheduler incidents to `HQ`.
- `hq_aule_ops_triage_m2.json` supersedes `m1`, assigning scheduler incidents to `Neon`.
- Callers may pass ONLY `{request_id, job_id, owner, heartbeat_age_s, progress_age_s, stall_after_s, wait}` — any attempt to override `role_id`, `skill_version`, `instructions`, `memory_id`, `memory_revision`, `scheduler_owner`, `evidence_refs`, `alias`, or `tools` fails closed.

## Callable Example (No TTY, Detached Exit + Fresh-Process Retrieval)
```bash
# 1. Start opt-in Control server with approved pack + least-privilege agent token + DBOS DSN
python3 -m sov_control serve \
  --hq-aule-pack-file docs/hq_aule_fixtures/hq_aule_ops_triage_m1.json \
  --specialist-agent-token-file /path/to/agent_token \
  --tokens-file /path/to/control_tokens.json \
  --dbos-dsn-file /path/to/dbos.dsn

# 2. Detached non-blocking submit (caller exits immediately before broker finishes)
python3 -m sov_control hq-aule-invoke \
  --url http://127.0.0.1:18785 \
  --token-file /path/to/hq_caller_token \
  --request-id req-001 \
  --job-id sched-42 \
  --owner scheduler \
  --heartbeat-age-s 15 \
  --progress-age-s 420 \
  --no-wait

# 3. Fresh process retrieves immutable persisted result by workflow_id
python3 -m sov_control hq-aule-result \
  --url http://127.0.0.1:18785 \
  --token-file /path/to/hq_caller_token \
  --workflow-id specialist:hq_caller:hq_aule:req-001
```
