"""Independent offline tests for thinkrelay.delegation (scope and assess)."""
import copy
import inspect
import pathlib
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'src'))

from thinkrelay import delegation
from thinkrelay.validation import Hold

ROLES = ('hub', 'implementation', 'test', 'evaluation', 'reviewer')
PRODUCERS = ('implementation', 'test', 'evaluation')
CODE = 'src/sample.py'
TEST = 'tests/test_sample.py'
EVALUATION = 'examples/sample_evaluation.py'
PYTHON = '/usr/bin/python3'
TARGET = 'a' * 40


def make_spec(write=None, **changes):
    """Return a valid synthetic spec; checks always cover every submitted path."""
    if write is None:
        write = {'implementation': [CODE], 'test': [TEST],
                 'evaluation': [EVALUATION]}
    files = list(dict.fromkeys(path for paths in write.values() for path in paths))
    spec = {
        'base': 'b' * 40,
        'purpose': 'Add a small sample feature.',
        'acceptance': 'The sample feature returns the documented value.',
        'expires_at': int(time.time()) + 600,
        'model': 'claude-opus-5-6',
        'effort': 'high',
        'read': [],
        'local': [],
        'write': write,
        'checks': [
            {'id': 'test', 'resource': 'cpu', 'files': list(files),
             'argv': [PYTHON, '-IBS', TEST], 'seconds': 30},
            {'id': 'evaluation', 'resource': 'cpu', 'files': list(files),
             'argv': [PYTHON, '-IBS', EVALUATION], 'seconds': 30},
        ],
    }
    spec.update(changes)
    return spec


def make_report(**changes):
    report = {
        'status': 'collected',
        'target': TARGET,
        'hold': None,
        'pending_operation': None,
        'roles': {name: {'state': 'reported'} for name in ROLES},
        'checks': [{'slot': slot, 'passed': True, 'milliseconds': 10}
                   for slot in ('test', 'evaluation')],
        'reviews': 1,
        'verdict': 'accept',
    }
    report.update(changes)
    return report


class ScopeAcceptedTests(unittest.TestCase):
    def test_top_level_fields(self):
        spec = make_spec()
        result = delegation.scope(spec)
        self.assertEqual(set(result), {
            'base', 'purpose', 'acceptance', 'expires_at',
            'roles', 'local', 'checks', 'evidence'})
        self.assertEqual(result['base'], spec['base'])
        self.assertEqual(result['expires_at'], spec['expires_at'])
        self.assertEqual(result['evidence'], {
            'effort': 'requested', 'tools': 'unused', 'quarantine': True})

    def test_original_text_is_kept_and_instructions_are_added(self):
        spec = make_spec()
        result = delegation.scope(spec)
        self.assertIn(spec['purpose'], result['purpose'])
        self.assertIn(spec['acceptance'], result['acceptance'])
        self.assertGreater(
            len(result['purpose']) + len(result['acceptance']),
            len(spec['purpose']) + len(spec['acceptance']))

    def test_exact_roles_and_write_ownership(self):
        spec = make_spec()
        roles = delegation.scope(spec)['roles']
        self.assertEqual(set(roles), set(ROLES))
        for name in ROLES:
            with self.subTest(role=name):
                self.assertEqual(roles[name]['model'], spec['model'])
                self.assertEqual(roles[name]['effort'], spec['effort'])
                self.assertEqual(sorted(roles[name]['write']),
                                 sorted(spec['write'].get(name, [])))

    def test_only_permitted_paths_are_shared(self):
        spec = make_spec(read=['docs/guide.md'], local=['notes/local.txt'])
        result = delegation.scope(spec)
        submitted = {path for paths in spec['write'].values() for path in paths}
        self.assertEqual(sorted(result['local']), sorted(spec['local']))
        for name in ROLES:
            with self.subTest(role=name):
                shared = set(result['roles'][name]['read'])
                self.assertLessEqual(set(spec['read']), shared)
                self.assertLessEqual(shared, set(spec['read']) | submitted)
                self.assertTrue(shared.isdisjoint(spec['local']))

    def test_same_path_may_be_read_and_written(self):
        result = delegation.scope(make_spec(read=[CODE]))
        self.assertEqual(list(result['roles']['implementation']['write']), [CODE])
        for name in ROLES:
            with self.subTest(role=name):
                self.assertIn(CODE, result['roles'][name]['read'])

    def test_checks_are_preserved_in_order(self):
        spec = make_spec()
        checks = delegation.scope(spec)['checks']
        self.assertEqual([check['id'] for check in checks], ['test', 'evaluation'])
        for actual, expected in zip(checks, spec['checks']):
            with self.subTest(check=expected['id']):
                self.assertEqual(set(actual), set(expected))
                self.assertEqual(actual['resource'], 'cpu')
                self.assertEqual(sorted(actual['files']), sorted(expected['files']))
                self.assertEqual(list(actual['argv']), expected['argv'])
                self.assertEqual(actual['seconds'], expected['seconds'])

    def test_check_seconds_boundaries(self):
        for seconds in (1, 60):
            with self.subTest(seconds=seconds):
                spec = make_spec()
                for check in spec['checks']:
                    check['seconds'] = seconds
                result = delegation.scope(spec)
                self.assertEqual([check['seconds'] for check in result['checks']],
                                 [seconds, seconds])

    def test_check_may_use_any_one_of_its_owners_files(self):
        spec = make_spec(write={
            'implementation': [CODE, 'src/extra.py'],
            'test': ['tests/helper.py', TEST],
            'evaluation': [EVALUATION],
        })
        result = delegation.scope(spec)
        self.assertEqual(list(result['checks'][0]['argv']), [PYTHON, '-IBS', TEST])
        for name in PRODUCERS:
            with self.subTest(role=name):
                self.assertEqual(sorted(result['roles'][name]['write']),
                                 sorted(spec['write'][name]))

    def test_pure_and_repeatable(self):
        spec = make_spec(read=['docs/guide.md'], local=['notes/local.txt'])
        before = copy.deepcopy(spec)
        blocked = AssertionError('scope must not have side effects')
        with mock.patch('subprocess.Popen', side_effect=blocked), \
                mock.patch('socket.socket', side_effect=blocked), \
                mock.patch('builtins.open', side_effect=blocked):
            first = delegation.scope(spec)
            second = delegation.scope(spec)
        self.assertEqual(first, second)
        self.assertEqual(spec, before)


class ScopeRejectedTests(unittest.TestCase):
    def assertRejected(self, spec):
        before = copy.deepcopy(spec)
        with self.assertRaises((ValueError, Hold)):
            delegation.scope(spec)
        self.assertEqual(spec, before)

    def test_missing_or_unknown_top_level_key(self):
        for key in make_spec():
            with self.subTest(missing=key):
                spec = make_spec()
                del spec[key]
                self.assertRejected(spec)
        with self.subTest('unknown'):
            self.assertRejected(make_spec(unexpected=True))

    def test_invalid_base(self):
        for base in ('', 'b' * 39, 'b' * 41, 'B' * 40, 'g' * 40):
            with self.subTest(base=base):
                self.assertRejected(make_spec(base=base))

    def test_invalid_expiry(self):
        for expires_at in (0, -1, 1.5, '600'):
            with self.subTest(expires_at=expires_at):
                self.assertRejected(make_spec(expires_at=expires_at))

    def test_dangerous_paths(self):
        for path in ('/absolute.txt', '../outside.txt', 'docs/../../outside.txt'):
            for key in ('read', 'local'):
                with self.subTest(key=key, path=path):
                    self.assertRejected(make_spec(**{key: [path]}))
            with self.subTest(key='write', path=path):
                self.assertRejected(make_spec(write={
                    'implementation': [path], 'test': [TEST],
                    'evaluation': [EVALUATION]}))

    def test_duplicate_paths(self):
        for key in ('read', 'local'):
            with self.subTest(key=key):
                self.assertRejected(make_spec(**{key: ['docs/a.md', 'docs/a.md']}))
        cases = {
            'within one role': {'implementation': [CODE, CODE], 'test': [TEST],
                                'evaluation': [EVALUATION]},
            'implementation and test': {'implementation': [CODE, TEST],
                                        'test': [TEST],
                                        'evaluation': [EVALUATION]},
            'test and evaluation': {'implementation': [CODE],
                                    'test': [TEST, EVALUATION],
                                    'evaluation': [EVALUATION]},
        }
        for label, write in cases.items():
            with self.subTest(label):
                self.assertRejected(make_spec(write=write))

    def test_local_must_be_separate(self):
        with self.subTest('read'):
            self.assertRejected(make_spec(read=['docs/a.md'], local=['docs/a.md']))
        for path in (CODE, TEST, EVALUATION):
            with self.subTest(write=path):
                self.assertRejected(make_spec(local=[path]))

    def test_write_requires_exactly_three_nonempty_roles(self):
        for name in PRODUCERS:
            with self.subTest(missing=name):
                spec = make_spec()
                del spec['write'][name]
                self.assertRejected(spec)
            with self.subTest(empty=name):
                spec = make_spec()
                spec['write'][name] = []
                self.assertRejected(spec)
        for name in ('hub', 'reviewer', 'other'):
            with self.subTest(extra=name):
                spec = make_spec()
                spec['write'][name] = ['src/other.py']
                for check in spec['checks']:
                    check['files'].append('src/other.py')
                self.assertRejected(spec)

    def test_checks_must_be_the_two_ordered_checks(self):
        test, evaluation = make_spec()['checks']
        cases = {
            'none': [],
            'test only': [test],
            'evaluation only': [evaluation],
            'reversed': [evaluation, test],
            'duplicate': [test, copy.deepcopy(test)],
            'three': [test, evaluation, copy.deepcopy(test)],
            'other id': [test, dict(evaluation, id='other')],
        }
        for label, checks in cases.items():
            with self.subTest(label):
                self.assertRejected(make_spec(checks=copy.deepcopy(checks)))

    def test_check_keys_are_exact(self):
        for index in (0, 1):
            for key in ('id', 'resource', 'files', 'argv', 'seconds'):
                with self.subTest(index=index, missing=key):
                    spec = make_spec()
                    del spec['checks'][index][key]
                    self.assertRejected(spec)
            with self.subTest(index=index, extra=True):
                spec = make_spec()
                spec['checks'][index]['unexpected'] = True
                self.assertRejected(spec)

    def test_check_values_outside_the_contract(self):
        for index, own, other in ((0, TEST, EVALUATION), (1, EVALUATION, TEST)):
            cases = (
                ('resource', 'gpu'),
                ('seconds', 0),
                ('seconds', 61),
                ('argv', ['/bin/sh', '-IBS', own]),
                ('argv', [PYTHON, own]),
                ('argv', [PYTHON, '-c', 'pass']),
                ('argv', [PYTHON, '-IBS', own, 'extra']),
                ('argv', [PYTHON, '-IBS', other]),
                ('argv', [PYTHON, '-IBS', CODE]),
                ('argv', [PYTHON, '-IBS', 'tests/unsubmitted.py']),
            )
            for key, value in cases:
                with self.subTest(index=index, key=key, value=value):
                    spec = make_spec()
                    spec['checks'][index][key] = value
                    self.assertRejected(spec)

    def test_check_files_include_every_submission(self):
        for index in (0, 1):
            for path in (CODE, TEST, EVALUATION):
                with self.subTest(index=index, missing=path):
                    spec = make_spec()
                    spec['checks'][index]['files'].remove(path)
                    self.assertRejected(spec)


class AssessTests(unittest.TestCase):
    def assertHeld(self, report, target=TARGET):
        self.assertEqual(delegation.assess(report, target), 'hold')

    def test_accept_and_reject(self):
        self.assertEqual(delegation.assess(make_report(), TARGET), 'accept')
        self.assertEqual(
            delegation.assess(make_report(verdict='reject'), TARGET), 'reject')

    def test_additional_status_fields_are_allowed(self):
        for verdict in ('accept', 'reject'):
            with self.subTest(verdict=verdict):
                report = make_report(verdict=verdict, deadline=123)
                for role in report['roles'].values():
                    role['model'] = 'claude-opus-5-6'
                for check in report['checks']:
                    check['target'] = TARGET
                self.assertEqual(delegation.assess(report, TARGET), verdict)

    def test_pure_and_repeatable(self):
        report = make_report()
        before = copy.deepcopy(report)
        blocked = AssertionError('assess must not have side effects')
        with mock.patch('subprocess.Popen', side_effect=blocked), \
                mock.patch('socket.socket', side_effect=blocked), \
                mock.patch('builtins.open', side_effect=blocked):
            first = delegation.assess(report, TARGET)
            second = delegation.assess(report, TARGET)
        self.assertEqual((first, second), ('accept', 'accept'))
        self.assertEqual(report, before)

    def test_missing_evidence_is_held(self):
        for key in make_report():
            with self.subTest(missing=key):
                report = make_report()
                del report[key]
                self.assertHeld(report)

    def test_uncollected_held_or_running_is_held(self):
        cases = (
            {'status': 'received'},
            {'status': 'reported'},
            {'status': None},
            {'hold': {'reason': 'unknown'}},
            {'pending_operation': 'run'},
        )
        for changes in cases:
            for verdict in ('accept', 'reject'):
                with self.subTest(changes=changes, verdict=verdict):
                    self.assertHeld(make_report(verdict=verdict, **changes))

    def test_other_candidate_is_held(self):
        for verdict in ('accept', 'reject'):
            with self.subTest(verdict=verdict):
                self.assertHeld(make_report(verdict=verdict), 'c' * 40)
                self.assertHeld(make_report(verdict=verdict, target='c' * 40))

    def test_invalid_sha_is_held_even_when_equal(self):
        for target in ('', 'a' * 39, 'a' * 41, 'A' * 40, 'g' * 40, None):
            with self.subTest(target=target):
                self.assertHeld(make_report(target=target), target)

    def test_every_role_must_have_reported(self):
        for name in ROLES:
            with self.subTest(missing=name):
                report = make_report()
                del report['roles'][name]
                self.assertHeld(report)
            with self.subTest(unfinished=name):
                report = make_report()
                report['roles'][name]['state'] = 'started'
                self.assertHeld(report)
            with self.subTest(no_state=name):
                report = make_report()
                del report['roles'][name]['state']
                self.assertHeld(report)

    def test_checks_must_be_complete_ordered_and_unique(self):
        test, evaluation = make_report()['checks']
        cases = {
            'none': [],
            'test only': [test],
            'evaluation only': [evaluation],
            'reversed': [evaluation, test],
            'duplicate replaces evaluation': [test, dict(test)],
            'additional duplicate': [test, evaluation, dict(evaluation)],
            'other slot': [test, dict(evaluation, slot='other')],
        }
        for label, checks in cases.items():
            with self.subTest(label):
                self.assertHeld(make_report(checks=copy.deepcopy(checks)))

    def test_unsuccessful_check_is_held_for_any_verdict(self):
        for index in (0, 1):
            for verdict in ('accept', 'reject'):
                for passed in (False, None):
                    with self.subTest(index=index, verdict=verdict, passed=passed):
                        report = make_report(verdict=verdict)
                        report['checks'][index]['passed'] = passed
                        self.assertHeld(report)
                with self.subTest(index=index, verdict=verdict, passed='missing'):
                    report = make_report(verdict=verdict)
                    del report['checks'][index]['passed']
                    self.assertHeld(report)

    def test_review_evidence_must_be_exactly_one(self):
        for reviews in (0, 2, None, True):
            for verdict in ('accept', 'reject'):
                with self.subTest(reviews=reviews, verdict=verdict):
                    self.assertHeld(make_report(reviews=reviews, verdict=verdict))

    def test_undecided_verdict_is_held(self):
        for verdict in (None, '', 'unknown'):
            with self.subTest(verdict=verdict):
                self.assertHeld(make_report(verdict=verdict))


class PublicApiTests(unittest.TestCase):
    """Inspect only: preview and issue are never called here."""

    def test_preview_and_issue_signatures(self):
        positional = ['root', 'partner', 'rid', 'spec']
        self.assertEqual(
            list(inspect.signature(delegation.preview).parameters), positional)
        parameters = inspect.signature(delegation.issue).parameters
        self.assertEqual(list(parameters)[:4], positional)
        self.assertEqual(set(list(parameters)[4:]),
                         {'approved', 'decision_id', 'normal_only'})
        for name in ('approved', 'decision_id', 'normal_only'):
            with self.subTest(parameter=name):
                self.assertIs(parameters[name].kind,
                              inspect.Parameter.KEYWORD_ONLY)


if __name__ == '__main__':
    unittest.main()
