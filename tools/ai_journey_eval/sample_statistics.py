"""Exact pooled comparison of two arms, and intervals for the numbers a report shows."""
from __future__ import annotations

from collections import Counter
import math
from statistics import NormalDist

CONFIDENCE = 0.95
_Z = NormalDist().inv_cdf((1 + CONFIDENCE) / 2)
_PRECISION = 4


def _wilson(successes: int, runs: int) -> tuple[float, float]:
    rate, spread = successes / runs, _Z * _Z / runs
    centre = (rate + spread / 2) / (1 + spread)
    margin = _Z * math.sqrt(rate * (1 - rate) / runs + spread / (4 * runs)) / (1 + spread)
    return max(0.0, centre - margin), min(1.0, centre + margin)


def wilson_interval(successes: int, runs: int) -> list[float]:
    return [round(bound, _PRECISION) for bound in _wilson(successes, runs)]


def difference_interval(baseline: tuple[int, int], treated: tuple[int, int]) -> list[float]:
    """Newcombe's interval for treated minus baseline success, each given as (successes, runs)."""
    before, after = baseline[0] / baseline[1], treated[0] / treated[1]
    (before_low, before_high), (after_low, after_high) = _wilson(*baseline), _wilson(*treated)
    difference = after - before
    return [round(difference - math.hypot(after - after_low, before_high - before), _PRECISION),
            round(difference + math.hypot(after_high - after, before - before_low), _PRECISION)]


def median_interval(values: list[float]) -> list[float] | None:
    """Distribution-free interval for the median, from order statistics; None when there are too few values."""
    ordered, runs = sorted(values), len(values)
    tail, below = (1 - CONFIDENCE) / 2, 0.0
    rank = 0
    while rank < runs // 2 and (below := below + math.comb(runs, rank) / 2 ** runs) <= tail:
        rank += 1
    return [ordered[rank - 1], ordered[runs - rank]] if rank else None


def _doubled_midranks(values: list[float]) -> list[int]:
    return [2 * sum(other < value for other in values) + values.count(value) + 1 for value in values]


def _shifted(distribution: Counter, shift: int, weight: int = 1) -> Counter:
    return Counter({total + shift: ways * weight for total, ways in distribution.items()})


def _sum_distribution(left: Counter, right: Counter) -> Counter:
    """The distribution of the sum of two independent rank sums."""
    combined = Counter()
    for shift, weight in right.items():
        combined.update(_shifted(left, shift, weight))
    return combined


def _task_rank_sums(baseline: list[float], treated: list[float]) -> tuple[int, Counter]:
    """The treated rank sum in one task, and its distribution over every relabelling of that task's runs."""
    ranks = _doubled_midranks(treated + baseline)
    by_size = [Counter({0: 1}), *(Counter() for _ in treated)]
    for rank in ranks:
        for size in range(len(treated), 0, -1):
            by_size[size].update(_shifted(by_size[size - 1], rank))
    return sum(ranks[:len(treated)]), by_size[-1]


def lower_with_treatment_p(baseline: dict[str, list[float]], treated: dict[str, list[float]]) -> float:
    """One-sided exact p-value that treated values are not lower, pooled over tasks.

    Runs are relabelled only within their own task (a stratified rank-sum permutation test), so tasks may differ in
    difficulty and repeated runs of one task are never compared with another's.
    """
    observed, distribution = 0, Counter({0: 1})
    for task in baseline:
        task_sum, task_distribution = _task_rank_sums(baseline[task], treated[task])
        observed += task_sum
        distribution = _sum_distribution(distribution, task_distribution)
    return sum(ways for total, ways in distribution.items() if total <= observed) / distribution.total()
