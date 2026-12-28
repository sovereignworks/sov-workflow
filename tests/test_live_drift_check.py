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


if __name__ == "__main__":
    unittest.main()
