---
name: vllm-ascend-profile-compare
description: 只读离线对比两次既有 Ascend/vLLM-Ascend profiling Run（优化前 Baseline vs 优化后 Candidate），自动核算整步/计算/通信/空窗/显存/Host 算子变化并校验可比性，输出大白话对比报告 summary.md、审计报告 report.md 与结构化 result.json。
---

# 优化前后双次对比专题（Compare）

## 独立装配与安全门禁

先显式加载[输入/隐私/包根约定](<../../shared/references/input-contract.md>)、[统一指标](<../../shared/references/metrics-contract.md>)与[结果约定](<../../shared/references/result-contract.md>)。包根 `P` 从显式根或当前 Skill 实际路径向上最多四层 [package-manifest.json](<../../package-manifest.json>) 定位，不依赖 cwd 或父 Skill。

默认输入只读，绝不修改 `baseline` 或 `candidate` 两个已有 Run 目录；禁止重新采集、跑 benchmark 或改代码。云端 LLM 消费对比摘要前须事先取得 `external_llm_authorized` 显式授权。

## 双次对比步骤

1. 确认 `RUN_A`（baseline）与 `RUN_B`（candidate）均已通过 `prepare`（建议均已 `finalize`，若涉及 Host 侧对比则两侧先各自完成同 Rank 的 `correlate`），且目标输出目录 `OUT` 为独立新目录（不与两侧目录相同或嵌套）。
2. 调用唯一入口：
   ```bash
   python <P>/shared/scripts/analyze.py compare --baseline RUN_A --candidate RUN_B --output OUT [--strict]
   ```
3. **公平可比性门禁（必须如实报告）**：
   - 核对两侧 `context_hash`、`input_signature`（可在请求中声明）、`phase`、Rank 集合、主机名、窗口选择类型（如 `steps` vs `full_range`）及能力覆盖；
   - 若 Rank 数量不同、主机名变化（按 `rank_id` 后缀对齐）或窗口类型不一致，自动降级 `analysis_quality=limited` 并在报告顶部显著列出 `comparability_warnings`；传入 `--strict` 时若存在不可比阻塞项或缺失 `input_signature`，标记 `comparable=false` 并返回退出码 `3`，绝不把不可比样本包装成“加速 X%”。
4. **多维变化解读**：
   - 整步最慢卡跨度（端到端步长代理）与平均 `device_busy_union` / `compute_union` / `comm_union` / `exposed_comm` / `uncovered_observed` 变化；
   - 两侧均含显存数据时输出峰值 Allocated / Reserved 变化；两侧均含 `correlate` 时输出 Host `cpu_op` 累计耗时变化；
   - 按 `(kind, name, shape, dtype, format)` 保留算子变体粒度输出 Top 显著变快与 Top 显著变慢/新增算子（不把不同 Shape 的同名算子混在一起）。

## 交付

`compare` 在 `OUT` 根目录同级原子发布三件套并记录 SHA-256：`summary.md`（优先展示给用户的大白话前后对比结论）、`report.md`（逐卡审计 delta 表）与 `result.json`（`va-profile-compare/1.0`）。明确声明结果仅覆盖所比离线窗口，不承诺未覆盖负载或生产环境的通用加速比。
