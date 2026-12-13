"""Read-only cross-service DBOS workflow inspector & HTML5 Gallery renderer."""
from __future__ import annotations

import html
import re
from datetime import UTC, datetime
from typing import Any

from dbos import DBOSClient, DBOSPortableJSONSerializer

from .runtime import DEFAULT_WORKFLOW_SCHEMAS, scrub_dsn, validate_schema_name

_WF_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

_GALLERY_CSS = """
body{font-family:Inter,system-ui,sans-serif;background:#0f1117;color:#e8ecf5;margin:0;padding:28px;line-height:1.5}
.wrap{max-width:1120px;margin:0 auto}
.top{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:12px;margin-bottom:18px}
.card{background:#171b24;border:1px solid #2c3447;border-radius:12px;padding:18px;margin-bottom:16px}
.row{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.pill{display:inline-flex;align-items:center;padding:3px 10px;border-radius:999px;font-size:12px;font-weight:600;border:1px solid #3c4863;background:#1f2533;color:#c7d2fe}
.pill.ok{color:#34d399;border-color:rgba(52,211,153,.35);background:rgba(52,211,153,.1)}
.pill.warn{color:#fbbf24;border-color:rgba(251,191,36,.35);background:rgba(251,191,36,.1)}
.pill.bad{color:#f87171;border-color:rgba(248,113,113,.35);background:rgba(248,113,113,.1)}
.btn{background:#24304a;color:#e8ecf5;text-decoration:none;padding:7px 12px;border-radius:8px;font-size:13px;font-weight:600;border:1px solid #33415c}
.btn.active{background:#7aa2ff;color:#0c1020;border-color:#7aa2ff}
.muted{color:#98a2b8;font-size:13px}
table{width:100%;border-collapse:collapse;background:#171b24;border:1px solid #2c3447;border-radius:10px;overflow:hidden;font-size:13px}
th,td{padding:10px 12px;border-bottom:1px solid #2c3447;text-align:left;vertical-align:top}
th{background:#1f2533;color:#98a2b8;font-size:11px;text-transform:uppercase;letter-spacing:.06em}
tr:last-child td{border-bottom:none}
a{color:#7aa2ff;text-decoration:none}a:hover{text-decoration:underline}
code,pre{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px}
pre{background:#0c0f14;border:1px solid #2c3447;border-radius:8px;padding:12px;overflow-x:auto;white-space:pre-wrap;margin:8px 0 0}
"""


def _fmt_epoch_ms(ms: int | None) -> str:
    if ms is None:
        return "-"
    try:
        dt = datetime.fromtimestamp(float(ms) / 1000.0, tz=UTC)
        return dt.strftime("%Y-%m-%d %H:%M:%S UTC")
    except (ValueError, OSError, OverflowError):
        return "-"


def _status_tone(status: str) -> str:
    st = status.upper()
    if st == "SUCCESS":
        return "ok"
    if st in ("PENDING", "ENQUEUED", "DELAYED"):
        return "warn"
    if st in ("ERROR", "CANCELLED", "MAX_RECOVERY_ATTEMPTS_EXCEEDED"):
        return "bad"
    return ""


def _status_to_dict(schema: str, wf: Any) -> dict[str, Any]:
    created_ms = getattr(wf, "created_at", None)
    updated_ms = getattr(wf, "updated_at", None)
    completed_ms = getattr(wf, "completed_at", None)
    dur_ms = (completed_ms - created_ms) if (created_ms is not None and completed_ms is not None) else None
    err_obj = getattr(wf, "error", None)
    return {
        "schema": schema,
        "workflow_id": str(getattr(wf, "workflow_id", "")),
        "name": str(getattr(wf, "name", "")),
        "status": str(getattr(wf, "status", "UNKNOWN")),
        "queue_name": getattr(wf, "queue_name", None) or "",
        "partition_key": getattr(wf, "queue_partition_key", None) or "",
        "app_version": getattr(wf, "app_version", None) or "",
        "recovery_attempts": int(getattr(wf, "recovery_attempts", 0) or 0),
        "created_at_ms": created_ms or 0,
        "created_at": _fmt_epoch_ms(created_ms),
        "updated_at": _fmt_epoch_ms(updated_ms),
        "completed_at": _fmt_epoch_ms(completed_ms),
        "duration_ms": dur_ms,
        "error": scrub_dsn(str(err_obj))[:400] if err_obj else "",
    }


def _step_to_dict(step: Any) -> dict[str, Any]:
    started = step.get("started_at_epoch_ms") if isinstance(step, dict) else getattr(step, "started_at_epoch_ms", None)
    completed = step.get("completed_at_epoch_ms") if isinstance(step, dict) else getattr(step, "completed_at_epoch_ms", None)
    dur_ms = (completed - started) if (started is not None and completed is not None) else None
    err_obj = step.get("error") if isinstance(step, dict) else getattr(step, "error", None)
    return {
        "function_id": step.get("function_id") if isinstance(step, dict) else getattr(step, "function_id", 0),
        "function_name": str(step.get("function_name") if isinstance(step, dict) else getattr(step, "function_name", "")),
        "started_at": _fmt_epoch_ms(started),
        "completed_at": _fmt_epoch_ms(completed),
        "duration_ms": dur_ms,
        "child_workflow_id": str((step.get("child_workflow_id") if isinstance(step, dict) else getattr(step, "child_workflow_id", "")) or ""),
        "status": "ERROR" if err_obj else "SUCCESS",
        "error": scrub_dsn(str(err_obj))[:400] if err_obj else "",
    }


class WorkflowInspector:
    """Read-only observer querying DBOS workflows and step timelines across isolated PG17 schemas."""

    def __init__(self, reader_dsn: str, schemas: tuple[str, ...] = DEFAULT_WORKFLOW_SCHEMAS) -> None:
        self._dsn = reader_dsn.strip()
        if not self._dsn:
            raise ValueError("workflow_reader_dsn_required")
        self._base_schemas = tuple(validate_schema_name(s) for s in schemas)
        self.schemas = self._base_schemas
        self._clients: dict[str, DBOSClient] = {}

    def _discover_schemas(self) -> tuple[str, ...]:
        if "wf_qa" not in self._base_schemas or not self._dsn.startswith(("postgres://", "postgresql://")):
            return self._base_schemas
        found = list(self._base_schemas)
        try:
            import psycopg

            with psycopg.connect(self._dsn, connect_timeout=3) as conn:
                rows = conn.execute("SELECT schema_name FROM information_schema.schemata WHERE schema_name LIKE 'wf_qa_%' ORDER BY schema_name").fetchall()
        except Exception:  # noqa: BLE001
            return self._base_schemas
        for (name,) in rows:
            if (cand := str(name)) not in found and cand.isascii():
                try:
                    found.append(validate_schema_name(cand))
                except ValueError:
                    continue
        self.schemas = tuple(found)
        return self.schemas

    def _client_for(self, schema: str) -> DBOSClient:
        s = validate_schema_name(schema)
        if s not in self.schemas and s not in self._discover_schemas():
            raise ValueError(f"unknown_workflow_schema:{s}")
        cli = self._clients.get(s)
        if cli is None:
            cli = DBOSClient(
                system_database_url=self._dsn,
                dbos_system_schema=s,
                serializer=DBOSPortableJSONSerializer(),
            )
            self._clients[s] = cli
        return cli

    def list_all_workflows(self, *, limit_per_schema: int = 25, schema_filter: str = "") -> dict[str, Any]:
        active = self._discover_schemas()
        target_schemas = (validate_schema_name(schema_filter),) if schema_filter else active
        schema_info: list[dict[str, Any]] = []
        rows: list[dict[str, Any]] = []
        counts: dict[str, int] = {"total": 0, "active": 0, "succeeded": 0, "failed": 0}
        for s in target_schemas:
            if s not in active:
                continue
            try:
                wfs = self._client_for(s).list_workflows(limit=limit_per_schema, sort_desc=True, load_input=False, load_output=False)
                schema_info.append({"schema": s, "initialized": True, "count": len(wfs), "error": ""})
                for wf in wfs:
                    rec = _status_to_dict(s, wf)
                    rows.append(rec)
                    counts["total"] += 1
                    st = rec["status"].upper()
                    if st == "SUCCESS":
                        counts["succeeded"] += 1
                    elif st in ("PENDING", "ENQUEUED", "DELAYED"):
                        counts["active"] += 1
                    elif st in ("ERROR", "CANCELLED", "MAX_RECOVERY_ATTEMPTS_EXCEEDED"):
                        counts["failed"] += 1
            except Exception as exc:  # noqa: BLE001
                schema_info.append({"schema": s, "initialized": False, "count": 0, "error": scrub_dsn(str(exc))[:160]})
        rows.sort(key=lambda r: int(r.get("created_at_ms") or 0), reverse=True)
        return {"schemas": schema_info, "workflows": rows, "counts": counts, "active_filter": schema_filter}

    def get_workflow_detail(self, schema: str, workflow_id: str) -> dict[str, Any] | None:
        s = validate_schema_name(schema)
        if (s not in self.schemas and s not in self._discover_schemas()) or not _WF_ID_RE.match(workflow_id):
            return None
        cli = self._client_for(s)
        wfs = cli.list_workflows(workflow_ids=[workflow_id], load_input=False, load_output=False)
        if not wfs:
            return None
        rec = _status_to_dict(s, wfs[0])
        steps = [_step_to_dict(st) for st in cli.list_workflow_steps(workflow_id, load_output=False)]
        return {**rec, "steps": steps}

    def render_index_html(self, *, limit_per_schema: int = 25, schema_filter: str = "", gallery_base_url: str = "") -> str:
        snap = self.list_all_workflows(limit_per_schema=limit_per_schema, schema_filter=schema_filter)
        return render_workflows_index_html(snap, gallery_base_url=gallery_base_url)

    def render_detail_html(self, schema: str, workflow_id: str, *, gallery_base_url: str = "") -> str | None:
        detail = self.get_workflow_detail(schema, workflow_id)
        if detail is None:
            return None
        return render_workflow_detail_html(detail, gallery_base_url=gallery_base_url)

    def close(self) -> None:
        for cli in self._clients.values():
            try:
                cli.destroy()
            except Exception:  # noqa: BLE001
                continue
        self._clients.clear()


def render_workflows_index_html(snapshot: dict[str, Any], *, gallery_base_url: str = "") -> str:
    """Render the read-only HTML5 Workflows dashboard for the SovWorks Gallery."""
    base = gallery_base_url.rstrip("/")
    counts = snapshot.get("counts") or {}
    active_filter = str(snapshot.get("active_filter") or "")
    filter_btns = [f'<a class="btn{" active" if not active_filter else ""}" href="{base}/workflows">All Schemas</a>']
    for sinfo in snapshot.get("schemas") or []:
        sname = str(sinfo["schema"])
        label = f"{sname} ({sinfo['count']})" if sinfo.get("initialized") else f"{sname} (ready)"
        cls = " active" if active_filter == sname else ""
        filter_btns.append(f'<a class="btn{cls}" href="{base}/workflows?schema={html.escape(sname)}">{html.escape(label)}</a>')

    wrows: list[str] = []
    for wf in snapshot.get("workflows") or []:
        wid = str(wf["workflow_id"])
        sname = str(wf["schema"])
        tone = _status_tone(str(wf["status"]))
        href = f"{base}/workflows/{html.escape(sname)}/{html.escape(wid)}"
        dur = f"{wf['duration_ms']} ms" if wf.get("duration_ms") is not None else "running"
        wrows.append(
            f"<tr><td><span class='pill'>{html.escape(sname)}</span></td>"
            f"<td><a href='{href}'><code>{html.escape(wid)}</code></a><div class='muted'>{html.escape(str(wf['name']))}</div></td>"
            f"<td><span class='pill {tone}'>{html.escape(str(wf['status']))}</span></td>"
            f"<td><code>{html.escape(str(wf.get('partition_key') or '-'))}</code></td>"
            f"<td>{html.escape(str(wf.get('created_at') or '-'))}<div class='muted'>{html.escape(dur)} · recoveries: {int(wf.get('recovery_attempts') or 0)}</div></td></tr>"
        )
    table_body = "".join(wrows) or "<tr><td colspan='5' class='muted'>No durable workflows recorded yet.</td></tr>"
    return (
        f"<!doctype html><html><head><meta charset='utf-8'><title>SovWorks Durable Workflows</title><style>{_GALLERY_CSS}</style></head>"
        f"<body><div class='wrap'><div class='top'><div><h1>SovWorks Durable Workflows (DBOS · PG17)</h1>"
        f"<p class='muted'>Read-only cross-service view over isolated PostgreSQL 17 schemas (<code>sov_wf_reader</code>).</p></div>"
        f"<a class='btn' href='{base}/'>← Back to Gallery</a></div>"
        f"<div class='card'><div class='row'>"
        f"<span class='pill'>Total: {int(counts.get('total', 0))}</span>"
        f"<span class='pill warn'>Active/Queued: {int(counts.get('active', 0))}</span>"
        f"<span class='pill ok'>Succeeded: {int(counts.get('succeeded', 0))}</span>"
        f"<span class='pill bad'>Failed: {int(counts.get('failed', 0))}</span>"
        f"</div><div class='row' style='margin-top:12px'>{''.join(filter_btns)}</div></div>"
        f"<table><thead><tr><th>Schema</th><th>Workflow</th><th>Status</th><th>Partition</th><th>Timing</th></tr></thead>"
        f"<tbody>{table_body}</tbody></table></div></body></html>"
    )


def render_workflow_detail_html(detail: dict[str, Any], *, gallery_base_url: str = "") -> str:
    """Render a single durable workflow's step-by-step checkpoint timeline (metadata-only, no raw payload exposure)."""
    base = gallery_base_url.rstrip("/")
    tone = _status_tone(str(detail.get("status") or ""))
    srows: list[str] = []
    for st in detail.get("steps") or []:
        stone = _status_tone(str(st.get("status") or ""))
        dur = f"{st['duration_ms']} ms" if st.get("duration_ms") is not None else "-"
        err_block = f"<pre>{html.escape(str(st['error']))}</pre>" if st.get("error") else ""
        child_note = f"<div class='muted'>child: <code>{html.escape(str(st['child_workflow_id']))}</code></div>" if st.get("child_workflow_id") else ""
        srows.append(
            f"<tr><td><code>#{st['function_id']}</code></td>"
            f"<td><strong>{html.escape(str(st['function_name']))}</strong>{child_note}{err_block}</td>"
            f"<td><span class='pill {stone}'>{html.escape(str(st['status']))}</span></td>"
            f"<td>{html.escape(dur)}<div class='muted'>{html.escape(str(st['started_at']))}</div></td></tr>"
        )
    steps_html = "".join(srows) or "<tr><td colspan='4' class='muted'>No completed steps recorded yet.</td></tr>"
    err_card = f"<div class='card'><h3>Error Summary (Scrubbed)</h3><pre>{html.escape(str(detail['error']))}</pre></div>" if detail.get("error") else ""
    return (
        f"<!doctype html><html><head><meta charset='utf-8'><title>Workflow {html.escape(str(detail['workflow_id']))}</title><style>{_GALLERY_CSS}</style></head>"
        f"<body><div class='wrap'><div class='top'><div><h1><code>{html.escape(str(detail['workflow_id']))}</code></h1>"
        f"<div class='row'><span class='pill'>{html.escape(str(detail['schema']))}</span>"
        f"<span class='pill {tone}'>{html.escape(str(detail['status']))}</span>"
        f"<span class='pill'>Name: {html.escape(str(detail['name']))}</span>"
        f"<span class='pill'>Recoveries: {int(detail.get('recovery_attempts') or 0)}</span></div></div>"
        f"<a class='btn' href='{base}/workflows?schema={html.escape(str(detail['schema']))}'>← All Workflows</a></div>"
        f"<div class='card'><div class='muted'>Created: {html.escape(str(detail['created_at']))} · Completed: {html.escape(str(detail['completed_at']))} · Partition: <code>{html.escape(str(detail.get('partition_key') or '-'))}</code> · App Version: <code>{html.escape(str(detail.get('app_version') or '-'))}</code></div>"
        f"<p class='muted' style='margin:8px 0 0'>Metadata-only read-only view (raw workflow inputs/outputs are omitted from the LAN gallery).</p></div>"
        f"{err_card}"
        f"<h2>Checkpointed Steps ({len(detail.get('steps') or [])})</h2>"
        f"<table><thead><tr><th>#</th><th>Step</th><th>Status</th><th>Duration</th></tr></thead>"
        f"<tbody>{steps_html}</tbody></table></div></body></html>"
    )
