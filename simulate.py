"""Deterministic policy example; does not launch processes or inspect hardware."""
from policy import Snapshot, Limits, Task, Gate, pressure

if __name__ == '__main__':
    limits = Limits(stable_samples=3)
    task = Task('synthetic GPU task', ['unused'], 2048)
    gate = Gate(limits, task)
    samples = [Snapshot(95, 12000, 16000, 95, 1500),
               Snapshot(20, 12000, 16000, 20, 9000),
               Snapshot(20, 12000, 16000, 20, 9000),
               Snapshot(20, 12000, 16000, 20, 9000)]
    for i, sample in enumerate(samples, 1):
        ready, reason = gate.observe(sample)
        print(f'Sample {i}: ' + ('ADMIT' if ready else reason or 'waiting for stable headroom'))
    sample = Snapshot(40, 10000, 14000, 96, 2000)
    print('Runtime: ' + ('STOP managed task: ' + reason if (reason := pressure(sample, limits, task, starting=False)) else 'continue'))
    print('Simulation only. No model or game was started.')
