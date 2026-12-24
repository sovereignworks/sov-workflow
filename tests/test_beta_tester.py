"""Unit tests for the generalized optional Simulated-User Beta Tester ('Lunduke Loop')."""
from __future__ import annotations

import base64
import hashlib
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

from sov_workflow.beta_tester import (
    build_visual_attachments,
    evaluate_release_eligibility,
    main,
    render_beta_report_html,
    run_beta_evaluation,
    validate_beta_critique,
    validate_persona_spec,
)

# Synthetic 1x1 PNG fixtures (no private/repo images)
_PNG_BEFORE = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
_PNG_TARGET = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")

_GOOD_SPEC = {
    "persona_name": "Ken-Sim",
    "persona_role": "Fantasy Novelist",
    "persona_voice": "Direct, practical writer who hates losing prose",
    "goals": ["Write a Hero's Journey scene and switch outlines safely"],
    "journeys": [
        {
            "name": "Desktop Writing Session",
            "viewport": {"width": 1440, "height": 900},
            "steps": [{"action": "goto", "url": "/"}, {"action": "assert_text", "text": "Stories"}],
        }
    ],
}


class _FakeVisionAgent:
    def __init__(self, capacity: dict[str, Any], answer_fn: Any) -> None:
        self.capacity = capacity
        self.answer_fn = answer_fn
        self.posts: list[dict[str, Any]] = []
        parent = self

        class _H(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                pass

            def _send(self, code: int, obj: dict[str, Any]) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                if self.path == "/v1/capacity":
                    return self._send(200, parent.capacity)
                return self._send(404, {"ok": False})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                parent.posts.append(payload)
                return self._send(200, parent.answer_fn(payload))

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        self.url = f"http://127.0.0.1:{self._srv.server_address[1]}"
        self._t = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._t.start()

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()
        self._t.join(timeout=2)


class BetaTesterTest(unittest.TestCase):
    def test_persona_spec_validation(self) -> None:
        ok, errs = validate_persona_spec(_GOOD_SPEC)
        self.assertTrue(ok, errs)

        bad = {**_GOOD_SPEC, "journeys": [{"name": "Bad", "steps": [{"action": "eval_arbitrary_js"}]}]}
        ok_b, errs_b = validate_persona_spec(bad)
        self.assertFalse(ok_b)
        self.assertTrue(any("eval_arbitrary_js" in e for e in errs_b))

    def test_critique_validation_and_csp_safe_html_render(self) -> None:
        critique = {
            "verdict": "POLISH_NEEDED",
            "persona_score_10": 8.5,
            "persona_summary": "Writing prose felt crisp, though one tooltip clipped <script>alert(1)</script>.",
            "wins": ["Outline switching kept every scene intact"],
            "bugs": [],
            "ux_friction": [{"title": "Tooltip edge", "suggestion": "Clamp to viewport"}],
            "stage8_feedback": "Tighten tooltip positioning and add keyboard shortcut hint.",
        }
        ok, errs = validate_beta_critique(critique)
        self.assertTrue(ok, errs)

        bad_c = {**critique, "verdict": "MAYBE", "persona_score_10": 15}
        ok_bad, errs_bad = validate_beta_critique(bad_c)
        self.assertFalse(ok_bad)
        self.assertGreaterEqual(len(errs_bad), 2)

        ok_vis_bad, errs_vis = validate_beta_critique(critique, require_visual_fields=True)
        self.assertFalse(ok_vis_bad)
        self.assertTrue(any("reference_match" in e for e in errs_vis))

        html_out = render_beta_report_html({
            "program": "CODEX",
            "uat_url": "http://sov-apps:8091",
            "model": "claude/anthropic-sub/claude-fable-5-2",
            "call_id": "abc123",
            "generated_at": "2026-12-09T16:45:00+00:00",
            "persona": {"persona_name": "Ken-Sim", "persona_role": "Fantasy Novelist"},
            "telemetry": {"journeys": [{"name": "Desktop", "viewport": "1440x900", "ok": True, "steps_passed": 5, "steps_total": 5, "overflow_px": 0}], "screenshots": []},
            "critique": critique,
        })
        self.assertIn("Ken-Sim", html_out)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_out)
        self.assertNotIn("<script>alert(1)</script>", html_out)

    def test_blinded_swapped_image_bytes_hold_before_and_pass_target(self) -> None:
        before_sha = hashlib.sha256(_PNG_BEFORE).hexdigest()
        target_sha = hashlib.sha256(_PNG_TARGET).hexdigest()
        cap = {
            "ok": True,
            "lanes": {
                "codex/openai-sub/gpt-6.3-astra": {
                    "client": "codex",
                    "family": "openai",
                    "model": "gpt-6.3-astra",
                    "workers": 1,
                    "paused_until": None,
                }
            },
        }

        def answer_by_pixels(payload: dict[str, Any]) -> dict[str, Any]:
            # Vision stub decides strictly from image bytes (identical telemetry metadata)
            raw_img = base64.b64decode(payload["attachments"][0]["data_b64"])
            matches = raw_img == _PNG_TARGET
            critique = {
                "verdict": "SHIP_IT" if matches else "BLOCK_RELEASE",
                "reference_match": "match" if matches else "material_mismatch",
                "would_keep_using": matches,
                "persona_score_10": 9.0 if matches else 3.0,
                "persona_summary": "Matches approved layout cleanly." if matches else "Broken layout vs approved reference.",
                "wins": ["Clear chrome"] if matches else [],
                "bugs": [] if matches else [{"severity": "high", "title": "Layout mismatch", "detail": "Wrong panel order"}],
                "ux_friction": [],
                "stage8_feedback": "Ready for release handoff." if matches else "Fix layout before releasing.",
            }
            return {"state": "done", "id": "callvis0001", "family": "openai", "lane_key": "codex/openai-sub/gpt-6.3-astra", "answer": json.dumps(critique)}

        srv = _FakeVisionAgent(cap, answer_by_pixels)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                ref_d, ref_p = td / "ref-desktop.png", td / "ref-phone.png"
                ref_d.write_bytes(_PNG_TARGET)
                ref_p.write_bytes(_PNG_TARGET)
                cap_d, cap_p = td / "cap-desktop.png", td / "cap-phone.png"
                tok = td / "tok"
                tok.write_text("fake-token", encoding="utf-8")
                persona_f = td / "persona.json"
                persona_f.write_text(json.dumps(_GOOD_SPEC), encoding="utf-8")
                fake_tel = {
                    "ok": True,
                    "journeys": [{"name": "Desktop", "viewport": "1440x900", "ok": True, "steps_passed": 2, "steps_total": 2, "overflow_px": 0}],
                    "screenshots": [
                        {"viewport": "desktop", "path": str(cap_d)},
                        {"viewport": "phone", "path": str(cap_p)},
                    ],
                }
                with patch("sov_workflow.beta_tester.run_playwright_beta_journeys", return_value=fake_tel):
                    # BEFORE image -> BLOCK_RELEASE + material_mismatch -> execution_ok=True, release_eligible=False, exit 1
                    cap_d.write_bytes(_PNG_BEFORE)
                    cap_p.write_bytes(_PNG_BEFORE)
                    rc_before = main([
                        "--program", "SHELL", "--repo", "sovereignworks/sov-shell", "--uat-url", "http://127.0.0.1:9999",
                        "--persona-file", str(persona_f), "--agent-url", srv.url, "--agent-token-file", str(tok),
                        "--html-out", str(td / "b.html"), "--json-out", str(td / "b.json"), "--screenshots-dir", str(td),
                        "--select-family", "openai", "--select-model", "gpt-6.3-astra", "--builder-family", "anthropic",
                        "--build-id", "build-1", "--reference-desktop", str(ref_d), "--reference-phone", str(ref_p),
                        "--require-reference",
                    ])
                    self.assertEqual(rc_before, 1)
                    b_rec = json.loads((td / "b.json").read_text(encoding="utf-8"))
                    self.assertFalse(b_rec["release_eligible"])
                    self.assertIn("block_release", b_rec["hold_reasons"])
                    self.assertIn("material_mismatch", b_rec["hold_reasons"])
                    self.assertEqual(b_rec["images"][0]["sha256"], before_sha)
                    self.assertEqual(len(srv.posts[0]["attachments"]), 2)
                    self.assertEqual(len(srv.posts[1]["attachments"]), 2)
                    self.assertEqual(srv.posts[0]["exclude_family"], "anthropic")
                    self.assertEqual(b_rec["view_call_ids"], {"desktop": "callvis0001", "phone": "callvis0001"})

                    # TARGET image (identical telemetry metadata!) -> SHIP_IT + match -> release_eligible=True, exit 0
                    cap_d.write_bytes(_PNG_TARGET)
                    cap_p.write_bytes(_PNG_TARGET)
                    rc_after = main([
                        "--program", "SHELL", "--repo", "sovereignworks/sov-shell", "--uat-url", "http://127.0.0.1:9999",
                        "--persona-file", str(persona_f), "--agent-url", srv.url, "--agent-token-file", str(tok),
                        "--html-out", str(td / "a.html"), "--json-out", str(td / "a.json"), "--screenshots-dir", str(td),
                        "--select-family", "openai", "--select-model", "gpt-6.3-astra", "--builder-family", "anthropic",
                        "--build-id", "build-1", "--reference-desktop", str(ref_d), "--reference-phone", str(ref_p),
                        "--require-reference",
                    ])
                    self.assertEqual(rc_after, 0)
                    a_rec = json.loads((td / "a.json").read_text(encoding="utf-8"))
                    self.assertTrue(a_rec["release_eligible"])
                    self.assertEqual(a_rec["images"][0]["sha256"], target_sha)
        finally:
            srv.close()

    def test_non_vision_lane_same_family_missing_evidence_and_advisory_polish(self) -> None:
        # Non-vision lane (e.g. claude before #87) fails closed with 0 POSTs
        no_vis_cap = {
            "ok": True,
            "lanes": {"claude/anthropic-sub/claude-fable-5-2": {"client": "claude", "family": "anthropic", "model": "claude-fable-5-2", "workers": 1, "paused_until": None}},
        }
        srv = _FakeVisionAgent(no_vis_cap, lambda _p: {})
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                d, p = td / "desktop.png", td / "phone.png"
                d.write_bytes(_PNG_TARGET)
                p.write_bytes(_PNG_TARGET)
                fake_tel = {"ok": True, "journeys": [{"name": "Desktop", "ok": True}], "screenshots": [{"viewport": "desktop", "path": str(d)}, {"viewport": "phone", "path": str(p)}]}
                with patch("sov_workflow.beta_tester.run_playwright_beta_journeys", return_value=fake_tel):
                    res = run_beta_evaluation(
                        program_code="SHELL", repo_slug="sovereignworks/sov-shell", uat_url="http://127.0.0.1:9999",
                        uat_auth_file=None, persona_spec=_GOOD_SPEC, agent_url=srv.url, agent_token="tok",
                        html_out=td / "r.html", json_out=td / "r.json", screenshots_dir=td,
                        select_family="anthropic", select_model="claude-fable-5-2", builder_family="openai",
                    )
                self.assertFalse(res["release_eligible"])
                self.assertIn("vision_unsupported_client:claude", res["error"])
                self.assertEqual(srv.posts, [])
        finally:
            srv.close()

        # Missing phone capture refused
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "desktop.png"
            d.write_bytes(_PNG_TARGET)
            atts, _man, errs = build_visual_attachments(capture_paths={"desktop": d})
            self.assertEqual(atts, [])
            self.assertIn("missing_capture:phone", errs)

        # Advisory POLISH_NEEDED with match stays release_eligible=True; same-family holds
        _, manifest, _ = build_visual_attachments(capture_paths={"desktop": d, "phone": d}) if d.exists() else ([], [{"role": "capture", "view": "desktop"}, {"role": "capture", "view": "phone"}], [])
        ok_adv, r_adv = evaluate_release_eligibility(
            telemetry={"journeys": [{"name": "Desktop", "ok": True}]},
            critique={"verdict": "POLISH_NEEDED", "reference_match": "match"},
            image_manifest=manifest,
            reviewer_family="openai",
            builder_family="anthropic",
        )
        self.assertTrue(ok_adv)
        self.assertEqual(r_adv, [])
        ok_same, r_same = evaluate_release_eligibility(
            telemetry={"journeys": [{"name": "Desktop", "ok": True}]},
            critique={"verdict": "SHIP_IT", "reference_match": "match"},
            image_manifest=manifest,
            reviewer_family="openai",
            builder_family="openai",
        )
        self.assertFalse(ok_same)
        self.assertIn("reviewer_not_independent", r_same)


    def test_playwright_driver_preserves_distinct_desktop_and_phone_same_step_name(self) -> None:
        import struct
        from http.server import BaseHTTPRequestHandler, HTTPServer

        from sov_workflow.beta_tester import _extract_view_captures, run_playwright_beta_journeys

        pw_py = Path("/opt/sovworks/playwright-venv/bin/python")
        if not pw_py.is_file():
            self.skipTest("playwright venv not installed")

        class _Page(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                pass

            def do_GET(self) -> None:
                body = b"<!doctype html><title>Writing</title><p>Hello synthetic writing view</p>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = HTTPServer(("127.0.0.1", 0), _Page)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            spec = {
                "persona_name": "Ken-Sim",
                "persona_role": "Novelist",
                "persona_voice": "Direct writer",
                "goals": ["Capture desktop and phone using same step name"],
                "journeys": [
                    {"name": "Desktop", "viewport": {"width": 1440, "height": 900}, "steps": [{"action": "goto", "url": "/"}, {"action": "screenshot", "name": "writing"}]},
                    {"name": "Phone", "viewport": {"width": 390, "height": 844}, "steps": [{"action": "goto", "url": "/"}, {"action": "screenshot", "name": "writing"}]},
                ],
            }
            with tempfile.TemporaryDirectory() as tmp:
                shots_dir = Path(tmp) / "shots"
                tel = run_playwright_beta_journeys(
                    uat_url=f"http://127.0.0.1:{srv.server_address[1]}",
                    uat_auth_file=None,
                    persona_spec=spec,
                    screenshots_dir=shots_dir,
                )
                self.assertTrue(tel.get("ok"), tel)
                caps = _extract_view_captures(tel, shots_dir)
                self.assertEqual(set(caps), {"desktop", "phone"})
                self.assertNotEqual(caps["desktop"].resolve(), caps["phone"].resolve())
                d_w, d_h = struct.unpack(">II", caps["desktop"].read_bytes()[16:24])
                p_w, p_h = struct.unpack(">II", caps["phone"].read_bytes()[16:24])
                self.assertEqual((d_w, d_h), (1440, 900))
                self.assertEqual((p_w, p_h), (390, 844))
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)


    def test_phone_only_failure_and_configurable_review_tier_and_required_controls(self) -> None:
        from http.server import BaseHTTPRequestHandler, HTTPServer

        from sov_workflow.beta_tester import run_playwright_beta_journeys

        cap = {
            "ok": True,
            "lanes": {"local/aule-llama/qwen4-35b-a3b": {"client": "local", "family": "local", "model": "qwen4-35b-a3b", "review_tier": "standard", "workers": 1, "paused_until": None}},
        }

        def answer_phone_only(payload: dict[str, Any]) -> dict[str, Any]:
            self.assertEqual(payload["select"]["review_tier"], "standard")
            is_phone = "View under review: phone" in payload["prompt"]
            crit = {
                "verdict": "BLOCK_RELEASE" if is_phone else "SHIP_IT",
                "reference_match": "material_mismatch" if is_phone else "match",
                "would_keep_using": not is_phone,
                "persona_score_10": 2.0 if is_phone else 9.0,
                "persona_summary": "Phone input missing." if is_phone else "Desktop matches reference cleanly.",
                "wins": [], "bugs": [], "ux_friction": [], "stage8_feedback": "Fix phone input before shipping.",
            }
            return {"state": "done", "id": "call-p" if is_phone else "call-d", "family": "local", "lane_key": "local/aule-llama/qwen4-35b-a3b", "answer": json.dumps(crit)}

        srv = _FakeVisionAgent(cap, answer_phone_only)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                d, p = td / "d.png", td / "p.png"
                d.write_bytes(_PNG_TARGET)
                p.write_bytes(_PNG_BEFORE)
                fake_tel = {"ok": True, "journeys": [{"name": "Desktop", "ok": True}], "screenshots": [{"viewport": "desktop", "path": str(d)}, {"viewport": "phone", "path": str(p)}]}
                with patch("sov_workflow.beta_tester.run_playwright_beta_journeys", return_value=fake_tel):
                    res = run_beta_evaluation(
                        program_code="CODEX", repo_slug="sovereignworks/sov-shell", uat_url="http://127.0.0.1:9",
                        uat_auth_file=None, persona_spec=_GOOD_SPEC, agent_url=srv.url, agent_token="tok",
                        html_out=td / "o.html", json_out=td / "o.json", screenshots_dir=td,
                        select_family="local", select_model="qwen4-35b-a3b", select_review_tier="standard",
                        builder_family="anthropic", reference_desktop=d, reference_phone=d, require_reference=True,
                    )
                self.assertEqual(len(srv.posts), 2)
                self.assertFalse(res["release_eligible"])
                self.assertEqual(res["verdict"], "BLOCK_RELEASE")
                self.assertEqual(res["reference_match"], "material_mismatch")
                self.assertEqual(res["view_call_ids"], {"desktop": "call-d", "phone": "call-p"})
        finally:
            srv.close()

        # Deterministic Playwright required_controls code check
        pw_py = Path("/opt/sovworks/playwright-venv/bin/python")
        if not pw_py.is_file():
            self.skipTest("playwright venv not installed")

        class _CtrlPage(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                pass

            def do_GET(self) -> None:
                body = (
                    b"<!doctype html><style>body{margin:0}#ov{position:fixed;left:10px;top:220px;width:120px;height:40px;z-index:9}</style>"
                    b"<textarea id='box' style='position:fixed;left:10px;top:10px;width:200px;height:80px'></textarea>"
                    b"<button id='send' style='display:none'>Send</button>"
                    b"<button id='cov' style='position:fixed;left:10px;top:220px;width:120px;height:40px;z-index:1'>Undo</button>"
                    b"<div id='ov'></div>"
                    b"<button id='dis' style='position:fixed;left:10px;top:320px' disabled>Versions</button>"
                )
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        psrv = HTTPServer(("127.0.0.1", 0), _CtrlPage)
        pt = threading.Thread(target=psrv.serve_forever, daemon=True)
        pt.start()
        try:
            spec = {
                "persona_name": "Ken-Sim", "persona_role": "Novelist", "persona_voice": "Direct",
                "goals": ["Check controls"],
                "required_controls": [
                    {"name": "box", "selector": "#box"},
                    {"name": "send", "selector": "#send"},
                    {"name": "undo", "selector": "#cov"},
                    {"name": "versions", "selector": "#dis"},
                    {"name": "missing_btn", "selector": "#nope"},
                ],
                "journeys": [{"name": "Phone", "viewport": {"width": 390, "height": 844}, "steps": [{"action": "goto", "url": "/"}]}],
            }
            with tempfile.TemporaryDirectory() as tmp:
                tel = run_playwright_beta_journeys(uat_url=f"http://127.0.0.1:{psrv.server_address[1]}", uat_auth_file=None, persona_spec=spec, screenshots_dir=Path(tmp))
                self.assertFalse(tel["journeys"][0]["ok"])
                by_name = {c["name"]: c["reason"] for c in tel["journeys"][0]["control_checks"]}
                self.assertEqual(by_name, {"box": "ok", "send": "hidden", "undo": "covered", "versions": "disabled", "missing_btn": "missing"})
                elig, reasons = evaluate_release_eligibility(
                    telemetry=tel, critique={"verdict": "SHIP_IT", "reference_match": "match"},
                    image_manifest=[{"role": "capture", "view": "desktop"}, {"role": "capture", "view": "phone"}],
                    reviewer_family="local", builder_family="anthropic",
                )
                self.assertFalse(elig)
                self.assertTrue(any("control_failed:390x844:send:hidden" in r for r in reasons))
                self.assertTrue(any("control_failed:390x844:undo:covered" in r for r in reasons))
        finally:
            psrv.shutdown()
            psrv.server_close()
            pt.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
