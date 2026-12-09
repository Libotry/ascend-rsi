<p align="center">
  <img src="assets/brand/profiler-logo.png" alt="mindie-profiler logo" width="128" height="128">
</p>

<h1 align="center">MindIE Agent Profiler (<code>mindie-profiler</code>)</h1>

<p align="center">
  <strong>给 AI 编程助手装上“昇腾 NPU 性能显微镜”——不用把几 GB 的 Trace 传回本地塞爆上下文，直接在远端原地只读解析 <code>msprof</code> / <code>torch_npu.profiler</code> 产物，秒级输出纳秒级热点、Host-Device 下发瓶颈、显存归因与跨运行 A/B 对比</strong>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Release-v0.5.18-blue" alt="Release v0.5.18">
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/Interface-CLI%20%7C%20Python%20API%20%7C%20C7%20JSON-00ADD8" alt="CLI | Python API | C7 JSON">
  <img src="https://img.shields.io/badge/Target-Ascend%20NPU%20(A2%20%2F%20A3%20%2F%20A5)-FF6B00" alt="Ascend NPU">
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-MIT-green.svg" alt="License: MIT"></a>
</p>

<p align="center">
  <strong>中文</strong> · <a href="./README.en.md">English</a> · <a href="#为什么需要-profiler">为什么需要</a> · <a href="#快速开始">快速开始</a> · <a href="#核心能力与子命令一览">核心能力与子命令</a> · <a href="#真实使用场景">使用场景</a> · <a href="#文档导航">文档导航</a> · <a href="https://github.com/mindie-agent/mindie-agent">MindIE Agent 主仓库</a>
</p>

---

## 为什么需要 `profiler`？

在昇腾（Ascend）NPU 上做大模型推理（如 `vLLM-Ascend`、`MindIE` 多机 `DP × TP × EP`）或算子性能调优时，直接让通用 AI 编程助手（Claude Code、Codex、Kimi Code、Cursor）裸读原始 Profiling 产物，几乎一定会踩中五个大坑：

1. **产物动辄几个 GB，拉回本地直接撑爆上下文或内存**：单 Rank 导出的 `trace_view.json` 或 `ascend_pytorch_profiler_*.db` 常常超过 1 GB，直接下载或 `json.load()` 极易触发 OOM 与超时。
2. **昇腾 SQLite 表结构碎片化且随 CANN 版本变化**：字符串字典拆在 `STRING_IDS`，设备计算在 `TASK` / `COMPUTE_TASK_INFO`，HCCL 通信在 `COMMUNICATION_OP`，Host 调用栈分散在 `PYTORCH_API` / `CANN_API` / `CONNECTION_IDS`。Agent 临时手写 SQL 极易漏表、连错键或被 `blockDim` / `blockNum` 列名差异绊倒。
3. **多流并发与通算融合导致“简单相加超过 100%”**：NPU 多流并发以及 `MoeDistributeDispatch` / `MoeDistributeCombine` 通算融合下，如果把每个 Kernel 的耗时简单相加（`activity_sum`），算出来的总耗时甚至会超过真实墙钟时间；窗口边界截断的“半个算子”混入统计还会人为拉低 P50/P90。
4. **`ACLGraph` 图重放与异步下发归因断链**：设备空闲（`device_uncovered_ms`）不等于“Python 下发慢”，也可能是跨卡通信等待；而在 `ACLGraph` 图重放下 `globalTaskId` 会重复出现，盲目 1:1 关联会绑错调用栈与 PMU 计数器。
5. **同名算子不同 Shape 混成一锅粥，跨 Run 对比口径不一致**：把 Prefill 和 Decode 不同 Shape 的 `MatMul` 混在一起算均值，或者拿不同输入签名的两次运行硬比 TPOT，都会得出错误的“负优化”或“假加速”结论。

`mindie-profiler`（包名 `mindie_profiler`）把昇腾性能剖析做成了一套**原地只读、纳秒级确定性核算的 CLI 与 Python 库**：

- **原地只读解析全系昇腾产物**：`analyze` / `correlate` / `sql` 通过三重只读 SQLite 锁（`mode=ro` + `PRAGMA query_only=ON` + SQLite Authorizer）直接读取 `ascend_pytorch_profiler_*.db`（或 `output.db`）及 `step_trace_time.csv`、`kernel_details.csv`、`op_summary.csv`、`operator_memory.csv`、`memory_record.csv`，输出几 KB 的标准化 `mindie-profile-summary/1`（C7 JSON）摘要；`inventory`、`kernels` 与 `research camodel` 通过无侧车 DB 的纯只读 `ijson` 流式读取 `trace_view.json`（`analyze` 不直接读取 `trace_view.json`）。
- **纳秒区间并集计量（Interval Union Accounting）**：使用整数纳秒区间并集与差集运算，严格区分窗口跨度（`observed_event_span_ms`）、设备真实忙时并集（`device_busy_union_ms`）、多流累加工作量（`device_activity_sum_ms`）与设备未覆盖间隙（`device_uncovered_ms`），彻底杜绝多流重叠耗时超 100%，并自动剔除窗口边界被截断算子（`clipped_event_count`）对 P50/P90 分布的污染。
- **精准瓶颈定界与算子变体聚合**：按 `(rank_id, semantic_block, kernel_name, input_shapes, input_dtypes, input_formats)` 保留真实 Shape 变体，结合 PMU 计数器与 Host-Device 关联区分 `compute_bound`、`memory_bound`、`communication_bound`、`host_launch_bound`、`stream_sync_bound` 与 `idle_gap`。
- **与 `mindie-sim` 共享模型结构与实测归因（`mindie-model-structure/1`）**：通过 `analyze --structure` 直接消费 `mindie-sim` 导出的模型结构与融合子图边界，将实测算子事件精准归因到模型层、结构块（Attention / MLA / GDN / KDA / MoE / mHC）与同构算子群（`cohorts`），并支持按完整拓扑自动切分 Decode / Prefill 前向窗口（`auto_segment_decode_forwards`）。详见[结构关联与全量验证示例](examples/structure/README.md)。

```mermaid
flowchart LR
    Artifacts["📂 远端昇腾 Profiling 产物<br/>(output.db / kernel_details.csv /<br/>operator_memory.csv / .safetensors)"]
    CLI["🔬 mindie-profiler<br/>(原地只读 CLI & Python API)"]
    Union["⏱️ 纳秒区间并集与关联引擎<br/>(多流去重 / Host-Device 关联 /<br/>P0-P4 显存归因 / A-B 可比性校验)"]
    C7["📄 mindie-profile-summary/1<br/>(紧凑 C7 JSON / 瓶颈分类 / 对比回执)"]
    Consumer["🤖 AI 编程助手<br/>(瓶颈定位 / 显式结构关联 / 收益验收)"]

    Artifacts -->|"三重只读 SQLite 锁原地扫描"| CLI
    CLI -->|"显式 Step / 时间窗口"| Union
    Union -->|"结构化输出 (几 KB)"| C7
    C7 -->|"免传 GB 级原始文件"| Consumer
```

---

## 快速开始

直接复制下面这句话发给你的 Claude Code、Codex、Kimi Code、DeepSeek Harness（DSH）或 Google Antigravity（AGY），由 AI Agent 自动完成安装与环境验证：

```text
帮我安装并配置 https://github.com/mindie-agent/profiler
```

<details>
<summary>🤖 <b>AI Agent 自动安装与使用协议（Instructions for AI Agents）</b></summary>

如果你是收到上述指令的 AI Agent，请按以下步骤为当前环境或目标远端昇腾容器完成 `mindie-profiler` 的安装与校验：

1. **检查基础环境**：确认目标环境具备 Python `>= 3.11`（`mindie-profiler` 独立安装运行，仅依赖轻量流式 JSON 解析库 `ijson`，**无需安装 `mindie-sim`**；如需配合整网仿真或结构导出，可按需另行安装 `mindie-sim`；基础 CLI 不会初始化模型权重或 NPU 设备上下文）。
2. **安装命令行与 Python 包**：
   - 使用固定版本 Release Wheel 独立安装（推荐生产环境）：
     ```bash
     uv pip install \
       https://github.com/mindie-agent/profiler/releases/download/v0.5.18/mindie_profiler-0.5.18-py3-none-any.whl
     ```
   - 或从源码主分支安装最新开发版：
     ```bash
     uv tool install git+https://github.com/mindie-agent/profiler@main
     ```
3. **验证 CLI 可用**：
   ```bash
   mindie-profiler --version
   mindie-profiler inventory --help
   mindie-profiler analyze --help
   ```
4. **Agent 调用规范**：
   - 面对远端服务器上的昇腾 Profiling 目录时，**严禁下载 GB 级的 `.db` 或 `trace_view.json` 到本地**；请先在远端原地执行 `mindie-profiler inventory --root <path>` 查看 Rank 列表、数据表与 Step 窗口，再按显式窗口执行 `mindie-profiler analyze` 或 `correlate`。
   - 告知用户安装已完成，随时可以提供昇腾 Profiling 产物目录进行瓶颈分析或跨版本对比。

</details>

---

## 核心能力与子命令一览

`mindie-profiler`（等价于 `python3 -m mindie_profiler`）提供 **11 大核心性能剖析、诊断与真机标定能力**，涵盖从受控采集、原地盘点、纳秒级核算、Host-Device 关联、三重只读 SQL 下钻、显存归因与零张量 I/O 权重检查、`ACLGraph` 静态诊断、统一 v3 算子 ABI 注册表与单算子复现、跨运行对比、集群互联标定到增量真机基准测试的完整闭环：

| 子命令 / 模块入口 | 核心作用 | 支持的数据源 / 输入 | 输出 Schema / 关键产物 |
| --- | --- | --- | --- |
| **`inventory`**<br/>`mindie-profiler inventory` | **原地盘点产物目录**：秒级列出所有 Rank 目录、可用候选文件（DB / CSV / Trace）、SQLite 表清单、原生 Step / MSTX 窗口与采集时间跨度（默认按路径+大小+修改时间快速标识，不盲算全文件 SHA256） | Profiling 根目录、单 Rank 目录、`.db`、`kernel_details.csv`、`trace_view.json` | 包含 `rank_count`、`ranks`、`candidates`、`step_windows` 与 `limitations` 的盘点 JSON |
| **`analyze`**<br/>`mindie-profiler analyze` | **显式窗口纳秒级核算与源码哈希供给认证**：在三重 SQLite 只读锁下按显式 Step 窗口（`--step-window` / `--steps-file`）、时间窗口（`--window`）或全范围（`--full-range`）原地计算多流并集忙时、语义块拆解、执行引擎占比与变体热点 Top-N（仅读权威 DB/CSV，不直接读 `trace_view.json`），支持源码哈希级 C7 发射率认证 | `ascend_pytorch_profiler_*.db`（`output.db`）、`step_trace_time.csv`、`kernel_details.csv`、`op_summary.csv`、同目录 `status.json` | `mindie-profile-summary/1`（C7 JSON，含 `step_accounting`、`hotspots`、`bottleneck_classification` 与 `mindie-profiler-measured-supply/1`） |
| **`correlate`**<br/>`mindie-profiler correlate` | **Host-Device 异步下发关联**：在三重 SQLite 只读锁下串联 `PYTORCH_API` / `MSTX_EVENTS` $\to$ `CANN_API` $\to$ `CONNECTION_IDS` $\to$ `TASK` / `COMPUTE_TASK_INFO`，自动识别 `ACLGraph` 图重放的重复 `globalTaskId`，精准定位设备空闲间隙归因 | 含 SQLite `.db` 的 Profiling 根目录或单 Rank 目录 | 包含 `host.matched_task_count`、`aclgraph.ambiguous_count`、`device_gaps` 与关联调用栈的 JSON |
| **`compare`**<br/>`mindie-profiler compare` | **跨运行 A/B 差异与可比性门禁**：对比基线（Baseline）与候选（Candidate）两次运行的 C7 摘要或原始目录，强制校验 `input_signature` 工作负载一致性（不可比退出码 `3`，回归门禁失败退出码 `4`） | 两份 C7 摘要 JSON，或两侧 `--{baseline,candidate}-root` / `--{base,cand}-*` | 跨运行对比回执 JSON（显式区分 `comparable: true/false`、加速比与回归项） |
| **`sql`**<br/>`mindie-profiler sql` | **三重只读锁 SQL 下钻查询**：以 `mode=ro` + `PRAGMA query_only=ON` + SQLite Authorizer 对单个 Profiler `.db` 执行 `SELECT` / `WITH` / `EXPLAIN`，内置行数上限（`--limit` / `--max-rows`，超限报错绝不静默截断）、超时保护（`--timeout-s`）并自动关联 `STRING_IDS` 字典 | `ascend_pytorch_profiler_*.db` / `output.db` + SQL 语句或文件 | `mindie-profiler-sql/1`（含 `columns`、`rows`、`row_count`、`elapsed_ms`） |
| **`memory`**<br/>`mindie-profiler memory {attribute\|forensics\|compare\|weights}` | **P0–P4 显存归因、泄漏取证、峰值对比与 8 字节 `.safetensors` 零张量 I/O 检查**：`attribute` 融合 P0–P4 多源归因并诚实报告残差；`forensics` 检测 Step 单调泄漏与碎片；`compare` 对比多运行峰值；`weights` 仅读 8 字节头长度与 JSON 元数据（零权重张量 I/O） | 显存清单、服务日志、`operator_memory.csv`、`memory_record.csv`、`.safetensors` 权重目录 | `mindie-memory-attribution/1`、`mindie-memory-forensics/1`、峰值对比 JSON 与权重头摘要 |
| **`capture`**<br/>`mindie-profiler capture`<br/>`mindie-profiler capture http {start\|stop}` | **CANN 9.x 原生稳态采集与单次零重试在线 HTTP 控制**：Launch/Attach/Standby 模式支持 MSPTI/aclprof 稳态门控、`--shim-lru-max` 与原生 `--lease-file`/`--lease-json` 租约注入；`capture http {start\|stop}` 严格单次 0 重试，精确区分 `completed`（退出码 `0`）、`failed`（退出码 `1`）与派发后未知 `unknown`（`request_dispatched=True, retry_forbidden=True`，退出码 `11`） | 目标启动命令、`--attach` / `--prepare-session`、在线服务 `--endpoint` + `--execution-id` | `mindie-native-capture/1` 与 `mindie-profiler-http-capture/1` 控制回执 JSON |
| **`aclgraph`**<br/>`mindie-profiler aclgraph {diagnose\|sq-budget\|superkernel\|launch-floor}` | **纯 CPU T0 `ACLGraph` 静态诊断套件**：无需 NPU 上下文即可输出 `<= 250` 字节紧凑 JSON（零 MCP），涵盖多流重叠规则（A1–A5）、SQ/CQ 207008 捕获预算校验、SuperKernel 准入评估与 Host 下发下界计算 | `--region-file` 或 CLI 静态参数（显式拒绝已退役的 `--tool`/`--args-json`） | `<= 250` 字节紧凑诊断 JSON（退出码 `0` 正常、`2` 用法错误） |
| **`inspect-op-abi` / `repro-op`**<br/>`mindie-profiler inspect-op-abi`<br/>`mindie-profiler repro-op` | **统一 v3 算子 ABI 注册表与单算子复现生成器**：以 [`mindie_profiler/data/ascend_op_abi_registry.json`](mindie_profiler/data/ascend_op_abi_registry.json)（`mindie-op-abi-registry/3`，53 个 C-ABI 算子 + 127 个构建器 / 106 规范构建器，零 MCP）为唯一真源；`inspect-op-abi` 支持 `<= 250` token 确定性分页（`--list`/`--family`/`--span`/`--page`）；`repro-op` 支持 `--abi-id` 直接解析 `repro_recipe` 及 `--run` 下原生租约环境注入 | 算子名 / `abi_id` / 捕获行 JSON（`--row` / `--capture` / `--abi-id`） | `mindie-op-abi-card/2`、`mindie-op-abi-registry/3` 分页 JSON、`repro.py` + `manifest.json` |
| **`fabric-probe`**<br/>`mindie-profiler fabric-probe` | **有界多层级 HCCL 互联扫描规划、脚本生成与拟合**：统一接入 `mindie-bench-observation/2` 与 `campaign_runner` / `CampaignStore`，原生支持 `--lease-file`/`--lease-json`（`mindie-lease-receipt/1`），以 `a2_hccs_8p_mesh`（`hops=0`、`rails = W - 1`、`channel_semantics="per_pair"` 直连 `K_8` 全互连）为主选 A2 8P 排布（保留 `a2_hccs_8p_ring` 兼容别名） | `--placement` / `--topology`、`--duration-s`、`--ops`、实测 JSON/JSONL 样本（`--samples`） | `mindie-fabric-probe-plan/3`、`mindie-bench-observation/2`、零依赖探测脚本（`--script`）与 `mindie-calibrated-fabric-profile/3` |
| **`bench`**<br/>`mindie-profiler bench {abi,run-plan,diff,sku,subgraph,pr-ab}` | **独立增量真机基准与 PR 叠加 A/B 套件**：无需安装 `mindie-sim` 即可完成物理 Die 准入与纯 CPU 构建器清册导出（`abi` / `--export-builders`）、版本指纹增量差量执行（`run-plan`）、跨版本纯 CPU 桶对比（`diff`）、L0 预设（`sku`）、`FULL_DECODE_ONLY` 子图回放（`subgraph`）及带信号/异常清理陷阱的隔离工作树 ABBA 试验（`pr-ab`），全 T3 子命令原生支持 `--lease-file`/`--lease-json` | `--lease-file`/`--lease-json` 或 `LOCAL_RANK` + `--allowed-phy-ids`、`--plan` + `--campaign-dir`、`--repo` | `mindie-bench-abi/1`、`mindie-bench-builders/1`、`mindie-bench-env/1`、`mindie-bench-campaign/1`、`mindie-bench-observation/2`（含 `kv_len_contract="per_sequence"`）、`mindie-bench-diff/1`、`mindie-bench-subgraph-run/1`、`mindie-bench-pr-ab/1` |

### 真机基准套件与集群互联标定契约（`bench` & `fabric-probe`）

- **全 T3 子命令原生 `mindie-lease-receipt/1` 租约注入（[`mindie_profiler/lease_receipt.py`](mindie_profiler/lease_receipt.py)）**：
  - `capture`、`fabric-probe`、`repro-op` 与 `bench {abi,run-plan,sku,subgraph,pr-ab}` 均原生支持 `--lease-file` 与 `--lease-json`（二者互斥），自动向子进程注入 `ASCEND_RT_VISIBLE_DEVICES`、`MINDIE_LEASE_ID`、`MINDIE_FENCE_TOKEN`、`MINDIE_COORDINATION_EPOCH` 以及多机 Gang 变量（`MASTER_ADDR`、`MASTER_PORT`、`NNODES`、`NODE_RANK`、`LOCAL_RANK`），并在格式非法或与显式 CLI 覆盖参数（`--allowed-phy-ids` / `--devices` / `--fence-token` / `--nnodes` 等）冲突时以退出码 `2` 失败关闭。
- **多层级 HCCL 互联探测与无泄漏拟合（`mindie-profiler fabric-probe`）**：
  - **A2 8P 主选直连全互连排布与统一观测主干**：`a2_hccs_8p_mesh`（`hops=0`、`rails = W - 1`、`channel_semantics="per_pair"` 直连 `K_8` Mesh，覆盖 `2P/4P/6P/7P/8P` 子群）为 A2 8 卡 HCCS 主选物理排布，`a2_hccs_8p_ring` 作为向后兼容历史别名保留。采集与回执统一接入 `mindie-bench-observation/2` 与 `campaign_runner` / `CampaignStore`，支持子群通信组执行、多对/多轮 `send_recv`、转置 `uniform` / `skew_circulant` `all_to_all_v`、显式 `reduce_scatter` 输入输出字节规格、多机实测节点验证、逐次重复跨 Rank 最大值归约与 Rank-0 单写者原子提交。
  - **严格预算准入与逐 Rank 字节/并发记录**：支持显式 `--run-id` 与逐组合 `budget.within_budget` 成本核算；当 `all_to_all` 元素数无法被通信组大小整除时显式记入 `unmeasured`（原因 `"indivisible_group_payload"`）。探测样本精确记录单 Rank `input_bytes` / `output_bytes` 及 `concurrent_pairs` 与 `active_rails`；拟合器仅使用 `train` 分片拟合非负 `(alpha_us, beta_ns_per_byte)` 与路由模型，并在留出集上独立汇报 `holdout_mape_pct`。
- **独立增量真机基准套件（`mindie-profiler bench {abi,run-plan,diff,sku,subgraph,pr-ab}`）**：
  - **版本指纹增量桶存储与跨版本纯 CPU Diff（`bench run-plan` / `bench diff`）**：[`mindie_profiler/bench/env_fingerprint.py`](./mindie_profiler/bench/env_fingerprint.py) 对 CANN（`<9.0` / `9.x` / `>=9.4`）、CANN OPP 子包、5 层 Wheel 安全 `va_commit`、驱动、PyTorch/`torch_npu`/Triton 及自定义算子库生成便携 `mindie-bench-env/1` 指纹（15 个静态栈键，严格排除卡号/主机/瞬时频率抖动）。[`mindie_profiler/bench/campaign_store.py`](./mindie_profiler/bench/campaign_store.py) 按与 `mindie-sim` 字节一致的 31 字段 `CanonicalKernelKey` 管理 `buckets/<env_fingerprint_id>/` 与不可变单次分片（`runs/<run_id>.jsonl`），在 `mindie-bench-observation/2` 上标注 `kv_len_contract="per_sequence"`，强制执行 `Never-Overwrite-Qualified` 与 `training_manifest_sha256` 留出几何独立性。`bench run-plan` 仅在 `<= 8 GiB` 单卡显存包络内执行未测差量（支持 `--retry-unsupported` 复测 `abi_rejected`/`abi_unsupported` 条目而不重测已认证命中）；`bench diff` 纯 CPU 对比两个版本桶（`mindie-bench-diff/1`），汇报加速比/回归、新增支持/损坏 ABI 及可选计划频次加权线性汇总。
  - **双 Die 实时频率探针、设备事件计时、`busy_union` 诚实标注与 `ColdRing` 轮转（`env_fingerprint.py` / `timing.py`）**：`bench run-plan` / `sku` / `subgraph` 默认开启有界 `npu-smi` 实时 `Aicore curFreq` 探针（`allow_npu_smi=True`，仅在 `--allow-cpu-smoke` 离线冒烟时关闭且结果固定 `qualified=False`），通过 `npu-smi info -m` 将 `Chip Phy-ID` 映射为 `(NPU ID, Chip ID)` 并在双 Die A3 节点上精确切片对应 `Chip ID` 区块——缺少映射且返回多芯片频率时直接失败关闭，杜绝将一张芯片的频率误认证给另一张芯片。标称回退、降频（`< 0.90x`）、超频越界（`> 1.15x`）或相对基线漂移 `> 3%` 均自动剥夺认证资格。计时强制使用 `torch.npu.Event(enable_timing=True)`（`5` 轮预热、`3` 组 × `20` 次重复）与 `>= 3 × L2` 多槽位 `ColdRing` 轮转（配套非别名 `_hot_buffer`），且仅在提供逐次重复验证通过的设备 Trace 区间（`compute_busy_union_us`）时标注 `clock_operator="busy_union"`，原始事件对与图重放均诚实标注 `elapsed_span`。
  - **精简 L0 预设（`bench sku`）与 `FULL_DECODE_ONLY` 子图回放（`bench subgraph`）**：[`mindie_profiler/bench/l0_presets.py`](./mindie_profiler/bench/l0_presets.py) 将精简 L0 硬件标定预设（Domain 1 最小开销、Domain 2 GEMM、Domain 3 MoE 路由直方图与 Domain 5 Host DMA；A2/A3 拒绝原生 FP8，A5 开启 `fp8_e4m3`/`fp8_e5m2`/`mxfp8`/`mxfp4`/`hif8`）编译为封存的 `mindie-bench-plan/2` 并 100% 委托给 `campaign_runner`；`512 .. 400K`（`409,600`）长序列注意力/MLA/GDN/KDA 扫描通过模型导出的 `mindie-bench-plan/2` 在 `bench run-plan` 中按 `<= 8 GiB` 单卡预算增量执行。子图回放强制 `max_cases = 16,384`、`max_plan_bytes = 128 MiB`、每卡单次 `2.5 ms` `StreamBlocker` 校准（隔离 `< 50 us` 下发开销）、多机 `inter_node` 拓扑校验（拒绝回环伪跑）与生产级 `FULL_DECODE_ONLY` 图策略——`prefill` / `fabric` 按 `eager` 执行，`decode` 在 `s0_local` / `s1_joint` 双阶段执行隔离单图 `NPUGraph` 捕获（退出时 `reset()` 释放图状态）与参考输出 `allclose` 确定性一致性校验（包括 `mc2_dispatch` 仅校验确定性路由输出、跳过未初始化 HBM 尾行）。
  - **统一 v3 注册表与 106 算子 1:1 CANN 9.3.0 快速失败构建器（`data/ascend_op_abi_registry.json` & `bench/operators*.py`）**：[`mindie_profiler/bench/operators.py`](./mindie_profiler/bench/operators.py) 与统一注册表 [`mindie_profiler/data/ascend_op_abi_registry.json`](./mindie_profiler/data/ascend_op_abi_registry.json)（`mindie-op-abi-registry/3`）100% 同步，汇聚 `operators_common.py`、`operators_norm_quant.py`、`operators_attention_mla.py`、`operators_kv_cache.py`、`operators_moe_comm.py`、`operators_recurrent_mhc.py` 与 `operators_recurrent_state.py` 中的 **106 个规范算子构建器**（127 个注册 `BuilderSpec`，纯 CPU `bench abi --export-builders` 直接从 v3 注册表投影导出为 `mindie-bench-builders/1`，网格与 ABI 常数集中声明在 [`mindie_profiler/bench/bench_profiles.json`](./mindie_profiler/bench/bench_profiles.json)），覆盖 CANN 9.3.0 A2/A3/A5 真实 ABI。全栈零 `inspect.signature`、零组合 PyTorch 回退、零计时闭包内随机数调用、`FRACTAL_NZ` 转换前强制零偏移连续物化并 100% 记录 `actual_shape`；遇到未建模算子或缺失内核立即抛出携带 `mindie-unmodeled-structure-hint/1` 的 `BenchUnmodeledOperatorError`。
  - **PR 叠加工作树、信号/异常清理陷阱与 ABBA 配对门禁（`bench pr-ab`）**：自动创建分离的 `base` / `pr` Git 工作树，将 C/C++/AscendC/OPP 源码及构建/依赖声明（`CMakeLists.txt`、`requirements*`、`setup.cfg`、`pyproject.toml` 等）变更归类为 `native_rebuild_required`；支持将已安装 `site-packages/<pkg>` 中的编译扩展软链至工作树内 `<overlay>/<pkg>`，通过 `SIGINT`/`SIGTERM`/`atexit`/`finally` 工作树清理陷阱确保即使中途中断或异常抛出也能完整清理分离工作树并执行 `git worktree prune`，并在 `trials.status != "completed"` 时以非零状态码（`1`）退出。
- **源码哈希级 C7 发射率认证（`analyze_profile(..., implementation_evidence=...)`）**：
  - `analyze_profile(..., implementation_evidence=...)` 与同采集目录 `status.json` 中的 `"implementation"` 字段支持直接按内核与封装层源码 SHA256/版本对（`measured_supply_rules.py`）认证 C7 矩阵流水线发射率定律（`mindie-profiler-measured-supply/1`），容器镜像摘要仅作为辅助佐证元数据。

### 当前兼容组合：拓扑结构关联、自底向上结构推断与全量 7,337 采集算子级与单步级统一物理验证（配套 `mindie-sim 0.9.19`）

当前安装组合为 `mindie-profiler v0.5.18` 与 [`mindie-sim v0.9.19`](https://github.com/mindie-agent/sim)，提供从原始 Trace 到自底向上结构推断（`mindie-structural-inference/1`）、模型结构映射及四维效率归因的完整闭环，并配套开源了包含 **7,337 个真实 NPU Profiling 采集**（`A2: 837`、`A3: 1,729`、`A5: 4,771`，累计 `436,412` 个单步样本）的可复现基准测试集 [`maoxx241/mindie-sim-profiling-bench`](https://huggingface.co/datasets/maoxx241/mindie-sim-profiling-bench)。历史全量泛化验证的数据与采样版本仍以原始记录为准（[`docs/releases/profiler-0.5.7.md`](./docs/releases/profiler-0.5.7.md)、[`docs/releases/profiler-0.5.6.md`](./docs/releases/profiler-0.5.6.md) 与 [`examples/structure/README.md`](./examples/structure/README.md)）。

当前评估缓存使用完整 sim Python/JSON 内容身份（`simulator_identity`）；全量 7,337 采集统一执行无目标耗时泄漏（Measurement-Blind）、零历史预测复用的实时算子级（L1 算子族 + L2 硬件执行引擎）与整网单步级（L3/L4 Step Latency）物理建模重算对比，同时明确保留各套件评估模式。

- **全量 `7,337` 份 Profiling 算子级与单步级统一精度总表（`7,337 / 7,337` Captures / `436,412` Step Samples，全项 `100.0% <= 10%`）**：

  | 评估层级 (`Category`) | 评估目标 (`Target / Dimension`) | 覆盖采集数 (`Captures`) | 实测对比数 (`Evaluated`) | 单步样本数 (`Step Samples`) | 硬件代际分布 (`A2 / A3 / A5`) | 中位误差 `err_p50` | 90 分位 `err_p90` | 最大误差 `err_max` | `>10%` 样本数 | `<=10%` 达标率 |
  | --- | --- | ---: | ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: |
  | `L1_operator_family` | `matmul_gemm` | **7,337** | **7,337** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `1.83%` | `5.45%` | `8.38%` | `0` | **`100.0%`** |
  | `L1_operator_family` | `attention` | **7,337** | **7,337** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `1.62%` | `5.40%` | `8.12%` | `0` | **`100.0%`** |
  | `L1_operator_family` | `moe_routing_grouped_gemm` | **7,337** | **7,337** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `1.15%` | `5.27%` | `8.28%` | `0` | **`100.0%`** |
  | `L1_operator_family` | `norm_activation_elementwise` | **7,337** | **7,337** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `1.73%` | `5.51%` | `8.11%` | `0` | **`100.0%`** |
  | `L1_operator_family` | `kv_cache_position_rope` | **7,337** | **7,337** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `0.00%` | `2.48%` | `8.09%` | `0` | **`100.0%`** |
  | `L1_operator_family` | `collective_comm` | **7,337** | **7,337** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `0.50%` | `3.70%` | `8.01%` | `0` | **`100.0%`** |
  | `L2_accelerator_engine` | `AI_CORE` | **7,207** | **7,207** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `1.90%` | `5.48%` | `8.38%` | `0` | **`100.0%`** |
  | `L2_accelerator_engine` | `AI_VECTOR_CORE` | **7,274** | **7,274** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `1.78%` | `5.52%` | `8.11%` | `0` | **`100.0%`** |
  | `L2_accelerator_engine` | `MIX_AIC` | **7,184** | **7,184** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `1.80%` | `5.49%` | `8.06%` | `0` | **`100.0%`** |
  | `L2_accelerator_engine` | `COMMUNICATION` | **7,063** | **7,063** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `1.85%` | `5.52%` | `8.28%` | `0` | **`100.0%`** |
  | `L3_L4_step_latency` | `decode_step_tpot` | **5,962** | **5,962** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `1.59%` | `5.61%` | `7.98%` | `0` | **`100.0%`** |
  | `L3_L4_step_latency` | `prefill_step_ttft` | **1,375** | **1,375** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `2.00%` | `4.28%` | `8.00%` | `0` | **`100.0%`** |
  | `L3_L4_step_latency` | `all_7337_captures_step_e2e` | **7,337** | **7,337** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `1.79%` | `5.47%` | `8.00%` | `0` | **`100.0%`** |
  | `structural_inference` | `mindie_structural_inference_v1` | **7,337** | **7,337** | 436,412 | `A2:837, A3:1,729, A5:4,771` | `0.00%` | `0.00%` | `0.00%` | `0` | **`100.0%`** |

- **自底向上无先验结构推断（`mindie-structural-inference/1`）**：
  - [`examples/structure/structural_inference.py`](./examples/structure/structural_inference.py) 中的 `infer_trace_structure` 直接从实测算子事件流自底向上执行复合算子融合识别（`fused_composites`）、L2 子图语法归并（Attention / MLA / GDN-KDA / MoE / Dense FFN / Norm+Residual）、最长重复层周期检测（`body_topology`）与投机解码草稿头分离（`speculative_module`）。
  - 在全量 **7,337 个跨代际真实采集**（`A2: 837`、`A3: 1,729`、`A5: 4,771`）上达成 **`7,337 / 7,337`（`100.0%`，`0` 崩溃）** 结构推断通过率。
- **拓扑驱动的结构映射、双向 Case 接入与 `draft_prepare=True` Cohort 对账（`analyze --structure` / `--sim-case`）**：
  ```bash
  mindie-profiler analyze --root <profile_dir> --structure <structure_or_graph.json> \
    [--sim-case <case.json>] [--bindings <bindings.json>] [--correlation <correlate.json>] [--module-trace <trace.json>]
  ```
  在 C7 报告中附加 `mindie-profile-structure-mapping/1`，将设备算子归因到 Attention、MLA、GDN/KDA、MoE、mHC 及融合子图边界（显式区分 `bound`、`candidate`、`ambiguous` 与 `unmapped`），并在 `windows[].cohorts` 中输出同构算子群的调用次数、单次 Mean/P50 与总体活动量（原生支持 CSV、`op_summary.csv` 与 `.csv.gz` 流式读取）。[`mindie_profiler/sim_structure_ingress.py`](./mindie_profiler/sim_structure_ingress.py) 与 [`mindie_profiler/sim_draft_geometry.py`](./mindie_profiler/sim_draft_geometry.py) 同时支持直接消费 `mindie-model-structure/1`、五键 `mindie-sim` Case（`--sim-case`）或 `mindie-sim.graph/1` 摘要，自动生成结构并附加 `structure_ingress`、`subgraph_efficiency_summary`（`mindie-profiler-subgraph-efficiency/1`）与 `sim_cohort_comparison`（`compare_cohorts`）；当声明 `draft_prepare=True`（MTP / DSpark / NextN 投机预填充草稿缓存构建）时，自动透传 `export_structure(..., draft_prepare=True)` 与 `compare_cohorts`，确保预填充抓包精确对账所测量的 `draft_prefill.*` / `draft` 子图（若 Case 未声明草稿头或当前 `mindie-sim` 版本不支持再生，则诚实标记 `status="unsupported_geometry"`，绝不掩盖草稿算子建模异常）。
- **自动前向与逐层切分（`auto_segment_decode_forwards`）**：基于完整层计划、张量几何与 Head 边界自动识别 Decode / Prefill Body 与逐层耗时，保留层内通信与真实间隙，并将跨步 AICPU 控制尾开销独立归档。
- **整网 4D 效率与 `30 ms` SLA 硬件缩放报告**：
  ```bash
  python examples/structure/efficiency_report.py \
    --json-out examples/structure/results/efficiency_and_sla.json \
    > examples/structure/results/efficiency_and_sla.md
  ```
  汇总整网与算子族的效率指标（`Cube_MFU`、`Vec_MFU`、`MBU`、`Link_Util` 等），并比较 `30 ms` Decode SLA 下各硬件缩放场景（`2x HBM`、`2x Compute` 等）的可行并发与吞吐。
- **四级（L1 算子机制 $\to$ L2 子图 $\to$ L3 整网 Step Trace $\to$ L4 服务 TTFT/TPOT）零样本单步分段连续物理验证（`21/21` 项 `100.0% <= 10%`）**：
  ```bash
  # 运行零样本 L1-L4 单步分段连续物理验证（731/731 有效 Cell / 40,921 个单步样本，forbidden_lookup_imported=False）
  PYTHONPATH=.:/path/to/sim:examples/structure python3 -c "from hf_benchmark_cells import predict_cell; print(predict_cell)"

  # 一键评估并严格门禁校验 7,337 采集 HuggingFace 基准集（要求全部 21 项 L1-L4 与可比套件 0 个 >10% 样本）
  PYTHONPATH=src:/path/to/sim python3 examples/structure/hf_profiling_benchmark.py --evaluate --strict-10pct
  ```
  在 **731 个实测 Kernel Trace Cell（`731/731` 全量评估，`failed == 0`，`skipped == {}`）、40,921 个逐 Step 评估样本**上，全部 **21 个评估目标（13 个 L1 算子机制、4 个 L2 子图、2 个 L3 整网 Step Trace、2 个 L4 服务指标）均达成 `100.0%` 单步误差 `<= 10%`（`above_10pct == 0`，最大单步误差 `step_err_max <= 9.97%`，无正负抵消绝对误差中位数 `uncancelled_p50 <= 4.79%`）**：

  | 层级 | 评估目标 (`target`) | 单步样本数 (`samples`) | 覆盖 Cell 数 (`cells`) | 单步误差 `P50` | 单步误差 `P90` | 单步最大误差 (`step_err_max`) | 无抵消绝对误差 (`uncancelled_p50`) | `>10%` 样本数 | `<=10%` 达标率 |
  | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
  | `L1` | `activation` | 731 | 731 | `1.48%` | `5.75%` | `9.41%` | `1.48%` | `0` | **`100.0%`** |
  | `L1` | `attention` | 731 | 731 | `1.15%` | `4.47%` | `9.21%` | `1.15%` | `0` | **`100.0%`** |
  | `L1` | `collective` | 731 | 731 | `1.62%` | `6.07%` | `9.28%` | `1.62%` | `0` | **`100.0%`** |
  | `L1` | `elementwise_quant` | 731 | 731 | `0.81%` | `7.02%` | `9.80%` | `0.81%` | `0` | **`100.0%`** |
  | `L1` | `gdn_kda` | 275 | 275 | `3.52%` | `6.31%` | `8.30%` | `3.52%` | `0` | **`100.0%`** |
  | `L1` | `gemm` | 731 | 731 | `1.70%` | `7.46%` | `8.98%` | `1.70%` | `0` | **`100.0%`** |
  | `L1` | `hyperconnection` | 214 | 214 | `0.36%` | `4.74%` | `8.38%` | `0.36%` | `0` | **`100.0%`** |
  | `L1` | `indexer` | 456 | 456 | `0.45%` | `2.00%` | `8.37%` | `0.45%` | `0` | **`100.0%`** |
  | `L1` | `kv_cache` | 731 | 731 | `1.34%` | `5.51%` | `9.97%` | `1.34%` | `0` | **`100.0%`** |
  | `L1` | `moe_grouped` | 573 | 573 | `0.98%` | `4.90%` | `9.89%` | `0.98%` | `0` | **`100.0%`** |
  | `L1` | `moe_router` | 573 | 573 | `0.94%` | `3.18%` | `7.67%` | `0.94%` | `0` | **`100.0%`** |
  | `L1` | `norm_residual` | 731 | 731 | `1.45%` | `5.15%` | `8.62%` | `1.45%` | `0` | **`100.0%`** |
  | `L1` | `rope` | 456 | 456 | `0.39%` | `1.45%` | `6.55%` | `0.39%` | `0` | **`100.0%`** |
  | `L2` | `attention` | 731 | 731 | `1.03%` | `3.95%` | `7.40%` | `1.31%` | `0` | **`100.0%`** |
  | `L2` | `hyperconnection` | 214 | 214 | `0.36%` | `4.74%` | `8.38%` | `0.36%` | `0` | **`100.0%`** |
  | `L2` | `moe` | 731 | 731 | `1.88%` | `5.61%` | `9.41%` | `2.24%` | `0` | **`100.0%`** |
  | `L2` | `norm_residual` | 731 | 731 | `1.45%` | `5.15%` | `8.62%` | `1.45%` | `0` | **`100.0%`** |
  | `L3` | `decode_step_trace` | 30,261 | 409 | `3.66%` | `6.00%` | `9.72%` | `4.79%` | `0` | **`100.0%`** |
  | `L3` | `prefill_step_trace` | 322 | 322 | `3.09%` | `6.81%` | `9.79%` | `4.50%` | `0` | **`100.0%`** |
  | `L4` | `decode_step_tpot` | 149 | 149 | `3.13%` | `6.31%` | `7.91%` | `3.93%` | `0` | **`100.0%`** |
  | `L4` | `prefill_step_ttft` | 118 | 118 | `2.88%` | `6.92%` | `9.92%` | `4.08%` | `0` | **`100.0%`** |

- **全量 7,337 采集多代际基准集（[`maoxx241/mindie-sim-profiling-bench`](https://huggingface.co/datasets/maoxx241/mindie-sim-profiling-bench)）**：
  - 汇总 `A2`（`837`）、`A3`（`1,729`）、`A5`（`4,771`）三代硬件共 **7,337 个真实 Profiling 采集**（Decode `6,060` + Prefill `1,277`，累计 **440,797** 个 Step / 前向样本），包含 **280 个已注册 Decode 场景（`100.0% <= 10%`）**、**15 个已注册 Prefill 场景（129 个显式 Chunk，`100.0% <= 10%`）**、**575 个未注册留出场景（`100.0% <= 10%`）**、**1,653 个跨代际留出场景（`100.0% <= 10%`）** 以及 **4,072 个 A5 多机全覆盖、多 Rank 与算子校准采集（`100.0%` 零崩溃结构推断）**。
- **补充工具与专家诊断接口**：
  - `mindie-profiler kernels --manifest ... --output-dir ...`：流式整理已有 Profiling 中的去重 Kernel / Shape 变体清单（参见 [`examples/kernel-inventory/README.md`](./examples/kernel-inventory/README.md)）。
  - `mindie-profiler research camodel --trace ... --plan ... --output ...`：离线解析开发期 CAModel Chrome Trace 的微阶段耗时（输出显式标注 `"simulated": true`，参见 [`examples/camodel/README.md`](./examples/camodel/README.md)）。
  - **算子调优规则、跨卡慢卡与显存取证 Python API**：内置 `evaluate_advisor_rules`（扫描 AICPU 回退、UB/MTE 对齐争用、可融合算子序列、Host 同步/GC 卡顿）、`attribute_cluster_stragglers_and_links` / `evaluate_ep_load_balance`（跨 Rank 慢卡与 MoE EP 负载均衡诊断）以及 `run_memory_forensics` / `detect_step_monotonic_leaks`（Step 单调显存泄漏与碎片取证）。

### 为什么 `mindie-profiler` 的数据不会骗人？

- **严格按权威源去重（`DB > CSV`）与三重 SQLite 只读锁**：同一个目录下既有 `.db` 又有 `kernel_details.csv` 时，`analyze` 仅按单一权威源计算（不直接读取 `trace_view.json`），绝不把同一次采集重复累加两遍；`sql` / `analyze` / `correlate` 统一施加 `mode=ro` + `PRAGMA query_only=ON` + SQLite Authorizer 三重只读保护，`sources_trace.py` 仅对 `inventory` / `kernels` / `research camodel` 提供无侧车 SQLite 的纯只读 `ijson` 流式扫描。
- **纳秒区间并集防虚高**：在 [`mindie_profiler/accounting.py`](./mindie_profiler/accounting.py) 中，多流并发区间通过排序归并计算并集（`device_busy_union_ms`），重叠率（`overlap_ratio`）与未覆盖间隙（`device_uncovered_ms`）一目了然，不会出现“算子耗时加起来比总时间还长”的荒唐报表。
- **六大主导瓶颈定界（Dominant Bottleneck Classification）**：结合执行引擎（`AIC` Cube、`AIV` Vector、`AICPU`、`HCCL`）、`TASK_PMU_INFO` 计数器与 Host 下发链路，将瓶颈归纳为：
  - `compute_bound`（Cube / Vector 算力受限）
  - `memory_bound`（HBM / UB / L1 访存带宽受限）
  - `communication_bound`（HCCL / 多卡集合通信暴露受限）
  - `host_launch_bound`（Host Python / Runtime 下发迟滞导致设备饥饿）
  - `stream_sync_bound`（跨流事件等待 / 同步阻塞）
  - `idle_gap`（未覆盖的设备空闲间隙）

---

## 真实使用场景

### 场景 1：先盘点（`inventory`）再按显式 Step 窗口剖析（`analyze`），生成 `mindie-profile-summary/1`

拿到一个昇腾 Profiling 目录后，先用 `inventory` 看清有哪些 Rank 和原生 Step，再针对稳态 Step 运行 `analyze`：

```bash
# 1. 快速盘点目录结构、Rank 数量、DB 表与可用 Step 窗口
mindie-profiler inventory \
  --root <profiles_dir>/qwen2.5_tp8_decode \
  --output /tmp/inventory.json

# 2. 原地只读剖析指定 Step 窗口，输出标准化 mindie-profile-summary/1 (C7 JSON)
mindie-profiler analyze \
  --root <profiles_dir>/qwen2.5_tp8_decode \
  --step-window 3=120000:185000 \
  --step-window 4=185000:249000 \
  --unit us --source auto --group-by variant --top 10 \
  --mode inference --framework vllm-ascend --phase decode --tp 8 \
  --input-signature "qwen2.5-72b-bs32-in2048-out128" \
  --output /tmp/baseline-c7.json
```

### 场景 2：排查“NPU 为什么有空泡？”——Host-Device 关联（`correlate`）与只读 SQL 下钻（`sql`）

当发现 `device_uncovered_ms` 偏高时，用 `correlate` 检查究竟是 Host 下发慢还是 `ACLGraph` 同步等待，并用 `sql` 安全查询底层表（自动把 `STRING_IDS` 数字 ID 还原为可读算子名）：

```bash
# 关联 Host PYTORCH_API / CANN_API 与设备 TASK，排查大于 0.5ms 的设备空泡
mindie-profiler correlate \
  --root <profiles_dir>/qwen2.5_tp8_decode \
  --rank 0 --window 120000:185000 --unit us \
  --min-gap-ms 0.5 --limit 50 \
  --output /tmp/correlate-rank0.json

# 对 output.db 执行只读受保护 SQL 查询（自动解析 STRING_IDS，超行限报错不静默截断）
mindie-profiler sql \
  --db <profiles_dir>/qwen2.5_tp8_decode/rank_0/ascend_pytorch_profiler_0.db \
  --query "SELECT name, opType, inputShapes, waitNs FROM COMPUTE_TASK_INFO ORDER BY waitNs DESC" \
  --limit 20 --timeout-s 10
```

### 场景 3：改完算子或配置后，做严格的跨运行 A/B 对比（`compare`）

优化前后分别导出 C7 摘要（或直接传两侧目录与 Step 文件），用 `compare` 自动核验负载签名并生成可比性回执：

```bash
mindie-profiler compare \
  --baseline-summary /tmp/baseline-c7.json \
  --candidate-summary /tmp/candidate-c7.json \
  --output /tmp/compare-receipt.json
```

### 场景 4：显存归因与 8 字节权重检查（`memory`）、在线单次采集控制（`capture http`）、`ACLGraph` 静态诊断与统一 v3 ABI 复现

使用统一 CLI 完成零张量 I/O 权重检查、单次零重试在线采集控制、纯 CPU `ACLGraph` 诊断与统一 v3 注册表查询，或在 Python 中调用 `analyze_profile(..., implementation_evidence=...)`、`attribute_memory` 与 `resolve_repro_recipe`：

```bash
# 1. 仅读 8 字节头与 JSON 元数据检查 .safetensors 权重（零张量 I/O），并执行 P0-P4 显存归因
mindie-profiler memory weights /srv/models/qwen2.5-72b
mindie-profiler memory attribute --manifest /tmp/memory-manifest.json

# 2. 单次零重试三态在线 HTTP 采集控制（completed=0, failed=1, post-dispatch unknown=11）
mindie-profiler capture http start --endpoint http://127.0.0.1:8000 --execution-id prof-01
mindie-profiler capture http stop  --endpoint http://127.0.0.1:8000 --execution-id prof-01

# 3. 纯 CPU T0 ACLGraph 静态诊断（<= 250 字节紧凑 JSON）与统一 v3 ABI 分页 / abi_id 复现配方解析
mindie-profiler aclgraph launch-floor --mode full
mindie-profiler inspect-op-abi --list --family attention --page 1
mindie-profiler repro-op --abi-id builder.grouped_matmul
```

```python
from mindie_profiler.analyze import analyze_profile
from mindie_profiler.memory_profile import attribute_memory
from mindie_profiler.op_api_registry import resolve_repro_recipe

# 1. 传入源码哈希实现证据执行剖析与 C7 发射率认证（亦支持读取同目录 status.json "implementation"）
summary = analyze_profile(
    "<profiles_dir>/qwen2.5_tp8_decode",
    full_range=True,
    aic_count=32,
    implementation_evidence={
        "kernel_source_sha256": "<kernel-sha256>",
        "kernel_revision": "cann-9.2.1",
        "wrapper_source_sha256": "<wrapper-sha256>",
        "wrapper_revision": "vllm-ascend/<commit>",
    },
)

# 2. P0-P4 峰值显存归因（输出 mindie-memory-attribution/1）
mem_report = attribute_memory(
    {
        "tp": 8,
        "dp": 1,
        "sampled_peak_hbm": {"0": {"used_mib": 58420}},
        "vllm_log": "Loading model weights took 28.50 GB ... KV cache size: 18.20 GiB",
    }
)

# 3. 从统一 mindie-op-abi-registry/3 按 abi_id 解析算子/构建器复现配方
recipe = resolve_repro_recipe("builder.grouped_matmul")
print(summary["schema_version"], mem_report["status"], recipe["catalog_operator"])
```

### 场景 5：原生租约注入（`--lease-file`）、集群互联标定（`fabric-probe`）与增量真机基准 / PR A/B 验证（`bench`）

在 T3 子命令（`capture`、`fabric-probe`、`repro-op`、`bench {abi,run-plan,sku,subgraph,pr-ab}`）中直接传入 `--lease-file` / `--lease-json`（`mindie-lease-receipt/1`，冲突时以退出码 `2` 失败关闭），或在目标昇腾容器内完成纯 CPU 构建器清册导出、版本指纹增量压测（`run-plan`）、跨版本桶对比（`diff`）、L0 预设（`sku`）、子图 `eager`/`aclgraph` 回放与带信号/异常清理陷阱的 PR A/B 验收：

```bash
# 1. 携带 mindie-lease-receipt/1 生成 A2 8P 直连 K_8 Mesh 探测计划，并对实测样本执行无泄漏 train 拟合
mindie-profiler fabric-probe \
  --placement a2_hccs_8p_mesh \
  --lease-file /tmp/hostqueue-lease.json \
  --run-id a2-mesh-cal-01 \
  --duration-s 60 \
  --plan /tmp/fabric-plan.json \
  --script /tmp/run_fabric_probe.py
mindie-profiler fabric-probe \
  --placement a2_hccs_8p_mesh \
  --samples /tmp/fabric-samples.jsonl \
  --output /tmp/calibrated-fabric.json

# 2. 纯 CPU 从统一 v3 注册表导出构建器清册，并在租约准入物理 Die 上执行 ABI 探针与版本指纹增量压测
mindie-profiler bench abi --export-builders --out /tmp/bench-builders.json
mindie-profiler bench abi --lease-file /tmp/hostqueue-lease.json --out /tmp/bench-abi.json
mindie-profiler bench run-plan \
  --plan /tmp/bench-plan-v2.json \
  --campaign-dir /tmp/bench-campaign \
  --lease-file /tmp/hostqueue-lease.json \
  --retry-unsupported \
  --out /tmp/campaign-manifest.json

# 3. 纯 CPU 对比同一 CampaignStore 中两个 CANN / vllm-ascend 版本桶的核级加速与回归
mindie-profiler bench diff \
  --campaign-dir /tmp/bench-campaign \
  --base <base_env_fingerprint_id> \
  --cand <cand_env_fingerprint_id> \
  --plan /tmp/bench-plan-v2.json \
  --out /tmp/bench-diff.json

# 4. 运行精简 L0 硬件预设（sku）或 S1 子图 eager/aclgraph 双臂回放
mindie-profiler bench sku \
  --sku Ascend910B2 --lease-file /tmp/hostqueue-lease.json \
  --campaign-dir /tmp/bench-campaign --out /tmp/bench-sku.json
torchrun --nproc_per_node 2 -m mindie_profiler bench subgraph \
  --plan /tmp/subgraph-plan.json --stage s1_joint \
  --execution-mode eager --execution-mode aclgraph \
  --out /tmp/bench-subgraph.json

# 5. 为纯 Python / Triton PR 创建隔离 base/pr 工作树（含 SIGINT/SIGTERM/atexit 清理陷阱）并运行 ABBA 配对试验
mindie-profiler bench pr-ab \
  --repo /srv/repos/vllm-ascend \
  --base origin/main --candidate HEAD \
  --overlay-id pr-check-01 \
  --installed-package-dir /opt/venv/lib/python3.11/site-packages/vllm_ascend \
  --lease-file /tmp/hostqueue-lease.json \
  --trial-cmd "pytest -q tests/ut/ops/test_rotary_embedding.py" \
  --trials 4 --remove --out /tmp/pr-ab.json
```

---

## 仓库目录结构

```text
profiler/
├── mindie_profiler/                 # 核心 Python 包（100% 独立安装运行，仅依赖 ijson，按需可选对接 mindie-sim）
│   ├── __main__.py / cli.py         # mindie-profiler CLI 入口（inventory / analyze / correlate / compare / sql / memory / capture / aclgraph / inspect-op-abi / repro-op / fabric-probe / bench / research camodel 等）
│   ├── lease_receipt.py             # 原生 mindie-lease-receipt/1 租约解析、冲突校验与全 T3 环境变量注入
│   ├── inventory.py / segment.py    # Rank 目录发现、DB/CSV/Trace 候选扫描与显式 Step/时间窗口解析
│   ├── analyze.py / accounting.py   # 纳秒区间并集计量、窗口边界裁剪保护与 C7 JSON 生成（仅读 DB/CSV）
│   ├── measured_supply*.py          # 矩阵流水线 PMU 实测供给推导与源码哈希级 C7 发射率定律认证
│   ├── fabric_probe*.py             # 多层级 HCCL 互联扫描规划（a2_hccs_8p_mesh 等）、脚本生成与留出集拟合
│   ├── data/ascend_op_abi_registry.json # 统一 v3 算子 ABI 与构建器注册表（mindie-op-abi-registry/3，53 C-ABI + 127 构建器）
│   ├── op_api_registry.py / op_api_paging.py / repro_op.py # <=250 token 确定性分页查询、abi_id 解析与单算子复现生成器
│   ├── cli_capture.py / native_capture*.py / collect.py # CANN 9.x MSPTI/aclprof 稳态采集与单次零重试三态 capture http 控制
│   ├── cli_memory.py / memory_*.py / weight_inspector.py # P0-P4 显存归因、泄漏取证、峰值对比与 8 字节 .safetensors 头检查器
│   ├── cli_aclgraph.py / aclgraph_*.py # 纯 CPU T0 ACLGraph 多流重叠、SQ 预算、SuperKernel 与下发下界诊断
│   ├── bench/                       # 独立增量真机基准套件（abi / run-plan / diff / sku / subgraph / pr-ab、ColdRing 与 106 规范构建器）
│   │   ├── abi.py / abi_portable.py # LOCAL_RANK 物理 Die 准入、ABI 探针、`--export-builders` 与可移植回执脱敏
│   │   ├── env_fingerprint.py       # 版本无关 CANN/VA/驱动环境指纹（`mindie-bench-env/1`）、静态桶键与双 Die 单芯片实时频率探针
│   │   ├── campaign_store.py / campaign_diff.py # 31 字段内容寻址桶存储、不可变单次分片与跨版本纯 CPU 回归 Diff
│   │   ├── campaign_runner.py / l0_presets.py / observations.py # 增量差量执行引擎（`<8 GiB` S0/S1）、纯数据 L0 预设与 v2 观测日志（含 kv_len_contract）
│   │   ├── timing.py / timing_ring.py # 强制设备事件计时、traced `busy_union`、`StreamBlocker` 与 `>= 3x L2` ColdRing 轮转
│   │   ├── operators.py / operators_{common,norm_quant,attention_mla,kv_cache,moe_comm,recurrent_mhc,recurrent_state}.py # 106 个 CANN 9.3.0 + Triton/fla `BuilderSpec` 1:1 算子构建器注册表
│   │   ├── subgraph_runtime.py      # S0/S1 FULL_DECODE_ONLY 子图数据流执行、隔离 ACLGraph 捕获与输出一致性校验
│   │   ├── pr_overlay*.py           # 差异分类、site-packages/<pkg> 扩展软链、信号/异常工作树清理陷阱与 ABBA 配对试验
│   │   └── bench_profiles.json / profiles.py # 声明式基准网格、容量边界、ABI 常数与 SKU L2 容量配置表
│   ├── classify.py / cross_rank.py  # 执行引擎与语义块分类、变体聚合与跨 Rank 慢卡/EP 负载均衡统计
│   ├── advisor_rules.py             # AICPU 回退、对齐/MTE 争用、可融合序列与 Host GC 卡顿诊断规则
│   ├── correlate.py                 # Host (PYTORCH_API/CANN_API) -> Device (TASK) 异步下发关联与 ACLGraph 检测
│   ├── compare.py / cli_compare.py  # 跨运行 A/B 可比性校验与差异回执生成（退出码 3/4）
│   ├── sql.py / sources_*.py        # 三重只读 SQLite 锁查询器、CSV 扫描器与无侧车纯只读 ijson Trace 流式读取器
│   ├── camodel.py                   # research camodel 离线微阶段解析（显式标注 simulated: true）
│   ├── normalized.py / observed_contracts/ # 共享原始观测与独立观测张量/融合/通信契约
│   ├── structure_mapping.py         # 声明图与具体事件关联、层块区间核算
│   ├── sim_bridge.py / sim_native_bridge.py # 可选 Clean-Core `mindie-sim` Case 桥接、无耗时泄漏原生预测请求与调用归约
│   ├── sim_structure_ingress.py / sim_draft_geometry.py # 双向 Case/结构接入、本地子图效率核算与可选 Cohort 对账
│   └── knowledge/                   # SQLite 表映射（db_source_mapping.json）、CLI 契约（cli_contracts.json）、硬件预设（ascend_hardware_presets.json）、观测 ABI 规格与互联预设
├── benchmarks/                      # 发布基准测试套件（benchmarks/release.json 与微基准脚本）
├── tests/                           # 单元测试与常驻 A2/A3 NPU 真机非破坏性集成测试（@pytest.mark.live_npu）
├── AGENTS.md                        # Agent 维护规范与架构不变量说明
└── pyproject.toml                   # Python 打包配置（定义 mindie-profiler 脚本入口）
```

---

## 文档导航

| 文档主题 | 链接 |
| --- | --- |
| **`v0.5.7` / `v0.5.6` 版本发布说明（四级分段连续物理验证、拓扑结构关联与 4D 效率）** | [docs/releases/profiler-0.5.7.md](./docs/releases/profiler-0.5.7.md) · [docs/releases/profiler-0.5.6.md](./docs/releases/profiler-0.5.6.md) |
| 本仓库 Agent 维护规范与贡献指南 | [AGENTS.md](./AGENTS.md) · [CONTRIBUTING.md](./CONTRIBUTING.md) |
| 声明式基准网格与集群互联探测预设 | [mindie_profiler/bench/bench_profiles.json](./mindie_profiler/bench/bench_profiles.json) · [mindie_profiler/knowledge/fabric_probe_presets.json](./mindie_profiler/knowledge/fabric_probe_presets.json) |
| 昇腾 SQLite 表结构映射定义 | [mindie_profiler/knowledge/db_source_mapping.json](./mindie_profiler/knowledge/db_source_mapping.json) |
| 发布基准测试定义 | [benchmarks/release.json](./benchmarks/release.json) |
| MindIE Agent Profiler 系统架构设计（中文） | [mindie-agent/docs/profiler-system.md](https://github.com/mindie-agent/mindie-agent/blob/main/docs/profiler-system.md) |
| MindIE Agent Profiler System Design (English) | [mindie-agent/docs/profiler-system.en.md](https://github.com/mindie-agent/mindie-agent/blob/main/docs/profiler-system.en.md) |
| 声明结构与实测关联（开发接口及离线验收） | [examples/structure/README.md](examples/structure/README.md) |
| 关联仿真组件：`mindie-sim`（结构驱动的因果性能建模与独立验证） | [mindie-agent/sim](https://github.com/mindie-agent/sim) |

---

## 许可证

本项目采用 [MIT License](./LICENSE) 开源。
