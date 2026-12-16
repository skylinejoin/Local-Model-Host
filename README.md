# Local Model Host — v0.1.0-alpha

面向个人 Windows + NVIDIA 电脑的游戏优先 AI 资源准入原型。根据功能需求新编写，不复制旧 Breeze Host / GPU Arbiter 的实现；不包含旧源码、模型、权重、游戏或私人配置。不是完整多模型调度器。本包为实验性预发布版本，采用 MIT 许可证。

## 状态与边界

- 本版一次只运行一个有限时长的命令，不保持模型常驻，也没有 TTS、ComfyUI、LLM 适配器、自动游戏识别或帧时间反馈。
- Windows Job Object 拟限制整个受管进程组的 CPU 使用率与提交内存，设置较低优先级和关闭句柄时终止进程组。先启动仅等待令牌的可信 Python gate，确认 Job 分配成功再放行实际命令。该 Windows 路径尚未实测；失败不降级为不限额运行。仅运行自己信任的命令，不是安全沙箱。
- NVIDIA GPU 负载与可用显存由 nvidia-smi 采样；设定 UUID 明确目标设备。GPU 负载与显存均为整卡指标，并非单个 AI 的硬限额。其他 GPU / DirectML 等后端可能不遵守 CUDA_VISIBLE_DEVICES。未知采样拒绝启动或回收任务。采样间隔、驱动报告延迟、游戏突发负载可能导致卡顿或 OOM，无法保证游戏无损运行。GPU 预算是人工填入的峰值估计，而非实际限制。
- RAM 余量和调用进程可用提交内存均检查；Job 提交内存不是物理 RAM 硬上限，不能控制驱动、外部服务或系统分配。仅控制本程序创建的进程组，不操作游戏或其他现有进程。
- 暂不支持 Linux 真机限额、AMD/Intel GPU、跨会话全局调度或多个控制器同时运行。Windows 同一会话用命名 mutex 防止并行控制器；其他会话和不受管理的软件不受控制。
- 压力超过停止阈值时直接关闭受管 Job，任务结果不确定，不自动重试。可能丢失 AI 任务未保存结果；没有优雅卸载、检查点或资源释放后的再次准入。

## 可立即运行的无风险检查

Python 3.10+。Linux/Windows 均可运行模拟测试与配置预览，不需要 GPU 或 psutil：

```sh
python -m unittest discover -s tests -v
python run.py config.example.json
python simulate.py
```

配置预览不执行命令。`TEST_REPORT.txt` 是本轮 Linux Python 3.13.5 的测试输出，22 项中包括 20 项策略/模拟控制器测试及 2 项真实轻量 gate 子进程测试。不是 Windows Job 或 GPU 测试。

## 以后 Windows 台架验证（暂勿在游戏中测试）

先安装依赖 `python -m pip install -r requirements.txt`，用 `nvidia-smi -L` 找到 GPU UUID，将示例配置复制为 `config.local.json` 并填入真实 UUID。确保在项目根目录运行，且不存在其他调度器。默认命令是 5 秒纯 CPU 合成负载。只有手动加 `--execute-experimental` 才尝试执行；在 Linux 拒绝运行。首次请在没有运行游戏和重要应用时验证，之后检查实际 CPU cap、提交内存失败行为、后代进程清理，再逐步引入真实模型。不要把命令替换为游戏进程或重要工作负载。

```sh
python run.py config.local.json --execute-experimental
```

默认值是保守示例，不是实测最佳参数：CPU cap 15%（整机逻辑 CPU 容量比例）、Job commit cap 2048 MiB、系统 RAM/commit 余量各 4096 MiB、GPU 余量 3072 MiB、GPU 启动/停止阈值 45%/85%、CPU 启动/停止阈值 60%/85%。启动前需要连续 3 次满足条件并再次采样；最多等待 60 秒，运行最长 300 秒。启动预检将 Job 提交内存 cap 加入 RAM/commit 预留，GPU 预检将任务峰值加入 VRAM 预留；运行中则检查剩余预留。高负载可能导致始终拒绝或停止 AI（包括 AI 自身造成的高负载），这是保守策略而非对性能的保证。采样约每秒一次，查询 GPU 最多另耗 1 秒。

## 下一阶段

1. Windows 台架测试 Job 限额、异常及后代清理，验证 nvidia-smi 实际指标；用可丢弃的合成负载。
2. 接入帧时间反馈（例如 PresentMon），用固定游戏场景记录 baseline / AI 并行下的平均 FPS、1% low、P99 帧时间、峰值 RAM/VRAM 和 AI 吞吐；从 CPU-only / 小 TTS 开始。无法满足目标时拒绝并行。
3. 模型适配器：协作式小批次、主动卸载、释放确认、必要时回收进程；添加多模型队列与预算，避免盲目重放请求。接入前单独核查依赖和模型许可。

参考 API：Microsoft Job Objects / CPU rate / extended limits；NVIDIA nvidia-smi。本项目仅作为实验性源码发布，不建议作为生产工具使用。

## Release roadmap / 迭代路线

- v0.1.0-alpha: single-job admission, simulated resource pressure, experimental Windows enforcement.
- v0.2 (planned): Windows bench verification and multi-model lifecycle.
- v0.3 (planned): frame-time telemetry and cooperative workload reduction.
- Later: real game benchmarks and adaptive admission. No guaranteed FPS or GPU isolation.

## License

[MIT](LICENSE). Project concept and requirements by skylinejoin. See [LICENSE-NOTES.md](LICENSE-NOTES.md) for provenance and third-party boundaries.

## 技术原理 / How it works

```mermaid
flowchart TD
 A[采集 CPU RAM GPU VRAM] --> B{资源余量充足且连续稳定?}
 B -->|否| A
 B -->|是| C[建立受管 Job 并再次采样]
 C --> D{允许启动?}
 D -->|否| E[拒绝执行]
 D -->|是| F[放行受管任务]
 F --> G{超时或资源压力?}
 G -->|否| H[继续监测直至结束]
 H --> G
 G -->|是| I[回收受管进程组]
```

核心策略位于 `policy.py`：启动前以预留量加任务预算作为门槛；运行中以剩余预留量作为压力门槛。启动和停止的 CPU/GPU 阈值不同，以减少边界波动造成的反复切换。 `run.py` 负责一次性任务生命周期和失败关闭，`telemetry.py` 获取系统及整卡数据，`windows_job.py` 尝试通过 Windows Job Object 施加 CPU 和提交内存限制。以上是现有实现，不是经过游戏实测的闭环控制系统。未来帧时间反馈与模型协作式让位尚未实现。

## 许可与免责声明 / License and disclaimer

- [第三方许可 / Third-party notices](THIRD_PARTY_NOTICES.md)
- [免责声明 / Disclaimer](DISCLAIMER.md)
- [项目许可证 / License](LICENSE)

本项目为实验性资源准入工具，Windows 限额、GPU 真实行为和游戏性能尚未实机验证。不能保证帧率、显存隔离或避免 OOM。运行前应保存工作，先使用可丢弃的合成负载，确认配置和受管命令；不要将游戏或重要进程作为待管理任务。资源不足时可能终止受管任务并丢失未保存结果。仅在有权管理的设备和软件上使用。
