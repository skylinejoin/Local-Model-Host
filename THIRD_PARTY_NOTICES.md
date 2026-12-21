# Third-party notices / 第三方许可说明

本仓库自身发布内容适用 [MIT](LICENSE)；旧 Breeze Host、GPU Arbiter 源码及模型权重未包含，权属未确认的历史代码不在本次许可范围内。以下组件由用户独立安装或由系统提供，未随本仓库分发。

| Component | License / status | Use |
|---|---|---|
| [psutil](https://github.com/giampaolo/psutil/blob/master/LICENSE) | BSD-3-Clause | CPU telemetry |
| [Python](https://docs.python.org/3/license.html) | Python/PSF license terms | Runtime and standard library |
| [Windows Job Objects](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects) | Microsoft platform API; system terms apply | Process-group control |
| [NVIDIA nvidia-ml-py](https://pypi.org/project/nvidia-ml-py/) | BSD-3-Clause style license in NVIDIA package; confirm exact tested version | Python NVML bindings on Windows; independently installed, not bundled |
| [NVIDIA nvidia-smi](https://docs.nvidia.com/deploy/nvidia-smi/index.html) | External vendor tool; its applicable terms remain in force | GPU telemetry |

这是直接依赖及接口清单，不是完整 SBOM 或法律权属证明。实际安装版本及其传递依赖以各自随附许可证为准。将来分发二进制或模型前需重新审查。第三方商标归各权利人所有，无官方关联。
