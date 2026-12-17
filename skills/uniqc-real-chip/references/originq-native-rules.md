# 本源悟空（OriginQ）原生门表、位序与提交避坑手册

汇总 2026-12 在 `WK_C180` / `WK_C180_2` / `WK_C180_3` 多轮百万级 shots 真机实测中验证过的硬约束。

## 1. 绕过 `import uniqc` 110 秒冷启动

- 直接执行 `import uniqc` 会触发全量算法/工作流/可选依赖加载，在开发环境下实测冷启动约 **111 秒**。
- `scripts/light_loader.py` 通过为父包（`uniqc`、`uniqc.backend_adapter`、`uniqc.backend_adapter.task`、`uniqc.backend_adapter.task.adapters`）注入轻量 `ModuleSpec` 桩模块，仅加载 `originq_adapter.py`，可将 `OriginQAdapter()` 初始化压到 **~0.02 秒**。
- 可通过环境变量 `UNIQC_REPO`（或 `U`）指定 `UnifiedQuantum` 源码目录，默认自动探测 `~/projects/uniqc-dev/UnifiedQuantum` 与 `sys.path`。

## 2. 原生门集与虚拟 `RZ` 折叠

- 悟空超导硬件原生门为 `RPhi(theta, phi)`（通常固定 `theta = pi/2`，`X` 门用两次 `RPhi(pi/2, 0)`）与 `CZ`。
- **虚拟 Z 帧推进**：`CZ` 与 `RZ` 对易，所有 `RZ(alpha)` 无需下发物理脉冲，累计进该比特的帧相位 `phase[q] += alpha`，遇到下一个 `RPhi(pi/2, phi)` 时改写轴角为 `phi - phase[q]`（归一到 `(-pi, pi]`）；末端测 `Z` 前的剩余 `RZ` 对测量概率无影响，直接丢弃。见 `light_loader.fold_virtual_rz()`。
- **官方 OriginIR vs OriginIR-ext**：`Circuit.originir` 在 UniQC 中默认产出超集 `OriginIR-ext`（含 `ISWAP`/`ZZ`/`DEF` 等扩展语法），**不可直接发给 OriginQ 真机**；发真机必须只使用标准 `QINIT` / `CREG` / `RPhi` / `CZ` / `RZ` / `MEASURE`（或调用 `Circuit.to_originir_official()`）。

## 3. 必须关闭的全部云端自动处理项

通过 `OriginQAdapter.submit_batch(ir_list, ...)` 直发物理位门表时，**必须显式锁定以下参数**：

```python
opts = dict(
    backend_name=chip,       # 如 "WK_C180_3"
    shots=shots,             # 建议 1024–4096，上限 8192
    native_batch=True,       # 原生批提交，单批 <= min(200, adapter.max_native_batch_size)
    auto_mapping=False,      # 禁止云端重映射物理比特
    circuit_optimize=False,  # 禁止云端合并/化简门（探针与对称对照必关）
    measurement_amend=False, # 禁止云端黑盒读出修正（用同批标尺透明记录）
)
```

> 若改走高阶 `submit_batch(irs, backend="originq:WK_C180_3", ...)`，对应参数为 `local_compile=0, cloud_compile=0, auto_mapping=False, measurement_amend=False`。

## 4. 比特序（Endianness）与非对称 Marker 验算

- **UniQC / OriginQ 统一约定**：计数位串最右侧字符为 `c[0]`（LSB），例如 `MEASURE q[p0], c[0]; MEASURE q[p1], c[1]` 下，仅把 `q[p0]` 翻到 `|1>` 对应主输出串 `"01"`（十六进制 `"0x1"`）。
- 解码固定宽度 `n` 的计数串为矩阵 `bits[:, i] = c[i]` 时，必须先左补零至长度 `n` 再逆序切片（`[:, ::-1]`），切忌按物理编号大小排序。
- **硬习惯**：每个真机实验批都插入至少一条非回文 X 标记线路（`make_marker_circuit(phys)`），收数后断言正向平均绝对误差远小于反序误差；若不成立立即中止分析。

## 5. 批大小、拒单与幂等防重锁

- **批大小上限**：`OriginQAdapter.max_native_batch_size = 200`；串行 `chip_checkup` 历史实测 110 条单批偶发后台失败但前端卡“计算中”，若跑非原生或慢队列任务可拆成 20–40 条/批。
- **常见机台状态**：
  - `WK_C180`：拓扑接口可查（~147 连通位），但维护或额度受限时提交可能抛 `resource is null`；捕获后落 `submission_error.json`，**切勿循环重试**。
  - `WK_C180_2`：可用连通位较少（实测 17 位），仅适合小规模测试。
  - `WK_C180_3`：主力 126 连通位 / 135 活跃边机台；注意个别物理位（如历史多次出现的 `q96`、`q94`）随邻域激活与时间存在明显漂移，必须依赖当日粗筛与同批标尺。
- **三文件幂等锁**：
  1. `approval.json`：记录 `sha256(job.json)` 与合法边集，防止修改线路后误用旧批准；
  2. `attempt`：以独占模式 `'x'` + `fsync` 在网络调用**之前**落盘，崩溃重启也绝不重发；
  3. `id.json` + `finish`：收到云端 ID 后落 `id.json`，三层计数校验全部通过后才写 `finish`。

## 6. 三层计数留档与交叉核对

OriginQ 云端结果偶发格式差异（`0x` 十六进制、`probCount` 原始 JSON 字符串 vs SDK 字典）。`retrieve_verify.py` 强制存档并三向核对：
1. `probCount.json.gz`（云端原始 `origin_data()['obj']['probCount']`）；
2. `raw.json.gz`（`pyqpanda3` `get_counts_list()`）；
3. `counts.json.gz`（统一补零至 `len(phys)` 位的二进制计数）；
4. 可选 `--cross-check-uniqc` 再经 `OriginQAdapter.restore_batch_context(id, n, shots)` + `query(id)` 复核一致。
