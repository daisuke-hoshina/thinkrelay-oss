"""Local-only selection of CLI files and sign-in source. No credential contents."""

from dataclasses import dataclass
import os
from pathlib import Path
import pwd

from .validation import Hold, overlap


CLI = {
    "codex": ("codex", ".codex/auth.json", "CODEX_HOME", "codex/0.180.0/bin/codex"),
    "claude-code": ("claude", ".claude/.credentials.json", "CLAUDE_CONFIG_DIR",
                    "claude/versions/2.1.358"),
}


def file_generation(info):
    """Match a source by metadata without ever loading its credentials."""
    return info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns


_MANAGED = {
    "codex": ("codex/requirements.toml", "codex/config.toml"),
    "claude-code": ("claude-code/managed-settings.json", "claude-code/managed-settings.d",
                    "claude-code/managed-mcp.json", "claude-code/CLAUDE.md"),
}


@dataclass(frozen=True)
class Sources:
    login: Path
    cli: Path
    mode: str

    def paths(self, adapter):
        _, credential, _, version = CLI[adapter]
        return self.cli / ".local/share" / version, self.login / credential

    def check_project(self, root):
        # A repository under HOME is normal. Its contents must never supply either input.
        if (self.login.is_relative_to(root) or self.cli.is_relative_to(root)
                or any(overlap(root, path) for path in (self.cli / ".local", self.login / ".claude",
                                                        self.login / ".codex"))):
            raise Hold("runtime_project_overlap", "adapter")


def _path(value):
    path = Path(value)
    if (path.anchor != "/" or len(path.parts) < 2 or ".." in path.parts
            or not value.isprintable() or len(os.fsencode(value)) > 4095):
        raise Hold("unsafe_runtime_home", "adapter")
    return path


def select():
    """Keep paths out of project settings. Never infer a private login from the OS home."""
    login = _path(os.environ.get("HOME", ""))
    cli = _path(os.environ.get("THINKRELAY_CLI_HOME", str(login)))
    # A custom HOME might itself be a shared login. Require an explicit private selection.
    mode = os.environ.get("THINKRELAY_LOGIN_SOURCE", "existing")
    if mode not in ("existing", "shared", "dedicated"):
        raise Hold("invalid_login_source", "adapter")
    if mode != "existing":
        try:
            regular = _path(pwd.getpwuid(os.geteuid()).pw_dir)
        except (KeyError, OSError):
            raise Hold("login_source_unverified", "adapter") from None
        if login == regular:
            raise Hold("invalid_login_source", "adapter")
    return Sources(login, cli, mode)


def custom_config(home):
    return {tool for tool, (_, login, variable, _) in CLI.items()
            if variable in os.environ and os.environ[variable] != str(home / Path(login).parent)}


def managed(adapter):
    for item in _MANAGED[adapter]:
        try:
            (Path("/etc") / item).lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return "managed_settings_unverified"
        return "managed_settings"
    return None


# Only builds whose refresh AND concurrent-use semantics have been verified may be
# listed here. No environment variable, project setting or diagnostic can attest this.
_VERIFIED_REUSE = frozenset()


def reuse_blockers(mode, adapter):
    if mode == "dedicated" or (mode, adapter, CLI[adapter][3]) in _VERIFIED_REUSE:
        return ()
    return ("login_refresh_unverified", "login_concurrency_unverified")


def blockers(sources, adapter):
    policy = managed(adapter)
    return reuse_blockers(sources.mode, adapter) + ((policy,) if policy else ())


def require_supported(sources, adapter):
    reasons = blockers(sources, adapter)
    if reasons:
        raise Hold(reasons[0], "adapter." + adapter)
    if custom_config(sources.login):
        raise Hold("custom_config_home", "adapter")
