"""Rollout age, ignore-pattern, signature, and state-file fail-closed tests for sov-live-drift-check."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.test_live_drift_check import _init_repo_and_bare, _load


class TestLiveDriftCheckRollout(unittest.TestCase):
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

    def test_expected_main_hash_change_updates_signature(self) -> None:
        mod = _load()
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            work, bare = _init_repo_and_bare(td, {"app.py": "v1\n"})
            live_dir = td / "live"
            live_dir.mkdir()
            (live_dir / "app.py").write_text("other\n", encoding="utf-8")
            t_dir = [{"name": "d", "kind": "dir", "repo": "demo", "mirror_dir": str(bare), "live_path": str(live_dir)}]
            t_file = [{"name": "f", "kind": "file", "repo": "demo", "mirror_dir": str(bare), "repo_path": "app.py", "live_path": str(live_dir / "app.py")}]
            d1 = mod._signature_for(mod.run_drift_check(t_dir, notify=False)["results"])
            f1 = mod._signature_for(mod.run_drift_check(t_file, notify=False)["results"])
            (work / "app.py").write_text("v2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(work), "add", "app.py"], check=True)
            subprocess.run(["git", "-C", str(work), "commit", "-m", "main changes drifted file"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(bare), "fetch", str(work), "main:main"], check=True, capture_output=True)
            d2 = mod._signature_for(mod.run_drift_check(t_dir, notify=False)["results"])
            f2 = mod._signature_for(mod.run_drift_check(t_file, notify=False)["results"])
            self.assertNotEqual(d1, d2)
            self.assertNotEqual(f1, f2)


if __name__ == "__main__":
    unittest.main()
