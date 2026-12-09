---
name: vllm-ascend-profile-overview
description: 汇总既有 vLLM-Ascend profiling 的冻结窗口、设备活动区间并集、热点变体与数据覆盖，并用证据选择计算/通信/调度专题；只读离线，不作无依据根因判断。
---

# 总览与专题选路

## 必须独立加载

先读[输入/隐私/包根约定](<../../shared/references/input-contract.md>)、[统一指标](<../../shared/references/metrics-contract.md>)、[结果约定](<../../shared/references/result-contract.md>)与[诊断规则](<../../shared/references/diagnosis-rules.md>)。第三方内容的许可及修改声明见[第三方声明](<../../THIRD_PARTY_NOTICES.md>)。

默认只读既有本地产物；不采集、SSH、安装、NPU、服务启停、改码、benchmark。读取数据前确认受控离线宿主；provider 未知不消费事实，转独立终端 facts-only。云 LLM 必须事先显式授权指定 provider 消费最小脱敏摘要，原始数据不上传；CLI 离线不表示宿主全链路无出站。

包根从显式 P 或当前 Skill 真实路径向上最多四层 manifest 定位并验资产；不依赖 cwd 或父 Skill。无上下文时先复用[validate](<../vllm-ascend-profile-validate/SKILL.md>)最低校验与公共 prepare；已有上下文先复核指纹。

## 操作

1. 保持同一 context_hash、WindowSet、Rank/role scope 和 metric version。无窗口不猜稳态；可靠边界冲突请用户选，或显式确认 full-range。
2. 调公共入口 `python <P>/shared/scripts/analyze.py topic --run-dir RUN --name overview`。只消费登记 Observation，不手写 SQL/新解析器。
3. 列实际范围、phase（declared/verified/unknown）、版本来源、输入能力、Rank 完整性和时钟关系。全范围可能含 warmup/编译/Prefill/Decode，不能当稳定 Decode。
4. 对可用 device_task 事件列 window/span/busy union/activity sum、窗口/观测跨度两种未覆盖、可解释的 compute/comm/overlap/exposed 与 fused/unknown。引擎同时产出语义块归类（Attention / MoE / MLP·GEMM / Norm / 通信 / Layout·Cast 等，校验 100% 活动守恒）及“端到端 → 阶段（MSTX/PyTorch API/StepTraceTime/语义块）→ 稳态 Step（需 ≥3 步才拆分热身与稳态 CV/P50/P99，支持 `--anchor` 锚点覆盖）”拆解。sum 可大于 span，不能作占用率；聚合 CSV 无区间能力就不填这些指标。
5. 按 shape/dtype/format 变体列 Top-N 工作量与次数/合法分布。未知字段保持 null；只计完整调用分布；不把 DB+CSV 双计，不把 Host 父区间和 Device 任务相加。
6. 每个数字绑定 Observation、metric_definition、scope、source locator、coverage；缺字段写未知，完整覆盖且无事件才为 0。

## 基于事实的显式路由

- 高工作量/转换/小算子候选 → [compute](<../vllm-ascend-profile-compute/SKILL.md>)，先看变体/同流依赖，不能按 AI_CORE 名称判 Bound。
- 通信暴露/同角色耗时偏差 → [communication](<../vllm-ascend-profile-communication/SKILL.md>)，等待与传输分开，无公共时钟不推入场先后。
- 全流未覆盖段/下发线索 → [schedule](<../vllm-ascend-profile-schedule/SKILL.md>)，其他流覆盖即反证，Free 高不是 CPU 根因。
- 请求全面分析的调度由[总控](<../vllm-ascend-profile/SKILL.md>)负责；仅总览请求不擅自执行所有专题。

可用事实与解释分开，候选不是根因。草案用 validate-topic 校验后 finalize，在运行目录同级发布 `summary.md`（大白话核心解读）、`report.md`（完整审计报告）和 `result.json`，交付三轴状态/覆盖/证据与未执行建议，不以 success/报告存在宣告质量充分，不声称 NPU 实测或优化收益。
