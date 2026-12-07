# bbrv3-cubic-deep-buffers

Scripts and results for the paper *Sharing Bandwidth Between BBRv3 and CUBIC in Deep Buffers and Unequal Flow Mixes* (Pius Isaksson, Umeå University, 2026).

## Requirements
- Linux 6.4 built from Google's BBRv3 source (release bbrv3-2024-11-22)
- Mininet, Open vSwitch and iPerf3 3.9
- Python 3 with NumPy and SciPy for the analysis

## Running the experiments
    sudo python3 run_experiments.py              # 6 flows, 100 runs (about 5 h)
    sudo python3 run_experiments.py --flows 12
    sudo python3 run_experiments.py --flows 24
