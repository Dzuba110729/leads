"""Explicit neutral subscription probe; never imports/starts the bot.

Run intentionally outside pytest: .venv/bin/python scripts/codex_smoke.py
No auth file is read by this script. CLI owns subscription authentication.
"""
from pathlib import Path
import json
import sys
import tempfile
import threading
import time
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import codex_cli


def main():
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="og1-codex-auth-probe-") as tmp:
        rc, out, err = codex_cli._run(
            [codex_cli._binary(), "-c", 'model_provider="openai"',
             "-c", 'forced_login_method="chatgpt"', "login", "status"],
            b"", Path(tmp), codex_cli._env(), time.monotonic()+15, threading.Event())
    chatgpt_auth = rc == 0 and b"logged in using chatgpt" in (out + err).lower()
    if not chatgpt_auth:
        print(json.dumps({"ok": False, "error": "CLI did not confirm ChatGPT authentication"}))
        raise SystemExit(1)
    schema = {"type": "object", "properties": {"status": {"type": "string", "enum": ["ok"]}}, "required": ["status"], "additionalProperties": False}
    answer = codex_cli.call_json('Return {"status":"ok"} for the neutral connectivity probe.', "neutral connectivity probe", schema, timeout=60)
    print(json.dumps({"ok": answer == {"status": "ok"}, "elapsed_seconds": round(time.monotonic()-start, 3), "requested_model": codex_cli.CONFIG.codex_model, "provider": "openai", "auth_confirmed_by_cli": "chatgpt", "cli_version": codex_cli.CLI_VERSION, "answer": answer, "error": codex_cli.describe_last_error()}, ensure_ascii=False))
    raise SystemExit(0 if answer == {"status": "ok"} else 1)


if __name__ == "__main__":
    main()
