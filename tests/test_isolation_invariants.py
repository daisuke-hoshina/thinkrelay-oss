"""対象を切り替えた場合や一覧の順序が違う場合も、申告された範囲だけを調べる。"""

from copy import deepcopy
from itertools import permutations
import unittest

from thinkrelay.doctor import diagnose
from thinkrelay.validation import Hold


def project(key):
    return dict(id=key, root=f"/work/{key}", watch=f"/work/{key}",
                store=f"/db/{key}", inbox=f"/mail/{key}", notify=f"route-{key}")


class IsolationInvariants(unittest.TestCase):
    def test_only_the_target_sees_its_own_hooks_and_shared_routes(self):
        first, second, third = map(project, ("one", "one-more", "third"))
        third.update(watch=second["store"] + "/events", notify=second["notify"])
        shared = dict(scope="global", guard="before", destination="current")
        foreign = dict(scope="third", guard="after", destination="one")
        expected = {"one": [], "one-more": ["notify_overlap", "path_overlap"],
                    "third": ["foreign_destination", "notify_overlap", "path_overlap", "unsafe_guard"]}
        for order in permutations((first, second, third)):
            for target, reasons in expected.items():
                data = dict(schema_version=1, target=target, inventory_complete=True,
                            projects=list(order), hooks=[foreign, shared, foreign])
                original = deepcopy(data)
                self.assertEqual(diagnose(data)["reasons"], reasons)
                self.assertEqual(data, original)
                data["hooks"].reverse()
                self.assertEqual(diagnose(data)["reasons"], reasons)

    def test_project_names_are_independent_of_route_names(self):
        first = dict(project("alpha"), notify="current")
        second = dict(project("beta"), notify="unknown")
        data = dict(schema_version=1, target="alpha", inventory_complete=True,
                    projects=[first, second], hooks=[])
        self.assertEqual(diagnose(data)["status"], "clear")
        second["notify"] = "current"
        self.assertEqual(diagnose(data)["reasons"], ["notify_overlap"])

    def test_path_objects_are_rejected_without_calling_conversion_methods(self):
        class UnsupportedPath:
            def __fspath__(self):
                raise AssertionError("path conversion")

            def __str__(self):
                raise AssertionError("text conversion")

        data = dict(schema_version=1, target="one", inventory_complete=False, hooks=[],
                    projects=[project("one"), dict(project("two"), inbox=UnsupportedPath())])
        with self.assertRaises(Hold):
            diagnose(data)
