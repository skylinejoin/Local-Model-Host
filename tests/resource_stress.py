"""Batch resource-policy experiments. Run from the repository root as a module."""
import argparse
import json
import random
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path

from policy import Limits, Snapshot, Task
from run import supervise

SCENARIOS = (
    "healthy", "admission_burst", "runtime_burst", "stale_admission",
    "stale_runtime", "stale_rejection", "stale_reclaim", "loss_wait",
    "loss_preflight", "loss_runtime", "invalid_wait", "invalid_runtime",
    "oscillation", "oscillation_wait", "between_polls", "nonzero_exit", "runtime_timeout",
    "slow_admission", "slow_runtime",
)
# Rotate through these probes in the healthy scenario without changing the random stream.
HEALTHY_RELEASE_DELAYS_MS = ((0, 0, 0), (2, 0, 0), (0, 2, 0), (0, 0, 2))
RESOURCE_SPIKES = {
    "cpu_pct": 96, "ram_free_mib": 1200, "commit_free_mib": 1100,
    "gpu_pct": 97, "vram_free_mib": 800,
}


@dataclass
class Clock:
    ms: int = 0

    def __call__(self):
        return self.ms / 1000

    def sleep(self, seconds):
        self.ms += round(seconds * 1000)


@dataclass
class Episode:
    task: Task
    healthy: Snapshot
    pressure: Snapshot
    hazard: tuple[int, int] | None
    oscillate_start: bool
    oscillate_run: bool
    delay: int
    lag: int
    wait: int
    runtime: int
    exit_after: int | None
    exit_code: int
    loss_at: int | None
    invalid_at: int | None
    invalid: Snapshot
    scheduling_delay: int = 0
    go_write_delay: int = 0
    gate_receive_delay: int = 0

    def truth(self, ms):
        if self.hazard and self.hazard[0] <= ms < self.hazard[1]:
            return self.pressure
        if self.oscillate_start and 1000 <= ms < 2000:
            return replace(self.healthy, cpu_pct=61, gpu_pct=46)
        if self.oscillate_run and ms >= 7000 and ms // 1000 % 2:
            return replace(self.healthy, cpu_pct=84, gpu_pct=84)
        return self.healthy


def make_episode(rng, scenario, index):
    task = Task(f"task-{index % 8}", ["unused"], rng.choice((0, 1024, 2048, 3072)))
    safe = Snapshot(rng.randrange(10, 55), rng.randrange(6800, 11000),
                    rng.randrange(6800, 13000), rng.randrange(5, 40), rng.randrange(6500, 12000))
    field = rng.choice(tuple(RESOURCE_SPIKES))
    spike = RESOURCE_SPIKES[field]
    busy = replace(safe, **{field: spike})
    query = rng.randrange(40, 251)
    start = 2000 + 4 * query
    offset = rng.randrange(80, 801)
    invalid = replace(safe, **{field: rng.choice((None, True, -1, float("nan"), float("inf"), "bad"))})
    episode = Episode(task, safe, busy, None, False, False, query, 0, 6500, 8000,
                      rng.randrange(3500, 5001), 0, None, None, invalid)
    if scenario == "healthy":
        episode.wait = start + 1
        episode.scheduling_delay, episode.go_write_delay, episode.gate_receive_delay = (
            HEALTHY_RELEASE_DELAYS_MS[index % len(HEALTHY_RELEASE_DELAYS_MS)]
        )
    elif scenario == "admission_burst":
        episode.hazard = (offset, 2200 + offset)
    elif scenario in ("runtime_burst", "stale_runtime"):
        episode.hazard = (start + offset, start + 9000)
        if scenario == "stale_runtime":
            episode.lag = rng.randrange(1000, 2901)
    elif scenario == "stale_admission":
        episode.hazard = (start - max(1, query // 2), start + 9000)
    elif scenario == "stale_rejection":
        episode.hazard = (-15000, 0)
        episode.lag = rng.randrange(7000, 9501)
    elif scenario == "stale_reclaim":
        episode.hazard = (-3000, -2000)
        episode.lag = start + 2000 + query + rng.randrange(1, 500)
        # Inject history only once the simulated job has started.
    elif scenario == "between_polls":
        episode.hazard = (start + query + 60, start + query + 360)
    elif scenario.startswith("loss_"):
        episode.loss_at = {"loss_wait": rng.randrange(1, 4), "loss_preflight": 4,
                           "loss_runtime": rng.randrange(5, 8)}[scenario]
    elif scenario.startswith("invalid_"):
        episode.invalid_at = {"invalid_wait": rng.randrange(1, 4),
                               "invalid_runtime": rng.randrange(5, 8)}[scenario]
    elif scenario == "oscillation":
        episode.oscillate_start = episode.oscillate_run = True
        episode.wait = 8500
        episode.exit_after = 7000
    elif scenario == "oscillation_wait":
        episode.oscillate_start = True
        episode.hazard = (3000, 4000)
        # A final healthy sample gives too short a streak before the wait expires.
        episode.wait = 5500
    elif scenario == "nonzero_exit":
        episode.exit_code = rng.choice((-9, 1, 7, 137))
    elif scenario == "runtime_timeout":
        episode.exit_after = None
        episode.runtime = rng.randrange(1250, 2751)
    elif scenario == "slow_admission":
        episode.delay = rng.randrange(750, 1001)
        third_query_start = 2 * (1000 + episode.delay)
        episode.wait = third_query_start + episode.delay // 2
    elif scenario == "slow_runtime":
        episode.delay = rng.randrange(750, 1001)
        episode.runtime = rng.randrange(1250, 1751)
        episode.exit_after = None
    return episode, field


class Trace:
    def __init__(self, episode, scenario, clock):
        self.episode = episode
        self.scenario = scenario
        self.clock = clock
        self.samples = []
        self.authorization_checked_at = None
        self.authorized_at = None
        self.go_write_started_at = None
        self.go_written_at = None
        self.gate_receive_due = None
        self.gate_received_at = None
        self.closed = None
        self.starts = self.closes = self.creates = 0
        self.fault_at = None

    def sample(self):
        ep = self.episode
        sent = self.clock.ms
        self.clock.ms += ep.delay
        self.samples.append((sent, self.clock.ms))
        number = len(self.samples)
        if number == ep.loss_at:
            self.fault_at = sent
            raise TimeoutError("injected sample loss")
        if number == ep.invalid_at:
            self.fault_at = sent
            return ep.invalid
        lag = ep.lag
        if self.scenario == "stale_reclaim" and number <= 4:
            lag = 0
        return ep.truth(sent - lag)

    def backend(self, _):
        self.creates += 1
        return self

    def start(self, command, env, *, before_release):
        self.authorization_checked_at = self.clock.ms
        before_release()
        self.authorized_at = self.clock.ms
        ep = self.episode
        self.clock.ms += ep.scheduling_delay
        self.go_write_started_at = self.clock.ms
        self.clock.ms += ep.go_write_delay
        self.go_written_at = self.clock.ms
        # The gate can receive the token later, independently of the controller clock.
        self.gate_receive_due = self.go_written_at + ep.gate_receive_delay
        self.starts += 1

    def observe_gate_receipt(self):
        if self.gate_receive_due is not None and self.clock.ms >= self.gate_receive_due:
            self.gate_received_at = self.gate_receive_due

    def poll(self):
        self.observe_gate_receipt()
        ep = self.episode
        if (self.gate_received_at is not None and ep.exit_after is not None
                and self.clock.ms >= self.gate_received_at + ep.exit_after):
            return ep.exit_code
        return None

    def close(self):
        self.observe_gate_receipt()
        self.closes += 1
        self.closed = self.clock.ms


def oracle_has_capacity(sample, task, *, starting):
    """Independent reference for default thresholds and physically valid ground truth."""
    if starting:
        return (sample.cpu_pct < 60 and sample.gpu_pct < 45
                and min(sample.ram_free_mib, sample.commit_free_mib) >= 6144
                and sample.vram_free_mib >= 3072 + task.vram_peak_mib)
    return (max(sample.cpu_pct, sample.gpu_pct) < 85
            and min(sample.ram_free_mib, sample.commit_free_mib) >= 4096
            and sample.vram_free_mib >= 3072)


def reference_can_start(episode):
    """Fresh truth at sample delivery with the same call cost and authorization deadline."""
    streak = 0
    finished = episode.delay
    while finished < episode.wait:
        if oracle_has_capacity(episode.truth(finished), episode.task, starting=True):
            streak += 1
            if streak == 3:
                preflight = finished + episode.delay
                return preflight < episode.wait and oracle_has_capacity(
                    episode.truth(preflight), episode.task, starting=True,
                )
        else:
            streak = 0
        finished += 1000 + episode.delay
    return False


def new_stats():
    counts = Counter({
        "authorization_check_at_or_after_deadline": 0,
        "authorization_at_or_after_deadline": 0,
        "go_write_at_or_after_deadline": 0,
        "gate_receive_at_or_after_deadline": 0,
    })
    return {"counts": counts, "pressure_to_close_ms": Counter(),
            "fault_to_close_ms": Counter(), "runtime_overrun_ms": Counter(),
            "authorization_overrun_ms": Counter(), "go_write_overrun_ms": Counter(),
            "gate_receive_overrun_ms": Counter(), "pressure_by_resource": Counter()}


def measure(stats, episode, field, trace, result):
    counts = stats["counts"]
    counts["episodes"] += 1
    counts["telemetry_samples"] += len(trace.samples)
    counts[result["status"]] += 1
    if "reason" in result:
        counts["reason/" + str(result["reason"])] += 1
    if result["status"] == "failed":
        counts[f"exit_code/{result['exit_code']}"] += 1
    expected_starts = int(result["status"] != "not_started")
    if (trace.starts != expected_starts or trace.creates > 1
            or trace.creates < trace.starts or trace.closes != trace.creates):
        counts["lifecycle_violations"] += 1
    checked = trace.authorization_checked_at
    if checked is not None and checked >= episode.wait:
        counts["authorization_check_at_or_after_deadline"] += 1
    for event, timestamp in (
        ("authorization", trace.authorized_at),
        ("go_write", trace.go_written_at),
        ("gate_receive", trace.gate_received_at),
    ):
        if timestamp is not None and timestamp >= episode.wait:
            counts[f"{event}_at_or_after_deadline"] += 1
            stats[f"{event}_overrun_ms"][timestamp - episode.wait] += 1

    if trace.go_written_at is None:
        if result["status"] == "not_started" and reference_can_start(episode):
            counts["false_rejection"] += 1
        return

    counts["go_writes"] += 1
    prelaunch = [end for _, end in trace.samples if end <= trace.authorized_at]
    if not all(oracle_has_capacity(episode.truth(end), episode.task, starting=True)
               for end in prelaunch[-4:]):
        counts["false_admission"] += 1
    if result.get("reason") == "runtime limit":
        stats["runtime_overrun_ms"][trace.closed - trace.go_written_at - episode.runtime] += 1
    if trace.fault_at is not None and result["status"] == "interrupted_unknown":
        counts["telemetry_fail_closed"] += 1
        stats["fault_to_close_ms"][trace.closed - trace.fault_at] += 1
    if episode.hazard and trace.gate_received_at is not None:
        begin, end = episode.hazard
        if max(begin, trace.gate_received_at) < min(end, trace.closed):
            counts["runtime_pressure_exposures"] += 1
            if (result["status"] == "interrupted_unknown"
                    and not oracle_has_capacity(episode.truth(trace.closed), episode.task, starting=False)):
                counts["pressure_reclaims"] += 1
                stats["pressure_by_resource"][field] += 1
                stats["pressure_to_close_ms"][trace.closed - max(begin, trace.gate_received_at)] += 1
            else:
                counts["unreclaimed_pressure_episodes"] += 1
    if (result["status"] == "interrupted_unknown"
            and result.get("reason") in ("CPU pressure", "GPU pressure", "RAM reserve", "commit reserve", "VRAM reserve")
            and oracle_has_capacity(episode.truth(trace.closed), episode.task, starting=False)):
        counts["reclaim_without_current_pressure"] += 1


def describe(histogram):
    count = histogram.total()
    if not count:
        return None
    thresholds = [(count * p + 99) // 100 for p in (50, 95, 99, 100)]
    values = []
    seen = 0
    for value, frequency in sorted(histogram.items()):
        seen += frequency
        while thresholds and thresholds[0] <= seen:
            values.append(value)
            thresholds.pop(0)
    return dict(zip(("n", "p50", "p95", "p99", "max"), [count, *values]))


def batch(seed, rounds):
    rng = random.Random(seed)
    scenarios = {name: new_stats() for name in SCENARIOS}
    limits = Limits()
    for index in range(rounds):
        for name, stats in scenarios.items():
            episode, field = make_episode(rng, name, index)
            clock = Clock()
            trace = Trace(episode, name, clock)
            result = supervise(
                episode.task, limits, trace, trace.backend, sleep=clock.sleep, clock=clock,
                wait_seconds=episode.wait / 1000, run_seconds=episode.runtime / 1000,
            )
            measure(stats, episode, field, trace, result)
    total = new_stats()
    for stats in scenarios.values():
        for key, histogram in stats.items():
            total[key].update(histogram)
    return {
        "mode": "synthetic",
        "seed": seed,
        "episodes_per_scenario": rounds,
        "summary": format_stats(total),
        "scenarios": {name: format_stats(stats) for name, stats in scenarios.items()},
    }


def format_stats(stats):
    return {
        key: describe(value) if key.endswith("_ms") else dict(value)
        for key, value in stats.items()
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=20260101)
    parser.add_argument("--rounds", type=int, default=6000, help="episodes per scenario")
    parser.add_argument("--output", type=Path, help="optional destination for the same JSON")
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("--rounds must be positive")
    payload = batch(args.seed, args.rounds)
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(serialized, encoding="utf-8")
    else:
        print(serialized, end="")
    counts = payload["summary"]["counts"]
    if counts.get("lifecycle_violations") or counts.get("authorization_at_or_after_deadline"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
