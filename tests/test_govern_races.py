"""M04 の競合・中断。別の接続から枠を確認し、合成実行先の生の到着数も検査する。"""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from select import select
import subprocess
import sys
from threading import Barrier, Event

import thinkrelay
from thinkrelay.governance import Governance
from thinkrelay.validation import Refusal

from govern_support import GovernanceCase, job, receipt


class ReservationRaces(GovernanceCase):
    def reserve_both(self, **limits):
        self.record(**limits)
        barrier = Barrier(2, timeout=10)

        def reserve(case):
            governance = Governance(self.connection())
            barrier.wait()
            try:
                return governance.reserve("D1", job(case=case))["state"]
            except Refusal:
                return "refused"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reserve, ["one", "two"]))
        self.reopen()
        return results

    def test_count_limit_allows_only_one_reservation(self):
        self.assertCountEqual(self.reserve_both(limit=1, budget=20), ["reserved", "refused"])
        self.totals(reserved=1, reserved_cost=10, remaining=0)

    def test_budget_limit_allows_only_one_reservation(self):
        self.assertCountEqual(self.reserve_both(limit=2, budget=10), ["reserved", "refused"])
        self.totals(reserved=1, reserved_cost=10, remaining=1)

    def test_both_fit_at_exact_limit(self):
        self.assertEqual(self.reserve_both(limit=2, budget=20), ["reserved", "reserved"])
        self.totals(reserved=2, reserved_cost=20, remaining=0)

    def test_revoke_during_launch_keeps_the_committed_cost(self):
        key = self.start(limit=2, budget=20)
        other = self.reserve(case="two")
        entered, release = Event(), Event()

        def launch(rid, data):
            entered.set()
            if not release.wait(15):
                raise TimeoutError
            return self.launch(rid, data)

        with ThreadPoolExecutor(max_workers=1) as pool:
            executor = Governance(self.connection())
            pending = pool.submit(executor.execute, key, launch)
            try:
                self.assertTrue(entered.wait(10))
                self.g.revoke(self.partner, "D1", "revoke-inflight")
                self.totals(used=1, spent=10, remaining=0, revoked=True)
                self.blocked(other)
            finally:
                release.set()
            self.assertEqual(pending.result(timeout=10)["state"], "verified")
        self.reopen()
        self.assertEqual(self.calls, [(key, job())])
        self.totals(used=1, spent=10, remaining=0, revoked=True)
        self.blocked(key)
        self.blocked(other)

    def test_stop_during_launch_keeps_only_the_committed_job(self):
        key = self.start(limit=2, budget=20)
        other = self.reserve(case="two")

        def launch(rid, data):
            self.stop.touch()
            return self.launch(rid, data)

        self.assertEqual(self.g.execute(key, launch)["state"], "verified")
        self.reopen()
        self.blocked(other)
        self.assertEqual(self.calls, [(key, job())])
        self.assertEqual(self.g.status("D1")["spent"], 10)


class ProcessTests(GovernanceCase):
    def worker(self, action, **fields):
        # 子にもアプリ本体の import 先だけを明示する。各回の作業先とホームは一時領域。
        home = self.root / "empty-home"
        home.mkdir(exist_ok=True)
        env = dict(PATH="/usr/bin:/bin", HOME=str(home), LANG="C.UTF-8",
                   PYTHONPATH=str(Path(thinkrelay.__file__).resolve().parents[1]))
        args = [sys.executable, "-BPS", str(Path(__file__).with_name("govern_process.py").resolve())]
        proc = self.enterContext(subprocess.Popen(args, cwd=self.root, env=env, text=True,
                                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                 stderr=subprocess.PIPE))
        data = dict(action=action, registry=self.registry, hub=self.hub, now=self.now.isoformat(), **fields)
        proc.stdin.write(json.dumps(data) + "\n")
        proc.stdin.flush()
        self.assertTrue(select([proc.stdout], [], [], 15)[0])
        if proc.stdout.readline() != "ready\n":
            self.fail(proc.communicate(timeout=10)[1])
        return proc

    def release(self, workers, code=0):
        for worker in workers:
            worker.stdin.write("go\n")
            worker.stdin.flush()
        results = []
        for worker in workers:
            stdout, stderr = worker.communicate(timeout=20)
            self.assertEqual(worker.returncode, code, stderr)
            results.append(stdout.strip())
        return results

    def arrivals(self):
        return (self.root / "launches").read_text(encoding="utf-8").splitlines()

    def test_different_decisions_compete_for_one_logical_execution(self):
        self.record()
        self.record(decision_id="D2", source_ref="human-2")
        workers = [self.worker("reserve", decision_id="D1", job=job()),
                   self.worker("reserve", decision_id="D2", job=job(cost=5))]
        self.assertCountEqual(self.release(workers), ["reserved", "refused"])
        self.reopen()
        states = [self.g.status(key) for key in ("D1", "D2")]
        self.assertEqual(sum(s["reserved"] for s in states), 1)
        self.assertEqual(sum(s["used"] for s in states), 0)

    def test_same_reservation_launches_once_across_processes(self):
        key = self.start()
        workers = [self.worker("execute", run_id=key) for _ in range(2)]
        self.assertCountEqual(self.release(workers), ["verified", "refused"])
        self.reopen()
        self.totals(used=1, spent=10, remaining=0)
        self.run_state(key, "verified")
        self.assertEqual(self.arrivals(), [key])

    def test_lost_response_survives_process_exit_and_reconciliation(self):
        key = self.start(limit=2, budget=20)
        self.release([self.worker("crash", run_id=key)], code=74)
        self.assertEqual(self.arrivals(), [key])
        self.reopen()
        self.run_state(key, "unknown")
        self.totals(used=1, spent=10)
        self.assertEqual(self.release([self.worker("execute", run_id=key)]), ["refused"])
        with self.assertRaises(Refusal):
            self.g.reserve("D1", job(case="two"))
        self.g.reconcile(key, receipt(key))
        self.reopen()
        self.totals(used=1, spent=10, remaining=1)
        self.run_state(key, "verified")
        self.assertEqual(self.arrivals(), [key])
