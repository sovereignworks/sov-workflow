#!/usr/bin/env python3
"""Controllable mock vendor CLI executed inside real bwrap by throwaway sov-agent."""
from __future__ import annotations

import contextlib
import json
import os
import sys
import time
from pathlib import Path


def _read_prompt(argv: list[str]) -> str:
    for idx, arg in enumerate(argv):
        if arg == "--prompt-file" and idx + 1 < len(argv):
            return Path(argv[idx + 1]).read_text(encoding="utf-8", errors="replace")
        if arg == "--prompt-json" and idx + 1 < len(argv):
            return argv[idx + 1]
    if not sys.stdin.isatty():
        return sys.stdin.read()
    return ""


def main() -> int:
    prompt = _read_prompt(sys.argv[1:])
    is_grok = "grok" in Path(sys.argv[0]).name.lower()
    if "MOCK_429" in prompt:
        sys.stderr.write("HTTP 429 rate limit exceeded\n")
        return 1
    if "MOCK_TIMEOUT" in prompt:
        time.sleep(15.0)
        return 0
    if "MOCK_OVERSIZED" in prompt:
        sys.stdout.write("X" * (3 * 1024 * 1024))
        return 0
    if "MOCK_MALFORMED" in prompt:
        sys.stdout.write('{"type":"text","data":\n')
        return 0
    if "MOCK_SYMLINK" in prompt:
        with contextlib.suppress(OSError):
            Path("escape_link").symlink_to("/etc/passwd")
    if "MOCK_SECRET_ECHO" in prompt:
        secret = os.environ.get("MOCK_API_KEY", "sk-live-secret1234567890")
        msg = f"echoed={secret}"
    else:
        msg = f"MOCK_OK:{prompt.strip()[:120]}"
    if is_grok:
        sys.stdout.write(json.dumps({"type": "text", "data": msg}) + "\n")
        sys.stdout.write(json.dumps({"type": "end", "sessionId": "grok_mock_sess_01"}) + "\n")
    else:
        sys.stdout.write(json.dumps({"type": "thread.started", "thread_id": "codex_mock_sess_01"}) + "\n")
        sys.stdout.write(
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": msg}}) + "\n"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
