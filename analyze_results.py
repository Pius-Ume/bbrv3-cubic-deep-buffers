#!/usr/bin/env python3
"""
Analysis of the series produced by run_experiments.py.

Requirements: Python 3, NumPy and SciPy.
"""
import argparse
import csv
import json
import math
import os
import re
import statistics

import numpy as np
from scipy import stats

WARMUP_S = 60
BUFFERS_BDP = [2, 8, 16, 32]
BOOTSTRAP_SAMPLES = 5000
SEED = 2026
BYTES_PER_UNIT = {'b': 1, 'K': 1024, 'Kb': 1024, 'M': 1024 ** 2, 'Mb': 1024 ** 2}
DEFAULT_MSS = 1448
SUMMARY_METRICS = ['share_cubic', 'ratio', 'jain', 'queue_delay_ms', 'inflight_bbr_bdp', 'inflight_cubic_bdp']


def load_json(path):
    with open(path) as file:
        return json.load(file)


def write_csv(path, rows):
    with open(path, 'w', newline='') as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def group_rows(rows, *keys):
    """Groups the rows by the given columns, sorted by their values."""
    groups = {}
    for row in rows:
        groups.setdefault(tuple(row[key] for key in keys), []).append(row)
    return dict(sorted(groups.items()))


# throughput

def flow_throughput_mbps(run_dir, flow_number):
    """Measured at the receiver, after the warm-up."""
    receiver = load_json(os.path.join(run_dir, f'rcv{flow_number}.json'))
    seconds = [interval['sum'] for interval in receiver['intervals']
               if interval['sum']['start'] >= WARMUP_S - 1e-6]
    total_bytes = sum(second['bytes'] for second in seconds)
    total_time = sum(second['seconds'] for second in seconds)
    return 8e-6 * total_bytes / total_time


def jains_index(throughputs):
    return sum(throughputs) ** 2 / (len(throughputs) * sum(value ** 2 for value in throughputs))


# queue

def mean_queuing_delay_ms(run_dir, start_time, rate_mbit):
    """From lines such as 'backlog 400Kb 280p' in tc.log."""
    sample_time = None
    backlog_bytes = []
    with open(os.path.join(run_dir, 'tc.log'), errors='replace') as log:
        for line in log:
            if line.startswith('T '):
                sample_time = float(line[2:])
                continue
            match = re.search(r'backlog (\d+)([A-Za-z]*) ', line)
            if match and sample_time is not None and sample_time - start_time >= WARMUP_S:
                amount, unit = int(match.group(1)), match.group(2)
                backlog_bytes.append(amount * BYTES_PER_UNIT.get(unit, 1))
    if not backlog_bytes:
        return float('nan')
    return statistics.mean(backlog_bytes) * 8 / (rate_mbit * 1e6) * 1000


# congestion window

def read_ss_field(name, line):
    """For example 'cwnd:342'."""
    match = re.search(name + r':([\d.]+)', line)
    return float(match.group(1)) if match else None


def read_ss_samples(path):
    """Yields the time of each ss sample and the lines that describe its connections."""
    sample_time, connections = None, []
    with open(path, errors='replace') as log:
        for line in log:
            if line.startswith('T '):
                if sample_time is not None:
                    yield sample_time, connections
                sample_time, connections = float(line.split()[1]), []
            elif 'cwnd:' in line:
                connections.append(line)
    if sample_time is not None:
        yield sample_time, connections


def data_connection(connections):
    """ss also lists iperf3's control connection, so the data flow is the one with the most acknowledged bytes."""
    best, best_acked = None, None
    for line in connections:
        acked = read_ss_field('bytes_acked', line) or 0
        if read_ss_field('cwnd', line) is not None and (best is None or acked > best_acked):
            best, best_acked = line, acked
    return best


def congestion_window_stats(run_dir, flow_number, start_time):
    """Mean congestion window in bytes and minimum RTT in ms, after the warm-up."""
    windows, min_rtts = [], []
    for sample_time, connections in read_ss_samples(os.path.join(run_dir, f'ss.snd{flow_number}.log')):
        line = data_connection(connections)
        if line is None or sample_time - start_time <= WARMUP_S:
            continue
        windows.append(read_ss_field('cwnd', line) * (read_ss_field('mss', line) or DEFAULT_MSS))
        min_rtt = read_ss_field('minrtt', line)
        if min_rtt:
            min_rtts.append(min_rtt)
    mean_window = statistics.mean(windows) if windows else float('nan')
    min_rtt = min(min_rtts) if min_rtts else float('nan')
    return mean_window, min_rtt


# one run and one series

def analyse_run(run_dir, run, meta, plan):
    algorithms = meta['flows_cc']
    start_time = meta['flows_start_epoch']
    flow_numbers = range(1, len(algorithms) + 1)
    throughputs = [flow_throughput_mbps(run_dir, number) for number in flow_numbers]
    window_stats = [congestion_window_stats(run_dir, number, start_time) for number in flow_numbers]
    windows = [window for window, _ in window_stats]

    def total_for(values, algorithm):
        return sum(value for value, flow_algorithm in zip(values, algorithms) if flow_algorithm == algorithm)

    bbr_mbps, cubic_mbps = total_for(throughputs, 'bbr'), total_for(throughputs, 'cubic')
    bbr_window, cubic_window = total_for(windows, 'bbr'), total_for(windows, 'cubic')
    cubic_flows = algorithms.count('cubic')
    share = cubic_mbps / (bbr_mbps + cubic_mbps)
    fair_share = cubic_flows / plan['n_flows']
    return {
        'n_flows': plan['n_flows'], 'id': run['id'], 'buffer_bdp': meta['buffer_bdp'], 'mix': run['mix'],
        'rep': run['rep'], 'n_bbr': len(algorithms) - cubic_flows, 'n_cubic': cubic_flows,
        'tot_mbps': bbr_mbps + cubic_mbps, 'bbr_mbps': bbr_mbps, 'cubic_mbps': cubic_mbps,
        'share_cubic': share, 'fair_cubic': fair_share, 'ratio': share / fair_share,
        'jain': jains_index(throughputs),
        'queue_delay_ms': mean_queuing_delay_ms(run_dir, start_time, plan['rate_mbit']),
        'inflight_bbr_bdp': bbr_window / plan['bdp_bytes'],
        'inflight_cubic_bdp': cubic_window / plan['bdp_bytes'],
        'cwnd_share_cubic': cubic_window / (bbr_window + cubic_window),
        'min_rtt_ms': min(min_rtt for _, min_rtt in window_stats),
        'mem_pressures': meta.get('mem_pressures', 0),
    }


def analyse_series(series_dir):
    plan = load_json(os.path.join(series_dir, 'plan.json'))
    rows = []
    for run in plan['runs']:
        run_dir = os.path.join(series_dir, run['id'])
        meta = load_json(os.path.join(run_dir, 'meta.json'))
        if meta.get('status') != 'ok':
            print(f"  skipping {run['id']} ({meta.get('status')})")
            continue
        rows.append(analyse_run(run_dir, run, meta, plan))
    return rows


# summary and crossover

def mean_and_confidence(values):
    """Mean and half-width of the 95% confidence interval (t-distribution)."""
    values = np.array([value for value in values if not math.isnan(value)])
    half_width = stats.t.ppf(0.975, len(values) - 1) * values.std(ddof=1) / np.sqrt(len(values))
    return values.mean(), half_width


def summarise(rows):
    summary = []
    for (flow_count, _, buffer_bdp), selected in group_rows(rows, 'n_flows', 'n_cubic', 'buffer_bdp').items():
        result = {'n_flows': flow_count, 'mix': selected[0]['mix'], 'buffer_bdp': buffer_bdp,
                  'runs': len(selected), 'fair_cubic': selected[0]['fair_cubic']}
        for metric in SUMMARY_METRICS:
            result[metric + '_mean'], result[metric + '_ci95'] = mean_and_confidence([row[metric] for row in selected])
        summary.append(result)
    return summary


def crossover(mean_ratios):
    """Buffer size where the ratio reaches 1 (linear interpolation). -inf is below 2 BDP, inf above 32 BDP."""
    if mean_ratios[0] >= 1:
        return -np.inf
    for index in range(len(BUFFERS_BDP) - 1):
        low, high = mean_ratios[index], mean_ratios[index + 1]
        if low < 1 <= high:
            return BUFFERS_BDP[index] + (1 - low) / (high - low) * (BUFFERS_BDP[index + 1] - BUFFERS_BDP[index])
    return np.inf


def find_crossovers(rows):
    """The crossover of each mix, with a 95% interval from drawing the runs at each buffer size
    again with replacement and computing the crossover again for each draw."""
    generator = np.random.default_rng(SEED)
    crossovers = []
    for (flow_count, cubic_flows), selected in group_rows(rows, 'n_flows', 'n_cubic').items():
        ratios_per_buffer = [np.array([row['ratio'] for row in selected if row['buffer_bdp'] == buffer_bdp])
                             for buffer_bdp in BUFFERS_BDP]
        bootstrap = np.array([
            crossover([generator.choice(ratios, len(ratios)).mean() for ratios in ratios_per_buffer])
            for _ in range(BOOTSTRAP_SAMPLES)])
        clipped = np.clip(bootstrap, 0, 999)   # 0 is 2 BDP and 999 is above 32 BDP
        crossovers.append({
            'n_flows': flow_count, 'mix': selected[0]['mix'], 'fair_cubic': cubic_flows / flow_count,
            'crossover_bdp': crossover([ratios.mean() for ratios in ratios_per_buffer]),
            'ci_low': np.percentile(clipped, 2.5), 'ci_high': np.percentile(clipped, 97.5),
            'frac_below_2': np.mean(bootstrap == -np.inf), 'frac_above_32': np.mean(bootstrap == np.inf)})
    return crossovers


def print_checks(rows, crossovers):
    """The checks that are reported in the paper."""
    throughputs = [row['tot_mbps'] for row in rows]
    min_rtts = [row['min_rtt_ms'] for row in rows]
    share_differences = [abs(row['cwnd_share_cubic'] - row['share_cubic']) for row in rows]
    print(f'\nRuns analysed: {len(rows)}')
    print(f'Total throughput: {min(throughputs):.1f}-{max(throughputs):.1f} Mbit/s')
    print(f"Runs with TCP memory pressure: {sum(1 for row in rows if row['mem_pressures'])}")
    print(f'Minimum RTT: {min(min_rtts):.1f}-{max(min_rtts):.1f} ms')
    print(f'Mean difference between cwnd share and throughput share: {statistics.mean(share_differences):.3f}')
    print('\nCrossover (buffer in BDP where CUBIC reaches its fair share):')
    for result in crossovers:
        print(f"  {result['n_flows']:2d} flows  {result['mix']:<6} {result['crossover_bdp']:6.1f}"
              f"  [{result['ci_low']:.1f}, {result['ci_high']:.1f}]")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('dirs', nargs='+', help='result directories from run_experiments.py')
    parser.add_argument('--out', default='.', help='directory for the CSV files')
    args = parser.parse_args()

    series_dirs = sorted(args.dirs, key=lambda path: load_json(os.path.join(path, 'plan.json'))['n_flows'])
    rows = []
    for series_dir in series_dirs:
        print(f'Reading {series_dir}')
        rows += analyse_series(series_dir)
    summary = summarise(rows)
    crossovers = find_crossovers(rows)

    os.makedirs(args.out, exist_ok=True)
    write_csv(os.path.join(args.out, 'runs.csv'), rows)
    write_csv(os.path.join(args.out, 'summary.csv'), summary)
    write_csv(os.path.join(args.out, 'crossover.csv'), crossovers)
    print_checks(rows, crossovers)
    print(f'\nCSV files written to {os.path.abspath(args.out)}')


if __name__ == '__main__':
    main()
