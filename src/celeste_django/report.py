from __future__ import annotations

from typing_extensions import TYPE_CHECKING

from celeste_host.fault import SECOND_NS, Applied
from celeste_host.report import Eventually
from celeste_host.transcript import Failure, Step

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from celeste_host.report import Report, Result


HARNESS_FAILED = 'HarnessFailed'
STEPS_SHOWN = 24
TIME_LIMIT_EXCEEDED = 'TimeLimitExceeded'


def _folded(number: int, run: int) -> list[str]:
    assert 0 <= run <= number

    if run == 0:
        return []

    return [f'    {number - run + 1:3d}-{number}. {run} steps']


def _narrative(entries: Sequence[Step | Applied | Failure]) -> list[str]:
    assert all(isinstance(entry, Step | Applied | Failure) for entry in entries)

    if not entries:
        return ['    the workload took no step and no fault was applied']

    steps = sum(isinstance(entry, Step) for entry in entries)
    hidden = max(steps - STEPS_SHOWN, 0)
    lines = []
    number = 0
    run = 0

    for entry in entries:
        match entry:
            case Step(message=message):
                number += 1

                if number <= hidden:
                    run += 1

                    continue

                lines.extend(_folded(number - 1, run))
                lines.append(f'    {number:3d}. {message}')
            case Applied(at_ns=at_ns, fault=fault):
                lines.extend(_folded(number, run))
                lines.append(f'         {at_ns / SECOND_NS:.2f} s  {fault.sentence}')
            case Failure():
                lines.extend(_folded(number, run))
                lines.append('         it broke here')

        run = 0

    assert run == 0
    assert number == steps

    return lines


def _seed_lines(
    result: Result,
    replay_command: str,
    entries: Sequence[Step | Applied | Failure] | None,
) -> list[str]:
    assert not result.passed
    assert len(replay_command) > 0
    assert entries is None or all(isinstance(entry, Step | Applied | Failure) for entry in entries)

    lines = [f'FAILED  seed {result.seed}']

    if result.failure is not None:
        failure = result.failure

        if failure.error == HARNESS_FAILED:
            lines.append(
                f'  the project never came up, so the workload did not run: {failure.detail}; '
                "the seed's transcript holds the script's output",
            )
        elif failure.error == TIME_LIMIT_EXCEEDED:
            lines.append(
                '  the seed hung: it was still running at its time limit; '
                "the transcript's notes name any rule that never returned",
            )
        else:
            lines.append(f'  the simulation itself failed ({failure.error}): {failure.detail}')

    if result.violation is not None:
        lines.append(f'  broke: {result.violation.message}')

        if result.violation.details is not None:
            lines.append(f'         {result.violation.details}')

    if result.lost:
        lines.append(
            f'  lost {result.lost} of {result.acknowledged} confirmed writes after the power loss',
        )

    if not result.checked:
        lines.append('  the check after the power loss never finished')

    if result.eventually is Eventually.FAILED:
        lines.append('  the site did not recover once the faults stopped')

    shrunk = bool(result.shrunk_faults)
    heading = 'what happened, shrunk to the faults that matter' if shrunk else 'what happened'

    lines.append(f'  {heading}:')

    if entries is None:
        lines.extend(_timeline(result.shrunk_faults or result.faults))
    else:
        lines.extend(_narrative(entries))

    if result.reproducer is not None:
        lines.append(f'  replay: {replay_command} --replay {result.reproducer}')

    return lines


def _timeline(faults: Sequence[Applied]) -> list[str]:
    assert all(isinstance(applied, Applied) for applied in faults)

    if not faults:
        return ['    no faults; the workload alone broke it']

    return [
        f'    {applied.at_ns / SECOND_NS:7.2f} s  {applied.fault.sentence}' for applied in faults
    ]


def report_render(
    report: Report,
    *,
    replay_command: str,
    transcripts: Mapping[int, Sequence[Step | Applied | Failure]],
) -> str:
    assert report.seeds == len(report.results)
    assert len(replay_command) > 0
    assert all(seed >= 0 for seed in transcripts)

    failed = report.failed
    count = len(report.results)
    passed = count - len(failed)
    noun = 'seed' if count == 1 else 'seeds'
    lines = [f'celeste-django: {count} {noun}, {passed} passed, {len(failed)} failed']

    for result in failed:
        lines.append('')
        lines.extend(_seed_lines(result, replay_command, transcripts.get(result.seed)))

    if report.unreached:
        lines.append('')
        lines.append('never reached in any seed:')
        lines.extend(f'  {entry.kind:9}  {entry.message}' for entry in report.unreached)

    return '\n'.join(lines) + '\n'
