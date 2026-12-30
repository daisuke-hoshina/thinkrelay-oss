"""Build a checkout-specific invitation without consulting vendor home directories."""

from importlib.resources import files
from io import BytesIO
import os
from pathlib import Path
import re
import stat
from zipfile import ZipFile, ZipInfo

from . import manual
from .adapter import digest, encode
from .manual import require
from .manual_guide import INSTRUCTIONS
from .project import PRIVATE, _create, _owned
from .validation import checked_path


def _package():
    # Only installed ThinkRelay modules. Works with zipimport and unpacked wheels.
    stream = BytesIO()
    with ZipFile(stream, "w") as bundle:
        for item in sorted(files("thinkrelay").iterdir(), key=lambda p: p.name):
            if re.fullmatch("[a-zA-Z_][a-zA-Z0-9_]*[.]py", item.name):
                if isinstance(item, Path):
                    require(stat.S_ISREG(item.lstat().st_mode), "unsafe_module")
                bundle.writestr(ZipInfo("thinkrelay/" + item.name), item.read_bytes())
    return stream.getvalue()


def _paths(root, project, invite):
    home = checked_path(str(Path.home()), "home", {})
    require(_owned(home.stat()) and not home.is_relative_to(root), "unsafe_home")
    folder = home / f"ThinkRelay-Hub-{project}-{invite[:12]}"
    manual.check_location(root, folder)
    archive = root / PRIVATE / "sessions" / ("hub-" + invite + ".zip")
    return folder, archive


def _stamp(path, mode, *, directory=False):
    info = path.lstat()
    require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == mode and
            (stat.S_ISDIR(info.st_mode) if directory else
             stat.S_ISREG(info.st_mode) and info.st_nlink == 1), "workspace_changed")
    return info.st_dev, info.st_ino


def _snapshot(folder, archive):
    identity = _stamp(folder, 0o700, directory=True)
    _stamp(folder / ".claude", 0o700, directory=True)
    require(set(os.listdir(folder)) == {".claude", "relay", "CLAUDE.md", "START.md"} and
            os.listdir(folder / ".claude") == ["settings.json"], "workspace_changed")
    manifest = []
    for path in (archive, folder / "relay", folder / "CLAUDE.md", folder / "START.md",
                 folder / ".claude/settings.json"):
        _stamp(path, 0o700 if path.name == "relay" else 0o600)
        require(path.stat().st_size <= (8 << 20 if path == archive else 65536), "workspace_changed")
        manifest.append(digest(path.read_bytes()))
    return digest(encode([str(folder), identity, manifest]))


def create(root, sessions, project, invite, language, *, stage=False):
    folder, archive = _paths(root, project, invite)
    require(not os.path.lexists(folder), "workspace_exists")
    bundle = _package()
    _create(sessions, archive.name, bundle)
    if stage:
        from .stage import INSTRUCTIONS as instructions
    else:
        instructions = INSTRUCTIONS
    manual.write_invitation(root, project, invite, folder, archive, digest(bundle),
                            instructions.encode(), language=language, stage=stage)
    return folder, _snapshot(folder, archive)


def verify(root, project, invite, stamp):
    folder, archive = _paths(root, project, invite)
    require(_snapshot(folder, archive) == stamp, "workspace_changed")
    return folder
