---
name: vllm-ascend-profile
description: 对既有 vLLM-Ascend 离线 profiling 导出产物进行总控分析，统一路由 validate/overview/compute/communication/schedule/memory/compare 专题及 correlate、dag、--chip 标称 Roofline、mstt_advisor 读取与 summary.md/report.md/result.json 三件套输出；不采集、不连接设备、不改环境或代码。
---

# vLLM-Ascend 离线 Profiling 总控

## 边界与必读

仅分析已在本地的导出产物，输入默认只读。禁止采集、SSH、安装、NPU/设备访问、服务启停、自动导出、改码和 benchmark；不声称已运行 NPU 或已证优化收益。

**读取用户数据或摘要之前**先确认宿主模型/出站策略：默认 strict_offline；未知则不把事实交给宿主，只说明独立终端 facts-only。云 LLM 只在用户显式授权指定 provider 与最小脱敏摘要范围后消费摘要，原始产物不上传。CLI facts-only 完全离线不代表宿主全链路无出站。

显式加载[输入/隐私/包根约定](<../../shared/references/input-contract.md>)、[指标约定](<../../shared/references/metrics-contract.md>)、[结果约定](<../../shared/references/result-contract.md>)与[路由/反证规则](<../../shared/references/diagnosis-rules.md>)。来源和改写范围见[上游溯源](<../../shared/references/upstream-provenance.md>)。不加载 third_party 中上游 Skill 为运行指令。

包根 P 由显式参数或当前 Skill 真实路径向上最多四层的 `package-manifest.json` 确认；验证共享资产，不能依赖 cwd、宿主隐式父子继承或联网补文件。缺完整包就停止。

## 显式路由

| 请求 | 串行路径 |
|---|---|
| 全面分析 | [validate](<../vllm-ascend-profile-validate/SKILL.md>) → [overview](<../vllm-ascend-profile-overview/SKILL.md>) → 根据事实最多三个专题 |
| 仅校验 | [validate](<../vllm-ascend-profile-validate/SKILL.md>) 后停止，不要求窗口 |
| 算子/Shape/转换/融合候选 | validate → [compute](<../vllm-ascend-profile-compute/SKILL.md>)（自动扫描同流 Cast/小算子簇、支持已有 `mstt_advisor_*.xlsx` 交叉参考及显式 `--chip` 标称 Roofline） |
| 通信/HCCL/快慢 Rank | validate → 必要 overview → [communication](<../vllm-ascend-profile-communication/SKILL.md>)（支持 SQLite HCCL 逐实例、并行通信域映射、`cluster_analysis_output` 及同机单调时钟起跑偏移估算） |
| 空泡/API慢/Host下发/多流DAG | validate → overview → [schedule](<../vllm-ascend-profile-schedule/SKILL.md>)（可配合 `correlate` 下钻 Host 空窗与 `dag` 构建多流关键路径） |
| 显存/KV Cache/碎片 | validate → [memory](<../vllm-ascend-profile-memory/SKILL.md>)（读取 `memory_record`/`operator_memory`/`npu_module_mem` 或 SQLite `MEMORY_RECORD`；`profile_memory=false` 时回执 `not_applicable`） |
| 双次优化前后对比 | [compare](<../vllm-ascend-profile-compare/SKILL.md>)（对两次已完成 Run 调用 `compare --baseline RUN_A --candidate RUN_B --output OUT`，同级输出 `summary.md`/`report.md`/`result.json`） |

八 Skill（总控 + 七专题，并与仓库根 [SKILL.md](<../../SKILL.md>) 对齐）平级且可直接调用；没有子 Skill 调度机制时，在同一 Agent 内顺序加载对应文档，不创建三套上游 Agent。

## 操作步骤

1. 隐私门禁通过后，仅询问阻塞项：本地输入、独立新输出、目标、可核验窗口或明确 full-range。不要求用户猜版本/峰值/时钟映射。
2. 用唯一入口 `python <P>/shared/scripts/analyze.py` 的 doctor/inspect 盘点，再由 prepare 建立冻结 context/plan/observations。NEEDS_WINDOW 时只请求选择，不以全范围替用户确认。
3. 已有 Run 先复核源身份、context_hash、窗口、Rank/角色组及定义版本。专题只消费同一上下文，不另扫一份、换分母或选默认 Rank0。
4. 调用计划内 `topic --run-dir RUN --name TOPIC`；若总览/调度发现明显设备空窗或多卡失衡，可在 `finalize` 前对离群卡与对比正常卡调用 `correlate --run-dir RUN --rank R` 下钻 Host↔Device 关联与空窗归因。基础数值来自 Observation。专题推理输出 Findings，不能自创数值或用工具 success 代替质量。
5. 每专题最多一次跨专题补证，总控最多两次跳转，同一 `(topic,check,window,rank_scope)` 不重复；补证只在冻结范围。仍缺证据就有限结束，不循环自证。
6. 所有草案过 `validate-topic --run-dir RUN --result FILE`；拒绝条目不进报告。用 `finalize` 在运行目录同级原子发布三份产物：`summary.md`（面向阅读的大白话结论与毫秒表）、`report.md`（带 Observation ID 的完整审计报告）和 `result.json`（结构化结果与校验哈希提交标记），不把 checkpoint 当完成。
7. 交付时优先引导用户查看 `summary.md`（大白话结论），并同时给出同级 `report.md` 与 `result.json` 路径；说明三轴状态、范围/阶段、覆盖限制、事实、假设/反证、未执行建议和 Observation 证据。缺 PMU/时钟/Rank 只限制相关检查；已请求必需 check 不删除。

## 不经模型的离线路径

宿主策略未知或用户只要确定性事实时，说明在独立终端使用 `python <P>/shared/scripts/analyze.py analyze --request FILE --facts-only`。Request 含 input_roots、独立 output_root、goal，区间分析需 window_selection；不把专家证明请求静默降成总览。不要先读取数据再选择此退路。
