"""Regression tests for watchdog new-alert diffing and incomplete exam alerting (0ecc8cce)."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

WATCHDOG_PATH = Path(__file__).resolve().parent.parent / "tools" / "sov-ops-watchdog"


def _load_watchdog():
    loader = importlib.machinery.SourceFileLoader("sov_ops_watchdog", str(WATCHDOG_PATH))
    spec = importlib.util.spec_from_loader("sov_ops_watchdog", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestWatchdogAlerts(unittest.TestCase):
    def test_standing_alert_plus_second_alert_sends_exactly_one_new_message(self) -> None:
        wd = _load_watchdog()
        sent_messages: list[list[dict]] = []

        def fake_send(new_alerts, _report):
            sent_messages.append(list(new_alerts))
            return f"fake:{len(new_alerts)}"

        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "state.json"
            no_cfg = Path(td) / "no_cfg.json"
            old_alert = {"sev": "SEV1", "code": "timer_service_failed", "detail": "old unit failed"}
            new_alert = {"sev": "SEV1", "code": "backup_stale", "detail": "age=27h"}

            # Run 1: old alert arrives -> 1 message with [old_alert]
            r1 = {"checked_at": "2026-12-28T00:00:00Z", "status": "CRITICAL", "alert_count": 1, "alerts": [old_alert]}
            _, n1 = wd.dispatch_notifications(r1, state_file=state, alert_cfg_path=no_cfg, send_new_fn=fake_send)
            self.assertEqual([a["code"] for a in n1], ["timer_service_failed"])
            self.assertEqual(len(sent_messages), 1)

            # Run 2: same old alert standing with updated detail -> 0 new messages
            old_alert_v2 = {"sev": "SEV1", "code": "timer_service_failed", "detail": "still failing 10m later"}
            r2 = {"checked_at": "2026-12-28T00:10:00Z", "status": "CRITICAL", "alert_count": 1, "alerts": [old_alert_v2]}
            _, n2 = wd.dispatch_notifications(r2, state_file=state, alert_cfg_path=no_cfg, send_new_fn=fake_send)
            self.assertEqual(n2, [])
            self.assertEqual(len(sent_messages), 1)

            # Run 3: old alert still standing AND second alert arrives -> EXACTLY ONE new message containing only the second
            r3 = {"checked_at": "2026-12-28T00:20:00Z", "status": "CRITICAL", "alert_count": 2, "alerts": [old_alert_v2, new_alert]}
            _, n3 = wd.dispatch_notifications(r3, state_file=state, alert_cfg_path=no_cfg, send_new_fn=fake_send)
            self.assertEqual([a["code"] for a in n3], ["backup_stale"])
            self.assertEqual(len(sent_messages), 2)
            self.assertEqual([a["code"] for a in sent_messages[1]], ["backup_stale"])

    def test_incomplete_exam_emits_single_sev2_alert(self) -> None:
        wd = _load_watchdog()
        with tempfile.TemporaryDirectory() as td:
            latest = Path(td) / "latest.json"
            latest.write_text(
                json.dumps({
                    "status": "incomplete",
                    "errors": ["stage 2 not done: refused by provider"],
                }),
                encoding="utf-8",
            )
            info, alerts = wd.check_latest_exam(latest)
            self.assertEqual(info["status"], "incomplete")
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0]["sev"], "SEV2")
            self.assertEqual(alerts[0]["code"], "exam_incomplete")
            self.assertIn("refused by provider", alerts[0]["detail"])

            latest.write_text(json.dumps({"status": "ok", "errors": []}), encoding="utf-8")
            info_ok, alerts_ok = wd.check_latest_exam(latest)
            self.assertEqual((info_ok["status"], alerts_ok), ("ok", []))

            latest.write_text(
                json.dumps({"status": "failed", "errors": ["stage1_call_not_done:failed:timeout"]}),
                encoding="utf-8",
            )
            info_f, alerts_f = wd.check_latest_exam(latest)
            self.assertEqual(info_f["status"], "failed")
            self.assertEqual(len(alerts_f), 1)
            self.assertEqual((alerts_f[0]["sev"], alerts_f[0]["code"]), ("SEV1", "exam_failed"))

    def test_failed_notification_does_not_ack_new_alert_key(self) -> None:
        wd = _load_watchdog()
        with tempfile.TemporaryDirectory() as td:
            state = Path(td) / "state.json"
            no_cfg = Path(td) / "no_cfg.json"
            alert = {"sev": "SEV2", "code": "exam_incomplete", "detail": "refused"}
            rep = {"checked_at": "2026-12-28T00:00:00Z", "status": "WARN", "alert_count": 1, "alerts": [alert]}

            res1, n1 = wd.dispatch_notifications(
                rep, state_file=state, alert_cfg_path=no_cfg,
                send_new_fn=lambda _a, _r: "agile_err:neon:URLError",
            )
            self.assertIn("agile_err", res1)
            self.assertEqual(len(n1), 1)
            self.assertEqual(wd.load_prev_alert_keys(state), set())

            # Retry succeeds and acks the alert key
            res2, n2 = wd.dispatch_notifications(
                rep, state_file=state, alert_cfg_path=no_cfg,
                send_new_fn=lambda _a, _r: "agile:neon",
            )
            self.assertEqual(res2, "agile:neon")
            self.assertEqual(len(n2), 1)
            self.assertEqual(wd.load_prev_alert_keys(state), {"SEV2:exam_incomplete"})

    def test_main_exits_zero_on_sev1_findings_and_nonzero_on_crash(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from unittest.mock import patch

        wd = _load_watchdog()
        sev1 = [{"sev": "SEV1", "code": "timer_service_failed", "detail": "unit failed"}]
        with tempfile.TemporaryDirectory() as td:
            wd.OUT_JSON = Path(td) / "watchdog.json"
            buf = io.StringIO()
            with (
                patch.object(wd, "_check_timers", return_value=({}, sev1)),
                patch.object(wd, "_check_backups", return_value=({}, [])),
                patch.object(wd, "_check_agent_stuck", return_value=({}, [])),
                patch.object(wd, "_check_agile_progress", return_value=({}, [])),
                patch.object(wd, "_check_uat_smoke", return_value=({}, [])),
                patch.object(wd, "check_latest_exam", return_value=({"status": "ok"}, [])),
                patch.object(wd, "check_queued_ci_runs", return_value=({"stale_runs": [], "errors": {}}, [])),
                patch.object(wd, "dispatch_notifications", return_value=("kuma:down,agile:neon", sev1)),
                redirect_stdout(buf),
            ):
                rc = wd.main()
            self.assertEqual(rc, 0)
            rep = json.loads(buf.getvalue())
            self.assertEqual(rep["status"], "CRITICAL")
            self.assertEqual(rep["alert_count"], 1)

            err_buf = io.StringIO()
            with (
                patch.object(wd, "_check_timers", side_effect=RuntimeError("systemctl broken")),
                redirect_stderr(err_buf),
            ):
                rc_err = wd.main()
            self.assertEqual(rc_err, 1)
            self.assertIn("RuntimeError: systemctl broken", err_buf.getvalue())

    def test_post_agile_alert_rejects_jsonrpc_and_tool_errors(self) -> None:
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        wd = _load_watchdog()
        bodies = [
            b'{"jsonrpc":"2.0","id":1,"error":{"code":-32602,"message":"Invalid params"}}',
            b'{"jsonrpc":"2.0","id":1,"result":{"isError":true,"content":[{"type":"text","text":"denied"}]}}',
            b'{}',
            b'{"jsonrpc":"2.0","id":1}',
            b'{"jsonrpc":"2.0","id":2,"result":{"content":[],"isError":false}}',
            b'not-json',
        ]
        state_idx = {"i": 0}

        class _ErrMCP(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                self.rfile.read(length)
                body = bodies[state_idx["i"]]
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_a):
                pass

        srv = HTTPServer(("127.0.0.1", 0), _ErrMCP)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                tok = Path(td) / "tok"
                tok.write_text("dummy-tok\n", encoding="utf-8")
                state = Path(td) / "state.json"
                no_cfg = Path(td) / "no_cfg.json"
                wd.AGILE_MCP_URL = f"http://127.0.0.1:{srv.server_address[1]}/mcp"
                wd.AGILE_TOKEN_FILE = tok
                alert = {"sev": "SEV2", "code": "exam_incomplete", "detail": "refused"}
                rep = {"checked_at": "2026-12-28T04:25:00Z", "status": "WARN", "alert_count": 1, "alerts": [alert]}
                for idx, expected in enumerate((
                    "agile_err:neon:RpcError",
                    "agile_err:neon:ToolError",
                    "agile_err:neon:InvalidEnvelope",
                    "agile_err:neon:MissingResult",
                    "agile_err:neon:InvalidEnvelope",
                    "agile_err:neon:JSONDecodeError",
                )):
                    state_idx["i"] = idx
                    res, _ = wd.dispatch_notifications(rep, state_file=state, alert_cfg_path=no_cfg)
                    self.assertEqual(res, expected)
                    self.assertEqual(wd.load_prev_alert_keys(state), set())
        finally:
            srv.shutdown()
            srv.server_close()

    def test_post_agile_alert_uses_mcp_jsonrpc_post_handoff(self) -> None:
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        wd = _load_watchdog()
        seen: list[tuple[str, dict]] = []

        class _FakeMCP(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                seen.append((self.path, json.loads(self.rfile.read(length).decode("utf-8"))))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"jsonrpc":"2.0","id":1,"result":{"content":[],"isError":false}}')

            def log_message(self, *_a):
                pass

        srv = HTTPServer(("127.0.0.1", 0), _FakeMCP)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                tok = Path(td) / "tok"
                tok.write_text("dummy-tok\n", encoding="utf-8")
                wd.AGILE_MCP_URL = f"http://127.0.0.1:{srv.server_address[1]}/mcp"
                wd.AGILE_TOKEN_FILE = tok
                res = wd._post_agile_alert(
                    [{"sev": "SEV2", "code": "exam_incomplete", "detail": "refused"}],
                    {"checked_at": "2026-12-28T04:25:00Z", "status": "WARN", "alert_count": 1},
                )
                self.assertEqual(res, "agile:neon")
                self.assertEqual(len(seen), 1)
                path, payload = seen[0]
                self.assertEqual(path, "/mcp")
                self.assertEqual(payload["method"], "tools/call")
                self.assertEqual(payload["params"]["name"], "post_handoff")
                self.assertEqual(payload["params"]["arguments"]["recipient"], "neon")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_check_queued_ci_runs_alerts_over_threshold_and_reports_errors(self) -> None:
        from datetime import UTC, datetime

        wd = _load_watchdog()
        now = datetime(2026, 12, 28, 9, 0, 0, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "alert_config.json"
            cfg.write_text(
                json.dumps({
                    "ci_queue_max_minutes": 30,
                    "ci_queue_repos": [
                        "sovereignworks/sov-agile",
                        "sovereignworks/sov-agent",
                        "sovereignworks/sov-control",
                    ],
                }),
                encoding="utf-8",
            )

            def fake_fetch(repo: str) -> list[dict]:
                if repo.endswith("/sov-agile"):
                    return [
                        {"id": 101, "name": "ci", "status": "queued", "created_at": "2026-12-28T08:00:00Z"},
                        {"id": 102, "name": "ci", "status": "queued", "created_at": "2026-12-28T08:45:00Z"},
                    ]
                if repo.endswith("/sov-control"):
                    raise RuntimeError("boom")
                return [{"id": 201, "name": "ci", "status": "queued", "created_at": "2026-12-28T08:50:00Z"}]

            info, alerts = wd.check_queued_ci_runs(alert_cfg_path=cfg, now=now, fetch_runs_fn=fake_fetch)
            self.assertEqual(info["max_minutes"], 30)
            self.assertEqual(info["repos_checked"], 3)
            self.assertEqual([r["run_id"] for r in info["stale_runs"]], [101])
            self.assertEqual(info["errors"], {"sovereignworks/sov-control": "RuntimeError"})
            codes = {a["code"]: a["sev"] for a in alerts}
            self.assertEqual(codes, {
                "ci_run_queued_too_long:sov-agile": "SEV2",
                "ci_queue_check_failed": "SEV2",
            })


if __name__ == "__main__":
    unittest.main()
