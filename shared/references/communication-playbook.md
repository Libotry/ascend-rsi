# 通信与同角色 Rank 专题 SOP（离线改写）

**来源与修改声明**：改写 msagent 的 [communication](<../../third_party/msagent/skills/profiler/ascend-communication-analysis/SKILL.md>)（Goal、Collection Level Rules、Concepts、Workflow、Wait Diagnosis、Output Contract）与 [fast/slow Rank](<../../third_party/msagent/skills/profiler/ascend-cluster-fast-slow-rank-detector/SKILL.md>)（§2–3）。原贡献版权 Huawei Technologies Co., Ltd.，许可 [MulanPSL-2.0](<../../third_party/msagent/LICENSE>)。保留“等待先于传输”、通信域映射、宏观/微观互证，移除强制跑全模式、远端工具和硬件查询，弱化上游单指标定性。指纹见[溯源表](<upstream-provenance.md>)。

## 1. 先限定可比对象

读取公共 capability 与 rank_scopes，不自己连 DB。将通信域 hash 映射到已记录的 group/pg_name/type/rank_set；没有映射时保留 hash，不造 TP/DP 标签。通信域 local Rank 与 global Rank 必须显式映射，不能直接替换。

比较必须是同角色、同 PP stage、同 workload、对齐逻辑 Step、同 collective 实例。仅同名或同本地 Step 序号不足。缺 expected_ranks 则完整性 unknown；缺已知 Rank 则 incomplete，不宣称集群完整。无公共时钟只可本地耗时偏差，进入 skew/跨机先后必须 null。

## 2. 建两个总览，再选具体实例

- 组+算子类型：次数、elapsed 工作量、均值/最大（来源支持时）、scope 与覆盖。
- 组+链路类型：payload、transit time、bandwidth、rank-pair 覆盖，字段缺失就标未知。

`Total Op Info` 等聚合行不是具体 collective，不能用来作等待下钻。由影响与覆盖选少量具体实例，记录选择原因，不一口气跑所有分析模式。

level0 中的小任务名称/Notify Wait 时长可保留，但 size/link/src/dst 默认值不是实测；须非默认且另有证据佐证才使用。level1 也需检查实际字段。编排/展开层（HOST/AICPU/AIV）与搬运层（SDMA/RDMA/MTE/HCCS）分开，不能从一种标签推出另一种。

## 3. 等待门禁（先做）

对同一实例汇集可用的长/短本地耗时、wait/transit、Notify Wait、peer 和**在时钟可信时**的开始/结束。优先已记录 wait，关联小任务时检查 task 身份唯一性。

- `wait-caused`：等待字段与同实例时序相互支持；描述 waiting 与 late-entry 候选、local/global 身份和误差。至此停止该实例的慢链路/重传/拥塞推断，必要时请求 compute 或 schedule 在原范围补证。
- `real-transfer-slow-suspected`：等待被合理排除且 payload/传输字段足够，才进入下一门。
- `insufficient-evidence`：缺 clock/同实例映射/wait，不以 duration skew 猜等待根因。

早进入且耗时长可能是在等别人，不自动是慢卡；晚进入且通信短也不自动是快卡。上游“Free>10%即CPU慢卡”在本包仅为调查线索，必须 schedule 链支持。

## 4. 传输门禁（仅非等待案例）

以 payload/真实 transit time 及明确 peer/link 为证据，同类型、相似包大小、同路由/组对照。collective 总时长不可直接做带宽分母；低 min_bandwidth 不足以诊断故障。小包、链路差异、编排开销、通算争用均为竞争解释，不硬套某代芯片固定 GB/s/频率常数。

已导出的 retry/relay 非零只能陈述记录值；不能据此直接确认当前硬件故障。无地址时 payload 非对齐不证明地址错；无实际网络计数/补证不能确认丢包拥塞。不执行 hccn_tool、npu-smi、拓扑探测或实验。

融合事件没有可靠子区间时 exposed_comm 全量口径未知；不能双计为纯计算+纯通信制造完美 overlap。P2P 的支持程度单独按能力回执，不套 collective 结论。

## 5. 交付

分别列覆盖/组总览、所选具体实例、等待门禁结果、获准进入的传输分析、竞争解释、证据引用与缺项。对快慢 Rank 只做有条件候选：同 Shape count 不同可支持工作量差异；count 相同但 duration 不同还需 Shape/dtype/版本可比，不能直接说硬件劣化。真实原因仍不足就 limited/insufficient_data，不能以工具 success 掩盖。
