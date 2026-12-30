"""M07 の診断を合成の一覧だけで検査する。実設定や実在のパスは使わない。"""

import builtins
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
from itertools import product
import os
import sqlite3
import subprocess
import unittest
from unittest.mock import patch

from thinkrelay.doctor import diagnose
from thinkrelay.validation import Hold


PATHS = ("root", "store", "inbox", "watch")
PRIVATE = "synthetic-private-471"


def project(name, **changes):
    paths = {field: f"/synthetic/{name}/{field}" for field in PATHS}
    return dict(id=name, notify=name, **paths) | changes


def hook(scope="global", guard="before", destination="current", **extra):
    return dict(scope=scope, guard=guard, destination=destination, **extra)


def inventory(**changes):
    return dict(schema_version=1, target="alpha", inventory_complete=True,
                projects=[project("alpha"), project("beta")], hooks=[]) | changes


class DoctorCase(unittest.TestCase):
    def call(self, data):
        # 辞書の順序変更や、1 と True の置き換えも検出する。
        original = repr(data)
        stream = io.StringIO()
        try:
            with redirect_stdout(stream), redirect_stderr(stream):
                return diagnose(data)
        finally:
            self.assertEqual(stream.getvalue(), "")
            self.assertEqual(repr(data), original)

    def check(self, data, *reasons):
        result = self.call(data)
        self.assertIs(type(result), dict)
        self.assertIs(type(result["schema_version"]), int)
        self.assertIs(type(result["reasons"]), list)
        status = "hold" if reasons else "clear"
        self.assertEqual(result, dict(schema_version=1, status=status, reasons=sorted(reasons)))

    def malformed(self, data):
        with self.assertRaises(Hold) as caught:
            self.call(data)
        error = caught.exception
        self.assertGreaterEqual(len(error.args), 2)
        self.assertTrue(all(type(arg) is str and arg for arg in error.args))
        self.assertNotIn(PRIVATE, repr((error, vars(error))))
        return error.args


class ProjectTests(DoctorCase):
    def test_shared_paths_inside_one_project_are_allowed(self):
        paths = dict.fromkeys(PATHS, "/synthetic/local")
        self.check(inventory(projects=[project("alpha", **paths)]))
        self.check(inventory(projects=[project("alpha", **paths), project("beta")]))

    def test_every_path_pair_detects_equality_and_ancestry_both_ways(self):
        base = "/synthetic/common"
        nested = base + "/sub/dir"
        for left, right in product(PATHS, repeat=2):
            for a, b in ((base, base), (base, nested), (nested, base)):
                with self.subTest(left=left, right=right, a=a, b=b):
                    projects = [project("alpha", **{left: a}), project("beta", **{right: b})]
                    self.check(inventory(projects=projects), "path_overlap")

    def test_common_prefix_is_not_a_whole_component(self):
        for left, right in product(PATHS, repeat=2):
            with self.subTest(left=left, right=right):
                first = project("alpha", **{left: "/synthetic/work"})
                second = project("beta", **{right: "/synthetic/work-2/sub"})
                self.check(inventory(projects=[first, second]))
                self.check(inventory(projects=[second, first], target="beta"))

    def test_comparison_is_case_sensitive_and_anchored_at_root(self):
        first = project("alpha", store="/synthetic/Archive")
        for path in ("/synthetic/archive", "/else/synthetic/Archive", "/synthetic/File"):
            with self.subTest(path=path):
                self.check(inventory(projects=[first, project("beta", watch=path)]))

    def test_notification_routes_use_exact_equality(self):
        for other in ("channel-1", "channel_2", "alpha"):
            projects = [project("alpha", notify="channel"), project("beta", notify=other)]
            self.check(inventory(projects=projects))
        projects = [project("alpha", notify="channel"), project("beta", notify="channel")]
        self.check(inventory(projects=projects), "notify_overlap")

    def test_only_overlaps_involving_target_are_reported(self):
        projects = [project("beta"), project("alpha"),
                    project("gamma", inbox="/synthetic/beta/store/child", notify="beta")]
        self.check(inventory(projects=projects))
        for target in ("beta", "gamma"):
            self.check(inventory(target=target, projects=projects), "path_overlap", "notify_overlap")

    def test_incomplete_inventory_even_without_other_projects(self):
        self.check(inventory(projects=[project("alpha")], inventory_complete=False), "incomplete_inventory")

    def test_diagnosis_does_not_open_paths_or_launch_processes(self):
        data = inventory(hooks=[hook()])
        operations = [(builtins, "open"), (io, "open"), (os, "open"), (os, "stat"), (os, "lstat"),
                      (os, "readlink"), (os, "scandir"), (sqlite3, "connect"), (subprocess, "Popen")]
        with ExitStack() as stack:
            spies = [stack.enter_context(patch.object(module, name, side_effect=AssertionError))
                     for module, name in operations]
            self.check(data)
        for spy in spies:
            spy.assert_not_called()


class HookTests(DoctorCase):
    def test_every_guard_destination_and_scope(self):
        # 列の順は動的な対象、同一案件、別案件、不明な宛先。
        unsafe, foreign, unknown = "unsafe_guard", "foreign_destination", "unknown_hook"
        expectations = {
            "before": [(), (), (foreign,), (unknown,)],
            "after": [(unsafe,), (unsafe,), (unsafe, foreign), (unsafe, unknown)],
            "none": [(unsafe,), (unsafe,), (unsafe, foreign), (unsafe, unknown)],
            "unknown": [(unknown,), (unknown,), (unknown, foreign), (unknown,)],
        }
        destinations = ("current", "alpha", "beta", "unknown")
        for guard, row in expectations.items():
            for destination, reasons in zip(destinations, row, strict=True):
                for scope in ("global", "alpha", "beta"):
                    with self.subTest(scope=scope, guard=guard, destination=destination):
                        data = inventory(hooks=[hook(scope, guard, destination)])
                        self.check(data, *(() if scope == "beta" else reasons))

    def test_target_changes_effective_scope_and_explicit_destination(self):
        data = inventory(hooks=[hook("beta", "after"), hook(destination="alpha")])
        self.check(data)
        self.check(dict(data, target="beta"), "unsafe_guard", "foreign_destination")

    def test_all_findings_sorted_once_independent_of_order(self):
        projects = [project("alpha"), project("beta", root="/synthetic/alpha/root", notify="alpha"),
                    project("gamma", store="/synthetic/alpha/watch", notify="alpha")]
        hooks = [hook("alpha", "after", "beta"), hook("global", "none", "unknown"),
                 hook("global", "unknown", "gamma")] * 2
        for order, rules in ((projects, hooks), (projects[::-1], hooks[::-1])):
            data = inventory(inventory_complete=False, projects=order, hooks=rules)
            self.check(data, "foreign_destination", "incomplete_inventory", "notify_overlap",
                       "path_overlap", "unknown_hook", "unsafe_guard")

    def test_maximum_counts_include_last_project_and_last_hook(self):
        projects = [project("alpha")] + [project(f"p{i}") for i in range(31)]
        hooks = [hook() for _ in range(128)]
        data = inventory(projects=projects, hooks=hooks)
        self.check(data)
        projects[-1]["watch"] = "/synthetic/alpha/inbox"
        hooks[-1]["destination"] = projects[-1]["id"]
        self.check(data, "path_overlap", "foreign_destination")


class ValidationTests(DoctorCase):
    def test_every_field_required_and_extra_keys_rejected(self):
        for section in ("inventory", "projects", "hooks"):
            def item(data):
                return data if section == "inventory" else data[section][-1]

            for key in item(inventory(hooks=[hook()])):
                with self.subTest(section=section, missing=key):
                    data = inventory(hooks=[hook()])
                    del item(data)[key]
                    self.malformed(data)
            for key in (PRIVATE, "command", 3, None):
                with self.subTest(section=section, extra=key):
                    data = inventory(hooks=[hook()])
                    item(data)[key] = PRIVATE
                    self.malformed(data)

    def test_exact_object_and_list_shapes(self):
        for value in (None, 1, False, PRIVATE, [], ()):
            self.malformed(value)
            self.malformed(inventory(projects=[project("alpha"), value]))
            self.malformed(inventory(hooks=[value]))
        for value in (None, 1, True, PRIVATE, {}, (project("alpha"),)):
            self.malformed(inventory(projects=value))
        for value in (None, 0, False, PRIVATE, {}, (hook(),)):
            self.malformed(inventory(hooks=value))

    def test_version_and_completeness_not_interchangeable(self):
        for value in (None, True, False, 0, 2, 1.0, "1", [], {}):
            self.malformed(inventory(schema_version=value))
        for value in (None, 0, 1, 1.0, "false", [], {}):
            self.malformed(inventory(inventory_complete=value))

    def test_project_and_hook_count_bounds(self):
        self.malformed(inventory(projects=[]))
        self.malformed(inventory(projects=[project("alpha")] + [project(f"p{i}") for i in range(32)]))
        self.malformed(inventory(hooks=[hook() for _ in range(129)]))

    def test_duplicate_ids_not_just_duplicate_targets(self):
        for name in ("alpha", "beta"):
            data = inventory()
            data["projects"].append(project("gamma", id=name))
            self.malformed(data)

    def test_target_must_identify_one_listed_project(self):
        for target in (None, [], {}, 1, True, "Alpha", "", PRIVATE, "global", "current", "unknown"):
            self.malformed(inventory(target=target))

    def test_reserved_project_names_are_valid_opaque_notification_routes(self):
        for value in ("global", "current", "unknown"):
            with self.subTest(value=value):
                self.malformed(inventory(projects=[project("alpha"), project("beta", id=value)]))
                self.check(inventory(projects=[project("alpha", notify=value), project("beta")]))

    def test_id_and_notification_bounds(self):
        for value in ("a", "z9-_", "a" + "b" * 62):
            data = inventory(target=value, projects=[project(value)], hooks=[hook(value, "before", value)])
            self.check(data)
        for value in (None, 1, True, {}, [], "", "9id", "_abc", "-abc", "A", "aB", "a.",
                      "a/", "a ", "a\n", "é", "a９", "a" * 64):
            for key in ("id", "notify"):
                with self.subTest(key=key, value=value):
                    data = inventory()
                    data["projects"][1][key] = value
                    self.malformed(data)

    def test_path_component_and_length_boundaries(self):
        for value in ("/a", "/A_Z/9/.cache/a.b-c/..d/.../-", "/" + "a" * 1023):
            self.check(inventory(projects=[project("alpha", inbox=value)]))
        self.malformed(inventory(projects=[project("alpha", inbox="/" + "a" * 1024)]))

    def test_all_path_fields_require_canonical_absolute_posix_strings(self):
        invalid = (None, True, 1, {}, [], "", "/", "//", "relative", "./a", "//host/a", "/a/",
                   "/a//b", "/.", "/..", "/a/.", "/a/..", "/a/./b", "/a/../b", "/a b",
                   "/a\\b", "/a%2fb", "/a\n", "/a\0", "/a:1", "/é", "/９")
        for field, value in product(PATHS, invalid):
            with self.subTest(field=field, value=value):
                data = inventory()
                data["projects"][1][field] = value
                self.malformed(data)

    def test_hook_fields_are_closed_and_identifiers_must_be_listed(self):
        for field, invalid in (("scope", ("current", "unknown", "Alpha")),
                               ("guard", ("current", "global", "before ", "alpha")),
                               ("destination", ("global", "before", "Alpha"))):
            for value in (*invalid, None, True, 0, [], {}, "", PRIVATE):
                with self.subTest(field=field, value=value):
                    self.malformed(inventory(hooks=[hook(**{field: value})]))

    def test_out_of_scope_hooks_still_checked_after_findings(self):
        for last in (hook("beta", guard=PRIVATE), hook("beta", destination=PRIVATE),
                     hook("beta", command=PRIVATE), dict(scope="beta", guard="before")):
            data = inventory(inventory_complete=False, hooks=[hook(guard="none"), last])
            self.malformed(data)

    def test_late_invalid_project_overrides_earlier_findings(self):
        data = inventory(inventory_complete=False)
        data["projects"][1]["notify"] = "alpha"
        data["projects"].append(project("gamma", watch="/../" + PRIVATE))
        self.malformed(data)

    def test_hold_evidence_is_static_and_does_not_echo_input(self):
        for make in (lambda value: inventory(target=value),
                     lambda value: inventory(hooks=[hook(guard=value)]),
                     lambda value: inventory(hooks=[hook(guard="before", command=value)]),
                     lambda value: inventory(hooks=[hook(**{value: "extra"})]),
                     lambda value: inventory(projects=[project("alpha", store="/../" + value)])):
            self.assertEqual(self.malformed(make(PRIVATE)), self.malformed(make(PRIVATE + "-next")))
