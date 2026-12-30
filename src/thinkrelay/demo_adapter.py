"""M02-09 のローカル教材用アダプター。実担当の回答は宣言的な JSON データに限る。"""

from importlib.resources import files
import json
import os
from pathlib import Path
from queue import Empty, Queue
import subprocess
import sys
from threading import Thread

from .validation import Hold, checked_path, identifier, revision_pair


_EXCHANGE_SECONDS = 600


def _exchange(callback, stage, payload):
    """信頼された同期の受け渡し先を一度呼ぶ。期限後に届く結果は適用しない。"""
    if callback is None:
        return None
    replies = Queue(maxsize=1)

    def ask():
        try:
            result = callback(stage, payload)
        except Exception:
            result = None
        replies.put(result)

    Thread(target=ask, daemon=True).start()
    try:
        reply = replies.get(timeout=_EXCHANGE_SECONDS)
    except Empty:
        raise Hold("demo_exchange_timeout", stage) from None
    if type(reply) is not dict:
        raise Hold("invalid_demo_response", stage)
    return reply


def _line(data):
    return (json.dumps(data, allow_nan=False) + "\n").encode()


def _local(stage, data, *, directory=None, exchange=None, ready=None):
    # アダプターと同じ配布物の固定コードだけを使う。作業先や応答は import しない。
    try:
        script = files("thinkrelay").joinpath("demo_fixture.py").read_text(encoding="utf-8")
        args = [sys.executable, "-IBS", "-c", script, stage]
        env = {"PATH": os.defpath, "LANG": "C.UTF-8"}
        with subprocess.Popen(args, cwd=directory, env=env, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
            try:
                message = _line(data)
                if stage != "inspect":
                    child.stdin.write(message)
                    child.stdin.flush()
                    payload = json.loads(child.stdout.readline())
                    if ready is not None:
                        ready()
                    message = _line(_exchange(exchange, stage, payload))
                stdout, _ = child.communicate(message, timeout=120)
                if child.returncode:
                    raise Hold("demo_mismatch", stage)
                return json.loads(stdout)
            finally:
                if child.poll() is None:
                    child.kill()
    except Hold:
        raise
    except Exception:
        raise Hold("demo_adapter_unavailable", stage) from None


def perform(stage, directory: Path, *, exchange=None, ready=None):
    """Spoke ごとに新しい子を起動。合流後、仕様と一致した場合だけ成果物を作る。"""
    if stage not in ("aggregate", "tests", "fix") or not isinstance(directory, Path):
        raise Hold("invalid_demo_task", "stage")
    location = checked_path(str(Path.cwd() / directory), "demo.directory", {})
    return _local(stage, {}, directory=location, exchange=exchange, ready=ready)


def _revision(base_sha, target_sha, spec_ref):
    revision_pair(dict(base_sha=base_sha, target_sha=target_sha), "demo.snapshot")
    if not identifier(spec_ref):
        raise Hold("invalid_demo_spec", "demo.snapshot")


def inspect_revision(code: str, conditions: str, diff: str, *, base_sha: str, target_sha: str, spec_ref: str):
    """Hub が Git から読み取った固定版を確認し、検査条件・検査証拠を束ねて返す。"""
    _revision(base_sha, target_sha, spec_ref)
    snapshot, evidence = _local("inspect", dict(code=code, conditions=conditions, diff=diff,
                                                 base_sha=base_sha, target_sha=target_sha, spec_ref=spec_ref))
    return snapshot, evidence


def decide(stage, snapshot: dict, evidence: dict, *, exchange=None):
    """初回判定と再判定で別々のプロセスを使い、検査結果を再現する。"""
    if stage not in ("review1", "review2") or type(snapshot) is not dict or type(evidence) is not dict:
        raise Hold("invalid_demo_review", "stage")
    _revision(snapshot.get("base_sha"), snapshot.get("target_sha"), snapshot.get("spec_ref"))
    return _local(stage, dict(snapshot=snapshot, evidence=evidence), exchange=exchange)
