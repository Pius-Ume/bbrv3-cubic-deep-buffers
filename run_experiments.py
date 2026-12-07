#!/usr/bin/env python3
"""
BBRv3 vs CUBIC at a shared bottleneck, with varying buffer size and flow mix.

Requirements : Linux 6.4 built from Google's BBRv3 source (bbrv3-2024-11-22),
Mininet, Open vSwitch and iPerf3 3.9.

Usage:
  sudo python3 run_experiments.py               # 6 flows, 1:5, 2:4, 3:3, 4:2, and 5:1 ration, 100 runs
  sudo python3 run_experiments.py --flows 12    # 12 flows, same
  sudo python3 run_experiments.py --flows 24    # 24 flows, same
Analyse the series with analyze_results.py.
"""
import argparse
import json
import os
import random
import re
import subprocess
import sys
import time

RATE_MBIT = 100
RTT_MS = 40
BDP_BYTES = RATE_MBIT * 1e6 / 8 * RTT_MS / 1e3     # 500 000 bytes
BUFFERS_BDP = [2, 8, 16, 32]
MIXES = [(1, 5), (2, 4), (3, 3), (4, 2), (5, 1)]   # BBRv3:CUBIC, scaled to the number of flows
REPETITIONS = 5
DURATION_S = 180
SEED = 2026             # seed for the random order of the runs
TBF_BURST = '64kb'
NETEM_LIMIT = 100000    # so that netem never drops anything
SS_INTERVAL_S = 1.0
TC_INTERVAL_S = 0.5
SENDER_NET = '10.0.1'
RECEIVER_NET = '10.0.2'
IPERF_PORT = 5201

# large TCP buffers so that CUBIC can fill the deepest buffer, no cached path metrics, no ECN
HOST_SETTINGS = [
    'net.ipv4.tcp_wmem="4096 16384 67108864"',
    'net.ipv4.tcp_rmem="4096 131072 67108864"',
    'net.ipv4.tcp_no_metrics_save=1',
    'net.ipv4.tcp_ecn=0',
]


def run_command(command):
    result = subprocess.run(command, shell=True, capture_output=True, text=True)
    return result.stdout.strip()


def load_json(path):
    with open(path) as file:
        return json.load(file)


def save_json(path, data):
    with open(path, 'w') as file:
        json.dump(data, file, indent=2)


def check_bbrv3():
    """A standard kernel would silently run BBRv1 instead."""
    run_command('modprobe tcp_bbr')
    version = run_command("modinfo tcp_bbr | awk '/^version:/ {print $2}'")
    if version != '3':
        sys.exit('tcp_bbr is not version 3. Is the BBRv3 kernel running?')


def start_spinners():
    """Keeps every virtual CPU busy. Idle CPUs are woken late, which delays BBRv3's pacing."""
    spinners = []
    for cpu in range(os.cpu_count()):
        command = ['taskset', '-c', str(cpu), 'chrt', '-i', '0', 'sh', '-c', 'while true; do :; done']
        spinners.append(subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    return spinners


def clean_up_mininet():
    run_command('mn -c')
    run_command('pkill -9 iperf3')


def build_network(flow_count):
    from mininet.net import Mininet
    from mininet.node import Node, OVSBridge
    from mininet.log import setLogLevel

    class LinuxRouter(Node):
        def config(self, **params):
            super().config(**params)
            self.cmd('sysctl -qw net.ipv4.ip_forward=1')

    setLogLevel('warning')
    net = Mininet(controller=None, switch=OVSBridge, autoSetMacs=True)
    sender_switch = net.addSwitch('sw1')
    receiver_switch = net.addSwitch('sw2')
    router = net.addHost('r1', cls=LinuxRouter, ip=f'{SENDER_NET}.1/24')
    net.addLink(router, sender_switch, intfName1='r1-eth1', params1={'ip': f'{SENDER_NET}.1/24'})
    net.addLink(router, receiver_switch, intfName1='r1-eth2', params1={'ip': f'{RECEIVER_NET}.1/24'})

    senders, receivers = [], []
    for flow_number in range(1, flow_count + 1):
        sender = net.addHost(f'snd{flow_number}', ip=f'{SENDER_NET}.{10 + flow_number}/24',
                             defaultRoute=f'via {SENDER_NET}.1')
        receiver = net.addHost(f'rcv{flow_number}', ip=f'{RECEIVER_NET}.{10 + flow_number}/24',
                               defaultRoute=f'via {RECEIVER_NET}.1')
        net.addLink(sender, sender_switch)
        net.addLink(receiver, receiver_switch)
        senders.append(sender)
        receivers.append(receiver)
    net.start()
    return net, router, senders, receivers


def configure_network(router, hosts, buffer_bdp):
    for host in hosts:
        host.cmd('sysctl -qw ' + ' '.join(HOST_SETTINGS))
    buffer_bytes = int(round(buffer_bdp * BDP_BYTES))
    router.cmd(f'tc qdisc replace dev r1-eth2 root tbf rate {RATE_MBIT}mbit burst {TBF_BURST} limit {buffer_bytes}')
    router.cmd(f'tc qdisc replace dev r1-eth1 root netem delay {RTT_MS}ms limit {NETEM_LIMIT}')


def start_logger(host, command, interval_s, log_file, pid_file):
    """Repeats the command in the background, with a timestamp line 'T <time>' before each output."""
    loop = f'while true; do echo "T $(date +%s.%N)"; {command}; sleep {interval_s}; done'
    host.cmd(f'{loop} > {log_file} 2>&1 & echo $! >> {pid_file}')


def start_logging(run_dir, router, senders):
    """Logs the queue at the bottleneck (tc) and the congestion window and RTT of each flow (ss)."""
    pid_file = os.path.join(run_dir, 'pids')
    start_logger(router, 'tc -s qdisc show dev r1-eth2', TC_INTERVAL_S, os.path.join(run_dir, 'tc.log'), pid_file)
    for flow_number, sender in enumerate(senders, start=1):
        start_logger(sender, f'ss -tin dport = :{IPERF_PORT}', SS_INTERVAL_S,
                     os.path.join(run_dir, f'ss.snd{flow_number}.log'), pid_file)
    return pid_file


def stop_logging(pid_file):
    run_command(f'kill $(cat {pid_file})')


def start_receivers(run_dir, receivers):
    for flow_number, receiver in enumerate(receivers, start=1):
        log_file = os.path.join(run_dir, f'rcv{flow_number}.json')
        receiver.cmd(f'iperf3 --server --one-off --daemon --json --logfile {log_file}')
    time.sleep(1.0)


def run_senders(run_dir, senders, receivers, algorithms, duration_s):
    """Starts all flows at the same time and waits until they are done."""
    clients = []
    for flow_number, (sender, receiver, algorithm) in enumerate(zip(senders, receivers, algorithms), start=1):
        log_file = os.path.join(run_dir, f'snd{flow_number}.json')
        clients.append(sender.popen(['iperf3', '--client', receiver.IP(), '--congestion', algorithm,
                                     '--time', str(duration_s), '--interval', '1', '--json', '--logfile', log_file]))
    for client in clients:
        client.wait()
    time.sleep(1.5)  # let the servers finish writing
    return all(client.returncode == 0 for client in clients)


def count_memory_pressure(hosts):
    total = 0
    for host in hosts:
        output = host.cmd('nstat -asz TcpExtTCPMemoryPressures')
        match = re.search(r'TcpExtTCPMemoryPressures\s+(\d+)', output)
        if match:
            total += int(match.group(1))
    return total


def receiver_has_data(run_dir, flow_number):
    try:
        return bool(load_json(os.path.join(run_dir, f'rcv{flow_number}.json')).get('intervals'))
    except (OSError, ValueError):
        return False


def run_one(run_dir, algorithms, buffer_bdp, duration_s):
    """Runs one experiment. algorithms holds the algorithm of each flow, for example ['bbr', 'cubic', ...]."""
    os.makedirs(run_dir, exist_ok=True)
    clean_up_mininet()

    net, router, senders, receivers = build_network(len(algorithms))
    configure_network(router, senders + receivers, buffer_bdp)
    pid_file = start_logging(run_dir, router, senders)
    start_receivers(run_dir, receivers)

    start_time = time.time()
    senders_ok = run_senders(run_dir, senders, receivers, algorithms, duration_s)

    stop_logging(pid_file)
    memory_pressure = count_memory_pressure(senders + receivers)
    net.stop()
    clean_up_mininet()

    receivers_ok = all(receiver_has_data(run_dir, number) for number in range(1, len(algorithms) + 1))
    status = 'ok' if senders_ok and receivers_ok else 'failed'
    save_json(os.path.join(run_dir, 'meta.json'), {
        'flows_cc': algorithms, 'buffer_bdp': buffer_bdp, 'flows_start_epoch': start_time,
        'mem_pressures': memory_pressure, 'status': status})
    return status


def make_plan(flow_count):
    """All combinations of buffer size, mix and repetition, in a random order that is the same every time."""
    scale = flow_count // 6
    runs = []
    for buffer_bdp in BUFFERS_BDP:
        for bbr_flows, cubic_flows in MIXES:
            for repetition in range(1, REPETITIONS + 1):
                runs.append({'buffer_bdp': buffer_bdp, 'mix': f'{scale * bbr_flows}:{scale * cubic_flows}',
                             'rep': repetition})
    random.Random(SEED).shuffle(runs)
    for number, run in enumerate(runs, start=1):
        run['id'] = f"run{number:03d}_buf{run['buffer_bdp']}_mix{run['mix'].replace(':', '-')}_rep{run['rep']}"
    return {'created': time.strftime('%Y-%m-%d %H:%M:%S'), 'n_flows': flow_count, 'dur': DURATION_S,
            'seed': SEED, 'rate_mbit': RATE_MBIT, 'rtt_ms': RTT_MS, 'bdp_bytes': BDP_BYTES,
            'tbf_burst': TBF_BURST, 'runs': runs}


def run_series(plan, out_dir):
    total = len(plan['runs'])
    for number, run in enumerate(plan['runs'], start=1):
        run_dir = os.path.join(out_dir, run['id'])
        bbr_flows, cubic_flows = (int(part) for part in run['mix'].split(':'))
        algorithms = ['bbr'] * bbr_flows + ['cubic'] * cubic_flows
        started = time.time()
        print(f"[{number:3d}/{total}] {run['id']} ...", end=' ', flush=True)
        status = run_one(run_dir, algorithms, run['buffer_bdp'], plan['dur'])
        print(f'{status} ({time.time() - started:.0f} s)', flush=True)


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--flows', type=int, default=6, help='flows per run, a multiple of 6 (6, 12 or 24)')
    args = parser.parse_args()
    if args.flows % 6 != 0:
        sys.exit('--flows must be a multiple of 6.')
    return args


def main():
    args = parse_args()
    if os.geteuid() != 0:
        sys.exit('Run with sudo.')
    os.environ.setdefault('SHELL', '/bin/bash')
    check_bbrv3()

    # an absolute path, since iperf3 --daemon changes to / and a relative log file would end up there
    script_dir = os.path.dirname(os.path.abspath(__file__))
    out_dir = os.path.join(script_dir, 'results', time.strftime('%Y%m%d-%H%M%S') + f'-{args.flows}flows')
    os.makedirs(out_dir)
    plan = make_plan(args.flows)
    save_json(os.path.join(out_dir, 'plan.json'), plan)
    hours = len(plan['runs']) * (DURATION_S + 12) / 3600
    print(f"New series: {out_dir} ({len(plan['runs'])} runs of {DURATION_S} s, about {hours:.1f} h)")

    spinners = start_spinners()
    try:
        run_series(plan, out_dir)
        print(f"\nDone. Analyse with:  python3 {os.path.join(script_dir, 'analyze_results.py')} {out_dir}")
    finally:
        for spinner in spinners:
            spinner.kill()
        clean_up_mininet()
        run_command(f'chmod -R a+rwX {out_dir}')  # the script runs as root


if __name__ == '__main__':
    main()
