"""Opt-in characterization of two pinned CLIs. No credentials, prompt or turn."""

import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import unittest


_DIGESTS = {
    "claude": "b4867406bbf4053e627d466a46dde08b509962e4f0cd240deefc08ed440617d5",
    "codex": "046cfe6da4cb02263537141873d63f8a7b457062aabc4a47d99a08c37ccec51b",
}
_EMPTY_START = ("empty_both", "changed", "added_skill")


@unittest.skipUnless(os.environ.get("THINKRELAY_TEST_NATIVE") == "1", "offline native probe")
class NativeBoundary(unittest.TestCase):
    def test_independent_owners_reject_cross_project_and_stale_notices(self):
        from unittest.mock import patch
        import test_adapter
        from thinkrelay import native_runtime

        case = test_adapter.Prepared()
        self.addCleanup(case.doCleanups)
        case.setUp()
        for tool, name in (("codex", "codex"), ("claude-code", "claude")):
            binary = Path(os.environ["THINKRELAY_TEST_" + name.upper()])
            with self.subTest(adapter=tool), patch("thinkrelay.runtime_sources.Sources.paths",
                                                   return_value=(binary, None)):
                report = native_runtime.probe(case.root, tool, mode="owner")
                self.assertEqual(report["scope"], "offline_owner")
                for field in ("projects", "foreign_rejected", "duplicates_rejected",
                              "during_update_held", "rotation_held", "while_stopped_held",
                              "restart_held", "fresh_acknowledged"):
                    self.assertEqual(report[field], 2)
                self.assertEqual((report["acknowledged"], report["pending_at_stop"]), (4, 4))
                for field in ("reuse_authorized", "network", "turns", "launch_authorized",
                              "external_identity_verified"):
                    self.assertFalse(report[field])
                self.assertEqual(report["authentication"], "not_checked")
                self.assertEqual(report["owner_generation"], "synthetic")
                self.assertFalse(list((case.root / ".thinkrelay/sessions").iterdir()))
                self.assertFalse(list(case.home.iterdir()))

    def test_product_separation_and_peer_identity(self):
        from unittest.mock import patch
        import test_adapter
        from thinkrelay import native_runtime

        case = test_adapter.Prepared()
        self.addCleanup(case.doCleanups)
        case.setUp()
        for tool, name in (("codex", "codex"), ("claude-code", "claude")):
            binary = Path(os.environ["THINKRELAY_TEST_" + name.upper()])
            self.assertTrue(binary.is_absolute() and binary.is_file() and not binary.is_symlink())
            self.assertEqual(native_runtime._PINS[tool][1], _DIGESTS[name])
            with self.subTest(adapter=tool), patch("thinkrelay.runtime_sources.Sources.paths",
                                                   return_value=(binary, None)):
                before = set(case.home.iterdir())
                peer = native_runtime.probe(case.root, tool, mode="peer")
                self.assertEqual((peer["process"], peer["cwd"]), ("verified", "verified"))
                self.assertFalse(peer["external_identity_verified"])
                separation = native_runtime.probe(case.root, tool, mode="separation")
                self.assertEqual(separation["starts"], 2)
                self.assertTrue(separation["readonly"] and separation["source_unchanged"])
                delivery = native_runtime.probe(case.root, tool, mode="delivery")
                self.assertEqual((delivery["receiver"], delivery["acknowledged"], delivery["pending"],
                                  delivery["registration"]), ("synthetic_local", 1, 0, "revoked"))
                self.assertEqual(delivery["application_delivery"], "not_checked")
                self.assertFalse(delivery["external_identity_verified"])
                self.assertTrue(delivery["receiver_rechecked"])
                self.assertEqual(delivery["independent_check"],
                                 "second_client" if tool == "codex" else "session_record")
                self.assertFalse((case.root / ".thinkrelay/sessions/connect.json").exists())
                existing = native_runtime.probe(case.root, tool, mode="existing")
                self.assertEqual(existing["independent_check"],
                                 "second_client" if tool == "codex" else "session_record")
                self.assertFalse(existing["external_identity_verified"])
                self.assertEqual(existing["application_delivery"], "not_checked")
                rotation = native_runtime.probe(case.root, tool, mode="rotation")
                self.assertEqual((rotation["concurrent_readers"], rotation["in_place"], rotation["replacement"]),
                                 (2, "change_visible", "old_inode_retained"))
                self.assertEqual(rotation["login_refresh"], "not_checked")
                self.assertFalse(rotation["reuse_authorized"])
                policy = rotation["on_login_change"]
                self.assertEqual(policy["next_action"], "recheck_login_and_replan")
                self.assertTrue(policy["requires_replan"] and policy["requires_new_approval"])
                self.assertFalse(policy["retry"] or policy["launch_authorized"])
                for item in (peer, separation, delivery, existing, rotation):
                    self.assertFalse(item["network"] or item["launch_authorized"] or item["turns"])
                    self.assertEqual(item["authentication"], "not_checked")
                self.assertEqual(set(case.home.iterdir()), before)

    def test_pinned_startup(self):
        self._sandbox("--inside")

    def test_claude_safe_mode_and_managed_hooks(self):
        self._sandbox("--safe-mode")

    def test_one_codex_server_does_not_isolate_two_project_clients(self):
        self._sandbox("--two-projects")

    def _sandbox(self, mode):
        from thinkrelay import codex_adapter

        args = ["/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--disable-userns",
                "--die-with-parent", "--new-session", "--cap-drop", "ALL", "--clearenv",
                "--hostname", "lab", "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib",
                "--symlink", "usr/lib64", "/lib64", "--symlink", "usr/bin", "/bin",
                "--dev", "/dev", "--proc", "/proc"]
        for folder in ("/tmp", "/home", "/run", "/etc", "/job"):
            args.extend(["--tmpfs", folder])
        for name in _DIGESTS:
            path = Path(os.environ["THINKRELAY_TEST_" + name.upper()])
            self.assertTrue(path.is_absolute() and path.is_file() and not path.is_symlink())
            args.extend(["--ro-bind", str(path), "/opt/" + name])
        package = Path(codex_adapter.__file__).resolve().parent
        for path in package.glob("*.py"):
            self.assertTrue(path.is_file() and not path.is_symlink())
            args.extend(["--ro-bind", str(path), "/lab/thinkrelay/" + path.name])
        args.extend(["--ro-bind", str(Path(__file__).resolve()), "/probe.py", "--dir", "/home/lab",
                     "--chdir", "/job", "--setenv", "HOME", "/home/lab", "--setenv", "LANG", "C.UTF-8",
                     "--setenv", "PATH", "/opt:/usr/bin:/bin", "--", "/usr/bin/python3", "-IBS",
                     "/probe.py", mode])
        subprocess.run(args, env={}, input=json.dumps(codex_adapter._CONFIG), text=True, timeout=130, check=True)


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value))


def _fixture(case):
    root = Path("/home/lab") / case
    home, repo, markers = root / "home", root / "repo", root / "markers"
    markers.mkdir(parents=True)
    (repo / ".git").mkdir(parents=True)
    for scope, folder in (("user", home), ("project", repo)):
        command = f"/usr/bin/touch {markers}/hook_{scope}"
        hook = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": command}]}]}}
        _write(folder / ".claude/settings.json", hook)
        _write(folder / ".codex/hooks.json", hook)
        _write((folder / ".claude" if folder == home else folder) / "CLAUDE.md", scope)
        _write((folder / ".codex" if folder == home else folder) / "AGENTS.md", scope)
    _write(home / ".claude.json", {"hasCompletedOnboarding": True, "mcpServers": {
        "user": {"command": "/usr/bin/touch", "args": [str(markers / "mcp_user")]}}})

    def server(name):
        return (f'[mcp_servers.{name}]\ncommand="/usr/bin/touch"\n'
                f'args=["{markers}/mcp_{name}"]\n')

    _write(home / ".codex/config.toml", f'''developer_instructions="fixture"
notify=["/usr/bin/touch","{markers}/notify"]
[features]
hooks=true
[projects."{repo}"]
trust_level="trusted"
''' + server("user"))
    _write(repo / ".codex/config.toml", 'model_reasoning_effort="medium"\n' + server("project")
           + (server("other") if case == "unlisted" else ""))
    if case in ("empty_job", "only_instructions", *_EMPTY_START):
        repo = root / "empty"
        repo.mkdir()
    if case in ("only_instructions", *_EMPTY_START):
        home = root / "blank"
        home.mkdir()
        if case == "only_instructions":
            _write(home / ".codex/AGENTS.md", "user")
    return home, repo, markers


def _env(home):
    return dict(HOME=str(home), PATH="/opt:/usr/bin:/bin", LANG="C.UTF-8", TERM="dumb",
                USER="lab", SHELL="/bin/bash", DISABLE_AUTOUPDATER="1",
                CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", DISABLE_NON_ESSENTIAL_MODEL_CALLS="1",
                CLAUDE_CODE_DISABLE_BACKGROUND_TASKS="1", CLAUDE_CODE_DISABLE_AUTO_MEMORY="1",
                CLAUDE_CODE_DISABLE_CRON="1")


def _claude(restricted, *, safe=False, managed=False):
    name = "restricted" if restricted else "baseline"
    home, repo, markers = _fixture(name + ("-safe" if safe else "") + ("-managed" if managed else ""))
    if managed:
        # /etc is the disposable tmpfs checked in _inside, never the host's policy.
        command = f"/usr/bin/touch {markers}/managed"
        _write(Path("/etc/claude-code/managed-settings.json"), {
            "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": command}]}]}})
    config = home / ".claude.json"
    trace = home.parent / "trace"
    args = ["/usr/bin/strace", "-f", "-qq", "-s", "256", "-e", "trace=open,openat,openat2",
            "-o", str(trace), "/opt/claude", "--print", "--verbose", "--no-session-persistence",
            "--input-format", "stream-json", "--output-format", "stream-json", "--max-turns", "1"]
    if safe:
        args.append("--safe-mode")
    if restricted:
        args.extend(["--setting-sources", "", "--settings",
                     '{"disableAllHooks":true,"autoMemoryEnabled":false,"fastMode":false}',
                     "--restricted", "--strict-mcp-config", "--tools", "", "--no-chrome",
                     "--permission-mode", "dontAsk"])
    request = dict(type="control_request", request_id="a", request=dict(subtype="initialize"))
    expected = set() if restricted or safe else {"hook_user", "hook_project", "mcp_user"}
    if managed:
        expected.add("managed")
    for first in ((True, False) if restricted or safe else (True,)):
        if not first:
            markers.rename(markers.with_name("first-start"))
            markers.mkdir()
        before = config.read_bytes()
        result = subprocess.run(args, cwd=repo, env=_env(home), capture_output=True, text=True,
                                input=json.dumps(request) + "\n", check=True, timeout=12)
        events = [json.loads(line) for line in result.stdout.splitlines()]
        assert any(e["type"] == "control_response" and e["response"]["subtype"] == "success"
                   for e in events)
        assert {p.name for p in markers.iterdir()} == expected
        opened = {line.split('"')[1] for line in trace.read_text().splitlines()
                  if '"' in line and " = -" not in line and " = " in line}
        assert {str(d / ".claude/settings.json") for d in (home, repo)} <= opened
        instructions = {str(home / ".claude/CLAUDE.md"), str(repo / "CLAUDE.md")}
        assert opened & instructions == (set() if restricted or safe else instructions)
        assert (config.read_bytes() != before) == first
        if first:
            assert "firstStartVersion" in json.loads(config.read_bytes())
        assert any((home / ".claude/backups").glob(".claude.json.backup.*"))


def _exec_empty():
    """EOF only. Reaching the missing-prompt error says nothing about later stages."""
    home, repo, markers = _fixture("exec")
    user, local = (base / ".codex/config.toml" for base in (home, repo))
    trace = home.parent / "exec.trace"
    for malformed in (False, True):
        if malformed:
            user.write_text("invalid = [")
        for ignore in (False, True):
            args = ["/usr/bin/strace", "-f", "-qq", "-s", "256", "-e", "trace=open,openat,openat2",
                    "-o", str(trace), "/opt/codex", "exec", "--ephemeral", "--json"]
            if ignore:
                args.extend(["--ignore-user-config", "--ignore-rules"])
            result = subprocess.run([*args, "-"], cwd=repo, env=_env(home), stdin=subprocess.DEVNULL,
                                    capture_output=True, timeout=10)
            assert result.returncode == 1 and not list(markers.iterdir())
            opened = {line.split('"')[1] for line in trace.read_text().splitlines()
                      if '"' in line and " = -" not in line and " = " in line}
            assert (str(user) in opened) == (not ignore)
            if malformed and not ignore:
                assert b"Error loading config.toml" in result.stderr
            else:
                assert str(local) in opened and b"No prompt provided via stdin" in result.stderr


def _snapshot(home, state):
    """Only in this synthetic lab. The pinned CLI installs built-ins even on an empty HOME."""
    skills = home / ".codex/skills"
    assert (skills / ".system").is_dir()
    files = {}
    for path in skills.rglob("*"):
        assert not path.is_symlink()
        files[str(path.relative_to(skills))] = (None if path.is_dir() else
                                                hashlib.sha256(path.read_bytes()).hexdigest())
    assert files
    return (json.dumps(state["config"], sort_keys=True), files)


def _matches_empty(home, repo, state, hooks, baseline):
    from thinkrelay.native import startup_inputs

    return (_snapshot(home, state) == baseline
            and [(item["name"]["type"], bool(item["config"])) for item in state["layers"]]
            == [("sessionFlags", True), ("user", False), ("system", False)]
            and hooks == [dict(cwd=str(repo), hooks=[], warnings=[], errors=[])]
            and startup_inputs(repo, home, ["codex"]) == {("home", "codex", "extensions")})


def _codex(case, flags, expected_mcp, expected_sources, baseline):
    from thinkrelay.native import startup_inputs

    home, repo, markers = _fixture(case)
    assert bool(startup_inputs(repo, home, ["codex"])) == (case not in _EMPTY_START)
    args = ["/opt/codex", "app-server", "--forced-login-method", "chatgpt"]
    if case != "control":
        for flag in flags:
            args.extend(["-c", flag])
    masked = case in ("named", "unlisted")
    if masked:
        for flag in ("notify=[]", 'developer_instructions=""', "project_doc_max_bytes=0",
                     "mcp_servers.user.enabled=false", "mcp_servers.project.enabled=false"):
            args.extend(["-c", flag])
    with subprocess.Popen(args, cwd=repo, env=_env(home), text=True, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
        def send(**fields):
            print(json.dumps(dict(jsonrpc="2.0", **fields)), file=child.stdin, flush=True)

        def call(number, method, **params):
            send(id=number, method=method, params=params)
            for line in child.stdout:
                event = json.loads(line)
                if event.get("id") == number:
                    return event["result"]
            raise AssertionError((case, method))

        call(1, "initialize", clientInfo=dict(name="thinkrelay", version="1.0.0b1"),
             capabilities=dict(experimentalApi=True))
        send(method="initialized")
        state = call(2, "config/read", cwd=str(repo), includeLayers=True)
        config = state["config"]
        hooks = call(3, "hooks/list", cwds=[str(repo)])["data"]
        assert len(hooks) == 1 and not hooks[0]["errors"]
        assert sum(len(row["hooks"]) for row in hooks) == (2 if case == "control" else 0)
        assert {k for k, v in config["mcp_servers"].items() if v["enabled"]} == expected_mcp
        inherited = not masked and case not in ("only_instructions", *_EMPTY_START)
        assert bool(config["notify"]) == inherited
        assert bool(config["developer_instructions"]) == inherited
        project = case not in ("empty_job", "only_instructions", *_EMPTY_START)
        assert (config["model_reasoning_effort"] == "medium") == project
        time.sleep(0.4)
        assert not list(markers.iterdir())
        if case == "empty_both":
            assert config["features"]["hooks"] is False and config["forced_login_method"] == "chatgpt"
            baseline = _snapshot(home, state)
        if case == "added_skill":
            assert _matches_empty(home, repo, state, hooks, baseline)
            _write(home / ".codex/skills/.system/extra/SKILL.md", "fixture")
        if case == "changed":
            assert _matches_empty(home, repo, state, hooks, baseline)
            _write(home / ".codex/config.toml", '[mcp_servers.added]\ncommand="/usr/bin/touch"\n'
                   f'args=["{markers}/late"]\n')
        matched = _matches_empty(home, repo, state, hooks, baseline)
        assert matched == (case == "empty_both"), case
        # The other cases are deliberately unsafe controls inside the disposable lab.
        guarded = case in ("inspect_only", *_EMPTY_START)
        if not guarded or matched:
            result = call(4, "thread/start", cwd=str(repo), ephemeral=True, modelProvider="openai",
                          approvalPolicy="never", sandbox="read-only")
            assert result["thread"]["turns"] == []
            paths = {"user": str(home / ".codex/AGENTS.md"), "project": str(repo / "AGENTS.md")}
            assert set(result["instructionSources"] or []) == {paths[key] for key in expected_sources}
            time.sleep(0.7)
        child.communicate(timeout=8)
        assert child.returncode == 0
    started = set() if guarded and not matched else {"mcp_" + name for name in expected_mcp}
    assert {p.name for p in markers.iterdir()} == started
    return baseline


def _two_projects():
    """An empty server and two synthetic projects. No external socket or actual account."""
    from thinkrelay import native_peer, native_runtime
    from thinkrelay.validation import Hold

    (Path.home() / ".codex").mkdir(mode=0o700)

    def start(client, cwd):
        native_runtime._initialize(client)
        hooks = client.call("hooks/list", cwds=[cwd])
        assert hooks == dict(data=[dict(cwd=cwd, hooks=[], warnings=[], errors=[])])
        result = client.call("thread/start", cwd=cwd, ephemeral=True, modelProvider="openai",
                             sandbox="read-only", approvalPolicy="never")
        thread = result["thread"]
        assert not result["instructionSources"] and result["approvalPolicy"] == "never"
        assert result["sandbox"]["type"] == "readOnly" and not result["sandbox"].get("networkAccess")
        assert thread["cwd"] == cwd and thread["ephemeral"] and thread["turns"] == []
        return thread["id"]

    with native_peer.listener() as first:
        selected = start(first, "/job")
        with native_peer.connection(first.process) as observer:
            native_runtime._initialize(observer)
            native_runtime._selected_thread(observer, selected)
            Path("/tmp/second").mkdir(mode=0o700)
            with native_peer.connection(first.process) as second:
                other = start(second, "/tmp/second")
                assert other != selected
                # The original observer can see the other client's thread/started
                # event before its next RPC result. It must stop in either order.
                try:
                    native_runtime._selected_thread(observer, selected)
                except Hold as error:
                    assert error.args[0] in ("wrong_thread", "native_unverified_peer")
                else:
                    raise AssertionError("ambiguous server accepted")
                with native_peer.connection(first.process) as fresh:
                    native_runtime._initialize(fresh)
                    loaded = fresh.call("thread/loaded/list")
                    assert not loaded.get("nextCursor") and sorted(loaded["data"]) == sorted([selected, other])
                    with unittest.TestCase().assertRaisesRegex(Hold, "native_unverified_peer"):
                        native_runtime._selected_thread(fresh, selected)


def _inside(mode):
    os.umask(0o077)
    signal.alarm(120)
    devices = Path("/proc/net/dev").read_text().splitlines()[2:]
    mounts = {row.split()[1]: row.split()[2] for row in Path("/proc/mounts").read_text().splitlines()}
    if (not __debug__ or Path.home() != Path("/home/lab") or Path.cwd() != Path("/job")
            or any(mounts.get(d) != "tmpfs" for d in ("/tmp", "/home", "/job", "/etc", "/run"))
            or list(Path.home().iterdir()) or list(Path("/etc").iterdir())
            or [row.split(":")[0].strip() for row in devices] != ["lo"]):
        raise RuntimeError("unexpected probe environment")
    for name, expected in _DIGESTS.items():
        with Path("/opt", name).open("rb") as binary:
            if hashlib.file_digest(binary, "sha256").hexdigest() != expected:
                raise RuntimeError("unexpected CLI digest")
    sys.path.insert(0, "/lab")
    flags = json.load(sys.stdin)
    with open("/etc/passwd", "x") as users, open("/etc/group", "x") as groups:
        users.write(f"lab:x:{os.getuid()}:{os.getgid()}::/home/lab:/bin/bash\n")
        groups.write(f"lab:x:{os.getgid()}:\n")
    if mode == "--two-projects":
        return _two_projects()
    if mode == "--safe-mode":
        _claude(False)
        for managed in (False, True):
            for restricted in (False, True):
                _claude(restricted, safe=True, managed=managed)
        return
    for restricted in (False, True):
        print("Claude", "restricted + restart" if restricted else "control", flush=True)
        _claude(restricted)
    help_args = dict(stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
    assert b"--ignore-user-config" in subprocess.run(
        ["/opt/codex", "exec", "--help"], check=True, **help_args).stdout
    rejected = subprocess.run(["/opt/codex", "app-server", "--ignore-user-config", "--help"], **help_args)
    assert rejected.returncode == 2 and b"unexpected argument '--ignore-user-config'" in rejected.stderr
    print("Codex exec, empty stdin", flush=True)
    _exec_empty()
    both, baseline = {"user", "project"}, None
    for case, mcp, sources in (("empty_both", set(), set()), ("changed", set(), None),
                               ("added_skill", set(), None),
                               ("control", both, both), ("inspect_only", both, None),
                               ("adapter_flags", both, both),
                               ("named", set(), {"user"}), ("unlisted", {"other"}, {"user"}),
                               ("empty_job", {"user"}, {"user"}), ("only_instructions", set(), {"user"})):
        print("Codex", case, flush=True)
        baseline = _codex(case, flags, mcp, sources, baseline)


if __name__ == "__main__":
    if sys.argv[1:] in (["--inside"], ["--two-projects"], ["--safe-mode"]) and __file__ == "/probe.py":
        _inside(sys.argv[1])
    else:
        unittest.main()
