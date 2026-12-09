---
name: vllm-ascend-profile-communication
description: 对既有 vLLM-Ascend profiling 进行 HCCL/collective 通信、等待与传输分离、同角色快慢 Rank 证据分析；不以最长通信断言慢链路，不执行设备或网络探测。
---

# 通信与同角色 Rank 专题

## 独立装配与安全

显式读[输入/隐私/包根约定](<../../shared/references/input-contract.md>)、[指标约定](<../../shared/references/metrics-contract.md>)、[结果约定](<../../shared/references/result-contract.md>)与[通信/Rank SOP](<../../shared/references/communication-playbook.md>)。第三方内容的许可及修改声明见[第三方声明](<../../THIRD_PARTY_NOTICES.md>)。

默认输入只读，仅本地已有导出；禁止采集、SSH、安装、NPU/网络探测、服务启停、改码、benchmark。读取之前先确认受控离线宿主；provider 未知不把事实回传模型，只给独立终端 facts-only 路径。云 LLM 需事先显式授权指定 provider/允许字段/范围的最小脱敏摘要，原始产物不传。CLI 离线不等于全链路无出站。

P 从显式根或当前 Skill 真实位置向上最多四层 manifest 解析并验资产，不能依赖 cwd/父 Skill。已有 Run 先验 context/源指纹；没有复用[validate](<../vllm-ascend-profile-validate/SKILL.md>)与公共 prepare。

## 等待优先流程

1. 调 `python <P>/shared/scripts/analyze.py topic --run-dir RUN --name communication`，只读公共 Observation，保持冻结 scope/窗口；引擎已内置 SQLite `COMMUNICATION_OP`/`COMMUNICATION_TASK_INFO`（Notify Wait vs SDMA/RDMA）、`profiler_metadata.json`/`communication_group.json` 并行通信域映射、`cluster_analysis_output`（含只读 `cluster_analysis.db` 的 `ClusterStepTraceTime`、`CommunicationGroupMapping`、`ClusterCommunicationBandwidth` 有效吞吐 vs 均值带宽、`ClusterCommunicationMatrix` 最慢链路）、跨卡快慢卡与慢链路正交归因（`slow_rank_host_or_dispatch` / `slow_rank_compute` / `slow_link_suspected` / `mixed_straggler_and_link` 及 EP 负载不均 CV/max-min 比）及同机单调时钟起跑偏移估算（跨机时钟仍严格保持未对齐）。
2. 核对 `(node,rank)`、group hash→实际组映射、local/global Rank、PP/DP/TP/EP 角色、workload/Shape、逻辑 Step 与同 collective 实例。缺期望 Rank 不宣称全局完整。
3. 先建组+算子总览与组+链路总览，按影响选择少量**具体实例**并记录理由，聚合 Total 行不可当单个 op。
4. 每实例先判 `wait-caused / real-transfer-slow-suspected / insufficient-evidence`。优先现有 wait/Notify Wait；跨 Rank 入场 skew/绝对先后必须可信公共时钟与误差。无映射只比本地耗时，不各 Rank 归零伪对齐。跨卡根因仅当 >=2 类独立证据（如 SQLite HCCL wait/transfer 门禁 + 集群通信带宽/矩阵 + 同机时钟起跑偏移或 Rank 计算/Free 对比）一致时标注 `supported`，并在 `supporting_evidence` 列出来源。
5. 已由等待解释的实例停止慢链路/拥塞推断；早进长等未必慢，晚进短等未必快。等待缺证据就未知，不以 collective 总时长判故障卡。
6. 非等待且 payload、纯 transit time、peer/link 可信才看传输。按相似包大小、同类型/路由对比，不以 collective elapsed 算纯带宽；level0 默认 size/link/peer 字段当未知。编排层与数据搬运层分开。
7. 小包、通算争用、retry/relay、覆盖不足作为竞争解释；低带宽不确认丢包/拥塞，不硬套某芯片固定阈值。融合活动无子区间则全量 exposed_comm 未知，不能双计重叠。

## 补证与交付

入场迟延可最多一次向[compute](<../vllm-ascend-profile-compute/SKILL.md>)或[schedule](<../vllm-ascend-profile-schedule/SKILL.md>)二选一请求原范围补证，由[总控](<../vllm-ascend-profile/SKILL.md>)统一控制两跳总预算。缺源/新范围要派生 Run，不自动生成集群 DB、运行全部分析模式或执行 hccn_tool。

输出覆盖、组/实例选择、等待门禁、允许的传输分析、反证和缺项。Facts/Findings 分开且数字有 Observation/源定位；草案 validate-topic 再 finalize，在运行目录同级发布 `summary.md`（大白话核心解读）、`report.md` 和 `result.json`，交付三轴状态。不把 success 变成充分分析，不声称已做硬件/NPU/收益验证。
