"""Create two synthetic projects and a request for the local CLI examples."""

import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path


def project(root: Path) -> dict:
    root.mkdir(mode=0o700)
    for directory in ("store", "inbox", "src"):
        (root / directory).mkdir(mode=0o700)

    def member(role, product, session, generation, **grants):
        return {
            "role": role,
            "product": product,
            "session": f"{root.name}-{session}",
            "generation": generation,
            "grants": grants,
        }

    return {
        "root": str(root),
        "store": str(root / "store"),
        "inbox": str(root / "inbox"),
        "members": {
            "p": member("thinking_partner", "codex", "p", 1, request="inbox", read_report="inbox"),
            "h": member("hub", "codex", "h", 1, assign="store", update="store"),
            "s": member("spoke", "codex", "s", 2, submit="inbox", edit="src"),
            "r": member("reviewer", "codex", "r", 1, inspect="src", review="inbox"),
        },
        "task": {
            "owner": "s",
            "generation": 2,
            "implementers": [f"{root.name}-s"],
            "base_sha": "a" * 40,
            "target_sha": "b" * 40,
        },
        "startup": {"complete": True, "hooks": []},
    }


def prepare(destination: Path) -> None:
    """Only initialize a new directory, never reuse an existing project."""
    destination.mkdir(mode=0o700)
    base = destination.resolve(strict=True)

    def save(name, **fields):
        with (base / name).open("x", encoding="utf-8") as file:
            json.dump({"schema_version": 1, **fields}, file, indent=2)
            file.write("\n")

    projects = {name: project(base / name) for name in ("A", "B")}
    save("registry.json", projects=projects)
    save("hub.json", project_id="A", member_id="h", session="A-h", generation=1)
    save("spoke.json", project_id="A", member_id="s", session="A-s", generation=2)
    save("update.json", project_id="A", role="hub", operation="update",
         target="store", owner_generation=2)

    # This is an example request. The CLI does not launch an agent.
    save("partner.json", project_id="A", member_id="p", session="A-p", generation=1)
    now = datetime.now(timezone.utc)
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    refs = dict(spec_ref="spec-1", policy_ref="policy-1", scope_ref="src",
                deadline=(now + timedelta(hours=1)).strftime(fmt))
    envelope = dict(project_id="A", request_id="demo-1", sent_at=now.strftime(fmt))
    save("request.json", **envelope, message_id="m-1", kind="request",
         sender="p", recipient="h", reply_to=None,
         payload=dict(**refs, goal_ref="goal-1", exclusions_ref="exclude-1",
                      criteria_ref="checks-1", task_ids=["aggregate"], review_required=True))
    save("dispatch.json", **envelope, message_id="m-2", kind="dispatch",
         sender="h", recipient="s", reply_to="m-1", task_id="aggregate",
         dispatch_id="d-1", attempt=1, owner_generation=2,
         payload=dict(**refs, depends_on=[]))

    # A declarative description only. The example never writes to this target.
    projects["A"]["startup"]["hooks"].append(
        {"kind": "write", "target": projects["B"]["store"]}
    )
    save("shared-hook.json", projects=projects)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, help="a directory that does not yet exist")
    args = parser.parse_args()
    try:
        prepare(args.destination)
    except OSError as error:
        parser.error(str(error))
