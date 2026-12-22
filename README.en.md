# Local Model Host v0.2.1

[简体中文](README.md) | **English**

A single-task resource admission tool for Windows + NVIDIA computers. It checks resources before attempting to start an explicitly specified, trusted and disposable command; under excessive pressure, telemetry failure or timeout, it attempts to reclaim the process tree it created. It does not take control of games, act as a model server, or provide a security sandbox.

**Current source release: [v0.2.1](https://github.com/skylinejoin/Local-Model-Host/releases/tag/v0.2.1).** Refer to the exact tagged commit and matching verification evidence. Live execution is always opt-in. Start with a configuration dry run, not a real workload.

## Features and limitations

| Capability | Current behavior |
| --- | --- |
| CPU and committed memory | A Windows Job Object limits the CPU rate and committed memory of the managed process tree. Committed memory is not RSS or a hard limit on the host's physical RAM. |
| NVIDIA GPU and VRAM | Observes the configured device-level GPU metric and available VRAM by GPU UUID. CUPTI measurement is not the same as NVML whole-card kernel-busy utilization. Only trusted, unique, unexpired samples participate in admission; it does not limit a process's GPU compute, VRAM or memory bandwidth. |
| Admission and cleanup | Requires consecutive healthy samples and a final recheck before launch; Before sending GO, the Supervisor verifies Gate Job membership; Gate verifies the authorization deadline. It does not blindly resend authorization after timeouts or unknown states. |
| Platform scope | Linux supports dry runs, unit tests and simulation, not native Job limits. No live AMD/Intel GPU support. |
| Not included | Resident models, multi-task queues, dedicated ComfyUI/TTS/LLM adapters, automatic game detection, frame-time feedback loops, lossless preemption or task resumption. |

## Quick start: no task execution

Requires **Python 3.11 or later**. On Windows, use a known CPython interpreter and run these commands in the repository root. No GPU, administrator rights or third-party dependencies are required for a dry run.

```powershell
python --version
python run.py config.example.json
python simulate.py
python -m unittest discover -s tests -v
```

`"mode": "dry-run"` and `"command_executed": false` mean the configuration was readable and the task was not started; this does not verify device or driver support for live admission. Unit tests may execute short-lived test fixtures in this repository, but not the configured task. If `python` points to the Microsoft Store placeholder, use the full path to an installed CPython interpreter.

## Windows test-bench preparation and verification

Perform this step only on a Windows test bench that you are authorized to control. Save work, close games and important jobs, use an isolated workspace, and retain results in an evidence directory.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe run.py config.example.json
git rev-parse HEAD
.\.venv\Scripts\python.exe tools/windows_acceptance/acceptance.py --output .\acceptance-results
```

`requirements.txt` includes psutil and the NVIDIA Python binding on Windows. The driver supplies NVML; the binding does not install the driver. The acceptance entry point uses harmless fixtures, not actual games, AI inference or NVIDIA workloads. It covers Deadline, ACK, exit codes, process trees and cleanup markers, not evidence for CPU/memory caps or short NVML pressure tests. Record the host, Python, driver, configuration, full commit SHA and original output. See [acceptance instructions](tools/windows_acceptance/README.md), [native Job ownership](tools/windows_acceptance/R1.md) and the [admission protocol](docs/phase2-protocol.md).

### Managing an actual task

1. Copy the example to a local configuration and preserve the original. Do not commit local commands, paths or device information.
2. Find the device UUID using the NVIDIA driver's `nvidia-smi -L` and fill in `gpu_uuid`. This identifies the device; it does not prove sample freshness.
3. Specify `task.command` as an argument array: preferably the absolute path to a trusted interpreter or executable, followed by individual arguments. No argument may contain a NUL character. Do not concatenate a shell string. Use only short, disposable commands.
4. Enable a live collection profile only after validating freshness, identity and permissions for that device, driver and API. The qualified separate CUPTI broker path on RTX 5070 Ti Laptop / 621.47 is described below. Do not enable the historical NVML clock profile `verified-unix-us` in that environment. Ordinary `nvidia-smi` numbers are diagnostic only; changing a UUID does not make an unknown sample trusted. If clock correlation becomes inconsistent, that Worker's clock profile is permanently revoked; a restarted Worker does not inherit the old qualification. Revalidate the source before running again instead of relying on warm-up. **Even CPU-only tasks currently require trustworthy GPU telemetry in live mode.**
5. Perform another dry run without options. The live entry point is `python run.py config.local.json --execute-experimental`. If no trustworthy source is available, stay in dry-run mode; do not relax thresholds or force a clock profile.

### Configuration fields and defaults

| Field | Example | Purpose |
| --- | ---: | --- |
| `limits.cpu_cap_pct` | 15 | Managed Job CPU rate cap, as a percentage of total host logical CPU capacity. |
| `limits.memory_cap_mib` | 2048 | Committed-memory limit shared by all managed Job members, in MiB. |
| `limits.ram_reserve_mib` / `commit_reserve_mib` | 4096 each | Physical RAM / available commit reserved for the host and caller. Admission also accounts for the Job's commit budget. |
| `limits.vram_reserve_mib` / `task.vram_peak_mib` | 3072 / 0 | Reserved NVIDIA-device VRAM / manually estimated task peak; used for admission, not a VRAM limit. |
| `limits.cpu_start_pct` / `cpu_stop_pct` | 60 / 85 | CPU admission / stop thresholds. |
| `limits.gpu_start_pct` / `gpu_stop_pct` | 45 / 85 | NVIDIA whole-card admission / stop thresholds. |
| `limits.stable_samples` / `poll_seconds` | 3 / 1 s | Consecutive new samples / polling interval; repeated samples do not increase the count, and polling is not source refresh. The broker profile accepts 0.25–10 seconds only; the default is unchanged, and both dry-run and live configuration reject values outside the range. |

Default admission wait: 60 seconds; maximum runtime: 300 seconds. These are time budgets, not hard real-time promises. Default values are conservative examples, not game-tested optimum settings. Short GPU peaks may fall between samples.

## Common results and troubleshooting

- **`not_started`**: first inspect `reason` / `last_blocker`. Possible causes include insufficient headroom, telemetry warm-up or stale samples, or exhausted admission budget. Investigate rather than bypassing the gate by lowering thresholds.
- **`START_UNKNOWN`**: insufficient evidence that an application was created. This is not equivalent to "not started"; do not manually repeat commands with possible side effects. Check cleanup and evidence first.
- **Unconfirmed cleanup**: `%LOCALAPPDATA%\LocalModelHost` may retain `live-cleanup.pending` or `telemetry-cleanup.pending` to prevent another admission. Do not simply delete markers; check owned process trees, cleanup records and telemetry Workers first. The controller may remain alive to protect unreclaimed resources while native I/O termination is unconfirmed. Stop testing and retain the report.
- **Task reclaimed**: outputs may be incomplete and application side effects cannot be rolled back. Do not manage the game itself, an application currently writing important data, or the only copy of data.

## Implementation and roadmap

`run.py` manages one execution and its deadline; `policy.py` handles headroom, thresholds and sample freshness; `windows_job.py` and Gate handle Windows process ownership and cleanup. An isolated telemetry Worker keeps resource-query stalls off the main control path. V0.3 frame-time feedback, GPU in-flight control, cooperative yielding and real game coexistence experiments are not included.

[MIT license](LICENSE) · [Origin and boundaries](LICENSE-NOTES.md) · [Third-party notices](THIRD_PARTY_NOTICES.md) · [Disclaimer](DISCLAIMER.md). Independently implemented; no Breeze source, model weights, games or private configurations are distributed.

## Project navigation

| What to learn | Where to start |
| --- | --- |
| Try without launching a command | Quick start above; [example configuration](config.example.json). |
| Run a custom task | Custom task example below and the live workflow above. |
| Understand admission, timeout and cleanup | Task lifecycle below and the [admission protocol](docs/phase2-protocol.md). |
| Inspect verification coverage | Interpreting acceptance results below and [Windows acceptance entry point](tools/windows_acceptance/README.md). |
| Understand implementation or contribute | Maintenance index below. |

### Custom task example

Copy the configuration to a Git-ignored local file to avoid committing personal paths and GPU identifiers.

```powershell
Copy-Item .\config.example.json .\config.local.json
nvidia-smi -L
.\.venv\Scripts\python.exe run.py config.local.json
```

Replace the example task with a harmless short command, such as the following `task` (the path is illustrative; use your own Python; backslashes are escaped in JSON):

```json
{
  "name": "local short task",
  "command": ["C:\\LMH\\.venv\\Scripts\\python.exe", "-c", "print('hello')"],
  "vram_peak_mib": 0
}
```

`vram_peak_mib: 0` means the task declares no GPU VRAM requirement. The controller still checks telemetry from the specified NVIDIA device and sets `CUDA_VISIBLE_DEVICES=-1`. This environment variable affects only software that honors it; it is not OS-level GPU disablement. A positive value is used for admission budgeting and a device-visibility hint passed to the child process. Do not use arbitrary web pages, script links or untrusted executables as tasks.

### Task lifecycle

1. **Preview**: read and validate JSON; default mode neither starts the task nor probes NVML. Only explicitly passing `--execute-experimental` enters the live Windows path.
2. **Admission wait**: collect consecutive qualifying new samples; repeated samples from one source do not increase the count. Physical memory and system commit must each retain their reserve plus the Job memory allowance; available VRAM must retain the reserve plus estimated task VRAM. Utilization reaching a start threshold prevents admission.
3. **Launch**: place the candidate Gate in a dedicated Windows Job. The Supervisor verifies Gate Job membership before sending GO, and Gate checks GO and its deadline before creating the application. A lost launch acknowledgment does not mean no child was created; do not execute the same task again.
4. **Run**: an independent Worker queries telemetry; the controller does not call NVML synchronously on the main thread. Reaching a stop threshold, falling below a required reserve, telemetry failure or exhausted runtime budget triggers Job cleanup. Application internal state is not saved, and tasks do not resume automatically.
5. **Exit**: verify cleanup of the owned application tree and telemetry Worker. If unconfirmed, retain the relevant markers to prevent another live run; the controller may retain objects while native I/O termination remains unconfirmed. Do not manually clear markers or terminate unrelated processes.

### Result and troubleshooting reference

| Result | Meaning and action |
| --- | --- |
| `dry-run` / `command_executed: false` | Preview only; does not prove driver, task path, hardware or cleanup qualification. |
| `completed` / `failed` | Observed application exit, respectively with exit code 0 or nonzero. Application exit code 125 is not a Gate rejection. |
| `not_started` | Admission denied or launch failed. Inspect `reason`, `last_blocker` and available `launch_status`. Stale or unverifiable GPU data cannot authorize execution; reinstalling Python dependencies is not a clock verification substitute. |
| `interrupted_unknown` | No complete result for an authorized launch or execution, or interrupted under pressure/timeout. Check outputs and cleanup before repeating a non-idempotent task. |
| Configuration errors or cleanup markers | Confirm the same virtual environment, NVIDIA driver and correct UUID. Inspect the current Job, Worker and cleanup evidence first; preserve markers if uncertain. |

The live CLI normally exits with 0 for `completed`, 1 for other task results, and 2 for configuration or cleanup failures. Shell exit code alone cannot tell whether a process was ever created. Sampling gaps cannot guarantee observation of every instantaneous peak; default budgets are not hard real-time guarantees on Windows.

### Interpreting acceptance results

- **Automated tests**: validate admission, protocol, simulated workloads and logic. GitHub Actions includes Ubuntu/Windows Python 3.11 and 3.13 matrices and separate Windows acceptance. Hosted Windows and physical-hardware evidence are different.
- **Physical Windows tests**: tied to specific candidate commits. Lifecycle and R1 evidence do not replace cleanup after telemetry failure, CPU/commit-memory pressure, NVML freshness or 300 ms burst measurements. If the driver cannot supply a trustworthy GPU clock, fail closed; extending stress-test duration does not fill the evidence gap.
- **Performance boundaries**: controlling CPU rate does not guarantee that instantaneous utilization never exceeds a number; peak commit counters do not equal successful allocation; observing GPU utilization is not limiting another process's GPU or VRAM. No guarantee of game FPS gains, inference throughput gains or compatibility with every NVIDIA driver.
- **Version boundaries**: V0.3 game frame feedback, GPU scheduling and inference backend cooperation remain separate research, not V0.2 features. Refer to GitHub Releases and evidence for the matching SHA; a candidate branch is not a formal release.

### Maintenance index

| Path | Role |
| --- | --- |
| `run.py`, `policy.py` | Configuration, task supervision, admission and stop decisions. |
| `windows_job.py`, `gate_worker.py`, `win32_gate_spawn.py` | Native Job, Gate lifecycle and process ownership. |
| `telemetry.py`, `telemetry_isolation.py`, `telemetry_native.py`, `telemetry_worker.py`, `telemetry_wire.py` | Sampling, isolation, pipes and message protocol. |
| `simulate.py`, `tests/`, `tools/windows_acceptance/` | Offline policy simulation, regression tests and Windows acceptance fixtures. |

## Experimental direct CUPTI GPU measurement profile

The default GPU telemetry behavior is unchanged and remains fail-closed if NVML freshness cannot be established.
An explicitly selected alternative profile is **experimental**, not interchangeable with NVML utilization, and its validation does not extend to untested hardware or drivers.

- Currently restricted to the measured GB205 architecture, NVIDIA driver 621.47 and CUPTI library version 13.5.1 (optional official Windows package `nvidia-cuda-cupti==13.5.76`). No vendor binaries are included.
- In an isolated Python environment, install the optional package only if intentionally evaluating this profile. Set `"gpu_measurement_profile": "experimental-cupti-pm-v1"` in a separate config; remove `nvml_sample_clock` if set.
- Requires **existing permission** to read NVIDIA hardware performance counters. The launcher does not change driver or OS settings and rejects elevated controller execution for this profile to avoid running arbitrary AI workload commands as administrator. Do not loosen a system security setting merely to run this prototype. See [NVIDIA performance-counter permissions](https://developer.nvidia.com/nvidia-development-tools-solutions-err_nvgpuctrperm-permission-issue-performance-counters).
- A new single-pass 125ms capture session collects 10ms hardware windows. The initial partial sample is discarded. All complete windows must be contiguous, in the capture interval, finite and non-overflowed; the GPU sample identity is the independent capture sequence. QPC is used only for hardware-window checks. The existing controller monotonic clock separately establishes conservative age and deadline, charging a policy-clock tick against the 400ms TTL. No observation timestamp is invented.
- The metric is the maximum of GR- and SM-active-cycle percentages over the session, with raw NVML utilization and observed NVML batch peaks as additional busy-only vetoes. It is **not** equivalent to NVML kernel busy percentage and does not prove all engines idle. Original admission/stop thresholds, CPU/RAM/VRAM requirements, final fresh sample gate, runtime deadlines and cleanup mechanisms remain unchanged.
- Driver/permission/API/session failures latch UNKNOWN for the current worker. Worker replacement cannot inherit the profile's previous qualification. The optional profiling session is exclusive and may conflict with other tooling; no game frame-time guarantee, full hardware coverage, or broad driver compatibility is claimed.
- Current physical evidence: device-level idle windows, external CUDA and D3D11 copy pulses, a measured 300ms CUDA high-utilization pulse and independent clock-domain validation. Administrator **diagnostic only**, with a fixed harmless placeholder and default resource thresholds, demonstrated real successful creation/exit and complete Worker cleanup while idle, and real refusal at the final GO check during a 300ms CUDA pulse (92.57% reading). A normal-user probe using the **direct** profile on the same machine failed closed on driver permissions; the separate broker profile below can obtain counters without elevating the application. The default one-second supervisor polling can miss a burst between observations; this is not a hard real-time guarantee. A dry run only previews config and does not perform GPU sampling.

## Isolated administrator collection process (experimental live mode)

`gpu_measurement_profile: "experimental-cupti-broker-v1"` enables a separate elevated collection process without changing NVIDIA's default counter restrictions. Supervisor, Gate, Job and the user-specified application always start from the **ordinary-privilege** controller. The CLI refuses if the controller is already elevated. Never give UAC authorization to an untrusted checkout, interpreter or dependency.

- Use a separate, trusted Python venv and preinstall the pinned optional official CUPTI dependency. Run `python run.py config.cupti.local.json --execute-experimental` with ordinary privileges. Selecting the broker profile requests one UAC confirmation for the fixed, read-only collection process. If denied or unconfirmed it does not launch the application and does not automatically request elevation again.
- The ordinary controller creates a random, one-time local message pipe and verifies that the connecting PID matches the process handle returned by ShellExecuteEx. The broker verifies server PID, parent's creation time and actual base interpreter path, and explicitly restricts client impersonation to Identification when connecting; it does not give an ordinary-privilege server administrator impersonation capabilities. IPC permits only bounded sample/close messages, with strict session, generation, request ID and deadline checks; specifying application commands via IPC is prohibited.
- The elevated side uses a fixed base interpreter, running with `-I -S -B`. Dependencies come from the ordinary controller's trusted venv, without executing .pth or sitecustomize; the Worker runs inside the broker's private kill-on-close Job. Only the broker reads hardware counters, not the application Job. The elevated Worker does not inherit external CUDA/NVTX injection or PATH/Python search environment; it verifies the pinned NVML binding (13.620.70) and loaded module identity, loads NVML/CUDA from system directories and uses a process-local restricted DLL search policy (no global changes). If NVML is missing in CUPTI mode, no external nvidia-smi fallback is launched; return UNKNOWN. Source permission/exclusivity conflicts, timeouts and abnormal data all yield UNKNOWN without automatically allowing tasks again. A watchdog terminates collection if the broker loses its owner, the parent exits or no request arrives for too long; normal exit code 0 is returned only after positively confirming cleanup of the nested Worker Job. Unconfirmed cleanup retains the markers.
- CUPTI profiles requery VRAM and host RAM/CPU after actual GPU capture, retaining independent validity windows rather than relabeling old data as fresh. Default thresholds, polling interval, original Deadline and Job cleanup policy do not change.
- This is a restricted-configuration experimental live implementation, not a system-level sandbox for arbitrary malicious local programs. Deployment requires trusted release contents, interpreter and dependency integrity; it does not change NVIDIA or Windows global settings or guarantee coverage across every GPU, driver, GPU engine or game frame time.

A separate example `config.cupti.example.json` and optional dependencies file `requirements-cupti.txt` are provided. In a trusted ordinary-privilege venv, use `python -m pip install -r requirements.txt -r requirements-cupti.txt` (Windows only), copy `config.cupti.example.json` to the ignored `config.cupti.local.json` and replace the UUID. Then run `python run.py config.cupti.local.json` to preview or `python run.py config.cupti.local.json --execute-experimental` to explicitly execute. UAC authorizes only the read-only broker, not the configured application command.

Historical candidate exact-source acceptance (see [V0.2 historical candidate verification archive](docs/v0.2-validation.md)): the ordinary-privilege CLI started a known harmless placeholder at default thresholds (application confirmed non-admin token, exit 0 and no remaining cleanup markers); a 300 ms pressure test reached a fresh final-GO reading of 91.83%, refused admission and cleaned up; terminating the ordinary test parent in a fault-injection case caused the identified administrator broker PID and both collection descendants to exit. Evidence is limited to the tested device and driver, not all platforms.

Final pre-release review strengthened privilege boundaries. Historical candidate verification does not qualify other commits. For the formal release and its exact physical and CI evidence, refer to the [v0.2.0 release notes](https://github.com/skylinejoin/Local-Model-Host/releases/tag/v0.2.0).

### v0.2.1 configuration-hardening verification scope (2026-12-22)

This follow-up only strengthens configuration validation: the broker profile limits polling to 0.25–10 seconds without changing the 1-second default; arguments containing NUL are rejected before interacting with a Job, cleanup marker, or telemetry. Resource thresholds, sample lifetimes, admission and cleanup mechanisms remain unchanged.

- Linux (Python 3.12.16): 217 unit tests, 216 passed, one Windows-native test skipped.
- Native Windows (Python 3.11.16): 217 unit tests, 215 passed, two non-Windows/POSIX-specific tests skipped; neither the ordinary nor the broker configuration dry-run ran an application command. Harmless lifecycle fixtures passed 5/5 and native R1 Job-membership and cleanup fixtures passed 5/5.
- All four [v0.2.1 hosted CI jobs](https://github.com/skylinejoin/Local-Model-Host/actions/runs/51061853308) passed.
- These results apply to the tested tree identified in the [configuration-hardening verification record](docs/v0.2-validation.md#configuration-validation-follow-up); subsequent changes were documentation only. No GPU/CUPTI, real broker/UAC, CPU or GPU pressure, real AI workloads or games were retested. Historical R6 physical-hardware evidence remains scoped to its original verified versions; see the [v0.2.0 release record](https://github.com/skylinejoin/Local-Model-Host/releases/tag/v0.2.0). It does not automatically establish physical-hardware qualification for new code.
