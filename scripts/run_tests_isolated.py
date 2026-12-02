"""Safe regression entry point; DRY_RUN=0 exercises real branches without services.

Run from repository root: .venv/bin/python scripts/run_tests_isolated.py [pytest args]
All project modules load only AFTER this process has replaced the environment.
"""
from pathlib import Path
import json
import os
import socket
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True


def blocked(*args, **kwargs):
    raise AssertionError("Network access forbidden in isolated regression")


def main():
    from dotenv import dotenv_values
    # Prevent load_dotenv(override=False) from reintroducing ANY live .env value.
    for name in dotenv_values(ROOT / ".env"):
        os.environ[name] = ""
    for name in list(os.environ):
        if any(s in name for s in ("KEY", "TOKEN", "HASH", "SESSION", "PASSWORD", "PHONE", "SECRET", "AUTH", "CREDENTIAL")):
            os.environ[name] = ""
    with tempfile.TemporaryDirectory(prefix="og1-isolated-tests-") as tmp:
        work = Path(tmp)
        os.environ.update(
            HOME=tmp, CODEX_HOME=str(work / "codex"), CODEX_SUBSCRIPTION_HOME=str(work / "codex"),
            CODEX_BIN=str(work / "NO_REAL_CODEX"),
            LLM_BACKEND="codex_cli", CATCHER_LLM_BACKEND="codex_cli", AGENT_LLM_BACKEND="codex_cli",
            CODEX_PROVIDER="chatgpt_subscription", CODEX_MODEL="gpt-6.2-sol",
            CODEX_CATCHER_MODEL="gpt-6.2-sol", CODEX_CATCHER_PREFILTER_MODEL="gpt-6.2-sol",
            CODEX_AGENT_MODEL="gpt-6.2-sol", CODEX_REASONING_EFFORT="low",
            CODEX_MAX_CONCURRENCY="5", CODEX_LIVE_RESERVE="1", CODEX_TIMEOUT_SECONDS="180",
            DB_PATH=str(work / "isolated.db"), DRY_RUN="0", SCHEDULER_ENABLED="0",
            CASHIER_BOT_ENABLED="0", GROUP_REPLY_MODE="off", VK_SALES_ENABLED="0",
            GOOGLE_OAUTH_CLIENT_FILE="", GOOGLE_OAUTH_TOKEN_FILE=str(work / "no-google-token.json"),
            GOOGLE_SERVICE_ACCOUNT_FILE="", VK_BROWSER_PROFILE_DIR=str(work / "no-vk-profile"),
            OPERATOR_CHAT="", AGENT_ALLOWED_IDS="", READY_LEADS_CHAT_IDS="",
            GOOGLE_SHARE_EMAILS="", GOOGLE_DRIVE_FOLDER_ID="",
            MEGABITRA_OFFER="", MEGABITRA_FLOW="", MEGABITRA_LEAD_IP="",
            TG_API_ID="0", CATCHER_TG_API_ID="0", CRM_PORT="0",
        )
        # Empty numeric settings in .env need safe test defaults before config import.
        defaults = {"VK_SALES_POLL_SECONDS": "900", "CATCHER_MAX_MESSAGE_AGE_DAYS": "30", "VK_CRAWL_PAGE_BUDGET": "80", "VK_CRAWL_MIN_HOURS": "20", "VK_CHECK_PAUSE_HOURS": "12"}
        for key, value in defaults.items():
            os.environ[key] = value
        # Other dotenv scalar values can be innocuous numbers needed for import.
        for key, value in dotenv_values(ROOT / ".env").items():
            if not os.environ.get(key) and value and value.isdigit() and not any(s in key for s in ("ID", "TOKEN", "KEY", "PHONE", "SECRET", "AUTH", "HASH", "SESSION", "PASSWORD", "CREDENTIAL")):
                os.environ[key] = value
        for attr in ("connect", "connect_ex", "sendto"):
            setattr(socket.socket, attr, blocked)
        socket.create_connection = blocked
        # Tests' local subprocess fake is the only permitted child executable.
        # The permitted fake contains only the test protocol and sleeping children.
        def audit(event, args):
            if event == "subprocess.Popen":
                exe, argv, cwd, env = args
                allowed = (str(exe) == sys.executable and len(argv) >= 2
                           and str(argv[1]).endswith("/fake_codex.py")
                           and Path(argv[1]).resolve().is_relative_to(work.resolve()))
                if not allowed:
                    raise AssertionError("External subprocess forbidden in isolated regression")
            if event in {"os.system", "os.posix_spawn", "os.exec"}:
                raise AssertionError("External execution forbidden in isolated regression")
        sys.addaudithook(audit)
        import pytest
        args = sys.argv[1:] or [str(ROOT / "tests")]
        rc = pytest.main(["-q", "-p", "no:cacheprovider", "--basetemp", str(work / "pytest"), *args])
        print(json.dumps({"exit_code": int(rc), "isolation": "temporary HOME/DB/Google/VK/Codex paths; credentials blank; sockets and external subprocesses blocked; Codex/Megabitra fixtures; DRY_RUN=0"}))
        return rc


if __name__ == "__main__":
    raise SystemExit(main())
