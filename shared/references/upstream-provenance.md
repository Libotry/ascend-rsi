# 上游来源、实际复用与修改记录

本包不以链接清单代替复用：领域 SOP 已在共享资料中按固定文本提炼/重写，少量完整原文仅留档。所有源 commit、文件 SHA-256（未复制引用用 Git blob 指纹）、适用许可与本地落点以[锁文件](<../../upstream-lock.json>)为准；版权/许可全文见[第三方声明](<../../THIRD_PARTY_NOTICES.md>)。留档原文不作 Skill 运行指令，不执行其 hooks/脚本。

## 1. 固定来源及实际章节映射

| 来源与固定 revision | 取用章节 | 本包实际落点/变更 |
|---|---|---|
| [mindie-agent/profiler](<https://github.com/mindie-agent/profiler/tree/be418c78f8101b708757276c4ac161e849c668cb>) `be418c78f8101b708757276c4ac161e849c668cb`；[原 README](<../../third_party/profiler/README.md>)，MIT | “为什么需要 profiler”列表 1–5、区间并集/变体；“核心能力与子命令一览” analyze/correlate；“为什么 mindie-profiler 的数据不会骗人” | [metrics-contract](<metrics-contract.md>)：单权威源、整数 ns union、裁剪调用分布、重复 TaskId 不任意关联；[overview Skill](<../../skills/vllm-ascend-profile-overview/SKILL.md>)：层/变体/窗口。统一为本包指标名与证据契约，不搬采集/bench/sim/源码改动能力 |
| [Ascend/msagent](<https://gitcode.com/Ascend/msagent/tree/5414d8b136eca5faeac2f3061ef55dbaf7598386>) `5414d8b136eca5faeac2f3061ef55dbaf7598386`；[compute 原文](<../../third_party/msagent/skills/profiler/ascend-computation-analysis/SKILL.md>)，MulanPSL-2.0 | Input Priority；Step 1–4；Step 5 advisor reading；Step 7；Degraded Modes | [compute-playbook](<compute-playbook.md>)与[compute Skill](<../../skills/vllm-ascend-profile-compute/SKILL.md>)：先总览/双路径下钻、同流序列、字段降级。替换 MCP/SQL 为公共 CLI，不强选全局最大 compute Rank，不自动跑 advisor，不改码 |
| 同 msagent；[communication 原文](<../../third_party/msagent/skills/profiler/ascend-communication-analysis/SKILL.md>)，MulanPSL-2.0 | Goal；Collection Level Rules；Concepts；Workflow 5–11；Wait Diagnosis；Output Contract | [communication-playbook](<communication-playbook.md>)与[communication Skill](<../../skills/vllm-ascend-profile-communication/SKILL.md>)：通信域映射、两张总览、具体实例、等待门禁先于传输、level0 默认字段未知。增加公共时钟与 Step/角色门禁，移除自动生成集群 DB、硬件计数查询与固定带宽锚点 |
| 同 msagent；[schedule 原文](<../../third_party/msagent/skills/profiler/ascend-schedule-analysis/SKILL.md>)，MulanPSL-2.0 | Core Workflow；Evidence Standard；Split Free Time；Interpret Dispatch Geometry；Check Abnormally Slow APIs；Root Cause Buckets；Output Shape | [schedule-playbook](<schedule-playbook.md>)与[schedule Skill](<../../skills/vllm-ascend-profile-schedule/SKILL.md>)：全流/通信空泡反证、边界分离、API 同类比较、队列反解释。禁止创建 view、采集调度证据、绑核/环境变量动作；“Host Bound”仅有条件假设 |
| 同 msagent；[fast/slow Rank 原文](<../../third_party/msagent/skills/profiler/ascend-cluster-fast-slow-rank-detector/SKILL.md>)，MulanPSL-2.0 | §2 专家规则；§3.1 输入、§3.3–4 宏微观比对 | [communication-playbook](<communication-playbook.md>)及[diagnosis-rules](<diagnosis-rules.md>)：比较工作量/算子/API，快慢卡不能按单项指标命名。移除逐项跑全 modes、默认 advisor、Free>10% 即 CPU 慢卡等强推断；增加 PP/角色/Shape/时钟限制 |
| [Ascend/MindSpeed-Agent](<https://gitcode.com/Ascend/MindSpeed-Agent/tree/6a111dc4a98fef2b7b54e6b1bbab6abc664cb88f>) `6a111dc4a98fef2b7b54e6b1bbab6abc664cb88f`；[原 CLI Skill](<../../third_party/MindSpeed-Agent/skills/model-optimization/common/ascend-msprof-analyze-cli/SKILL.md>)，Apache-2.0 | 步骤一能力选路；步骤三解读结果/输出报告；步骤四报告章节；集群分析常见故障 | [result-contract](<result-contract.md>)：按请求/字段选路、真实产物/单位/Rank/Step 校验、证据交付。强化为“success≠质量”的三轴状态，不声称上游已有这些状态；移除 hooks、远端容器、安装、采集绑定目录、泛化阈值/收益预测；**不 vendor 采集脚本** |

共同修改：仅 vLLM-Ascend 既有离线导出；统一 context_hash/WindowSet/Scope；Facts 与 Findings 分离；禁止 LLM 自创数值；所有数字回溯 Observation 与输入定位；显式包根不依赖 cwd；无采集/SSH/安装/NPU/改码/benchmark；受控本地模型与云 LLM 授权区别明示。

此外引擎[intervals 模块](<../../ascend_rsi/intervals.py>)从同一 MIT profiler 的 `mindie_profiler/accounting.py` 实际提取 `merge_intervals`、`union_length`、`subtract_length` 三个函数，保留完整许可头并仅删减 docstring；原始 Git blob 指纹及派生路径登记在锁文件。Type7/distribution 为本包独立实现，不把上游 percentile 冒充本包算法。

## 2. MindIE Agent references：许可范围未清，不复制

固定仓库 [mindie-agent/mindie-agent-codex](<https://github.com/mindie-agent/mindie-agent-codex/tree/1b6c727f79a7abffc409f40ef61c6cbf68fb1267>)，revision `1b6c727f79a7abffc409f40ef61c6cbf68fb1267`。核验的[LICENSE](<../../third_party/mindie-agent-codex/LICENSE>)虽然包含 MIT，但随后**明确仅覆盖 tools/bot/server/tests/schemas**，corpus/examples 另行 CC BY 4.0。目标 plugins references 未落入明确覆盖范围，不能按仓库级 MIT 自动复制。

- [domain-skills.md](<https://github.com/mindie-agent/mindie-agent-codex/blob/1b6c727f79a7abffc409f40ef61c6cbf68fb1267/plugins/mindie-agent/skills/mindie-agent/references/domain-skills.md>)：审阅 §1 条件/证据强度概念、§4 Profiler discipline；仅将“证据与用途分开、明确窗口、非加性计量”作为概念参考，不复制文字或其操作流程。计量 SOP 的授权文本来源改取许可清晰的 profiler MIT README。
- [diagnostic-reasoning.md](<https://github.com/mindie-agent/mindie-agent-codex/blob/1b6c727f79a7abffc409f40ef61c6cbf68fb1267/plugins/mindie-agent/skills/mindie-agent/references/diagnostic-reasoning.md>)：审阅 §1 可区分假设、§2 独立证据概念；不复制长文本/具体实验规程，不引入调优循环、NPU 租约、远端或发布工作流。

锁文件保留引用指纹和“reference_only_license_unclear”，本地只留许可核验文本，没有这两份 reference 快照。不能把本包宣称为获得三仓全部内容授权，也不能通过混装全包绕过此限制。

## 3. 许可检查与证据边界

- msagent 固定 [LICENSE](<../../third_party/msagent/LICENSE>) 是 MulanPSL-2.0，含 Copyright (c) 2026 Huawei Technologies Co., Ltd.；四份原 Skill 无单独冲突许可头，按根许可保留完整声明。
- MindSpeed 固定 [LICENSE](<../../third_party/MindSpeed-Agent/LICENSE>) 是 Apache-2.0；目标 Skill 元数据 author 为 Liccol，保留完整原文与修改声明。固定 raw `/NOTICE` 查询返回 404（不是全仓法律保证），未伪造上游 NOTICE。没有复制其采集脚本/其他许可待确认脚本。
- profiler [LICENSE](<../../third_party/profiler/LICENSE>) 为 MIT，Copyright (c) 2026 vllm-ascend-workspace。保留版权与免责声明；与本项目原创许可分开。
- 静态文本复用不代表上游工具当前已经安装、接口完全兼容、真实 Profile 通过验收、已执行 NPU 或性能收益成立；支持能力以当前 CLI/doctor 与测试记录为准。
