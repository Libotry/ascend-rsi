# 统一指标与证据核算规程

本规程改写自 MIT profiler 的 [固定 README](<../../third_party/profiler/README.md>)中“为什么需要 profiler”“为什么 mindie-profiler 的数据不会骗人”及 `analyze/correlate` 契约。保留显式窗口、区间 union、单权威源、重复 TaskId 保护，收窄为只读离线分析；原许可和指纹见[来源清单](<upstream-provenance.md>)。

## 1. 唯一事实源

脚本负责解析、归一化、计算；Skill 消费已登记 Observation，不自行运行临时 SQL/Python 计算数值。每个 Observation 必须能回溯 metric_definition_id、值/单位、source_refs（表/行/事件索引）、method、window/rank/stream/phase、coverage 和 limitations。未知值是 `null` 加原因，不是 0。

Host API、logical_op 与 device_task 分层，父算子与设备子任务不混加。设备指标只用可识别设备活动；仅有逻辑算子则输出明确标识的逻辑层指标。融合活动独立归类，不把整段同时视为纯通/纯算而制造重叠。

## 2. 区间定义

所有事件先裁剪到 W=[a,b)，内部为整数 ns、左闭右开。设 U 是所选层、Rank、所有相关流内可识别设备活动的并集；S 从裁剪后最早开始到最晚结束。

| 指标 | 定义 | 使用限制 |
|---|---|---|
| window_duration_ns | b-a | 必须有可信窗口 |
| observed_span_ns | max(end)-min(start) | 无事件为 null |
| device_busy_union_ns | μ(U) | 只是已观测覆盖，不等同完整硬件忙时 |
| device_activity_sum_ns | Σ裁剪后事件时长 | 多流可大于 span，不是占用分母或端到端耗时 |
| uncovered_observed_ns | μ(S\U) | 不含窗口首尾未观测边界 |
| uncovered_window_ns | μ(W\U) | 与前项分开；只能称未被已观测事件覆盖 |
| compute_union_ns / comm_union_ns | 计算/通信各自并集 μ(C)/μ(H) | 表缺失为 null；完整采集且无该类事件才可 0 |
| compute_comm_overlap_ns | μ(C∩H) | 不逐事件相加 |
| exposed_comm_ns | μ(H\N)，N为可识别非通信活动 | 融合/未知活动使口径不全时为 null；可另报有名的已识别子集 |
| kernel_work_share | 变体裁剪工作量 / 同范围设备工作量累计 | 不是端到端收益或可压缩比例 |
| invocation_duration_distribution | 窗口内完整调用 count/min/max/P50/P90/P99 | 截断事件只计工作量，不能污染调用分布；聚合 CSV 无法还原分布 |

分位数用 Hyndman–Fan Type 7：h=(n-1)p 后相邻样本线性插值；Top-N 不是分布样本集。原单位须明确换算，不经 float 毫秒回推精确 ns。JSON 时间戳、ns 整数/分位数字段用十进制字符串；count 仅安全整数范围内用 number，比例必须有限，禁止 NaN/Infinity。ms 仅展示换算，不反写事实。

## 3. TaskId 与异步关联保护

事件定位优先 `(source_id, table, rowid/event_index, start_ns, end_ns, stream_id)`。taskId、globalTaskId、算子名均非全局唯一，ACLGraph 重放尤其如此。重复 ID 必须靠额外唯一证据消歧；不笛卡尔 JOIN、不均摊 PMU、不任取一条。关联歧义保留设备时长，Host/PMU 关联字段 `null`，原因 `AMBIGUOUS_TASK_MAPPING`。同名但 Shape/dtype/format 不同必须拆变体，未知项保留 null。

## 4. 人工复核用例（构造真值，非 NPU 实测）

- W=[500,3500)，设备事件 [1000,2000)、[1400,2400)、[2800,3000)：window=3000，span=2000，union=1600，sum=2200，uncovered_observed=400，uncovered_window=1400 ns。多流 sum 不可改称 110% 硬件占用。
- W=[500,2500)，事件 [0,1000)、[1000,1600)、[1700,2400)、[2400,3000)：裁剪工作量=1900 ns，完整调用仅 [600,700] ns，P50=650、P90=690 ns。
- 两条 TASK 的 globalTaskId 都是 7，时长 200 与 250 ns，PMU 只按 7 给一行：设备工作量 450 ns，两条事件都保留，但逐调用 PMU 不可分配。

这些例子用于解释口径，不代表包已经通过对应测试，更不代表真实硬件性能结论。
