# UnifiedQuantum v0.1.0 多平台与本地含噪预演速查

`uniqc-real-chip` 的原生门表与并行 `chip_checkup` 脚本优先针对**本源悟空（OriginQ）**深度优化；跨平台执行或上机前预演时，遵循 UnifiedQuantum `v0.1.0` 统一口径。

## 1. v0.1.0 重要 API 变更（勿踩旧版写法）

- **已移除平台/旧类**：
  - `quafu`（`QuafuBackend` / `quafu_adapter` / `quafu:<chip>`）已整体移除，BAQIS 芯片请统一改用 `quark:<chip>`（`[quark]` 现已随 `[all]` 安装，Python ≥ 3.12）。
  - `IBMAdapter` 已移除，改用 `QiskitAdapter`（`from uniqc.backend_adapter.task.adapters.qiskit_adapter import QiskitAdapter`）。
  - `uniqc.simulator.get_backend()` 已移除，改用 `get_simulator()` / `create_simulator()`（顶层云后端工厂 `uniqc.get_backend()` 不受影响）。
  - 按平台原生 task ID 隐式反查 `uqt_*` 已移除；查询统一使用 `submit_task` 返回的 `uqt_*` ID（或走显式 `backend=` 直连通道）。
  - 12 个算法线路构造函数（`qft_circuit`、`ghz_state`、`grover_oracle`、`grover_diffusion` 等）改为纯 fragment 返回，不再支持首参就地突变，且 `grover_diffusion` 已删除 `ancilla` 参数。
- **新特性**：
  - `uniqc-cppsimulator` 已拆为独立 wheel，`unified-quantum` 为纯 Python 包。
  - `Quark` / `TianYan` / `LogicalQubit` 均已实现 `get_chip_characterization()`，可用 `uniqc backend chip-display <provider>/<chip>` 查看缓存并参与 `dry_run` 预检。
  - `~/.uniqc/config.yaml` 带 `config_version: 1`；支持 `uniqc sync upload`。
  - `uniqc.backend_adapter.region_selector.RegionSelector` 提供基于厂商标定表的通用 1D/2D 选区（但**本源真机仍强烈建议先跑 `screen_build.py` + `select_region.py`，以实测健康度替代过时厂商表**）。

## 2. 上真机前先做本地含噪预演（零机时）

| 后端标识 | 含义 | 典型用途 |
| --- | --- | --- |
| `dummy:local:simulator` | 无约束无噪声模拟器 | 逻辑正确性与理想目标值核对 |
| `dummy:local:virtual-grid-RxC` | 带二维网格拓扑的无噪声模拟器 | 检验编译路由开销 |
| `dummy:originq:WK_C180_3` | 按真实芯片拓扑编译 + 复现缓存标定噪声 | 上悟空真机前估算衰减与信噪比 |
| `dummy:virtual:<name>` | 读取 `~/.uniqc/backend/virtual/<name>.yaml` 自定义拓扑/退极化/T1T2/读出误差 | 扫描目标保真度门槛（如 `F_2q = 0.995 ~ 0.999`） |

## 3. 天衍（Tianyan）等其他真机平台差异

- **后端命名**：`tianyan:tianyan176`、`tianyan:tianyan176-2`、`tianyan:tianyan-287`、`tianyan:tianyan-294`、`tianyan:tianyan504`（凭证键 `tianyan.login_key`）。
- **提交特点**：天衍底层使用 QCIS 指令集与 `cqlib`，历史实测单线路独立返回平台任务 ID 列表（不同于本源 `native_batch` 整批单 ID）；提交与收数建议直接走 `uniqc` 的 `submit_task` / `submit_batch` + `uqt_*` 管理（务必保存 `uqt_*` ID，切勿丢弃），并在线路中同样嵌入非对称 marker 核验比特序。
- **Quark / IBM / LogicalQubit**：分别配置 `quark.QUARK_API_KEY`、`ibm.token`（及必要代理）、`logicalqubit.api_key`；提交前统一先跑 `uniqc backend update --platform <provider>` 与 `dry_run_task`。
