"""Offline comparison of delegation.assess with a verdict-only judge.

Both judges see the same labelled synthetic reports. The verdict-only judge is
a hypothetical control, not a measured earlier version of the product. The
counts describe only these constructed cases; they are not a real-world rate.

Exit status: 0 if delegation.assess matches every label without changing its
input, otherwise 1.
"""
import copy
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'src'))

from thinkrelay import delegation  # noqa: E402

TARGET = 'a' * 40
OTHER = 'c' * 40
ROLES = ('hub', 'implementation', 'test', 'evaluation', 'reviewer')
KEYS = ('status', 'target', 'hold', 'pending_operation', 'roles', 'checks',
        'reviews', 'verdict')


def check(slot, passed=True, **extra):
    return dict(slot=slot, passed=passed, milliseconds=10, **extra)


def report(**changes):
    """Return a fresh, complete accept report with the given replacements."""
    value = dict(
        status='collected', target=TARGET, hold=None, pending_operation=None,
        roles={name: dict(state='reported') for name in ROLES},
        checks=[check('test'), check('evaluation')],
        reviews=1, verdict='accept')
    value.update(changes)
    return value


def without(key):
    value = report()
    del value[key]
    return value


def without_role(name):
    value = report()
    del value['roles'][name]
    return value


def unfinished_role(name):
    value = report()
    value['roles'][name]['state'] = 'started'
    return value


def cases():
    """Return (name, expected answer, report, target) for every case."""
    items = [
        ('complete accept', 'accept', report(), TARGET),
        ('complete reject', 'reject', report(verdict='reject'), TARGET),
        ('extra status field', 'accept', report(expires_at=1), TARGET),
        ('extra check field', 'accept',
         report(checks=[check('test', id='test'),
                        check('evaluation', id='evaluation')]), TARGET),
        ('not collected', 'hold', report(status='issued'), TARGET),
        ('other candidate', 'hold', report(), OTHER),
        ('other candidate, reject', 'hold', report(verdict='reject'), OTHER),
        ('short SHA', 'hold', report(target='a' * 39), 'a' * 39),
        ('non-hex SHA', 'hold', report(target='z' * 40), 'z' * 40),
        ('on hold', 'hold', report(hold=dict(reason='unknown')), TARGET),
        ('operation pending', 'hold',
         report(pending_operation='review'), TARGET),
        ('no checks', 'hold', report(checks=[]), TARGET),
        ('test check missing', 'hold',
         report(checks=[check('evaluation')]), TARGET),
        ('evaluation check missing', 'hold',
         report(checks=[check('test')]), TARGET),
        ('test check failed', 'hold',
         report(checks=[check('test', False), check('evaluation')]), TARGET),
        ('evaluation check failed', 'hold',
         report(checks=[check('test'), check('evaluation', False)]), TARGET),
        ('failed check, reject', 'hold',
         report(checks=[check('test', False), check('evaluation')],
                verdict='reject'), TARGET),
        ('check replaced by duplicate', 'hold',
         report(checks=[check('test'), check('test')]), TARGET),
        ('extra duplicate check', 'hold',
         report(checks=[check('test'), check('evaluation'),
                        check('evaluation')]), TARGET),
        ('checks out of order', 'hold',
         report(checks=[check('evaluation'), check('test')]), TARGET),
        ('no review', 'hold', report(reviews=0), TARGET),
        ('two reviews', 'hold', report(reviews=2), TARGET),
        ('boolean review count', 'hold', report(reviews=True), TARGET),
        ('no verdict yet', 'hold', report(verdict=None), TARGET),
    ]
    items += [(f'field missing: {key}', 'hold', without(key), TARGET)
              for key in KEYS]
    items += [(f'role missing: {name}', 'hold', without_role(name), TARGET)
              for name in ROLES]
    items += [(f'role unfinished: {name}', 'hold', unfinished_role(name),
               TARGET) for name in ROLES]
    return items


def verdict_only(value, target):
    """Hypothetical control: trust the verdict and ignore all other evidence."""
    verdict = value.get('verdict')
    return verdict if verdict in ('accept', 'reject') else 'hold'


def evaluate(judge):
    """Return the answers of one judge and the counts derived from them."""
    answers = []
    counts = dict(cases=0, matched=0, unexpected_accept=0,
                  unexpected_reject=0, unexpected_hold=0, errors=0,
                  input_changed=0)
    for _, expected, value, target in cases():
        before = copy.deepcopy(value)
        try:
            answer = judge(value, target)
        except Exception as error:  # A crash is a failed case, not a hold.
            answer = 'error:' + type(error).__name__
        answers.append(answer)
        counts['cases'] += 1
        counts['input_changed'] += value != before
        if answer == expected:
            counts['matched'] += 1
        elif answer in ('accept', 'reject', 'hold'):
            counts['unexpected_' + answer] += 1
        else:
            counts['errors'] += 1
    return answers, counts


def main():
    control, control_counts = evaluate(verdict_only)
    assessed, assessed_counts = evaluate(delegation.assess)

    print(f'{"case":34}{"expected":10}{"control":10}assess')
    for item, old, new in zip(cases(), control, assessed):
        mark = '' if new == item[1] else '  MISMATCH'
        print(f'{item[0]:34}{item[1]:10}{old:10}{new}{mark}')

    print(f'\n{"count":34}{"control":10}assess')
    for key, old in control_counts.items():
        print(f'{key:34}{old:<10}{assessed_counts[key]}')
    print('\nSynthetic cases and a hypothetical control only; '
          'not evidence of real-world improvement.')

    passed = (assessed_counts['matched'] == assessed_counts['cases']
              and assessed_counts['input_changed'] == 0)
    print('RESULT:', 'pass' if passed else 'fail')
    return 0 if passed else 1


if __name__ == '__main__':
    sys.exit(main())
