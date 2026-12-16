# HQ Operations (`hq_ops`) Opt-In Callable Role (`ops_triage.v1`)

- **Display name:** `HQ Operations`
- **Canonical `role_id`:** `hq_ops` (host-independent; `legacy_role_ids: ["hq_aule"]` preserved for historical evidence & CLI alias compatibility)
- **Verified synthetic pack fixtures (`hq_ops.pack.v1`, aligned with HQ #116 `c395a29c`):**
  - `hq_ops_triage_m1.json`: `memory_id="m1"`, `revision=1`, `scheduler_owner="HQ"`, `evidence_refs=["synthetic:decision-0001"]`, SHA-256 `feaee3f89949e7ce959400827896ff252d55f6e4a2271b5d7088aedbf9c5b9bf`
  - `hq_ops_triage_m2.json`: `memory_id="m2"`, `revision=1`, `scheduler_owner="Neon"`, `evidence_refs=["synthetic:decision-0002"]`, SHA-256 `04d2312beb44970c3c36ae621ccfcd22269e800173ad38820a41597a8aa1a81e`
- **Authoritative workflow progression:** DBOS owns steps, deadline, deterministic classification/owner verification, and terminal result. Even if model prose disagrees, deterministic `state` and `next_owner` from approved memory stand unchanged (`no_autonomous_actions: true`).

## Callable Example (No TTY, Detached Exit + Cold Fresh-Process Retrieval)
```bash
# 1. Opt-in Control server (no interactive CLI required; DBOS owns background workflow)
python3 -m sov_control serve \
  --hq-ops-pack-file docs/hq_ops_fixtures/hq_ops_triage_m1.json \
  --specialist-agent-token-file /path/to/local_only_agent_token \
  --tokens-file /path/to/control_tokens.json \
  --dbos-dsn-file /path/to/dbos.dsn

# 2. Detached non-blocking submit (returns durable workflow_id before client exits)
python3 -m sov_control hq-ops-invoke \
  --url http://127.0.0.1:18785 \
  --token-file /path/to/hq_ops_caller_token \
  --request-id req-001 \
  --job-id sched-42 \
  --owner worker-alpha \
  --heartbeat-age-s 15 \
  --progress-age-s 420 \
  --no-wait

# 3. Cold retrieval from a fresh process
python3 -m sov_control hq-ops-result \
  --url http://127.0.0.1:18785 \
  --token-file /path/to/hq_ops_caller_token \
  --workflow-id specialist:hq_caller:hq_ops:req-001
```
