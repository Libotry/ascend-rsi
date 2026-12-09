# Third-party notices / 第三方声明

本项目原创内容的许可不替代下列第三方许可。第三方原文与改写贡献保留各自版权、许可及免责声明；没有授予任何商标许可。实际来源/章节/修改见[共享溯源表](<shared/references/upstream-provenance.md>)，固定提交和文件指纹见[upstream-lock](<upstream-lock.json>)。

## 1. mindie-agent/profiler — MIT

- 固定 revision：`be418c78f8101b708757276c4ac161e849c668cb`，源仓库 [profiler](<https://github.com/mindie-agent/profiler/tree/be418c78f8101b708757276c4ac161e849c668cb>)。
- 原版权：**Copyright (c) 2026 vllm-ascend-workspace**。
- 完整许可/免责声明：[MIT LICENSE](<third_party/profiler/LICENSE>)；完整原文快照：[README](<third_party/profiler/README.md>)。
- 文本实际复用：显式窗口、整数纳秒区间并集、busy/sum/span/未覆盖区分、完整调用分布、按变体分组、单权威源去重、重复 globalTaskId 保护，改写入[指标规程](<shared/references/metrics-contract.md>)与相关 Skill。
- 代码实际复用与思路借鉴：
  - 源 `mindie_profiler/accounting.py` 的 `merge_intervals`、`union_length`、`subtract_length` 由[intervals 模块](<ascend_rsi/intervals.py>)按固定版本提取，保留 MIT 头，只删减相应 docstring；Type7/distribution 由本包独立实现，不声称源自上游 percentile。
  - 源 `mindie_profiler/correlate.py`、`correlate_index.py`、`sources_trace_stream.py` 的显式 connectionId 关联、严格栈唯一性、ACLGraph 重复 `globalTaskId` 保护、设备空窗 Host 证据归因及流式 Chrome trace 读取思路，改编为纯标准库零依赖离线模块[correlate 模块](<ascend_rsi/correlate.py>)，保留 MIT 归属说明。
- 不复用上游采集、benchmark、NPU、sim、服务/设备管理操作。

## 2. Ascend/msagent — MulanPSL-2.0

- 固定 revision：`5414d8b136eca5faeac2f3061ef55dbaf7598386`，源仓库 [msagent](<https://gitcode.com/Ascend/msagent/tree/5414d8b136eca5faeac2f3061ef55dbaf7598386>)。
- 原许可所载版权：**Copyright (c) 2026 Huawei Technologies Co., Ltd.**
- 完整双语许可/免责声明：[MulanPSL-2.0 LICENSE](<third_party/msagent/LICENSE>)。
- 保留完整 Skill 快照：[computation](<third_party/msagent/skills/profiler/ascend-computation-analysis/SKILL.md>)、[communication](<third_party/msagent/skills/profiler/ascend-communication-analysis/SKILL.md>)、[schedule](<third_party/msagent/skills/profiler/ascend-schedule-analysis/SKILL.md>)、[fast/slow Rank](<third_party/msagent/skills/profiler/ascend-cluster-fast-slow-rank-detector/SKILL.md>)。
- 改写到[计算](<shared/references/compute-playbook.md>)、[通信/Rank](<shared/references/communication-playbook.md>)、[调度](<shared/references/schedule-playbook.md>) SOP：保留总览再下钻、同流序列、等待优先、组映射、下发几何与同类 API 反证；换为本包 CLI/context/证据契约。移除 MCP/任意 SQL、强制跑全分析模式、设备探测、绑核/改环境/改码与自动 advisor 规则。
- 单指标强定性（Free 高即 CPU 根因、低带宽即链路故障等）不沿用；加入角色、Shape、Step、时钟和采集覆盖门禁。

## 3. Ascend/MindSpeed-Agent — Apache-2.0

- 固定 revision：`6a111dc4a98fef2b7b54e6b1bbab6abc664cb88f`，源仓库 [MindSpeed-Agent](<https://gitcode.com/Ascend/MindSpeed-Agent/tree/6a111dc4a98fef2b7b54e6b1bbab6abc664cb88f>)。
- 目标 Skill 原元数据作者 **Liccol**；完整原文未增删：[ascend-msprof-analyze-cli](<third_party/MindSpeed-Agent/skills/model-optimization/common/ascend-msprof-analyze-cli/SKILL.md>)。
- 许可及免责声明全文：[Apache-2.0 LICENSE](<third_party/MindSpeed-Agent/LICENSE>)。固定 raw [NOTICE 查询](<https://raw.gitcode.com/Ascend/MindSpeed-Agent/raw/6a111dc4a98fef2b7b54e6b1bbab6abc664cb88f/NOTICE>)返回 404；不据此虚构上游版权声明。
- **修改声明**：本包[结果规程](<shared/references/result-contract.md>)及总控/总览重新组织其能力选路、输出解读/单位与 Rank/Step 故障检查、报告章节。加入 success 与真实产物质量分离、Facts/Findings 和三轴状态（本包扩展，非上游原状态协议）。移除原 hooks、SSH/远端运行要求、安装规则、采集依赖、绑定采集 Run 目录和泛化收益预测。
- **未复制任何采集脚本或许可待确认脚本**；完整 Skill 快照中的外部动作示例仅留档，运行时禁止执行。

## 4. mindie-agent/mindie-agent-codex — 仅引用概念，目标许可不明确

- 固定 revision：`1b6c727f79a7abffc409f40ef61c6cbf68fb1267`。
- 审阅目标：`plugins/mindie-agent/skills/mindie-agent/references/domain-skills.md`（§1、§4）与 `diagnostic-reasoning.md`（§1、§2）。来源 URL/指纹在[锁文件](<upstream-lock.json>)。
- [许可核验文本](<third_party/mindie-agent-codex/LICENSE>)含 **Copyright (c) 2026 Qi Mao** 与 MIT 文本，但随后明确只覆盖 tools/bot/server/tests/schemas；corpus/examples 单独 CC BY 4.0。目标 plugins references 未有清晰覆盖，故**不复制这两份 reference、不主张其 MIT 授权、不 vendor 原文**。
- 仅引用明确窗口、证据强度与可区分假设的一般概念；区间 union 与 TaskId 保护的授权改写文本实际来自第 1 项 MIT profiler。没有继承 MindIE 的远端、NPU 租约、调优循环或发布规则。

## 快照与运行边界

[third_party 说明](<third_party/README.md>)将留档与运行分开；快照内缺失的相邻链接不是本包依赖。运行不导入三套上游 Agent 完整包，不联网下载缺失文件。文本/纯函数复用不等于真实 NPU 验证或性能收益证明；输入数据默认只读，宿主云 LLM 摘要披露另需明确授权。
