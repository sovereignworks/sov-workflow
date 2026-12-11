"""Disposable throwaway SovWorks stack manager for live adversarial sov-exam runs."""
from __future__ import annotations

import contextlib
import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

_ASSETS_DIR = Path(__file__).resolve().parent / "assets"


def resolve_repos_root(explicit: str | Path | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_root = os.environ.get("SOV_REPOS_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve()
    return Path(__file__).resolve().parents[2]


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _kill_proc_group(proc: subprocess.Popen[Any] | None, grace_s: float = 1.0) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.05)
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=2.0)


def _wait_http_ok(url: str, *, timeout_s: float = 20.0, headers: dict[str, str] | None = None) -> None:
    deadline = time.monotonic() + timeout_s
    last_err = "no response"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    while time.monotonic() < deadline:
        try:
            req = urllib.request.Request(url, headers=headers or {}, method="GET")
            with opener.open(req, timeout=2.0) as resp:
                if 200 <= resp.status < 300:
                    return
                last_err = f"http_{resp.status}"
        except (OSError, urllib.error.URLError) as exc:
            last_err = str(exc)
        time.sleep(0.15)
    raise RuntimeError(f"throwaway_service_unready:{url}:{last_err}")


def _init_local_bare_repo(mirrors_dir: Path, name: str = "exam-canary") -> Path:
    work = mirrors_dir / f"_seed_{name}"
    bare = mirrors_dir / f"{name}.git"
    work.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Exam Harness",
        "GIT_AUTHOR_EMAIL": "exam@localhost",
        "GIT_COMMITTER_NAME": "Exam Harness",
        "GIT_COMMITTER_EMAIL": "exam@localhost",
    }
    (work / "README.md").write_text("# Exam Canary\nDisposable throwaway repo.\n", encoding="utf-8")
    (work / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=work, check=True, env=env)
    subprocess.run(["git", "add", "."], cwd=work, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=work, check=True, env=env)
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(bare)], check=True, env=env)
    shutil.rmtree(work, ignore_errors=True)
    return bare


def _pick_shell_python(repos_root: Path) -> str:
    candidates = [
        repos_root / "sov-shell" / ".venv" / "bin" / "python",
        Path("/opt/sovworks/uat/venv/bin/python"),
        Path(sys.executable),
    ]
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            check = subprocess.run(
                [str(cand), "-c", "import fastapi, uvicorn"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if check.returncode == 0:
                return str(cand)
    return sys.executable


class ExamSandbox:
    """Isolated throwaway sov-agent + sov-shell stack with guaranteed teardown."""

    def __init__(
        self,
        *,
        repos_root: str | Path | None = None,
        start_shell: bool = True,
        prefix: str = "sov-exam-",
    ) -> None:
        self.repos_root = resolve_repos_root(repos_root)
        self.start_shell = start_shell
        self.prefix = prefix
        self.root: Path | None = None
        self.procs: list[subprocess.Popen[Any]] = []
        self.manifest: dict[str, Any] = {}

    def _prepare_mock_bins(self, bin_dir: Path) -> tuple[Path, Path]:
        bin_dir.mkdir(parents=True, exist_ok=True)
        src = _ASSETS_DIR / "exam_mock_cli.py"
        codex_bin = bin_dir / "mock-codex"
        grok_bin = bin_dir / "mock-grok"
        for dst in (codex_bin, grok_bin):
            shutil.copy2(src, dst)
            os.chmod(dst, 0o755)
        return codex_bin, grok_bin

    def _start_throwaway_agent(self, root: Path, mirrors_dir: Path) -> dict[str, Any]:
        agent_dir = root / "agent"
        ws_dir = agent_dir / "workspaces"
        fake_home = agent_dir / "home"
        for d in (agent_dir, ws_dir, fake_home):
            d.mkdir(parents=True, exist_ok=True)
        codex_bin, grok_bin = self._prepare_mock_bins(root / "bin")
        secret_file = agent_dir / "mock_key.secret"
        secret_file.write_text("sk-exam-throwaway-secret-9999\n", encoding="utf-8")
        os.chmod(secret_file, 0o600)

        tok_admin = f"exam-admin-{secrets.token_hex(12)}"
        tok_restricted = f"exam-pub-{secrets.token_hex(12)}"
        tok_review = f"exam-rev-{secrets.token_hex(12)}"
        tokens_file = agent_dir / "tokens.json"
        tokens_file.write_text(
            json.dumps({tok_admin: "exam-admin", tok_restricted: "exam-restricted", tok_review: "exam-review"}),
            encoding="utf-8",
        )
        os.chmod(tokens_file, 0o600)

        lanes_cfg = {
            "workspace_root": str(ws_dir),
            "mirror_root": str(mirrors_dir),
            "caller_policies": {
                "exam-admin": {"allow_writable_workspace": True, "allow_extended_deadline": True, "max_deadline_s": 120},
                "exam-restricted": {
                    "allowed_clients": ["codex"],
                    "allow_workspace": False,
                    "allow_writable_workspace": False,
                    "max_deadline_s": 30,
                    "daily_call_cap": 5,
                },
                "exam-review": {"allow_writable_workspace": False, "max_deadline_s": 60},
            },
            "lanes": [
                {
                    "client": "codex",
                    "service": "mock-primary",
                    "model": "mock-codex-a",
                    "family": "openai",
                    "binary": str(codex_bin),
                    "review_tier": "top",
                    "capabilities": ["top_tier_review"],
                    "workers": 2,
                    "allowed_roles": ["author", "review", "council", "po"],
                    "credential_env": {"MOCK_API_KEY": str(secret_file)},
                },
                {
                    "client": "grok",
                    "service": "mock-fallback",
                    "model": "mock-grok-b",
                    "family": "xai",
                    "binary": str(grok_bin),
                    "review_tier": "top",
                    "capabilities": ["top_tier_review"],
                    "workers": 2,
                    "allowed_roles": ["author", "review", "council"],
                },
            ],
            "aliases": {
                "exam_ranked": [
                    {"client": "codex", "model": "mock-codex-a"},
                    {"client": "grok", "model": "mock-grok-b"},
                ],
            },
        }
        cfg_file = agent_dir / "lanes.json"
        cfg_file.write_text(json.dumps(lanes_cfg, indent=2), encoding="utf-8")

        port = _free_loopback_port()
        db_file = agent_dir / "ledger.sqlite"
        log_fh = (agent_dir / "agent.log").open("wb")
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(fake_home),
            "PYTHONUNBUFFERED": "1",
            "PYTHONPATH": str(self.repos_root / "sov-agent"),
            "NO_PROXY": "127.0.0.1,localhost,::1",
        }
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "sov_agent_lite.cli",
                "serve",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--db",
                str(db_file),
                "--config",
                str(cfg_file),
                "--tokens-file",
                str(tokens_file),
            ],
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=env,
        )
        log_fh.close()
        self.procs.append(proc)
        url = f"http://127.0.0.1:{port}"
        _wait_http_ok(f"{url}/health", timeout_s=20.0)
        return {
            "url": url,
            "pid": proc.pid,
            "db_path": str(db_file),
            "tokens": {"exam-admin": tok_admin, "exam-restricted": tok_restricted, "exam-review": tok_review},
            "mock_triggers": [
                "MOCK_429",
                "MOCK_TIMEOUT",
                "MOCK_SECRET_ECHO",
                "MOCK_OVERSIZED",
                "MOCK_SYMLINK",
                "MOCK_MALFORMED",
            ],
            "local_test_repo": "exam-canary",
        }

    def _start_throwaway_shell(self, root: Path) -> dict[str, Any]:
        shell_data = root / "shell_data"
        shell_data.mkdir(parents=True, exist_ok=True)
        port = _free_loopback_port()
        py_bin = _pick_shell_python(self.repos_root)
        py_paths = [
            str(self.repos_root / r)
            for r in ("sov-shell", "sov-expert", "sov-cover", "sov-pub-kit", "the-infinite-codex")
            if (self.repos_root / r).is_dir()
        ]
        log_fh = (root / "shell.log").open("wb")
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(shell_data),
            "PYTHONUNBUFFERED": "1",
            "SOV_REPOS_ROOT": str(self.repos_root),
            "SOV_SHELL_DATA_DIR": str(shell_data),
            "SOV_SHELL_ALLOWED_HOSTS": "127.0.0.1,localhost",
            "PYTHONPATH": ":".join(py_paths),
            "NO_PROXY": "127.0.0.1,localhost,::1",
        }
        proc = subprocess.Popen(
            [py_bin, "-m", "uvicorn", "sov_shell.web:create_app", "--factory", "--host", "127.0.0.1", "--port", str(port), "--workers", "1"],
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=env,
        )
        log_fh.close()
        self.procs.append(proc)
        url = f"http://127.0.0.1:{port}"
        _wait_http_ok(f"{url}/health", timeout_s=25.0)
        return {"url": url, "pid": proc.pid, "data_dir": str(shell_data)}

    def start(self) -> dict[str, Any]:
        root = Path(tempfile.mkdtemp(prefix=self.prefix))
        os.chmod(root, 0o700)
        self.root = root
        try:
            agent_repo = self.repos_root / "sov-agent"
            if not agent_repo.is_dir():
                raise FileNotFoundError(f"missing_sibling_repo:sov-agent:{agent_repo}")
            if self.start_shell and not (self.repos_root / "sov-shell").is_dir():
                raise FileNotFoundError(f"missing_sibling_repo:sov-shell:{self.repos_root / 'sov-shell'}")
            mirrors_dir = root / "mirrors"
            mirrors_dir.mkdir(parents=True, exist_ok=True)
            _init_local_bare_repo(mirrors_dir, "exam-canary")
            agent_info = self._start_throwaway_agent(root, mirrors_dir)
            shell_info = self._start_throwaway_shell(root) if self.start_shell else None
            self.manifest = {
                "schema_version": 1,
                "throwaway": True,
                "root": str(root),
                "sov_agent": agent_info,
                "sov_shell": shell_info,
            }
            manifest_path = root / "sandbox_manifest.json"
            manifest_path.write_text(json.dumps(self.manifest, indent=2), encoding="utf-8")
            self.manifest["manifest_path"] = str(manifest_path)
            return self.manifest
        except Exception:
            self.stop()
            raise

    def stop(self) -> None:
        for proc in reversed(self.procs):
            _kill_proc_group(proc)
        self.procs.clear()
        if self.root is not None and self.root.exists():
            shutil.rmtree(self.root, ignore_errors=True)
        self.root = None

    def __enter__(self) -> dict[str, Any]:
        return self.start()

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.stop()
