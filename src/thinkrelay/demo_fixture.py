"""M02-09 の合成デモ専用。各担当の子プロセスで実行する固定の教材と検査。"""

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from time import monotonic_ns


SPEC = (
    "入力は UTF-8 の JSON 配列。各要素には job_id と status が一つずつ必要。"
    "余分なキーや重複キーは不可。job_id は空や空白だけではない文字列で、"
    "変換せずに比較し、配列内の重複は禁止。status は success または failed。"
    "正常時は失敗した ID のみを入力順の JSON 配列で標準出力に返し終了コード 0。"
    "失敗がなければ空配列。入力不正は全体を棄却して終了コード 2、標準出力は空、"
    "標準エラーに入力本文を含まない理由を返す。"
)

PROGRAM = '''import json
import sys


def unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError
    return dict(pairs)


try:
    jobs = json.loads(sys.stdin.buffer.read().decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(jobs, list):
        raise ValueError
    seen, failed = set(), []
    for job in jobs:
        if not isinstance(job, dict) or job.keys() != {"job_id", "status"}:
            raise ValueError
        key = job["job_id"]
        if (not isinstance(key, str) or not key.strip() or key in seen
                or job["status"] not in ("success", "failed")):
            raise ValueError
        seen.add(key)
        if job["status"] == "failed":
            failed.append(key)
except (ValueError, RecursionError):
    print("invalid jobs", file=sys.stderr)
    sys.exit(2)
print(json.dumps(failed))
'''
BROKEN = PROGRAM.replace("json.dumps(failed)", 'json.dumps(failed or (["A"] if jobs else []))')


def _cases():
    # 実装とは独立した、仕様からの入出力例。None は入力全体の棄却を表す。
    mixed = [{"job_id": "C", "status": "failed"}, {"job_id": "A", "status": "success"},
             {"job_id": "B", "status": "failed"}]
    success = mixed[1]
    examples = [
        ("mixed", mixed, ["C", "B"]),
        ("all-success", [success], []),
        ("empty", [], []),
        ("unicode", [dict(mixed[0], job_id=name) for name in ("雪", " 雪 ")], ["雪", " 雪 "]),
        ("duplicate", [success, dict(success, status="failed")], None),
        ("unknown", [dict(success, status="pending")], None),
        ("missing", [{"job_id": "X"}], None),
        ("missing-id", [{"status": "failed"}], None),
        ("non-array", {}, None),
        ("non-object", [None], None),
        ("extra", [dict(success, extra=True)], None),
        ("blank", [dict(success, job_id=" \t")], None),
        ("empty-id", [dict(success, job_id="")], None),
        ("invalid-id", [dict(success, job_id=3)], None),
        ("partial", [mixed[0], {}], None),
    ]
    inputs = [dict(case=name, input=json.dumps(value, ensure_ascii=False), expected=expected)
              for name, value, expected in examples]
    return inputs + [
        dict(case="malformed", input="[", expected=None),
        dict(case="duplicate-key", input='[{"job_id":"a","job_id":"b","status":"failed"}]', expected=None),
        dict(case="invalid-utf8", input_hex=b'[{"job_id":"\xff","status":"failed"}]'.hex(), expected=None),
    ]


def _require(condition):
    if not condition:
        raise ValueError("unexpected demo data")


def _digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _canonical(value):
    return json.dumps(value, sort_keys=True, allow_nan=False)


def _public(case):
    return {k: v for k, v in case.items() if k != "expected"}


def _run(program, case):
    raw = case["input"].encode() if "input" in case else bytes.fromhex(case["input_hex"])
    run = subprocess.run([sys.executable, "-IBS", "-c", program], input=raw, capture_output=True,
                         env={"PATH": os.defpath, "LANG": "C.UTF-8"}, timeout=5)
    expected = case["expected"]
    if expected is None:
        passed = run.returncode == 2 and not run.stdout and run.stderr == b"invalid jobs\n"
    else:
        passed = run.returncode == 0 and not run.stderr and json.loads(run.stdout) == expected
    return dict(case=case["case"], passed=passed, output=run.stdout.decode().rstrip("\n"),
                code=run.returncode, stderr=run.stderr.decode())


def _check_diff(diff, files):
    """通常の Git が空の基点から作った、許可した二ファイルだけの差分を検査する。"""
    lines = iter(diff.removesuffix("\n").split("\n"))
    for name, contents in files.items():
        _require(next(lines) == f"diff --git a/{name} b/{name}")
        _require(next(lines) == "new file mode 100644")
        index = re.fullmatch(r"index 0{4,40}\.\.([0-9a-f]{4,40})", next(lines))
        data = contents.encode()
        blob = hashlib.sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False)
        _require(index and blob.hexdigest().startswith(index[1]))
        _require(next(lines) == "--- /dev/null" and next(lines) == f"+++ b/{name}")
        content_lines = contents.splitlines()
        _require(next(lines) == f"@@ -0,0 +1,{len(content_lines)} @@")
        for line in content_lines:
            _require(next(lines) == "+" + line)
    _require(next(lines, None) is None)


def _conditions():
    return json.dumps(_cases(), indent=2) + "\n"


def _inspect(code, conditions, diff, base_sha, target_sha, spec_ref):
    # Git から受け取る文字列は照合用。実行するソースはこのモジュールの定数に限定。
    program = PROGRAM if code == PROGRAM else BROKEN
    _require(program == code and conditions == _conditions())
    _check_diff(diff, {"cases.json": conditions, "jobs.py": program})
    snapshot = dict(base_sha=base_sha, target_sha=target_sha, spec_ref=spec_ref,
                    conditions_ref=_digest(conditions))
    results = [_run(program, case) for case in _cases()]
    evidence = dict(snapshot, diff=diff, results=results,
                    failed=[r["case"] for r in results if not r["passed"]],
                    failed_job_ids=json.loads(results[0]["output"]))
    snapshot["evidence_ref"] = _digest(_canonical(evidence))
    return snapshot, evidence


def _review(stage, snapshot, evidence):
    # 判定側でも固定された差分と全検査結果を再現し、証拠のすり替えを検出する。
    _require(snapshot["evidence_ref"] == _digest(_canonical(evidence)))
    _require(all(evidence[key] == snapshot[key] for key in ("base_sha", "target_sha", "spec_ref", "conditions_ref")))
    before, proof = _inspect(BROKEN if stage == "review1" else PROGRAM, _conditions(),
                             evidence["diff"], snapshot["base_sha"], snapshot["target_sha"],
                             snapshot["spec_ref"])
    _require(before == snapshot and _canonical(proof) == _canonical(evidence))
    results = [dict(_public(case), **{k: v for k, v in result.items() if k != "passed"})
               for case, result in zip(_cases(), proof["results"], strict=True)]
    form = dict(verdict="reject|pass", failed=["case name, in test order, or an empty list"],
                target_sha="string", evidence_ref="string")
    request = dict(snapshot=before, diff=proof["diff"], results=results, expected=form)
    answer = dict(verdict="reject" if proof["failed"] else "pass", failed=proof["failed"],
                  target_sha=before["target_sha"], evidence_ref=before["evidence_ref"])
    return request, answer


def _broken_file(*, repair=None):
    # 更新対象を開いた後、同じ記述子で内容・実体を再確認してから書き直す。
    flags = os.O_RDONLY if repair is None else os.O_RDWR
    fd = os.open("jobs.py", flags | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb" if repair is None else "r+b") as file:
        st = os.fstat(file.fileno())
        _require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1)
        _require(file.read(len(BROKEN.encode()) + 1) == BROKEN.encode())
        current = st.st_dev, st.st_ino, st.st_ctime_ns
        if repair is not None:
            _require(current == repair)
            file.seek(0)
            file.write(PROGRAM.encode())
            file.truncate()
        return current


def _task(stage):
    if stage == "aggregate":
        form = dict(select="failed|success", field="job_id|status", order="input|sorted",
                    invalid="reject|skip")
        return dict(expected=form), dict(select="failed", field="job_id", order="input", invalid="reject")
    if stage == "tests":
        form = dict(expectations={"<case>": "array of job IDs, null if invalid"})
        request = dict(inputs=[_public(c) for c in _cases()], expected=form)
        return request, dict(expectations={c["case"]: c["expected"] for c in _cases()})
    _require(stage == "fix")
    case = next(c for c in _cases() if c["case"] == "all-success")
    measured = _run(BROKEN, case)
    measured.pop("passed")
    return dict(reproduction=dict(_public(case), **measured),
                expected=dict(no_failures="empty|first|error")), dict(no_failures="empty")


def _reply(data):
    print(json.dumps(data), flush=True)


def main():
    started = monotonic_ns()
    stage = sys.argv[1]
    data = json.loads(sys.stdin.buffer.readline())
    if stage == "inspect":
        _reply(_inspect(**data))
        return
    review = stage in ("review1", "review2")
    original = _broken_file() if stage == "fix" else None
    request, answer = _review(stage, **data) if review else _task(stage)
    _reply(dict(request, stage=stage, spec=SPEC))
    selection = json.loads(sys.stdin.buffer.readline())
    if selection is not None:
        if stage != "tests":
            _require(_canonical(selection) == _canonical(answer))
        answer = selection
    result = {}
    if stage == "tests":
        # 担当者が入力ごとに返した期待値から検査ファイルを作り、仕様を照合してから保存する。
        values = answer["expectations"]
        inputs = request["inputs"]
        _require(answer.keys() == {"expectations"} and values.keys() == {c["case"] for c in inputs})
        content = json.dumps([dict(c, expected=values[c["case"]]) for c in inputs], indent=2) + "\n"
        _require(content == _conditions())
        with Path("cases.json").open("xb") as file:
            file.write(content.encode())
    elif review:
        findings = [dict(severity="high", reproduction_ref=name, evidence_ref=answer["evidence_ref"])
                    for name in answer["failed"]]
        result.update(verdict=answer["verdict"], findings=findings, evidence_ref=answer["evidence_ref"])
    elif stage == "fix":
        _broken_file(repair=original)
    else:
        with Path("jobs.py").open("xb") as file:
            file.write(BROKEN.encode())
    _reply(dict(result, pid=os.getpid(), started_ns=started, finished_ns=monotonic_ns()))


if __name__ == "__main__":
    main()
