"""Unit & Playwright self-verification tests for sov_workflow.blueprint."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from sov_workflow.blueprint import (
    compute_epic_coverage,
    render_blueprint_html,
    validate_blueprint_payload,
    verify_blueprint_html_playwright,
)


def _sample_blueprint() -> dict:
    return {
        "product_name": "The Infinite Codex",
        "tagline": "VS Code-style Author Workbench",
        "revision_summary": "v1 whole-app blueprint",
        "design_system": {
            "default_theme": "dark",
            "themes": {
                "dark": {"bg": "#11141b", "surface": "#181d27", "border": "#273042", "text": "#e5e9f2", "accent": "#60a5fa"},
                "light": {"bg": "#faf8f4", "surface": "#ffffff", "border": "#d6d3d1", "text": "#1c1917", "accent": "#0f766e"},
            },
            "typography": {"ui_font": "Inter", "prose_font": "Georgia", "mono_font": "Menlo"},
            "layout_rules": ["48px command bar", "280px explorer"],
        },
        "shell": {
            "desktop_layout": "48px top command bar, 280px collapsible Explorer, right Detail/Editor pane",
            "mobile_layout": "Sticky header with 85% slide-over Outline drawer, 44px touch targets",
            "nav_items": [
                {"id": "outline", "label": "Outline", "mvp": "MVP 1", "summary": "3-level tree & Unlinked Pile"},
                {"id": "bible", "label": "Story Bible", "mvp": "MVP 3", "summary": "Characters & locations"},
            ],
        },
        "screens": [
            {
                "id": "workbench",
                "name": "Author Workbench",
                "mvp": "MVP 1-2",
                "story_codes": ["CODEX-01", "CODEX-02", "CODEX-03"],
                "route": "/stories/1",
                "caption": "VS Code layout with Explorer and Plot/Split/Write.",
                "desktop_html": "<div style='padding:16px;background:#11141b;color:#e5e9f2'>Desktop Workbench Mockup Content</div>",
                "mobile_html": "<div style='padding:12px;background:#11141b;color:#e5e9f2'>Mobile Drawer &amp; Editor Content</div>",
            },
            {
                "id": "bible",
                "name": "Story Bible",
                "mvp": "MVP 3",
                "story_codes": ["CODEX-04"],
                "route": "/stories/1/bible",
                "caption": "Entity cards and alias map.",
                "desktop_html": "<div style='padding:16px;background:#11141b;color:#e5e9f2'>Desktop Story Bible Mockup Content</div>",
                "mobile_html": "<div style='padding:12px;background:#11141b;color:#e5e9f2'>Mobile Story Bible Mockup Content</div>",
            },
            {
                "id": "publish",
                "name": "Validators & Publishing",
                "mvp": "MVP 4",
                "story_codes": ["CODEX-05"],
                "route": "/stories/1/publish",
                "caption": "Validators and chapter breaks.",
                "desktop_html": "<div style='padding:16px;background:#11141b;color:#e5e9f2'>Desktop Publishing Mockup Content</div>",
                "mobile_html": "<div style='padding:12px;background:#11141b;color:#e5e9f2'>Mobile Publishing Mockup Content</div>",
            },
        ],
        "ui_invariants": [
            {"id": "UI-01", "rule": "0px horizontal overflow at 390x844", "enforcer": "playwright_e2e", "target": "mobile"},
            {"id": "UI-02", "rule": "44px minimum touch target on mobile", "enforcer": "playwright_e2e", "target": "mobile"},
            {"id": "UI-03", "rule": "Row actions inside overflow menu", "enforcer": "playwright_e2e", "target": "desktop+mobile"},
        ],
    }


class BlueprintEngineTest(unittest.TestCase):
    def test_valid_blueprint_and_epic_coverage(self) -> None:
        bp = _sample_blueprint()
        ok, errs, cov = validate_blueprint_payload(bp, expected_epics=["CODEX-01", "CODEX-02", "CODEX-03", "CODEX-04", "CODEX-05"])
        self.assertTrue(ok, f"unexpected errors: {errs}")
        self.assertEqual(cov["coverage_pct"], 100)
        self.assertEqual(cov["missing_epics"], [])

    def test_rejects_missing_epics_and_unsafe_html(self) -> None:
        bp = _sample_blueprint()
        ok, errs, cov = validate_blueprint_payload(bp, expected_epics=["CODEX-01", "CODEX-99"])
        self.assertFalse(ok)
        self.assertEqual(cov["missing_epics"], ["CODEX-99"])
        self.assertTrue(any("CODEX-99" in e for e in errs))

        for bad in (
            "<div style='padding:10px'><script>alert(1)</script>bad content here</div>",
            "<div onclick='alert(1)' style='padding:10px'>bad handler content here</div>",
            "<div style='padding:10px'><img src='https://evil.invalid/x.png'>bad external url</div>",
        ):
            bp2 = _sample_blueprint()
            bp2["screens"][0]["desktop_html"] = bad
            ok2, errs2, _ = validate_blueprint_payload(bp2)
            self.assertFalse(ok2, f"should reject unsafe html: {bad}")
            self.assertTrue(any("forbidden token" in e for e in errs2))

    def test_render_and_playwright_self_verification(self) -> None:
        bp = _sample_blueprint()
        cov = compute_epic_coverage(bp["screens"], ["CODEX-01", "CODEX-02", "CODEX-03", "CODEX-04", "CODEX-05"])
        rec = {
            "program": "CODEX",
            "version": 1,
            "model": "agy/google-sub/gemini-4-neon-high",
            "updated_at": "2026-12-09T00:00:00Z",
            "coverage": cov,
            "blueprint": bp,
            "history": [{"version": 1, "model": "gemini-4-neon-high", "created_at": "2026-12-09", "revision_summary": "Initial"}],
        }
        rendered = render_blueprint_html(rec)
        self.assertIn("Whole-App UX Blueprint", rendered)
        self.assertIn("Desktop 1440px", rendered)
        self.assertIn("Phone 390px", rendered)
        self.assertIn("UI-01", rendered)

        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "codex-blueprint.html"
            out.write_text(rendered, encoding="utf-8")
            pw = verify_blueprint_html_playwright(out)
            if not pw.get("skipped"):
                self.assertTrue(pw.get("verified"), f"playwright failed: {pw}")


if __name__ == "__main__":
    unittest.main()
