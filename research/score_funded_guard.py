"""Score dated offline captures against the ETH-15 audit's quantitative gates."""
import argparse
import asyncio
import json
import random
from collections import defaultdict
from decimal import Decimal
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from research.replay_funded_audit import run


def lower_bound(deltas):
    # Resample paired session dates. Use the lower end of a two-sided 95% interval.
    rng = random.Random(20261206)
    draws = sorted(sum(rng.choices(deltas, k=len(deltas))) / len(deltas) for _ in range(10000))
    return draws[249]


def drawdown(closes):
    peak = net = worst = 0
    for _, pnl in closes:
        net += pnl
        peak = max(peak, net)
        worst = max(worst, peak - net)
    return worst


def score(sessions, delay):
    deltas = []
    rounds = defaultdict(int)
    paths = [[], []]
    totals = [[], []]
    eligible = set()
    missing_depth = set()
    flat = True
    cash_ok = True
    for _, slugs, arms in sessions:
        for slug in slugs:
            rounds[slug] += 0
        for index, label in enumerate(('base', 'guard')):
            arm = arms[f'{delay}s-{label}']
            eligible.update(arm['eligible'])
            missing_depth.update(arm['missing_depth'])
            flat &= arm['flat']
            cash_ok &= abs(arm['cash_difference']) <= Decimal('0.01')
            paths[index].extend(arm['closes'])
            totals[index].append(sum(pnl for _, pnl in arm['closes']))
            for slug, pnl in arm['closes']:
                rounds[slug] += pnl if index else -pnl
        deltas.append(totals[1][-1] - totals[0][-1])
    bound = lower_bound(deltas) if len(deltas) >= 30 else None
    trimmed = sum(sorted(rounds.values(), reverse=True)[2:])
    dd = [drawdown(path) for path in paths]
    return dict(eligible_rounds=len(eligible), paired_rounds=len(eligible - missing_depth), net_delta=sum(deltas), lower_95_mean_delta=bound,
                delta_without_best_two_rounds=trimmed, baseline_drawdown=dd[0],
                guarded_drawdown=dd[1], worst_baseline=min(totals[0]), worst_guard=min(totals[1]),
                gates=dict(paired_depth=bool(eligible) and 100 * len(eligible - missing_depth) >= 95 * len(eligible),
                           minimum_dates=len(deltas) >= 30, positive_lower_bound=bound > 0 if bound is not None else None,
                           concentration=trimmed > 0, drawdown=dd[1] <= dd[0],
                           worst_session=min(totals[1]) >= min(totals[0]), all_arms_flat=flat,
                           simulated_cash_matches_realized_net=cash_ok))


async def main(files):
    sessions = sorted([await run(path, display=False) for path in files], key=lambda session: session[0])
    dates = [datetime.fromtimestamp(start, ZoneInfo('America/New_York')).date() for start, _, _ in sessions]
    if len(set(dates)) != len(dates):
        raise ValueError('Supply only one independently selected capture per New York session date')
    if sum(len(slugs) for _, slugs, _ in sessions) != len(set.union(*(s[1] for s in sessions))):
        raise ValueError('Captures contain overlapping rounds')
    report = dict(session_dates=dates, scenarios={f'{delay}s': score(sessions, delay) for delay in (1, 3)},
                  status='research_only', unverified=['independent prospective selection', 'signed account and order reconciliation',
                  'mixed-inventory exception handling'])
    print(json.dumps(report, default=str, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('captures', nargs='+', type=Path)
    asyncio.run(main(parser.parse_args().captures))
