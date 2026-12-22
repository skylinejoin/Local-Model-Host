# V0.2 Phase 2: live admission

## Deadline Safety (GO/ACK v1)

The CLI uses one host monotonic nanosecond deadline. The supervisor checks
before sending, and the trusted Gate checks after reading the bounded frame and
immediately before the single create call. The time limit is inclusive at
expiry. The line-delimited local JSON protocol binds both messages to the
version, Job instance epoch and attempt ID. Legacy bare GO is invalid. Control
messages use private pipes, separate from application output; the application's
stdio behavior is not repurposed for ACK. A timed-out/failed write may have
delivered bytes and is never retried as an authorization.

**State:** WAIT → GATE_ASSIGNED → GO_ATTEMPT → WAIT_ACK → CREATED / REJECTED /
SPAWN_FAILED / START_UNKNOWN → REAP. CREATION is not application readiness.
A missing ACK or creation observed after expiry is unknown for admission
purposes, not proof the command did not run. CLI results that reached the
launch protocol include a typed `launch_status`; existing top-level statuses
remain. Gate/app exit codes are not used as proof of creation. No normal
Windows spawn, pipe scheduling, termination or user code execution is hard
real-time. Application side effects cannot be rolled back.

Keep the Job handle until its active process count reaches zero. Cleanup errors
retain existing bounded retry behavior. A live CLI attempt creates the per-user
`%LOCALAPPDATA%\LocalModelHost\live-cleanup.pending` marker inside the existing
controller lock. A confirmed cleanup clears it; an abandoned/faulted attempt
can leave it behind and future live attempts refuse to launch. If necessary,
verify that the old Gate and its owned tree have exited (or reboot) before
manually removing the marker. Do not remove it for a running controller. The
dry-run path does not create it. Different OS users do not share the marker.

## Telemetry Reliability

The live controller attaches metadata independently to CPU, available RAM,
the existing caller-visible commit indicator, GPU utilization, and free VRAM.
Sample states are **WARMUP → FRESH → STALE** with **UNKNOWN** and **ERROR** as
fail-closed alternatives. New source epochs require renewed stable evidence;
a repeated cursor cannot advance stability or extend validity. A batch advances
stability at most once; even an intermediate high sample vetoes the batch.
A source state is evaluated again before GO. The GO expiry is the earlier of
the admission deadline and the required evidence's earliest expiry. This is
not a GPU resource reservation. The ordinary threshold/hysteresis settings
and configured poll defaults are unchanged; driver calls are synchronous inside a separate, bounded telemetry Worker.
The ordinary Supervisor never calls NVIDIA drivers directly. A slow native
query may block its Worker but cannot extend earlier evidence or GO.
CUPTI can use an explicit read-only elevated broker with a nested Worker Job;
the Supervisor and managed application retain ordinary-user privileges.

The default GPU utilization source uses NVIDIA's NVML sample cursor (requires a
supported Windows driver and the `nvidia-ml-py` binding). Bootstrap drains
historical samples without voting. A fast query, successful NVML call or a
growing raw timestamp is not proof of age; `nvidia-smi` fallback values are
diagnostic only. Configured GPU evidence is required even for a CPU-only
task. **Without a validated source clock, live GPU-configured admission
fails closed** (including the current CLI's explicitly GPU-configured
CPU-only path). Dry-run and offline numeric simulations remain available.

Do not set the optional top-level `"nvml_sample_clock": "verified-unix-us"`
just to make admission pass. It enables an experimental mapping only after
the operator has independently validated that this exact GPU/driver/API
produces Unix-microsecond sample stamps and tested their correlation and
age. It is not an NVIDIA guarantee. The mapper rejects implausible or
discontinuous correlation and consumes a conservative lower bound, not an
invented exact `observed_at`. Use the default diagnostic mode until then.
The 400 ms GPU / 250 ms host and direct-memory TTL limits are conservative
configuration defaults, not universally qualified best values. The optional
GB205/621.47 CUPTI profile uses independent 125 ms capture epochs with 10 ms
windows and a conservative session-start age bound; QPC and the policy
monotonic clock are checked separately. No actual observation time is invented.
The R6 acceptance for a tested SHA is described in [the validation record](v0.2-validation.md).

### Windows acceptance checklist (repeat on the exact release candidate)

1. In a disposable Windows session, install requirements, run unit tests and
   dry-run. Verify that an unvalidated source stays UNKNOWN, and use the NVML
   cursor to check identity, clock domain, warm-up, freeze and device recovery
   before enabling the optional clock profile.
2. Run an innocuous, short-lived application with a unique startup marker;
   verify ACK is separate from stdout. Test delayed Gate receipt and lost
   ACK, app exit code 125, live descendants, and no second launch while
   verification is pending. Confirm Job active-count zero and marker removal.
3. Confirm baseline CPU/memory settings stayed unchanged. Independently
   qualify query tails and sample TTLs, stale CPU/RAM during slow GPU calls,
   pressure recovery and admission latency. The 300 ms unit simulation only demonstrates aliasing; physical pulse
   evidence is separate and limited to its exact SHA, device and pulse phase.
4. For the opt-in elevated broker, use identification-only named-pipe SQOS,
   bind both PIDs and parent creation identity, require known system driver
   paths and an isolated fixed dependency environment. Verify no external
   executable fallback, no application elevation, no grant on failures,
   and cleanup of the broker-owned Worker Job after ordinary parent death.
