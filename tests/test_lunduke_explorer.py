"""Unit tests for the SOTA Exploratory Lunduke Loop state-graph & multi-oracle engine."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from sov_workflow.lunduke_explorer import (
    ExploreConfig,
    LundukeFinding,
    compute_state_signature,
    evaluate_oracles,
    generate_playwright_reproducer,
    run_lunduke_exploration,
)


class TestLundukeExplorer(unittest.TestCase):
    def test_state_signature_and_multi_oracles_including_silent_failure_tripwire(self) -> None:
        s1 = compute_state_signature("http://127.0.0.1:8000/app?t=1", "div(button)")
        s2 = compute_state_signature("http://127.0.0.1:8000/app?t=2", "div(button)")
        s3 = compute_state_signature("http://127.0.0.1:8000/other", "div(button)")
        self.assertEqual(s1, s2)
        self.assertNotEqual(s1, s3)

        # Silent-Failure Tripwire fires when POST returns 422/500 and UI stays silently blank
        defects = evaluate_oracles(
            app_name="demo",
            viewport="phone",
            url="http://127.0.0.1:9/app",
            state_sig=s1,
            layout={
                "overflow_px": 42,
                "broken_images": ["/missing.png"],
                "has_visible_alert": False,
                "body_text": "All good! Welcome author.",
                "xss_fired": False,
            },
            page_errors=["TypeError: null is not an object"],
            console_errors=["Failed to load resource"],
            http_errors=[{"url": "http://127.0.0.1:9/api/save", "status": 500, "method": "POST"}],
            backend_errors=[],
        )
        oracles = {d["oracle"] for d in defects}
        self.assertIn("uncaught_pageerror", oracles)
        self.assertIn("console_error", oracles)
        self.assertIn("http_5xx", oracles)
        self.assertIn("horizontal_overflow", oracles)
        self.assertIn("broken_image", oracles)
        self.assertIn("silent_failure_tripwire", oracles)

        # When UI visibly surfaces the error, silent_failure_tripwire does NOT false-positive
        defects_ok = evaluate_oracles(
            app_name="demo",
            viewport="desktop",
            url="http://127.0.0.1:9/app",
            state_sig=s1,
            layout={
                "overflow_px": 0,
                "broken_images": [],
                "has_visible_alert": True,
                "body_text": "Save failed: title required",
                "xss_fired": False,
            },
            page_errors=[],
            console_errors=[],
            http_errors=[{"url": "http://127.0.0.1:9/api/save", "status": 422, "method": "POST"}],
            backend_errors=[],
        )
        self.assertEqual(defects_ok, [])

        repro = generate_playwright_reproducer(
            start_url="http://127.0.0.1:9/app",
            viewport="phone",
            finding=LundukeFinding(
                finding_id="lunduke_demo_01",
                app_name="demo",
                oracle="silent_failure_tripwire",
                severity="high",
                viewport="phone",
                url="http://127.0.0.1:9/app",
                state_signature=s1,
                detail="POST 500 swallowed",
                action_trail=[{"kind": "click", "target": "#btn-save", "value": ""}],
            ),
        )
        self.assertIn("sync_playwright", repro)
        self.assertIn("#btn-save", repro)

    def test_live_playwright_explorer_catches_seeded_silent_failure_and_overflow(self) -> None:
        try:
            import playwright  # noqa: F401
        except ImportError:
            self.skipTest("playwright not installed in this python")

        buggy_html = """<!doctype html><html><body style="margin:0;">
        <div style="width:900px;">Wide unwrapping banner causing phone overflow</div>
        <button id="btnSilent" type="button">Save Draft</button>
        <script>
          document.getElementById("btnSilent").addEventListener("click", () => {
            fetch("/api/fail", { method: "POST" }).catch(() => {});
          });
        </script></body></html>"""

        class BuggyHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                raw = buggy_html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                raw = json.dumps({"error": "boom"}).encode("utf-8")
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), BuggyHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as td:
                report = run_lunduke_exploration(
                    ExploreConfig(
                        app_name="seeded-buggy",
                        start_url=f"http://127.0.0.1:{srv.server_address[1]}/",
                        out_dir=Path(td),
                        max_steps=4,
                        viewports=("phone",),
                    )
                )
                self.assertFalse(report["ok"])
                oracles = {f["oracle"] for f in report["findings"]}
                self.assertIn("horizontal_overflow", oracles)
                self.assertIn("silent_failure_tripwire", oracles)
                self.assertTrue(Path(report["findings"][0]["repro_path"]).is_file())
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
