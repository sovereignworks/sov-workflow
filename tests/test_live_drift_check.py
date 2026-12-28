"""Tests for read-only LIVE = MAIN file-by-file SHA-256 drift checker."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "tools" / "sov-live-drift-check"


def _load():
    loader = importlib.machinery.SourceFileLoader("sov_live_drift_check", str(SCRIPT_PATH))
    spec = importlib.util.spec_from_loader("sov_live_drift_check", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _init_repo_and_bare(td: Path, files: dict[str, str]) -> tuple[Path, Path]:
    work = td / "work"
    bare = td / "demo.git"
    work.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(work)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(work), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(work), "config", "user.email", "t@example.com"], check=True)
    for rel, content in files.items():
        fp = work / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(work), "add", "."], check=True)
    subprocess.run(["git", "-C", str(work), "commit", "-m", "init"], check=True, capture_output=True)
    subprocess.run(["git", "clone", "--bare", str(work), str(bare)], check=True, capture_output=True)
    return work, bare


class TestLiveDriftCheck(unittest.TestCase):
    def test_clean_match_and_planted_dir_and_file_drift(self) -> None:
        mod = _load()
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            live, bare = _init_repo_and_bare(td, {"app/main.py": "print(1)\n", ".gitignore": "*.pyc\n", "tools/run": "#!/bin/sh\necho ok\n"})
            live_dir = td / "live"
            live_dir.mkdir()
            (live_dir / "app").mkdir()
            (live_dir / "app" / "main.py").write_text("print(1)\n", encoding="utf-8")
            (live_dir / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
            (live_dir / "tools").mkdir()
            (live_dir / "tools" / "run").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
            # Ignored __pycache__ should not trigger drift
            (live_dir / "app" / "__pycache__").mkdir()
            (live_dir / "app" / "__pycache__" / "main.cpython-312.pyc").write_bytes(b"junk")

            targets = [
                {"name": "demo", "kind": "dir", "repo": "demo", "mirror_dir": str(bare), "live_path": str(live_dir)},
                {"name": "sbin:run", "kind": "file", "repo": "demo", "mirror_dir": str(bare), "repo_path": "tools/run", "live_path": str(live_dir / "tools" / "run")},
            ]
            rep_ok = mod.run_drift_check(targets, notify=False)
            self.assertTrue(rep_ok["ok"])
            self.assertEqual(rep_ok["drift_count"], 0)

            # Plant modified + extra file drift
            (live_dir / "app" / "main.py").write_text("print(2)\n", encoding="utf-8")
            (live_dir / "extra.txt").write_text("drift\n", encoding="utf-8")
            (live_dir / "tools" / "run").write_text("#!/bin/sh\necho drift\n", encoding="utf-8")
            rep_bad = mod.run_drift_check(targets, notify=False)
            self.assertFalse(rep_bad["ok"])
            self.assertEqual(rep_bad["drift_count"], 2)
            self.assertEqual(rep_bad["results"][0]["modified"], ["app/main.py", "tools/run"])
            self.assertEqual(rep_bad["results"][0]["extra"], ["extra.txt"])
            self.assertEqual(rep_bad["results"][1]["modified"], ["tools/run"])

            # allow_pending tracks documented pending deploy without masking it in results
            rep_pend = mod.run_drift_check(targets, allow_pending={"demo": "waiting #79/#105", "sbin:run": "pending"}, notify=False)
            self.assertTrue(rep_pend["ok"])
            self.assertEqual(rep_pend["pending_count"], 2)
            self.assertEqual(rep_pend["results"][0]["allow_pending_reason"], "waiting #79/#105")
            self.assertFalse(rep_pend["results"][0]["ok"])

            # allow_pending MUST NOT suppress operational errors like missing mirror,
            # and a bad non-git mirror MUST NOT abort checking subsequent targets.
            bad_dir = td / "not_a_repo"
            bad_dir.mkdir()
            rep_err = mod.run_drift_check(
                [
                    {"name": "bad_missing", "kind": "dir", "repo": "missing", "mirror_dir": str(td / "no.git"), "live_path": str(live_dir)},
                    {"name": "bad_nongit", "kind": "dir", "repo": "nongit", "mirror_dir": str(bad_dir), "live_path": str(live_dir)},
                    {"name": "still_checked", "kind": "file", "repo": "demo", "mirror_dir": str(bare), "repo_path": "tools/run", "live_path": str(live_dir / "tools" / "run")},
                ],
                allow_pending={"bad_missing": "pending", "bad_nongit": "pending"},
                notify=False,
            )
            self.assertFalse(rep_err["ok"])
            self.assertEqual(rep_err["drift_count"], 3)
            self.assertEqual(rep_err["pending_count"], 0)
            self.assertIn("cannot_resolve_ref", rep_err["results"][1]["error"])
            self.assertEqual(rep_err["results"][2]["modified"], ["tools/run"])

    def test_notify_sends_only_unallowlisted_drift_to_both_recipients(self) -> None:
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        mod = _load()
        seen: list[dict] = []

        class _FakeMCP(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                seen.append(json.loads(self.rfile.read(length).decode("utf-8")))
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
            with tempfile.TemporaryDirectory() as td_s:
                td = Path(td_s)
                tok = td / "tok"
                tok.write_text("dummy\n", encoding="utf-8")
                mod.AGILE_MCP_URL = f"http://127.0.0.1:{srv.server_address[1]}/mcp"
                mod.AGILE_TOKEN_FILE = tok
                _, bare = _init_repo_and_bare(td, {"a.py": "1\n"})
                live_dir = td / "live"
                live_dir.mkdir()
                (live_dir / "a.py").write_text("2\n", encoding="utf-8")
                targets = [
                    {"name": "pending_one", "kind": "dir", "repo": "demo", "mirror_dir": str(bare), "live_path": str(live_dir)},
                    {"name": "real_drift", "kind": "dir", "repo": "demo", "mirror_dir": str(bare), "live_path": str(live_dir)},
                ]
                rep = mod.run_drift_check(targets, allow_pending={"pending_one": "waiting"}, notify=True)
                self.assertEqual(rep["drift_count"], 1)
                self.assertEqual(rep["pending_count"], 1)
                self.assertEqual(rep["notify_result"], "agile:neon,agile:hq")
                self.assertEqual([p["params"]["arguments"]["recipient"] for p in seen], ["neon", "hq"])
                for p in seen:
                    body = p["params"]["arguments"]["body"]
                    self.assertIn("real_drift", body)
                    self.assertNotIn("pending_one", body)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_export_ignore_symlinks_tracked_pyc_and_unreadable_dir(self) -> None:
        import os

        mod = _load()
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            work, bare = _init_repo_and_bare(
                td,
                {
                    "keep.py": "print(1)\n",
                    "ignored.txt": "must still be checked\n",
                    ".gitattributes": "ignored.txt export-ignore\n",
                    "cache.pyc": "tracked-pyc\n",
                },
            )
            (work / "link").symlink_to("target_a")
            (work / "realdir").mkdir()
            (work / "realdir" / "inside.txt").write_text("hi\n", encoding="utf-8")
            (work / "dirlink").symlink_to("realdir")
            (work / "dirlink.pyc").symlink_to("realdir")
            (work / "venv").symlink_to("realdir")
            subprocess.run(["git", "-C", str(work), "add", "link", "realdir", "dirlink", "dirlink.pyc", "venv"], check=True)
            subprocess.run(["git", "-C", str(work), "commit", "-m", "add symlinks"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(bare), "fetch", str(work), "main:main"], check=True, capture_output=True)

            live_dir = td / "live"
            live_dir.mkdir()
            (live_dir / "keep.py").write_text("print(1)\n", encoding="utf-8")
            (live_dir / ".gitattributes").write_text("ignored.txt export-ignore\n", encoding="utf-8")
            (live_dir / "cache.pyc").write_text("tracked-pyc\n", encoding="utf-8")
            (live_dir / "link").symlink_to("target_b")
            (live_dir / "realdir").mkdir()
            (live_dir / "realdir" / "inside.txt").write_text("hi\n", encoding="utf-8")
            (live_dir / "dirlink").symlink_to("realdir")
            (live_dir / "dirlink.pyc").symlink_to("realdir")
            (live_dir / "venv").symlink_to("realdir")
            (live_dir / "extra_dirlink").symlink_to("realdir")
            # ignored.txt intentionally deleted from LIVE -> MUST be caught as missing!
            # cache.pyc is skipped on BOTH sides -> MUST NOT report missing!
            # dirlink -> realdir matches tracked symlink -> MUST NOT report missing!
            # extra_dirlink -> realdir is extra -> MUST be caught as extra!
            targets = [{"name": "edge", "kind": "dir", "repo": "demo", "mirror_dir": str(bare), "live_path": str(live_dir)}]
            rep = mod.run_drift_check(targets, notify=False)
            self.assertFalse(rep["ok"])
            r0 = rep["results"][0]
            self.assertEqual(r0["missing"], ["ignored.txt"])
            self.assertEqual(r0["modified"], ["link"])
            self.assertEqual(r0["extra"], ["extra_dirlink"])

            # Restore ignored.txt, fix symlink, remove extra_dirlink -> clean!
            (live_dir / "ignored.txt").write_text("must still be checked\n", encoding="utf-8")
            (live_dir / "link").unlink()
            (live_dir / "link").symlink_to("target_a")
            (live_dir / "extra_dirlink").unlink()
            rep_clean = mod.run_drift_check(targets, notify=False)
            self.assertTrue(rep_clean["ok"])

            # Unreadable live directory MUST fail target check instead of silently skipping (skip if running as root).
            if os.geteuid() != 0:
                secret_dir = live_dir / "unreadable"
                secret_dir.mkdir()
                (secret_dir / "hidden.txt").write_text("x\n", encoding="utf-8")
                os.chmod(secret_dir, 0)
                try:
                    rep_unr = mod.run_drift_check(targets, notify=False)
                    self.assertFalse(rep_unr["ok"])
                    self.assertIn("PermissionError", rep_unr["results"][0]["error"])
                finally:
                    os.chmod(secret_dir, 0o700)

    def test_directory_symlinks_tracked_modified_and_extra(self) -> None:
        mod = _load()
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            work, bare = _init_repo_and_bare(td, {"real_a/file.txt": "a\n", "real_b/file.txt": "b\n"})
            (work / "dirlink").symlink_to("real_a")
            subprocess.run(["git", "-C", str(work), "add", "dirlink"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(work), "commit", "-m", "add dir symlink"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(bare), "fetch", str(work), "main:main"], check=True, capture_output=True)

            live_dir = td / "live"
            (live_dir / "real_a").mkdir(parents=True)
            (live_dir / "real_b").mkdir(parents=True)
            (live_dir / "real_a" / "file.txt").write_text("a\n", encoding="utf-8")
            (live_dir / "real_b" / "file.txt").write_text("b\n", encoding="utf-8")
            (live_dir / "dirlink").symlink_to("real_a")

            targets = [{"name": "dirsym", "kind": "dir", "repo": "demo", "mirror_dir": str(bare), "live_path": str(live_dir)}]
            # 1. Matching tracked symlink to an existing directory -> clean (not missing).
            rep_ok = mod.run_drift_check(targets, notify=False)
            self.assertTrue(rep_ok["ok"], rep_ok)

            # 2. Extra symlink to an existing directory + repointed tracked dir symlink -> both caught.
            (live_dir / "dirlink").unlink()
            (live_dir / "dirlink").symlink_to("real_b")
            (live_dir / "extra_dirlink").symlink_to("real_a")
            rep_bad = mod.run_drift_check(targets, notify=False)
            self.assertFalse(rep_bad["ok"])
            r0 = rep_bad["results"][0]
            self.assertEqual(r0["modified"], ["dirlink"])
            self.assertEqual(r0["extra"], ["extra_dirlink"])
            self.assertEqual(r0["missing"], [])

    def test_ignore_patterns_require_reason_and_keep_ignored_count(self) -> None:
        mod = _load()
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            _, bare = _init_repo_and_bare(td, {"app.py": "print(1)\n", "tests/test_app.py": "assert True\n"})
            live_dir = td / "live"
            live_dir.mkdir()
            (live_dir / "app.py").write_text("print(1)\n", encoding="utf-8")
            (live_dir / "SOURCE_SHA").write_text("deadbeef\n", encoding="utf-8")
            (live_dir / "provenance.json").write_text("{}\n", encoding="utf-8")
            targets = [{"name": "svc", "kind": "dir", "repo": "demo", "mirror_dir": str(bare), "live_path": str(live_dir)}]

            # Empty reason MUST fail closed (never silently allow unreasoned ignores).
            with self.assertRaises(ValueError):
                mod.run_drift_check(targets, ignore_patterns={"SOURCE_SHA": "   "}, notify=False)

            rep = mod.run_drift_check(
                targets,
                ignore_patterns={"SOURCE_SHA": "deploy stamp", "provenance.json": "deploy stamp", "tests/*": "tests not deployed"},
                notify=False,
            )
            self.assertTrue(rep["ok"], rep)
            r0 = rep["results"][0]
            self.assertEqual(r0["ignored_count"], 3)
            self.assertEqual(r0["modified_count"], 0)
            self.assertEqual(r0["missing_count"], 0)
            self.assertEqual(r0["extra_count"], 0)

            # A modified tracked file MUST NOT be hidden by ignore_patterns.
            (live_dir / "app.py").write_text("print(2)\n", encoding="utf-8")
            rep_mod = mod.run_drift_check(
                targets,
                ignore_patterns={"app.py": "should not hide modified tracked file"},
                notify=False,
            )
            self.assertFalse(rep_mod["ok"])
            self.assertEqual(rep_mod["results"][0]["modified"], ["app.py"])

    def test_late_rollout_vs_unknown_live_drift_and_state_dedup(self) -> None:
        import json
        import os
        import threading
        import time
        from http.server import BaseHTTPRequestHandler, HTTPServer

        mod = _load()
        seen: list[dict] = []

        class _FakeMCP(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                seen.append(json.loads(self.rfile.read(length).decode("utf-8")))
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
            with tempfile.TemporaryDirectory() as tmp:
                td = Path(tmp)
                tok = td / "tok"
                tok.write_text("dummy\n", encoding="utf-8")
                mod.AGILE_MCP_URL = f"http://127.0.0.1:{srv.server_address[1]}/mcp"
                mod.AGILE_TOKEN_FILE = tok
                state_file = td / "state.json"

                work, bare = _init_repo_and_bare(td, {"app.py": "v1\n"})
                old_sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
                # Make a commit merged 10 days ago on main so live at old_sha is a stale rollout (>7d).
                ten_days_ago = str(int(time.time()) - 10 * 86400)
                (work / "app.py").write_text("v2\n", encoding="utf-8")
                env = {**os.environ, "GIT_AUTHOR_DATE": ten_days_ago, "GIT_COMMITTER_DATE": ten_days_ago}
                subprocess.run(["git", "-C", str(work), "add", "app.py"], check=True)
                subprocess.run(["git", "-C", str(work), "commit", "-m", "old merge"], check=True, env=env, capture_output=True)
                subprocess.run(["git", "-C", str(bare), "fetch", str(work), "main:main"], check=True, capture_output=True)

                live_dir = td / "live"
                live_dir.mkdir()
                (live_dir / "app.py").write_text("v1\n", encoding="utf-8")
                (live_dir / "SOURCE_SHA").write_text(f"{old_sha}\n", encoding="utf-8")

                targets = [{"name": "late_svc", "kind": "dir", "repo": "demo", "mirror_dir": str(bare), "live_path": str(live_dir)}]
                ignore = {"SOURCE_SHA": "deploy stamp"}

                # Run 1: late rollout (>7d) goes on stale list, NOT unknown alarm; ok stays True.
                r1 = mod.run_drift_check(targets, ignore_patterns=ignore, stale_rollout_days=7, state_file=state_file, notify=True)
                self.assertTrue(r1["ok"], r1)
                self.assertEqual(r1["drift_count"], 0)
                self.assertEqual(r1["stale_rollout_count"], 1)
                self.assertEqual(r1["results"][0]["drift_kind"], "stale_rollout")
                self.assertEqual({p["params"]["arguments"]["ref_id"] for p in seen}, {"live-drift-stale"})
                self.assertEqual(len(seen), 2)  # neon + hq

                # Run 2: identical state -> deduplicated, ZERO new notifications!
                seen.clear()
                r2 = mod.run_drift_check(targets, ignore_patterns=ignore, stale_rollout_days=7, state_file=state_file, notify=True)
                self.assertEqual(r2["notify_result"], "unchanged")
                self.assertEqual(seen, [])

                # Run 3: corrupt state file MUST fail closed instead of re-sending or overwriting.
                state_file.write_text("{not valid json", encoding="utf-8")
                with self.assertRaises(ValueError):
                    mod.run_drift_check(targets, ignore_patterns=ignore, stale_rollout_days=7, state_file=state_file, notify=True)
                self.assertEqual(seen, [])

                # Restore clean state, then tamper live file -> MUST ring as unknown_live_drift alarm!
                state_file.unlink()
                (live_dir / "app.py").write_text("mystery-unreviewed\n", encoding="utf-8")
                r3 = mod.run_drift_check(targets, ignore_patterns=ignore, stale_rollout_days=7, state_file=state_file, notify=True)
                self.assertFalse(r3["ok"])
                self.assertEqual(r3["drift_count"], 1)
                self.assertEqual(r3["results"][0]["drift_kind"], "unknown_live_drift")
                self.assertEqual({p["params"]["arguments"]["ref_id"] for p in seen}, {"live-drift"})

                # Run 4: deploy main v2 cleanly -> clears alarm and notifies once!
                seen.clear()
                main_sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
                (live_dir / "app.py").write_text("v2\n", encoding="utf-8")
                (live_dir / "SOURCE_SHA").write_text(f"{main_sha}\n", encoding="utf-8")
                r4 = mod.run_drift_check(targets, ignore_patterns=ignore, stale_rollout_days=7, state_file=state_file, notify=True)
                self.assertTrue(r4["ok"])
                self.assertEqual(r4["drift_count"], 0)
                self.assertEqual(len(seen), 2)
                self.assertIn("cleared", seen[0]["params"]["arguments"]["topic"].lower())
        finally:
            srv.shutdown()
            srv.server_close()

    def test_first_parent_merge_age_and_untruncated_signature(self) -> None:
        import os
        import time

        mod = _load()
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            work, bare = _init_repo_and_bare(td, {"app.py": "v1\n"})
            live_base_sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()

            # Create a 14-day-old feature commit, then merge it into main TODAY with --no-ff.
            subprocess.run(["git", "-C", str(work), "checkout", "-b", "old-feat"], check=True, capture_output=True)
            old_ts = str(int(time.time()) - 14 * 86400)
            old_env = {**os.environ, "GIT_AUTHOR_DATE": old_ts, "GIT_COMMITTER_DATE": old_ts}
            (work / "feat.py").write_text("old feat\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(work), "add", "feat.py"], check=True)
            subprocess.run(["git", "-C", str(work), "commit", "-m", "old feat"], check=True, env=old_env, capture_output=True)
            subprocess.run(["git", "-C", str(work), "checkout", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(work), "merge", "--no-ff", "--no-edit", "old-feat"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(bare), "fetch", str(work), "main:main"], check=True, capture_output=True)

            live_dir = td / "live"
            live_dir.mkdir()
            (live_dir / "app.py").write_text("v1\n", encoding="utf-8")
            (live_dir / "SOURCE_SHA").write_text(f"{live_base_sha}\n", encoding="utf-8")
            targets = [{"name": "recent_merge", "kind": "dir", "repo": "demo", "mirror_dir": str(bare), "live_path": str(live_dir)}]
            rep = mod.run_drift_check(targets, ignore_patterns={"SOURCE_SHA": "deploy stamp"}, stale_rollout_days=7, notify=False)
            self.assertEqual(rep["results"][0]["drift_kind"], "recent_rollout_pending", rep["results"][0])
            self.assertLess(rep["results"][0]["oldest_unreleased_days"], 1.0)

            # Truncated report samples MUST NOT collapse distinct drift states into the same dedup signature.
            (live_dir / "a.txt").write_text("x\n", encoding="utf-8")
            (live_dir / "b.txt").write_text("x\n", encoding="utf-8")
            r_b = mod.run_drift_check(targets, max_sample_paths=1, notify=False)
            sig_b = mod._signature_for(r_b["results"])
            (live_dir / "b.txt").rename(live_dir / "c.txt")
            r_c = mod.run_drift_check(targets, max_sample_paths=1, notify=False)
            sig_c = mod._signature_for(r_c["results"])
            self.assertTrue(r_b["results"][0]["truncated"])
            self.assertNotEqual(sig_b, sig_c)

    def test_content_hash_in_signature_and_per_recipient_dedup(self) -> None:
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        mod = _load()
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            _, bare = _init_repo_and_bare(td, {"app.py": "base\n"})
            live_dir = td / "live"
            live_dir.mkdir()
            (live_dir / "app.py").write_text("v1-tampered\n", encoding="utf-8")
            targets = [
                {"name": "svc", "kind": "dir", "repo": "demo", "mirror_dir": str(bare), "live_path": str(live_dir)},
                {"name": "f:app", "kind": "file", "repo": "demo", "mirror_dir": str(bare), "repo_path": "app.py", "live_path": str(live_dir / "app.py")},
            ]
            r1 = mod.run_drift_check(targets, notify=False)
            sig1 = mod._signature_for(r1["results"])
            (live_dir / "app.py").write_text("v2-tampered-again\n", encoding="utf-8")
            r2 = mod.run_drift_check(targets, notify=False)
            sig2 = mod._signature_for(r2["results"])
            self.assertNotEqual(sig1, sig2)

            # Per-recipient delivery state: neon succeeds, hq fails -> Run 2 retries ONLY hq!
            seen: list[tuple[str, str]] = []
            fail_hq = True

            class _FakeMCP(BaseHTTPRequestHandler):
                def do_POST(self):
                    length = int(self.headers.get("Content-Length") or "0")
                    payload = json.loads(self.rfile.read(length).decode("utf-8"))
                    rcpt = payload["params"]["arguments"]["recipient"]
                    topic = payload["params"]["arguments"]["topic"]
                    seen.append((rcpt, topic))
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    if rcpt == "hq" and fail_hq:
                        self.wfile.write(b'{"jsonrpc":"2.0","id":1,"result":{"content":[],"isError":true}}')
                    else:
                        self.wfile.write(b'{"jsonrpc":"2.0","id":1,"result":{"content":[],"isError":false}}')

                def log_message(self, *_a):
                    pass

            srv = HTTPServer(("127.0.0.1", 0), _FakeMCP)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                tok = td / "tok"
                tok.write_text("dummy\n", encoding="utf-8")
                mod.AGILE_MCP_URL = f"http://127.0.0.1:{srv.server_address[1]}/mcp"
                mod.AGILE_TOKEN_FILE = tok
                state_file = td / "state.json"

                mod.run_drift_check(targets[:1], state_file=state_file, notify=True)
                self.assertEqual([r for r, _ in seen], ["neon", "hq"])
                seen.clear()

                # Run 2: hq still failing -> MUST NOT re-send to neon!
                mod.run_drift_check(targets[:1], state_file=state_file, notify=True)
                self.assertEqual([r for r, _ in seen], ["hq"])
                seen.clear()

                # Run 3: hq recovers -> hq gets alert once, neon gets nothing.
                fail_hq = False
                mod.run_drift_check(targets[:1], state_file=state_file, notify=True)
                self.assertEqual([r for r, _ in seen], ["hq"])
                seen.clear()

                # Run 4: drift clears -> BOTH get cleared notice once.
                (live_dir / "app.py").write_text("base\n", encoding="utf-8")
                mod.run_drift_check(targets[:1], state_file=state_file, notify=True)
                self.assertEqual([r for r, _ in seen], ["neon", "hq"])
                self.assertTrue(all("cleared" in tp.lower() for _, tp in seen))
            finally:
                srv.shutdown()
                srv.server_close()

    def test_ignored_new_main_file_and_exact_threshold_no_early_round(self) -> None:
        import os
        import time

        mod = _load()
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            work, bare = _init_repo_and_bare(td, {"base.py": "base\n"})
            anc_sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
            # Main adds app.py seven days minus 300s ago.
            almost_seven_days = str(int(time.time()) - (7 * 86400 - 300))
            env = {**os.environ, "GIT_AUTHOR_DATE": almost_seven_days, "GIT_COMMITTER_DATE": almost_seven_days}
            (work / "app.py").write_text("tracked\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(work), "add", "app.py"], check=True)
            subprocess.run(["git", "-C", str(work), "commit", "-m", "add app"], check=True, env=env, capture_output=True)
            subprocess.run(["git", "-C", str(bare), "fetch", str(work), "main:main"], check=True, capture_output=True)

            live_dir = td / "live"
            live_dir.mkdir()
            (live_dir / "base.py").write_text("base\n", encoding="utf-8")
            (live_dir / "SOURCE_SHA").write_text(f"{anc_sha}\n", encoding="utf-8")
            targets = [{"name": "svc", "kind": "dir", "repo": "demo", "mirror_dir": str(bare), "live_path": str(live_dir)}]

            # 7d - 300s MUST stay recent_rollout_pending, NOT rounded up to stale_rollout!
            r_recent = mod.run_drift_check(targets, ignore_patterns={"SOURCE_SHA": "deploy stamp"}, stale_rollout_days=7, notify=False)
            self.assertEqual(r_recent["results"][0]["drift_kind"], "recent_rollout_pending", r_recent["results"][0])

            # Live adds unexpected app.py matching an ignore pattern -> MUST be unknown_live_drift (never silenced)!
            (live_dir / "app.py").write_text("tampered\n", encoding="utf-8")
            r_tampered = mod.run_drift_check(
                targets,
                ignore_patterns={"SOURCE_SHA": "deploy stamp", "app.py": "must not silence tracked main file"},
                stale_rollout_days=7,
                notify=False,
            )
            self.assertFalse(r_tampered["ok"])
            self.assertEqual(r_tampered["results"][0]["drift_kind"], "unknown_live_drift", r_tampered["results"][0])

    def test_ancestor_deleted_file_modified_and_error_sig_ignores_main_sha(self) -> None:
        mod = _load()
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            work, bare = _init_repo_and_bare(td, {"old.py": "orig\n", "README.md": "v1\n"})
            anc_sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
            (work / "old.py").unlink()
            subprocess.run(["git", "-C", str(work), "add", "-u"], check=True)
            subprocess.run(["git", "-C", str(work), "commit", "-m", "delete old.py"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(bare), "fetch", str(work), "main:main"], check=True, capture_output=True)

            live_dir = td / anc_sha[:12]
            live_dir.mkdir()
            (live_dir / "README.md").write_text("v1\n", encoding="utf-8")
            (live_dir / "old.py").write_text("MODIFIED\n", encoding="utf-8")
            rep = mod.run_drift_check(
                [{"name": "svc", "kind": "dir", "repo": "demo", "mirror_dir": str(bare), "live_path": str(live_dir)}],
                ignore_patterns={"old.py": "optional file"},
                notify=False,
            )
            self.assertFalse(rep["ok"], rep)
            self.assertEqual(rep["drift_count"], 1)
            self.assertIn("old.py", rep["results"][0]["extra"])

            # Error rows MUST NOT retrigger solely because main_sha moved on an unrelated README commit.
            t_err = [{"name": "missing_script", "kind": "file", "repo": "demo", "mirror_dir": str(bare), "repo_path": "nope.sh", "live_path": str(live_dir / "README.md")}]
            r_before = mod.run_drift_check(t_err, notify=False)
            (work / "README.md").write_text("v2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(work), "add", "README.md"], check=True)
            subprocess.run(["git", "-C", str(work), "commit", "-m", "unrelated"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(bare), "fetch", str(work), "main:main"], check=True, capture_output=True)
            r_after = mod.run_drift_check(t_err, notify=False)
            self.assertEqual(mod._signature_for(r_before["results"]), mod._signature_for(r_after["results"]))

            # Same rule for single-file modified alarm across unrelated README commit on main.
            t_file = [{"name": "f_old", "kind": "file", "repo": "demo", "mirror_dir": str(bare), "repo_path": "README.md", "live_path": str(live_dir / "README.md")}]
            f1 = mod.run_drift_check(t_file, notify=False)
            (work / "extra.md").write_text("unrelated\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(work), "add", "extra.md"], check=True)
            subprocess.run(["git", "-C", str(work), "commit", "-m", "unrelated 2"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(bare), "fetch", str(work), "main:main"], check=True, capture_output=True)
            f2 = mod.run_drift_check(t_file, notify=False)
            self.assertEqual(mod._signature_for(f1["results"]), mod._signature_for(f2["results"]))

            # Ignored ancestor-extra file whose bytes MATCH main exactly stays recent_rollout_pending.
            (work / "stamp.txt").write_text("gen\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(work), "add", "stamp.txt"], check=True)
            subprocess.run(["git", "-C", str(work), "commit", "-m", "add stamp"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(bare), "fetch", str(work), "main:main"], check=True, capture_output=True)
            live2 = td / "live2"
            live2.mkdir()
            (live2 / "SOURCE_SHA").write_text(f"{anc_sha}\n", encoding="utf-8")
            (live2 / "old.py").write_text("orig\n", encoding="utf-8")
            (live2 / "README.md").write_text("v1\n", encoding="utf-8")
            (live2 / "stamp.txt").write_text("gen\n", encoding="utf-8")
            r_match = mod.run_drift_check(
                [{"name": "svc2", "kind": "dir", "repo": "demo", "mirror_dir": str(bare), "live_path": str(live2)}],
                ignore_patterns={"SOURCE_SHA": "deploy stamp", "stamp.txt": "generated"},
                stale_rollout_days=7,
                notify=False,
            )
            self.assertEqual(r_match["results"][0]["drift_kind"], "recent_rollout_pending", r_match["results"][0])

    def test_hex_tag_spoof_and_malformed_state_maps_fail_closed(self) -> None:
        import json

        mod = _load()
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            work, bare = _init_repo_and_bare(td, {"base.py": "v1\n"})
            anc_sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
            # Create a hex-named git tag pointing to ancestor whose hash does NOT start with "deadbeef".
            subprocess.run(["git", "-C", str(work), "tag", "deadbeef", anc_sha], check=True)
            (work / "new.py").write_text("v2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(work), "add", "new.py"], check=True)
            subprocess.run(["git", "-C", str(work), "commit", "-m", "advance"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(bare), "fetch", "--tags", str(work), "main:main"], check=True, capture_output=True)

            live_dir = td / "live"
            live_dir.mkdir()
            (live_dir / "base.py").write_text("v1\n", encoding="utf-8")
            (live_dir / "SOURCE_SHA").write_text("deadbeef\n", encoding="utf-8")
            rep = mod.run_drift_check(
                [{"name": "svc", "kind": "dir", "repo": "demo", "mirror_dir": str(bare), "live_path": str(live_dir)}],
                ignore_patterns={"SOURCE_SHA": "deploy stamp"},
                notify=False,
            )
            self.assertFalse(rep["ok"], rep)
            self.assertEqual(rep["results"][0]["drift_kind"], "unknown_live_drift", rep["results"][0])

            # Malformed alarm_sigs (list instead of dict) MUST fail closed instead of silently resetting state.
            state_file = td / "state.json"
            bad_payload = json.dumps({"alarm_sigs": ["neon", "hq"], "stale_sigs": {}})
            state_file.write_text(bad_payload, encoding="utf-8")
            with self.assertRaises(ValueError):
                mod.run_drift_check([], state_file=state_file, notify=True)
            self.assertEqual(state_file.read_text(encoding="utf-8"), bad_payload)


if __name__ == "__main__":
    unittest.main()
