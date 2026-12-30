"""Inspect selected, local startup inputs. Never execute an agent or a configured hook."""

import os
from pathlib import Path
import shutil
import subprocess

from .environment import hook_findings
from .runtime_sources import custom_config
from .project import inspect_project
from .validation import Hold, overlap


def _probe_isolation():
    """Test a fixed, empty Linux namespace. No caller-supplied executable or arguments."""
    program = """
import os
from pathlib import Path
interfaces = [row.split(':')[0].strip() for row in Path('/proc/net/dev').read_text().splitlines()[2:]]
if (interfaces == ['lo'] and Path.cwd() == Path('/job') and not list(Path.cwd().iterdir())
        and not os.access('/job', os.W_OK) and not os.access('/usr', os.W_OK)
        and Path.home() == Path('/home/relay') and not list(Path.home().iterdir())
        and set(os.environ) <= {'HOME', 'PATH', 'LANG', 'PWD'}):
    print('isolated')
"""
    command = [
        "/usr/bin/bwrap", "--unshare-all", "--unshare-user", "--new-session",
        "--disable-userns", "--die-with-parent", "--cap-drop", "ALL", "--clearenv",
        "--setenv", "HOME", "/home/relay", "--setenv", "PATH", "/usr/bin:/bin",
        "--setenv", "LANG", "C.UTF-8", "--ro-bind", "/usr", "/usr",
        "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib",
        "--symlink", "usr/lib64", "/lib64", "--dev", "/dev", "--proc", "/proc",
        "--tmpfs", "/tmp", "--tmpfs", "/home", "--dir", "/home/relay",
        "--tmpfs", "/job", "--remount-ro", "/job", "--chdir", "/job",
        "--", "/usr/bin/python3", "-IBS", "-c", program,
    ]
    try:
        result = subprocess.run(command, cwd="/", env={"PATH": "/usr/bin:/bin"},
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=10)
        return result.returncode == 0 and result.stdout == b"isolated\n"
    except (OSError, subprocess.SubprocessError):
        return False


def _peer_findings(root, project_id, peers):
    reasons = set()
    roots = [root]
    ids = {project_id}
    for path in peers:
        peer = Path(path)
        if not peer.is_absolute() or ".." in peer.parts:
            reasons.add("peer_unverified")
            continue
        if any(overlap(other, peer) for other in roots):
            reasons.add("path_overlap")
            continue
        try:
            config, _ = inspect_project(peer)
        except Hold:
            reasons.add("peer_unverified")
            continue
        if config["project_id"] in ids:
            reasons.add("duplicate_project_id")
        ids.add(config["project_id"])
        roots.append(peer)
    return reasons


def diagnose_project(root, *, peers=(), include_home=False, probe_isolation=False, details=False,
                     check_layout=False, check_native=False):
    if check_native and not include_home:
        raise Hold("native_requires_project_and_home", "doctor")
    if check_layout and not include_home:
        raise Hold("layout_requires_project_and_home", "doctor")
    if len(peers) > 31:
        raise Hold("invalid_projects", "peers")
    config, stopped = inspect_project(root)
    reasons = _peer_findings(root, config["project_id"], peers)
    if stopped:
        reasons.add("project_stopped")

    findings = set()
    home = None
    if include_home:
        path = Path(os.environ.get("HOME", ""))
        if not path.is_absolute() or ".." in path.parts or path == Path("/"):
            reasons.add("hook_config_unverified")
            findings.add(("home", "common", "unsafe_path"))
        else:
            home = path
            for tool in custom_config(home):
                reasons.add("custom_config_home")
                findings.add(("home", tool, "custom_config_home"))
    declared = set()
    observer = None
    if check_native:
        from . import native

        def observer(scope, tool, keys):
            declared.update((scope, tool, kind) for kind in native.declarations(keys))

    reasons.update(hook_findings(root, home=home, details=findings, observe_keys=observer))
    if "project_hooks" in reasons:
        from .project_hooks import only_managed
        if only_managed(root):
            reasons.remove("project_hooks")

    isolation = "not_checked"
    if probe_isolation:
        isolation = "verified" if _probe_isolation() else "unverified"
        if isolation != "verified":
            reasons.add("isolation_unverified")

    # Discovery only. Presence on PATH is neither executable trust nor authentication.
    adapters = {role["adapter"] for role in config["roles"].values()}
    commands = {"claude-code": "claude", "codex": "codex"}
    available = {name: bool(shutil.which(commands[name])) for name in sorted(adapters)}
    result = dict(schema_version=1, status="hold" if reasons else "clear", reasons=sorted(reasons),
                  scope="project_and_home" if include_home else "project", peers=len(peers),
                  cli_on_path=available, isolation_probe=isolation, launch_authorized=False)
    if details is True:
        result["details"] = [
            dict(scope=scope, tool=tool, kind=kind)
            for scope, tool, kind in sorted(findings)
            if not (scope == "project" and kind == "declaration" and "project_hooks" not in reasons)
        ]
    if check_layout:
        _login_readiness(root, home, adapters, result, reasons)
    if check_native:
        result["native"] = native.diagnose(root, home, adapters, details=details, declared=declared)
        reasons.add("native_unverified")
    result.update(status="hold" if reasons else "clear", reasons=sorted(reasons))
    return result


def _login_readiness(root, home, adapters, result, reasons):
    from . import login_probe, runtime_sources
    from .home_layout import inspect_layout

    result.update(plan="not_checked", guidance=[
        "既存・共通ログインの更新と同時利用は検証中です。既存の設定や認証を変更・複製しないでください。",
        "専用方式は案件専用の環境で確認してください。診断だけで再ログインする必要はありません。",
        "実行には契約の通常枠、計画と送信範囲の本人承認が必要です。利用上限で停止します。",
    ])
    try:
        sources = runtime_sources.select()
        sources.check_project(root)
        if sources.login != home:
            raise Hold("login_source_unverified", "doctor")
    except Hold as error:
        reasons.update((error.args[0], "layout_unverified"))
        result["layout"] = inspect_layout(None, adapters)
        return

    layout = inspect_layout(home, adapters, cli_home=sources.cli, existing=sources.mode == "existing")
    result["layout"] = layout
    if layout["status"] != "layout_only":
        reasons.add("layout_unverified")
    tools = {}
    for adapter in sorted(adapters):
        bad = {row["component"].removesuffix("_parent") for row in layout["findings"]
               if row["adapter"] in ("common", adapter)}
        blockers = list(runtime_sources.blockers(sources, adapter))
        reasons.update(blockers)
        probe = "not_checked"
        if result["isolation_probe"] == "verified":
            probe = "verified" if login_probe.probe(adapter) else "unverified"
            if probe != "verified":
                reasons.add("adapter_isolation_unverified")
        tools[adapter] = dict(
            cli="unverified" if bad & {"binary", "launcher", "cli_home", "home"} else "present",
            login="unverified" if bad & {"login", "home"} else "present",
            authentication="not_checked", billing="not_checked", blockers=blockers,
            isolation_probe=probe)
    hooks = login_probe.exclusions(sources.mode, reasons, [t["isolation_probe"] for t in tools.values()])
    if hooks == "excluded_in_probe":
        # Only move the declaration to observations. This NEVER lifts the login gate.
        reasons.remove("global_hooks")
    result["runtime"] = dict(login_source=sources.mode,
                             cli_source="separate" if sources.cli != home else "same_home",
                             global_hooks=hooks, adapters=tools, launch_authorized=False)
