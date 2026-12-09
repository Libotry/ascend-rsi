---
name: vllm-ascend-profile-schedule
description: 只读分析既有 vLLM-Ascend profiling 的全流未覆盖区间、Host/CANN 下发链、API/同步与设备排队线索；不以 Free 高或 API 长确认 CPU 根因，不执行绑核或调优。
---

# 调度与下发专题

## 独立装配与边界

先显式读[输入/隐私/包根约定](<../../shared/references/input-contract.md>)、[统一指标](<../../shared/references/metrics-contract.md>)、[结果约定](<../../shared/references/result-contract.md>)与[调度 SOP](<../../shared/references/schedule-playbook.md>)。第三方内容的许可及修改声明见[第三方声明](<../../THIRD_PARTY_NOTICES.md>)。

默认输入只读。只分析已有本地产物；不采集、SSH、安装、NPU、服务启停、改码、benchmark/绑核。读取事实前确认受控离线宿主；provider 未知只提供独立终端 facts-only，不把敏感工具结果交模型。云 LLM 消费最小脱敏摘要须事先明确授权指定 provider/字段/范围，原始数据不传；CLI 离线不表示宿主全链路无出站。

P 从显式包根或当前 Skill 真实路径向上最多四层 manifest 定位并验资产，不依赖 cwd/父 Skill。已有 Run 核对源/context_hash/窗口/Rank/定义；否则复用[validate](<../vllm-ascend-profile-validate/SKILL.md>)与公共 prepare，不另造扫描器。

## 证据优先步骤

1. 通过 `python <P>/shared/scripts/analyze.py topic --run-dir RUN --name schedule` 消费固定范围内的公共 Observation，不建 view/临时 SQL，不新增数值事实；发现大空窗或疑似慢卡时，可显式调用 `correlate --run-dir RUN --rank R` 对异常卡及对比正常卡分别做 Host↔Device 关联，区分单卡卡顿与全机 Host 下发瓶颈。
2. 先核**所有已知设备流和通信/copy/fused/unknown**覆盖，再确认未覆盖区间。分开 preparation、observed span 内 gap、tail，不把窗口边界无观测直接叫下发瓶颈。
3. 某流 gap 被其他流/通信覆盖时撤回空泡假设。采集不全只能称未被已观测活动覆盖；Free>10% 等阈值只触发调查，不证明 Host Bound。
4. 对齐唯一 Host→CANN→launch→device 链、时钟与下一任务；重复 TaskId/connection 歧义保持 null。缺链仅报 gap，不能确认 CPU/Python 根因。仅当 `correlate` 关联空窗与 `dag` 跨流阻塞/ACLGraph 重放或 `breakdown` 稳态步抖动等多来源（>=2 类 `supporting_evidence`）交叉一致时，才可将相关调度/下发假设标为 `supported`。
5. 解释 dispatch-to-run：设备忙且已排队可能健康；API 长不独立证明饥饿。launch 嵌在 Dequeue 内不可重复相加。Enqueue 长还可能队列满，不直接归抢占。
6. 同 API、同角色工作负载、同窗口比较完整调用的分布/max定位；聚合/截断不能重建分位数。ProfilerStep 外壳不作微观根因。
7. 将小算子压力、同步、CPU准备、调度、GC/锁、设备排队列为可竞争假设；只有已有且对齐的 OS/Host 证据才支持具体类别，不自动采集 ftrace、改 allocator/cache/task_queue 或绑核。

## 路由与交付

小算子/转换依赖疑点可最多一次请求[compute](<../vllm-ascend-profile-compute/SKILL.md>)；通信等待可最多一次请求[communication](<../vllm-ascend-profile-communication/SKILL.md>)，二选一，交[总控](<../vllm-ascend-profile/SKILL.md>)管理总预算。同一 check/window/rank_scope 不重复，不跨范围循环自证。

输出未覆盖事实、链路支持的下发饥饿假设或反证/不确定，列 Observation/源定位、覆盖、置信理由、缺项、未执行验证前提。所有草案先 validate-topic 后 finalize，在运行目录同级发布 `summary.md`（大白话核心解读）、`report.md` 和 `result.json`，交付三轴状态；不声称 NPU 实测、已确认 CPU 根因、优化成功或收益。
