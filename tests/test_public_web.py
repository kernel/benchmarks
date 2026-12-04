import json
import os
import runpy
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest

from harness import cli, pairs
from harness.definitions import load_arm, load_benchmark, load_suite, load_toolset
from harness.run import PreparedArm, harbor_command, prepare, run, task_plan

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "toolsets/kernel-mcp-local/image/bin"


def logged_calls(path):
    return runpy.run_path(str(BIN / "kernel-mcp-verify"))["read_calls"](path)


def test_public_arms_change_only_the_approach():
    benchmark = load_benchmark("public-web")
    arms = [load_arm(name) for name in benchmark.arms]
    assert [arm.toolset_args["approach"] for arm in arms] == ["control", "treatment", "playwright"]
    assert len({(arm.agent, arm.agent_version, arm.model, arm.toolset_ref) for arm in arms}) == 1
    assert all(arm.browser.config == {"stealth": True} for arm in arms)
    assert all(arm.agent_kwargs == {"disable_web_search": True} for arm in arms)
    assert all(len(arm.toolset_ref) == 40 for arm in arms)
    source = tomllib.loads((ROOT / "suites/public-web/source.toml").read_text())
    suite = load_suite("public-web")
    all_tasks, task_to_split, splits = suite.load_splits(source)
    assert len(source["revision"]) == 40
    assert set(splits) == {"train", "val", "test"}
    assert len(all_tasks) == 9
    assert len(task_to_split) == 9
    assert all(len(splits[name]) == 3 for name in ("train", "val", "test"))
    assert source["max_cost_usd"] > 0


def test_attempts_and_agent_options_reach_harbor(tmp_path):
    arm = load_arm("public-control")
    command = harbor_command(PreparedArm(arm, tmp_path, {}), tmp_path, "trial", 2, 5)
    assert command[command.index("--n-attempts") + 1] == "5"
    assert "disable_web_search=true" in command
    assert f"version={arm.agent_version}" in command
    with pytest.raises(SystemExit, match="positive"):
        run("public-web", None, None, tmp_path, tmp_path, "r", 1, attempts=0)


def test_public_suite_rejects_unknown_tasks_before_fetching(tmp_path, monkeypatch):
    suite = load_suite("public-web")
    monkeypatch.setattr(suite, "fetch_source", lambda *args: pytest.fail("should not fetch"))
    with pytest.raises(SystemExit, match="Unknown public-web tasks"):
        suite.generate(["unknown"], tmp_path)


def test_public_suite_local_source_dir_skips_fetch_and_detects_dirty(tmp_path, monkeypatch):
    suite = load_suite("public-web")
    monkeypatch.setattr(suite, "fetch_source", lambda *args: pytest.fail("should not fetch"))
    monkeypatch.setenv("PUBLIC_WEB_SOURCE_DIR", str(tmp_path / "missing"))
    with pytest.raises(SystemExit, match="PUBLIC_WEB_SOURCE_DIR is not a directory"):
        suite.generate(["github-merged-pr"], tmp_path / "out")

    repo = tmp_path / "local-xwebmcp"
    repo.mkdir()
    assert suite._local_source(str(repo)) == (repo.resolve(), "local")

    def git(*args):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (repo / "README.md").write_text("base\n")
    git("add", "README.md")
    git("commit", "-q", "-m", "init")
    sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    assert suite._local_source(str(repo)) == (repo.resolve(), sha)

    (repo / "README.md").write_text("edited\n")
    assert suite._local_source(str(repo)) == (repo.resolve(), f"{sha}-dirty")

    recorded = {}

    def fake_run(cmd, **kwargs):
        if cmd[0] == "node" and str(cmd[1]).endswith("materialize.mjs"):
            recorded["cmd"] = cmd
            task_out = Path(cmd[3]) / "github-merged-pr"
            task_out.mkdir(parents=True)
            (task_out / "task.json").write_text("{}")
            (task_out / "tools.js").write_text("[]")
            return subprocess.CompletedProcess(cmd, 0)
        return real_run(cmd, **kwargs)

    real_run = subprocess.run
    monkeypatch.setattr(suite.subprocess, "run", fake_run)
    monkeypatch.setattr(
        suite,
        "_write",
        lambda src, dst, root, rev, cap, split=None: (
            recorded.update(root=root, rev=rev, split=split) or dst
        ),
    )
    monkeypatch.setenv("PUBLIC_WEB_SOURCE_DIR", str(repo))
    suite.generate(["github-merged-pr"], tmp_path / "out")
    assert recorded["root"] == repo.resolve()
    assert recorded["rev"] == f"{sha}-dirty"
    assert recorded["split"] == "val"
    assert recorded["cmd"][2] == str(repo.resolve())
    assert recorded["cmd"][5] == f"{sha}-dirty"
    assert not (repo / "SOURCE_SHA").exists()


def test_public_suite_names_the_node_version_it_needs(monkeypatch):
    suite = load_suite("public-web")
    version = subprocess.CompletedProcess([], 0, stdout="v22.12.0\n")
    monkeypatch.setattr(suite.subprocess, "run", lambda *args, **kwargs: version)
    with pytest.raises(SystemExit, match="22.13 or later, found v22.12.0"):
        suite.preflight()
    version.stdout = "v24.1.0\n"
    suite.preflight()


def test_suite_writes_harbor_task_and_keeps_injection_outside_image(tmp_path):
    suite = load_suite("public-web")
    source = tmp_path / "source"
    files = ["bench/grade.mjs", "extension/lib/url-pattern.js", "LICENSE"]
    files += [f"bench/lib/{name}" for name in suite.GRADER_FILES]
    for name in files:
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture")
    task_source = tmp_path / "materialized"
    task_source.mkdir()
    task = {
        "intent": {
            "id": "test",
            "domain": "example.com",
            "start_url": "https://example.com",
            "stage": "find",
            "trial_timeout_sec": 600,
            "max_turns": 40,
            "rules": [{"path": "answer", "equals": "pinned-answer"}],
        },
        "prompt": "Return JSON.",
        "grading": "pinned rules",
        "registered": ["search"],
        "schema": {},
    }
    (task_source / "task.json").write_text(json.dumps(task))
    (task_source / "tools.js").write_text("[]")
    task_dir = suite._write(
        task_source, tmp_path / "tasks/test", source, "a" * 40, 2.0, split="val"
    )
    config = tomllib.loads((task_dir / "task.toml").read_text())
    assert config["source"] == "public-web"
    assert config["metadata"]["limits"] == {"browser_calls": 40, "cost_usd": 2.0}
    assert config["metadata"]["xwebmcp_sha"] == "a" * 40
    assert config["metadata"]["split"] == "val"
    assert config["environment"]["mcp_servers"][0]["name"] == "bench"
    assert (task_dir / "xwebmcp-tools.js").exists()
    assert not (task_dir / "environment/bench/tools.js").exists()
    assert "finalize" in (task_dir / "steps/run/instruction.md").read_text()
    assert "setup.mjs" in (task_dir / "steps/run/workdir/setup.sh").read_text()
    # The agent's image has no answer rules or grader; they arrive with the tests.
    image = [path for path in (task_dir / "environment").rglob("*") if path.is_file()]
    assert sorted(path.name for path in image) == [
        "Dockerfile",
        "api.mjs",
        "finalize-mcp",
        "setup.mjs",
        "start.json",
    ]
    assert not any("pinned-answer" in path.read_text() for path in image)
    start = json.loads((task_dir / "environment/bench/start.json").read_text())
    assert "split" not in start
    assert start["intent"] == {
        "id": "test",
        "domain": "example.com",
        "start_url": "https://example.com",
        "entry_tool": None,
    }
    tests = task_dir / "steps/run/tests"
    assert "pinned-answer" in (tests / "task.json").read_text()
    tests_task = json.loads((tests / "task.json").read_text())
    assert tests_task["limits"]["browser_calls"] == 40
    assert tests_task["split"] == "val"
    assert task_plan(tmp_path / "tasks", 2)["test"]["metadata"]["split"] == "val"
    assert (tests / "upstream/bench/grade.mjs").exists()
    assert {"score.mjs", "api.mjs"} <= {path.name for path in tests.iterdir()}
    assert "node /tests/score.mjs" in (tests / "test.sh").read_text()


def test_toolsets_preserve_finalize_and_inject_only_treatment(task_dir, tmp_path, monkeypatch):
    approach = load_toolset("browser-approach")
    kernel = load_toolset("kernel-mcp-local")

    def fetch(ref, dest):
        dest.mkdir()
        (dest / "package.json").write_text("{}")
        return ref

    monkeypatch.setattr(kernel, "_fetch_source", fetch)
    monkeypatch.setattr(approach, "load_toolset", lambda name: kernel)
    (task_dir / "environment/bench").mkdir()
    (task_dir / "xwebmcp-tools.js").write_text("[]")
    with (task_dir / "task.toml").open("a") as file:
        file.write(
            '\n[[environment.mcp_servers]]\nname = "bench"\ntransport = "stdio"\ncommand = "finalize"\n'
            "\n[metadata.limits]\nbrowser_calls = 7\n"
        )
    instructions = {}
    for mode in ("control", "treatment", "playwright"):
        dest = tmp_path / mode
        shutil.copytree(task_dir, dest)
        approach.apply([dest], ref="a" * 40, approach=mode)
        config = tomllib.loads((dest / "task.toml").read_text())
        assert [server["name"] for server in config["environment"]["mcp_servers"]] == [
            "bench",
            "kernel",
        ]
        assert (dest / "environment/bench/tools.js").exists() == (mode == "treatment")
        dockerfile = (dest / "environment/Dockerfile").read_text()
        expected = (
            "execute_playwright_code"
            if mode == "playwright"
            else "execute_playwright_code,browser_repl,computer_action,webmcp"
        )
        assert f"KERNEL_BENCH_ALLOWED_TOOLS={expected}\n" in dockerfile
        assert f"BROWSER_APPROACH={mode}" in dockerfile
        assert "KERNEL_BENCH_MAX_BROWSER_CALLS=7\n" in dockerfile
        instructions[mode] = (dest / "steps/run/instruction.md").read_text()
    assert instructions["control"] == instructions["treatment"]
    assert "Do not discover or invoke WebMCP" in instructions["playwright"]
    (task_dir / "xwebmcp-tools.js").unlink()
    monkeypatch.setattr(kernel, "apply", lambda *args, **kwargs: pytest.fail("should not build"))
    with pytest.raises(SystemExit, match="xwebmcp-tools.js"):
        approach.apply([task_dir], ref="a" * 40, approach="treatment")


def test_prepare_passes_pinned_refs_and_toolset_args(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import harness.run as runner

    def generate(ids, output):
        (output / "one").mkdir(parents=True)
        return [output / "one"]

    received = []
    monkeypatch.setattr(runner, "load_suite", lambda name: SimpleNamespace(generate=generate))
    monkeypatch.setattr(runner, "configure_tasks", lambda tasks, browser: {})
    monkeypatch.setattr(
        runner,
        "load_toolset",
        lambda name: SimpleNamespace(apply=lambda tasks, **kwargs: received.append(kwargs)),
    )
    prepare("public-web", None, None, tmp_path)
    assert [call["approach"] for call in received] == ["control", "treatment", "playwright"]
    assert len({call["ref"] for call in received}) == 1
    assert len(received[0]["ref"]) == 40


def test_finalize_validates_outcomes_and_keeps_the_first_report(tmp_path, monkeypatch):
    finalize = runpy.run_path(str(ROOT / "suites/public-web/image/bench/finalize-mcp"))["finalize"]
    path = tmp_path / "finalize.json"
    monkeypatch.setitem(finalize.__globals__, "REPORT", path)
    arguments = {
        "evidence": '{"answer": 42}',
        "reasoning": "Read from the page.",
        "outcome": "success",
    }
    assert finalize({**arguments, "outcome": []})[1] is True
    assert not path.exists()
    assert finalize(arguments)[1] is False
    assert finalize({**arguments, "evidence": "changed"})[1] is True
    assert json.loads(path.read_text())["evidence"] == arguments["evidence"]


def test_call_checks_detect_session_tool_and_playwright_violations():
    check = runpy.run_path(str(BIN / "kernel-mcp-verify"))["check_calls"]
    call = {
        "tool": "execute_playwright_code",
        "arguments": {"session_id": "s", "code": "return await page.title()"},
    }
    assert check([call], ["playwright"], "s", "playwright")["valid"]
    assert not check([], ["playwright"], "s", "playwright")["valid"]
    assert not check([call], ["playwright"], "other", "playwright")["valid"]
    assert not check([call, {"tool": "computer_action"}], ["playwright"], "s", "playwright")[
        "valid"
    ]
    for code in (
        "return await webmcp.listTools()",
        "return await webmcp.invokeTool(ref, {})",
        "return await webmcp?.listTools?.()",
        "return await webmcp['listTools']()",
        "const list = webmcp.listTools.bind(webmcp); return await list()",
    ):
        violation = {**call, "arguments": {"session_id": "s", "code": code}}
        assert not check([violation], ["playwright"], "s", "playwright")["valid"]
    webmcp = {"tool": "webmcp", "arguments": {"session_id": "s", "action": "invoke"}}
    hybrid = ["playwright", "repl", "computer", "webmcp"]
    result = check([webmcp], hybrid, "s", "treatment")
    assert result["valid"] and result["webmcp_invoked"]
    # Without the proxy's record of the tool, an invocation counts as use and nothing more.
    assert not result["injected_tool_invoked"] and not result["native_tool_invoked"]
    invocations = [
        {**webmcp, "webmcp": {"tool": "search", "custom": True, "status": "error", "ok": False}},
        {**webmcp, "webmcp": {"tool": "site_search", "custom": False, "ok": True}},
    ]
    result = check(invocations, hybrid, "s", "treatment")
    assert result["injected_tool_invoked"] and not result["injected_tool_completed"]
    assert result["native_tool_invoked"] and result["native_tool_completed"]
    assert result["webmcp_tools"]["search"] == {"custom": True, "invocations": 1, "completed": 0}
    from_code = {**call, "arguments": {"session_id": "s", "code": "await webmcp.invokeTool(r)"}}
    result = check([from_code], hybrid, "s", "treatment")
    assert result["webmcp_invoked_from_code"] and not result["injected_tool_invoked"]
    capped = {**call, "rejected": True, "capped": True}
    assert check([call, capped], hybrid, "s", "control")["call_cap_hit"]
    assert not check([call], hybrid, "s", "control")["call_cap_hit"]
    # Calls the proxy rejected never reached the browser: counted, not invalidating.
    rejected = [
        {"tool": "webmcp", "arguments": {"session_id": "s", "action": "list_custom"}},
        {"tool": "execute_playwright_code", "arguments": {"code": "return 1"}},
        {"tool": "manage_browsers", "arguments": {"session_id": "s"}},
    ]
    result = check(
        [{**entry, "rejected": True} for entry in rejected] + [call], hybrid, "s", "control"
    )
    assert result["valid"] and result["rejected_calls"] == 3 and result["browser_calls"] == 1
    only_rejected = check([{**rejected[1], "rejected": True}], hybrid, "s", "control")
    assert not only_rejected["valid"]
    blocked = {**call, "arguments": {"session_id": "s", "code": "return await webmcp.listTools()"}}
    assert check([{**blocked, "rejected": True}, call], ["playwright"], "s", "playwright")["valid"]


@pytest.mark.parametrize("approach", ["playwright", None])
def test_malformed_logged_calls_are_checked_instead_of_crashing_the_verifier(approach):
    check = runpy.run_path(str(BIN / "kernel-mcp-verify"))["check_calls"]
    malformed = [
        {"tool": "execute_playwright_code", "arguments": {"session_id": "s", "code": None}},
        {"tool": "execute_playwright_code", "arguments": {"session_id": "s", "code": 7}},
        {"tool": "execute_playwright_code", "arguments": "return 1"},
        {"tool": "execute_playwright_code", "arguments": {"session_id": ["s"]}},
    ]
    result = check(malformed[:2], ["playwright"], "s", approach)
    assert result["valid"] and result["browser_calls"] == 2
    result = check(malformed, ["playwright"], "s", approach)
    assert not result["checks"]["used_assigned_browser"]
    assert result["called_session_ids"] == ["None", "s"]


@pytest.mark.parametrize("approach,expected_reward", [("playwright", 0), (None, 1)])
def test_verifier_enforces_new_arms_without_changing_legacy_rewards(
    tmp_path, monkeypatch, approach, expected_reward
):
    main = runpy.run_path(str(BIN / "kernel-mcp-verify"))["main"]
    logs, verifier = tmp_path / "calls", tmp_path / "verifier"
    logs.mkdir()
    verifier.mkdir()
    (logs / "calls.jsonl").write_text(
        json.dumps({"tool": "execute_playwright_code", "arguments": {"session_id": "wrong"}}) + "\n"
    )
    (verifier / "reward.json").write_text('{"reward": 1}')
    monkeypatch.setitem(main.__globals__, "LOGS", logs)
    monkeypatch.setitem(main.__globals__, "VERIFIER", verifier)
    monkeypatch.setenv("KERNEL_SESSION_ID", "assigned")
    monkeypatch.setenv("KERNEL_MCP_ENABLED_TOOLSETS", "playwright")
    if approach:
        monkeypatch.setenv("BROWSER_APPROACH", approach)
    else:
        monkeypatch.delenv("BROWSER_APPROACH", raising=False)
    assert main() == 0
    rewards = json.loads((verifier / "reward.json").read_text())
    assert rewards["kernel_mcp_valid"] == 0
    assert rewards["reward"] == expected_reward


def test_call_proxy_filters_tool_list_and_rejects_disallowed_calls(tmp_path):
    server = tmp_path / "server.py"
    server.write_text("""import sys, json
for line in sys.stdin:
    request = json.loads(line)
    result = {"tools": [{"name": name} for name in ["execute_playwright_code", "browser_repl", "webmcp", "get_connection"]]} if request["method"] == "tools/list" else {"content": [{"type": "text", "text": "forwarded"}]}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
""")
    requests = [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}]
    for index, (name, arguments) in enumerate(
        [
            ("execute_playwright_code", {"session_id": "s"}),
            ("browser_repl", {"session_id": "s"}),
            ("execute_playwright_code", {"session_id": "other"}),
            ("webmcp", {"session_id": "s", "action": "add_custom"}),
            ("webmcp", {"session_id": "s", "action": "list"}),
            ("execute_playwright_code", {"session_id": "s", "code": "await webmcp.listTools()"}),
        ],
        2,
    ):
        requests.append(
            {
                "jsonrpc": "2.0",
                "id": index,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
    log = tmp_path / "calls.jsonl"
    result = subprocess.run(
        [sys.executable, str(BIN / "mcp-call-log"), str(log), sys.executable, str(server)],
        input="\n".join(json.dumps(request) for request in requests) + "\n",
        capture_output=True,
        text=True,
        timeout=10,
        env={
            **os.environ,
            "KERNEL_BENCH_ALLOWED_TOOLS": "execute_playwright_code,webmcp",
            "KERNEL_SESSION_ID": "s",
        },
    )
    assert result.returncode == 0, result.stderr
    responses = {
        response["id"]: response["result"]
        for response in map(json.loads, result.stdout.splitlines())
    }
    assert [tool["name"] for tool in responses[1]["tools"]] == ["execute_playwright_code", "webmcp"]
    assert responses[2]["content"][0]["text"] == responses[6]["content"][0]["text"] == "forwarded"
    assert all(responses[index]["isError"] for index in (3, 4, 5))
    assert "session-id" in responses[4]["content"][0]["text"]
    assert "list and invoke" in responses[5]["content"][0]["text"]
    # WebMCP from code is forwarded here because this arm has the webmcp tool.
    assert responses[7]["content"][0]["text"] == "forwarded"
    calls = logged_calls(log)
    assert len(calls) == 6
    assert sum(call["rejected"] for call in calls) == 3


def test_call_proxy_names_invoked_tools_and_stops_at_the_call_cap(tmp_path):
    listed = {
        "tools": [
            {
                "tool_ref": "ref-custom",
                "tool": {"name": "search"},
                "source": {"custom": {"id": "c"}},
            },
            {"tool_ref": "ref-native", "tool": {"name": "site_search"}, "source": {"frame": None}},
        ]
    }
    server = tmp_path / "server.py"
    server.write_text(f"""import sys, json
for line in sys.stdin:
    request = json.loads(line)
    arguments = request["params"]["arguments"]
    if arguments.get("action") == "list":
        text = {json.dumps(json.dumps(listed))}
    elif arguments.get("tool_ref") == "ref-custom":
        text = json.dumps({{"status": "completed", "output": {{"status": "error"}}}})
    elif arguments.get("tool_ref") == "ref-native":
        text = json.dumps({{"status": "awaiting_submission", "output": {{}}}})
    else:
        text = "error: unknown tool_ref"
    print(json.dumps({{"jsonrpc": "2.0", "id": request["id"], "result": {{"content": [{{"type": "text", "text": text}}]}}}}), flush=True)
""")
    calls = [
        {"action": "list"},
        {"action": "invoke", "tool_ref": "ref-custom"},
        {"action": "invoke", "tool_ref": "ref-native"},
        {"action": "invoke", "tool_ref": "stale"},
        {"action": "list"},
    ]
    requests = [
        {
            "jsonrpc": "2.0",
            "id": index,
            "method": "tools/call",
            "params": {"name": "webmcp", "arguments": {"session_id": "s", **arguments}},
        }
        for index, arguments in enumerate(calls)
    ]
    log = tmp_path / "calls.jsonl"
    # Both legacy calls and started/completed pairs count once after a restart.
    previous = {"tool": "webmcp", "rejected": False, "call_id": "previous"}
    log.write_text(
        "\n".join(
            json.dumps(call)
            for call in [
                {"tool": "webmcp", "rejected": False},
                {**previous, "event": "started"},
                {**previous, "event": "completed"},
            ]
        )
        + "\n"
    )
    result = subprocess.run(
        [sys.executable, str(BIN / "mcp-call-log"), str(log), sys.executable, str(server)],
        input="\n".join(json.dumps(request) for request in requests) + "\n",
        capture_output=True,
        text=True,
        timeout=10,
        env={
            **os.environ,
            "KERNEL_BENCH_ALLOWED_TOOLS": "webmcp",
            "KERNEL_BENCH_MAX_BROWSER_CALLS": "5",
            "KERNEL_SESSION_ID": "s",
        },
    )
    assert result.returncode == 0, result.stderr
    logged = sorted(logged_calls(log)[2:], key=lambda entry: entry["started_at"])
    assert [entry.get("webmcp") for entry in logged] == [
        None,
        {"tool": "search", "custom": True, "status": "completed", "ok": False},
        {"tool": "site_search", "custom": False, "status": "awaiting_submission", "ok": True},
        None,
        None,
    ]
    assert [entry["rejected"] for entry in logged] == [False, False, False, True, True]
    assert logged[3]["capped"] and "capped" not in logged[0]
    responses = {r["id"]: r["result"] for r in map(json.loads, result.stdout.splitlines())}
    assert responses[3]["isError"] and "finalize" in responses[3]["content"][0]["text"]
    check = runpy.run_path(str(BIN / "kernel-mcp-verify"))["check_calls"]
    summary = check(logged, ["webmcp"], "s", "treatment")
    assert summary["valid"] and summary["call_cap_hit"] and summary["browser_calls"] == 3
    assert summary["injected_tool_invoked"] and not summary["injected_tool_completed"]
    assert summary["native_tool_completed"]
    assert summary["webmcp_tools"]["search"]["invocations"] == 1


@pytest.mark.parametrize("failure", ["server", "proxy"])
def test_call_cap_survives_a_restart_before_the_response(tmp_path, failure):
    received = tmp_path / "received.jsonl"
    server = tmp_path / "server.py"
    server.write_text(f"""import json, sys
for line in sys.stdin:
    request = json.loads(line)
    with open({str(received)!r}, "a") as received:
        received.write(line)
    if sys.argv[1] == "server":
        sys.exit(1)
    if sys.argv[1] == "proxy":
        continue
    print(json.dumps({{"jsonrpc": "2.0", "id": request["id"], "result": {{"content": []}}}}), flush=True)
""")
    log = tmp_path / "calls.jsonl"
    log.write_text('{"call_id":')
    command = [sys.executable, str(BIN / "mcp-call-log"), str(log), sys.executable, str(server)]
    env = {
        **os.environ,
        "KERNEL_BENCH_ALLOWED_TOOLS": "execute_playwright_code",
        "KERNEL_BENCH_MAX_BROWSER_CALLS": "1",
        "KERNEL_SESSION_ID": "s",
    }
    request = (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "execute_playwright_code",
                    "arguments": {"session_id": "s", "code": "return 1"},
                },
            }
        )
        + "\n"
    )
    first = subprocess.Popen(
        [*command, failure],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        first.stdin.write(request)
        first.stdin.flush()
        deadline = time.monotonic() + 5
        while not received.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert received.exists(), "the server did not receive the first call"
        if failure == "proxy":
            first.kill()
        first.communicate(timeout=5)
    finally:
        if first.poll() is None:
            first.kill()
            first.communicate(timeout=5)
    second = subprocess.run(
        [*command, "respond"],
        input=request,
        capture_output=True,
        text=True,
        timeout=10,
        env=env,
    )
    assert second.returncode == 0, second.stderr
    response = json.loads(second.stdout)["result"]
    assert response["isError"] and "finalize" in response["content"][0]["text"]
    assert len(received.read_text().splitlines()) == 1
    verifier = runpy.run_path(str(BIN / "kernel-mcp-verify"))
    calls = verifier["read_calls"](log)
    summary = verifier["check_calls"](calls, ["playwright"], "s", "playwright")
    assert summary["browser_calls"] == 1 and summary["rejected_calls"] == 1
    assert summary["call_cap_hit"] and summary["valid"]


def test_call_log_counts_a_completed_dispatch_once_and_keeps_unfinished_calls(tmp_path):
    legacy = {
        "tool": "execute_playwright_code",
        "arguments": {"session_id": "s"},
        "duration_ms": 5,
        "rejected": False,
    }
    started = {**legacy, "call_id": "a", "event": "started", "duration_ms": None}
    completed = {**started, "event": "completed", "duration_ms": 10, "is_error": True}
    unfinished = {**started, "call_id": "b"}
    rejected = {**legacy, "rejected": True}
    log = tmp_path / "calls.jsonl"
    log.write_text(
        "\n".join(json.dumps(call) for call in [legacy, started, unfinished, completed, rejected])
    )
    verifier = runpy.run_path(str(BIN / "kernel-mcp-verify"))
    calls = verifier["read_calls"](log)
    assert len(calls) == 4
    summary = verifier["check_calls"](calls, ["playwright"], "s", "playwright")
    assert summary["browser_calls"] == 3 and summary["rejected_calls"] == 1
    assert summary["browser_call_ms"] == 15 and summary["browser_call_errors"] == 1


def test_call_proxy_blocks_webmcp_from_code_in_the_playwright_arm(tmp_path):
    server = tmp_path / "server.py"
    server.write_text("""import sys, json
for line in sys.stdin:
    request = json.loads(line)
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": {"content": [{"type": "text", "text": "forwarded"}]}}), flush=True)
""")
    codes = [
        "return await webmcp.listTools()",
        "return await webmcp?.listTools?.()",
        "const helper = webmcp; return await helper['invokeTool'](ref)",
        "return await page.title()",
    ]
    requests = [
        {
            "jsonrpc": "2.0",
            "id": index,
            "method": "tools/call",
            "params": {
                "name": "execute_playwright_code",
                "arguments": {"session_id": "s", "code": code},
            },
        }
        for index, code in enumerate(codes)
    ]
    log = tmp_path / "calls.jsonl"
    result = subprocess.run(
        [sys.executable, str(BIN / "mcp-call-log"), str(log), sys.executable, str(server)],
        input="\n".join(json.dumps(request) for request in requests) + "\n",
        capture_output=True,
        text=True,
        timeout=10,
        env={
            **os.environ,
            "KERNEL_BENCH_ALLOWED_TOOLS": "execute_playwright_code",
            "KERNEL_SESSION_ID": "s",
        },
    )
    assert result.returncode == 0, result.stderr
    responses = {
        response["id"]: response["result"]
        for response in map(json.loads, result.stdout.splitlines())
    }
    for index in range(3):
        assert responses[index]["isError"] and "WebMCP" in responses[index]["content"][0]["text"]
    assert responses[3]["content"][0]["text"] == "forwarded"
    calls = logged_calls(log)
    assert [call["rejected"] for call in calls] == [True, True, True, False]
    check = runpy.run_path(str(BIN / "kernel-mcp-verify"))["check_calls"]
    assert check(calls, ["playwright"], "s", "playwright")["valid"]


def test_call_proxy_refuses_batches_and_does_not_log_server_requests_as_results(tmp_path):
    server = tmp_path / "server.py"
    server.write_text("""import sys, json
for line in sys.stdin:
    request = json.loads(line)
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "method": "ping"}), flush=True)
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": {"isError": True, "content": []}}), flush=True)
""")
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "execute_playwright_code",
            "arguments": {"session_id": "s", "code": "return 1"},
        },
    }
    disallowed = {**call, "id": 2, "params": {"name": "manage_browsers", "arguments": {}}}
    log = tmp_path / "calls.jsonl"
    result = subprocess.run(
        [sys.executable, str(BIN / "mcp-call-log"), str(log), sys.executable, str(server)],
        input=json.dumps([disallowed]) + "\n" + json.dumps(call) + "\n",
        capture_output=True,
        text=True,
        timeout=10,
        env={
            **os.environ,
            "KERNEL_BENCH_ALLOWED_TOOLS": "execute_playwright_code",
            "KERNEL_SESSION_ID": "s",
        },
    )
    assert result.returncode == 0, result.stderr
    refusal, ping, response = map(json.loads, result.stdout.splitlines())
    assert refusal["id"] is None and refusal["error"]["code"] == -32600
    assert ping["method"] == "ping" and response["result"]["isError"]
    (logged,) = logged_calls(log)
    assert logged["tool"] == "execute_playwright_code" and logged["is_error"]


PLAYWRIGHT_TOOL = {
    "name": "execute_playwright_code",
    "description": (
        "execute arbitrary playwright code in a fresh execution context against the browser. "
        "for reusable site actions, check `webmcp.listTools()` first and prefer a suitable "
        "structured tool; use playwright when none is exposed. does not create or delete "
        "browsers -- use manage_browsers for session lifecycle. it has access to `page`, "
        "`context`, `browser`, and `webmcp` variables.\n\n"
        "every call runs in an executor: a dedicated node.js process. calls on different "
        "executors run concurrently."
    ),
    "inputSchema": {
        "properties": {
            "code": {
                "description": (
                    "playwright/typescript code with `page`, `context`, `browser`, and "
                    "browser-wide `webmcp` helpers in scope; the value you `return` is sent "
                    "back as the tool result. return a focused `ariaSnapshot()`, e.g. `await "
                    "page.locator('main').ariaSnapshot()`. a global webmcp object is available "
                    "for discovering tools. check the invocation status. do not invoke the "
                    "tool again to submit it."
                )
            },
            "session_id": {"description": "browser session id or name."},
        }
    },
}


@pytest.mark.parametrize(
    "allowed", ["", "execute_playwright_code,webmcp", "execute_playwright_code"]
)
def test_call_proxy_withholds_guidance_about_tools_the_arm_lacks(tmp_path, allowed):
    server = tmp_path / "server.py"
    server.write_text(f"""import sys, json
tool = {PLAYWRIGHT_TOOL!r}
for line in sys.stdin:
    request = json.loads(line)
    result = {{"instructions": "1. webmcp: prefer this. create sessions with manage_browsers."}} if request["method"] == "initialize" else {{"tools": [tool]}}
    print(json.dumps({{"jsonrpc": "2.0", "id": request["id"], "result": result}}), flush=True)
""")
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    result = subprocess.run(
        [
            sys.executable,
            str(BIN / "mcp-call-log"),
            str(tmp_path / "calls.jsonl"),
            sys.executable,
            str(server),
        ],
        input="\n".join(json.dumps(request) for request in requests) + "\n",
        capture_output=True,
        text=True,
        timeout=10,
        env={**os.environ, "KERNEL_BENCH_ALLOWED_TOOLS": allowed, "KERNEL_SESSION_ID": "s"},
    )
    assert result.returncode == 0, result.stderr
    responses = {
        response["id"]: response["result"]
        for response in map(json.loads, result.stdout.splitlines())
    }
    # Arms without an allowlist, such as ClawBench's, get the server's messages as sent.
    assert ("instructions" in responses[1]) == (allowed == "")
    (tool,) = responses[2]["tools"]
    if "webmcp" in allowed or not allowed:
        assert tool == PLAYWRIGHT_TOOL
        return
    assert "webmcp" not in json.dumps(tool).lower()
    assert tool["description"] == (
        "execute arbitrary playwright code in a fresh execution context against the browser."
        "\n\nevery call runs in an executor: a dedicated node.js process. calls on different "
        "executors run concurrently."
    )
    properties = tool["inputSchema"]["properties"]
    assert properties["code"]["description"] == (
        "playwright/typescript code with `page`, `context`, `browser` in scope; the value you "
        "`return` is sent back as the tool result. return a focused `ariaSnapshot()`, e.g. "
        "`await page.locator('main').ariaSnapshot()`."
    )
    assert properties["session_id"] == PLAYWRIGHT_TOOL["inputSchema"]["properties"]["session_id"]


def test_public_splits_validate_disjointness_and_legacy_flat_tasks():
    suite = load_suite("public-web")
    source = tomllib.loads((ROOT / "suites/public-web/source.toml").read_text())
    all_tasks, task_to_split, splits = suite.load_splits(source)
    assert len(all_tasks) == len(set(all_tasks)) == 9
    assert set(splits["train"]).isdisjoint(splits["val"])
    assert set(splits["train"]).isdisjoint(splits["test"])
    assert set(splits["val"]).isdisjoint(splits["test"])
    for name, items in splits.items():
        assert all(task_to_split[task] == name for task in items)

    with pytest.raises(SystemExit, match="Overlapping public-web task"):
        suite.load_splits({"splits": {"train": ["a"], "val": ["a"], "test": ["b"]}})
    with pytest.raises(SystemExit, match="Duplicate public-web task"):
        suite.load_splits({"splits": {"train": ["a", "a"], "val": [], "test": []}})
    with pytest.raises(SystemExit, match="Unknown public-web splits"):
        suite.load_splits({"splits": {"train": ["a"], "dev": ["b"]}})
    with pytest.raises(SystemExit, match="both tasks and"):
        suite.load_splits({"tasks": ["a"], "splits": {"train": ["a"]}})

    flat = {"tasks": ["a", "b"]}
    assert suite.resolve_tasks(flat, None, split=None) == (["a", "b"], {})
    assert suite.resolve_tasks(flat, ["b"], split="all") == (["b"], {})
    with pytest.raises(SystemExit, match="does not define splits"):
        suite.resolve_tasks(flat, None, split="train")


def test_public_split_filtering_and_conflict_rejection(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import harness.run as runner

    suite = load_suite("public-web")
    source = tomllib.loads((ROOT / "suites/public-web/source.toml").read_text())
    train_tasks, mapping = suite.resolve_tasks(source, None, split="train")
    assert train_tasks == source["splits"]["train"]
    assert all(mapping[task] == "train" for task in train_tasks)

    all_tasks, _ = suite.resolve_tasks(source, None, split="all")
    assert len(all_tasks) == 9

    one_train = source["splits"]["train"][0]
    one_val = source["splits"]["val"][0]
    assert suite.resolve_tasks(source, [one_train], split="train")[0] == [one_train]
    with pytest.raises(SystemExit, match=f"Tasks outside split 'train': {one_val} \\(in val\\)"):
        suite.resolve_tasks(source, [one_val], split="train")
    with pytest.raises(SystemExit, match="Unknown public-web tasks: missing"):
        suite.resolve_tasks(source, ["missing"], split="train")
    with pytest.raises(SystemExit, match="Unknown split"):
        suite.resolve_tasks(source, None, split="dev")

    def legacy_generate(ids, output):
        (output / "one").mkdir(parents=True)
        return [output / "one"]

    monkeypatch.setattr(
        runner, "load_suite", lambda name: SimpleNamespace(generate=legacy_generate)
    )
    monkeypatch.setattr(runner, "configure_tasks", lambda tasks, browser: {})
    monkeypatch.setattr(
        runner, "load_toolset", lambda name: SimpleNamespace(apply=lambda *a, **kw: None)
    )
    assert len(prepare("public-web", ["public-control"], None, tmp_path / "all", split="all")) == 1
    with pytest.raises(SystemExit, match="does not support --split"):
        prepare("public-web", ["public-control"], None, tmp_path / "train", split="train")


def test_public_suite_source_ref_supports_local_path_and_git_rev(tmp_path, monkeypatch):
    suite = load_suite("public-web")
    local = tmp_path / "local-xwebmcp"
    local.mkdir()
    fetched = []

    def fake_fetch(repo, ref, dest):
        dest.mkdir()
        fetched.append(ref)
        return "c" * 40

    def fake_run(cmd, **kwargs):
        if cmd[0] == "node" and str(cmd[1]).endswith("materialize.mjs"):
            for task_id in json.loads(cmd[4]):
                task_out = Path(cmd[3]) / task_id
                task_out.mkdir(parents=True)
                (task_out / "task.json").write_text("{}")
                (task_out / "tools.js").write_text("[]")
            return subprocess.CompletedProcess(cmd, 0)
        return real_run(cmd, **kwargs)

    real_run = subprocess.run
    seen = []
    monkeypatch.setattr(suite, "fetch_source", fake_fetch)
    monkeypatch.setattr(suite.subprocess, "run", fake_run)
    monkeypatch.setattr(
        suite,
        "_write",
        lambda src, dst, root, rev, cap, split=None: (
            seen.append((dst.name, root, rev, split)) or dst
        ),
    )
    # Explicit source_ref overrides PUBLIC_WEB_SOURCE_DIR.
    monkeypatch.setenv("PUBLIC_WEB_SOURCE_DIR", str(tmp_path / "ignored"))
    suite.generate(None, tmp_path / "out-local", split="train", source_ref=str(local))
    assert not fetched
    assert all(
        root == local.resolve() and rev == "local" and split == "train"
        for _, root, rev, split in seen
    )

    seen.clear()
    suite.generate(
        ["github-merged-pr"], tmp_path / "out-rev", split="val", source_ref="feature/branch"
    )
    assert fetched == ["feature/branch"]
    assert seen == [("github-merged-pr", seen[0][1], "c" * 40, "val")]


def test_compare_revs_prepares_and_runs_matched_pairs(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import harness.run as runner

    assert pairs.revision_pair_arms("public-treatment", "a" * 40, "b" * 40) == (
        "public-treatment-aaaaaaaa",
        "public-treatment-bbbbbbbb",
    )
    assert pairs.revision_pair_arms("public-treatment", "/tmp/x/xwebmcp", "/tmp/y/xwebmcp") == (
        "public-treatment-a-xwebmcp",
        "public-treatment-b-xwebmcp",
    )
    assert pairs.revision_pair_arms("public-treatment", "main", "feat/new-tools") == (
        "public-treatment-main",
        "public-treatment-feat-new-tools",
    )
    assert cli._compare_revs("revA, revB") == ("revA", "revB")
    for bad in ("only-one", "a,b,c", "a,", ",b", "same,same"):
        with pytest.raises(SystemExit, match="--compare-revs"):
            cli._compare_revs(bad)

    generated = []

    def fake_generate(ids, output, *, split=None, source_ref=None):
        generated.append((ids, split, source_ref))
        for task in ("alpha", "beta"):
            (output / task).mkdir(parents=True)
            (output / task / "task.toml").write_text(
                f'source = "public-web"\n[metadata]\ngrading = "pinned rules"\nsplit = "{split}"\nxwebmcp_sha = "{source_ref}"\n'
            )
        return [output / "alpha", output / "beta"]

    monkeypatch.setattr(runner.preflight, "check_kernel_project", lambda: None)
    monkeypatch.setattr(
        runner,
        "load_suite",
        lambda name: SimpleNamespace(preflight=lambda: None, generate=fake_generate),
    )
    monkeypatch.setattr(runner, "configure_tasks", lambda tasks, browser: {})
    monkeypatch.setattr(
        runner, "load_toolset", lambda name: SimpleNamespace(apply=lambda *a, **kw: None)
    )

    with pytest.raises(SystemExit, match="at most one arm"):
        prepare(
            "public-web",
            ["public-control", "public-treatment"],
            None,
            tmp_path / "bad",
            compare_revs=("a" * 40, "b" * 40),
        )

    started = []

    def fake_harbor(command, stdout, stderr):
        option = lambda name: command[command.index(name) + 1]  # noqa: E731
        task, job = Path(option("--path")), Path(option("--jobs-dir")) / option("--job-name")
        started.append((task.parent.name, option("--job-name")))
        trial = job / f"{task.name}__{len(started)}"
        trial.mkdir(parents=True)
        (trial / "result.json").write_text(json.dumps({"exception_info": None}))
        (job / "result.json").write_text(json.dumps({"stats": {"n_retries": 0}}))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(pairs.subprocess, "run", fake_harbor)
    jobs = tmp_path / "jobs"
    statuses = run(
        "public-web",
        None,
        None,
        tmp_path / "work",
        jobs,
        "cmp-1",
        1,
        attempts=2,
        split="val",
        compare_revs=("a" * 40, "b" * 40),
    )
    arm_a, arm_b = "public-treatment-aaaaaaaa", "public-treatment-bbbbbbbb"
    assert statuses == {arm_a: 0, arm_b: 0}
    assert generated == [(None, "val", "a" * 40), (None, "val", "b" * 40)]

    manifest = json.loads((jobs / "run-cmp-1.json").read_text())
    assert manifest[arm_a]["split"] == "val"
    assert manifest[arm_a]["source_ref"] == "a" * 40
    assert manifest[arm_b]["source_ref"] == "b" * 40
    assert manifest[arm_a]["pairs"]["with"] == arm_b
    assert manifest[arm_a]["pairs"]["first"] == manifest[arm_b]["pairs"]["first"]

    plan = json.loads((jobs / f"{arm_a}-cmp-1/task-plan.json").read_text())
    assert plan["alpha"]["metadata"]["split"] == "val"
    assert plan["alpha"]["metadata"]["xwebmcp_sha"] == "a" * 40

    assert len(started) == 8
    for first, second in zip(started[::2], started[1::2], strict=True):
        assert first[1] == second[1] and {first[0], second[0]} == {arm_a, arm_b}
