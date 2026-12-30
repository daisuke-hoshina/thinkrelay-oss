"""TP-only contracts and private, per-attempt artifacts for bounded CPU jobs."""
import os
from pathlib import Path
import stat
import subprocess
import tempfile

from . import experiment, experiment_io, experiment_policy, long_runner, project
from .adapter import digest, encode
from .experiment import _require
from .validation import Hold, fields

PROFILE = "python-long-cpu-v1"
_OPTIONS = ("argv", "wall_seconds", "memory_mib", "output_bytes", "metrics")
_EXTRA = ("cpu_seconds", "processes", "monitor")


def validate(task):
    fields(task, "experiment", "resource", "id", "spec")
    spec = task["spec"]
    _require(task["resource"] == PROFILE and type(spec) is dict and
             all(k in spec for k in _EXTRA) and all(type(k) is str for k in spec))
    try:
        common = {k: v for k, v in spec.items() if k not in _EXTRA}
        checked = experiment_policy._validated_copy(common, max_wall_seconds=86400)
    except (TypeError, ValueError):
        raise Hold("invalid_experiment", "experiment") from None
    _require(type(task["id"]) is str and task["id"] == checked["job_id"])
    count = spec["processes"]
    _require(type(count) is int and count in (1, 2) and checked["memory_mib"] >= 16 * count)
    _require(type(spec["cpu_seconds"]) is int and count < spec["cpu_seconds"] <= 86400)
    _require(type(spec["monitor"]) is str and spec["monitor"] in ("cpu", "mock_gpu"))
    return dict(checked, **{k: spec[k] for k in _EXTRA})


def describe(root, job_id, *, argv, wall_seconds, cpu_seconds, memory_mib,
             output_bytes, metrics, processes=1, monitor="cpu"):
    spec = experiment._description(root, job_id, argv=argv, wall_seconds=wall_seconds,
                                   memory_mib=memory_mib, output_bytes=output_bytes, metrics=metrics)
    spec.update(cpu_seconds=cpu_seconds, processes=processes, monitor=monitor)
    task = dict(id=job_id, resource=PROFILE, spec=spec)
    task["spec"] = validate(task)
    return task


def confirm(root, task):
    spec = validate(task)
    actual = describe(root, task["id"], **{k: spec[k] for k in _OPTIONS + _EXTRA})
    _require(encode(task) == encode(actual), "experiment_changed")


def identity(plan, target, task, attempt):
    return dict(job_id=task["id"], attempt=attempt, plan_sha256=digest(encode([plan, target])))


def _name(identity):
    return "experiment-" + digest(encode(identity))


def _checkpoint(parent, previous, bound, maximum):
    with project._directory(parent, _name(previous)) as saved:
        info = os.fstat(saved)
        _require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700,
                 "unsafe_experiment_registry")
        with experiment._source(saved, "checkpoint.bin", maximum) as stream:
            data = stream.read(maximum + 1)
        _require(0 < len(data) <= maximum and digest(data) == bound, "checkpoint_changed")
        return data


def execute(root, task, attempt_id, verify, *, sensor, checkpoint=None):
    """Only after durable start/resume intent. No model-controlled path or process."""
    spec = validate(task)
    try:
        verify()
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="relay-long-") as tmp:
            work = Path(tmp)
            experiment._snapshot(root, spec, work, verify)
            with experiment._artifacts(root) as parent:
                if checkpoint is not None:
                    previous = dict(attempt_id, attempt=attempt_id["attempt"] - 1)
                    data = _checkpoint(parent, previous, checkpoint, spec["output_bytes"])
                    with (work / "checkpoint.bin").open("xb") as fp:
                        fp.write(data)
                    (work / "checkpoint.bin").chmod(0o400)
                name = _name(attempt_id)
                os.mkdir(name, 0o700, dir_fd=parent)
                os.fsync(parent)
                with project._directory(parent, name) as out:
                    paused, output = long_runner.run(work, spec, verify, sensor)
                    verify()
                    filename = "checkpoint.bin" if paused else "output.bin"
                    project._create(out, filename, output)
                    verify()
                    if paused:
                        receipt = dict(attempt_id, state="paused", checkpoint_sha256=digest(output),
                                       all_exited=True, outcome_known=True, checkpoint_complete=True)
                        return "paused", dict(slot=task["id"], receipt=receipt)
                    count = output.count(b"\n") + int(bool(output) and not output.endswith(b"\n"))
                    stats = dict(count=count, progress=100, passed=True)
                    allowed = spec["metrics"]
                    metrics = experiment_io.summary({k: stats[k] for k in allowed}, allowed)
                    return "checked", dict(slot=task["id"], metrics=metrics)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise Hold("experiment_unverified", "experiment") from None
