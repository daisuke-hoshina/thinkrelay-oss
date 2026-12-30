"""一時案件の競合・中断を再現する子プロセス。起動先は重複を抑止しない。"""

from datetime import datetime
import json
import os
from pathlib import Path
import sys

from thinkrelay import Ledger
from thinkrelay.governance import Governance
from thinkrelay.validation import Refusal


def main():
    args = json.loads(sys.stdin.readline())
    now = datetime.fromisoformat(args["now"])
    ledger = Ledger(args["registry"], args["hub"], clock=lambda: now)
    g = Governance(ledger)

    def launch(key, job):
        with Path("launches").open("a", encoding="utf-8") as log:
            log.write(key + "\n")
            log.flush()
            os.fsync(log.fileno())
        if args["action"] == "crash":
            # 外部に届いた後、呼び出し側のプロセスごと応答が失われる。
            os._exit(74)
        return dict(run_id=key, external_id="external-1", evidence_ref="proof-1", artifact_ref="output",
                    expected_count=1, actual_count=1, checked=True, exit_code=0, cost=job["cost"])

    print("ready", flush=True)
    if sys.stdin.readline() != "go\n":
        return
    try:
        if args["action"] == "reserve":
            result = g.reserve(args["decision_id"], args["job"])
        else:
            result = g.execute(args["run_id"], launch)
    except Refusal:
        print("refused")
    else:
        print(result["state"])


if __name__ == "__main__":
    main()
