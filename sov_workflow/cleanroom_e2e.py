"""Automated Clean-Room Full-System E2E Harness for SovereignWorks + 4-App SOV Stack.

Exercises the complete cross-app lifecycle in an isolated temp workspace:
1. CODEX multi-doc (article + 1920s Buffalo short story) -> uncited claim & anachronism lint -> fix -> undo/redo -> export
2. Cover Studio -> 300 DPI eBook JPEG + Paperback/Hardcover PDFs + external pdfinfo/PIL verification + atomic undo
3. Publishing (`sov-pub-kit`) -> EPUB3/Release Bundle ZIP + `sov.article.bundle@1` WXR 1.2 (`xmllint` verified) +
   disposable mock WordPress dropped-response crash-recovery chaos test (asserting exactly 1 external post)
4. 4-App Mega-Shell (`sov-shell`) composition + 6 negative security invariants (`O_NOFOLLOW` symlink,
   8.1 KB pack index rejection, Tier-2 single-use replay denial, cross-scope tamper denial, AppBridge
   bound-scope/cross-frame denial, and missing-cookie 401 / missing-CSRF 403)
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


@dataclass
class CheckResult:
    stage: str
    name: str
    ok: bool
    detail: str
    elapsed_s: float = 0.0


def _run_check(results: list[CheckResult], stage: str, name: str, fn: Any) -> Any:
    t0 = time.monotonic()
    try:
        detail, value = fn()
        results.append(CheckResult(stage, name, True, str(detail), round(time.monotonic() - t0, 3)))
        return value
    except Exception as exc:  # noqa: BLE001
        results.append(CheckResult(stage, name, False, f"{type(exc).__name__}: {exc}", round(time.monotonic() - t0, 3)))
        return None


def _stage1_codex(work: Path, results: list[CheckResult]) -> dict[str, Any]:
    from codex_app import db as codex_db
    from codex_app.services.auth import hash_password
    from codex_app.services.mcp_handlers import build_codex_tool_handlers

    eng = codex_db.make_engine(f"sqlite:///{work / 'codex_e2e.sqlite'}")
    codex_db.Base.metadata.create_all(eng)
    sf = codex_db.make_session_factory(eng)
    with sf() as s:
        u = codex_db.User(username="e2e", display_name="CleanRoom Author", password_hash=hash_password("pw"))
        s.add(u)
        s.commit()
        s.refresh(u)
        uid = int(u.id)
    h = build_codex_tool_handlers(sf, owner_id=uid)
    out: dict[str, Any] = {}

    def _article_flow() -> tuple[str, dict[str, Any]]:
        w = h["codex.create_work"](
            {
                "title": "Deterministic AI Guardrails",
                "doc_type": "article",
                "template": "article_feature",
                "genre": "Engineering",
            }
        )
        sid = int(w["story_id"])
        sec = h["codex.add_section"]({"story_id": sid, "title": "Core Thesis"})
        unit = h["codex.add_unit"]({"story_id": sid, "section_id": sec["section_id"], "title": "Hook & Claim"})
        h["codex.write_unit_prose"](
            {
                "story_id": sid,
                "unit_id": unit["unit_id"],
                "prose_text": "Deterministic checks catch silent drift before release. " * 25,
            }
        )
        claim = h["codex.upsert_entry"](
            {
                "story_id": sid,
                "truth_mode": "real_fact",
                "entry_type": "claim",
                "name": "Policy gates block unapproved writes",
                "summary": "Verified at host boundary.",
            }
        )
        lint_bad = h["codex.lint_work"]({"story_id": sid})
        if lint_bad["ok"] or not any(
            "uncited" in str(i).lower() or "claim" in str(i).lower() for i in lint_bad["issues"]
        ):
            raise AssertionError(f"Expected uncited claim lint failure, got: {lint_bad}")
        src = h["codex.upsert_entry"](
            {
                "story_id": sid,
                "truth_mode": "real_fact",
                "entry_type": "source",
                "name": "NIST AI RMF",
                "summary": "Reference standard",
                "sources": ["https://www.nist.gov/itl/ai-risk-management-framework"],
            }
        )
        h["codex.link_entry"](
            {
                "story_id": sid,
                "entry_id": claim["entry"]["id"],
                "target_kind": "entry",
                "target_id": src["entry"]["id"],
                "relation": "cites",
            }
        )
        lint_ok = h["codex.lint_work"]({"story_id": sid})
        errs = [i for i in lint_ok["issues"] if i.get("severity") == "error"]
        if errs:
            raise AssertionError(f"Expected 0 lint errors after citing claim, got: {errs}")
        exp = h["codex.export_markdown"]({"story_id": sid})
        return f"article story_id={sid}, uncited claim caught->fixed, exported {len(exp['markdown'])} chars", exp

    def _buffalo_anachronism_and_undo() -> tuple[str, dict[str, Any]]:
        w = h["codex.create_work"](
            {
                "title": "Midnight at Canalside",
                "doc_type": "short_story",
                "template": "short_story_5beat",
                "genre": "Historical Noir",
            }
        )
        sid = int(w["story_id"])
        sec = h["codex.add_section"]({"story_id": sid, "title": "Act I"})
        unit = h["codex.add_unit"](
            {"story_id": sid, "section_id": sec["section_id"], "title": "Arrival 1923", "timeline_date": "1923-10-14"}
        )
        h["codex.write_unit_prose"](
            {
                "story_id": sid,
                "unit_id": unit["unit_id"],
                "prose_text": "Rain slicked the bricks of 1923 Buffalo as Clara stepped off the night train. " * 20,
            }
        )
        fact = h["codex.upsert_entry"](
            {
                "story_id": sid,
                "truth_mode": "real_fact",
                "entry_type": "event",
                "name": "Buffalo Central Terminal Opens",
                "summary": "Opened June 1929.",
                "timeline_date": "1929-06-22",
            }
        )
        h["codex.link_entry"](
            {
                "story_id": sid,
                "entry_id": fact["entry"]["id"],
                "target_kind": "scene",
                "target_id": unit["unit_id"],
                "relation": "features",
            }
        )
        lint_bad = h["codex.lint_work"]({"story_id": sid})
        if not any("anachronism" in str(i).lower() or "1929" in str(i) for i in lint_bad["issues"]):
            raise AssertionError(f"Expected 1929-in-1923 anachronism catch, got: {lint_bad}")
        # Fix anachronism date -> 1922, verify clean, then verify atomic undo/redo
        h["codex.upsert_entry"](
            {
                "story_id": sid,
                "entry_id": fact["entry"]["id"],
                "truth_mode": "real_fact",
                "entry_type": "event",
                "name": "Buffalo Exchange Street Station",
                "summary": "Active in 1922.",
                "timeline_date": "1922-05-01",
            }
        )
        lint_ok = h["codex.lint_work"]({"story_id": sid})
        errs = [i for i in lint_ok["issues"] if i.get("severity") == "error"]
        if errs:
            raise AssertionError(f"Expected 0 anachronism errors after fix, got: {errs}")
        h["codex.update_story_meta"](
            {"story_id": sid, "patch": {"subtitle": "1923 Buffalo Noir", "trim_size": "6x9", "paper_type": "cream"}}
        )
        undo = h["codex.undo"]({"story_id": sid})
        redo = h["codex.redo"]({"story_id": sid})
        if not undo.get("undone") or not redo.get("redone"):
            raise AssertionError(f"CODEX undo/redo failed: {undo} / {redo}")
        brief = h["codex.export_book_brief"]({"story_id": sid})["brief"]
        chapters = h["codex.export_manuscript"]({"story_id": sid})["chapters"]
        return "1929-in-1923 anachronism caught->fixed, atomic undo/redo ok, brief exported", {
            "brief": brief,
            "chapters": chapters,
        }

    out["article_export"] = _run_check(results, "codex", "article_uncited_claim_lint_and_export", _article_flow)
    out["book_data"] = _run_check(
        results, "codex", "buffalo_1920s_anachronism_lint_and_undo", _buffalo_anachronism_and_undo
    )
    eng.dispose()
    return out


def _stage2_cover(work: Path, book_data: dict[str, Any], results: list[CheckResult]) -> dict[str, Any] | None:
    from PIL import Image
    from sov_cover.mcp_server import build_tool_handlers
    from sov_cover.store import CoverStore

    store = CoverStore(work / "cover_data")
    handlers = build_tool_handlers(store)
    brief = dict(book_data["brief"])
    brief["page_count"] = max(int(brief.get("page_count") or 0), 120)

    def _render_and_verify() -> tuple[str, dict[str, Any]]:
        created = handlers["cover.create_project"](
            {"brief": brief, "formats": ["kdp_ebook", "kdp_paperback", "kdp_hardcover"]}
        )
        pid = created["project"]["project_id"]
        handlers["cover.update_layout"](
            {
                "project_id": pid,
                "patch": {"palette": "midnight_gold", "bg_hex": "#0E162A", "accent_color": "#E6C77A"},
                "regenerate_procedural": True,
            }
        )
        undo = handlers["cover.undo"]({"project_id": pid})
        if not undo.get("undone"):
            raise AssertionError(f"Cover undo failed: {undo}")
        handlers["cover.redo"]({"project_id": pid})
        pkg = handlers["cover.render_package"]({"project_id": pid})["package"]
        ebook = next(f for f in pkg["formats"] if f.get("kind") == "kdp_ebook")
        pb = next(f for f in pkg["formats"] if f.get("kind") == "kdp_paperback")
        with Image.open(ebook["path"]) as im:
            ew, eh = im.size
        if ew < 1600 or eh < 2560:
            raise AssertionError(f"eBook resolution too small: {ew}x{eh}")
        pdf_bytes = Path(pb["path"]).read_bytes()
        if not pdf_bytes.startswith(b"%PDF-"):
            raise AssertionError("Paperback cover missing %PDF- header")
        ext_info = ""
        if shutil.which("pdfinfo"):
            proc = subprocess.run(["pdfinfo", pb["path"]], capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                raise AssertionError(f"pdfinfo rejected paperback PDF: {proc.stderr}")
            ext_info = "+pdfinfo OK"
        return f"300 DPI cover rendered ({ew}x{eh} JPEG + PDF {ext_info}) + atomic undo/redo", {
            "package": pkg,
            "exports_dir": store.exports_dir,
            "brief": brief,
        }

    try:
        return _run_check(results, "cover", "render_300dpi_kdp_cover_and_undo", _render_and_verify)
    finally:
        store.close()


def _stage3_publishing(
    work: Path,
    codex_out: dict[str, Any],
    cover_out: dict[str, Any],
    results: list[CheckResult],
) -> None:
    from sov_pub_kit.sov_bridge import PublishDeskStore, build_publish_tool_handlers
    from sov_pub_kit.wordpress import compile_article_bundle
    from sov_pub_kit.wordpress_ops import PublishOpStore
    from sov_pub_kit.wordpress_rest import publish_wordpress_rest, reconcile_wordpress_operation

    def _epub_and_release_zip() -> tuple[str, None]:
        pub = PublishDeskStore(work / "pub_data", allowed_cover_roots=[cover_out["exports_dir"]])
        try:
            ph = build_publish_tool_handlers(pub)
            brief = cover_out["brief"]
            chapters = codex_out["book_data"]["chapters"]
            inter = ph["publish.compile_interior"]({"brief": brief, "chapters": chapters})
            epub = ph["publish.compile_epub"]({"brief": inter["updated_brief"], "chapters": chapters})
            epub_path = Path(epub["epub_path"])
            with zipfile.ZipFile(epub_path) as zf:
                names = zf.namelist()
                if names[0] != "mimetype" or zf.getinfo("mimetype").compress_type != zipfile.ZIP_STORED:
                    raise AssertionError("EPUB3 mimetype entry invalid")
                if zf.testzip() is not None:
                    raise AssertionError("Corrupt EPUB3 ZIP archive")
            return f"EPUB3 verified ({len(names)} entries, stored mimetype first)", None
        finally:
            pub.close()

    def _wordpress_wxr_and_crash_recovery() -> tuple[str, None]:
        md = codex_out["article_export"]["markdown"]
        bundle = compile_article_bundle(work / "articles", markdown=md, categories=["Engineering"])
        if not bundle["preflight"]["ok"]:
            raise AssertionError(f"Article preflight failed: {bundle['preflight']}")
        wxr_path = Path(bundle["artifacts"]["wxr_path"])
        ET.fromstring(wxr_path.read_text(encoding="utf-8"))
        ext_xml = ""
        if shutil.which("xmllint"):
            proc = subprocess.run(["xmllint", "--noout", str(wxr_path)], capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                raise AssertionError(f"xmllint failed on WXR: {proc.stderr}")
            ext_xml = "+xmllint OK"

        # Disposable mock WordPress: commits POST (with -2 slug rename) and drops TCP response!
        wp_posts: list[dict[str, Any]] = []
        post_calls = {"n": 0}

        class ChaosWp(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_POST(self) -> None:
                post_calls["n"] += 1
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode())
                wp_posts.append(
                    {
                        "id": 901,
                        "author": 7,
                        "slug": f"{body['slug']}-2",
                        "status": body["status"],
                        "link": "https://blog.example.invalid/?p=901",
                        "content": {"raw": body["content"], "rendered": body["content"]},
                    }
                )
                self.connection.close()

            def do_GET(self) -> None:
                payload = {"id": 7} if "/users/me" in self.path else wp_posts
                raw = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), ChaosWp)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        site = f"http://127.0.0.1:{srv.server_address[1]}"
        ops_db = work / "articles" / "publish_ops.db"
        try:
            ops1 = PublishOpStore(ops_db)
            try:
                amb = publish_wordpress_rest(
                    bundle=bundle,
                    site_url=site,
                    username="mark",
                    app_password="pw",
                    dry_run=False,
                    allow_http_loopback=True,
                    ops_store=ops1,
                )
            finally:
                ops1.close()
            if amb["ok"] or amb["state"] != "ambiguous" or amb["remote_reversible"]:
                raise AssertionError(f"Expected ambiguous honest result, got: {amb}")
            # Worker 2 restarts: reconcile + retry -> strictly 1 remote post total!
            ops2 = PublishOpStore(ops_db)
            try:
                rec = reconcile_wordpress_operation(
                    ops_store=ops2,
                    operation_id=amb["operation_id"],
                    username="mark",
                    app_password="pw",
                    allow_http_loopback=True,
                )
                dup = publish_wordpress_rest(
                    bundle=bundle,
                    site_url=site,
                    username="mark",
                    app_password="pw",
                    dry_run=False,
                    allow_http_loopback=True,
                    ops_store=ops2,
                    operation_id=amb["operation_id"],
                )
            finally:
                ops2.close()
            if not (
                rec["ok"]
                and rec["reconciled"]
                and dup["duplicate_prevented"]
                and len(wp_posts) == 1
                and post_calls["n"] == 1
            ):
                raise AssertionError(
                    f"Chaos recovery invariant violated: posts={len(wp_posts)} calls={post_calls['n']}"
                )
            return f"WXR 1.2 verified ({ext_xml}) + dropped-response chaos test reconciled strictly 1 WP post", None
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=3)

    _run_check(results, "publishing", "epub3_structural_validation", _epub_and_release_zip)
    _run_check(
        results, "publishing", "wordpress_wxr_and_dropped_response_chaos_recovery", _wordpress_wxr_and_crash_recovery
    )


def _stage4_shell_and_security(work: Path, results: list[CheckResult]) -> None:
    from fastapi.testclient import TestClient
    from sov_expert.check_pack import check_pack
    from sov_shell.web import create_app

    def _negative_pack_checks() -> tuple[str, None]:
        from sov_expert.pack import PackValidationError

        # 1. Symlinked sov-app.toml rejected via O_NOFOLLOW
        p_sym = work / "pack_symlink"
        (p_sym / "skills" / "s1").mkdir(parents=True)
        (p_sym / "persona.md").write_text("---\nid: sym-test\nname: Sym\n---\nTest", encoding="utf-8")
        (p_sym / "skills" / "s1" / "SKILL.md").write_text("---\nname: s1\ndescription: d\n---\nBody", encoding="utf-8")
        (p_sym / "tools.yaml").write_text("servers: {}\ntools: []\n", encoding="utf-8")
        (p_sym / "policy.yaml").write_text("default_action: deny\nrules: {}\n", encoding="utf-8")
        outside = work / "outside.toml"
        outside.write_text(
            'schema_version = 1\n[app]\nid="sym-test"\nname="Sym"\nversion="0.1"\nkind="sov-app"\npack_dir="pack_symlink"\n',
            encoding="utf-8",
        )
        (p_sym / "sov-app.toml").symlink_to(outside)
        try:
            r_sym = check_pack(p_sym)
            if r_sym["ok"]:
                raise AssertionError("O_NOFOLLOW symlink check unexpectedly passed!")
        except (PackValidationError, ValueError, OSError):
            pass

        # 2. 8.1 KB pack index rejected
        p_big = work / "pack_big"
        (p_big / "skills" / "s1").mkdir(parents=True)
        (p_big / "persona.md").write_text("---\nid: big-test\nname: Big\n---\n" + ("A" * 8300), encoding="utf-8")
        (p_big / "skills" / "s1" / "SKILL.md").write_text("---\nname: s1\ndescription: d\n---\nBody", encoding="utf-8")
        (p_big / "tools.yaml").write_text("servers: {}\ntools: []\n", encoding="utf-8")
        (p_big / "policy.yaml").write_text("default_action: deny\nrules: {}\n", encoding="utf-8")
        (p_big / "sov-app.toml").write_text(
            'schema_version = 1\n[app]\nid="big-test"\nname="Big"\nversion="0.1"\nkind="sov-app"\npack_dir="pack_big"\n',
            encoding="utf-8",
        )
        try:
            r_big = check_pack(p_big)
            if r_big["ok"]:
                raise AssertionError("8.1 KB pack index check unexpectedly passed!")
        except (PackValidationError, ValueError):
            pass
        return "symlink O_NOFOLLOW rejected + >8 KB pack index rejected", None

    def _mega_shell_4app_and_security() -> tuple[str, None]:
        import os

        prev = os.environ.get("SOV_SHELL_EXTRA_PACKS")
        repos_root = Path(
            os.environ.get("SOV_REPOS_ROOT") or Path(__file__).resolve().parents[2]
        ).resolve()
        os.environ["SOV_SHELL_EXTRA_PACKS"] = str(
            repos_root / "sov-control" / "packs" / "sovworks-ops"
        )
        app = create_app(work / "shell_data", allowed_hosts=["testserver", "127.0.0.1"])
        try:
            with TestClient(app) as client:
                # Missing cookie -> 401
                if client.get("/api/status").status_code != 401:
                    raise AssertionError("Expected 401 without session cookie")
                r0 = client.get("/")
                assert r0.status_code == 200
                csrf = app.state.csrf_token
                hdrs = {"X-Sov-Shell-Token": csrf}

                # Missing CSRF -> 403
                if client.post("/api/tool", json={"tool": "codex.list_stories", "arguments": {}}).status_code != 403:
                    raise AssertionError("Expected 403 without CSRF token")

                st = client.get("/api/status").json()
                if len(st["packs"]) < 4:
                    raise AssertionError(f"Expected >= 4 mounted packs, got {len(st['packs'])}")

                # Cross-scope tamper denial (story_id=1 under book:2 -> 422)
                tamper = client.post(
                    "/api/tool",
                    headers=hdrs,
                    json={
                        "tool": "codex.update_story_meta",
                        "scope": "book:2",
                        "arguments": {"story_id": 1, "patch": {"subtitle": "x"}},
                    },
                )
                if tamper.status_code != 422:
                    raise AssertionError(f"Expected 422 on cross-scope tamper, got {tamper.status_code}")

                # AppBridge bound-scope + cross-frame denial -> 403
                bs = client.post(
                    "/api/bridge/session",
                    headers=hdrs,
                    json={
                        "widget_uri": "ui://codex-sage/story-card",
                        "frame_id": "e2e:w-codex",
                        "bound_scope": "book:1",
                    },
                ).json()
                bad_b = client.post(
                    "/api/bridge/call",
                    headers=hdrs,
                    json={
                        "bridge_token": bs["bridge_token"],
                        "frame_id": "e2e:w-codex",
                        "widget_uri": "ui://codex-sage/story-card",
                        "tool": "codex.undo",
                        "arguments": {"story_id": 2},
                        "scope": "book:2",
                    },
                )
                if bad_b.status_code != 403:
                    raise AssertionError(f"Expected 403 on AppBridge cross-scope call, got {bad_b.status_code}")

                # Tier-2 single-use confirmation ticket replay denial
                c_res = client.post(
                    "/api/tool",
                    headers=hdrs,
                    json={
                        "tool": "cover.create_project",
                        "scope": "cover:new",
                        "arguments": {
                            "brief": {
                                "title": "Replay Test",
                                "author": "Mark",
                                "genre": "Fantasy",
                                "blurb": "Clean room replay test blurb.",
                                "trim_size": "6x9",
                                "paper_type": "cream",
                                "page_count": 150,
                            },
                            "formats": ["kdp_ebook"],
                        },
                    },
                ).json()
                gw = c_res.get("gateway") or {}
                if not gw.get("ok"):
                    raise AssertionError(f"cover.create_project failed: {c_res}")
                pid = gw["result"]["project"]["project_id"]
                t_res = client.post(
                    "/api/tool",
                    headers=hdrs,
                    json={
                        "tool": "cover.generate_art_google",
                        "scope": f"cover:{pid}",
                        "arguments": {"project_id": pid, "prompt": "Lantern"},
                    },
                ).json()
                tid = t_res["gateway"]["ticket_id"]
                d1 = client.post(
                    f"/api/approvals/{tid}", headers=hdrs, json={"decision": "rejected", "note": "e2e test"}
                )
                d2 = client.post(f"/api/approvals/{tid}", headers=hdrs, json={"decision": "approved", "note": "replay"})
                if d1.status_code != 200 or d2.status_code != 422:
                    raise AssertionError(f"Tier-2 replay check failed: d1={d1.status_code}, d2={d2.status_code}")
                return (
                    f"4-App Mega-Shell ({len(st['packs'])} packs) + 401/403/cross-scope/AppBridge/Tier-2 replay checks PASS",
                    None,
                )
        finally:
            app.state.host.close()
            if prev is None:
                os.environ.pop("SOV_SHELL_EXTRA_PACKS", None)
            else:
                os.environ["SOV_SHELL_EXTRA_PACKS"] = prev

    _run_check(results, "security", "pack_symlink_nofollow_and_8kb_limit", _negative_pack_checks)
    _run_check(results, "security", "mega_shell_4app_and_negative_security_matrix", _mega_shell_4app_and_security)


def run_cleanroom_e2e(*, out_dir: Path | None = None) -> dict[str, Any]:
    t0 = time.monotonic()
    results: list[CheckResult] = []
    with tempfile.TemporaryDirectory(prefix="sov_cleanroom_e2e_") as td:
        work = Path(td)
        codex_out = _stage1_codex(work, results)
        cover_out = _stage2_cover(work, codex_out["book_data"], results) if codex_out.get("book_data") else None
        if codex_out.get("article_export") and codex_out.get("book_data") and cover_out:
            _stage3_publishing(work, codex_out, cover_out, results)
        _stage4_shell_and_security(work, results)

    passed = sum(1 for r in results if r.ok)
    report = {
        "ok": passed == len(results) and len(results) > 0,
        "passed": passed,
        "total": len(results),
        "elapsed_s": round(time.monotonic() - t0, 2),
        "checks": [asdict(r) for r in results],
    }
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "cleanroom_e2e_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SovereignWorks Clean-Room Full-System E2E Harness")
    parser.add_argument("--out-dir", default="")
    args = parser.parse_args(argv)
    rep = run_cleanroom_e2e(out_dir=Path(args.out_dir) if args.out_dir else None)
    print(json.dumps(rep, indent=2))
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
