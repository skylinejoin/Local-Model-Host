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
