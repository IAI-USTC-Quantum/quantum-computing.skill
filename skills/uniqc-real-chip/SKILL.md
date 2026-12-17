---
name: uniqc-real-chip
description: "通过 UnifiedQuantum (UniQC v0.1.0+) 在真实量子芯片（主力本源悟空 WK_C180 系列，兼顾天衍/夸父/Quark/IBM 及本地 dummy 含噪预演）上开展端到端真机实验：秒级轻量加载 OriginQAdapter、只读拉取实时可用拓扑、运行修复位序后的压缩并行芯片选区粗测（chip_checkup，~48 条覆盖全片 + 可选抗串扰 apart 对照）、避红档优选 1D 链 / 2D 紧凑团簇 / 树形子图、原生 RPhi+CZ 锁物理位发射前硬门禁（dry-run + approval 哈希锁 + 防重复烧机时）、断网免疫取回与三层计数核对、标尺诊断及脱敏留档。凡用户提到 UniQC 上真机、悟空真机实验、芯片选区粗测/体检、并行 chip_checkup、原生门表提交、拉回核验原始计数时使用。"
---

# UniQC 真机实验与芯片选区粗测工作流

> **核心原则**：**结构问平台、健康自己测、物理位自己锁、原数三层核、没批不发射。**
> 厂商公布的标定表经常过时失真；默认自动编译与自动映射会悄悄合并门、改物理落位、扭曲读出分布。本技能固化一套在悟空 3 号机（`WK_C180_3`）等真实超导芯片上多轮实测验证过的端到端闭环。

## 一、铁律与安全红线（每次行动前必核）

1. **绝不未经批准发射真机任务**：所有脚本默认 **dry-run（零机时）**。真正调用云端提交前，必须先向用户汇报：**目标芯片、批次数、线路数、每条 shots、总 shots、最大宽度与最大 CZ 数**，获得明确同意后才写 `approval.json` 并加 `--execute`。
2. **绝不自动重交已尝试批次**：目录一旦存在 `attempt` 或 `id.json`，严禁删锁重交；云端排队或中断时只能只读轮询（`retrieve_verify.py`）。
3. **绝不打印、记录或外泄密钥与私有回执**：严禁输出 `~/.uniqc/config.yaml` 中的 token/key；含云端任务 ID（`id.json`）、原始日志和完整回执的目录**仅留本机**，发布到 Pursuit / 论文 / 仓库前必须脱敏。
4. **先本地预演、从小到大**：先用 `dummy:<provider>:<chip>` 本地含噪模拟或小宽度（如 4–6 位）跑通，再扩宽；若小宽度未检出信号，先诊断（标尺 / 选区 / 漂移），不要盲目冲大宽度。
5. **规避 `import uniqc` 111 秒冷启动**：直接 `import uniqc` 会拉起全量 workflow 依赖（实测耗时 ~110s）。真机脚本一律经 [scripts/light_loader.py](scripts/light_loader.py) 按需直载 `OriginQAdapter`（耗时 ~0.02s）。

---

## 二、环境定位（先确认 Python 与凭证）

- **UniQC Python 环境**：优先使用已安装 `uniqc` 与 `pyqpanda3` 的虚拟环境（例如 `~/projects/uniqc-dev/UnifiedQuantum/.venv/bin/python`，或设环境变量 `UPY` / `UNIQC_REPO`）。
- **凭证位置**：`~/.uniqc/config.yaml`（由 `uniqc config init` / `uniqc config set <provider>.token <TOKEN>` 维护）。检查连通性时只做**只读拓扑查询**，绝不打印配置文件原文。

---

## 三、标准六步真机闭环（全部自带可运行脚本）

脚本位于本技能 `scripts/` 目录；所有命令均默认安全，仅第 2/4 步显式加 `--execute` 才真正向云端发单。

### 第 1 步：只读拉取实时可用拓扑（绝不信过期缓存）

```bash
"$UPY" scripts/snapshot_chip.py WK_C180_3 WK_C180 --out-dir screen
```
- 生成 `screen/<chip>/live.json`（含当下 `available` 比特、连通 `nodes`、活跃 `edges` 及厂商参考值）。
- 若某台机器可用连通位不足（如 `WK_C180_2` 仅十余位）或提交返回 `resource is null`（常见于维护态 `WK_C180`），记录原样状态并切至可用机台。

### 第 2 步：压缩并行芯片选区粗测（`chip_checkup` 并行修复版）

原版串行 `chip_checkup` 测全片需 ~1,279 条线路；本工具已内置**双比特位序修复**（`cbit0=1, cbit1=0`，解决 `01/10` 反转 bug）并按 40 位/批并行打包，全片（如 `WK_C180_3` 126 位 + 135 边）仅需 **~48 条线路**，同时自带发射前无噪全覆盖自检与非对称位序 marker：

```bash
# 构建并行粗筛包（含无噪声全覆盖 + 状态矢 + 模拟打分 100% 绿灯自检）
"$UPY" scripts/screen_build.py --live screen/WK_C180_3/live.json --out-dir screen/WK_C180_3 --mode parallel --shots 2000

# 如需排除相邻串扰（支持区距离 >= 3 的 DSatur 着色对照），改用 --mode apart
# 若只想快速复检局部子区，可传 --qubits 96,97,106,107,...

# 发射前 dry-run 核对费用与 OriginQAdapter.dry_run
"$UPY" scripts/submit_guarded.py screen/WK_C180_3 --live screen/WK_C180_3/live.json --kind screen

# ★ 仅在用户明确批准总 shots 后执行：
"$UPY" scripts/submit_guarded.py screen/WK_C180_3 --live screen/WK_C180_3/live.json --kind screen --execute
```

取回并打分出健康图：
```bash
"$UPY" scripts/retrieve_verify.py screen/WK_C180_3 --rounds 40 --poll-seconds 25 --cross-check-uniqc
"$UPY" scripts/screen_grade.py screen/WK_C180_3 --compare path/to/prior_details.json
```
- 产出 `order.json`（验证 LSB `c[0]` 位序正确）、`scores.csv`、`details.json`、`summary.json`、`health.png`（绿✅/黄🟡/红❌拓扑图）及跨次漂移对比。
- 协议细节与三档阈值见 [references/chip-checkup-spec.md](references/chip-checkup-spec.md)。

### 第 3 步：按算法拓扑优选高质量物理区

根据线路相互作用图选择 **1D 链**、**2D 紧凑团簇**（适配重六边形晶格 2D 映射）或 **低直径树**（适配 Y-tree / 双分支编码），按「最少红档 ❌ → 最低加权衰减风险（当日 80% + 历史 20%）→ 最高紧凑度/最多绿档 ✅」自动优选：

```bash
# 1D 链（支持一次输出多档宽度）
"$UPY" scripts/select_region.py --live screen/WK_C180_3/live.json --details screen/WK_C180_3/details.json \
  --topology chain --sizes 4,6,8,10,16 --out protocol/paths_chain.json

# 2D 紧凑团簇（尽量闭合 6-cycle、压低图直径）
"$UPY" scripts/select_region.py --live screen/WK_C180_3/live.json --details screen/WK_C180_3/details.json \
  --topology cluster2d --sizes 6,12,20,50 --out protocol/paths_2d.json

# 低直径树 / 分支拓扑
"$UPY" scripts/select_region.py --live screen/WK_C180_3/live.json --details screen/WK_C180_3/details.json \
  --topology tree --max-degree 3 --sizes 6,12,20 --out protocol/paths_tree.json
```

### 第 4 步：原生门表组装、标尺嵌入与发射门禁

组装实验批次 `jobs/<label>/job.json` 时必须遵守 [references/originq-native-rules.md](references/originq-native-rules.md)：
- 使用 `light_loader.fold_virtual_rz` 把所有虚拟 `RZ` 折叠进后续 `RPhi(pi/2, phi)` 轴角，末端测 `Z` 前丢弃多余 `RZ`；仅保留物理 `RPhi` 与 `CZ`。
- **同批必含标尺线路**：全 0（读出基线）、全 1（读出上限）及 `make_marker_circuit(phys)` 非对称位序标尺；尽量批内随机打乱顺序并配互补输入或 Z-frame 随机化。
- 单批线路数严格 ≤ 200（`OriginQAdapter.max_native_batch_size`），`shots` 建议 `1024–4096`（上限 `8192`）。
- 发射门禁：
```bash
# 1) 离线/适配器 dry-run（若未写 approval.json，会提示先审阅成本）
"$UPY" scripts/submit_guarded.py jobs/<label> --live screen/WK_C180_3/live.json --kind experiment --approve
"$UPY" scripts/submit_guarded.py jobs/<label> --live screen/WK_C180_3/live.json --kind experiment

# 2) ★ 经用户明确同意后再加 --execute：
"$UPY" scripts/submit_guarded.py jobs/<label> --live screen/WK_C180_3/live.json --kind experiment --execute
```

### 第 5 步：断网免疫取回与三层计数核对

```bash
"$UPY" scripts/retrieve_verify.py jobs/<label> --rounds 60 --poll-seconds 25 --cross-check-uniqc
```
- 依次原子落盘 `cloud.json`、`events.jsonl`、`probCount.json.gz`（云端原始十六进制）、`raw.json.gz`（SDK 解码）、`counts.json.gz`（等宽补零 LSB 二进制）；强制断言三者逐条全等且 shots 精确匹配后才写 `finish`（内含各文件 SHA-256）。
- `--cross-check-uniqc` 额外通过 `OriginQAdapter.restore_batch_context` + `query()` 做独立二次比对。

### 第 6 步：标尺诚实诊断、归档与脱敏交付

- **读出标尺门禁**：计算每位局部增益 $g_i = P(1 \mid \text{全}1) - P(1 \mid \text{全}0)$。当任一位 $g_i < 0.5$（误差放大 > 2×）或极端低于 $0.15$ 时，**停止病态反演校正**，明示弱位并只报告未校正原始读数与 95% 采样区间。
- **标定不越界**：粗筛 `chip_checkup` 评分仅用于选区，不等价于标准 RB 保真度；采样置信区间不覆盖设备漂移和系统误差。
- **目录与脱敏**：原始实验按 `experiments/uniqc/YYYYMMDD_HHMM_<topic>/` 存本机并生成 `SHA256SUMS`；外发或发布 Pursuit 站点前移除 `id.json`、`attempt`、`events.jsonl`、`cloud.json` 中的云端作业号。

---

## 四、其他平台与本地含噪预演速查

当需要切换至**天衍（Tianyan）**、**Quark**、**IBM** 或本地含噪虚拟芯片 **`dummy:<provider>:<chip>`** / **`dummy:virtual:<name>`**（UnifiedQuantum v0.1.0，注意 `quafu` / `IBMAdapter` 已移除）时，查阅 [references/multi-backend-notes.md](references/multi-backend-notes.md)。

## 五、离线回归自检

修改脚本或在新环境启用前，运行零机时全套离线测试（覆盖 2Q 位序回归、虚拟 `RZ` 折叠、并行/`apart` 粗筛构建、打分画图、1D/2D/树选区、以及发射防重锁）：
```bash
"$UPY" scripts/test_suite.py
```
