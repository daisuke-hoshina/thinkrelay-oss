"""Conservative inventory for Native feasibility. Never execute a CLI or authorize a launch."""

from contextlib import ExitStack
from functools import partial
import os
import stat
import time

from . import environment


# Presence is sufficient. In particular, never open .claude.json, instruction files,
# the contents of an extension directory or either product's credential store.
_INPUTS = {
    "codex": {
        "": {"instructions": ("AGENTS.md", "AGENTS.override.md")},
        ".codex": {
            "configuration": ("config.toml",),
            "hooks": ("hooks.json",),
            "instructions": ("AGENTS.md", "AGENTS.override.md"),
            "extensions": ("rules", "skills", "plugins", "agents", "memories"),
        },
        ".agents": {"extensions": ("skills",)},
    },
    "claude-code": {
        "": {
            "configuration": (".claude.json",),
            "mcp": (".mcp.json",),
            "instructions": ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md"),
        },
        ".claude": {
            "configuration": ("settings.json", "settings.local.json", ".claude.json"),
            "instructions": ("CLAUDE.md", "rules"),
            "extensions": ("agents", "commands", "skills", "plugins"),
        },
    },
}


def _presence(parent, name, kind, stack, report):
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        info = None
    stack.callback(environment._recheck, parent, name, info, report)
    if info is None:
        return
    if stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
        report(kind)
    else:
        report("unsafe_path")


def startup_inputs(root, home, adapters):
    """Check fixed names under two explicit roots. No recursive walk or PATH lookup."""
    found = set()

    def record(scope, tool, kind):
        found.add((scope, tool, kind))

    with ExitStack() as stack:
        for scope, path in (("home", home), ("project", root)):
            try:
                parent = environment._base(path, stack, partial(record, scope, "common"))
            except (OSError, ValueError) as error:
                record(scope, "common", environment._kind(error))
                continue
            for tool in adapters:
                report = partial(record, scope, tool)
                for folder, groups in _INPUTS[tool].items():
                    try:
                        directory = (environment._open(parent, folder, stack, report, directory=True)
                                     if folder else parent)
                        if directory is None:
                            continue
                        for kind, names in groups.items():
                            for name in names:
                                _presence(directory, name, kind, stack, report)
                    except (OSError, ValueError) as error:
                        report(environment._kind(error))
    return found


def declarations(keys):
    """Only fixed labels can leave the existing settings parser, including for unknown keys."""
    categories = {
        "hooks": {"hooks", "disableAllHooks"},
        "mcp": {"mcp_servers", "mcpServers", "enabledMcpjsonServers", "enableAllProjectMcpServers"},
        "notify": {"notify", "statusLine"},
        "instructions": {"developer_instructions", "model_instructions_file", "project_doc_fallback_filenames"},
        "model_settings": {"model", "model_reasoning_effort", "model_provider", "effortLevel", "fastMode"},
        "extensions": {"plugins", "enabledPlugins", "extraKnownMarketplaces", "agents"},
        "environment": {"env", "apiKeyHelper", "shell_environment_policy"},
    }
    return {category for category, names in categories.items() if names & keys}


def diagnose(root, home, adapters, *, details, declared):
    from .runtime_sources import custom_config, managed

    found = startup_inputs(root, home, adapters)
    found.update(item for item in declared if item[1] in adapters)
    custom = custom_config(home) if home is not None else set()
    for tool in adapters:
        if tool in custom:
            found.add(("home", tool, "custom_config_home"))
        policy = managed(tool)
        if policy:
            found.add(("system", tool, policy))
    # Even an empty inventory says nothing about refresh, CLI writes or late changes.
    result = dict(status="hold", launch_authorized=False, runtime="not_checked",
                  adapters={tool: sorted({kind for _, product, kind in found
                                          if product in (tool, "common")})
                            for tool in sorted(adapters)})
    if details:
        result["details"] = [dict(scope=scope, tool=tool, kind=kind)
                             for scope, tool, kind in sorted(found)]
    return result


def preview(root, config, profiles, expires_at):
    """Construct a non-executable plan. The offline probe is never an authorization source."""
    from . import adapter, project_doctor, runtime_sources
    from .project import inspect_project

    now = time.time()
    adapter.require(type(expires_at) is int and now < expires_at <= now + 86400, "expired")
    sources = runtime_sources.select()
    sources.check_project(root)
    info = project_doctor.diagnose_project(root, include_home=True, check_native=True)
    current, stopped = inspect_project(root)
    adapter.require(not stopped and current == config and sources == runtime_sources.select(), "plan_changed")
    roles = {}
    for role, profile in profiles.items():
        tool = profile["adapter"]
        blockers = ["startup_writes_unverified", *runtime_sources.reuse_blockers(sources.mode, tool)]
        if tool == "codex":
            blockers.append("thread_inputs_unverified")
        roles[role] = dict(profile, blockers=blockers, inputs=info["native"]["adapters"][tool])
    inputs = any(role["inputs"] for role in roles.values())
    return dict(schema_version=1, project_id=config["project_id"], execution="native",
                status="conditional", decision="hold", reasons=info["reasons"], profiles=roles,
                config=adapter.digest(adapter.encode(config)), expires_at=expires_at,
                login_source=sources.mode, additional_cost_limit=0, usage_policy="included_only",
                next_action="inspect_native_inputs" if inputs else "await_verified_runtime",
                on_login_change=adapter.login_recovery("recheck_login_and_replan"),
                requires_replan=True, launch_authorized=False, runtime="not_checked")
