"""Real PostgreSQL 17 SIGKILL crash-recovery integration test for DBOS Transact."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

_WORKER_CODE = r"""
import json, os, sys, time
from pathlib import Path
from dbos import DBOS
from sov_workflow.runtime import launch_service_dbos, enqueue_partitioned, make_queue

mode = sys.argv[1]
dsn_file = sys.argv[2]
schema = sys.argv[3]
marker_dir = Path(sys.argv[4])
wf_id = sys.argv[5]

Q_NAME = "crash_test_q"

@DBOS.step()
def step_one(tag: str) -> dict:
    with (marker_dir / "step1.log").open("a", encoding="utf-8") as fh:
        fh.write(f"{os.getpid()}:{tag}\n")
    return {"step": 1, "tag": tag}

@DBOS.step()
def step_two(prev: dict) -> dict:
    if (marker_dir / "pause_before_step2").exists():
        (marker_dir / "ready_to_kill").write_text("1", encoding="utf-8")
        time.sleep(30.0)
    with (marker_dir / "step2.log").open("a", encoding="utf-8") as fh:
        fh.write(f"{os.getpid()}:{prev['tag']}\n")
    return {"step": 2, "from": prev["step"]}

@DBOS.workflow()
def crash_demo_workflow(tag: str) -> dict:
    r1 = step_one(tag)
    r2 = step_two(r1)
    return {"ok": True, "r1": r1, "r2": r2}

rt = launch_service_dbos("sov-crash-test", dsn_file=dsn_file, schema=schema, app_version="crash-v1")
make_queue(Q_NAME, partition_concurrency=1)
try:
    if mode == "start":
        h = enqueue_partitioned(Q_NAME, crash_demo_workflow, "codex-sprint", partition_key="CODEX", workflow_id=wf_id)
        h.get_result()
    elif mode == "recover":
        res = DBOS.retrieve_workflow(wf_id).get_result()
        print(json.dumps(res))
finally:
    rt.shutdown()
"""


class PG17CrashRecoveryTest(unittest.TestCase):
    def test_sigkill_mid_workflow_recovers_without_reexecuting_step_one(self) -> None:
        dsn_file = os.environ.get("SOV_WF_TEST_DSN_FILE", "/etc/sovworks/wf_test_dsn")
        if not os.path.isfile(dsn_file) or not os.access(dsn_file, os.R_OK):
            self.skipTest(f"PG17 test DSN file not readable: {dsn_file}")

        schema = f"wf_crash_{os.getpid()}_{int(time.time())}"
        wf_id = f"crash_wf_{os.getpid()}_{int(time.time())}"
        with tempfile.TemporaryDirectory() as tmp:
            mdir = Path(tmp)
            (mdir / "pause_before_step2").write_text("1", encoding="utf-8")
            env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}

            proc1 = subprocess.Popen(
                [sys.executable, "-c", _WORKER_CODE, "start", dsn_file, schema, str(mdir), wf_id],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 20.0
                while time.monotonic() < deadline and not (mdir / "ready_to_kill").exists():
                    if proc1.poll() is not None:
                        _, err = proc1.communicate(timeout=5)
                        self.fail(f"worker1 exited prematurely ({proc1.returncode}): {err}")
                    time.sleep(0.1)
                self.assertTrue((mdir / "ready_to_kill").exists(), "step_one did not finish before kill timeout")
                # Hard crash worker 1 right after step_one committed to PG17!
                os.kill(proc1.pid, signal.SIGKILL)
                proc1.wait(timeout=10)
            finally:
                if proc1.poll() is None:
                    proc1.kill()
                    proc1.wait(timeout=5)
                if proc1.stdout is not None:
                    proc1.stdout.close()
                if proc1.stderr is not None:
                    proc1.stderr.close()

            # Remove pause flag and start fresh Worker 2 against PG17!
            (mdir / "pause_before_step2").unlink(missing_ok=True)
            proc2 = subprocess.run(
                [sys.executable, "-c", _WORKER_CODE, "recover", dsn_file, schema, str(mdir), wf_id],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc2.returncode, 0, f"worker2 failed: {proc2.stderr}")
            last_line = [ln for ln in proc2.stdout.splitlines() if ln.strip()][-1]
            res = json.loads(last_line)
            self.assertTrue(res["ok"])
            self.assertEqual(res["r2"]["step"], 2)

            step1_runs = (mdir / "step1.log").read_text(encoding="utf-8").strip().splitlines()
            step2_runs = (mdir / "step2.log").read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(step1_runs), 1, f"step_one MUST NOT re-execute on recovery! got: {step1_runs}")
            self.assertEqual(len(step2_runs), 1, f"step_two must run once in recovered worker! got: {step2_runs}")


if __name__ == "__main__":
    unittest.main()
