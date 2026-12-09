# 调度/下发专题 SOP（离线改写）

**来源与修改声明**：提炼 msagent [ascend-schedule-analysis](<../../third_party/msagent/skills/profiler/ascend-schedule-analysis/SKILL.md>) 的 Core Workflow、Evidence Standard、Split Free Time、Interpret Dispatch Geometry、Check Abnormally Slow APIs、Root Cause Buckets、Output Shape。许可 [MulanPSL-2.0](<../../third_party/msagent/LICENSE>)，原贡献版权 Huawei Technologies Co., Ltd.。本包不创建 DB view、不临时 SQL、不采集 ftrace、不执行优化环境变量/绑核/NPU 查询；“Host Bound”降为可反驳的下发饥饿假设。来源指纹见[溯源表](<upstream-provenance.md>)。

## 1. 先证明是未覆盖，而非只看一条计算流

读取公共底座对同一 window/rank 的所有已知 device_task 流（计算、通信、copy、辅助、fused、unknown）覆盖。分别报告 preparation（窗口到首活动）、observed span 内未覆盖、tail（末活动到窗口末），不把边界无采集自动算 Host 下发。

任何“空泡”都检查是否被其他流、通信/拷贝覆盖。被覆盖则撤回该局部空泡假设。采集不全只能叫“未被已观测事件覆盖”，不能断言硬件真实 idle。Free 比例是调查触发，不是根因阈值。

## 2. 再检查唯一 Host→CANN→launch→device 链

下发饥饿需要：同 scope 的全流未覆盖段、时钟可比、唯一事件/connection 映射，且 Host/launch 延迟与下一任务开始对齐。缺链时只保留 gap 事实，不确认 Host Bound。

重复 globalTaskId 不任意绑定 API；Task 关联歧义保持 Host 字段 null。已有任务排队且设备在忙时，较长 launch-to-run 可能是健康队列；API 本身慢不证明设备饥饿。近乎垂直的下发线只有和真实未覆盖段一起才支持怀疑。

## 3. 同类 API 比较，避免重复计时

在相同 Rank/window/角色工作负载内按归一化且准确的 API 名比较：aten 对同名 aten、npu 对同名 npu、launch 对 launch、Enqueue/Dequeue 对同操作。层级存在时 depth=1 更接近具体调用；depth=0 的 ProfilerStep 外壳不作根因证据。

完整调用可读取公共底座分布与 max 定位；截断/聚合记录不能重建分位数。launch 常嵌入 Dequeue，不能二者相加。长 Dequeue 可提示下发侧迟延；长 Enqueue 还可能是队列满导致回压，不自动归为线程被抢占。

## 4. 竞争解释与离线反证

| 候选 | 当前应找的已存在证据 | 不能仅凭什么确认 |
|---|---|---|
| 小算子密集/下发压力 | 完整调用密度、同流依赖、launch 链；可请求 compute | 算子短/数量多 |
| 同步断点 | 已关联 sync API、设备依赖、gap | API 名含 Synchronize |
| CPU准备/控制逻辑 | 对齐的现有 Host 栈/范围标记 | NPU 空泡 |
| CPU调度/NUMA/抢占 | 已有 OS 调度证据与线程/时段映射 | Free 高或无 API 记录 |
| GC/锁/分配 | 已记录且对齐的事件/栈/等待证据 | 暂停有周期性 |
| 设备排队/其他流覆盖 | 活动覆盖、等待边、已入队工作 | API 时间长 |

补证只读已有登记数据；缺证据列出“未来由用户另行处理”的要求，不实际采集、绑核、改 task_queue/cache/allocator 或重启服务。若需计算小算子或通信等待解释，每专题只一次跨专题请求。

## 5. 输出

先给分类：未覆盖事实 / 下发饥饿受支持假设 / 设备排队或其他流反证 / 混合 / inconclusive。然后列 Rank/window、gap 的 Observation、Host 链定位、反证、原因类别与置信理由、未执行的验证前提。禁止将 supported 假设升级为“已验证 CPU 根因/已证明收益”。
