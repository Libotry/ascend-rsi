# 计算专题 SOP（离线改写）

**来源与修改声明**：基于 msagent 固定快照的 [ascend-computation-analysis](<../../third_party/msagent/skills/profiler/ascend-computation-analysis/SKILL.md>)，重点改写 Input Priority、Step 1–4、Step 5 advisor reading、Step 7、Degraded Modes。原作者相关版权为 Huawei Technologies Co., Ltd.；保留 [MulanPSL-2.0](<../../third_party/msagent/LICENSE>)。本包改变了 Rank 选择、工具入口、阈值/证据规范，移除 MCP/任意 SQL、advisor 自动执行与代码优化动作。固定 SHA 与映射见[溯源表](<upstream-provenance.md>)。

## 1. 建立范围，不先盯单个 Top 算子

通过公共 prepare/topic 消费同一 context。DB-first 仅在 Schema、capture 和事件身份可信时优先；明细/聚合 CSV 依能力降级。元数据 profiler_level 只是线索，实际逐字段判能力；level0 的 Shape/dtype/format/block dim/ratio 常缺失，不补零。

用户指定 Rank 就按指定范围；未指定时先展示同角色/同工作负载比较组，再选有证据的代表或偏重 Rank，记录选择理由。**不照搬“全局最大 compute Rank 就是目标”**，不把 PP 不同 stage、不同 Decode/Prefill 或不同 Shape 混比。

## 2. 先建立计算总览

按可得字段列出：算子类型/执行引擎分组工作量与次数、Top 变体、流/任务类别、AICPU/AI_CORE/AI_VECTOR/fused/unknown。明确所有 share 的分母为同范围**工作量累计**而非 wall/busy union。保存 source/Rank/window/phase/coverage。设备工作量不叠加父逻辑算子或 Host API。

没有完整事件就不报 min/max/分位数；聚合 CSV 仅消费来源已有统计。未知字段保留 null，不能拿一条 Shape 代表同名算子。

## 3. 双路径下钻

**算子路径**：变体至少 kernel_name+shape+dtype+format（未知保持 null）；对照次数、累计/均值/完整调用分布、引擎、block dim，以及有来源的 PMU 字段。比较必须同工作负载/适用版本。AI_CORE 标签不等于 compute-bound；低 ratio 不独立证明 launch/fusion 问题；小 M MatMul 不能只凭 FLOPs 解释。

**序列路径**：先按相同 stream，再用明确依赖/Host 链检查 Cast/TransData/Transpose、短 vector kernels、同步等待。全局时间邻近不等于依赖；不同流可能并行。高频转换只支持“转换工作量/调用较多”，不证明语义冗余或一定可融合。融合候选列出生产消费关系、格式约束和反证，不能改代码或承诺收益。

## 4. Advisor 只是交叉证据

只读已登记、可解析且同 capture/scope 的 advisor 产物；先实际列工作表，再看问题综述和触发项，不假设存在 AICPU/Shape/Block Dim 等表。把建议与原始时长/覆盖对照，重新按本 scope 的影响排序。没有 advisor 不阻塞基础热点；不自动安装/执行上游工具，不复制 advisor 建议为已验证事实。

## 5. 可交付内容

1. 同一窗口/Rank 下的工作量与变体热点事实，全部 Observation 引用。
2. 可能贡献因素可并列，不硬归单类；无 PMU/峰值/字节来源时不得证明算力或访存饱和。
3. 依可观测影响、证据强度、可验证性、风险排序；只建议离线补查或未来单独授权实验。
4. 若小算子密集但疑似下发受限，最多一次请求 schedule 补证；若通信占关键路径，最多一次请求 communication。总控统一补证预算，不额外扫描/改变窗口。

最低字段缺失时给具体 check 的 insufficient_data/unsupported；有部分目标事实则 limited。只因缺 PMU 不能抹掉可信热点，也不能把热点分析冒充“已证明 Bound”。
