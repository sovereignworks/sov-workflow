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


if __name__ == "__main__":
    unittest.main()
