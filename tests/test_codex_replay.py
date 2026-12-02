"""Safety gates for explicit replay; ordinary tests never spend subscription calls."""
import os
from pathlib import Path
import socket
import sys

import pytest

from scripts import codex_replay as replay


def test_replay_requires_explicit_optin_before_environment_or_imports(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["codex_replay.py"])
    monkeypatch.setattr(replay, "isolate", lambda *a: pytest.fail("isolation reached without opt-in"))
    with pytest.raises(SystemExit) as exc:
        replay.main()
    assert exc.value.code == 2


def test_replay_environment_and_audit_contain_external_actions(tmp_path, monkeypatch):
    # Capture the permanent audit hook; don't install it in the test process.
    hooks = []
    monkeypatch.setattr(sys, "addaudithook", hooks.append)
    monkeypatch.setattr(os, "environ", {"OPENAI_API_KEY": "fake-key", "ANTHROPIC_API_KEY": "fake-key",
        "TG_STRING_SESSION": "fake-session", "CUSTOM_SECRET": "fake-secret", "HTTPS_PROXY": "fake-proxy"})
    for attr in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, attr, getattr(socket.socket, attr))
    monkeypatch.setattr(socket, "create_connection", socket.create_connection)
    binary = tmp_path / "codex"
    subscription = tmp_path / "subscription"
    replay.isolate(tmp_path, binary, subscription)
    assert os.environ["DB_PATH"] == str(tmp_path / "replay.db")
    assert os.environ["DRY_RUN"] == "0"
    assert all(os.environ[k] == "codex_cli" for k in ("LLM_BACKEND", "CATCHER_LLM_BACKEND", "AGENT_LLM_BACKEND"))
    assert os.environ["CODEX_SUBSCRIPTION_HOME"] == str(subscription)
    assert not any(v.startswith("fake-") for v in os.environ.values())
    assert not any(os.environ.get(k) for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "TG_STRING_SESSION", "VK_ACCESS_TOKEN", "MEGABITRA_API_KEY", "BOT_TOKEN"))
    assert all(not os.environ.get(k) for k in ("GOOGLE_OAUTH_CLIENT_FILE", "GOOGLE_SERVICE_ACCOUNT_FILE", "OPERATOR_CHAT"))
    with pytest.raises(AssertionError): socket.create_connection(("example.invalid", 443))
    audit = hooks[0]
    audit("sqlite3.connect", (tmp_path / "replay.db",))
    audit("subprocess.Popen", (binary, [str(binary), "--version"], tmp_path, {}))
    for event, args in [("sqlite3.connect", (replay.ROOT / "og1_leads.db",)),
                        ("subprocess.Popen", ("/bin/sh", ["sh"], tmp_path, {})),
                        ("subprocess.Popen", (binary, [str(binary)], replay.ROOT, {})),
                        ("os.system", ("echo forbidden",))]:
        with pytest.raises(AssertionError): audit(event, args)


def test_replay_does_not_report_success_for_incomplete_run(tmp_path):
    # A script/setup failure after a partial successful call must never imply GO.
    obj = replay.Replay.__new__(replay.Replay)
    obj.output = tmp_path / "report.json"
    obj.report = {"checks": {"one_check": True}, "parts": ["sales", "agent"],
                  "completed_parts": ["sales"], "real_model_calls": [{"type": "guard", "seconds": 1}]}
    obj.finish()
    assert not obj.report["automated_checks_passed"]


def test_replay_budget_fails_closed_before_transport(tmp_path):
    import codex_cli
    import catcher_pipeline
    import threading
    obj = replay.Replay.__new__(replay.Replay)
    obj.c, obj.cp, obj.lock, obj.budget = codex_cli, catcher_pipeline, threading.Lock(), 1
    obj.recordings = None
    obj.report = {"real_model_calls": [{"type": "guard"}]}
    obj.infer = lambda *a: pytest.fail("budget exhausted but transport reached")
    with pytest.raises(codex_cli.CodexFailure) as exc:
        obj.measured("standing", "input", codex_cli.TEXT_SCHEMA, None, "live", 30, threading.Event())
    assert exc.value.error.code == "budget"


def test_report_recovery_requires_exact_input_and_never_live_fallback():
    import codex_cli
    import catcher_pipeline
    import threading
    import hashlib
    import json
    obj = replay.Replay.__new__(replay.Replay)
    obj.c, obj.cp, obj.lock = codex_cli, catcher_pipeline, threading.Lock()
    obj.recordings = [{"type": "text", "input": "exact", "answer": {"text": "recorded"},
        "standing_sha256": hashlib.sha256(b"standing").hexdigest(),
        "boundary_sha256": hashlib.sha256(codex_cli._BOUNDARY.encode()).hexdigest(),
        "schema_sha256": hashlib.sha256(json.dumps(codex_cli.TEXT_SCHEMA, sort_keys=True).encode()).hexdigest(),
        "model_requested": codex_cli.CONFIG.codex_model, "reasoning_effort": codex_cli.CONFIG.codex_reasoning_effort,
        "cli_version": codex_cli.CLI_VERSION, "priority": "live"}]
    obj.infer = lambda *a: pytest.fail("recovery invoked live inference")
    args = (codex_cli.TEXT_SCHEMA, None, "live", 30, threading.Event())
    with pytest.raises(AssertionError, match="No exact recorded"):
        obj.measured("standing", "different", *args)
    with pytest.raises(AssertionError, match="No exact recorded"):
        obj.measured("CHANGED standing instructions", "exact", *args)
    with pytest.raises(AssertionError, match="No exact recorded"):
        obj.measured("standing", "exact", codex_cli.TEXT_SCHEMA, "OTHER-model", "live", 30, threading.Event())
    stored_boundary = obj.recordings[0]["boundary_sha256"]
    obj.recordings[0]["boundary_sha256"] = "changed"
    with pytest.raises(AssertionError, match="No exact recorded"):
        obj.measured("standing", "exact", *args)
    obj.recordings[0]["boundary_sha256"] = stored_boundary
    assert obj.measured("standing", "exact", *args) == {"text": "recorded"}
    with pytest.raises(AssertionError, match="No exact recorded"):
        obj.measured("standing", "exact", *args)
