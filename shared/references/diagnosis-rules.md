# 专题路由与反证总表

本表定义专题选路与反证要求，不加载外部指令或执行 hooks。每个专题都先执行[输入门禁](<input-contract.md>)、[统一计量](<metrics-contract.md>)与[交付检查](<result-contract.md>)。第三方内容的许可及修改声明见[第三方声明](<../../THIRD_PARTY_NOTICES.md>)。

| 用户问题 | 显式路由 | 最小证据与停止规则 |
|---|---|---|
| 全面分析 | profile → validate → overview → 按事实最多三个专题 | 缺最低字段给回执，不为凑齐专题猜根因 |
| 仅校验/能否分析 | validate | 不强制窗口，不运行计算/通信/调度 |
| MatMul/转换/小算子 | validate → compute | Shape/PMU 缺失仅耗时事实与假设，不判 Bound |
| 通信慢/快慢 Rank | validate → 必要 overview → communication | 等待先于传输；入场迟延可请求 compute 或 schedule |
| 空泡/API慢/下发 | validate → overview → schedule | 先核全流/通信覆盖；被其他流覆盖则反驳“空泡” |
| 显存峰值/KV Cache/碎片 | validate → memory | `profile_memory=false` 或无显存表回执 `not_applicable`/`insufficient_data`；单步未释放不直接判泄漏 |
| 优化前后双次对比 | compare | 仅消费两次已定稿 Run；`window_selection`/Rank 集合不一致必须显著标注不可比风险 |

仓库根 [SKILL.md](<../../SKILL.md>) 与 `skills/` 下八个 Skill 平级注册；直接调用专题不强制经过总控，也不必运行全部专题。宿主没有 Skill 调用机制时依次加载对应文档，在同一 Agent 内串行执行同样规程；不依赖父子权限继承、并行子 Agent 或额外框架。

## 检查与反证

| 候选 | 支持它需要什么 | 优先排除什么 |
|---|---|---|
| 转换工作量高 | 同 scope 变体/次数/累计工作量；有依赖才谈序列 | 未知 Shape、跨流按时间邻近拼链、Top-N 变分母 |
| 算力/访存受限 | 支持版本下 PMU、真实字节/FLOPs、适用峰值依据 | 按 AI_CORE/算子名/低利用率猜 Bound |
| 通信等待 | 同 collective 实例、组角色、Step、已记录 wait；顺序需公共时钟 | 长 collective=故障卡，短等待=快卡 |
| 传输慢 | payload/纯传输时长/peer/同类型可比证据 | 小包、等待、未知 link/peer 默认字段、混合链路 |
| 下发饥饿 | 已观测设备全流/通信未覆盖段 + 唯一 Host→launch→task 关联 | 设备有队列/其他流覆盖、API嵌套重复加时、缺 Host 链 |
| CPU调度/锁/GC | 已存在的具体 OS/Host 证据与区间相关 | 仅 Free 高、API 长、周期性暂停而无归因证据 |

没有可区分证据就保留竞争假设和最低成本离线补证项，不宣布单一根因。阈值只是带规则版本、适用域的调查触发，不是硬件普适真值。未知峰值/频率/型号不硬套常数。

## 停止条件

字段缺失/单位未知/Task 关联歧义/跨 Rank 时钟未知/覆盖不足均限制对应检查，不影响其他可核验事实。每专题最多一次补证，总控最多两次跳转；同一检查范围不重复执行。达预算、源变化、安全拒绝、锁冲突必须退出或降级，不安装、不远程执行、不改输入。
