# Local Model Host V0.2

面向 Windows + NVIDIA 电脑的单任务资源准入工具。它先检查资源，再尝试启动一条你明确指定、可信且可丢弃的命令；压力过高、遥测失效或运行超时，会尝试回收它创建的进程树。它不接管游戏进程，不是模型服务器，也不是安全沙箱。

**状态：待验收候选，尚未正式发布。** 此仓库的历史 Windows 记录不等于当前提交通过实机验收。第一次请用配置预演，不要带真实工作负载。

## 功能与限制

| 能力 | 当前行为 |
| --- | --- |
| CPU 与提交内存 | Windows Job Object 限制受管进程树的 CPU 速率和提交内存。提交内存不是 RSS，也不是整机物理 RAM 硬限额。 |
| NVIDIA GPU 与显存 | 按 GPU UUID 观察整卡利用率和可用显存。仅可信、去重且未过期的样本才参与准入；它不限制某个进程的 GPU 算力、显存或内存带宽。 |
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
4. 只有在同一设备、驱动及 API 的样本时间戳、时钟关联和身份都拿到原生证据后，才给本机配置启用相应时钟 profile（当前实验值 `verified-unix-us`）。普通 `nvidia-smi` 数值只是诊断，换 UUID 不会让未知样本变成可信。**即使任务纯 CPU，当前 live 也要求可信 GPU 遥测。**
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
