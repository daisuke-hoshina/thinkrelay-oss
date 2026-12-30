"""Demonstrate two local programs exchanging text. No real agent, model or account."""

import json
import multiprocessing
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time


def check(condition):
    if not condition:
        raise RuntimeError("handoff not confirmed")


def cli(command, body=None, expected=0):
    result = subprocess.run([sys.executable, "-BPS", "-m", "thinkrelay", *command.split()],
                            input=json.dumps(body), text=True, capture_output=True, timeout=15)
    check(result.returncode == expected and not result.stderr)
    value = json.loads(result.stdout)
    if expected == 0:
        check(value["launch_authorized"] is False)
    return value


def register(role):
    client = dict(project_id="sandbox", role=role, session_id="fixture-" + role,
                  key=secrets.token_hex(32))
    plan = dict(client, expires_at=int(time.time()) + 180)
    # Only the disposable demo joins automatically. Never reuse a real registration.
    preview = cli("connect plan", plan)
    registered = cli("connect register", dict(plan, approval=preview["approval"]))
    return dict(client, registration_id=registered["registration_id"])


def exchange(role, project, env, pipe):
    os.umask(0o077)
    os.environ.clear()
    os.environ.update(env)
    os.chdir(project)
    me = register(role)
    pipe.send("registered")
    check(pipe.recv() == "pair")
    me["pair_id"] = cli("mailbox plan", me)["pair_id"]
    cli("mailbox join", me)
    pipe.send("joined")
    check(pipe.recv() == "begin")

    def send(action, rid, **extra):
        return cli("mailbox " + action, dict(me, request_id=rid, **extra))

    def receive(rid):
        notice = cli("mailbox wait", dict(me, seconds=8))
        check(notice["pending"] == [rid] and "text" not in notice)
        delivery = send("take", rid)
        check(not send("ack", rid, receipt=delivery.pop("receipt"))["duplicate"])
        return delivery

    if role == "thinking_partner":
        text = "大文字に変換\nThinkRelay"
        check(send("request", "task", text=text)["status"] == "pending")
        check(send("request", "task", text=text)["duplicate"])
        answer = receive("task")
        check(answer["kind"] == "reply" and answer["text"] == "THINKRELAY")
        check(send("request", "second", text="停止の確認")["status"] == "pending")
        check(receive("second")["kind"] == "stop")
        check(cli("mailbox status", me)["pending"] == [])
    else:
        task = receive("task")
        instruction, word = task["text"].splitlines()
        check(task["kind"] == "request" and instruction == "大文字に変換")
        check(send("reply", "task", text=word.upper())["status"] == "answered")
        check(receive("second")["kind"] == "request")
        check(send("stop", "second")["status"] == "stop_requested")
        denied = cli("mailbox reply", dict(me, request_id="second", text="late"), expected=2)
        check(denied["decision"] == "hold")
    pipe.send("ok")


def demo(base):
    home = base / "home"
    project = base / "project"
    home.mkdir(mode=0o700)
    project.mkdir(mode=0o700)
    env = dict(HOME=str(home), PATH="/usr/bin:/bin", LANG="C.UTF-8", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL="/dev/null", GIT_ALLOW_PROTOCOL="",
               PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    options = dict(cwd=project, env=env, umask=0o077)
    subprocess.run(["/usr/bin/git", "init", "--template=", "-q"], **options, check=True)
    setup = subprocess.run([sys.executable, "-BPS", "-m", "thinkrelay", "setup",
                            "--project-id", "sandbox"], **options, capture_output=True,
                           stdin=subprocess.DEVNULL, timeout=10, check=True)
    check(json.loads(setup.stdout)["launch_authorized"] is False)
    context = multiprocessing.get_context("fork")
    children = []
    try:
        # Register sequentially: changing the registry invalidates earlier plans.
        # Pipes carry only setup barriers. All task text travels through the mailbox.
        for role in ("hub", "thinking_partner"):
            pipe, end = context.Pipe()
            child = context.Process(target=exchange, args=(role, project, env, end))
            child.start()
            end.close()
            children.append((child, pipe))
            check(pipe.poll(25) and pipe.recv() == "registered")
        for signal, expected in (("pair", "joined"), ("begin", "ok")):
            for _, pipe in children:
                pipe.send(signal)
            for _, pipe in children:
                check(pipe.poll(25) and pipe.recv() == expected)
        for child, _ in children:
            child.join(timeout=5)
            check(child.exitcode == 0)
    finally:
        for child, pipe in children:
            pipe.close()
            if child.is_alive():
                child.terminate()
            child.join(timeout=5)
    return dict(synthetic=True, request="received", reply="collected", duplicate_suppressed=True,
                hub_stop="received_by_tp", late_reply="held", external_sessions=0, model_calls=0)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temporary:
        print(json.dumps(demo(Path(temporary))))
