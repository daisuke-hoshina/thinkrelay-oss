"""Exclusive, per-checkout compact Hooks for a trusted single-owner Linux host."""

from contextlib import contextmanager
import ctypes
from hashlib import sha256
import json
import os
from pathlib import Path
import stat

from . import environment, project, resume_cli
from .cli import _decode
from .validation import Hold, Refusal, identifier


_TARGETS = {"codex": (".codex", "hooks.json"), "claude": (".claude", "settings.local.json")}
_EVENTS = {"pre": "PreCompact", "post": "PostCompact", "resume": "SessionStart"}


def _require(condition, reason="hook_registration_unverified"):
    if not condition:
        raise Hold(reason, "hooks")


def _json(data):
    return (json.dumps(data, sort_keys=True) + "\n").encode()


def _settings(product, auto_resume=False):
    _require(type(auto_resume) is bool and (not auto_resume or product == "codex"),
             "unsupported_recovery")
    hooks = {}
    for stage, name in _EVENTS.items():
        command = f"thinkrelay hooks handle --product {product} --stage {stage}"
        group = dict(hooks=[dict(type="command", command=command)])
        if stage == "resume":
            group["matcher"] = "^(compact|resume)$" if auto_resume else "compact"
        hooks[name] = [group]
    return dict(hooks=hooks)


def _result(product, status, **values):
    return dict(schema_version=1, product=product, status=status, launch_authorized=False,
                path="/".join(_TARGETS[product]), **values)


@contextmanager
def _project(root, product, *, write=False, allow_stop=False):
    _require(isinstance(root, Path), "invalid_root")
    _require(type(product) is str and product in _TARGETS, "invalid_product")
    with project._checkout(root, write=write) as (directory, git):
        raw = project._read(directory, project.CONFIG)
        project_id = project.parse_config(raw)["project_id"]
        stopped = project._verify(directory, git, project_id)
        _require(allow_stop or not stopped, "project_stopped")
        with project._directory(directory, project.PRIVATE) as area, \
                project._directory(area, "state") as state:
            binding = project._read(area, "binding.json", private=True)
            # A missing working file can still be tracked. Never adopt or move it.
            _require(not project._git(root, "ls-files", "--cached", "-z", "--",
                                      *("/".join(path) for path in _TARGETS.values())),
                     "tracked_hook_settings")
            yield directory, area, state, project_id, sha256(binding + raw).hexdigest()
            _require(project._read(directory, project.CONFIG) == raw, "project_changed")
            stopped = project._verify(directory, git, project_id)
            _require(allow_stop or not stopped, "project_stopped")


def _proposal(root, project_info, product, config, generation, auto_resume):
    _, area, _, project_id, checkout = project_info
    _require(isinstance(config, (str, Path)), "invalid_config_path")
    path = root / config
    _require(path.parent == root / project.PRIVATE and path.suffix == ".json"
             and path.name not in ("binding.json", "current.json") and identifier(path.name),
             "invalid_config_path")
    raw = project._read(area, path.name, private=True)
    _, data = resume_cli._trusted(root, path, dynamic=auto_resume)
    _require(_decode(raw, "config") == data, "config_changed")
    _require(data["binding"]["product"] == product, "product_mismatch")
    _require(data["binding"]["project_id"] == project_id, "project_id_mismatch")
    return dict(version=1, product=product, generation=generation, config=path.name,
                checkout=checkout, boundary=sha256(raw).hexdigest(),
                settings=sha256(_json(_settings(product, auto_resume))).hexdigest())


def _automatic(proposal):
    # The exact settings are part of the approved proposal, including the matcher.
    product = proposal["product"]
    if proposal["settings"] == sha256(_json(_settings(product))).hexdigest():
        return False
    _require(product == "codex" and
             proposal["settings"] == sha256(_json(_settings(product, True))).hexdigest(),
             "hook_settings_changed")
    return True


def _signature(parent, name, proposal):
    before = project._entry(parent, name)
    expected = _settings(proposal["product"], _automatic(proposal))
    _require(project._read(parent, name, private=True) == _json(expected),
             "hook_settings_changed")
    after = project._entry(parent, name)
    _require(before and after and environment._signature(before) == environment._signature(after),
             "hook_settings_changed")
    return list(environment._signature(after))


def _generation(state, product):
    prefix = f"hooks-{product}-"
    entries = {name for name in os.listdir(state) if name.startswith(prefix)}
    count = len(entries)
    _require(entries == {f"{prefix}{n}" for n in range(1, count + 1)})
    return count


def _history(state, product, generation):
    # A directory without its final receipt is an interrupted operation.
    if not generation:
        return "absent", None
    with project._directory(state, f"hooks-{product}-{generation}") as history:
        info = os.fstat(history)
        _require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700)
        names = set(os.listdir(history))
        _require(names in ({"active"}, {"active", "retired", "disabled"}))
        receipt = _decode(project._read(history, "active", private=True), "hooks")
        _require(type(receipt) is dict and set(receipt) == {"proposal", "approval", "signature"})
        proposal = receipt["proposal"]
        _require(type(proposal) is dict and proposal.get("product") == product
                 and set(proposal) == {"version", "product", "generation", "config", "checkout",
                                       "boundary", "settings"}
                 and type(proposal["version"]) is int and proposal["version"] == 1
                 and type(proposal["generation"]) is int and proposal["generation"] == generation
                 and identifier(proposal["config"])
                 and all(type(proposal[k]) is str and len(proposal[k]) == 64
                         for k in ("checkout", "boundary", "settings"))
                 and type(receipt["signature"]) is list
                 and all(type(n) is int for n in receipt["signature"])
                 and sha256(_json(proposal)).hexdigest() == receipt["approval"])
        if "disabled" in names:
            signature = _signature(history, "retired", receipt["proposal"])
            _require(project._read(history, "disabled", private=True) == _json(signature))
            return "disabled", None
        return "active", receipt


def _inspect(root, project_info, product, *, retiring=False):
    directory, _, state, _, _ = project_info
    generation = _generation(state, product)
    status, receipt = _history(state, product, generation)
    folder, name = _TARGETS[product]
    if project._entry(directory, folder) is not None:
        with project._directory(directory, folder) as target:
            environment._check_owner(os.fstat(target), directory=True)
            if not retiring:
                _require(set(os.listdir(target)) == ({name} if receipt else set()),
                         "existing_hook_settings")
            if receipt:
                _require(_signature(target, name, receipt["proposal"]) == receipt["signature"],
                         "hook_settings_changed")
    else:
        _require(receipt is None, "hook_settings_changed")
    if receipt and not retiring:
        config = Path(project.PRIVATE) / receipt["proposal"]["config"]
        expected = _proposal(root, project_info, product, config, generation,
                             _automatic(receipt["proposal"]))
        _require(receipt["proposal"] == expected, "hook_config_changed")
    return status, generation, receipt


def _inventory(root, project_info):
    records = {product: _inspect(root, project_info, product) for product in _TARGETS}
    found = any(record[2] for record in records.values())
    _require(environment.hook_findings(root) == (["project_hooks"] if found else []),
             "hook_config_unverified")
    return records


def _planned(root, info, product, config, auto_resume):
    _, generation, active = _inventory(root, info)[product]
    _require(active is None, "already_registered")
    proposal = _proposal(root, info, product, config, generation + 1, auto_resume)
    return proposal, sha256(_json(proposal)).hexdigest()


def plan(root, *, product, config, auto_resume=False):
    """Describe exactly one product's registration without creating any files."""
    with _project(root, product) as info:
        _, approval = _planned(root, info, product, config, auto_resume)
        return _result(product, "plan", approval=approval, **_settings(product, auto_resume))


def apply(root, *, product, config, approval, auto_resume=False):
    """Create one new settings file. Existing settings are never merged or replaced."""
    with _project(root, product, write=True) as info:
        directory, _, state, _, _ = info
        proposal, expected = _planned(root, info, product, config, auto_resume)
        _require(type(approval) is str and approval == expected, "approval_mismatch")
        label = f"hooks-{product}-{proposal['generation']}"
        os.mkdir(label, 0o700, dir_fd=state)
        os.fsync(state)
        folder, name = _TARGETS[product]
        if project._entry(directory, folder) is None:
            os.mkdir(folder, 0o700, dir_fd=directory)
            os.fsync(directory)
        with project._directory(directory, folder) as target:
            environment._check_owner(os.fstat(target), directory=True)
            _require(not os.listdir(target), "existing_hook_settings")
            project._create(target, name, _json(_settings(product, auto_resume)))
            signature = _signature(target, name, proposal)
        with project._directory(state, label) as history:
            receipt = dict(proposal=proposal, approval=expected, signature=signature)
            project._create(history, "active", _json(receipt))
        _inventory(root, info)
        return _result(product, "active")


def status(root, *, product):
    with _project(root, product, allow_stop=True) as info:
        current, _, _ = _inventory(root, info)[product]
        return _result(product, current)


def only_managed(root):
    """True only when at least one intact registration accounts for all project Hooks."""
    try:
        with _project(root, "codex") as info:
            return any(record[2] for record in _inventory(root, info).values())
    except (Refusal, OSError, ValueError, OverflowError):
        return False


def _retire(target, name, history):
    # Linux RENAME_NOREPLACE. Python's rename() can overwrite an existing destination.
    rename = getattr(ctypes.CDLL(None), "renameat2", None)
    _require(rename is not None and rename(target, os.fsencode(name), history, b"retired", 1) == 0,
             "hook_retirement_failed")
    os.fsync(history)
    os.fsync(target)


def disable(root, *, product):
    """Move only our unchanged file to its private archive, even after STOP."""
    with _project(root, product, write=True, allow_stop=True) as info:
        directory, _, state, _, _ = info
        current, generation, receipt = _inspect(root, info, product, retiring=True)
        if not receipt:
            return _result(product, current)
        folder, name = _TARGETS[product]
        with project._directory(directory, folder) as target, \
                project._directory(state, f"hooks-{product}-{generation}") as history:
            _require(receipt["signature"] == _signature(target, name, receipt["proposal"]), "hook_settings_changed")
            _retire(target, name, history)
            retired = _signature(history, "retired", receipt["proposal"])
            _require(retired[:2] == receipt["signature"][:2])
            project._create(history, "disabled", _json(retired))
        return _result(product, "disabled")


def _indicate(state, product, stage, status):
    """Last reconciled phase only. Never store Hook input or grant authority here."""
    name = "observer-compact-" + product
    temporary = name + "-" + os.urandom(12).hex()
    try:
        if project._entry(state, name):
            previous = _decode(project._read(state, name, private=True), "observer")
            if not isinstance(previous, dict) or previous.get("format") != "compact-1":
                return
        project._create(state, temporary, _json(dict(format="compact-1", stage=stage, status=status)))
        os.replace(temporary, name, src_dir_fd=state, dst_dir_fd=state)
    except (OSError, Refusal):
        pass  # A display marker is never required for recovery.


def handle(root, *, product, stage, event):
    """Reconcile trusted local records. Only the CLI can confirm that it wrote a notice."""
    # Only the explicit recovery command can emit UnattendedResume.
    allowed = {**_EVENTS, "unattended": "UnattendedResume"}
    _require(type(stage) is str and stage in allowed and type(event) is dict
             and event.get("hook_event_name") == allowed[stage], "event_stage_mismatch")
    with _project(root, product) as info:
        _, _, receipt = _inventory(root, info)[product]
        _require(receipt is not None, "hook_not_registered")
        config = Path(project.PRIVATE) / receipt["proposal"]["config"]
        incoming = {"product": product, **event}
        resolver = None
        if _automatic(receipt["proposal"]):
            from .codex_recovery import resolve

            def resolver(data):
                return resolve(info[2], receipt, data, stage, incoming)

        result, context = resume_cli.reconcile(root, config, stage, incoming, registered=True,
                                               automatic=resolver)
        _require(_inventory(root, info)[product][2] == receipt, "hook_config_changed")
        _indicate(info[2], product, stage, result["status"])
        return result, context
