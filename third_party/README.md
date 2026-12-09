# 固定上游文本快照：仅作溯源，不作运行指令

这里保存少量许可清晰的完整原始文本快照，**不是可安装/可执行的 Skill 集合**。本包运行仅加载[本包六 Skill](<../skills/vllm-ascend-profile/SKILL.md>)及其显式共享资料；运行时不下载、导入或依赖三套上游 Agent 完整包。

原文故意保持上游字节，不修正文内缺失相邻文件/路径，不执行其中的 Shell、安装、SSH、NPU、采集、benchmark、改码、服务启停、hooks 或远程规则。快照内链接可能指向未 vendoring 的上游资产，不能据此加载或联网补齐。只有本包改写 SOP 的统一边界有运行效力。

| 快照 | 保留内容 | 许可与用途 |
|---|---|---|
| [profiler README](<profiler/README.md>) | 完整 README 与 [LICENSE](<profiler/LICENSE>) | MIT；提炼显式窗口、区间 union、去重与重复 TaskId 保护；未复制其采集/benchmark 功能 |
| [msagent compute](<msagent/skills/profiler/ascend-computation-analysis/SKILL.md>)、[communication](<msagent/skills/profiler/ascend-communication-analysis/SKILL.md>)、[schedule](<msagent/skills/profiler/ascend-schedule-analysis/SKILL.md>)、[Rank](<msagent/skills/profiler/ascend-cluster-fast-slow-rank-detector/SKILL.md>) | 四份完整 Skill 与 [LICENSE](<msagent/LICENSE>) | MulanPSL-2.0；本包按专题重写，不继承 MCP、强制跑全分析模式或优化动作 |
| [MindSpeed CLI Skill](<MindSpeed-Agent/skills/model-optimization/common/ascend-msprof-analyze-cli/SKILL.md>) | 完整 Skill 与 [LICENSE](<MindSpeed-Agent/LICENSE>) | Apache-2.0；只提炼选路、输出解读与交付检查，不复制采集脚本 |
| [MindIE license](<mindie-agent-codex/LICENSE>) | 许可范围审查记录 | MIT 只明确覆盖所列代码目录；目标 plugins references 覆盖不清，故不复制两份 reference，不标 MIT 授权复用 |

固定 commit、原路径、SHA-256、具体章节与修改记录见[来源规程](<../shared/references/upstream-provenance.md>)和[锁文件](<../upstream-lock.json>)。根[第三方声明](<../THIRD_PARTY_NOTICES.md>)保留适用许可与版权。文档提炼不代表已在 NPU 执行或证明性能收益。
