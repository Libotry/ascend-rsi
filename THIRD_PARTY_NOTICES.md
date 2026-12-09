# Third-party notices / 第三方声明

本项目原创内容采用 [Apache-2.0](<LICENSE>)，不替代第三方内容的版权、许可及免责声明，也不授予任何商标许可。以下集中保留实际复用内容的归属与修改说明；精确版本、源文件路径和许可证指纹见[来源锁文件](<upstream-lock.json>)。非许可的原文快照不随本包分发。

## 1. mindie-agent/profiler — MIT

- 来源：[profiler](<https://github.com/mindie-agent/profiler/tree/be418c78f8101b708757276c4ac161e849c668cb>)，revision `be418c78f8101b708757276c4ac161e849c668cb`。
- Copyright (c) 2026 vllm-ascend-workspace。完整许可及免责声明：[MIT LICENSE](<third_party/profiler/LICENSE>)。
- [intervals 模块](<ascend_rsi/intervals.py>)从 `mindie_profiler/accounting.py` 提取 `merge_intervals`、`union_length`、`subtract_length`，仅删减相应 docstring，保留完整 MIT 声明。Type-7 分布由本包独立实现。
- [correlate 模块](<ascend_rsi/correlate.py>)改编 `mindie_profiler/correlate.py`、`correlate_index.py`、`sources_trace_stream.py` 的 connectionId/严格栈唯一性关联、重复 globalTaskId 保护、设备空窗归因和流式读取设计；改为标准库只读离线实现，保留文件头归属。
- **文档修改声明**：[指标规程](<shared/references/metrics-contract.md>)与[总览 Skill](<skills/vllm-ascend-profile-overview/SKILL.md>)改写其 README 中的窗口、区间计量、变体及去重规程，统一为本包指标/证据契约；不包含采集、benchmark 或设备管理操作。

## 2. Ascend/msagent — MulanPSL-2.0

- 来源：[msagent](<https://gitcode.com/Ascend/msagent/tree/5414d8b136eca5faeac2f3061ef55dbaf7598386>)，revision `5414d8b136eca5faeac2f3061ef55dbaf7598386`。
- Copyright (c) 2026 Huawei Technologies Co., Ltd. 完整许可及免责声明：[MulanPSL-2.0 LICENSE](<third_party/msagent/LICENSE>)。
- **修改声明**：计算、通信、调度及快慢 Rank 的四份规程改写至[计算 SOP](<shared/references/compute-playbook.md>)、[通信 SOP](<shared/references/communication-playbook.md>)、[调度 SOP](<shared/references/schedule-playbook.md>)、[诊断规则](<shared/references/diagnosis-rules.md>)及相应计算/通信/调度 Skill。原文件路径与章节在锁文件中登记。
- 保留总览后下钻、同流序列、等待优先、通信域映射、下发几何和同类 API 反证；改用本包 CLI/context/Observation，改变 Rank 选择及阈值/证据规则。移除 MCP/任意 SQL、强制全模式、自动 advisor、设备查询、ftrace 采集、绑核及修改代码/环境的动作；单指标根因判定改为需角色、Shape、Step、时钟和覆盖佐证的假设。

## 3. Ascend/MindSpeed-Agent — Apache-2.0

- 来源：[MindSpeed-Agent](<https://gitcode.com/Ascend/MindSpeed-Agent/tree/6a111dc4a98fef2b7b54e6b1bbab6abc664cb88f>)，revision `6a111dc4a98fef2b7b54e6b1bbab6abc664cb88f`；目标 `ascend-msprof-analyze-cli` Skill 的原作者元数据为 Liccol。
- 完整许可及免责声明：[Apache-2.0 LICENSE](<third_party/MindSpeed-Agent/LICENSE>)。固定版本 raw `/NOTICE` 查询曾返回 404；这不是对整个仓库的法律保证，不据此虚构版权声明。
- **修改声明**：[结果规程](<shared/references/result-contract.md>)、[总控 Skill](<skills/vllm-ascend-profile/SKILL.md>)及[总览 Skill](<skills/vllm-ascend-profile-overview/SKILL.md>)重新组织其能力选路、输出解读/单位、Rank/Step 检查及报告章节；加入 Facts/Findings、执行成功与产物质量分离以及本包三轴状态。移除 hooks、SSH、自动安装、采集目录耦合及泛化收益预测；未复制采集脚本或许可待确认脚本。

## 4. 许可范围核验记录（未复制目标内容）

[mindie-agent/mindie-agent-codex](<https://github.com/mindie-agent/mindie-agent-codex/tree/1b6c727f79a7abffc409f40ef61c6cbf68fb1267>) 的[许可核验文本](<third_party/mindie-agent-codex/LICENSE>)含 Copyright (c) 2026 Qi Mao。其 MIT 范围未明确覆盖被审阅的 plugins references，故本包未复制这些目标文本，不主张对其获得 MIT 授权；锁文件仅保留最小许可核验记录。
