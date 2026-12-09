---
name: vllm-ascend-profile-compute
description: 只读分析既有 vLLM-Ascend profiling 的计算热点、Shape/dtype/format 变体、AICPU 与转换/小算子序列；依据 PMU 能力限制 Bound 假设，不改代码或执行优化实验。
---

# 计算专题

## 独立装配与边界

必须显式读[输入/隐私/包根约定](<../../shared/references/input-contract.md>)、[指标约定](<../../shared/references/metrics-contract.md>)、[结果约定](<../../shared/references/result-contract.md>)和[计算 SOP](<../../shared/references/compute-playbook.md>)。第三方内容的许可及修改声明见[第三方声明](<../../THIRD_PARTY_NOTICES.md>)。

默认只读本地既有导出，不采集、SSH、安装、NPU、服务启停、改码、benchmark。数据消费前确认受控离线宿主；未知 provider 不读事实，转独立终端 facts-only。云 LLM 消费摘要需事先显式授权指定 provider/字段/范围；不上传原始数据。CLI 本地离线不等于宿主全链路无出站。

P 从显式包根或当前 Skill 真实路径向上最多四层 manifest 解析，校验资产，不依赖 cwd/父 Skill。无 Run 时复用[validate](<../vllm-ascend-profile-validate/SKILL.md>)与公共 prepare；有 Run 先核验源指纹/context_hash/窗口/Rank scope。

## 步骤

1. 调用 `python <P>/shared/scripts/analyze.py topic --run-dir RUN --name compute`，保持冻结范围，不自行编 SQL 或计算新数值。
2. 先建类型/引擎/流/Top 变体总览，再下钻指定算子。多 Rank 只在同角色、同 workload 内选目标并说明依据，不按全局最大累加时间直接判慢卡。
3. kernel_name+Shape+dtype+format 分变体；未知 null。设备 work_share 分母为同范围累计工作量，不是 wall 或收益。完整调用才进分布；聚合 CSV 不还原分位数。
4. 同流加明确依赖才能检查转换/小算子序列；跨流全局时间邻近不拼链。引擎自动扫描同流 Cast/小算子簇、高频相邻对以及 AICPU/`float64` 回退、多 Shape（疑似动态 Shape）、低 BlockDim（<8）与高 MTE2 搬运占比线索，仅作未验证候选，不证明语义冗余。
5. 仅在用户显式指定 `--chip <型号>`（如 `910B3`、`910B2C` 或自定义 `CUSTOM:<fp16_tflops>:<hbm_bw_gbs>[:<int8_tops>]`）且算子具备标准 2D/3D GEMM、规则 3D `GroupedMatmul` 或明确 3D/4D `FlashAttention` 形状与明确 `dtype` 时，输出标称 Roofline 参考位置及聚合 GEMM/计算标称 MFU（并与实测 PMU 交叉呈现）；缺芯片型号或非规则/歧义融合算子不猜常数，只报热点与 PMU 管道比例。
6. 仅把已登记同 scope 的 `mstt_advisor_*.xlsx`（纯标准库只读解析）作交叉证据，检查实际工作表/非空字段并按时间影响排序；无 advisor 继续可用事实，不自动运行或安装工具。
7. Facts 用 Observation；Findings 分 fact/hypothesis/recommendation、反证与置信理由。`verification_state="supported"` 仅当存在 >=2 类独立来源互证（如内核/PMU 指标与 `mstt_advisor`/多维度诊断同时命中）时成立，并在 `supporting_evidence` 明确标注；单源候选保持 `unverified`。请求检查缺能力必须回执，不能删除必需项。

## 路由与交付

下发疑点最多请求一次[schedule](<../vllm-ascend-profile-schedule/SKILL.md>)，通信疑点最多请求一次[communication](<../vllm-ascend-profile-communication/SKILL.md>)；两者择一按证据最有区分力者，交[总控](<../vllm-ascend-profile/SKILL.md>)统一预算。新增窗口/输入新建派生 Run，不反向改上下文。

草案须 validate-topic 通过再 finalize，在运行目录同级发布 `summary.md`（大白话核心解读）、`report.md` 和 `result.json`。返回三轴状态、热点/变体证据、竞争解释、限制、未执行验证前提。不能声称运行 NPU、确认收益或将 supported 假设称实验证实。
