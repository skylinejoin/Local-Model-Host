# Local-Model-Host V0.2 Windows 验收

只运行内置的短生命周期 Python 夹具，不需要管理员权限，不运行模型、不采集 GPU 压力，也不修改资源阈值、Job 限制或生产协议。建议在空闲的 Windows 10 / 11 或 Windows Server 环境运行；CI 是 Windows 虚拟机，不代表你的物理电脑。不支持 Wine 代替原生 Windows 验收。

## 在独立检出中运行

在仓库根目录，用 PowerShell 和同一套 Python（推荐 64 位 Python 3.13）：

```powershell
git clone --branch test/v0.2-windows-acceptance --single-branch https://github.com/skylinejoin/Local-Model-Host.git Local-Model-Host-acceptance
Set-Location Local-Model-Host-acceptance
python -m pip install -r requirements.txt flake8
python -m unittest discover -s tests -v
python run.py config.example.json
python -m flake8 tools/windows_acceptance --select=E9,F63,F7,F82
python tools/windows_acceptance/acceptance.py --output acceptance-results
```

最后一步不接受自定义应用参数。每次建立独立的 `lmh-win-*` 目录，报告为
`results.json`，相邻 JSON 文件是原始证据；报告里有 Git HEAD、系统、Python、
测试结果、时间线、PID、Job 成员及错误堆栈。报告还记录验收脚本 SHA-256，以便核对提交前运行所用的代码。退出码：`0` 全部通过；
`1` 失败（停止后续测试）；`2` 非原生 Windows，`NOT_RUN`。未完成或没有
`results.json` 均不能记作通过。在需要保留证据的磁盘上运行，避免选择真实
LocalModelHost 状态目录。可重复传入 `--case` 定向复测，报告标记为 `targeted`。正式验收运行全部五项，报告标记为 `full`。提交验收时使用 [报告模板](REPORT_TEMPLATE.md)。

| 检查 | 通过条件 | 常见诊断 |
| --- | --- | --- |
| Deadline | 到期前创建一次；正好到期和 Gate 跨期限均拒绝；延迟写入不发送；旧帧拒绝；重复完整帧只创建一次 | 分别核对 `authorized_ns`、`go_send_begin_ns`、`go_sent_ns`、`gate_received_ns`、`spawn_call_ns`、`spawn_return_ns` 和 `deadline_ns` |
| ACK Loss | 真实子进程启动后关闭 gate 解释器的 ACK 写端；Supervisor 返回 `START_UNKNOWN` 并只执行一次 start；Job 进程树全部退出 | 将 Spawn PID 关联到应用启动器，将应用启动事件关联到解释器。若启动器仍持有写端，观察到的是 ACK 等待超时 |
| Exit 125 | 生产 Gate 逻辑发出 `CREATED`，应用明确返回 `125`，Supervisor 返回 `failed` 和应用退出码 | 比较 ACK 启动器 PID、实际解释器的启动与退出事件以及 `supervisor_result` |
| Job Tree | 父进程正常退出后，子进程的启动器与解释器仍存活且属于目标 Job；清理后活动数为 0，原始进程句柄全部 signaled，Job 句柄失效 | 查 `members_during_execution`、`accounting_after_parent_exit`、`accounting_before_handle_close`、`original_descendants_reverified_in_job`、`owned_process_exit` |
| Cleanup Marker | 成功时 CLI 创建再清除标记；两次注入确认失败后保留，当前和全新进程都拒绝；确认测试 Job 回收并手动清除**测试**标记后再次正常运行 | 查 `marker_after_cli`、重启探针 PID/返回结果及 `cleanup_fault`；故障后测试专用救援不替 CLI 清除标记 |

### 证据边界与安全

- Deadline 和 ACK Fault 使用测试版入口，仍执行原版 `run_gate`、真实 Win32 Job、
  真实 Python Spawn 和 IPC。只有 (D) 恰好相等的用例注入 Gate 时钟值，不靠线程恰好
  唤醒在某一纳秒；延迟场景用实际单调时钟。早期拒绝可使 GO complete/receive 为
  `null`，这是预期，而不是推测一个时间。
- 用 Toolhelp 取 PPID，通过原始进程句柄独立查询 EXE 路径、创建时间和
  `IsProcessInJob`。在夹具退出前核对全部角色和 `ActiveProcesses`，随后用同一批句柄执行
  `WaitForSingleObject`。`TotalProcesses` 是生命周期累计值，单独与独立观察到的唯一进程身份比对。
  `TerminateJobObject` 成功不等于通过。只清理本轮专属 Job，不对观察到的 PID 调用杀进程命令。
  如果生产清理失败，保留错误并尝试受限重试；所有夹具也有自身有限生命周期。
- 除 Job/IPC 相关底层 API 外，CPU/RAM/GPU 读数使用固定夹具。Cleanup Marker 用临时
  `LOCALAPPDATA` 和独立互斥锁名称，不观察或修改真实标记；注入的是“未能确认回收”，
  不是模拟真实系统资源耗尽。测试不能证明普通 Windows 启动具备硬实时保证。
- 如果 Job 分配/CPU cap 返回 Access Denied，保留 Win32 错误并尝试非嵌套 Job 的独立
  Windows 会话；不要修改 Job 限制来让测试通过。没有归零、身份、退出或句柄证据时均判失败。
- GitHub Actions 中本分支推送自动运行独立工作流。可以在已有运行页面用 **Re-run all jobs**
  手动重跑同一提交。分支独有工作流不保证可用默认分支的 **Run workflow** 按钮；请勿为此改 main。
- Win32 API：[Job 成员查询](https://learn.microsoft.com/en-us/windows/win32/api/jobapi2/nf-jobapi2-queryinformationjobobject)、
  [进程归属](https://learn.microsoft.com/en-us/windows/win32/api/jobapi/nf-jobapi-isprocessinjob)、
  [原始进程创建时间](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-getprocesstimes)。
