# Local Model Host V0.2

面向 Windows + NVIDIA 电脑的单任务资源准入工具。它先检查资源，再尝试启动一条你明确指定、可信且可丢弃的命令；压力过高、遥测失效或运行超时，会尝试回收它创建的进程树。它不接管游戏进程，不是模型服务器，也不是安全沙箱。

**版本状态：以 [GitHub Releases](https://github.com/skylinejoin/Local-Model-Host/releases) 的标签、完整 SHA 和对应验收证据为准。** 实时执行始终需要显式选择，第一次请用配置预演，不要带真实工作负载。

## 功能与限制

| 能力 | 当前行为 |
| --- | --- |
| CPU 与提交内存 | Windows Job Object 限制受管进程树的 CPU 速率和提交内存。提交内存不是 RSS，也不是整机物理 RAM 硬限额。 |
| NVIDIA GPU 与显存 | 按 GPU UUID 观察已选配的设备级 GPU 指标和可用显存；CUPTI 测量不等同 NVML 整卡 kernel-busy 指标。仅可信、去重且未过期的样本才参与准入；它不限制某个进程的 GPU 算力、显存或内存带宽。 |
| 准入与回收 | 启动前需要连续健康样本及最后复检；Gate 开始运行前核对 Job 归属。超时或状态不明时不会盲目重发授权。 |
| 平台范围 | Linux 可预演、跑单测和模拟，不提供原生 Job 限制；没有 AMD/Intel GPU 实时支持。 |
| 不包含 | 驻留模型、多任务队列、ComfyUI/TTS/LLM 专用适配器、自动识别游戏、帧时间闭环、无损抢占和任务续跑。 |

## 快速开始：不会执行任务

需要 **Python 3.11 或更新**；如使用 Windows，请用一个明确的 CPython 解释器，并在仓库根目录执行。无需 GPU、管理员权限或第三方依赖即可预演。

```powershell
python --version
python run.py config.example.json
python simulate.py
python -m unittest discover -s tests -v
```

看见 `"mode": "dry-run"` 和 `"command_executed": false` 表示配置可读、任务没有启动；这不检查设备或驱动能否支持实际准入。单元测试可能运行仓库内的短生命周期测试夹具，不运行配置中的任务。若 `python` 指向 Microsoft Store 占位程序，请改用已经安装的 CPython 的完整路径。

## Windows 台架准备与实测

仅在你有权控制的 Windows 台架上做这一步。先保存工作、关闭游戏和重要作业，使用隔离的工作区，并在证据目录中保留运行结果：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe run.py config.example.json
git rev-parse HEAD
.\.venv\Scripts\python.exe tools/windows_acceptance/acceptance.py --output .\acceptance-results
```

`requirements.txt` 包含 `psutil` 和 Windows 上的 NVIDIA Python 绑定。驱动提供 NVML，Python 绑定不会安装驱动。上述验收入口使用无害夹具，不测试真实游戏、AI 推理或 NVIDIA 负载；它覆盖 Deadline、ACK、退出码、进程树、清理标记，不代替 CPU/memory cap 与 NVML 短时压力证据。记录宿主、Python、驱动、配置、完整提交 SHA 和输出原件；查看[验收说明](tools/windows_acceptance/README.md)、[原生 Job 归属说明](tools/windows_acceptance/R1.md)和[准入协议](docs/phase2-protocol.md)。

### 实际管理一次任务

1. 把示例复制为本机配置，保持原件不变。不提交本机的命令、路径和设备信息。
2. 用 NVIDIA 驱动带的 `nvidia-smi -L` 查设备 UUID，填写 `gpu_uuid`。这只确认设备身份，不证明样本新鲜。
3. 将 `task.command` 写成参数数组：第一个元素建议为可信解释器或程序的绝对路径，后面逐个写参数；不要拼成一条 Shell 字符串。只用短时、可丢弃的命令。
4. 只有在同一设备、驱动及 API 的样本时效、身份和许可都经过验证后，才启用对应实时采集 profile。已验证 RTX 5070 Ti Laptop / 621.47 的独立 CUPTI broker 路径见下文；历史 NVML 时钟 profile `verified-unix-us` 不应在该环境启用。普通 `nvidia-smi` 数值只是诊断，换 UUID 不会让未知样本变成可信。 时钟关联出现矛盾后，该 Worker 的时钟 profile 永久撤销；异常重启 Worker 也不继承旧资格。重新运行前必须重新验证来源，不可仅依靠预热恢复资格。**即使任务纯 CPU，当前 live 也要求可信 GPU 遥测。**
5. 先再做一次无选项预演。实际执行入口是 `python run.py config.local.json --execute-experimental`。没有可信源就保留预演模式，不放宽阈值或强行启用时钟 profile。

### 配置字段与默认值

| 字段 | 示例 | 用途 |
| --- | ---: | --- |
| `limits.cpu_cap_pct` | 15 | 受管 Job 的 CPU 速率上限，占整机逻辑 CPU 容量百分比。 |
| `limits.memory_cap_mib` | 2048 | 受管 Job 所有成员共享的提交内存上限，单位 MiB。 |
| `limits.ram_reserve_mib` / `commit_reserve_mib` | 各 4096 | 保留给宿主的物理 RAM / 调用方可用提交量。准入预检另计 Job 提交预算。 |
| `limits.vram_reserve_mib` / `task.vram_peak_mib` | 3072 / 0 | NVIDIA 设备保留显存 / 任务人工估计峰值；只用于准入，不是显存限制。 |
| `limits.cpu_start_pct` / `cpu_stop_pct` | 60 / 85 | CPU 进入 / 停止阈值。 |
| `limits.gpu_start_pct` / `gpu_stop_pct` | 45 / 85 | NVIDIA 整卡进入 / 停止阈值。 |
| `limits.stable_samples` / `poll_seconds` | 3 / 1 s | 连续新样本数 / 轮询间隔；重复样本不增加计数，轮询不等于源刷新。 |

默认准入等待 60 秒、运行最多 300 秒。它们是预算，不是硬实时承诺。默认值是保守示例，不是经过游戏实测的最优设置；短 GPU 峰值可能落在采样间隙。

## 常见结果和排查

- **`not_started`**：先看 `reason` / `last_blocker`。可能是资源余量不足、样本未预热或老化、准入预算耗尽；确认原因后再跑，不要靠降低阈值绕过。
- **`START_UNKNOWN`**：没有足够证据确认应用是否已创建。它不等同于“没启动”，不要手动重复启动可能带来副作用的命令。先核对回收和证据。
- **清理未确认**：`%LOCALAPPDATA%\LocalModelHost` 下可能保留 `live-cleanup.pending` 或 `telemetry-cleanup.pending`，防止再次放行。不要直接删除标记；先核对拥有的进程树、回收记录和 telemetry Worker。原生 I/O 未确认终止时，控制器可能继续存活以保护未回收资源。停止测试并保留报告，不应绕过。
- **任务被回收**：输出可能不完整，程序副作用不可回滚。不要让工具管理游戏本身、工作中正在写入的程序，或唯一一份数据。

## 实现与路线

`run.py` 管一次执行和截止时间；`policy.py` 管余量、门槛和样本时效；`windows_job.py` 与 Gate 负责 Windows 进程归属与回收；隔离的遥测 Worker 让资源查询不堵住主控制路径。V0.3 的帧时间反馈、GPU 在途控制、合作式让位和真实游戏共存试验不属于此版本。

[MIT 许可证](LICENSE) · [来源与边界](LICENSE-NOTES.md) · [第三方说明](THIRD_PARTY_NOTICES.md) · [免责声明](DISCLAIMER.md)。本项目独立实现，不包含 Breeze 源码、模型权重、游戏或私人配置。

## 项目导航

| 想了解什么 | 从哪里开始 |
| --- | --- |
| 试用但不启动命令 | 上面的「快速开始」；也可直接看 [示例配置](config.example.json) |
| 运行一个自定义任务 | 下面的「自定义任务示例」和上面的「实际工作流」 |
| 理解准入、超时和清理 | 下面的「一项任务的生命周期」和 [准入协议](docs/phase2-protocol.md) |
| 核验测试覆盖范围 | 下面的「怎样读验收结果」和 [Windows 验收入口](tools/windows_acceptance/README.md) |
| 查看实现和贡献 | 下面的「维护索引」 |

### 自定义任务示例

先复制配置到 Git 已忽略的本地文件，避免把个人路径和 GPU 标识提交到仓库。

```powershell
Copy-Item .\config.example.json .\config.local.json
nvidia-smi -L
.\.venv\Scripts\python.exe run.py config.local.json
```

把示例里的任务替换成无害短命令，例如如下的 `task`（路径仅示意，请换成自己的 Python，JSON 中的反斜杠要写两次）：

```json
{
  "name": "本地短任务",
  "command": ["C:\\LMH\\.venv\\Scripts\\python.exe", "-c", "print('hello')"],
  "vram_peak_mib": 0
}
```

`vram_peak_mib: 0` 表示任务不声明 GPU 显存需求。控制器仍检查指定 NVIDIA 设备的遥测，并设置 `CUDA_VISIBLE_DEVICES=-1`。这个环境变量只对遵守它的软件有效，不是操作系统级 GPU 禁用。正值仅用于准入预算，并让控制器向子进程传递指定设备的可见性提示。不要把任意网页、脚本链接或来源不明的可执行文件当作任务。

### 一项任务的生命周期

1. **预览**：读取并校验 JSON，默认不启动任务、不探测 NVML。只有显式传入 `--execute-experimental` 才进入 Windows 实时路径。
2. **等待准入**：连续获得符合条件的新样本；每次读到同一源样本不会增加计数。物理内存与系统提交空间各要留出预留加上 Job 的内存额度；可用显存要留出预留加任务预估值。利用率达到启动阈值就不予准入。
3. **启动**：候选任务置于专用 Windows Job；Gate 在释放授权前核对期限和进程归属。启动回执丢失不等于子进程没创建，不重新执行同一个任务。
4. **运行**：独立 Worker 查询遥测，控制器不在主线程同步调用 NVML。达到停止阈值、可用资源跌破预留、必要遥测失效或超过时间预算，会触发 Job 回收。控制器没有保存应用内部状态，不会自动恢复。
5. **退出**：确认其负责的应用进程树和遥测 Worker 的清理。如果无法确认，会保留相应标记阻止下一次 live；原生 I/O 未确认结束时，控制器可能继续保留对象。不要手动清除标记或随意结束其他进程。

### 结果和排错速查

| 看到的结果 | 含义与处理 |
| --- | --- |
| `dry-run` / `command_executed: false` | 只是预览；不代表驱动、任务路径、硬件或回收已通过。 |
| `completed` / `failed` | 观察到应用退出，分别为应用退出码 0 或非 0。应用退出码 125 不是 Gate 拒绝。 |
| `not_started` | 未放行或未能启动。查看 `reason`、`last_blocker` 和可用的 `launch_status`。GPU 信息过期或无法验证时不能放行；重新安装 Python 依赖也不能代替时钟验证。 |
| `interrupted_unknown` | 授权后的启动或运行未得到完整结论，或在资源压力／超时下被中断。先核对输出与清理，不要直接重试非幂等任务。 |
| 配置时报错或出现清理标记 | 确认使用同一个虚拟环境、NVIDIA 驱动和正确 UUID；先核查本次 Job、Worker 与回收证据。不能确认时保留标记。 |

实时入口通常在 `completed` 时返回 0，其他任务结果返回 1；配置错误或清理失败可以返回 2。不要只看 shell 退出码判断进程是否曾被创建。采样间隙无法保证观察到每个瞬时尖峰；默认时间预算不是 Windows 硬实时保证。

### 怎样读验收结果

- **自动测试**：验证准入、协议、模拟负载和逻辑。GitHub Actions 跑 Ubuntu/Windows 的 Python 3.11、3.13 矩阵和独立 Windows 验收。托管 Windows 和物理机器的证据是两回事。
- **Windows 物理机**：绑定到实际候选提交。生命周期和 R1 证据不能代替遥测失效后的清理、CPU／提交内存压力、NVML 样本时效或 300 ms 突发验证。如果当前驱动无法提供可信 GPU 时钟，保持拒绝放行，不靠压测时长补齐证据。
- **性能边界**：控制 CPU 速率不等于保证瞬时 CPU 占用永不超线；提交内存峰值计数不等于成功分配量；观察 GPU 利用率不等于能限制其他进程的 GPU 或显存。没有游戏 FPS 提升、AI 吞吐提升或兼容所有 NVIDIA 驱动版本的保证。
- **版本边界**：V0.3 的游戏帧反馈、GPU 调度和推理后端协作仍然是独立研究，不是 V0.2 的功能。以 GitHub Releases 和对应 SHA 的证据为准，不把候选分支当正式发布。

### 维护索引

| 路径 | 职责 |
| --- | --- |
| `run.py`、`policy.py` | 配置、任务监督、准入与停止判定 |
| `windows_job.py`、`gate_worker.py`、`win32_gate_spawn.py` | 原生 Job、Gate 生命周期与进程归属 |
| `telemetry.py`、`telemetry_isolation.py`、`telemetry_native.py`、`telemetry_worker.py`、`telemetry_wire.py` | 采样、隔离、管道和消息协议 |
| `simulate.py`、`tests/`、`tools/windows_acceptance/` | 离线策略模拟、自动回归和 Windows 验收夹具 |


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
## 隔离管理员采集进程（实验性实时模式）

`gpu_measurement_profile: "experimental-cupti-broker-v1"` 可在保持 NVIDIA 默认计数器限制的情况下使用独立管理员采集。Supervisor、Gate、Job 和用户指定的应用始终由**普通权限**控制器启动；如果控制器自身已提权，CLI 拒绝。不要对不可信 checkout、解释器或依赖授予 UAC 权限。

- 使用独立、可信的 Python venv，预先安装已固定的官方 CUPTI 可选依赖。普通权限运行 `python run.py config.cupti.local.json --execute-experimental`；选配 broker profile 后，系统将对固定只读采集进程进行一次 UAC 确认。拒绝或无法确认时不会启动应用，不会自动再次请求提权。
- 普通控制器创建随机的一次性本机消息管道，验证 ShellExecuteEx 返回进程句柄对应的连接 PID；broker 验证管道服务器 PID、父进程创建时间、实际基础解释器路径，并在连接时明确限制客户端模拟级别（Identification），不向普通权限服务器授予管理员模拟能力。跨进程消息仅允许有界 sample/close，严格会话、代、请求编号和 deadline，禁止通过 IPC 指定应用命令。
- 特权端通过固定基础解释器和 `-I -S -B` 运行，依赖目录取普通控制器自己的可信 venv，不运行 .pth / sitecustomize；采集 Worker 本身在 broker 私有 kill-on-close Job 中。仅 broker 能读硬件计数器，不托管实际 AI Job。特权 Worker 不继承外部 CUDA/NVTX 注入与 PATH/Python 查找环境，固定验证 NVML 绑定版本（13.620.70）及实际加载模块身份，从系统目录加载 NVML/CUDA；采集 Worker 使用进程内受限 DLL 查找策略（不改全局设置）；CUPTI 模式缺失 NVML 时不得启动 nvidia-smi 等外部程序，直接 UNKNOWN。源发生权限/独占冲突、超时或数据异常，一律 UNKNOWN 并且不自动重新放行。Broker 失联、父进程退出或长期无请求时 watchdog 终止采集；正常退出代码 0 仅在嵌套 Worker Job 正向回收确认后返回。无法确认时保留清理标记。
- CUPTI profile 在完成实际 GPU 捕获后重新查询 VRAM 和主机 RAM/CPU 字段，将各自独立有效期保留下来，不把旧数据重新标记为新鲜。默认资源阈值、轮询间隔、原有 Deadline 和 Job 回收策略不变。
- 此为限定配置的实验性实时实现，不承诺对任意本地恶意程序构建了系统级安全沙箱。正式部署须信任发布内容、解释器及依赖的完整性；不改变 NVIDIA 或 Windows 全局设置。不等同于所有 GPU、驱动、所有 GPU 引擎和游戏帧时间的完整保证。


已提供独立示例 `config.cupti.example.json` 和可选依赖清单 `requirements-cupti.txt`。在普通权限的可信 venv 中可使用 `python -m pip install -r requirements.txt -r requirements-cupti.txt`（仅 Windows），将 `config.cupti.example.json` 复制为已忽略的 `config.cupti.local.json` 并替换 UUID，再执行 `python run.py config.cupti.local.json` 预览或 `python run.py config.cupti.local.json --execute-experimental` 明确运行。UAC 只授权只读 broker，不授权配置中的应用命令。

历史精确源码验收（见 [V0.2 验收记录](docs/v0.2-validation.md)）：正常权限 CLI 在默认阈值下启动已知无害占位程序（应用自身确认非管理员、exit 0、清理标记归零）；300ms 压力最终 GO 读取新鲜 91.83% 而拒绝且回收；故障注入终止本测试普通父进程后，已识别的管理员 broker PID 和两名采集后代均退出。以上是限定设备/驱动的测试，不等同于所有平台验证。


发布前最后审查增加了特权边界补强；对应变更的 Windows 原生复验状态见验收记录。只有最终发布 SHA 取得必要物理和 CI 证据才可以解除 HOLD。
