# Facts、Findings 与交付质量操作约定

输入约束见[输入约定](<input-contract.md>)，数值定义见[指标约定](<metrics-contract.md>)。本规程规定本地离线分析的能力选路、质量检查和三件套交付。**执行成功不等于产物质量充分，必须分别报告三轴状态。**第三方内容的许可及修改声明见[第三方声明](<../../THIRD_PARTY_NOTICES.md>)。

## 1. 统一执行顺序

命令入口统一为 `python <P>/shared/scripts/analyze.py`。`P` 从包根 manifest 定位，不依赖 cwd。实际参数以本包当前 `--help`/doctor 为准；未实现的能力按 unsupported 回执，不替换为其他工具命令。

| 命令约定 | 动作与停止条件 |
|---|---|
| `doctor --package-root P` | 探测资产/版本/支持矩阵；缺依赖只报告，不安装 |
| `inspect --input PATH --output OUT [--hash-sources]` | 输入可重复，只盘点能力；可选 `--hash-sources` 在预算内计算 SHA-256；不要求窗口，不生成因果结论 |
| `prepare --request FILE [--chip M] [--hash-sources]` | 冻结 context/plan/facts（联动同机 `clock_relation`、可选源 SHA-256）；缺窗口返回 NEEDS_WINDOW；不能自行 full-range |
| `topic --run-dir RUN --name TOPIC` | TOPIC 为 overview/compute/communication/schedule/memory，产生确定性事实/候选 |
| `correlate --run-dir RUN [--rank R] [--min-gap-ms N]` | 在冻结窗口内对指定 Rank 做只读 Host↔Device 关联（SQLite DB 或流式 `trace_view.json`），定位设备空窗与下发时延；`finalize` 前写入 `RUN/correlations/` 自动并入三件套，已提交 Run 仅允许 `--output FILE` 只读导出 |
| `dag --run-dir RUN [--rank R] [--output FILE]` | 在冻结窗口内构建同流 FIFO + 显式跨流 Event 同步边的多流 DAG 关键路径，并检测 ACLGraph 重复任务重放；`finalize` 前写入 `RUN/dags/` 并入三件套 |
| `compare --baseline RUN_A --candidate RUN_B --output OUT` | 只读对比两次离线 Run 的整步/计算/通信/空窗/显存/Host 及算子变化，在新目录同级原子发布 `summary.md`、`report.md`、`result.json`（`va-profile-compare/1.0`） |
| `validate-topic --run-dir RUN --result FILE` | 所有 Skill 草案检查 schema/context/scope/引用/数值；被拒绝条目不进正式结果 |
| `finalize --run-dir RUN` | 汇总已校验专题；在运行根目录同级原子发布 `result.json`、`report.md` 与 `summary.md`（大白话解读），不重算原数据 |
| `analyze --request FILE --facts-only` | 无模型离线组合入口，reasoning_mode=deterministic；不能把专家证明请求偷换成总览 |

Request 最小含 input_roots、独立 output_root、goal；goal=validate/overview/compute/communication/schedule/comprehensive。区间分析必须有可解析的 window_selection；phase 默认 unknown。topics/预算由 prepare 固定。独立专题先验证已有 Run；没有就复用 prepare，不另造解析流程。

## 2. Facts 与 Findings 严格分离

- Facts 是脚本提供的 Observation：定量值、定义、单位、覆盖、证据定位，不允许 LLM 自创或修改数字。
- TopicResult 只引用/投影已登记 Observation；共享 context_hash 与 scope。checks 逐项保留 check_id、required、status、reason_codes、capability_refs、coverage；缺能力不能删除用户必需 check 来制造完成。
- Finding 必需标识、kind、claim_code、summary、observation_refs、scope、confidence（理由）、verification_state、supporting_evidence（supported 时必填）、counter_evidence、next_checks。
- `kind=fact` / observed：可复算观测。`kind=hypothesis` / supported 或 unverified：原因解释；`supported` **仅在至少 2 类独立证据源（`supporting_evidence` 含 >=2 种不同来源类别）与同 scope 已登记 `observation_refs` 同时满足时放行**，且仍不是实验/实机确认。`kind=recommendation` / unverified：只建议未来补证，不执行。
- 所有量化陈述引用 Observation，保留 source/table/row 或 event locator；模型不得手算新百分比、估 FLOPs、套峰值。需要新数值时请求公共底座的已支持检查，未实现则明确未知。
- 不存在的引用、越 scope 引用、循环自证、未登记数值均拒绝。不能声称已运行 NPU、已验证 CPU/网络根因、优化完成或提升 X%。

## 3. 三轴状态

| 轴 | 状态 |
|---|---|
| execution_status | completed / failed / interrupted：只表示流程终态 |
| analysis_quality | sufficient / limited / unusable：相对于用户请求必需 checks |
| topic_status | completed / limited / insufficient_data / unsupported / not_applicable / failed / not_requested |

completed 必须是全部必需检查有结果或**有正向证据**不适用；缺字段不是 not_applicable。未请求专题不铺空表。只有校验成功不能替代通信深查；不能以目录扫描成功给通信 limited/sufficient。无 PMU 的热点可完成，无 PMU 的“证明算力饱和”不可完成。报告存在、退出 0、JSON success、message 非空均不证明质量充分。

按专题检查真实产物：存在且新鲜、字段/单位可解释、非空且覆盖请求 Rank/Step、值合理、引用一致；空表/零行/缺工作表/部分 Rank 必须降级。Advisor 文本不直接搬成事实，和原事件矛盾时保留冲突。可选后端失败不抹掉已有有效目标事实，也不掩盖失败影响。

总体：无有效分析且运行错误=failed+unusable；输入可识别但目标无能力=completed+unusable；有目标结果但必需检查缺失=completed+limited；全部目标必需检查完成=completed+sufficient；中断=interrupted。中间 checkpoint 不是最终结果。

## 4. 补证预算与报告

每专题最多一次跨专题请求，总控最多两次跳转；`(topic,check,window,rank_scope)` 不重复。补证只读已登记源和原范围；新增源/窗口建派生 Run。不能 A 引 B、B 引 A 自证。

报告交付为运行根目录下的三个同级产物，均由 `finalize` 原子发布并在 `result.json` 的 `artifacts` 中记录 SHA-256：
- `summary.md`：**大白话核心解读报告**（面向人直接阅读：一句话结论、毫秒级各卡对比表、已排除原因、Top 算子与优先级排查建议，不灌入原始 `O-xxx` 大表或 JSON）。
- `report.md`：**完整工程审计报告**（按顺序：结论与三轴质量 → 范围/窗口/phase → 覆盖与限制 → 总览/热点 → 已执行专题 → 交叉解释/反证 → 优先级建议/验证前提 → 证据索引；数值带 Observation ID，缺失写未知；Markdown 对算子名等非可信字符串转义，不加载远程图片/链接）。
- `result.json`：**结构化结果与提交标记**（机器可消费的完整三轴状态、Observation 与校验哈希）。

命令非零须读结构化错误；0 仍检查质量，1 是执行/安全/依赖错误，2 为无效参数或分析不支持/不可用，3 为需要用户窗口，130 为中断。不要用残留报告宣告成功。finalize 的 `result.json` 是提交标记；检查点、临时报告、未校验草案不代表完成；篡改 `report.md` 或 `summary.md` 后再次 `finalize` 返回 `ARTIFACT_CHANGED`。
