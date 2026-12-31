from __future__ import annotations

import pytest

from typing_extensions import Any

from celeste_host.fault import Applied, ClockJump, Kill
from celeste_host.report import Report, ReportError, report_from_fields
from celeste_host.roster import Target
from celeste_host.transcript import Failure, Step

from celeste_django.report import STEPS_SHOWN, report_render


EVENT_MAGIC = 0x32455453454C4543
LINKS = ('postgres', 'redis')
TARGETS = ('gunicorn_worker', 'postgres_backend', 'postmaster', 'redis_server', 'workload')


def _event(**fields: Any) -> dict[str, Any]:
    assert set(fields) <= set(_event_fields())

    return {**_event_fields(), **fields}


def _event_fields() -> dict[str, Any]:
    names = (
        'delay_ns',
        'duration_ns',
        'target',
        'choice',
        'restart',
        'restart_delay_ns',
        'clock_jump_ns',
        'clock_slew_ppm',
        'disk_full_slack_kib',
        'memory_immune',
        'memory_kills',
        'network_delay_ns',
        'network_jitter_ns',
        'network_link',
        'network_loss_permille',
        'network_peers',
        'network_reorder_permille',
        'pause_tree',
        'thread_choice',
        'throttle_permille',
    )

    return {
        'magic': EVENT_MAGIC,
        'kind': 'none',
        'network_direction': 'both',
        **dict.fromkeys(names, 0),
    }


def _target(name: str) -> int:
    assert name in TARGETS

    return TARGETS.index(name) + 1


def _result(**fields: Any) -> dict[str, Any]:
    assert isinstance(fields, dict)

    result = {
        'acknowledged': 0,
        'checked': True,
        'detail': '',
        'events': [],
        'eventually': 'unreached',
        'failed_assertions': 0,
        'failure': None,
        'lost': 0,
        'passed': True,
        'present': 0,
        'reproducer': None,
        'seed': 1,
        'shrunk_events': [],
    }

    return {**result, **fields}


def _report(results: list[dict[str, Any]], unreached: list[dict[str, str]]) -> Report:
    assert all(isinstance(result, dict) for result in results)
    assert all(isinstance(entry, dict) for entry in unreached)

    violations = sum(not result['passed'] for result in results)
    targets = [{'kill': True, 'name': name, 'restart': False} for name in TARGETS]
    fields = {
        'interface_version': 2,
        'results': results,
        'roster': {'links': list(LINKS), 'targets': targets},
        'seeds': len(results),
        'unreached': unreached,
        'violations': violations,
    }

    return report_from_fields(fields)


def _render(report: Report, transcripts: dict[int, list[Any]]) -> str:
    assert report.interface_version == 2
    assert all(seed >= 0 for seed in transcripts)

    return report_render(
        report,
        replay_command='python manage.py simulate',
        transcripts=transcripts,
    )


def test_a_failed_seed_names_what_broke_what_was_lost_and_how_to_replay_it() -> None:
    killed = _event(kind='kill', delay_ns=400000000, target=_target('postmaster'))
    jumped = _event(kind='clock_jump', delay_ns=600000000, clock_jump_ns=5000000000)

    failed = _result(
        acknowledged=4,
        detail='stock never negative | {"product": 3}',
        eventually='failed',
        failed_assertions=1,
        lost=1,
        passed=False,
        present=3,
        reproducer='/cache/run/shrunk.17.zon',
        seed=17,
        events=[_event(kind='disk_full', disk_full_slack_kib=64)],
        shrunk_events=[killed, jumped],
    )

    unreached = [{'kind': 'sometimes', 'message': 'cancel order succeeds'}]
    text = _render(_report([_result(), failed], unreached), {})

    expected = (
        'celeste-django: 2 seeds, 1 passed, 1 failed\n'
        '\n'
        'FAILED  seed 17\n'
        '  broke: stock never negative\n'
        '         {"product": 3}\n'
        '  lost 1 of 4 confirmed writes after the power loss\n'
        '  the site did not recover once the faults stopped\n'
        '  what happened, shrunk to the faults that matter:\n'
        '       0.40 s  killed postmaster\n'
        '       1.00 s  jumped the clock forward 5.00 s\n'
        '  replay: python manage.py simulate --replay /cache/run/shrunk.17.zon\n'
        '\n'
        'never reached in any seed:\n'
        '  sometimes  cancel order succeeds\n'
    )

    assert text == expected


def test_a_simulation_failure_is_shown_as_it_came() -> None:
    failed = _result(detail='the echo differed', failure='EventMismatch', passed=False)
    text = _render(_report([failed], []), {})

    assert '  the simulation itself failed (EventMismatch): the echo differed\n' in text
    assert '    no faults; the workload alone broke it\n' in text


def test_a_harness_failure_says_the_project_never_came_up() -> None:
    failed = _result(detail='CELESTE SETUP EXIT 1', failure='HarnessFailed', passed=False)
    text = _render(_report([failed], []), {})

    assert (
        '  the project never came up, so the workload did not run: CELESTE SETUP EXIT 1; '
        "the seed's transcript holds the script's output\n"
    ) in text

    assert 'the simulation itself failed' not in text


def test_a_seed_cut_off_by_the_time_limit_is_reported_as_a_hang_with_its_faults() -> None:
    killed = _event(kind='kill', delay_ns=400000000, target=_target('postmaster'))
    failed = _result(detail='', events=[killed], failure='TimeLimitExceeded', passed=False)
    text = _render(_report([failed], []), {})

    assert (
        '  the seed hung: it was still running at its time limit; '
        "the transcript's notes name any rule that never returned\n"
    ) in text

    assert '       0.40 s  killed postmaster\n' in text
    assert 'the simulation itself failed' not in text


def test_a_report_naming_a_target_or_a_link_outside_the_roster_is_refused() -> None:
    killed = _result(events=[_event(kind='kill', target=len(TARGETS) + 1)], passed=False)
    cut = _result(events=[_event(kind='network', network_link=0)], passed=False)

    with pytest.raises(
        ReportError, match=f'target {len(TARGETS) + 1} of a roster of {len(TARGETS)}'
    ):
        _report([killed], [])

    with pytest.raises(ReportError, match=f'link 0 of a roster of {len(LINKS)}'):
        _report([cut], [])


def test_a_transcript_tells_the_steps_the_workload_took_between_the_faults() -> None:
    failed = _result(
        detail='stock never negative',
        failed_assertions=1,
        passed=False,
        reproducer='/cache/run/shrunk.17.zon',
        seed=17,
        shrunk_events=[_event(kind='kill', target=_target('postmaster'))],
    )
    killed = Applied(
        at_ns=400000000, fault=Kill(restart_delay_ns=None, target=Target('postmaster'))
    )
    jumped = Applied(at_ns=1000000000, fault=ClockJump(offset_ns=5000000000))
    entries = [Step('place order'), Step('browse catalogue'), killed, Step('place order'), jumped]
    text = _render(_report([failed], []), {17: entries})

    expected = (
        'celeste-django: 1 seed, 0 passed, 1 failed\n'
        '\n'
        'FAILED  seed 17\n'
        '  broke: stock never negative\n'
        '  what happened, shrunk to the faults that matter:\n'
        '      1. place order\n'
        '      2. browse catalogue\n'
        '         0.40 s  killed postmaster\n'
        '      3. place order\n'
        '         1.00 s  jumped the clock forward 5.00 s\n'
        '  replay: python manage.py simulate --replay /cache/run/shrunk.17.zon\n'
    )

    assert text == expected
    assert '    the workload took no step' in _render(_report([failed], []), {17: []})


def test_a_long_transcript_folds_its_early_steps_and_ends_where_it_broke() -> None:
    failed = _result(
        detail='stock never negative',
        failed_assertions=1,
        passed=False,
        seed=4,
    )

    postmaster = Kill(restart_delay_ns=None, target=Target('postmaster'))
    killed = Applied(at_ns=400000000, fault=postmaster)
    count = STEPS_SHOWN + 10
    steps = [Step('browse catalogue') for _ in range(count)]
    entries = [*steps[:3], killed, *steps[3:], Failure('stock never negative')]
    lines = _render(_report([failed], []), {4: entries}).splitlines()
    start = lines.index('  what happened:') + 1
    numbered = [line for line in lines if line.endswith('. browse catalogue')]

    assert lines[start : start + 3] == [
        '      1-3. 3 steps',
        '         0.40 s  killed postmaster',
        '      4-10. 7 steps',
    ]
    assert len(numbered) == STEPS_SHOWN
    assert numbered[0] == '     11. browse catalogue'
    assert numbered[-1] == f'     {count}. browse catalogue'
    assert lines[-1] == '         it broke here'
