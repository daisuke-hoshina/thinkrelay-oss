"""Keep a generated local Hub tied to the managed release that invited it."""

from contextlib import contextmanager
import os
from pathlib import Path
import sys

from . import release_store as store
from .release_route import connection_route
from .validation import Hold


def require_routing():
    """The immutable installer module is loaded separately from the project CLI."""
    manager = sys.modules.get("_manager.installer")
    protocol = getattr(manager, "CONNECTION_ROUTING", None)
    if type(protocol) is int and protocol == 1:
        return
    kind = "legacy" if manager is not None and protocol is None else "unknown"
    raise Hold(connection_route(launcher=kind, binding="unknown", recovery=False), "launcher")


def deployment(root):
    """Capture the selected release only for an invocation by the managed launcher."""
    if "_manager.installer" not in sys.modules:
        return None
    require_routing()
    # The launcher holds the installation lock throughout session preparation.
    prefix = Path(os.path.abspath(sys.argv[0])).parent.parent
    try:
        state = store.load(prefix)
        key = state["projects"][store.digest(os.fsencode(root))]["release"]
        if (key != state["active"] or
                Path(__file__).parent.parent != prefix / "releases" / key):
            raise Hold("project_binding_changed", "launcher")
        return dict(prefix=str(prefix), installation=state["installation"], release=key)
    except (store.Blocked, KeyError, ValueError, TypeError, OSError):
        raise Hold("launcher_unverified", "launcher") from None


@contextmanager
def guard(root, data, recovery):
    """A copied relay runs outside the manager. Lock only for one local transaction."""
    entry = data.get("manual_setup", {}).get("deployment")
    if entry is None:
        yield False
        return
    try:
        prefix = Path(entry["prefix"])
        with store.locked(prefix, False):
            state = store.load(prefix)
            project = state["projects"].get(store.digest(os.fsencode(root)))
            if (state["installation"] != entry["installation"] or not project or
                    project["release"] != entry["release"] or project["binding"] != data["binding"]):
                raise Hold("project_binding_changed", "launcher")
            binding = "current" if project["release"] == state["active"] else "retired"
            reason = connection_route(launcher="scoped", binding=binding, recovery=recovery)
            if reason != "use_pinned":
                raise Hold(reason, "launcher")
            yield binding == "retired"
    except store.Blocked as exc:
        raise Hold(exc.args[0], "launcher") from None
