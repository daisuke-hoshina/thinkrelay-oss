"""M02-07 の合成案件。Git 操作は毎回新規の一時リポジトリだけで行う。"""

from contextlib import chdir
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from test_ledger import project, source
from thinkrelay import Ledger
from thinkrelay.validation import Refusal
from thinkrelay.worktrees import preview, register


IDLE = {"running": False, "shared": False}


class WorktreeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(chdir(self.root))
        self.repo = self.root / "repo"
        self.tree = self.root / "src/wt"
        self.admin = self.repo / ".git/worktrees/wt"
        self.repo.mkdir()
        self.git("init", "--quiet", "--template=", "--initial-branch=main", "--object-format=sha1")
        (self.repo / "item").write_text("original\n")
        (self.repo / ".gitignore").write_text("*.ignored\n")
        self.git("add", ".")
        self.git("commit", "-qm", "first")
        self.base = self.git("rev-parse", "HEAD")
        self.git("commit", "--allow-empty", "-qm", "second")
        self.target = self.git("rev-parse", "HEAD")
        config = project(self.root)
        config["task"].update(base_sha=self.base, target_sha=self.target)
        self.registry = dict(schema_version=1, projects={"A": config})
        self.git("worktree", "add", "-q", "-b", "task", str(self.tree), self.target)
        self.ledger = Ledger(self.registry, source("h"), create=True)
        common = dict(schema_version=1, project_id="A", request_id="job", sent_at="2026-01-01T00:00:00Z")
        refs = dict(scope_ref="src", spec_ref="spec", policy_ref="policy", deadline="2099-01-01T01:00:00Z")
        self.request = dict(**common, kind="request", message_id="req", reply_to=None,
                            sender="p", recipient="h",
                            payload=dict(**refs, goal_ref="goal", exclusions_ref="excluded",
                                         criteria_ref="criteria", review_required=False,
                                         task_ids=["build"]))
        self.dispatch = dict(**common, kind="dispatch", message_id="assign", reply_to="req",
                             sender="h", recipient="s", task_id="build", dispatch_id="d1",
                             attempt=1, owner_generation=2, payload=dict(**refs, depends_on=[]))
        self.ledger.receive(self.request, source("p"))
        self.ledger.receive(self.dispatch, source("h"))
        self.registration = dict(repository="repo", path="src/wt", dispatch_id="d1",
                                 purpose="build", artifact_ref="patch", retention="temporary",
                                 integration_ref="refs/heads/main", shared=False)

    def git(self, *args, linked=False):
        env = dict(PATH=os.defpath, LC_ALL="C", GIT_CONFIG_NOSYSTEM="1",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0")
        return subprocess.check_output(
            ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
             "-c", "user.name=Demo", "-c", "user.email=demo@example.invalid", *args],
            env=env, cwd=self.tree if linked else self.repo, text=True, timeout=10).strip()

    def finish(self, artifact="patch", *, verify=True, **changes):
        register(self.ledger, **dict(self.registration, **changes))
        self.ledger.start("d1", lambda dispatch: "run1", cost=0)
        payload = dict(run_id="run1", evidence_ref="finished", artifact_ref=artifact, target_sha=self.target)
        response = dict(self.dispatch, kind="result", message_id="result", reply_to="assign", sender="s",
                        recipient="h", payload=payload)
        self.ledger.receive(response, source("s"))
        if verify:
            self.ledger.verify("d1", artifact_ref=artifact, target_sha=self.target, tests_ref="tests")

    def preview(self, observation=IDLE):
        return preview(self.ledger, repository="repo", observations={"src/wt": observation})

    def protected(self, reason, observation=IDLE):
        report = self.preview(observation)
        self.assertEqual(report["candidates"], [])
        self.assertIn(reason, next(r["reasons"] for r in report["protected"] if r["path"] == "src/wt"))

    def test_only_registered_verified_worktree_after_reopen(self):
        self.git("remote", "add", "origin", "https://example.invalid/demo.git")
        self.git("worktree", "add", "-q", "--detach", str(self.root / "src/unknown"), self.target)
        self.finish()
        self.ledger = Ledger(self.registry, source("h"))
        report = self.preview()
        self.assertEqual([r["path"] for r in report["candidates"]], ["src/wt"], report)
        result = report["candidates"][0]
        for key, value in self.registration.items():
            self.assertEqual(result[key], value)
        self.assertEqual((result["owner"], result["owner_generation"]), ("s", 2))
        self.assertIn("integrated", result["reasons"])
        self.assertEqual(report["protected"], [dict(path="repo", reasons=["primary"]),
                                               dict(path="src/unknown", reasons=["unregistered"])])

    def test_no_registration(self):
        self.protected("unregistered")

    def test_registered_but_unverified(self):
        register(self.ledger, **self.registration)
        self.protected("unverified")
        self.ledger.start("d1", lambda dispatch: "run1", cost=0)
        self.protected("unverified")

    def test_no_artifact(self):
        self.finish(None, verify=False)
        self.protected("uncollected")

    def test_unmerged_and_then_merged(self):
        self.finish()
        self.git("update-ref", "refs/heads/main", self.base)
        self.protected("unmerged")
        self.git("update-ref", "refs/heads/main", self.target)
        self.assertTrue(self.preview()["candidates"])

    def test_changed_file(self):
        self.finish()
        (self.tree / "item").write_text("modified\n")
        self.protected("modified")

    def test_untracked_and_ignored(self):
        self.finish()
        (self.tree / "x.ignored").touch()
        self.protected("untracked_or_ignored")
        (self.tree / "x.ignored").rename(self.tree / "extra")
        self.protected("untracked_or_ignored")

    def test_wrong_artifact(self):
        self.finish("other-result")
        self.protected("uncollected")

    def test_reported_only(self):
        self.finish(verify=False)
        self.protected("unverified")

    def test_withdrawal(self):
        self.finish()
        self.ledger.withdraw("job")
        self.protected("unverified")

    def test_active_process_or_shared(self):
        self.finish()
        self.protected("running", dict(IDLE, running=True))
        self.protected("shared", dict(IDLE, shared=True))

    def test_missing_observations_and_falsey_values(self):
        self.finish()
        self.assertFalse(preview(self.ledger, repository="repo")["candidates"])
        for data in (None, {}, [], {"running": False}, dict(IDLE, running=0),
                     dict(IDLE, shared=None), dict(IDLE, shared="false"), dict(IDLE, stale=True)):
            with self.subTest(data=data):
                self.protected("observation_unknown", data)

    def test_shared_registration(self):
        self.finish(shared=True)
        self.protected("shared")

    def test_long_term_registration(self):
        self.finish(retention="long_term")
        self.protected("retained")

    def test_worktree_lock(self):
        self.finish()
        self.git("worktree", "lock", str(self.tree))
        self.protected("locked")

    def test_index_lock(self):
        self.finish()
        (self.admin / "index.lock").touch()
        self.protected("locked")

    def test_common_lock(self):
        self.finish()
        (self.repo / ".git/refs/heads/main.lock").touch()
        self.protected("locked")

    def test_merge_in_progress(self):
        self.finish()
        (self.admin / "MERGE_HEAD").write_text(self.target + "\n")
        self.protected("git_in_progress")

    def test_missing_index(self):
        self.finish()
        (self.admin / "index").rename(self.admin / "prior")
        self.protected("git_unavailable")

    def test_staged_only(self):
        self.finish()
        (self.tree / "item").write_text("staged\n")
        self.git("add", "item", linked=True)
        (self.tree / "item").write_text("original\n")
        self.protected("index_changed")

    def test_skip_worktree(self):
        self.finish()
        self.git("update-index", "--skip-worktree", "item", linked=True)
        (self.tree / "item").write_text("hidden\n")
        self.protected("index_changed")

    def test_assume_unchanged(self):
        self.finish()
        self.git("update-index", "--assume-unchanged", "item", linked=True)
        (self.tree / "item").write_text("hidden\n")
        self.protected("index_changed")

    def test_altered_link(self):
        self.finish()
        path = self.tree / ".git"
        path.write_bytes(path.read_bytes())
        self.protected("identity_changed")

    def test_branch_changed_at_same_commit(self):
        self.finish()
        self.git("switch", "-qc", "other-branch", linked=True)
        self.protected("identity_changed")

    def test_new_commit_already_on_integration_branch(self):
        self.finish()
        self.git("commit", "--allow-empty", "-qm", "later", linked=True)
        later = self.git("rev-parse", "task")
        self.git("update-ref", "refs/heads/main", later)
        self.protected("revision_mismatch")

    def test_unmerged_reflog_entry(self):
        self.finish()
        self.git("commit", "--allow-empty", "-qm", "later", linked=True)
        self.git("update-ref", "HEAD", self.target, linked=True)
        self.protected("unmerged")

    def test_missing_object(self):
        self.finish()
        blob = self.git("rev-parse", "HEAD:item")
        path = self.repo / ".git/objects" / blob[:2] / blob[2:]
        path.rename(self.root / "preserved-object")
        self.protected("git_unavailable")

    def test_missing_integration_branch(self):
        self.finish(integration_ref="refs/heads/missing")
        self.protected("git_unavailable")

    def assign_other_scope(self, scope):
        self.finish()
        request = dict(self.request, request_id="job2", message_id="req2",
                       payload=dict(self.request["payload"], scope_ref=str(scope)))
        dispatch = dict(self.dispatch, request_id="job2", dispatch_id="d2",
                        reply_to="req2", message_id="assign2",
                        payload=dict(self.dispatch["payload"], scope_ref=str(scope)))
        self.ledger.receive(request, source("p"))
        self.ledger.receive(dispatch, source("h"))

    def test_other_request_using_same_scope(self):
        self.assign_other_scope("src/wt")
        self.protected("scope_in_use")

    def test_other_request_using_same_absolute_scope(self):
        self.assign_other_scope(self.tree)
        self.protected("scope_in_use")

    def test_other_request_using_parent_scope(self):
        self.assign_other_scope("src")
        self.protected("scope_in_use")

    def test_other_request_using_absolute_parent_scope(self):
        self.assign_other_scope(self.tree.parent)
        self.protected("scope_in_use")

    def test_other_request_using_child_scope(self):
        self.assign_other_scope("src/wt/item")
        self.protected("scope_in_use")

    def test_other_request_using_absolute_child_scope(self):
        self.assign_other_scope(self.tree / "item")
        self.protected("scope_in_use")

    def test_other_request_using_sibling_scope(self):
        Path("src/wt-other").mkdir()
        self.assign_other_scope("src/wt-other")
        self.assertEqual([r["path"] for r in self.preview()["candidates"]], ["src/wt"])

    def test_other_request_using_absolute_sibling_scope(self):
        other = self.tree.with_name("wt-other")
        other.mkdir()
        self.assign_other_scope(other)
        self.assertEqual([r["path"] for r in self.preview()["candidates"]], ["src/wt"])

    def test_registration_replay_and_conflict(self):
        registered = register(self.ledger, **self.registration)
        self.assertEqual(register(self.ledger, **self.registration), registered)
        with self.assertRaises(Refusal):
            register(self.ledger, **dict(self.registration, artifact_ref="other"))
        self.assertEqual(sum(r["action"] == "worktree_registered" for r in self.ledger.events("job")), 1)

    def test_registration_requires_real_link_and_valid_scope(self):
        self.git("worktree", "add", "-q", "--detach", str(self.root / "other"), self.target)
        (self.root / "src/alias").symlink_to(self.tree)
        for invalid in (dict(path="repo"), dict(path="src"), dict(path="src/../src/wt"),
                        dict(path="other"), dict(path="src/alias"), dict(repository="../repo"),
                        dict(purpose=" "), dict(retention=""), dict(shared=0), dict(artifact_ref=""),
                        dict(integration_ref="HEAD"), dict(integration_ref="refs/heads/task"),
                        dict(dispatch_id="unknown")):
            with self.subTest(changes=invalid), self.assertRaises(Refusal):
                register(self.ledger, **dict(self.registration, **invalid))
        self.protected("unregistered")

    def test_registration_after_launch(self):
        self.ledger.start("d1", lambda dispatch: "run1", cost=0)
        with self.assertRaises(Refusal):
            register(self.ledger, **self.registration)
        self.protected("unregistered")

    def test_partial_clone_config(self):
        self.finish()
        self.git("config", "remote.origin.promisor", "true")
        self.protected("git_unavailable")

    def test_stale_hub(self):
        self.finish()
        from copy import deepcopy
        new = deepcopy(self.registry)
        new["projects"]["A"]["members"]["h"].update(generation=2, session="A-h2")
        renewed = Ledger(new, dict(source("h"), generation=2, session="A-h2"))
        with self.assertRaises(Refusal):
            self.preview()
        self.ledger = renewed
        self.assertTrue(self.preview()["candidates"])

    def test_no_writes_or_inherited_git_environment(self):
        self.finish()
        self.git("config", "filter.demo.clean", "echo unexpected > filter-ran")
        attrs = self.repo / ".git/info/attributes"
        attrs.parent.mkdir(exist_ok=True)
        attrs.write_text("item filter=demo\n")
        self.git("config", "core.fsmonitor", "unavailable-fsmonitor")

        def snapshot():
            return {file.relative_to(self.root): (file.stat().st_ctime_ns, file.read_bytes())
                    for file in self.root.rglob("*") if file.is_file()}

        before = snapshot()
        env = dict(GIT_DIR=str(self.root / "missing"), GIT_TRACE=str(self.root / "trace"),
                   GIT_CONFIG_GLOBAL=str(self.root / "missing"))
        with patch.dict(os.environ, env), patch("subprocess.run", wraps=subprocess.run) as calls:
            self.assertTrue(self.preview()["candidates"])
        self.assertTrue(calls.call_count)
        for invocation in calls.call_args_list:
            command, settings = invocation.args[0], invocation.kwargs["env"]
            self.assertIn("core.hooksPath=/dev/null", command)
            self.assertIn("core.fsmonitor=false", command)
            self.assertEqual(settings["GIT_OPTIONAL_LOCKS"], "0")
            self.assertEqual(settings["GIT_ALLOW_PROTOCOL"], "")
            self.assertEqual(settings["GIT_CONFIG_GLOBAL"], os.devnull)
        self.assertEqual(before, snapshot())

    def test_symbolic_integration_ref_is_not_independent(self):
        self.finish()
        self.git("symbolic-ref", "refs/heads/main", "refs/heads/task")
        self.protected("git_unavailable")

    def test_detached_head_can_be_verified(self):
        self.git("switch", "--detach", "-q", linked=True)
        self.finish()
        self.assertTrue(self.preview()["candidates"])

    def test_missing_initial_head(self):
        self.finish()
        (self.admin / "logs/HEAD").write_bytes(b"")
        self.protected("git_unavailable")

    def test_new_owner_grant_excludes_old_path(self):
        self.finish()
        (self.root / "other").mkdir()
        self.registry["projects"]["A"]["members"]["s"]["grants"]["edit"] = "other"
        self.ledger = Ledger(self.registry, source("h"))
        self.protected("owner_changed")

    def test_unavailable_git(self):
        self.finish()
        with patch("subprocess.run", side_effect=FileNotFoundError):
            self.protected("git_unavailable")

    def test_same_branch_checked_out_elsewhere(self):
        self.finish()
        self.git("worktree", "add", "-q", "--force", str(self.root / "src/second"), "task")
        self.protected("shared")

    def test_committed_after_registration(self):
        register(self.ledger, **self.registration)
        self.ledger.start("d1", lambda dispatch: "run1", cost=0)
        (self.tree / "item").write_text("result\n")
        self.git("commit", "-qam", "result", linked=True)
        result = self.git("rev-parse", "task")
        self.registry["projects"]["A"]["task"]["target_sha"] = result
        payload = dict(run_id="run1", evidence_ref="done", artifact_ref="patch", target_sha=result)
        reply = dict(self.dispatch, kind="result", sender="s", recipient="h", message_id="result",
                     reply_to="assign", payload=payload)
        self.ledger.receive(reply, source("s"))
        self.ledger.verify("d1", artifact_ref="patch", target_sha=result, tests_ref="tests")
        self.protected("unmerged")
        self.git("merge", "-q", "--ff-only", "task")
        self.assertEqual(self.preview()["candidates"][0]["initial_sha"], self.target)
