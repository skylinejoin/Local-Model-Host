# Local-Model-Host V0.2 Windows 验收记录

- 验收日期（UTC）：
- 分支 / HEAD：
- Windows 版本 / build / 架构：
- Python 版本：
- 环境：Windows 物理电脑 / Windows 虚拟机 / GitHub-hosted runner（择一）
- 运行链接或证据目录（含 results.json）：
- 原有回归：执行 __ / 通过 __ / 跳过 __（注明原因）
- dry-run：退出码 __；command_executed = __
- 静态检查：通过 / 失败 / 未运行

| 项目 | 结果：PASS / FAIL / NOT_RUN | 证据和说明 |
| --- | --- | --- |
| Deadline Safety | | D、发送及收帧记录；精确 D 时钟注入；拒绝、重放、重复帧 |
| ACK Loss | | 成功创建 PID、ACK 丢失、START_UNKNOWN、启动次数、Job 清理 |
| Exit 125 | | CREATED、真实退出码、Supervisor 状态 |
| Job Tree | | Gate/父/子 PID、原始句柄、成员、ActiveProcesses、句柄释放 |
| Cleanup Marker | | 临时位置、失败保留、新进程拒绝、回收后复跑 |

- 失败诊断、残留 PID 或回收不确定性：
- 结论（仅启动 / 清理；五项齐全才能通过）：
- 未覆盖：实际 GPU / NVML 时效性、300 ms 真实压力、用户物理电脑（若只跑 CI）。
