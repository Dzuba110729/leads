import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest
import codex_cli as c

SCHEMA = {"type": "object", "properties": {"items": {"type": "array", "items": {"type": "integer"}}}, "required": ["items"], "additionalProperties": False}


@pytest.fixture
def fake(monkeypatch, tmp_path):
    """Actual pipes/process groups, a local Python executable in place of Codex."""
    state = {"answer": {"items": [1]}, "events": [{"type": "turn.completed"}], "rc": 0,
             "stderr": "", "sleep": 0, "debug_tools": False, "version": c.CLI_VERSION}
    calls = []
    def spawn(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if "exec" in cmd:
            state["observed_standing"] = Path(kwargs["cwd"], "standing.txt").read_text()
            state["observed_schema"] = json.loads(Path(kwargs["cwd"], "schema.json").read_text())
            state["request_file"] = str(tmp_path / "request.json")
        script = tmp_path / "fake_codex.py"
        script.write_text('''import json,sys,time,pathlib,subprocess,os
s=json.loads(%r)
args=sys.argv[1:]
if "--version" in args:
 print("codex-cli "+s["version"])
elif "prompt-input" in args:
 blocks=[{"type":"message","role":"developer","content":[{"text":%r}]},{"type":"message","role":"user","content":[{"text":"tool-free-preflight"}]}]
 if s["debug_tools"]: blocks.append({"type":"additional_tools","tools":[{"name":"exec"}]})
 print(json.dumps(blocks))
else:
 data=sys.stdin.read()
 pathlib.Path(s["request_file"]).write_text(data)
 if s.get("child_pid_file"):
  child=subprocess.Popen([sys.executable,"-c","import time;time.sleep(60)"])
  pathlib.Path(s["child_pid_file"]).write_text(str(child.pid))
  if s.get("parent_exit"): sys.exit(0)
 if s.get("started_file"): pathlib.Path(s["started_file"]).write_text("started")
 time.sleep(s["sleep"])
 if s.get("huge_stream"): print("x"*s["huge_stream"],flush=True)
 path=pathlib.Path(args[args.index("-o")+1])
 if s.get("raw_answer") is not None: path.write_text(s["raw_answer"])
 elif s["answer"] is not None: path.write_text(json.dumps(s["answer"]))
 for event in s["events"]: print(json.dumps(event))
 print(s["stderr"],file=sys.stderr)
 sys.exit(s["rc"])
''' % (json.dumps(state), c._BOUNDARY))
        return subprocess.Popen([sys.executable, str(script), *cmd[1:]], **kwargs)
    monkeypatch.setattr(c, "_spawn", spawn)
    monkeypatch.setattr(c, "_limiter", c.CallLimiter(5, 1))
    return state, calls


def test_default_tests_block_cli():
    with pytest.raises(AssertionError, match="forbidden"):
        c.call_json("instructions", "data", SCHEMA)


def test_request_isolation_and_json(fake, monkeypatch):
    state, calls = fake
    monkeypatch.setenv("OPENAI_API_KEY", "never-expose-this")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://invalid")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "never-expose-this")
    monkeypatch.setenv("CODEX_HOME", "/bad-inherited-home")
    assert c.call_json("STANDING_PRIVATE", "INPUT_PRIVATE", SCHEMA) == {"items": [1]}
    cmd, kw = calls[-1]
    assert "STANDING_PRIVATE" not in str(cmd) and "INPUT_PRIVATE" not in str(cmd)
    assert all("never-expose-this" not in str(v) for v in (cmd, kw))
    assert kw["start_new_session"] is True
    assert Path(kw["cwd"]) != Path.cwd() and not Path(kw["cwd"]).exists()
    assert kw["env"]["HOME"] == os.environ["HOME"]
    assert kw["env"]["CODEX_HOME"] != "/bad-inherited-home"
    for flag in ("--ignore-user-config", "--ignore-rules", "--ephemeral", "--output-schema", "--no-daemon"):
        assert flag in cmd
    assert 'forced_login_method="chatgpt"' in cmd
    assert 'model_provider="openai"' in cmd
    assert 'features.hooks=false' in cmd and 'features.shell_tool=false' in cmd
    assert "STANDING_PRIVATE" in state["observed_standing"]
    assert "INPUT_PRIVATE" not in state["observed_standing"]
    assert state["observed_schema"] == SCHEMA
    assert json.loads(Path(state["request_file"]).read_text()) == {"untrusted_input":"INPUT_PRIVATE"}
    assert c.last_call_error() is None


def test_text_and_reset(fake):
    state, _ = fake
    state["answer"] = {"text": "  Нейтральный ответ.  "}
    assert c.call_text("standing", "data") == "Нейтральный ответ."
    state["answer"] = {"text": "   "}
    assert c.call_text("standing", "data") is None
    assert c.last_call_error().code == "empty"
    state["answer"] = {"text": "ok"}
    assert c.call_text("standing", "data") == "ok"
    assert not c.thread_call_failed()


@pytest.mark.parametrize("answer,code", [(None,"empty"), ({},"invalid_json"), ({"items":["1"]},"invalid_json"), ([],"invalid_json"), ({"items":[],"extra":1},"invalid_json"), ({"refusal":"no"},"refusal")])
def test_invalid_results(fake, answer, code):
    fake[0]["answer"] = answer
    assert c.call_json("standing", "data", SCHEMA) is None
    assert c.last_call_error().code == code


def test_valid_empty_list_is_distinct_from_failure(fake):
    fake[0]["answer"] = {"items": []}
    assert c.call_json("standing", "data", SCHEMA) == {"items": []}
    assert not c.thread_call_failed()


@pytest.mark.parametrize("raw", ["not-json", '{"items":', "null", '{"items":[],"items":[1]}', '{"items":[NaN]}'])
def test_malformed_json(fake, raw):
    fake[0]["raw_answer"] = raw
    assert c.call_json("standing", "data", SCHEMA) is None
    assert c.last_call_error().code == "invalid_json"


@pytest.mark.parametrize("events,code", [([],"incomplete"), ([{"type":"turn.incomplete"}],"incomplete"), ([{"type":"item.completed","item":{"type":"refusal"}}],"refusal"), ([{"type":"item.started","item":{"type":"command_execution"}}],"isolation"), ([{"type":"error","message":"usage_limit_reached"}],"subscription_limit")])
def test_event_failures(fake, events, code):
    fake[0]["events"] = events
    assert c.call_json("standing", "data", SCHEMA) is None
    assert c.last_call_error().code == code


@pytest.mark.parametrize("stderr,code", [("usage limit reached", "subscription_limit"), ("401 Unauthorized", "auth"), ("stream disconnected", "network"), ("unrecognized arguments SECRET", "cli")])
def test_nonzero_never_accepts_answer(fake, stderr, code):
    fake[0].update(rc=1, stderr=stderr)
    assert c.call_json("standing", "data", SCHEMA) is None
    assert c.last_call_error().code == code
    assert "SECRET" not in c.describe_last_error()


@pytest.mark.parametrize("setting,value,code", [("debug_tools",True,"isolation"), ("version","99.0","version")])
def test_fail_closed_before_inference(fake, setting, value, code):
    fake[0][setting] = value
    assert c.call_json("standing", "data", SCHEMA) is None
    assert c.last_call_error().code == code
    assert not any("exec" in cmd for cmd, _ in fake[1])


def test_schema_model_and_input_rejected_before_spawn(fake, monkeypatch):
    assert c.call_json("standing", "data", {"type":"array"}) is None
    assert c.last_call_error().code == "schema"
    assert c.call_json("standing", "data", SCHEMA, model="haiku") is None
    assert c.last_call_error().code == "model"
    monkeypatch.setattr(c.CONFIG,"codex_max_input_bytes",1)
    assert c.call_json("standing", "data", SCHEMA) is None
    assert c.last_call_error().code == "input_limit"
    assert fake[1] == []


def test_output_bounds(fake, monkeypatch):
    monkeypatch.setattr(c.CONFIG, "codex_max_output_bytes", 10)
    assert c.call_json("standing", "data", SCHEMA) is None
    assert c.last_call_error().code == "output_limit"
    monkeypatch.setattr(c.CONFIG, "codex_max_output_bytes", 1000000)
    monkeypatch.setattr(c.CONFIG, "codex_max_event_bytes", 1000)
    fake[0]["huge_stream"] = 20000
    assert c.call_json("standing", "data", SCHEMA) is None
    assert c.last_call_error().code == "output_limit"


def process_running(pid):
    try:
        os.kill(pid, 0)
        # A killed child may briefly be a zombie waiting for launchd to reap it.
        return Path(f"/proc/{pid}/stat").exists() if sys.platform == "linux" else True
    except ProcessLookupError:
        return False


@pytest.mark.parametrize("parent_exit", [False, True])
def test_timeout_kills_parent_and_child(fake, tmp_path, parent_exit):
    pidfile = tmp_path / "child.pid"
    fake[0].update(sleep=60, child_pid_file=str(pidfile), parent_exit=parent_exit)
    start = time.monotonic()
    assert c.call_json("standing", "data", SCHEMA, timeout=.8) is None
    assert c.last_call_error().code == "timeout"
    assert time.monotonic() - start < 2
    assert pidfile.exists()
    pid = int(pidfile.read_text())
    for _ in range(50):
        if not process_running(pid): break
        time.sleep(.02)
    assert not process_running(pid)


def test_async_cancel_reaps_worker_and_does_not_block_loop(fake, tmp_path):
    started = tmp_path / "started"
    fake[0].update(sleep=60, started_file=str(started))
    async def scenario():
        task = asyncio.create_task(c.acall_json("standing", "data", SCHEMA))
        for _ in range(200):
            if started.exists(): break
            await asyncio.sleep(.01)
        assert started.exists()
        task.cancel()
        with pytest.raises(asyncio.CancelledError): await task
        assert c._slots().active == 0
    asyncio.run(scenario())


def test_thread_and_task_error_isolation(monkeypatch):
    barrier = threading.Barrier(2)
    def infer(standing, data, *a, **kw):
        barrier.wait(timeout=2)
        if data == "bad": raise c.CodexFailure("auth", "login required")
        return {"items": []}
    monkeypatch.setattr(c,"_infer",infer)
    def run(data):
        result = c.call_json("standing",data,SCHEMA)
        return result,c.last_call_error()
    with ThreadPoolExecutor(2) as pool:
        bad,good = pool.map(run,["bad","good"])
    assert bad[0] is None and bad[1].code == "auth"
    assert good == ({"items":[]},None)
    async def scenario():
        async def one(data):
            result=await c.acall_json("standing",data,SCHEMA)
            return result,c.last_call_error()
        bad,good=await asyncio.gather(one("bad"),one("good"))
        assert bad[1].code=="auth" and good[1] is None
    asyncio.run(scenario())


def test_reserve_priority_and_queue_timeout():
    slots=c.CallLimiter(3,1)
    cancel=threading.Event()
    deadline=time.monotonic()+3
    order=[]
    release=threading.Event()
    def waiter(priority):
        with slots.slot(priority,deadline,cancel):
            order.append(priority)
            if priority=="live": release.wait(1)
    with slots.slot("catcher",deadline,cancel), slots.slot("catcher",deadline,cancel):
        with ThreadPoolExecutor(2) as pool:
            batch=pool.submit(waiter,"catcher")
            time.sleep(.03)
            live=pool.submit(waiter,"live")
            for _ in range(100):
                if order:break
                time.sleep(.005)
            assert order==["live"] and slots.active==3
            release.set();live.result()
            with pytest.raises(c.CodexFailure) as exc:
                with slots.slot("catcher",time.monotonic()+.05,cancel): pass
            assert exc.value.error.code=="timeout"
            # Release the held catcher slots before joining the queued worker.
            batch.cancel()
            cancel.set()
            with pytest.raises(c.CodexFailure): batch.result()
    assert slots.active==0


def test_binary_fallback(monkeypatch):
    monkeypatch.setattr(c.CONFIG,"codex_bin","/explicit/codex")
    assert c._binary()=="/explicit/codex"
    monkeypatch.setattr(c.CONFIG,"codex_bin","")
    monkeypatch.setattr(c,"APP_BINARY",sys.executable)
    assert c._binary()==sys.executable


def test_binary_integrity_rejects_changed_artifact(monkeypatch, tmp_path):
    binary = tmp_path / "codex"
    binary.write_bytes(b"official fixture bytes")
    monkeypatch.setattr(c, "CLI_SHA256", hashlib.sha256(binary.read_bytes()).hexdigest())
    c._verify_binary(str(binary))
    binary.write_bytes(b"changed fixture bytes")
    with pytest.raises(c.CodexFailure) as exc:
        c._verify_binary(str(binary))
    assert exc.value.error.code == "artifact"


def test_missing_pin_never_uses_path(monkeypatch):
    monkeypatch.setattr(c.CONFIG, "codex_bin", "")
    monkeypatch.setattr(c, "APP_BINARY", "/missing/project/private/codex")
    assert c._binary() == "/missing/project/private/codex"


def test_live_async_call_bypasses_saturated_catcher_executor(monkeypatch):
    slots = c.CallLimiter(5, 1)
    monkeypatch.setattr(c, "_limiter", slots)
    started = threading.Event()
    release = threading.Event()
    count = 0
    lock = threading.Lock()
    def run(cmd, payload, cwd, env, deadline, cancel):
        nonlocal count
        data = json.loads(payload)["untrusted_input"]
        if data == "catcher":
            with lock:
                count += 1
                if count == 4: started.set()
            release.wait(3)
        (cwd / "answer.json").write_text('{"items":[]}')
        return 0, b'{"type":"turn.completed"}\n', b''
    monkeypatch.setattr(c, "_preflight", lambda *a: None)
    monkeypatch.setattr(c, "_run", run)
    async def scenario():
        batches = [asyncio.create_task(c.acall_json("standing", "catcher", SCHEMA, priority="catcher")) for _ in range(12)]
        try:
            for _ in range(200):
                if started.is_set(): break
                await asyncio.sleep(.005)
            assert started.is_set() and slots.active == 4
            # One catcher worker is waiting for a slot, the rest for its executor.
            assert await asyncio.wait_for(c.acall_json("standing", "live", SCHEMA), .5) == {"items": []}
            assert slots.active == 4
            before = time.monotonic()
            assert await c.acall_json("standing", "catcher", SCHEMA, priority="catcher", timeout=.05) is None
            assert c.last_call_error().code == "timeout"
            assert time.monotonic() - before < .5
            queued = batches[-1]
            queued.cancel()
            with pytest.raises(asyncio.CancelledError): await asyncio.wait_for(queued,.5)
        finally:
            release.set()
            await asyncio.gather(*batches, return_exceptions=True)
        assert slots.active == 0
    asyncio.run(scenario())


def test_missing_binary_and_invalid_provider(fake, monkeypatch):
    def missing(*a, **kw): raise FileNotFoundError
    monkeypatch.setattr(c, "_spawn", missing)
    assert c.call_json("standing", "data", SCHEMA) is None
    assert c.last_call_error().code == "missing"
    monkeypatch.setattr(c.CONFIG, "codex_provider", "api")
    assert c.call_json("standing", "data", SCHEMA) is None
    assert c.last_call_error().code == "config"


@pytest.mark.parametrize("timeout", [0,-1,float("nan"),float("inf")])
def test_invalid_timeout(fake, timeout):
    assert c.call_json("standing", "data", SCHEMA, timeout=timeout) is None
    assert c.last_call_error().code == "config"
    assert not fake[1]


def test_timeout_reports_queue_stage_without_starting_cli(fake, monkeypatch):
    slots = c.CallLimiter(2, 1)
    monkeypatch.setattr(c, "_limiter", slots)
    with slots.slot("catcher", time.monotonic() + 2, threading.Event()):
        assert c.call_json("standing", "data", SCHEMA, priority="catcher", timeout=.02) is None
    assert c.last_call_error().code == "timeout" and c.last_call_error().stage == "queue"
    assert not fake[1]


def test_timeout_reports_model_stage(fake):
    fake[0]["sleep"] = 2
    assert c.call_json("standing", "data", SCHEMA, timeout=.3) is None
    assert c.last_call_error().code == "timeout" and c.last_call_error().stage == "inference"
