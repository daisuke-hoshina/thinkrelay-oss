"""Local Connect demo with a disposable project, one waiter and two notifications."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
import time


def demo(base):
    repo, home = base / "project", base / "home"
    repo.mkdir(mode=0o700)
    home.mkdir(mode=0o700)
    env = dict(PATH="/usr/bin:/bin", HOME=str(home), LANG="C.UTF-8",
               PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
               GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null", GIT_ALLOW_PROTOCOL="")
    subprocess.run(["/usr/bin/git", "init", "--template=", "-q"], cwd=repo, env=env,
                   umask=0o077, check=True)

    def cli(args, body=None):
        result = subprocess.run([sys.executable, "-BPS", "-m", "thinkrelay", *args],
                                input=json.dumps(body), cwd=repo, env=env, umask=0o077,
                                text=True, capture_output=True, timeout=12, check=True)
        reply = json.loads(result.stdout)
        if reply["launch_authorized"] is not False:
            raise RuntimeError("unexpected_authorization")
        return reply

    role = dict(project_id="synthetic", role="hub")
    cli(["setup", "--project-id", role["project_id"]])
    receiver = dict(session_id="synthetic-receiver", key=secrets.token_hex(32))
    selection = dict(role, **receiver, expires_at=int(time.time()) + 300)
    plan = cli(["connect", "plan"], selection)
    # Synthetic choice only. Never auto-confirm a plan for a live session.
    result = cli(["connect", "register"], dict(selection, approval=plan["approval"]))
    target = dict(role, registration_id=result["registration_id"])
    bound = dict(target, **receiver)
    notification = dict(target, notice_id="notice-1")
    with ThreadPoolExecutor(max_workers=1) as pool:
        waiting = pool.submit(cli, ["connect", "wait"], dict(bound, seconds=5))
        time.sleep(0.25)
        first = cli(["connect", "notify"], notification)
        second = cli(["connect", "notify"], notification)
        received = waiting.result()
    resumed = cli(["connect", "resume"], bound)
    if (first["duplicate"] or not second["duplicate"] or received["pending"] != ["notice-1"]
            or resumed["pending"] != received["pending"]):
        raise RuntimeError("delivery_unverified")
    cli(["connect", "ack"], dict(notification, **receiver))
    status = cli(["connect", "status"], role)
    revoked = cli(["connect", "revoke"], target)
    return dict(synthetic=True, notified=1, duplicates=1, pending=status["pending"],
                acknowledged=status["acknowledged"], registration=revoked["status"],
                model_calls=0, launch_authorized=False)


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        print(json.dumps(demo(Path(directory))))
